"""Character trigram lexical baseline + Qdrant fusion on normal and controlled typo queries."""

from __future__ import annotations

import argparse
import json
import math
import re
import time
import unicodedata
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path
from statistics import median

from .qdrant_search import (
    BM25,
    VectorIndex,
    fuse,
    load_corpus,
    percentile,
    recall,
    reciprocal,
)


def grams(text):
    words = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())
    out = Counter()
    for word in words:
        padded = "  " + word + " "
        out.update(padded[i : i + 3] for i in range(len(padded) - 2))
    return out


class TrigramIndex:
    """TF-IDF weighted character trigram cosine; distinct from PostgreSQL pg_trgm."""

    def __init__(self, docs):
        rows = [grams(d.text) for d in docs]
        df = Counter(key for row in rows for key in row)
        self.idf = {
            key: math.log((1 + len(rows)) / (1 + n)) + 1 for key, n in df.items()
        }
        self.postings = defaultdict(list)
        self.norms = []
        for i, row in enumerate(rows):
            values = {g: (1 + math.log(n)) * self.idf[g] for g, n in row.items()}
            norm = math.sqrt(sum(v * v for v in values.values())) or 1.0
            self.norms.append(norm)
            for g, v in values.items():
                self.postings[g].append((i, v / norm))

    def query(self, text, k=50):
        values = {
            g: (1 + math.log(n)) * self.idf[g]
            for g, n in grams(text).items()
            if g in self.idf
        }
        norm = math.sqrt(sum(v * v for v in values.values())) or 1.0
        scores = defaultdict(float)
        for g in sorted(values):
            for i, v in self.postings[g]:
                scores[i] += values[g] * v / norm
        return sorted(scores, key=lambda i: (-scores[i], i))[:k]


def perturb(text):
    """Swap two internal characters of the longest eligible word; do not change labels."""
    words = list(re.finditer(r"[^\W\d_]{5,}", text, re.UNICODE))
    for m in sorted(words, key=lambda x: (-len(x.group()), x.start())):
        token = m.group()
        center = len(token) // 2
        for i in sorted(range(1, len(token) - 2), key=lambda j: abs(j - center)):
            if token[i] != token[i + 1]:
                replacement = token[:i] + token[i + 1] + token[i] + token[i + 2 :]
                return text[: m.start()] + replacement + text[m.end() :]
    return text


def evaluate(docs, queries, lexical, trigrams, dense):
    methods = (
        "bm25",
        "trigram",
        "vector",
        "rrf_bm25_vector",
        "rrf_trigram_vector",
        "rrf_all",
        "rrf_lexical",
    )
    metrics = {m: [] for m in methods}
    times = {m: [] for m in methods}
    per = []
    t = time.perf_counter()
    vectors = dense.embed([q.text for q in queries])
    embedding_s = time.perf_counter() - t
    for q, v in zip(queries, vectors, strict=True):
        t = time.perf_counter()
        a = lexical.query(q.text)
        ta = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        b = trigrams.query(q.text)
        tb = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        c = dense.search(v)
        tc = (time.perf_counter() - t) * 1000
        ranking = {"bm25": a, "trigram": b, "vector": c}
        latency = {"bm25": ta, "trigram": tb, "vector": tc}
        for name, components in [
            ("rrf_bm25_vector", ("bm25", "vector")),
            ("rrf_trigram_vector", ("trigram", "vector")),
            ("rrf_all", ("bm25", "trigram", "vector")),
            ("rrf_lexical", ("bm25", "trigram")),
        ]:
            t = time.perf_counter()
            ranking[name] = fuse([ranking[x] for x in components])
            latency[name] = (
                sum(latency[x] for x in components) + (time.perf_counter() - t) * 1000
            )
        row = {"id": q.id, "lang": q.lang}
        for name in methods:
            ids = ranking[name]
            res = {f"recall@{k}": recall(ids, q.relevant, k) for k in (1, 5, 10)}
            res["mrr@10"] = reciprocal(ids, q.relevant)
            metrics[name].append(res)
            times[name].append(latency[name])
            row[name] = res
        per.append(row)
    return {
        "queries": len(queries),
        "embedding_s": embedding_s,
        "metrics": {
            name: {
                **{key: sum(r[key] for r in rows) / len(rows) for key in rows[0]},
                "search_p50_ms": median(times[name]),
                "search_p95_ms": percentile(times[name], 0.95),
            }
            for name, rows in metrics.items()
        },
        "by_language": {
            lang: {
                name: {
                    key: sum(r[name][key] for r in per if r["lang"] == lang)
                    / sum(r["lang"] == lang for r in per)
                    for key in metrics[name][0]
                }
                for name in methods
            }
            for lang in ("ru", "en")
        },
        "per_query": per,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--cache-dir", type=Path, default=Path(".fastembed-cache"))
    a = p.parse_args()
    if a.out.exists():
        raise FileExistsError("Refuse to overwrite results")
    docs, queries, sha = load_corpus(n=100, offset=200)
    previous = {
        q.id
        for offset in (0, 50, 100, 150)
        for q in load_corpus(n=100, offset=offset)[1]
    }
    if len(queries) != 100 or previous & {q.id for q in queries}:
        raise ValueError("Independent query group required")
    typos = [replace(q, text=perturb(q.text)) for q in queries]
    affected = sum(a.text != b.text for a, b in zip(queries, typos, strict=True))
    lexical = BM25(docs)
    trigrams = TrigramIndex(docs)
    dense = VectorIndex(docs, sha, cache_dir=a.cache_dir)
    try:
        report = {
            "corpus_sha256": sha,
            "documents": len(docs),
            "offset": 200,
            "typo_queries_changed": affected,
            "typo_method": "swap two internal characters of longest eligible word; controlled test, not real query log",
            "trigram": "Unicode NFKC, word-padded char trigrams, TF-IDF cosine; not pg_trgm",
            "normal": evaluate(docs, queries, lexical, trigrams, dense),
            "typos": evaluate(docs, typos, lexical, trigrams, dense),
        }
        with a.out.open("x", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(
            json.dumps({s: report[s]["metrics"] for s in ("normal", "typos")}, indent=2)
        )
    finally:
        dense.close()


if __name__ == "__main__":
    main()
