"""Проверка ответов модели компилятором Visual Prolog 11.

    python src/eval/check_answers.py answers_v3_algorithms.json

Файл ответов сохраняет ноутбук notebooks/train_visual_prolog.ipynb. Из каждого ответа берётся
код из блока ```visualprolog (или весь ответ, если блока нет), программа собирается как main.pro
консольного проекта и запускается. Ответ считается верным:
- для задач бенчмарка (results/benchmark_v2.json) — если числа в выводе программы те же и в том же
  порядке, что в эталоне (слова вокруг чисел не важны: «Ответ: 2550» и «2550» равноценны);
- для отложенных алгоритмов — если вывод совпал с эталоном построчно.
Итог печатается и сохраняется рядом с файлом ответов: <имя>_checked.json.
"""
import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

from check_algorithms import norm
from vp_check import check

NUMBER = re.compile(r"-?\d+")
BLOCK = re.compile(r"```(?:visualprolog|prolog|vip)?\s*\n(.*?)```", re.S | re.I)


def extract(answer):
    blocks = BLOCK.findall(answer)
    return max(blocks, key=len) if blocks else answer


def main():
    parser = argparse.ArgumentParser(description="Запускайте только проверенный код в изолированной среде")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("answers", nargs="?", type=Path)
    source.add_argument("--references", action="store_true", help="Проверить эталоны v2")
    args = parser.parse_args()
    if args.references:
        root = Path(__file__).resolve().parents[2] / "results"
        path = Path("references.json")
        answers = json.loads((root / "benchmark_v2.json").read_text(encoding="utf-8"))
        for row in answers:
            code = (root / row["reference"]).read_text(encoding="utf-8-sig")
            row.update(model="reference", kind="benchmark", answer=code)
    else:
        path = args.answers
        answers = json.loads(path.read_text(encoding="utf-8-sig"))
    if not answers:
        sys.exit("Пустой набор или неизвестная задача")

    def one(item):
        with tempfile.TemporaryDirectory(prefix="vptest_") as d:
            return check(extract(item["answer"]), stdin=item.get("stdin", ""), workdir=d)

    if args.references:
        with tempfile.TemporaryDirectory(prefix="vpref_") as d:
            results = []
            for item in answers:
                print(item["id"], flush=True)
                results.append(check(item["answer"], stdin=item.get("stdin", ""), workdir=d))
                if results[-1].timeout and not results[-1].compiled:
                    sys.exit("Тайм-аут сборки эталона")
    else:
        results = [one(item) for item in answers]

    compiled = correct = algos = 0
    for a, r in zip(answers, results):
        a["compiled"] = r.compiled
        a["errors"] = r.errors
        a["output"] = norm(r.output)
        a.pop("correct", None)
        a.update(timeout=r.timeout, returncode=r.returncode)
        ok_run = r.succeeded
        if "expected_numbers" in a:
            algos += 1
            a["correct"] = ok_run and NUMBER.findall(a["output"]) == [str(n) for n in a["expected_numbers"]]
            correct += a["correct"]
        elif "expected_output" in a:
            algos += 1
            a["correct"] = ok_run and a["output"] == norm(a["expected_output"])
            correct += a["correct"]
        compiled += r.compiled
        mark = "компилируется" if r.compiled else "ошибка"
        if "correct" in a:
            mark += ", вывод верный" if a["correct"] else ", вывод неверный"
        print(f"{a.get('model', 'tuned'):5} {a.get('kind', '')[:9]:9} {str(a.get('id')):22} {mark}")

    print(f"\nКомпилируется: {compiled} из {len(answers)}")
    if algos:
        print(f"Решено верно (вывод совпал с эталоном): {correct} из {algos}")
    # итог по группам: модель до и после обучения, бенчмарк и отложенные алгоритмы
    groups = {}
    for a in answers:
        g = groups.setdefault((a.get("model", "tuned"), a.get("kind", "")), [0, 0, 0])
        g[0] += 1
        g[1] += a["compiled"]
        g[2] += bool(a.get("correct"))
    print("\n| Модель | Набор | Задач | Компилируется | Верно |\n|---|---|---:|---:|---:|")
    for (model, kind), (n, c, ok) in sorted(groups.items()):
        print(f"| {model} | {kind} | {n} | {c} | {ok} |")
    out = path.with_name(path.stem + "_checked.json")
    out.write_text(json.dumps(answers, ensure_ascii=False, indent=1), encoding="utf-8")
    print("Подробности:", out)
    return int(correct != algos or any(not r.succeeded for r in results))


if __name__ == "__main__":
    sys.exit(main())
