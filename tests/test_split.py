import json
from pathlib import Path
import unittest

from src.train.split_data import split_examples, code_key


class SplitTests(unittest.TestCase):
    def test_duplicates(self):
        rows = [({"source": "algorithms", "output": str(i) + suffix}, str(i))
                for i in range(100) for suffix in ("", "  \r\n")]
        train, valid = split_examples(rows, 42, 3)
        self.assertEqual((len(train), len(valid)), (582, 6))
        self.assertFalse(set(train) & set(valid))
        self.assertEqual((train, valid), split_examples(rows, 42, 3))

    def test_small_input(self):
        with self.assertRaises(ValueError):
            split_examples([], 1, 3)

    def test_public_data(self):
        data = Path(__file__).resolve().parents[1] / "data/dataset"
        def load(name):
            return [json.loads(line) for line in (data / (name + ".jsonl")).read_bytes().splitlines()]
        algorithms = load("algorithms")
        held = {code_key(row) for row in algorithms[7::8]}
        self.assertEqual(len(held), 11)
        for group in [algorithms, load("github_code"), load("textbook_code") + load("textbook_pairs")]:
            pairs = [(r, code_key(r)) for r in group if code_key(r) not in held and r["dialect"] != "legacy"]
            train, valid = split_examples(pairs, 3407, 3)
            self.assertFalse(set(train) & set(valid))
            self.assertFalse(held.intersection(train + valid))
