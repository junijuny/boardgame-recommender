import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import evaluate_natural as ev, natural_search as ns, recommend_engine as eng
from backend.gemini import QueryIntent

QUERY_FILE = Path(__file__).resolve().parent.parent / "data" / "natural_eval_queries.json"
SPEC_EXAMPLES = [
    "할머니, 할아버지와 함께하기 좋은 게임",
    "어린아이들과 하기 좋은 동물이 나오는 게임",
    "술자리에서",
    "긴장감 있는",
    "머리 안 쓰는",
    "전쟁 게임",
    "가장 유명한 게임",
    "스타워즈 테마의 보드게임",
    "한국인이 만든 보드게임",
    "동물들도 이해하기 쉬운 게임",
]
# No answer can be derived from the dataset; the user supplies good ids during review.
PENDING_GOOD = {"한국인이 만든 보드게임"}
TYPES = {"audience", "mood", "genre", "ranking", "external", "no_answer", "series"}


def bgg_id(name: str) -> int:
    return int(eng.df.loc[eng.df["Name"] == name, "BGGId"].iloc[0])


class MetricsTest(unittest.TestCase):
    def test_hit_and_precision(self):
        self.assertTrue(ev.hit_at_k([1, 2, 3], {3}, 5))
        self.assertFalse(ev.hit_at_k([1, 2], {9}, 5))
        self.assertEqual(ev.precision_at_k([1, 2, 3, 4, 5], {1, 2}, 5), 0.4)

    def test_series_duplicate(self):
        pandemic, legacy, catan = (
            bgg_id("Pandemic"), bgg_id("Pandemic Legacy: Season 1"), bgg_id("Catan"),
        )
        self.assertTrue(ev.has_series_duplicate([pandemic, legacy]))
        self.assertFalse(ev.has_series_duplicate([pandemic, catan]))

    def test_unreachable_flags_games_outside_pool(self):
        small = eng.df[(eng.df["MaxPlayers"] < 5) & (eng.df["NumUserRatings"] >= ns.MIN_REVIEWS)]
        gid = int(small["BGGId"].iloc[0])
        entry = {"query": "q", "players": 5, "max_time": 600, "good": [gid]}
        self.assertEqual(ev.unreachable(entry), [gid])

    def test_run_with_fake_search(self):
        gid = bgg_id("Pandemic")
        rows = [{"BGGId": gid, "Name": "Pandemic"}, {"BGGId": 1, "Name": "Other"}]
        entry = {"query": "co-op", "type": "genre", "players": 4, "max_time": 120,
                 "good": [gid], "bad": [], "expect_weak_match": False}
        fake = lambda q, p, t, top_n, allow_web: ns.NaturalResult(rows, None, False, [gid, 1, 2], None)
        result = ev.run([entry], "fake", search=fake)
        self.assertEqual(result["summary"]["hit_at_5"], 1.0)
        self.assertEqual(result["per_query"][0]["names"], ["Pandemic", "Other"])
        self.assertEqual(result["label"], "fake")
        self.assertIn("genre", result["summary"]["by_type"])

    def test_run_never_triggers_web_search(self):
        from unittest import mock

        from tests.gemini_fake import FakeGeminiClient
        from tests.test_natural_search import make_index

        gid = bgg_id("Pandemic")
        fake = FakeGeminiClient(
            intent=QueryIntent("co-op", include_mechanics=("Cooperative Game",), needs_web=True),
            query_vector=np.eye(8, dtype=np.float32)[0],
        )
        entry = {"query": "co-op", "type": "genre", "players": 4, "max_time": 120,
                 "good": [gid], "bad": [], "expect_weak_match": False}
        old_client, old_index = ev.gemini._client, ns._index
        ev.gemini.set_client(fake)
        ns.set_index(make_index(int(eng.df.index[eng.df["BGGId"] == gid][0])))
        ns.clear_caches()
        try:
            with mock.patch.object(ns.web_search, "lookup") as lookup:
                ev.run([entry], "x")
        finally:
            ev.gemini._client = old_client
            ns._index = old_index
            ns.clear_caches()
        lookup.assert_not_called()
        self.assertEqual([c for c in fake.calls if c[0] == "web_search"], [])

    def test_recall_uses_shortlist_and_weak_rate_is_numeric(self):
        g1, g2 = bgg_id("Pandemic"), bgg_id("Catan")
        base = {"type": "genre", "players": 4, "max_time": 120, "bad": [], "expect_weak_match": False}
        entries = [
            {**base, "query": "a", "good": [g1, g2]},
            {**base, "query": "none", "type": "no_answer", "good": [], "expect_weak_match": True},
        ]

        def fake(q, p, t, top_n, allow_web):
            rows = [{"BGGId": g1, "Name": "Pandemic"}]
            return ns.NaturalResult(rows, None, q == "none", [g1, g2], None)

        result = ev.run(entries, "fake", search=fake)
        self.assertEqual(result["per_query"][0]["recall_at_n"], 1.0)
        self.assertEqual(result["per_query"][1]["weak_match"], True)
        self.assertEqual(result["summary"]["by_type"]["no_answer"]["weak_match_rate"], 1.0)
        self.assertEqual(result["summary"]["by_type"]["genre"]["weak_match_rate"], 0.0)

    def test_run_retries_transient_gemini_error_and_checkpoints(self):
        gid = bgg_id("Pandemic")
        rows = [{"BGGId": gid, "Name": "Pandemic"}]
        entries = [
            {"query": "q1", "type": "genre", "players": 4, "max_time": 120,
             "good": [gid], "bad": [], "expect_weak_match": False},
            {"query": "q2", "type": "genre", "players": 4, "max_time": 120,
             "good": [gid], "bad": [], "expect_weak_match": False},
        ]
        attempts = {"q1": 0, "q2": 0}
        steps = 0

        def flaky(q, p, t, top_n, allow_web):
            attempts[q] += 1
            if q == "q1" and attempts[q] < 2:
                raise ev.gemini.GeminiError("504 DEADLINE_EXCEEDED")
            return ns.NaturalResult(rows, None, False, [gid], None)

        def on_step():
            nonlocal steps
            steps += 1

        result = ev.run(entries, "retry-test", search=flaky, on_step=on_step, retries=3, retry_delay=0)
        self.assertEqual(attempts, {"q1": 2, "q2": 1})
        self.assertEqual(steps, 2)
        self.assertEqual(result["summary"]["hit_at_5"], 1.0)

    def test_run_does_not_retry_budget_exceeded(self):
        gid = bgg_id("Pandemic")
        entry = {"query": "q1", "type": "genre", "players": 4, "max_time": 120,
                 "good": [gid], "bad": [], "expect_weak_match": False}
        calls = 0

        def exhausted(q, p, t, top_n, allow_web):
            nonlocal calls
            calls += 1
            raise ev.gemini.BudgetExceeded("limit")

        with self.assertRaises(ev.gemini.BudgetExceeded):
            ev.run([entry], "budget-test", search=exhausted, retries=3, retry_delay=0)
        self.assertEqual(calls, 1)

    def test_run_records_timings_and_token_summary(self):
        gid = bgg_id("Pandemic")
        rows = [{"BGGId": gid, "Name": "Pandemic"}]
        entries = [
            {"query": "q1", "type": "genre", "players": 4, "max_time": 120,
             "good": [gid], "bad": [], "expect_weak_match": False},
            {"query": "q2", "type": "genre", "players": 4, "max_time": 120,
             "good": [gid], "bad": [], "expect_weak_match": False},
        ]

        class UsageClient:
            def __init__(self):
                self.usage = {
                    "calls": 0, "prompt_tokens": 0, "cached_tokens": 0,
                    "candidates_tokens": 0, "thoughts_tokens": 0, "output_tokens": 0,
                }

        client = UsageClient()
        old_client = ev.gemini._client
        ev.gemini.set_client(client)

        def fake(q, p, t, top_n, allow_web):
            client.usage["calls"] += 2
            client.usage["prompt_tokens"] += 4000
            client.usage["cached_tokens"] += 2000
            client.usage["candidates_tokens"] += 200
            client.usage["thoughts_tokens"] += 300 if q == "q1" else 500
            timings = (
                {"extract_ms": 1000.0, "web_ms": 0.0, "embed_ms": 200.0, "rerank_ms": 1800.0, "total_ms": 3000.0}
                if q == "q1"
                else {"extract_ms": 2000.0, "web_ms": 0.0, "embed_ms": 400.0, "rerank_ms": 2600.0, "total_ms": 5000.0}
            )
            return ns.NaturalResult(rows, None, False, [gid], None, None, timings)

        try:
            result = ev.run(entries, "timing-test", search=fake)
        finally:
            ev.gemini._client = old_client

        lat = result["summary"]["latency_ms"]
        self.assertEqual(lat["mean"], 4000.0)
        self.assertEqual(lat["p50"], 4000.0)
        self.assertEqual(lat["extract_mean"], 1500.0)
        self.assertEqual(lat["embed_mean"], 300.0)
        self.assertEqual(lat["rerank_mean"], 2200.0)
        tok = result["summary"]["tokens"]
        self.assertEqual(tok["calls_total"], 4)
        self.assertEqual(tok["prompt_mean"], 4000.0)
        self.assertEqual(tok["cached_mean"], 2000.0)
        self.assertEqual(tok["thoughts_mean"], 400.0)
        self.assertEqual(tok["thoughts_total"], 800)


