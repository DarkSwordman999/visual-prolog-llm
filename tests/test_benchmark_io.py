import unittest

from src.eval.benchmark_io import attach, requests


class BenchmarkIO(unittest.TestCase):
    def test_prompts(self):
        items = requests("system")
        self.assertEqual(len(items), 25)
        for item in items:
            self.assertEqual(set(item), {"id", "messages"})
            self.assertEqual([m["role"] for m in item["messages"]], ["system", "user"])
        rows = [dict(id=t["id"], answer="test", expected_numbers=[-999]) for t in items]
        self.assertEqual(attach(rows, "test")[0]["expected_numbers"], [2550])
        with self.assertRaises(ValueError):
            attach(rows[:-1], "test")
