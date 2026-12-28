"""Подготовка корпуса и этапы эксперимента QLoRA для Visual Prolog 11."""

import hashlib
import inspect
import json
import math
import os
import pathlib
import random
import re
import subprocess
import time
import zipfile
import uuid
from dataclasses import dataclass
from importlib.metadata import version

if __package__:
    from .split_data import code_key, split_examples
    from .checkpoints import (configure_run, digest, latest_verified, publish_checkpoint, reconcile_metrics, write_json, ensure_best_checkpoint, publish_adapter, file_digest)
else:
    from split_data import code_key, split_examples
    from checkpoints import (configure_run, digest, latest_verified, publish_checkpoint, reconcile_metrics, write_json, ensure_best_checkpoint, publish_adapter, file_digest)

REPO = pathlib.Path(__file__).resolve().parents[2]
DATA = REPO / "data" / "dataset"
SYSTEM = (
    "Ты — опытный программист на Visual Prolog 11. Отвечай по-русски. Сначала кратко объясни идею решения, "
    "затем приведи законченную программу в блоке ```visualprolog. Консольная программа — это файл main.pro: "
    "implement main, раздел class predicates для своих предикатов, предикат run() и goal console::runUtf8(main::run)."
)


@dataclass
class Corpus:
    rows: list
    examples: list
    bench: list
    held_out: list
    hashes: dict
    use_pfc: bool
    mode: str
    legacy: bool
    seed: int


def prepare(mode="all", legacy=False, pfc_zip=None, seed=3407):
    use_pfc = mode == "all" and pfc_zip is not None
    parts = {}
    for name in ("algorithms", "textbook_pairs", "textbook_code", "github_code"):
        parts[name] = (DATA / f"{name}.jsonl").read_bytes()
    if use_pfc:
        with zipfile.ZipFile(pfc_zip) as archive:
            for name in ("pfc_code", "pfc_pairs"):
                matches = [
                    f
                    for f in archive.namelist()
                    if pathlib.PurePosixPath(f).name == name + ".jsonl"
                ]
                if len(matches) != 1:
                    raise ValueError(f"Ожидался один файл {name}.jsonl")
                parts[name] = archive.read(matches[0])
    print("Используется PFC:", use_pfc)
    hashes = {k: hashlib.sha256(v).hexdigest() for k, v in parts.items()}
    parts = {
        k: [json.loads(line) for line in v.splitlines() if line.strip()]
        for k, v in parts.items()
    }
    if not all(parts.values()):
        raise ValueError("Обнаружен пустой источник данных")
    for n, rows in parts.items():
        print(f"  {n:15} {len(rows):5}")

    rng = random.Random(seed)
    algos = parts["algorithms"]
    held_out = [r for i, r in enumerate(algos) if i % 8 == 7]
    train_algos = [r for i, r in enumerate(algos) if i % 8 != 7]
    sources = {
        "all": ["textbook_pairs", "textbook_code", "github_code"]
        + (["pfc_pairs", "pfc_code"] if use_pfc else []),
        "textbook": ["textbook_pairs", "textbook_code"],
        "github": ["github_code"],
    }[mode]
    rows = train_algos.copy() if mode == "all" else []
    for n in sources:
        rows += [r for r in parts[n] if legacy or r.get("dialect") != "legacy"]
    excluded = {code_key(r) for r in held_out}
    rows = [r for r in rows if code_key(r) not in excluded]
    rng.shuffle(rows)

    def answer(row):
        block = "```visualprolog\n" + row["output"].strip() + "\n```"
        return (
            ("Идея: " + row["explanation"].strip() + "\n\n" + block)
            if row.get("source") == "algorithms"
            else block
        )

    examples = [
        [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": r["instruction"]},
            {"role": "assistant", "content": answer(r)},
        ]
        for r in rows
    ]
    print(
        f"Режим {mode}: примеров {len(examples)}, отложено алгоритмов {len(held_out)}"
    )

    bench = json.loads((REPO / "results" / "benchmark_v2.json").read_bytes())
    ref_digest={}
    reference_codes=[]
    for task in bench:
        ref=(REPO/"results"/task["reference"]).resolve()
        if ref.parent!=(REPO/"results"/"benchmark_v2_reference").resolve() or not ref.is_file():
            raise ValueError(f"Нет эталонного исходника {task['id']}")
        raw=ref.read_bytes()
        ref_digest[task["id"]]=hashlib.sha256(raw).hexdigest()
        reference_codes.append(raw.decode("utf-8-sig"))
    def norm(code):
        return re.sub(r"\s+", "", code)
    excluded_normal={norm(code) for code in reference_codes+[r["output"] for r in held_out]}
    overlap=[r for r in rows if norm(r["output"]) in excluded_normal]
    if overlap:
        raise ValueError(f"Обнаружено совпадение исходников обучения и теста: {len(overlap)}")
    hashes["benchmark_ref"]=digest(ref_digest)
    for group, field in ((bench, "expected_numbers"), (held_out, "expected_output")):
        if not group or len({r["id"] for r in group}) != len(group):
            raise ValueError("Пустой набор или повтор идентификаторов")
        for r in group:
            if not r["instruction"].strip() or not r[field]:
                raise ValueError(f"Нет задания или эталона {r['id']}")
    if not examples or any(
        not r["instruction"].strip() or not code_key(r) for r in rows
    ):
        raise ValueError("Пустой пример обучения")
    print(
        f"OK: {len(bench)} задач, {len(held_out)} алгоритмов, до токенизации {len(rows)} примеров"
    )
    hashes["benchmark"] = hashlib.sha256(
        (REPO / "results/benchmark_v2.json").read_bytes()
    ).hexdigest()
    return Corpus(rows, examples, bench, held_out, hashes, use_pfc, mode, legacy, seed)


