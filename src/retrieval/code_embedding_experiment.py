"""Compare a code-oriented embedding model with multilingual retrieval on disjoint pairs."""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from importlib.metadata import version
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

CODE_MODEL = "jinaai/jina-embeddings-v2-base-code"
CODE_DIM = 768


class CodeVectorIndex:
    def __init__(self, docs, cache_dir, index_dir=None):
        from fastembed import TextEmbedding
        from qdrant_client import QdrantClient, models

        self.model = TextEmbedding(CODE_MODEL, cache_dir=cache_dir, threads=2)
        self.model.model.tokenizer.enable_truncation(
            max_length=512
        )  # bound CPU inference memory
        model_path = (
            Path(self.model.model._model_dir)
            / self.model.model.model_description.model_file
        )
        with model_path.open("rb") as f:
            self.sha = hashlib.file_digest(f, "sha256").hexdigest()
        if (
            self.sha
            != "63363fc178428b74620c6f3780cbc7191883fa5c7f84c0945c45eb5c4256733b"
        ):
            raise ValueError("Unexpected code model checkpoint")
        fingerprint = hashlib.sha256(
            json.dumps([(d.id, d.text) for d in docs], ensure_ascii=False).encode()
            + self.sha.encode()
            + b":512:v1"
        ).hexdigest()[:20]
        self.collection = "code_" + fingerprint
        self.client = (
            QdrantClient(path=str(index_dir)) if index_dir else QdrantClient(":memory:")
        )
        self.build_s = 0.0
        if self.client.collection_exists(self.collection):
            if self.client.count(self.collection, exact=True).count != len(docs):
                raise ValueError("Incomplete persisted code index")
            return
        self.client.create_collection(
            self.collection,
            vectors_config=models.VectorParams(
                size=CODE_DIM, distance=models.Distance.COSINE
            ),
        )
        t = time.perf_counter()
        for start in range(0, len(docs), 24):
            batch = docs[start : start + 24]
            vectors = list(self.model.embed([x.text for x in batch], batch_size=2))
            if len(vectors) != len(batch):
                raise ValueError("Embedding count mismatch")
            self.client.upsert(
                self.collection,
                points=[
                    models.PointStruct(id=d.id, vector=v.tolist())
                    for d, v in zip(batch, vectors, strict=True)
                ],
            )
            if (start // 24) % 8 == 0:
                print(
                    f"Code index {min(start + 24, len(docs))}/{len(docs)}", flush=True
                )
        self.build_s = time.perf_counter() - t
        if self.client.count(self.collection, exact=True).count != len(docs):
            raise ValueError("Incomplete index")

    def embed(self, texts):
        return list(self.model.embed(texts, batch_size=2))

    def search(self, vector, k=50):
        return [
            int(p.id)
            for p in self.client.query_points(
                self.collection, query=vector.tolist(), limit=k
            ).points
        ]

    def close(self):
        self.client.close()


def evaluate(docs, queries, lexical, dense, code):
    methods = ("bm25", "multilingual", "code_embedding", "rrf_baseline", "rrf_three")
    t = time.perf_counter()
    a = dense.embed([q.text for q in queries])
    embedding_multilingual = time.perf_counter() - t
    t = time.perf_counter()
    b = code.embed([q.text for q in queries])
    embedding_code = time.perf_counter() - t
    metrics = {m: [] for m in methods}
    times = {m: [] for m in methods}
    per = []
    for q, va, vb in zip(queries, a, b, strict=True):
        t = time.perf_counter()
        l = lexical.query(q.text)
        tl = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        d = dense.search(va)
        td = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        c = code.search(vb)
        tc = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        h = fuse([l, d])
        th = tl + td + (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        f = fuse([l, d, c])
        tf = tl + td + tc + (time.perf_counter() - t) * 1000
        row = {"id": q.id, "lang": q.lang, "relevant_count": len(q.relevant)}
        for name, ids, ms in zip(
            methods, (l, d, c, h, f), (tl, td, tc, th, tf), strict=True
        ):
            result = {f"recall@{k}": recall(ids, q.relevant, k) for k in (1, 5, 10)}
            result["mrr@10"] = reciprocal(ids, q.relevant)
            metrics[name].append(result)
            times[name].append(ms)
            row[name] = result
        per.append(row)
    return {
        "queries": len(queries),
        "embedding_multilingual_s": embedding_multilingual,
        "embedding_code_s": embedding_code,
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
        raise FileExistsError("Refuse to overwrite experiments")
    docs, pilot, sha = load_corpus(n=100, offset=0)
    _, first_holdout, _ = load_corpus(n=100, offset=50)
    _, final, _ = load_corpus(n=100, offset=100)
    if len(final) != 100 or (
        {r.id for r in final} & {r.id for r in pilot + first_holdout}
    ):
        raise ValueError("Final set is not independent")
    lex = BM25(docs)
    dense = VectorIndex(docs, sha, cache_dir=a.cache_dir)
    code = CodeVectorIndex(docs, a.cache_dir)
    try:
        report = {
            "corpus_sha256": sha,
            "documents": len(docs),
            "code_model": CODE_MODEL,
            "code_dimension": CODE_DIM,
            "code_max_tokens": 512,
            "code_batch_size": 2,
            "build_code_s": code.build_s,
            "build_multilingual_s": dense.build_s,
            "pilot_offset": 0,
            "unseen_offset": 100,
            "excluded_prior_holdout_offset": 50,
            "model_packages": {
                p: version(p) for p in ("fastembed", "qdrant-client", "onnxruntime")
            },
            "pilot": evaluate(docs, pilot, lex, dense, code),
            "unseen": evaluate(docs, final, lex, dense, code),
        }
        with a.out.open("x", encoding="utf8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(
            json.dumps({s: report[s]["metrics"] for s in ("pilot", "unseen")}, indent=2)
        )
    finally:
        code.close()
        dense.close()


if __name__ == "__main__":
    main()
