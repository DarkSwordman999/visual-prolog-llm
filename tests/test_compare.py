import unittest
from src.eval.compare_runs import tasks, validate


class Comparison(unittest.TestCase):
    def test_complete_pairs(self):
        expected = tasks()
        self.assertEqual(len(expected), 36)
        rows = [dict(task, kind=kind, model=model, compiled=True, correct=True,
                     timeout=False, returncode=0)
                for (kind, _), task in expected.items() for model in ("base", "tuned")]
        validate(rows, expected)
        for invalid in [rows[:-1], rows + rows[:1], rows[1:] + [dict(rows[0], returncode=1)],
                        rows[1:] + [dict(rows[0], instruction="changed")]]:
            with self.assertRaises(ValueError):
                validate(invalid, expected)
