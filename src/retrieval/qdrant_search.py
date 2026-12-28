"""Семантический поиск по открытому корпусу Visual Prolog с Qdrant."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
MODEL_ID = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DIMENSION = 384


@dataclass(frozen=True)
class Document:
    id: int
    source: str
    origin: str
    section: str
    code: str

    @property
    def text(self):
        # The explanation/question is intentionally not stored in the indexed text.
        return f"{self.section}\n{self.code}"


@dataclass(frozen=True)
class Query:
    id: str
    lang: str
    text: str
    relevant: frozenset[int]


def normalize_code(value):
    return re.sub(r"\s+", "", value)


def load_corpus(root=ROOT, n=100, seed=3407, offset=0):
    """Use only supplied public wiki pairs, without PFC/legacy/benchmark answers."""
    base = root / "data" / "dataset"
    raw = (base / "textbook_pairs.jsonl").read_bytes()
    benchmark = json.loads((root / "results" / "benchmark_v2.json").read_bytes())
    held = [
        json.loads(line)
        for line in (base / "algorithms.jsonl").read_bytes().splitlines()
        if line.strip()
    ][7::8]
    forbidden = {normalize_code(x["output"]) for x in held}
    for task in benchmark:
        ref = (root / "results" / task["reference"]).resolve()
        if ref.parent != (root / "results" / "benchmark_v2_reference").resolve():
            raise ValueError("Invalid benchmark reference")
        forbidden.add(normalize_code(ref.read_text(encoding="utf-8-sig")))
    docs = []
    by_code = {}
    by_question = {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if (
            row.get("source") not in ("wiki_en", "wiki_ru")
            or row.get("dialect") != "modern"
        ):
            continue
        code = row["output"].strip()
        key = normalize_code(code)
        if not key or key in forbidden:
            continue
        if key not in by_code:
            idx = len(docs)
            by_code[key] = idx
            docs.append(
                Document(idx, row["source"], row["origin"], row["section"], code)
            )
        idx = by_code[key]
        explanation = row.get("explanation", "").strip()
        if len(explanation) < 20:
            continue
        # The paired human-written explanation is a known relevance annotation,
        # not a generated evaluation question or text copied into the index.
        qkey = (row["lang"], " ".join(explanation.casefold().split()))
        if qkey not in by_question:
            by_question[qkey] = [row["id"], row["lang"], explanation, set()]
        by_question[qkey][3].add(idx)
    grouped = defaultdict(list)
    for id_, lang, text, ids in by_question.values():
        grouped[lang].append(Query(id_, lang, text, frozenset(ids)))
    rng = random.Random(seed)
    selected = []
    for lang in sorted(grouped):
        rows = sorted(grouped[lang], key=lambda q: q.id)
        rng.shuffle(rows)
        selected.extend(rows[offset : offset + n // len(grouped)])
    if not docs or not selected:
        raise ValueError("No suitable public corpus or query pairs")
    return docs, selected, hashlib.sha256(raw).hexdigest()


def tokens(text):
    return re.findall(r"[^\W_]+(?:_[^\W_]+)*", text.casefold(), flags=re.UNICODE)


class BM25:
    """Fixed lexical baseline, no fit on evaluation queries."""

    def __init__(self, documents):
        self.rows = [Counter(tokens(d.text)) for d in documents]
        self.lengths = [sum(row.values()) for row in self.rows]
        self.avg = sum(self.lengths) / len(self.rows)
        self.df = Counter(token for row in self.rows for token in row)

    def query(self, text, k=50):
        query = sorted(set(tokens(text)))
        total = len(self.rows)
        scores = []
        for i, row in enumerate(self.rows):
            score = 0.0
            norm = 1.5 * (1 - 0.75 + 0.75 * self.lengths[i] / max(self.avg, 1))
            for term in query:
                count = row.get(term, 0)
                if count:
                    df = self.df[term]
                    score += (
                        math.log(1 + (total - df + 0.5) / (df + 0.5))
                        * count
                        * 2.5
                        / (count + norm)
                    )
            if score > 0:
                scores.append((score, i))
        return [i for _, i in sorted(scores, key=lambda x: (-x[0], x[1]))[:k]]


def fuse(rankings, k=50):
    scores = defaultdict(float)
    for ranking in rankings:
        for i, doc_id in enumerate(ranking, 1):
            scores[doc_id] += 1 / (60 + i)
    return sorted(scores, key=lambda i: (-scores[i], i))[:k]


def recall(ranking, relevant, k):
    return len(set(ranking[:k]) & relevant) / len(relevant)


def reciprocal(ranking, relevant, k=10):
    return next((1 / i for i, id_ in enumerate(ranking[:k], 1) if id_ in relevant), 0.0)


def percentile(values, q):
    return sorted(values)[max(0, math.ceil(q * len(values)) - 1)]


class VectorIndex:
    def __init__(self, docs, sha, index_dir=None, cache_dir=None):
        from fastembed import TextEmbedding
        from qdrant_client import QdrantClient, models

        self.docs = docs
        self.model = TextEmbedding(model_name=MODEL_ID, cache_dir=cache_dir, threads=2)
        if index_dir:
            self.client = QdrantClient(path=str(index_dir))
        else:
            self.client = QdrantClient(":memory:")
        fingerprint = hashlib.sha256(
            f"{sha}:{MODEL_ID}:{version('fastembed')}:v1".encode()
        ).hexdigest()[:16]
        self.collection = "vp_" + fingerprint
        self.build_s = 0.0
        if self.client.collection_exists(self.collection):
            if self.client.count(self.collection, exact=True).count != len(docs):
                raise ValueError("Incomplete index; use a new index directory")
        else:
            started = time.perf_counter()
            self.client.create_collection(
                self.collection,
                vectors_config=models.VectorParams(
                    size=DIMENSION, distance=models.Distance.COSINE
                ),
            )
            for start in range(0, len(docs), 32):
                batch = docs[start : start + 32]
                vectors = list(self.model.embed([d.text for d in batch], batch_size=16))
                if len(vectors) != len(batch):
                    raise ValueError("Embedding count mismatch")
                self.client.upsert(
                    self.collection,
                    points=[
                        models.PointStruct(
                            id=d.id,
                            vector=v.tolist(),
                            payload={
                                "origin": d.origin,
                                "section": d.section,
                                "source": d.source,
                            },
                        )
                        for d, v in zip(batch, vectors, strict=True)
                    ],
                )
            self.build_s = time.perf_counter() - started
            if self.client.count(self.collection, exact=True).count != len(docs):
                raise ValueError("Incomplete vector index")

    def embed(self, texts):
        vectors = list(self.model.embed(texts, batch_size=16))
        if any(len(v) != DIMENSION for v in vectors):
            raise ValueError("Unexpected embedding dimension")
        return vectors

    def search(self, vector, k=50):
        return [
            int(p.id)
            for p in self.client.query_points(
                self.collection, query=vector.tolist(), limit=k
            ).points
        ]

    def close(self):
        self.client.close()


def benchmark(docs, queries, sha, index):
    lexical = BM25(docs)
    t = time.perf_counter()
    vectors = index.embed([q.text for q in queries])
    embedding_s = time.perf_counter() - t
    values = {name: [] for name in ("bm25", "qdrant_dense", "rrf_hybrid")}
    latency = {name: [] for name in values}
    per_query = []
    for q, vector in zip(queries, vectors, strict=True):
        t = time.perf_counter()
        a = lexical.query(q.text)
        lex_ms = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        b = index.search(vector)
        vec_ms = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        c = fuse([a, b])
        hy_ms = lex_ms + vec_ms + (time.perf_counter() - t) * 1000
        row = {"id": q.id, "lang": q.lang, "relevant_count": len(q.relevant)}
        for name, ranking, ms in (
            ("bm25", a, lex_ms),
            ("qdrant_dense", b, vec_ms),
            ("rrf_hybrid", c, hy_ms),
        ):
            metrics = {
                f"recall@{k}": recall(ranking, q.relevant, k) for k in (1, 5, 10)
            }
            metrics["mrr@10"] = reciprocal(ranking, q.relevant)
            values[name].append(metrics)
            latency[name].append(ms)
            row[name] = metrics
        per_query.append(row)
    report = {
        "corpus": "Public wiki pairs in the supplied repository; no PFC or benchmark answers",
        "corpus_sha256": sha,
        "documents": len(docs),
        "queries": len(queries),
        "language_counts": dict(Counter(q.lang for q in queries)),
        "model": MODEL_ID,
        "dimension": DIMENSION,
        "qdrant_mode": "local exact cosine; not HNSW",
        "packages": {
            p: version(p) for p in ("fastembed", "qdrant-client", "onnxruntime")
        },
        "index_build_s": round(index.build_s, 3),
        "query_batch_embedding_s": round(embedding_s, 3),
        "metrics": {
            name: {
                **{
                    key: round(sum(x[key] for x in rows) / len(rows), 6)
                    for key in rows[0]
                },
                "search_p50_ms": round(median(latency[name]), 3),
                "search_p95_ms": round(percentile(latency[name], 0.95), 3),
            }
            for name, rows in values.items()
        },
        "per_query": per_query,
    }
    return report


def context_for(query, index, docs, k=3):
    lexical = BM25(docs)
    (vector,) = index.embed([query])
    selected = fuse([lexical.query(query), index.search(vector)], k)
    return [
        {
            "section": docs[i].section,
            "origin": docs[i].origin,
            "source": docs[i].source,
            "code": docs[i].code,
        }
        for i in selected
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--query")
    parser.add_argument("--queries", type=int, default=100)
    parser.add_argument("--index-dir", type=Path)
    parser.add_argument("--cache-dir", type=Path)
    args = parser.parse_args()
    if not 2 <= args.queries <= 1000:
        parser.error("--queries must be between 2 and 1000")
    if args.out and args.out.exists():
        raise FileExistsError("Use a new report path")
    docs, queries, sha = load_corpus(n=args.queries)
    index = VectorIndex(docs, sha, args.index_dir, args.cache_dir)
    try:
        if args.query:
            result = context_for(args.query, index, docs)
        else:
            result = benchmark(docs, queries, sha, index)
        text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
    finally:
        index.close()


if __name__ == "__main__":
    main()
