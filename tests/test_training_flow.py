import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from src.eval.compare_runs import tasks, validate


class TrainingFlow(unittest.TestCase):
    def test_artifacts_with_simulated_gpu(self):
        modules = {name: MagicMock() for name in
                   ("torch", "unsloth", "unsloth.chat_templates", "datasets", "trl")}
        modules["google.colab"] = modules["matplotlib"] = None
        fast = modules["unsloth"].FastLanguageModel
        model, tokenizer = MagicMock(), MagicMock()
        fast.from_pretrained.return_value = (model, tokenizer)
        fast.get_peft_model.return_value = model
        modules["unsloth.chat_templates"].get_chat_template.return_value = tokenizer
        tokenizer.decode.return_value = "stub"
        tokenizer.apply_chat_template.side_effect = lambda chat, **kw: (
            chat[-1]["content"] if kw.get("tokenize") is False else MagicMock())
        trainer = MagicMock()
        modules["unsloth.chat_templates"].train_on_responses_only.return_value = trainer
        trainer.train.return_value.metrics = {"train_runtime": 60}
        trainer.state.log_history = [{"eval_loss": 1.0}]
        script = Path(__file__).resolve().parents[1] / "src/train/train_all.py"
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            env = {"VP_OUT_DIR": d, "VP_RUN_NAME": "test", "VP_DATA_MODE": "github",
                   "VP_EVAL_BASE": "1", "VP_USE_LEGACY": "0"}
            with patch.dict(os.environ, env), patch.dict(sys.modules, modules), patch.object(
                sys, "argv", [str(script)]
            ), patch.object(sys, "path", sys.path.copy()), patch("importlib.metadata.version", return_value="stub"):
                runpy.run_path(str(script))
            result = Path(d) / "test"
            model.save_pretrained.assert_called_once_with(result / "lora")
            info = json.loads((result / "train_info.json").read_bytes())
            self.assertEqual(info["best_eval_loss"], 1.0)
            rows = json.loads((result / "answers_test.json").read_bytes())
            for row in rows:
                row.update(compiled=False, correct=False, timeout=False, returncode=None)
            validate(rows, tasks())
            self.assertEqual(len(rows), 72)
