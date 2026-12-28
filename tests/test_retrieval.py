"""Evaluate corpus separation and ranking math without downloading AI models."""

import unittest

from src.retrieval.qdrant_search import BM25, fuse, load_corpus, recall, reciprocal


class RetrievalTests(unittest.TestCase):
    def test_public_docs_and_real_relevance_pairs(self):
        docs, queries, sha = load_corpus(n=100)
        self.assertEqual(len(sha), 64)
        self.assertEqual(len(queries), 100)
        self.assertEqual({q.lang for q in queries}, {"ru", "en"})
        self.assertTrue(all(d.source.startswith("wiki_") for d in docs))
        self.assertTrue(
            all(q.relevant and max(q.relevant) < len(docs) for q in queries)
        )
        self.assertTrue(all(d.code and d.origin for d in docs))
        self.assertEqual(len({d.id for d in docs}), len(docs))
        _, again, _ = load_corpus(n=100)
        self.assertEqual(queries, again)

    def test_ranking_metrics(self):
        self.assertEqual(recall([2, 4, 8], {4, 5}, 2), 0.5)
        self.assertEqual(reciprocal([2, 4, 8], {4}, 10), 0.5)
        self.assertEqual(fuse([[1, 2], [2, 3]], 3)[0], 2)

    def test_real_bm25_returns_document_ids(self):
        docs, queries, _ = load_corpus(n=8)
        index = BM25(docs)
        rank = index.query(queries[0].text, k=10)
        self.assertTrue(rank)
        self.assertLessEqual(len(rank), 10)
        self.assertTrue(all(0 <= idx < len(docs) for idx in rank))

    def test_disjoint_query_groups(self):
        _, pilot, _ = load_corpus(n=100, offset=0)
        _, holdout, _ = load_corpus(n=100, offset=50)
        self.assertEqual(len(holdout), 100)
        self.assertFalse({q.id for q in pilot} & {q.id for q in holdout})

    def test_rag_pair_never_includes_reference_answer(self):
        from src.retrieval.prepare_rag import evaluation_tasks, prepare_pair
        from src.retrieval.qdrant_search import Document

        tasks = evaluation_tasks()
        self.assertEqual(len(tasks), 36)
        self.assertTrue(all(set(t) == {"kind", "id", "instruction"} for t in tasks))
        docs = [
            Document(0, "wiki_en", "https://example.test/", "Test", "example snippet")
        ]
        pair = prepare_pair(tasks[0], docs, [0], max_chars=200)
        self.assertEqual(pair["baseline"][0], pair["rag"][0])
        self.assertTrue(pair["rag"][1]["content"].startswith(tasks[0]["instruction"]))
        self.assertEqual(len(pair["sources"]), 1)
        too_long = prepare_pair(tasks[0], docs, [0], max_chars=1)
        self.assertEqual(too_long["baseline"], too_long["rag"])
        self.assertEqual(too_long["sources"], [])

    def test_paired_budget_preserves_complete_question(self):
        from src.retrieval.evaluate_pairs import messages_with_budget
        from src.retrieval.prepare_rag import evaluation_tasks, prepare_pair
        from src.retrieval.qdrant_search import Document

        task = evaluation_tasks()[0]
        pair = prepare_pair(
            task, [Document(0, "wiki_en", "https://example.test/", "Test", "code")], [0]
        )
        count = lambda messages: sum(len(x["content"]) for x in messages)
        baseline, used = messages_with_budget(pair, count, count(pair["baseline"]))
        self.assertEqual(baseline, pair["baseline"])
        self.assertEqual(used, 0)
        enriched, used = messages_with_budget(pair, count, count(pair["rag"]))
        self.assertEqual(enriched, pair["rag"])
        self.assertEqual(used, 1)
        with self.assertRaises(ValueError):
            messages_with_budget(pair, count, 1)

    def test_trigram_preserves_fuzzy_match(self):
        from src.retrieval.qdrant_search import Document
        from src.retrieval.trigram_experiment import TrigramIndex, perturb

        docs = [
            Document(
                0, "wiki_en", "x", "predicate declaration", "predicate definition"
            ),
            Document(1, "wiki_en", "y", "integer arithmetic", "sum"),
        ]
        index = TrigramIndex(docs)
        self.assertEqual(index.query("predciate")[0], 0)
        self.assertNotEqual(perturb("предикаты"), "предикаты")
