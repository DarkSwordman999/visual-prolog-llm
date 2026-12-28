"""Детерминированное разбиение по коду ответа до повторения алгоритмов."""
import math
import random


def code_key(row):
    return "\n".join(line.rstrip() for line in row["output"].strip().splitlines())


def split_examples(pairs, seed, repeat):
    if repeat < 1:
        raise ValueError("VP_ALGO_REPEAT должен быть положительным")
    keys = sorted({code_key(row) for row, _ in pairs})
    if len(keys) < 2:
        raise ValueError("После фильтрации нужно хотя бы два различных решения")
    rng = random.Random(seed)
    validation = set(rng.sample(keys, math.ceil(len(keys) * 0.03)))
    train, test = [], []
    for row, text in pairs:
        if code_key(row) in validation:
            test.append(text)
        else:
            train.extend([text] * (repeat if row.get("source") == "algorithms" else 1))
    rng.shuffle(train)
    return train, test
