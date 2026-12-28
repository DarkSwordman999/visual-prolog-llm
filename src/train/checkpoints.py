"""Проверяемые контрольные точки Trainer в постоянном хранилище."""

import hashlib
import json
import os
import re
import shutil
import uuid
from pathlib import Path

CHECKPOINT = re.compile(r"checkpoint-([1-9][0-9]*)\Z")
MANIFEST = "verified.json"


def digest(data):
    encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path, data):
    text = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as file:
            file.write(text + "\n")
            file.flush()
            os.fsync(file.fileno())
        tmp.replace(path)
        # Read-back catches an inaccessible/corrupt destination immediately.
        if json.loads(path.read_text(encoding="utf-8")) != data:
            raise OSError("Не удалось проверить сохранённый JSON")
    finally:
        tmp.unlink(missing_ok=True)


def configure_run(directory, config, resume):
    path = directory / "run_config.json"
    if path.exists():
        if not resume:
            raise FileExistsError("Для нового эксперимента нужен новый каталог")
        if json.loads(path.read_text(encoding="utf-8")) != config:
            raise ValueError("Конфигурация, корпус или версии среды отличаются от сохранённой серии")
    else:
        if resume:
            raise FileNotFoundError("Нет конфигурации прерванного запуска")
        if (directory / "checkpoints").exists() or (directory / "resume_checkpoints").exists():
            raise FileExistsError("Обнаружена прежняя серия; результаты не перезаписываются")
        write_json(path,config)
    return digest(config)


def checkpoint_step(path):
    match = CHECKPOINT.fullmatch(path.name)
    if not match:
        raise ValueError("Некорректное имя контрольной точки")
    return int(match.group(1))


def required_state(path, step, require_scaler=False):
    """Проверяем полный набор для возобновления, не только адаптер."""
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Некорректный каталог контрольной точки")
    state = json.loads((path / "trainer_state.json").read_text(encoding="utf-8"))
    if state.get("global_step") != step:
        raise ValueError("Номер шага не совпадает с trainer_state")
    required = ["adapter_config.json", "optimizer.pt", "scheduler.pt", "trainer_state.json"]
    if require_scaler:
        required.append("scaler.pt")
    if (path / "adapter_model.safetensors").is_file():
        required.append("adapter_model.safetensors")
    elif (path / "adapter_model.bin").is_file():
        required.append("adapter_model.bin")
    else:
        raise ValueError("Нет весов LoRA")
    if (path / "rng_state.pth").is_file():
        required.append("rng_state.pth")
    elif (path / "rng_state_0.pth").is_file():
        required.append("rng_state_0.pth")
    else:
        raise ValueError("Нет состояния RNG")
    for name in required:
        p = path / name
        if p.is_symlink() or not p.is_file() or p.stat().st_size <= 0:
            raise ValueError(f"Нет полного файла состояния {name}")
    return state


def _files(path):
    result = {}
    for p in sorted(path.rglob("*")):
        if p.is_symlink():
            raise ValueError("Символические ссылки в checkpoint запрещены")
        if not p.is_file() or p.name == MANIFEST:
            continue
        rel = p.relative_to(path).as_posix()
        result[rel] = {"size":p.stat().st_size,"sha256":file_digest(p)}
    return result


def verify_checkpoint(path, identity, require_scaler=False):
    step = checkpoint_step(path)
    state = required_state(path, step, require_scaler)
    manifest = json.loads((path / MANIFEST).read_text(encoding="utf-8"))
    if manifest.get("step") != step or manifest.get("run_sha256") != identity:
        raise ValueError("Checkpoint относится к другой серии")
    if manifest.get("files") != _files(path):
        raise ValueError("Контрольная сумма или размер файла не совпадают")
    return state


def publish_checkpoint(source, store, identity, require_scaler=False, best=None):
    """Публикуем копию с manifest только после сохранения всех файлов Trainer."""
    step=checkpoint_step(source)
    required_state(source,step,require_scaler)
    store.mkdir(parents=True,exist_ok=True)
    target=store/source.name
    if target.exists():
        verify_checkpoint(target,identity,require_scaler)
        if _files(target)!=_files(source):
            raise FileExistsError("Несовпадающая контрольная точка с тем же шагом")
        return target
    tmp=store/f".pending-{source.name}-{uuid.uuid4().hex}"
    # A pending directory is never a candidate for resume. Keep it on error for diagnosis.
    src_files=_files(source)
    shutil.copytree(source,tmp)
    required_state(tmp,step,require_scaler)
    copied=_files(tmp)
    if copied!=src_files:
        raise OSError("Копия checkpoint отличается от исходника")
    write_json(tmp/MANIFEST,{"step":step,"run_sha256":identity,"files":copied})
    tmp.replace(target)
    verify_checkpoint(target,identity,require_scaler)
    prune_verified(store,identity,require_scaler,best)
    return target