class DiskCacheTest(unittest.TestCase):
    def setUp(self):
        ns.clear_caches()

    def tearDown(self):
        ns.clear_caches()

    def test_disk_cache_round_trip(self):
        intent = QueryIntent("co-op", include_mechanics=("Cooperative Game",), weight_max=2.5)
        vec = np.arange(4, dtype=np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            ns._intent_cache.put("q", intent)
            ns._vector_cache.put("co-op", vec)
            ev.DiskCache(path).save()
            ns.clear_caches()
            ev.DiskCache(path).load()
        self.assertEqual(ns._intent_cache.get("q"), intent)
        np.testing.assert_array_equal(ns._vector_cache.get("co-op"), vec)

    def test_fresh_intents_skips_stored_intents(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            ns._intent_cache.put("q", QueryIntent("x"))
            ev.DiskCache(path).save()
            ns.clear_caches()
            ev.DiskCache(path).load(fresh_intents=True)
        self.assertIsNone(ns._intent_cache.get("q"))


class QueryFileTest(unittest.TestCase):
    def test_query_file_is_valid(self):
        entries = json.loads(QUERY_FILE.read_text(encoding="utf-8"))
        self.assertEqual(len(entries), 40)
        queries = [e["query"] for e in entries]
        self.assertEqual(len(set(queries)), 40)
        counts = {t: 0 for t in TYPES}
        for e in entries:
            self.assertIn(e["type"], TYPES)
            counts[e["type"]] += 1
            self.assertIsInstance(e["expect_weak_match"], bool)
            self.assertTrue(e["good"] or e["type"] == "no_answer" or e["query"] in PENDING_GOOD, e["query"])
            self.assertLessEqual(len(e["good"]), 15, e["query"])
            self.assertEqual(e["type"] == "no_answer", e["expect_weak_match"], e["query"])
        self.assertTrue(all(c >= 4 for c in counts.values()), counts)
        self.assertTrue(any(any("가" <= ch <= "힣" for ch in q) for q in queries))
        self.assertTrue(any(q.isascii() for q in queries))
        for q in SPEC_EXAMPLES:
            self.assertIn(q, queries)
        for e in entries:
            self.assertEqual(ev.unreachable(e), [], e["query"])
            self.assertFalse(set(e["good"]) & set(e["bad"]), e["query"])


if __name__ == "__main__":
    unittest.main()
