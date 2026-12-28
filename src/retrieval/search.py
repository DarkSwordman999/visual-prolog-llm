"""User-facing Qdrant retrieval with optional persistent indexes and lexical/fuzzy hybrid."""

from __future__ import annotations

import argparse
import json
from contextlib import ExitStack
from pathlib import Path

from .qdrant_search import BM25, VectorIndex, fuse, load_corpus
from .trigram_experiment import TrigramIndex

STRATEGIES = {
    "baseline": ("bm25", "minilm"),
    "trigram": ("trigram",),
    "e5": ("e5",),
    "code": ("code",),
    "e5_fuzzy": ("e5", "trigram"),
    "dense_fusion": ("e5", "code"),
    "fuzzy_dense": ("trigram", "e5", "code"),
    "all_fusion": ("bm25", "trigram", "e5", "code"),
}


class Retriever:
    def __init__(self, docs, sha, cache_dir, index_root=None, strategy="baseline"):
        self.docs = docs
        self.strategy = strategy
        self.components = STRATEGIES[strategy]
        self._stack = ExitStack()
        self.lexical = {}
        self.dense = {}
        try:
            if "bm25" in self.components:
                self.lexical["bm25"] = BM25(docs)
            if "trigram" in self.components:
                self.lexical["trigram"] = TrigramIndex(docs)
            for name in self.components:
                if name in self.lexical:
                    continue
                index_dir = index_root / name if index_root else None
                if index_dir:
                    index_dir.mkdir(parents=True, exist_ok=True)
                if name == "minilm":
                    model = VectorIndex(
                        docs, sha, index_dir=index_dir, cache_dir=cache_dir
                    )
                elif name == "code":
                    from .code_embedding_experiment import CodeVectorIndex

                    model = CodeVectorIndex(docs, cache_dir, index_dir=index_dir)
                elif name == "e5":
                    from .e5_experiment import E5Index

                    model = E5Index(docs, cache_dir, index_dir=index_dir)
                else:
                    raise ValueError(f"Unsupported signal {name}")
                self._stack.callback(model.close)
                self.dense[name] = model
        except BaseException:
            self._stack.close()
            raise

    def rankings(self, texts, k=50):
        batches = {name: index.embed(texts) for name, index in self.dense.items()}
        result = []
        for i, text in enumerate(texts):
            ranks = []
            for name in self.components:
                if name in self.lexical:
                    ranks.append(self.lexical[name].query(text, k))
                else:
                    ranks.append(self.dense[name].search(batches[name][i], k))
            result.append(ranks[0] if len(ranks) == 1 else fuse(ranks, k))
        return result

    def close(self):
        self._stack.close()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--query", required=True)
    p.add_argument("--strategy", choices=STRATEGIES, default="e5_fuzzy")
    p.add_argument("--cache-dir", type=Path, default=Path(".fastembed-cache"))
    p.add_argument("--index-root", type=Path, default=Path(".retrieval-index"))
    p.add_argument("--k", type=int, choices=range(1, 11), default=3)
    a = p.parse_args()
    docs, _, sha = load_corpus()
    engine = Retriever(docs, sha, a.cache_dir, a.index_root, a.strategy)
    try:
        ranking = engine.rankings([a.query], k=max(50, a.k))[0]
        print(
            json.dumps(
                [
                    {
                        "origin": docs[i].origin,
                        "section": docs[i].section,
                        "code": docs[i].code,
                    }
                    for i in ranking[: a.k]
                ],
                ensure_ascii=False,
                indent=2,
            )
        )
    finally:
        engine.close()


if __name__ == "__main__":
    main()
