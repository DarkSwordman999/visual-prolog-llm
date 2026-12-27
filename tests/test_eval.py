import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/eval"))
import check_answers
import vp_check


class Evaluation(unittest.TestCase):
    def test_build_timeout(self):
        with patch.object(vp_check, "VIP_BUILDER", Path(sys.executable)), patch.object(
            subprocess, "run", side_effect=subprocess.TimeoutExpired("build", 300)
        ):
            result = vp_check.check("")
        self.assertTrue(result.timeout)
        self.assertFalse(result.compiled)

    def test_scoring(self):
        rows = [{"answer": "~~~", "expected_numbers": [42], "correct": True} for _ in range(4)]
        rows.append({"answer": "x", "expected_output": ""})
        results = [vp_check.Result(True, "Ответ 42", returncode=0),
                   vp_check.Result(True, "42", returncode=1),
                   vp_check.Result(True, "42", timeout=True),
                   vp_check.Result(True, "42 1", returncode=0),
                   vp_check.Result(True, "", returncode=0)]
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            path = Path(d) / "answers.json"
            path.write_text(json.dumps(rows), encoding="utf8")
            with patch.object(sys, "argv", ["check", str(path)]), patch.object(
                check_answers, "check", side_effect=results
            ), patch.object(check_answers, "WORKERS", 1):
                self.assertEqual(check_answers.main(), 1)
            report = json.loads(path.with_name("answers_checked.json").read_text("utf8"))
            self.assertEqual([r["correct"] for r in report], [True, False, False, False, True])
