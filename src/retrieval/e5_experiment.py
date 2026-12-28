"""CPU experiment with an explicitly pinned multilingual E5 ONNX model and Qdrant."""

from __future__ import annotations

import argparse
import hashlib
import json
import time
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

REPO = "Xenova/multilingual-e5-small"
REVISION = "3acb1fa45c83e69002b1641b37f3cccc132cdd63"
MODEL_FILE = "onnx/model_quantized.onnx"
DIM = 384


class E5Index:
    def __init__(self, docs, cache_dir, index_dir=None):
        import onnxruntime as ort
        from huggingface_hub import snapshot_download
        from qdrant_client import QdrantClient, models
        from tokenizers import Tokenizer

        path = Path(
            snapshot_download(
                REPO,
                revision=REVISION,
                cache_dir=cache_dir,
                allow_patterns=["tokenizer.json", "config.json", MODEL_FILE],
            )
        )
        with (path / MODEL_FILE).open("rb") as f:
            self.sha = hashlib.file_digest(f, "sha256").hexdigest()
        if (
            self.sha
            != "f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193"
        ):
            raise ValueError("Unexpected E5 model checkpoint")
        self.tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        self.tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(path / MODEL_FILE),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self.inputs = {item.name for item in self.session.get_inputs()}
        fingerprint = hashlib.sha256(
            json.dumps([(d.id, d.text) for d in docs], ensure_ascii=False).encode()
            + self.sha.encode()
            + b":512:prefix:v1"
        ).hexdigest()[:20]
        self.collection = "e5_" + fingerprint
        self.client = (
            QdrantClient(path=str(index_dir)) if index_dir else QdrantClient(":memory:")
        )
        self.build_s = 0.0
        if self.client.collection_exists(self.collection):
            if self.client.count(self.collection, exact=True).count != len(docs):
                raise ValueError("Incomplete persisted E5 index")
            return
        self.client.create_collection(
            self.collection,
            vectors_config=models.VectorParams(
                size=DIM, distance=models.Distance.COSINE
            ),
        )
        start = time.perf_counter()
        for i in range(0, len(docs), 24):
            batch = docs[i : i + 24]
            vectors = self.embed([d.text for d in batch], prefix="passage: ")
            self.client.upsert(
                self.collection,
                points=[
                    models.PointStruct(id=d.id, vector=v.tolist())
                    for d, v in zip(batch, vectors, strict=True)
                ],
            )
            if (i // 24) % 8 == 0:
                print(f"E5 index {min(i + 24, len(docs))}/{len(docs)}", flush=True)
        self.build_s = time.perf_counter() - start
        if self.client.count(self.collection, exact=True).count != len(docs):
            raise ValueError("Incomplete E5 index")

    def embed(self, texts, prefix="query: "):
        import numpy as np

        result = []
        for i in range(0, len(texts), 8):
            enc = self.tokenizer.encode_batch([prefix + t for t in texts[i : i + 8]])
            data = {
                "input_ids": np.array([x.ids for x in enc], dtype=np.int64),
                "attention_mask": np.array(
                    [x.attention_mask for x in enc], dtype=np.int64
                ),
                "token_type_ids": np.array([x.type_ids for x in enc], dtype=np.int64),
            }
            hidden = self.session.run(None, {key: data[key] for key in self.inputs})[0]
            mask = data["attention_mask"][..., None]
            pooled = (hidden * mask).sum(axis=1) / np.maximum(mask.sum(axis=1), 1)
            normalized = pooled / np.maximum(
                np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12
            )
            if normalized.shape[1] != DIM or not np.isfinite(normalized).all():
                raise ValueError("Invalid E5 embedding")
            result.extend(normalized.astype(np.float32))
        return result

    def search(self, v, k=50):
        return [
            int(p.id)
            for p in self.client.query_points(
                self.collection, query=v.tolist(), limit=k
            ).points
        ]

    def close(self):
        self.client.close()


def evaluate(docs, queries, lexical, dense, e5):
    methods = ("bm25", "minilm", "e5", "rrf_minilm", "rrf_e5", "rrf_three")
    t = time.perf_counter()
    a = dense.embed([q.text for q in queries])
    minilm_s = time.perf_counter() - t
    t = time.perf_counter()
    b = e5.embed([q.text for q in queries])
    e5_s = time.perf_counter() - t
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
        c = e5.search(vb)
        tc = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        h = fuse([l, d])
        th = tl + td + (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        g = fuse([l, c])
        tg = tl + tc + (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        f = fuse([l, d, c])
        tf = tl + td + tc + (time.perf_counter() - t) * 1000
        row = {"id": q.id, "lang": q.lang}
        for name, ids, ms in zip(
            methods, (l, d, c, h, g, f), (tl, td, tc, th, tg, tf), strict=True
        ):
            result = {f"recall@{k}": recall(ids, q.relevant, k) for k in (1, 5, 10)}
            result["mrr@10"] = reciprocal(ids, q.relevant)
            metrics[name].append(result)
            times[name].append(ms)
            row[name] = result
        per.append(row)
    return {
        "queries": len(queries),
        "embedding_minilm_s": minilm_s,
        "embedding_e5_s": e5_s,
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
    docs, pilot, sha = load_corpus(n=100, offset=0)
    _, final, _ = load_corpus(n=100, offset=150)
    previous = {
        q.id for offset in (0, 50, 100) for q in load_corpus(n=100, offset=offset)[1]
    }
    if len(final) != 100 or previous & {q.id for q in final}:
        raise ValueError("Independent holdout group required")
    lexical = BM25(docs)
    dense = VectorIndex(docs, sha, cache_dir=a.cache_dir)
    e5 = E5Index(docs, a.cache_dir)
    try:
        report = {
            "corpus_sha256": sha,
            "documents": len(docs),
            "model": "intfloat/multilingual-e5-small",
            "onnx_repository": REPO,
            "revision": REVISION,
            "onnx_sha256": e5.sha,
            "max_tokens": 512,
            "prefixes": ["query: ", "passage: "],
            "build_e5_s": e5.build_s,
            "pilot_offset": 0,
            "unseen_offset": 150,
            "pilot": evaluate(docs, pilot, lexical, dense, e5),
            "unseen": evaluate(docs, final, lexical, dense, e5),
        }
        with a.out.open("x", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(
            json.dumps({s: report[s]["metrics"] for s in ("pilot", "unseen")}, indent=2)
        )
    finally:
        e5.close()
        dense.close()


if __name__ == "__main__":
    main()
