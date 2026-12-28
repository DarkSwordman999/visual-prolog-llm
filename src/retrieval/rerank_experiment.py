"""Independent Qdrant retrieval experiment: fixed reranking on disjoint queries."""

from __future__ import annotations

import argparse
import json
import time
from importlib.metadata import version
from pathlib import Path
from statistics import median

from .qdrant_search import (
    BM25,
    DIMENSION,
    MODEL_ID,
    VectorIndex,
    fuse,
    load_corpus,
    percentile,
    recall,
    reciprocal,
)

RERANKER = "BAAI/bge-reranker-v2-m3-int8"


def run(output, cache_dir):
    if output.exists():
        raise FileExistsError("Refuse to overwrite the benchmark")
    docs, pilot, sha = load_corpus(n=100, offset=0)
    _, queries, _ = load_corpus(n=100, offset=50)
    if len(queries) != 100 or {q.id for q in pilot} & {q.id for q in queries}:
        raise ValueError("Holdout query groups are not disjoint")
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    model = TextCrossEncoder(RERANKER, cache_dir=cache_dir, threads=2)
    lexical = BM25(docs)
    dense = VectorIndex(docs, sha, cache_dir=cache_dir)
    try:
        start = time.perf_counter()
        vectors = dense.embed([q.text for q in queries])
        embedding_s = time.perf_counter() - start
        methods = ("bm25", "qdrant_dense", "rrf_hybrid", "rrf_cross_encoder")
        values = {name: [] for name in methods}
        duration = {name: [] for name in methods}
        individual = []
        for number, (q, vector) in enumerate(zip(queries, vectors, strict=True), 1):
            t = time.perf_counter()
            a = lexical.query(q.text)
            lex = (time.perf_counter() - t) * 1000
            t = time.perf_counter()
            b = dense.search(vector)
            vec = (time.perf_counter() - t) * 1000
            t = time.perf_counter()
            c = fuse([a, b])
            hy = lex + vec + (time.perf_counter() - t) * 1000
            candidates = c[:20]
            t = time.perf_counter()
            scores = list(
                model.rerank(q.text, [docs[i].text for i in candidates], batch_size=8)
            )
            rerank_ms = (time.perf_counter() - t) * 1000
            if len(scores) != len(candidates):
                raise ValueError("Reranking score count mismatch")
            ranking = [
                doc
                for _, doc in sorted(
                    zip(scores, candidates, strict=True),
                    key=lambda pair: (-pair[0], pair[1]),
                )
            ]
            row = {"id": q.id, "lang": q.lang, "relevant_count": len(q.relevant)}
            for name, ids, ms in zip(
                methods, (a, b, c, ranking), (lex, vec, hy, hy + rerank_ms), strict=True
            ):
                metric = {f"recall@{k}": recall(ids, q.relevant, k) for k in (1, 5, 10)}
                metric["mrr@10"] = reciprocal(ids, q.relevant)
                values[name].append(metric)
                duration[name].append(ms)
                row[name] = metric
            individual.append(row)
            if number % 10 == 0:
                print(f"holdout {number}/{len(queries)}", flush=True)
        report = {
            "index_model": MODEL_ID,
            "dimension": DIMENSION,
            "reranker": RERANKER,
            "candidate_count": 20,
            "corpus_sha256": sha,
            "documents": len(docs),
            "queries": len(queries),
            "pilot_overlap": 0,
            "offset_within_each_language": 50,
            "model_packages": {
                p: version(p) for p in ("fastembed", "qdrant-client", "onnxruntime")
            },
            "query_batch_embedding_s": round(embedding_s, 3),
            "index_build_s": round(dense.build_s, 3),
            "metrics": {
                name: {
                    **{
                        key: round(sum(r[key] for r in rows) / len(rows), 6)
                        for key in rows[0]
                    },
                    "search_p50_ms": round(median(duration[name]), 3),
                    "search_p95_ms": round(percentile(duration[name], 0.95), 3),
                }
                for name, rows in values.items()
            },
            "per_query": individual,
        }
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(report["metrics"], indent=2))
    finally:
        dense.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--cache-dir", type=Path, default=Path(".fastembed-cache"))
    a = p.parse_args()
    run(a.out, a.cache_dir)
