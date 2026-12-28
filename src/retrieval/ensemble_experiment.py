"""Combine complementary E5, code and fuzzy lexical retrieval on one new query group."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from statistics import median

from .code_embedding_experiment import CodeVectorIndex
from .e5_experiment import E5Index
from .qdrant_search import BM25, fuse, load_corpus, percentile, recall, reciprocal
from .trigram_experiment import TrigramIndex


def evaluate(queries, bm25, trigrams, e5, code):
    start = time.perf_counter()
    e5_vectors = e5.embed([q.text for q in queries])
    e5_s = time.perf_counter() - start
    start = time.perf_counter()
    code_vectors = code.embed([q.text for q in queries])
    code_s = time.perf_counter() - start
    components = ("bm25", "trigram", "e5", "code")
    combinations = {
        "dense_fusion": ("e5", "code"),
        "fuzzy_dense": ("trigram", "e5", "code"),
        "all_fusion": components,
        "e5_fuzzy": ("trigram", "e5"),
    }
    methods = (*components, *combinations)
    values = {m: [] for m in methods}
    times = {m: [] for m in methods}
    individual = []
    for q, ve, vc in zip(queries, e5_vectors, code_vectors, strict=True):
        ranks = {}
        latency = {}
        calls = (
            lambda text=q.text: bm25.query(text),
            lambda text=q.text: trigrams.query(text),
            lambda vector=ve: e5.search(vector),
            lambda vector=vc: code.search(vector),
        )
        for name, fn in zip(components, calls, strict=True):
            t = time.perf_counter()
            ranks[name] = fn()
            latency[name] = (time.perf_counter() - t) * 1000
        for name, parts in combinations.items():
            t = time.perf_counter()
            ranks[name] = fuse([ranks[p] for p in parts])
            latency[name] = (
                sum(latency[p] for p in parts) + (time.perf_counter() - t) * 1000
            )
        row = {"id": q.id, "lang": q.lang}
        for name in methods:
            r = {f"recall@{k}": recall(ranks[name], q.relevant, k) for k in (1, 5, 10)}
            r["mrr@10"] = reciprocal(ranks[name], q.relevant)
            row[name] = r
            values[name].append(r)
            times[name].append(latency[name])
        individual.append(row)
    return {
        "queries": len(queries),
        "embedding_e5_s": e5_s,
        "embedding_code_s": code_s,
        "metrics": {
            name: {
                **{key: sum(r[key] for r in group) / len(group) for key in group[0]},
                "search_p50_ms": median(times[name]),
                "search_p95_ms": percentile(times[name], 0.95),
            }
            for name, group in values.items()
        },
        "by_language": {
            lang: {
                name: {
                    key: sum(r[name][key] for r in individual if r["lang"] == lang)
                    / sum(r["lang"] == lang for r in individual)
                    for key in values[name][0]
                }
                for name in methods
            }
            for lang in ("ru", "en")
        },
        "per_query": individual,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--cache-dir", type=Path, default=Path(".fastembed-cache"))
    a = p.parse_args()
    if a.out.exists():
        raise FileExistsError("Refuse to overwrite results")
    docs, pilot, sha = load_corpus(n=100, offset=0)
    _, final, _ = load_corpus(n=100, offset=250)
    previous = {
        q.id
        for offset in (0, 50, 100, 150, 200)
        for q in load_corpus(n=100, offset=offset)[1]
    }
    if len(final) != 100 or previous & {q.id for q in final}:
        raise ValueError("New independent query group required")
    bm25 = BM25(docs)
    trigrams = TrigramIndex(docs)
    e5 = E5Index(docs, a.cache_dir)
    code = CodeVectorIndex(docs, a.cache_dir)
    try:
        report = {
            "corpus_sha256": sha,
            "documents": len(docs),
            "pilot_offset": 0,
            "unseen_offset": 250,
            "build_e5_s": e5.build_s,
            "build_code_s": code.build_s,
            "pilot": evaluate(pilot, bm25, trigrams, e5, code),
            "unseen": evaluate(final, bm25, trigrams, e5, code),
        }
        with a.out.open("x", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(
            json.dumps({s: report[s]["metrics"] for s in ("pilot", "unseen")}, indent=2)
        )
    finally:
        e5.close()
        code.close()


if __name__ == "__main__":
    main()
