"""GPU-only paired generation from locally prepared retrieval inputs; no program execution."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from pathlib import Path

from ..train.train_all import DATA, REPO, SYSTEM, save_json
from .prepare_rag import CONTEXT_NOTICE, evaluation_tasks

MODEL = "unsloth/Qwen2.5-Coder-7B-Instruct-bnb-4bit"


def messages_with_budget(row, count, budget, use_context=True):
    """Never truncate question or snippets. Reduce complete references to fit context."""
    baseline = row["baseline"]
    if (
        len(baseline) != 2
        or baseline[0] != {"role": "system", "content": SYSTEM}
        or baseline[1]["role"] != "user"
    ):
        raise ValueError("Baseline prompt changed")
    if count(baseline) > budget:
        raise ValueError(f"Original prompt exceeds budget: {row['id']}")
    if not use_context:
        return baseline, 0
    blocks = row["context_blocks"]
    if len(blocks) != len(row["sources"]):
        raise ValueError("Missing provenance")
    for number in range(len(blocks), 0, -1):
        content = (
            baseline[1]["content"]
            + "\n\n"
            + CONTEXT_NOTICE
            + "\n---\n"
            + "\n---\n".join(blocks[:number])
        )
        messages = [baseline[0], {"role": "user", "content": content}]
        if count(messages) <= budget:
            if number == len(blocks) and messages != row["rag"]:
                raise ValueError("RAG prompt changed")
            return messages, number
    return baseline, 0


def truth():
    tasks = json.loads((REPO / "results/benchmark_v2.json").read_bytes())
    algorithms = [
        json.loads(line)
        for line in (DATA / "algorithms.jsonl").read_bytes().splitlines()
        if line.strip()
    ][7::8]
    return {
        (kind, t["id"]): t
        for kind, group in [("benchmark", tasks), ("held_out_algorithm", algorithms)]
        for t in group
    }


def run(a):
    import torch

    if not torch.cuda.is_available():
        raise RuntimeError("GPU with CUDA required; no CPU fallback or fake answers")
    from unsloth import FastLanguageModel
    from unsloth.chat_templates import get_chat_template

    pair_bytes = a.pairs.read_bytes()
    pairs = json.loads(pair_bytes)
    expected = {(x["kind"], x["id"]): x["instruction"] for x in evaluation_tasks()}
    actual = {(x["kind"], x["id"]): x["baseline"][1]["content"] for x in pairs}
    if len(pairs) != len(expected) or actual != expected:
        raise ValueError("Evaluation questions differ")
    signature = {
        "model": MODEL,
        "revision": a.revision,
        "pairs_sha256": hashlib.sha256(pair_bytes).hexdigest(),
        "max_length": a.max_length,
        "max_new_tokens": 1024,
        "repetition_penalty": 1.05,
        "sample": False,
    }
    if a.out.exists():
        if not a.resume:
            raise FileExistsError("Refuse to overwrite existing run")
        if json.loads((a.out / "run.json").read_bytes()) != signature:
            raise ValueError("Run settings changed")
    else:
        a.out.mkdir(parents=True, exist_ok=False)
        save_json(a.out / "run.json", signature)
    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=MODEL,
        revision=a.revision,
        max_seq_length=a.max_length,
        load_in_4bit=True,
    )
    tokenizer = get_chat_template(tokenizer, chat_template="qwen-2.5")
    FastLanguageModel.for_inference(model)
    truth_by_id = truth()
    count = lambda messages: len(
        tokenizer.apply_chat_template(
            messages, add_generation_prompt=True, tokenize=True, return_dict=False
        )
    )
    for mode in ("baseline", "rag"):
        target = a.out / f"answers_{mode}.json"
        answers = json.loads(target.read_bytes()) if target.exists() else []
        completed = {(row["kind"], row["id"]) for row in answers}
        if (
            len(answers) != len(completed)
            or not completed <= expected.keys()
            or any(
                row["model_revision"] != a.revision
                or row["model"] != mode
                or row["instruction"] != expected[(row["kind"], row["id"])]
                for row in answers
            )
        ):
            raise ValueError("Existing answers do not match this run")
        for row in pairs:
            key = (row["kind"], row["id"])
            if key in completed:
                continue
            msgs, used = messages_with_budget(
                row, count, a.max_length - 1024, mode == "rag"
            )
            ids = tokenizer.apply_chat_template(
                msgs, add_generation_prompt=True, return_tensors="pt", return_dict=False
            ).to("cuda")
            if ids.shape[1] + 1024 > a.max_length:
                raise ValueError("Prompt exceeds token budget")
            start = time.perf_counter()
            with torch.inference_mode():
                out = model.generate(
                    input_ids=ids,
                    max_new_tokens=1024,
                    do_sample=False,
                    repetition_penalty=1.05,
                )
            tokens = out[0][ids.shape[1] :]
            task = truth_by_id[key]
            field = (
                "expected_numbers" if row["kind"] == "benchmark" else "expected_output"
            )
            answers.append(
                {
                    "model_id": MODEL,
                    "model_revision": a.revision,
                    "model": mode,
                    "kind": row["kind"],
                    "id": row["id"],
                    "category": task.get("category", task.get("section")),
                    "instruction": task["instruction"],
                    "stdin": task.get("stdin", ""),
                    field: task[field],
                    "answer": tokenizer.decode(tokens, skip_special_tokens=True),
                    "context_sources_used": used,
                    "input_tokens": int(ids.shape[1]),
                    "output_tokens": len(tokens),
                    "limit_reached": len(tokens) >= 1024,
                    "seconds": time.perf_counter() - start,
                }
            )
            save_json(target, answers)
            print(f"{mode} {len(answers)}/{len(pairs)}", flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--pairs", type=Path, required=True)
    p.add_argument("--revision", required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--max-length", type=int, default=2048)
    a = p.parse_args()
    if not re.fullmatch("[a-f0-9]{40}", a.revision) or a.max_length <= 1024:
        p.error("pinned model revision and valid context required")
    run(a)


if __name__ == "__main__":
    main()
