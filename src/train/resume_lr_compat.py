"""One-way, fail-closed LR callback compatibility for the verified 090b48c runner.

No checkpoint files, run_config, weights, optimizer or scheduler are modified by
this shim. The only runner override changes LR *verification*, not LR itself.
The original file remains the initial run identity; effective runner hashes
and all saved/restored LR evidence are recorded alongside each resume proof.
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
SCHEMA = "vp-resume-lr-compat-v1"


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


def require_advanced(expected, actual):
    if (actual["scheduler_last_epoch"] != expected["scheduler_last_epoch"] + 1
            or actual["scheduler_step_count"] != expected["scheduler_step_count"] + 1
            or actual["group_sizes"] != expected["group_sizes"]
            or not same_rates(actual["scheduler_base_lrs"], expected["scheduler_base_lrs"])):
        raise RuntimeError("First optimizer update was not followed by the expected scheduler advance")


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
    return source


def guarded_resume(vp, network, corpus, directory, epochs=2, lr=2e-4, repeat=3, *,
                   checkpoint_every=25, expected_step=5, stop_after_steps=6):
    """Resume one verified legacy checkpoint under the corrected LR checks."""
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
        raise RuntimeError("The installed Trainer cannot verify optimizer LR before the step")
    if stop_after_steps != expected_step + 1:
        raise RuntimeError("Compatibility shim is restricted to a one-update diagnostic")
    identity = vp.digest(cfg)
    checkpoint, state = vp.latest_verified(directory/"resume_checkpoints", identity, cfg["precision"]=="fp16")
    if state["global_step"] != expected_step:
        raise RuntimeError("The latest verified checkpoint is not the selected diagnostic checkpoint")
    checkpoint_manifest_sha256 = vp.file_digest(checkpoint/"verified.json")
    opt = torch.load(checkpoint/"optimizer.pt", map_location="cpu", weights_only=True)
    sch = torch.load(checkpoint/"scheduler.pt", map_location="cpu", weights_only=True)
    if not opt.get("state"):
        raise RuntimeError("Saved optimizer state has no moments")
    saved = lr_state(opt["param_groups"], sch)
    del opt, sch
    source = inspect.getsource(vp.train)
    modified = patched_source(source)
    attestation = {
        "schema": SCHEMA, "initial_code_revision": revision,
        "initial_code_hashes": BASE_HASHES,
        "run_config_sha256": identity,
        "shim_sha256": vp.file_digest(Path(__file__)),
        "original_train_function_sha256": sha_bytes(source.encode("utf-8")),
        "effective_train_function_sha256": sha_bytes(modified.encode("utf-8")),
        "checkpoint_manifest_sha256": checkpoint_manifest_sha256,
        "source_checkpoint": checkpoint.name,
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
            require_advanced(saved, actual)
            proof["after_optimizer_update_lr_state"] = actual
        else:
            raise RuntimeError("Unrecognized compatibility stage")
        print("LR_GUARD", stage, actual, flush=True)

    # Keep the original module source on disk intact. Only the exactly verified
    # callback source is repaired in an isolated globals dictionary; its effective
    # digest is separately recorded, never represented as the initial source hash.
    namespace = dict(vars(vp), _compat_guard=guard)
    exec(compile(modified, f"<{SCHEMA}>", "exec"), namespace)
    return namespace["train"](network, corpus, directory, epochs, lr, repeat, resume=True,
                              checkpoint_every=checkpoint_every, stop_after_steps=stop_after_steps)
