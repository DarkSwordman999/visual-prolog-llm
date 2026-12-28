"""Сравнение ответов на benchmark_v2 по результатам check_answers.py."""

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
TASKS = {
    t["id"]: t for t in json.loads((ROOT / "results/benchmark_v2.json").read_bytes())
}


def status(row, task):
    for field in ("instruction", "stdin", "expected_numbers"):
        if row[field] != task[field]:
            raise ValueError(f"{row['id']}: различается {field}")
    if not isinstance(row["answer"], str) or not isinstance(row["output"], str):
        raise ValueError("Нет текста ответа или вывода")
    if any(type(row[k]) is not bool for k in ("timeout", "compiled", "correct")):
        raise ValueError("Некорректный статус проверки")
    if row["timeout"]:
        result = "run_timeout" if row["compiled"] else "build_timeout"
    elif not row["compiled"]:
        result = "build_error"
    elif type(row["returncode"]) is not int:
        raise ValueError("Нет кода завершения")
    elif row["returncode"]:
        result = "run_error"
    else:
        numbers = re.findall(r"-?\d+", row["output"])
        result = (
            "ok" if numbers == list(map(str, task["expected_numbers"])) else "wrong"
        )
    if row["correct"] != (result == "ok"):
        raise ValueError(f"{row['id']}: статус не совпадает с выводом")
    return result


def summarize(rows):
    results = {}
    counts = Counter()
    categories = defaultdict(Counter)
    times = []
    tokens = []
    for row in rows:
        key = row["id"]
        if key in results or key not in TASKS:
            raise ValueError(f"Повтор или неизвестная задача {key}")
        task = TASKS[key]
        outcome = status(row, task)
        results[key] = outcome
        counts[outcome] += 1
        categories[task["category"]][outcome] += 1
        if row.get("seconds") is not None:
            times.append(row["seconds"])
        if row.get("output_tokens") is not None:
            tokens.append(row["output_tokens"])
    if results.keys() != TASKS.keys():
        raise ValueError(f"Пропущены задачи: {sorted(TASKS.keys() - results.keys())}")
    n = len(TASKS)
    return {
        "tasks": results,
        "categories": categories,
        "counts": counts,
        "compiled": n - counts["build_error"] - counts["build_timeout"],
        "accuracy": counts["ok"] / n,
        "median_seconds": median(times) if len(times) == n else None,
        "output_tokens": sum(tokens) if len(tokens) == n else None,
    }


def compare(paths):
    models = {}
    for path in paths:
        groups = defaultdict(list)
        for row in json.loads(path.read_bytes()):
            if row["kind"] == "benchmark":
                groups[(row["model_id"], row["model"])].append(row)
        if not groups:
            raise ValueError(f"Нет задач v2 в {path}")
        for (model, stage), rows in groups.items():
            name = f"{model} / {stage} / {path.stem}"
            if name in models:
                raise ValueError(f"Неоднозначное имя серии {name}")
            models[name] = summarize(rows)
    pairs = []
    for i, (left, a) in enumerate(models.items()):
        for right, b in list(models.items())[i + 1 :]:
            first = {k for k, v in a["tasks"].items() if v == "ok"}
            second = {k for k, v in b["tasks"].items() if v == "ok"}
            pairs.append(
                {
                    "left": left,
                    "right": right,
                    "only_left": sorted(first - second),
                    "only_right": sorted(second - first),
                    "both": sorted(first & second),
                    "neither": sorted(TASKS.keys() - first - second),
                }
            )
    return {"models": models, "pairs": pairs}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="+")
    parser.add_argument("-o", type=Path, default=Path("comparison.json"))
    args = parser.parse_args()
    try:
        report = compare(args.reports)
        if args.o.resolve() in {p.resolve() for p in args.reports}:
            raise ValueError("Путь отчёта совпадает с исходным файлом")
        args.o.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8"
        )
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.error(str(error))
    print("| Серия | Собрано | Верно | Доля | Ошибки запуска | Тайм-ауты |")
    print("|---|---:|---:|---:|---:|---:|")
    for name, result in report["models"].items():
        c = result["counts"]
        print(
            f"| {name} | {result['compiled']} | {c['ok']} | {result['accuracy']:.0%} | "
            f"{c['run_error']} | {c['build_timeout'] + c['run_timeout']} |"
        )


if __name__ == "__main__":
    main()
