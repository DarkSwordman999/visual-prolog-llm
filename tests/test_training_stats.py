import unittest
from src.eval.training_stats import summarize


class TrainingStats(unittest.TestCase):
    def test_partial_epoch(self):
        rows = list(
            summarize(
                [
                    dict(step=1, epoch=0.5, loss=3, grad_norm=4),
                    dict(step=2, epoch=1, loss=1, grad_norm=2),
                    dict(step=2, epoch=1, eval_loss=1.5),
                    dict(step=3, epoch=1.5, loss=0.7),
                ],
                "test",
            )
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["mean_step_loss"], 2)
        self.assertEqual(rows[0]["max_grad_norm"], 4)
        self.assertEqual(rows[1]["best_so_far"], 1.5)
        self.assertIsNone(rows[1]["eval_loss"])

    def test_invalid_steps(self):
        start = dict(step=1, epoch=0.5, loss=2)
        for other in [
            start,
            dict(start, step=0),
            dict(start, step=2, loss=float("nan")),
        ]:
            with self.assertRaises(ValueError):
                list(summarize([start, other], "test"))
