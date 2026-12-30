import inspect
import unittest
from types import SimpleNamespace
from src.train import train_all as vp
from src.train.resume_lr_compat import lr_state, live_state, patched_source, require_restored, require_advanced


class ResumeLRCompatibility(unittest.TestCase):
    def groups(self, lr):
        return [{"lr": lr, "params": [i]} for i in range(2)]

    def scheduler(self, lr, step):
        return {"_last_lr": [lr, lr], "base_lrs": [.0002, .0002],
                "last_epoch": step, "_step_count": step+1}

    def test_previous_logged_lr_not_next(self):
        # Actual observed 5.24.1 semantics, fixture primitives only.
        saved = lr_state(self.groups(.0001), self.scheduler(.0001, 5))
        self.assertNotEqual(.00008, saved["optimizer_lrs"][0])
        require_restored(saved, lr_state(self.groups(.0001), self.scheduler(.0001, 5)))
        with self.assertRaises(RuntimeError):
            require_restored(saved, lr_state(self.groups(.00008), self.scheduler(.00008, 5)))

    def test_all_groups_and_scheduler_must_match(self):
        saved = lr_state(self.groups(.0001), self.scheduler(.0001, 5))
        with self.assertRaises(RuntimeError):
            lr_state([{"lr": .0001, "params": [0]}, {"lr": .00008, "params": [1]}],
                     self.scheduler(.0001, 5))
        with self.assertRaises(RuntimeError):
            require_restored(saved, lr_state(self.groups(.0001), self.scheduler(.0001, 4)))

    def test_absent_callback_state_fails_closed(self):
        with self.assertRaises(RuntimeError):
            live_state({})

    def test_scheduler_advance_needed(self):
        saved = lr_state(self.groups(.0001), self.scheduler(.0001, 5))
        require_advanced(saved, lr_state(self.groups(.00012), self.scheduler(.00012, 6)))
        with self.assertRaises(RuntimeError):
            require_advanced(saved, saved)

    def test_patch_of_exact_legacy_function_compiles(self):
        original = inspect.getsource(vp.train)
        patched = patched_source(original)
        self.assertIn('def on_pre_optimizer_step', patched)
        self.assertIn('_compat_guard("restored"', patched)
        self.assertIn('_compat_guard("advanced"', patched)
        self.assertIn('identity=configure_run(directory,config,resume)', patched)
        compile(patched, "fixture", "exec")
        with self.assertRaises(RuntimeError):
            patched_source(original.replace("previous_logged_lr=expected,restored_lr=current", "altered"))


if __name__ == "__main__":
    unittest.main()
