import inspect
import json
import tempfile
import unittest
from pathlib import Path
from src.train import train_all as vp
from src.train import resume_lr_chunks as c

BASE = {"optimizer_lrs":[.0001,.0001],"group_sizes":[2,1],"scheduler_last_lr":[.0001,.0001],
        "scheduler_base_lrs":[.0002,.0002],"scheduler_last_epoch":5,"scheduler_step_count":6}


def advanced(lr=.00012, delta=1):
    return {**BASE, "optimizer_lrs":[lr,lr], "scheduler_last_lr":[lr,lr],
            "scheduler_last_epoch":5+delta,"scheduler_step_count":6+delta}


class ChunkGuardTests(unittest.TestCase):
    def test_exact_chunk_boundaries(self):
        for start,end in ((6,25),(25,50),(300,325),(325,326)):
            self.assertEqual(c.next_target(start,326),end)
        for start,max_steps in ((5,326),(7,326),(326,326),(50,49)):
            with self.assertRaises(RuntimeError):
                c.next_target(start,max_steps)

    def test_saved_lr_is_not_previous_logged_lr(self):
        c.require_restored(BASE,dict(BASE))
        with self.assertRaises(RuntimeError):
            c.require_restored(BASE,{**BASE,"optimizer_lrs":[.00008,.00008]})
        with self.assertRaises(RuntimeError):
            c.require_restored(BASE,{**BASE,"scheduler_last_epoch":4})

    def test_actual_first_scheduler_update_required(self):
        self.assertEqual(c.advancement(BASE,advanced(),1,first=True)["scheduler_updates"],1)
        with self.assertRaises(RuntimeError):
            c.advancement(BASE,BASE,1,first=True)

    def test_later_skipped_scheduler_advances_reported_not_fabricated(self):
        report = c.advancement(BASE,advanced(.00014,18),19)
        self.assertEqual(report,{"global_steps":19,"scheduler_updates":18,"steps_without_scheduler_advance":1})
        with self.assertRaises(RuntimeError):
            c.advancement(BASE,advanced(.00014,20),19)
        with self.assertRaises(RuntimeError):
            c.advancement(BASE,{**advanced(.00014,18),"scheduler_step_count":7},19)

    def test_all_groups_and_live_scheduler_agree(self):
        groups = [{"lr":.0001,"params":[1,2]}, {"lr":.0001,"params":[3]}]
        schedule = {"_last_lr":[.0001,.0001],"base_lrs":[.0002,.0002],"last_epoch":5,"_step_count":6}
        c.require_restored(BASE,c.lr_state(groups,schedule))
        groups[1]["lr"] = .00008
        with self.assertRaises(RuntimeError):
            c.lr_state(groups,schedule)

    def test_legacy_proof_requires_restored_and_real_update(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)/"resume_proof_6_test.json"
            record = {"compatibility":{"schema":"vp-resume-lr-compat-v1","shim_sha256":c.LEGACY_SHIM,
                       "run_config_sha256":"identity","initial_code_revision":c.BASE_REVISION},
                       "previous_step":5,"restored_step":5,"first_step":6,"saved_lr_state":BASE,
                       "restored_lr_state":BASE,"before_optimizer_update_lr_state":BASE,
                       "after_optimizer_update_lr_state":advanced()}
            p.write_text(json.dumps(record))
            self.assertEqual(c.parent_lineage(Path(td),6,"identity","manifest",advanced(),"shim")["file"],p.name)
            record["after_optimizer_update_lr_state"]=BASE
            p.write_text(json.dumps(record))
            with self.assertRaises(RuntimeError):
                c.parent_lineage(Path(td),6,"identity","manifest",advanced(),"shim")

    def test_previous_target_receipt_must_match_manifest_and_effective_shim(self):
        with tempfile.TemporaryDirectory() as td:
            record={"schema":c.SCHEMA,"shim_sha256":"shim","run_config_sha256":"identity",
                    "target_step":25,"target_manifest_sha256":"manifest","initial_code_revision":c.BASE_REVISION,
                    "target_lr_state":advanced(.0002,20)}
            p=Path(td)/"resume_chunk_verified_25_test.json"
            p.write_text(json.dumps(record))
            self.assertEqual(c.parent_lineage(Path(td),25,"identity","manifest",record["target_lr_state"],"shim")["file"],p.name)
            for changed_manifest,changed_shim in (("bad","shim"),("manifest","bad")):
                with self.assertRaises(RuntimeError):
                    c.parent_lineage(Path(td),25,"identity",changed_manifest,record["target_lr_state"],changed_shim)

    def test_exact_legacy_runner_compiles_without_changing_training_config(self):
        old=inspect.getsource(vp.train)
        new=c.patched_source(old)
        self.assertIn("_compat_target(verified",new)
        self.assertIn("def on_pre_optimizer_step",new)
        self.assertIn("identity=configure_run(directory,config,resume)",new)
        compile(new,"fixture","exec")
        with self.assertRaises(RuntimeError):
            c.patched_source(old.replace("previous_logged_lr=expected,restored_lr=current","bad"))


if __name__ == "__main__":
    unittest.main()
