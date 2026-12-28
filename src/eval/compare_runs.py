"""Сводка по полным проверенным прогонам v3."""
import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PARAMS = ("model", "epochs", "lr", "lora_rank", "max_seq_length", "seed", "use_legacy",
          "revision", "packages")


def tasks():
    benchmark = json.loads((ROOT / "results/benchmark_v2.json").read_bytes())
    algorithms = (ROOT / "data/dataset/algorithms.jsonl").read_bytes().splitlines()
    result = {("benchmark", r["id"]): r for r in benchmark}
    for line in algorithms[7::8]:
        r = json.loads(line)
        result["held_out_algorithm", r["id"]] = r
    return result


def validate(rows, expected):
    seen = set()
    for row in rows:
        key = row["kind"], row["id"]
        full = row["model"], key
        if full in seen or key not in expected or row["model"] not in ("base", "tuned"):
            raise ValueError(f"Дубликат или неизвестная задача {full}")
        seen.add(full)
        task = expected[key]
        field = "expected_numbers" if key[0] == "benchmark" else "expected_output"
        if any(row.get(k, "") != task.get(k, "") for k in ("instruction", "stdin", field)):
            raise ValueError(f"Изменено условие или эталон {full}")
        if any(type(row[k]) is not bool for k in ("compiled", "correct", "timeout")):
            raise ValueError(f"Некорректный статус {full}")
        if row["correct"] and (not row["compiled"] or row["timeout"] or row["returncode"] != 0):
            raise ValueError(f"Противоречивый результат {full}")
    if len(seen) != 2 * len(expected):
        raise ValueError("Нужны все ответы base и tuned")


def compare(directories):
    expected = tasks()
    runs = {}
    params = None
    for directory in directories:
        info = json.loads((directory / "train_info.json").read_bytes())
        mode = info["data_mode"]
        current = [info[k] for k in PARAMS]
        current += [info["sha256"][name] for name in
                    ("algorithms", "github_code", "textbook_code", "textbook_pairs")]
        if params is not None and current != params:
            raise ValueError(f"Различаются параметры, версии или данные в {directory}")
        params = current
        reports = list(directory.glob("answers_*_checked.json"))
        if len(reports) != 1 or mode in runs:
            raise ValueError(f"Нужен один отчёт на режим в {directory}")
        rows = json.loads(reports[0].read_bytes())
        validate(rows, expected)
        runs[mode] = rows
    if set(runs) != {"all", "github", "textbook"}:
        raise ValueError("Нужны режимы all, textbook, github")
    print("| Режим | Модель | Набор | Задач | Собрано | Верно |")
    print("|---|---|---|---:|---:|---:|")
    for mode, rows in sorted(runs.items()):
        for model in ("base", "tuned"):
            for kind in ("benchmark", "held_out_algorithm"):
                group = [r for r in rows if r["model"] == model and r["kind"] == kind]
                print(f"| {mode} | {model} | {kind} | {len(group)} | "
                      f"{sum(r['compiled'] for r in group)} | {sum(r['correct'] for r in group)} |")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", type=Path, nargs=3)
    try:
        compare(parser.parse_args().directories)
    except (ValueError, KeyError, OSError, TypeError) as error:
        parser.error(str(error))