@dataclass
class Network:
    model: object
    tokenizer: object
    name: str
    max_length: int
    rank: int
    seed: int
    revision: str | None = None


def load_model(name, max_length=2048, rank=32, seed=3407, revision=None):
    import torch

    if not torch.cuda.is_available():
        raise RuntimeError("Требуется GPU с CUDA")
    print(torch.cuda.get_device_name(0))
    from unsloth import FastLanguageModel
    from unsloth.chat_templates import get_chat_template

    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=name, max_seq_length=max_length, load_in_4bit=True,
        **({"revision":revision} if revision else {})
    )
    tokenizer = get_chat_template(tokenizer, chat_template="qwen-2.5")
    model = FastLanguageModel.get_peft_model(
        model,
        r=rank,
        lora_alpha=rank,
        lora_dropout=0,
        bias="none",
        target_modules=[
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "gate_proj",
            "up_proj",
            "down_proj",
        ],
        use_gradient_checkpointing="unsloth",
        random_state=seed,
    )
    return Network(model, tokenizer, name, max_length, rank, seed, revision)


def generate(network, question, max_new_tokens=1024):
    model, tokenizer = network.model, network.tokenizer
    start = time.perf_counter()
    msgs = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": question},
    ]
    ids = tokenizer.apply_chat_template(
        msgs, add_generation_prompt=True, return_tensors="pt", return_dict=False
    ).to("cuda")
    out = model.generate(
        input_ids=ids,
        max_new_tokens=max_new_tokens,
        do_sample=False,
        repetition_penalty=1.05,
    )
    tokens = out[0][ids.shape[1] :]
    text = tokenizer.decode(tokens, skip_special_tokens=True)
    return dict(
        answer=text,
        input_tokens=int(ids.shape[1]),
        output_tokens=len(tokens),
        seconds=time.perf_counter() - start,
        limit_reached=len(tokens) >= max_new_tokens,
    )


def save_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=1, allow_nan=False), encoding="utf8"
    )
    temporary.replace(path)


def evaluate(network, corpus, directory, label, benchmark_only=False):
    from unsloth import FastLanguageModel

    FastLanguageModel.for_inference(network.model)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"answers_{directory.name}.json"
    answers = json.loads(path.read_bytes()) if path.exists() else []
    tasks = [("benchmark", t, "expected_numbers") for t in corpus.bench]
    if not benchmark_only:
        tasks.extend(
            ("held_out_algorithm", t, "expected_output") for t in corpus.held_out
        )
    for i, (kind, task, field) in enumerate(tasks, 1):
        previous = next(
            (
                r
                for r in answers
                if (r["model"], r["kind"], r["id"]) == (label, kind, task["id"])
            ),
            None,
        )
        if previous:
            if (
                previous["model_id"] != network.name
                or (network.revision is not None and previous.get("model_revision")!=network.revision)
                or previous["instruction"] != task["instruction"]
            ):
                raise ValueError("Каталог содержит ответы другой серии")
            continue
        result = generate(network, task["instruction"])
        answers.append(
            dict(
                model=label,
                model_id=network.name,
                model_revision=network.revision,
                kind=kind,
                id=task["id"],
                category=task.get("category", task.get("section")),
                instruction=task["instruction"],
                stdin=task.get("stdin", ""),
                **{field: task[field]},
                **result,
            )
        )
        save_json(path, answers)
        print(
            f"{label} {i}/{len(tasks)} {task['id']} {result['output_tokens']} токенов {result['seconds']:.1f} с",
            flush=True,
        )
    return path


