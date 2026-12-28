"""Подготовка запросов и привязка полученных ответов к эталонам v2."""

import argparse
import json
from pathlib import Path

if __package__:
    from .compare_models import TASKS
else:
    from compare_models import TASKS


def requests(system):
    return [
        {
            "id": key,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": task["instruction"]},
            ],
        }
        for key, task in TASKS.items()
    ]


def attach(rows, model):
    answers = {}
    for row in rows:
        key = row["id"]
        if key in answers or key not in TASKS or not isinstance(row["answer"], str):
            raise ValueError(f"Некорректная запись {key}")
        task = TASKS[key]
        answers[key] = dict(
            model_id=model,
            model="external",
            kind="benchmark",
            id=key,
            category=task["category"],
            instruction=task["instruction"],
            stdin=task.get("stdin", ""),
            expected_numbers=task["expected_numbers"],
            answer=row["answer"],
            seconds=row.get("seconds"),
            output_tokens=row.get("output_tokens"),
        )
    if answers.keys() != TASKS.keys():
        raise ValueError(f"Нет ответов: {sorted(TASKS.keys() - answers.keys())}")
    return [answers[key] for key in TASKS]


if __name__ == "__main__":
    from src.train.train_all import SYSTEM

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--answers", type=Path)
    parser.add_argument("--model")
    parser.add_argument("-o", type=Path, required=True)
    args = parser.parse_args()
    if bool(args.answers) != bool(args.model):
        parser.error("--answers и --model указываются вместе")
    data = (
        attach(json.loads(args.answers.read_bytes()), args.model)
        if args.answers
        else requests(SYSTEM)
    )
    with args.o.open("x", encoding="utf8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
