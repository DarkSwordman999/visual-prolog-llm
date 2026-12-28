"""Сводка обучения по журналам Trainer, включая незавершённые запуски."""

import argparse
import csv
import json
import math
from pathlib import Path
from statistics import mean

FIELDS = [
    "run",
    "epoch",
    "step",
    "logged_steps",
    "mean_step_loss",
    "eval_loss",
    "learning_rate",
    "max_grad_norm",
    "elapsed_s",
    "peak_gpu_bytes",
    "best_so_far",
]


def summarize(events, run):
    losses, gradients = [], []
    best = math.inf
    previous = -1
    lr = None
    last = None

    def summary(event):
        return dict(
            run=run,
            epoch=event["epoch"],
            step=event["step"],
            logged_steps=len(losses),
            mean_step_loss=mean(losses) if losses else None,
            eval_loss=event.get("eval_loss"),
            learning_rate=lr,
            max_grad_norm=max(gradients, default=None),
            elapsed_s=event.get("elapsed_s"),
            peak_gpu_bytes=event.get("peak_gpu_bytes"),
            best_so_far=best if math.isfinite(best) else None,
        )

    for event in events:
        if event["step"] < previous:
            raise ValueError(f"{run}: нарушена последовательность шагов")
        for key in ("loss", "eval_loss", "grad_norm", "learning_rate"):
            if key in event and not math.isfinite(event[key]):
                raise ValueError(
                    f"{run}: {key} на шаге {event['step']} не является конечным числом"
                )
        if "loss" in event:
            if event["step"] == previous:
                raise ValueError(f"{run}: повтор шага {previous}")
            losses.append(event["loss"])
            lr = event.get("learning_rate")
            if "grad_norm" in event:
                gradients.append(event["grad_norm"])
            last = event
        if "eval_loss" in event:
            best = min(best, event["eval_loss"])
            yield summary(event)
            losses.clear()
            gradients.clear()
        previous = event["step"]
    if losses:
        yield summary(last)


def read_events(directory):
    path = directory / "metrics.jsonl"
    if path.exists():
        return [
            json.loads(line) for line in path.read_bytes().splitlines() if line.strip()
        ]
    return json.loads((directory / "train_info.json").read_bytes())["log"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, nargs="+")
    parser.add_argument("-o", type=Path, default=Path("epochs.csv"))
    args = parser.parse_args()
    rows = []
    for directory in args.runs:
        series = list(summarize(read_events(directory), str(directory)))
        if not series:
            parser.error(f"{directory}: нет метрик")
        rows.extend(series)
    with args.o.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
