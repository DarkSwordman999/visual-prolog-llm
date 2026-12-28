import unittest
from src.eval.training_stats import merge_history, summarize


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

    def test_gap_recovery(self):
        history = [dict(step=i, epoch=i / 3, loss=1 / i) for i in range(1, 4)]
        events = [history[0], dict(history[2], elapsed_s=42)]
        self.assertEqual(list(summarize(events, "test"))[0]["missing_steps"], 1)
        merged = merge_history(history, events)
        self.assertEqual(merged[-1]["elapsed_s"], 42)
        self.assertNotIn("elapsed_s", merged[1])
        self.assertEqual(list(summarize(merged, "test"))[0]["missing_steps"], 0)
        with self.assertRaises(ValueError):
            merge_history(history, [dict(history[0], loss=3)])
