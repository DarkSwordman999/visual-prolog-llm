"""Conservative bounded continuation for the exact legacy 090b48c QLoRA run.

Stand-alone verifier: no LR/state assignment, no run_config migration, no
modification of the original runner. A single chunk reaches the next scheduled
checkpoint or final step, with an explicit target-manifest receipt.
"""
import hashlib
import inspect
import json
import math
import subprocess
from pathlib import Path

BASE_REVISION = "090b48c51a1bf8e04db73c3babac682b9d387070"
BASE_HASHES = {
    "train_all.py": "ed42c9763722f8bf57dea33949122f99d42248bd6376e6b9656b68e6ed9c457e",
    "split_data.py": "4eba3fd3012e71fd5c2051d511ea30f2ed9a38ff5a5a5300383c2c8b416a1777",
    "checkpoints.py": "a4847a4fed8bc3e8ede345943e52af34bc84cde8aecd4816debb4f8a45b8207c",
}
LEGACY_SHIM = "641f2e183cb303c5fa8104a840e65a7ff9b02db405840eb2d92a8e88499992b8"
SCHEMA = "vp-resume-lr-compat-v2-bounded"
PERIOD = 25


def sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def number(value):
    v = float(value)
    if not math.isfinite(v) or v < 0:
        raise RuntimeError("Invalid LR in saved/restored state")
    return v


def same_rates(a, b):
    return len(a) == len(b) and all(math.isclose(x, y, rel_tol=1e-12, abs_tol=1e-15) for x, y in zip(a, b))


def lr_state(groups, scheduler):
    if not groups:
        raise RuntimeError("Missing optimizer groups")
    rates = [number(g["lr"]) for g in groups]
    sizes = [len(g["params"]) for g in groups]
    if not any(sizes):
        raise RuntimeError("Missing optimizer parameter groups")
    last = [number(x) for x in scheduler["_last_lr"]]
    bases = [number(x) for x in scheduler["base_lrs"]]
    epoch, counter = scheduler["last_epoch"], scheduler["_step_count"]
    if type(epoch) is not int or type(counter) is not int or epoch < 0 or counter < 1:
        raise RuntimeError("Invalid scheduler counters")
    if len(bases) != len(rates) or not same_rates(rates, last):
        raise RuntimeError("Optimizer and scheduler LR disagree")
    return {"optimizer_lrs": rates, "group_sizes": sizes, "scheduler_last_lr": last,
            "scheduler_base_lrs": bases, "scheduler_last_epoch": epoch, "scheduler_step_count": counter}


def same_state(a, b):
    for k in ("optimizer_lrs", "scheduler_last_lr", "scheduler_base_lrs"):
        if not same_rates(a[k], b[k]):
            return False
    return all(a[k] == b[k] for k in ("group_sizes", "scheduler_last_epoch", "scheduler_step_count"))


def live_state(kwargs):
    optimizer, scheduler = kwargs.get("optimizer"), kwargs.get("lr_scheduler")
    if optimizer is None or scheduler is None:
        raise RuntimeError("Trainer callbacks did not expose restored optimizer/scheduler")
    return lr_state(optimizer.param_groups, scheduler.state_dict())


def require_restored(expected, actual):
    if not same_state(expected, actual):
        raise RuntimeError(f"Restored optimizer/scheduler differs: saved={expected}, actual={actual}")


def advancement(expected, actual, global_delta, *, first=False):
    """Scheduler increments count successful scheduling; AMP can skip later updates."""
    delta = actual["scheduler_last_epoch"] - expected["scheduler_last_epoch"]
    counter_delta = actual["scheduler_step_count"] - expected["scheduler_step_count"]
    if (delta != counter_delta or not 1 <= delta <= global_delta or (first and delta != 1)
            or actual["group_sizes"] != expected["group_sizes"]
            or not same_rates(actual["scheduler_base_lrs"], expected["scheduler_base_lrs"])):
        raise RuntimeError("Unexpected scheduler advance across the chunk")
    return {"global_steps": global_delta, "scheduler_updates": delta,
            "steps_without_scheduler_advance": global_delta - delta}


