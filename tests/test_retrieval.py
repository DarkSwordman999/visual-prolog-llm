"""Evaluate corpus separation and ranking math without downloading AI models."""
import unittest
from src.retrieval.qdrant_search import load_corpus, BM25, fuse, recall, reciprocal

class RetrievalTests(unittest.TestCase):
    def test_public_docs_and_real_relevance_pairs(self):
        docs,queries,sha=load_corpus(n=100)
        self.assertEqual(len(sha),64)
        self.assertEqual(len(queries),100)
        self.assertEqual({q.lang for q in queries},{"ru","en"})
        self.assertTrue(all(d.source.startswith("wiki_") for d in docs))
        self.assertTrue(all(q.relevant and max(q.relevant)<len(docs) for q in queries))
        self.assertTrue(all(d.code and d.origin for d in docs))
        self.assertEqual(len({d.id for d in docs}),len(docs))
        _,again,_=load_corpus(n=100)
        self.assertEqual(queries,again)
    def test_ranking_metrics(self):
        self.assertEqual(recall([2,4,8],{4,5},2),0.5)
        self.assertEqual(reciprocal([2,4,8],{4},10),0.5)
        self.assertEqual(fuse([[1,2],[2,3]],3)[0],2)
    def test_real_bm25_returns_document_ids(self):
        docs,queries,_=load_corpus(n=8)
        index=BM25(docs)
        rank=index.query(queries[0].text,k=10)
        self.assertTrue(rank)
        self.assertLessEqual(len(rank),10)
        self.assertTrue(all(0<=idx<len(docs) for idx in rank))