def verified(store, identity, require_scaler=False):
    found=[]
    if not store.is_dir():
        return found
    for p in store.iterdir():
        if not CHECKPOINT.fullmatch(p.name):
            continue
        try:
            state=verify_checkpoint(p,identity,require_scaler)
        except (OSError,ValueError,TypeError,KeyError):
            continue
        found.append((checkpoint_step(p),p,state))
    return sorted(found,key=lambda row:row[0],reverse=True)


def latest_verified(store, identity, require_scaler=False):
    rows=verified(store,identity,require_scaler)
    if not rows:
        raise FileNotFoundError("Нет полной подтверждённой контрольной точки")
    return rows[0][1],rows[0][2]


def prune_verified(store, identity, require_scaler=False, best=None):
    """Оставляем две последние проверенные копии и лучшую. Иные серии не трогаем."""
    rows=verified(store,identity,require_scaler)
    keep={p.name for _,p,_ in rows[:2]}
    if best:
        keep.add(Path(best).name)
    root=store.resolve()
    for _,p,_ in rows:
        if p.name not in keep and p.resolve().parent==root and CHECKPOINT.fullmatch(p.name):
            shutil.rmtree(p)


def reconcile_metrics(path, step):
    """Не теряем журнал попытки после шага возобновления и не смешиваем серии."""
    if not path.exists():
        return
    original=path.read_bytes()
    kept=[]
    invalid=False
    for line in original.splitlines():
        try:
            row=json.loads(line)
            if int(row["step"])<=step:
                kept.append(row)
            else:
                invalid=True
        except (ValueError,TypeError,KeyError):
            invalid=True
    if not invalid:
        return
    backup=path.with_name(f"metrics_before_resume_{uuid.uuid4().hex[:12]}.jsonl")
    backup.write_bytes(original)
    if backup.read_bytes()!=original:
        raise OSError("Не удалось сохранить прежний журнал")
    tmp=path.with_suffix(".resume.tmp")
    tmp.write_text("".join(json.dumps(row,ensure_ascii=False)+"\n" for row in kept),encoding="utf-8")
    tmp.replace(path)


def ensure_best_checkpoint(directory,state,store,identity,require_scaler=False):
    """Trainer должен видеть сохранённую лучшую модель по исходному пути."""
    best=state.get("best_model_checkpoint")
    if not best:return
    target=directory/"checkpoints"/Path(best).name
    if Path(best).resolve()!=target.resolve():
        raise ValueError("Каталог серии перенесён; восстановите первоначальный путь")
    copy=store/target.name
    verify_checkpoint(copy,identity,require_scaler)
    if target.exists() and _files(target)==_files(copy):
        return
    target.parent.mkdir(exist_ok=True,parents=True)
    pending=target.parent/f".restore-{target.name}-{uuid.uuid4().hex}"
    shutil.copytree(copy,pending)
    if _files(pending)!=_files(copy):
        raise OSError("Копия лучшего checkpoint не прошла сверку")
    if target.exists():
        # Сохраняем повреждённый или неполный оригинал отдельно, не удаляем.
        target.replace(target.with_name(f".quarantine-{target.name}-{uuid.uuid4().hex}"))
    pending.replace(target)


def publish_adapter(directory,model,tokenizer):
    target=directory/"lora"
    if target.exists():
        raise FileExistsError("Адаптер эксперимента уже существует")
    tmp=directory/f".pending-lora-{uuid.uuid4().hex}"
    model.save_pretrained(tmp)
    tokenizer.save_pretrained(tmp)
    required=("adapter_config.json","tokenizer_config.json")
    for name in required:
        if not (tmp/name).is_file() or (tmp/name).stat().st_size==0:
            raise ValueError(f"Нет файла итогового адаптера {name}")
    if not any((tmp/name).is_file() and (tmp/name).stat().st_size>0 for name in ("adapter_model.safetensors","adapter_model.bin")):
        raise ValueError("Веса итогового адаптера не сохранены")
    files=_files(tmp)
    write_json(tmp/MANIFEST,{"files":files})
    tmp.replace(target)
    if _files(target)!=files:
        raise OSError("Сохранённый адаптер повреждён")
    return files
