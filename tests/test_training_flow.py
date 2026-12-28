import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.eval.compare_runs import tasks, validate
from src.train import train_all as vp


class TrainingFlow(unittest.TestCase):
    def test_artifacts_with_simulated_gpu(self):
        modules = {
            name: MagicMock()
            for name in (
                "torch",
                "unsloth",
                "unsloth.chat_templates",
                "datasets",
                "trl",
            )
        }
        modules["google.colab"] = modules["matplotlib"] = None
        fast = modules["unsloth"].FastLanguageModel
        model, tokenizer = MagicMock(), MagicMock()
        def save_model(path):
            path.mkdir(parents=True,exist_ok=True)
            (path/"adapter_config.json").write_text("{}")
            (path/"adapter_model.safetensors").write_bytes(b"fixture")
        def save_tokenizer(path):
            (path/"tokenizer_config.json").write_text("{}")
        model.save_pretrained.side_effect=save_model
        tokenizer.save_pretrained.side_effect=save_tokenizer
        fast.from_pretrained.return_value = (model, tokenizer)
        fast.get_peft_model.return_value = model
        modules["unsloth.chat_templates"].get_chat_template.return_value = tokenizer
        tokenizer.decode.return_value = "stub"
        tokenizer.apply_chat_template.side_effect = lambda chat, **kw: (
            chat[-1]["content"] if kw.get("tokenize") is False else MagicMock()
        )
        trainer = MagicMock()
        modules["unsloth.chat_templates"].train_on_responses_only.return_value = trainer
        trainer.train.return_value.metrics = {"train_runtime": 60}
        trainer.state.log_history = [{"eval_loss": 1.0}]
        modules["transformers"] = MagicMock()
        modules["transformers"].TrainerCallback = object
        modules["torch"].cuda.get_device_name.return_value = "test"
        modules["torch"].cuda.max_memory_allocated.return_value = 1024
        with (
            tempfile.TemporaryDirectory() as d,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = Path(d) / "test"
            with (
                patch.dict(sys.modules, modules),
                patch.object(vp, "version", return_value="stub"),
            ):
                corpus = vp.prepare("github")
                network = vp.load_model("test")
                vp.evaluate(network, corpus, result, "base")
                vp.evaluate(network, corpus, result, "base")
                self.assertEqual(model.generate.call_count, 36)
                vp.train(network, corpus, result)
                vp.evaluate(network, corpus, result, "tuned")
            model.save_pretrained.assert_called_once()
            self.assertTrue((result/"lora"/"verified.json").is_file())
            self.assertTrue((result/"lora"/"adapter_model.safetensors").is_file())
            info = json.loads((result / "train_info.json").read_bytes())
            self.assertEqual(info["best_eval_loss"], 1.0)
            rows = json.loads((result / "answers_test.json").read_bytes())
            for row in rows:
                row.update(
                    compiled=False, correct=False, timeout=False, returncode=None
                )
            validate(rows, tasks())
            self.assertEqual(len(rows), 72)