def train(network, corpus, directory, epochs=2, lr=2e-4, repeat=3, *, resume=False, checkpoint_every=25, stop_after_steps=None):
    import torch
    from transformers import TrainerCallback
    from unsloth import FastLanguageModel
    from unsloth.chat_templates import train_on_responses_only

    directory.mkdir(parents=True, exist_ok=True)
    if (directory / "train_info.json").exists():
        raise FileExistsError("Завершённый эксперимент нельзя перезаписывать")
    if type(checkpoint_every) is not int or checkpoint_every<1:
        raise ValueError("Некорректный период сохранения")
    if stop_after_steps is not None and (type(stop_after_steps) is not int or stop_after_steps<1):
        raise ValueError("Некорректный предел пробного запуска")
    if network.seed != corpus.seed:
        raise ValueError("Разные значения seed")
    model, tokenizer = network.model, network.tokenizer
    FastLanguageModel.for_training(model)
    torch.cuda.reset_peak_memory_stats()

    class Metrics(TrainerCallback):
        def on_log(self, args, state, control, logs=None, **kwargs):
            row = dict(logs or {})
            row.update(
                step=state.global_step,
                epoch=state.epoch,
                elapsed_s=elapsed_offset + time.perf_counter() - start,
                peak_gpu_bytes=torch.cuda.max_memory_allocated(),
            )
            with (directory / "metrics.jsonl").open("a", encoding="utf8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            print(row, flush=True)

        def on_save(self,args,state,control,**kwargs):
            path=pathlib.Path(args.output_dir)/f"checkpoint-{state.global_step}"
            verified=publish_checkpoint(path,store,identity,requires_scaler,state.best_model_checkpoint)
            print("Проверена постоянная контрольная точка:",verified.name,flush=True)

        def on_train_begin(self,args,state,control,**kwargs):
            if resume_state is None:
                return
            previous=resume_state["global_step"]
            if state.global_step!=previous:
                raise RuntimeError("Trainer не восстановил global_step")
            optimizer=kwargs.get("optimizer")
            current=optimizer.param_groups[0]["lr"] if optimizer is not None else None
            expected=next((x["learning_rate"] for x in reversed(resume_state.get("log_history",[]))
                           if x.get("step")==previous and "learning_rate" in x),None)
            if expected is not None and (current is None or not math.isclose(float(current),float(expected),rel_tol=1e-7,abs_tol=1e-12)):
                raise RuntimeError("При возобновлении не совпала скорость обучения")
            proof.update(previous_step=previous,restored_step=state.global_step,
                         previous_logged_lr=expected,restored_lr=current)

        def on_step_end(self,args,state,control,**kwargs):
            if resume_state is not None and "first_step" not in proof:
                if state.global_step!=resume_state["global_step"]+1:
                    raise RuntimeError("Первый шаг после восстановления не является следующим")
                optimizer=kwargs.get("optimizer")
                proof.update(first_step=state.global_step,
                             first_step_lr=optimizer.param_groups[0]["lr"] if optimizer is not None else None)
                write_json(directory/f"resume_proof_{state.global_step}_{attempt}.json",proof)
            if state.global_step>=state.max_steps or (stop_after_steps is not None and state.global_step>=stop_after_steps):
                control.should_save=True
                control.should_evaluate=True
                if stop_after_steps is not None and state.global_step>=stop_after_steps:
                    control.should_training_stop=True
            return control

    from datasets import Dataset
    from trl import SFTConfig, SFTTrainer

    texts = [tokenizer.apply_chat_template(e, tokenize=False) for e in corpus.examples]
    lengths = [len(tokenizer(t).input_ids) for t in texts]
    fits = [n for n in lengths if n <= network.max_length]
    print(
        f"Пропущено длиннее {network.max_length} токенов: {len(texts) - len(fits)}; токенов до разбиения и повторов: "
        f"{sum(n for n in lengths if n <= network.max_length):,}".replace(",", " ")
    )
    pairs = [
        (row, text)
        for row, text, n in zip(corpus.rows, texts, lengths)
        if n <= network.max_length
    ]
    train, valid = split_examples(pairs, network.seed, repeat)
    ds = {
        "train": Dataset.from_dict({"text": train}),
        "test": Dataset.from_dict({"text": valid}),
    }

    base_revision=network.revision or getattr(getattr(model,"config",None),"_commit_hash",None)
    base_revision=base_revision if isinstance(base_revision,str) else None
    package_versions={k:version(k) for k in ("torch","unsloth","trl","datasets","transformers","peft","accelerate","bitsandbytes")}
    source_revision=(subprocess.check_output(["git","rev-parse","HEAD"],cwd=REPO,text=True).strip()
                     if (REPO/".git").exists() else
                     (REPO/"REVISION").read_text().strip() if (REPO/"REVISION").exists() else None)
    config={
        "model":network.name,"model_revision":base_revision,"seed":network.seed,"code_revision":source_revision,
        "max_length":network.max_length,"rank":network.rank,"epochs":epochs,"lr":lr,"repeat":repeat,
        "mode":corpus.mode,"legacy":corpus.legacy,"use_pfc":corpus.use_pfc,
        "corpus_sha256":corpus.hashes,"train_sha256":digest(train),"valid_sha256":digest(valid),
        "train_examples":len(train),"validation_examples":len(valid),"packages":package_versions,
        "precision":"bf16" if torch.cuda.is_bf16_supported() else "fp16",
        "batch_size":2,"grad_accumulation":8,"optimizer":"adamw_8bit",
        "scheduler":"cosine","warmup_ratio":0.03,"weight_decay":0.01,
        "checkpoint_every":checkpoint_every,"system_prompt_sha256":digest(SYSTEM),
        "training_code_hashes":{name:hashlib.sha256((pathlib.Path(__file__).parent/name).read_bytes()).hexdigest()
                                for name in ("train_all.py","split_data.py","checkpoints.py")},
        "length_distribution":{"minimum":min(lengths),"maximum":max(lengths),
                               "median":sorted(lengths)[len(lengths)//2],"skipped":len(texts)-len(fits)},
    }
    identity=configure_run(directory,config,resume)
    store=directory/"resume_checkpoints"
    resume_checkpoint=resume_state=None
    proof={}
    attempt=uuid.uuid4().hex[:12]
    elapsed_offset=0.0
    cfg_params = inspect.signature(SFTConfig.__init__).parameters
    length_arg = {
        "max_length"
        if "max_length" in cfg_params
        else "max_seq_length": network.max_length
    }
    tok_arg = {
        "processing_class"
        if "processing_class" in inspect.signature(SFTTrainer.__init__).parameters
        else "tokenizer": tokenizer
    }
    trainer = SFTTrainer(
        model=model,
        train_dataset=ds["train"],
        eval_dataset=ds["test"],
        **tok_arg,
        args=SFTConfig(
            output_dir=str(directory / "checkpoints"),
            dataset_text_field="text",
            packing=False,
            **length_arg,
            per_device_train_batch_size=2,
            gradient_accumulation_steps=8,
            num_train_epochs=epochs,
            learning_rate=lr,
            lr_scheduler_type="cosine",
            warmup_ratio=0.03,
            optim="adamw_8bit",
            weight_decay=0.01,
            seed=network.seed,
            fp16=not torch.cuda.is_bf16_supported(),
            bf16=torch.cuda.is_bf16_supported(),
            logging_steps=1,
            eval_strategy="steps",
            eval_steps=checkpoint_every,
            save_strategy="steps",
            save_steps=checkpoint_every,
            save_total_limit=2,
            **({"save_only_model":False} if "save_only_model" in cfg_params else {}),
            load_best_model_at_end=True,
            metric_for_best_model="eval_loss",
            report_to="none",
        ),
    )
    trainer = train_on_responses_only(
        trainer,
        instruction_part="<|im_start|>user\n",
        response_part="<|im_start|>assistant\n",
    )
    requires_scaler=getattr(getattr(trainer,"accelerator",None),"scaler",None) is not None
    if resume:
        resume_checkpoint,resume_state=latest_verified(store,identity,requires_scaler)
        ensure_best_checkpoint(directory,resume_state,store,identity,requires_scaler)
        if stop_after_steps is not None and stop_after_steps<=resume_state["global_step"]:
            raise ValueError("Предел пробного запуска уже достигнут")
        reconcile_metrics(directory/"metrics.jsonl",resume_state["global_step"])
        if (directory/"metrics.jsonl").exists():
            previous=[json.loads(line) for line in (directory/"metrics.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
            elapsed_offset=max((float(row.get("elapsed_s",0)) for row in previous),default=0.0)
    trainer.add_callback(Metrics())
    start = time.perf_counter()
    stats = trainer.train(resume_from_checkpoint=str(resume_checkpoint)) if resume else trainer.train()
    log = trainer.state.log_history
    if resume and "first_step" not in proof:
        raise RuntimeError("Не подтверждён следующий шаг после возобновления")
    if stop_after_steps is not None and trainer.state.global_step<trainer.state.max_steps:
        path,state=latest_verified(store,identity,requires_scaler)
        info={"status":"checkpoint_preflight","step":state["global_step"],"checkpoint":path.name,
              "log":log,"best_eval_loss":min((x["eval_loss"] for x in log if "eval_loss" in x),default=None)}
        write_json(directory/f"preflight_{attempt}.json",info)
        return info
    eval_losses = [x["eval_loss"] for x in log if "eval_loss" in x]
    print(
        f"Обучение заняло {stats.metrics['train_runtime'] / 60:.0f} мин; лучшие потери на проверке: "
        f"{min(eval_losses) if eval_losses else '—'}"
    )

    adapter_files=publish_adapter(directory,model,tokenizer)
    info = {
        "status": "complete",
        "run_config_sha256": identity,
        "model_revision": base_revision,
        "checkpoint_every": checkpoint_every,
        "adapter_files": adapter_files,
        "resumed_from": resume_checkpoint.name if resume_checkpoint is not None else None,
        "seed": network.seed,
        "sha256": corpus.hashes,
        "validation_examples": len(valid),
        "revision": source_revision,
        "packages": package_versions,
        "model": network.name,
        "epochs": epochs,
        "lr": lr,
        "lora_rank": network.rank,
        "max_seq_length": network.max_length,
        "algo_repeat": repeat,
        "data_mode": corpus.mode,
        "use_pfc": corpus.use_pfc,
        "use_legacy": corpus.legacy,
        "train_examples": len(ds["train"]),
        "best_eval_loss": min(eval_losses) if eval_losses else None,
        "perplexity":math.exp(min(eval_losses)) if eval_losses and min(eval_losses)<700 else None,
        "total_recorded_train_seconds":elapsed_offset+stats.metrics["train_runtime"],
        "log": log,
    }

    sizes = dict(zip(texts, lengths))
    info.update(
        gpu=torch.cuda.get_device_name(0),
        peak_gpu_bytes=torch.cuda.max_memory_allocated(),
        train_tokens_per_epoch=sum(sizes[x] for x in train),
        validation_tokens=sum(sizes[x] for x in valid),
        skipped_long=len(texts) - len(fits),
        metrics=stats.metrics,
        system_prompt=SYSTEM,
        generation=dict(max_new_tokens=1024, do_sample=False, repetition_penalty=1.05),
    )
    write_json(directory / "train_info.json", info)
    return info


def export(directory, network, merged=False, gguf=False):
    model, tokenizer = network.model, network.tokenizer
    if merged:
        model.save_pretrained_merged(
            str(directory / "merged_16bit"), tokenizer, save_method="merged_16bit"
        )
    if gguf:
        model.save_pretrained_gguf(
            str(directory / "gguf"), tokenizer, quantization_method="q4_k_m"
        )
    target = directory.with_suffix(".zip")
    if target.exists():
        raise FileExistsError("Архив результатов уже существует")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in directory.rglob("*"):
            if (
                path.is_file()
                and not ({"checkpoints","resume_checkpoints"} & set(path.relative_to(directory).parts))
            ):
                archive.write(path, path.relative_to(directory))
    write_json(target.with_suffix(".zip.sha256.json"),{"file":target.name,"size":target.stat().st_size,"sha256":file_digest(target)})
    return target


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--preflight", required=True, action="store_true")
    parser.parse_args()
    prepare(os.environ.get("VP_DATA_MODE", "all"))
