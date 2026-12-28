"""Проверки формата checkpoint. Файлы — тестовые фикстуры, не веса модели."""
import json
import tempfile
import unittest
from pathlib import Path

from src.train.checkpoints import (
    configure_run, latest_verified, publish_checkpoint, reconcile_metrics,
    required_state, verify_checkpoint, ensure_best_checkpoint,
)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.store=self.root/"durable"
        self.config={"model":"fixture","seed":3407,"data":{"public":"hash"}}
        self.identity=configure_run(self.root,self.config,False)

    def checkpoint(self,step):
        path=self.root/"runtime"/f"checkpoint-{step}"
        path.mkdir(parents=True)
        for name in ("adapter_model.safetensors","adapter_config.json","optimizer.pt","scheduler.pt","rng_state.pth"):
            (path/name).write_bytes(b"fixture-state")
        (path/"trainer_state.json").write_text(json.dumps({"global_step":step,
            "log_history":[{"step":step,"learning_rate":0.0002}]}),encoding="utf-8")
        return path

    def test_require_complete_optimizer_scheduler_rng(self):
        path=self.checkpoint(5)
        for filename in ("optimizer.pt","scheduler.pt","rng_state.pth"):
            p=path/filename
            with self.subTest(filename=filename):
                original=p.read_bytes()
                p.unlink()
                with self.assertRaises((ValueError,FileNotFoundError)):
                    publish_checkpoint(path,self.store,self.identity)
                p.write_bytes(original)
        self.assertEqual(required_state(path,5)["global_step"],5)

    def test_resume_rejects_configuration_drift(self):
        self.assertEqual(configure_run(self.root,self.config,True),self.identity)
        with self.assertRaises(ValueError):
            configure_run(self.root,{**self.config,"seed":1},True)
        with self.assertRaises(FileExistsError):
            configure_run(self.root,self.config,False)

    def test_corrupted_latest_falls_back_to_verified_previous(self):
        a=publish_checkpoint(self.checkpoint(5),self.store,self.identity)
        b=publish_checkpoint(self.checkpoint(10),self.store,self.identity)
        self.assertEqual(latest_verified(self.store,self.identity)[0],b)
        (b/"optimizer.pt").write_bytes(b"broken")
        with self.assertRaises(ValueError):
            verify_checkpoint(b,self.identity)
        self.assertEqual(latest_verified(self.store,self.identity)[0],a)
        self.assertEqual(latest_verified(self.store,self.identity)[1]["global_step"],5)

    def test_keep_best_and_last_two_ignore_incomplete(self):
        first=publish_checkpoint(self.checkpoint(5),self.store,self.identity)
        for step in (10,15,20):
            publish_checkpoint(self.checkpoint(step),self.store,self.identity,best=str(first))
        self.assertTrue(first.exists())
        self.assertTrue((self.store/"checkpoint-15").exists())
        self.assertTrue((self.store/"checkpoint-20").exists())
        self.assertFalse((self.store/"checkpoint-10").exists())
        pending=self.store/".pending-checkpoint-25-test"
        pending.mkdir()
        (pending/"optimizer.pt").write_bytes(b"fixture")
        self.assertEqual(latest_verified(self.store,self.identity)[1]["global_step"],20)

    def test_restore_best_without_destroying_corrupted_original(self):
        original=self.root/"checkpoints"/"checkpoint-5"
        original.parent.mkdir()
        source=self.checkpoint(5)
        import shutil
        shutil.copytree(source,original)
        publish_checkpoint(source,self.store,self.identity)
        (original/"optimizer.pt").write_bytes(b"bad")
        ensure_best_checkpoint(self.root,{"best_model_checkpoint":str(original)},self.store,self.identity)
        self.assertEqual((original/"optimizer.pt").read_bytes(),b"fixture-state")
        quarantined=list(original.parent.glob(".quarantine-checkpoint-5-*"))
        self.assertEqual(len(quarantined),1)
        self.assertEqual((quarantined[0]/"optimizer.pt").read_bytes(),b"bad")

    def test_preserve_old_metric_tail_before_resume(self):
        p=self.root/"metrics.jsonl"
        initial=b'{"step":1,"loss":0.9}\n{"step":2,"loss":0.8}\n{"step":3,"loss":0.7}\ntruncated'
        p.write_bytes(initial)
        reconcile_metrics(p,2)
        kept=[json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([x["step"] for x in kept],[1,2])
        backups=list(self.root.glob("metrics_before_resume_*.jsonl"))
        self.assertEqual(len(backups),1)
        self.assertEqual(backups[0].read_bytes(),initial)


if __name__=="__main__":
    unittest.main()