def next_target(start, max_steps):
    if type(start) is not int or type(max_steps) is not int or not 6 <= start < max_steps:
        raise RuntimeError("Invalid continuation range")
    if start != 6 and start % PERIOD != 0:
        raise RuntimeError("Resume point is not a proven chunk boundary")
    return min(max_steps, (start // PERIOD + 1) * PERIOD)


def parent_lineage(directory, step, identity, manifest_sha, saved, shim_sha):
    """Prove checkpoint-6's v1 recovery, or a previous v2 target manifest receipt."""
    if step == 6:
        paths = list(directory.glob("resume_proof_6_*.json"))
        matches = []
        for p in paths:
            record = json.loads(p.read_text(encoding="utf-8"))
            comp = record.get("compatibility", {})
            if comp.get("schema") != "vp-resume-lr-compat-v1":
                continue
            if (comp.get("shim_sha256") != LEGACY_SHIM or comp.get("run_config_sha256") != identity
                    or comp.get("initial_code_revision") != BASE_REVISION
                    or (record.get("previous_step"), record.get("restored_step"), record.get("first_step")) != (5,5,6)):
                continue
            try:
                require_restored(record["saved_lr_state"], record["restored_lr_state"])
                require_restored(record["saved_lr_state"], record["before_optimizer_update_lr_state"])
                advancement(record["saved_lr_state"], record["after_optimizer_update_lr_state"], 1, first=True)
                require_restored(saved, record["after_optimizer_update_lr_state"])
            except (KeyError, TypeError, ValueError, RuntimeError):
                continue
            matches.append(p)
    else:
        matches = []
        for p in directory.glob(f"resume_chunk_verified_{step}_*.json"):
            record = json.loads(p.read_text(encoding="utf-8"))
            if (record.get("schema") != SCHEMA or record.get("shim_sha256") != shim_sha
                    or record.get("run_config_sha256") != identity
                    or record.get("target_step") != step or record.get("target_manifest_sha256") != manifest_sha
                    or record.get("initial_code_revision") != BASE_REVISION):
                continue
            try:
                require_restored(saved, record["target_lr_state"])
            except (KeyError, TypeError, ValueError, RuntimeError):
                continue
            matches.append(p)
    if len(matches) != 1:
        raise RuntimeError(f"Expected exactly one valid parent continuation attestation; got {len(matches)}")
    p = matches[0]
    return {"file": p.name, "sha256": sha_bytes(p.read_bytes())}


def _replace(source, original, replacement):
    if source.count(original) != 1:
        raise RuntimeError("Pinned runner callback structure changed; compatibility refused")
    return source.replace(original, replacement, 1)


def patched_source(source):
    start = source.index('            optimizer=kwargs.get("optimizer")', source.index("        def on_train_begin"))
    end = source.index("        def on_step_end", start)
    old = source[start:end]
    if 'resume_state.get("log_history",[])' not in old or "previous_logged_lr=expected,restored_lr=current" not in old:
        raise RuntimeError("Unexpected original LR guard")
    source = _replace(source, old, '''            _compat_guard("restored", state, resume_checkpoint, proof, kwargs)
            proof.update(previous_step=previous, restored_step=state.global_step)

        def on_pre_optimizer_step(self,args,state,control,**kwargs):
            if resume_state is not None and "first_step" not in proof:
                _compat_guard("pre_optimizer", state, resume_checkpoint, proof, kwargs)
                write_json(directory/f"resume_guard_pre_step_{attempt}.json",proof)
            return control

''')
    source = _replace(source, '''                optimizer=kwargs.get("optimizer")
                proof.update(first_step=state.global_step,''', '''                _compat_guard("advanced", state, resume_checkpoint, proof, kwargs)
                optimizer=kwargs.get("optimizer")
                proof.update(first_step=state.global_step,''')
    source = _replace(source, '''            print("Проверена постоянная контрольная точка:",verified.name,flush=True)
''', '''            print("Проверена постоянная контрольная точка:",verified.name,flush=True)
            if resume_state is not None:
                _compat_target(verified, state, resume_checkpoint, proof, kwargs, attempt)
''')
    return source


def checkpoint_lr(torch, checkpoint):
    opt = torch.load(checkpoint/"optimizer.pt", map_location="cpu", weights_only=True)
    sch = torch.load(checkpoint/"scheduler.pt", map_location="cpu", weights_only=True)
    if not opt.get("state"):
        raise RuntimeError("Saved optimizer state has no moments")
    return lr_state(opt["param_groups"], sch)


def guarded_resume_chunk(vp, network, corpus, directory, epochs=2, lr=2e-4, repeat=3, *,
                         checkpoint_every=25, expected_step=6, stop_after_steps=25):
    """Resume one proven boundary to the next (max 25 global steps)."""
    import torch
    from transformers import TrainerCallback
    directory = Path(directory).resolve()
    src = Path(vp.__file__).resolve()
    actual_hashes = {n: sha_bytes((src.parent/n).read_bytes()) for n in BASE_HASHES}
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=vp.REPO, text=True).strip()
    cfg = json.loads((directory/"run_config.json").read_text(encoding="utf-8"))
    if revision != BASE_REVISION or cfg.get("code_revision") != BASE_REVISION:
        raise RuntimeError("Compatibility requires the exact pinned original code revision")
    if actual_hashes != BASE_HASHES or cfg.get("training_code_hashes") != BASE_HASHES:
        raise RuntimeError("Compatibility requires all three original code hashes")
    if cfg.get("packages",{}).get("transformers") != "5.24.1":
        raise RuntimeError("Only verified Transformers 5.24.1 callback semantics are supported")
    if not callable(getattr(TrainerCallback, "on_pre_optimizer_step", None)):
        raise RuntimeError("Trainer cannot verify optimizer LR before the step")
    if checkpoint_every != PERIOD or cfg.get("checkpoint_every") != PERIOD:
        raise RuntimeError("Original checkpoint interval must remain unchanged")
    identity = vp.digest(cfg)
    scaler = cfg["precision"] == "fp16"
    store = directory/"resume_checkpoints"
    checkpoint, state = vp.latest_verified(store, identity, scaler)
    if state["global_step"] != expected_step or stop_after_steps != next_target(expected_step, state["max_steps"]):
        raise RuntimeError("Resume source/target are not adjacent verified chunk boundaries")
    manifest_sha = vp.file_digest(checkpoint/"verified.json")
    saved = checkpoint_lr(torch, checkpoint)
    shim_sha = vp.file_digest(Path(__file__))
    parent = parent_lineage(directory, expected_step, identity, manifest_sha, saved, shim_sha)
    source = inspect.getsource(vp.train)
    modified = patched_source(source)
    attestation = {
        "schema": SCHEMA, "initial_code_revision": revision, "initial_code_hashes": BASE_HASHES,
        "run_config_sha256": identity, "shim_sha256": shim_sha,
        "original_train_function_sha256": sha_bytes(source.encode("utf-8")),
        "effective_train_function_sha256": sha_bytes(modified.encode("utf-8")),
        "checkpoint_manifest_sha256": manifest_sha, "source_checkpoint": checkpoint.name,
        "source_step": expected_step, "target_step": stop_after_steps, "parent_attestation": parent,
        "transformers": cfg["packages"]["transformers"],
        "note": "The original run_config identifies the initial run; this attestation identifies the effective resume callback."
    }
    prev_logged = [x["learning_rate"] for x in state.get("log_history", [])
                   if x.get("step") == expected_step and "learning_rate" in x]
    if not prev_logged:
        raise RuntimeError("No previous step learning-rate log")
    previous_logged = number(prev_logged[-1])

    def guard(stage, current_state, actual_checkpoint, proof, kwargs):
        if Path(actual_checkpoint).resolve() != checkpoint.resolve():
            raise RuntimeError("Runner elected a different verified checkpoint")
        actual = live_state(kwargs)
        if stage in ("restored", "pre_optimizer"):
            if current_state.global_step != expected_step:
                raise RuntimeError("Restored global_step differs before first update")
            require_restored(saved, actual)
            if stage == "restored":
                proof.update(compatibility=attestation, saved_lr_state=saved, restored_lr_state=actual,
                             previous_logged_lr=previous_logged, restored_lr=actual["optimizer_lrs"][0])
            else:
                if proof.get("restored_lr_state") is None:
                    raise RuntimeError("Missing successful on_train_begin check")
                proof["before_optimizer_update_lr_state"] = actual
        elif stage == "advanced":
            if current_state.global_step != expected_step + 1 or "before_optimizer_update_lr_state" not in proof:
                raise RuntimeError("First update did not pass the pre-optimizer guard")
            advancement(saved, actual, 1, first=True)
            proof["after_optimizer_update_lr_state"] = actual
        else:
            raise RuntimeError("Unrecognized compatibility stage")
        print("LR_GUARD", stage, actual, flush=True)

    receipts = []
    def target_receipt(verified, current_state, actual_checkpoint, proof, kwargs, attempt):
        if current_state.global_step != stop_after_steps:
            # There are no scheduled intermediate checkpoints inside a bounded chunk.
            raise RuntimeError("Unexpected save before the the target boundary")
        if Path(actual_checkpoint).resolve() != checkpoint.resolve() or proof.get("first_step") != expected_step + 1:
            raise RuntimeError("Missing proven first update before saving target")
        durable, saved_state = vp.latest_verified(store, identity, scaler)
        if durable.resolve() != Path(verified).resolve() or saved_state["global_step"] != stop_after_steps:
            raise RuntimeError("Latest verified target checkpoint mismatch")
        end_state = checkpoint_lr(torch, durable)
        require_restored(end_state, live_state(kwargs))
        counts = advancement(saved, end_state, stop_after_steps - expected_step)
        first = directory/f"resume_proof_{expected_step+1}_{attempt}.json"
        if json.loads(first.read_text(encoding="utf-8")) != proof:
            raise RuntimeError("First update proof changed before checkpoint receipt")
        receipt = {
            **attestation, "source_manifest_sha256": manifest_sha,
            "target_manifest_sha256": vp.file_digest(durable/"verified.json"),
            "target_checkpoint": durable.name, "target_lr_state": end_state,
            "first_update_proof": {"file": first.name, "sha256": vp.file_digest(first)},
            **counts,
        }
        receipt_file = directory/f"resume_chunk_verified_{stop_after_steps}_{attempt}.json"
        if receipt_file.exists():
            if json.loads(receipt_file.read_text(encoding="utf-8")) != receipt:
                raise RuntimeError("Refusing to overwrite an inconsistent chunk receipt")
        else:
            vp.write_json(receipt_file, receipt)
        receipts.append(receipt_file)
        print("VERIFIED_CHUNK", durable.name, counts, receipt_file.name, flush=True)

    namespace = dict(vars(vp), _compat_guard=guard, _compat_target=target_receipt)
    exec(compile(modified, f"<{SCHEMA}>", "exec"), namespace)
    info = namespace["train"](network, corpus, directory, epochs, lr, repeat, resume=True,
                              checkpoint_every=checkpoint_every, stop_after_steps=stop_after_steps)
    if not receipts:
        raise RuntimeError("Training returned without a verified chunk receipt")
    final, final_state = vp.latest_verified(store, identity, scaler)
    if final_state["global_step"] != stop_after_steps:
        raise RuntimeError("Training returned without the selected verified target")
    receipt = json.loads(receipts[-1].read_text(encoding="utf-8"))
    if receipt["target_manifest_sha256"] != vp.file_digest(final/"verified.json"):
        raise RuntimeError("Final target manifest changed after receipt")
    return info
