import json
from pathlib import Path
import tempfile
import unittest

from src.eval.compare_models import TASKS, compare, summarize


class ModelComparison(unittest.TestCase):
    def setUp(self):
        self.rows = [
            dict(
                t,
                model_id="test",
                model="base",
                kind="benchmark",
                output=" ".join(map(str, t["expected_numbers"])),
                answer="test",
                timeout=False,
                compiled=True,
                correct=True,
                returncode=0,
            )
            for t in TASKS.values()
        ]

    def test_pairs(self):
        tuned = [dict(r, model="tuned") for r in reversed(self.rows)]
        tuned[0].update(timeout=True, correct=False, returncode=None)
        self.rows[0].update(output="", correct=False)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "checked.json"
            p.write_text(json.dumps(self.rows + tuned), encoding="utf8")
            (pair,) = compare([p])["pairs"]
            self.assertEqual(len(pair["both"]), 23)
            self.assertEqual(pair["only_right"], [self.rows[0]["id"]])
            self.assertEqual(pair["only_left"], [tuned[0]["id"]])

    def test_invalid_series(self):
        for rows in [
            self.rows[:-1],
            self.rows * 2,
            [dict(self.rows[0], stdin="changed")] + self.rows[1:],
            [dict(self.rows[0], output="")] + self.rows[1:],
        ]:
            with self.assertRaises(ValueError):
                summarize(rows)
