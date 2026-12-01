import sys
import unittest
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import gemini, main, natural_search as ns
from backend.gemini import GeminiError, QueryIntent, set_client
from backend.limits import DailyBudget, RateLimiter
from tests.gemini_fake import FakeGeminiClient
from tests.test_natural_search import has_tag, idx_of, make_index

client = TestClient(main.app)
BODY = {"query": "co-op", "players": 4, "max_time": 60}


class SelectiveGeminiClient(FakeGeminiClient):
    def __init__(self, intent, query_vector):
        super().__init__(intent=intent, query_vector=query_vector)

    def rerank(self, query, games, players=None, max_time=None, min_time=None):
        self._record("rerank", query, games, players, max_time, min_time)
        # Approve one and explicitly leave the rest out to exercise shortlist exhaustion.
        return gemini.RerankResult("Read as: a shared objective.", (games[0]["bgg_id"],), True)


class NaturalApiTest(unittest.TestCase):
    def setUp(self):
        self._client = gemini._client
        self._index = ns._index
        self._budget = gemini.budget
        self._limiter = main.natural_limiter
        ns.clear_caches()
        e0 = np.zeros(8, dtype=np.float32)
        e0[0] = 1.0
        self.fake = FakeGeminiClient(
            intent=QueryIntent("co-op", include_mechanics=("Cooperative Game",)), query_vector=e0
        )
        set_client(self.fake)
        ns.set_index(make_index(idx_of("Pandemic")))
        main.natural_limiter = RateLimiter(10, 60)

    def tearDown(self):
        gemini._client = self._client
        ns._index = self._index
        gemini.budget = self._budget
        main.natural_limiter = self._limiter
        ns.clear_caches()

    def test_root_reports_flags(self):
        body = client.get("/").json()
        self.assertIsInstance(body["natural_search"], bool)
        self.assertIsInstance(body["explanations"], bool)
        self.assertTrue(body["explanations"])

    def test_explain_accepts_weak_match(self):
        r = client.post(
            "/explain", json={"mode": "query", "basis": "co-op", "game_ids": [1], "weak_match": True}
        )
        self.assertEqual(r.status_code, 200)

    def test_search_returns_five(self):
        r = client.post("/search/natural", json=BODY)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["games"]), 5)

    def test_search_returns_object(self):
        r = client.post("/search/natural", json=BODY)
        body = r.json()
        self.assertEqual(
            set(body),
            {"games", "interpretation", "weak_match", "web", "suggested_game", "redirect_to_game"},
        )
        self.assertEqual(body["interpretation"], "Read as: fake.")
        self.assertIs(body["weak_match"], False)
        self.assertIsNone(body["web"])
        self.assertIsNone(body["suggested_game"])
        self.assertIs(body["redirect_to_game"], False)

    def test_explicit_similar_query_redirects_without_gemini(self):
        r = client.post(
            "/search/natural", json={"query": "games like Catan", "players": 4, "max_time": 60}
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["redirect_to_game"])
        self.assertEqual(body["suggested_game"]["Name"], "Catan")
        self.assertEqual(body["games"], [])
        self.assertEqual(self.fake.calls, [])

    def test_exact_game_name_suggests_switch_without_redirect(self):
        r = client.post(
            "/search/natural", json={"query": "Catan", "players": 4, "max_time": 60}
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertFalse(body["redirect_to_game"])
        self.assertEqual(body["suggested_game"]["Name"], "Catan")
        self.assertEqual(len(body["games"]), 5)
        self.assertTrue(self.fake.calls)

    def test_rerank_failure_returns_503_without_unapproved_games(self):
        self.fake.rerank_error = GeminiError("boom")
        response = client.post("/search/natural", json=BODY)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"], "Natural language search is temporarily unavailable")

    def test_rerank_rejecting_all_games_returns_no_match(self):
        self.fake.rerank_result = gemini.RerankResult("Read as: irrelevant.", (), True)
        r = client.post("/search/natural", json=BODY)
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["detail"], "No games match the selected conditions")

    def test_player_time_and_description_no_match_are_distinct(self):
        no_ui = client.post("/search/natural", json={**BODY, "players": 10000})
        self.assertEqual(no_ui.status_code, 404)
        self.assertEqual(no_ui.json()["reason"], "player_time_no_match")
        self.fake.rerank_result = gemini.RerankResult("", (), True)
        no_description = client.post("/search/natural", json=BODY)
        self.assertEqual(no_description.status_code, 404)
        self.assertEqual(no_description.json()["reason"], "description_no_match")

    def test_proposed_candidate_without_evidence_is_validation_unavailable(self):
        self.fake.intent = QueryIntent("specific gameplay", needs_semantic_validation=True)
        response = client.post("/search/natural", json=BODY)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["reason"], "validation_unavailable")
        self.assertEqual(response.json()["detail"], "Natural language search is temporarily unavailable")

    def test_required_cooperation_survives_refresh_in_multiple_languages(self):
        for query in (
            "팀원들이 협력해서 위기를 해결하는 보드게임을 추천해 주세요",
            "Everyone should work toward the same goal under pressure",
        ):
            with self.subTest(query=query):
                fake = SelectiveGeminiClient(
                    QueryIntent("work together against a crisis", requires_cooperation=True),
                    self.fake.query_vector,
                )
                set_client(fake)
                # Give a competitive game the strongest embedding signal.
                ns.set_index(make_index(idx_of("King of Tokyo")))
                body = {**BODY, "query": query, "min_time": 30}
                shown = []
                for _ in range(2):
                    response = client.post("/search/natural", json={**body, "exclude_ids": shown})
                    self.assertEqual(response.status_code, 200)
                    games = response.json()["games"]
                    self.assertEqual(len(games), 1)
                    game = games[0]
                    self.assertTrue(has_tag(ns.eng.mechanics, game["BGGId"], "Cooperative Game"))
                    self.assertTrue(30 <= game["ComMaxPlaytime"] <= 60)
                    self.assertNotIn(game["BGGId"], shown)
                    shown.append(game["BGGId"])
                self.assertEqual(sum(call[0] == "extract_intent" for call in fake.calls), 1)
                pages = [call for call in fake.calls if call[0] == "rerank"]
                self.assertEqual(len(pages), 2)
                for _, request, candidates, players, maximum, minimum in pages:
                    self.assertEqual((request, players, maximum, minimum), (query, 4, 60, 30))
                    self.assertTrue(all("Cooperative Game" in game["mechanics"] for game in candidates))
                self.assertFalse({g["bgg_id"] for g in pages[0][2]} & {g["bgg_id"] for g in pages[1][2]})

    def test_competitive_intent_does_not_require_cooperation(self):
        fake = SelectiveGeminiClient(
            QueryIntent("competitive game with temporary alliances", exclude_mechanics=("Cooperative Game",)),
            self.fake.query_vector,
        )
        set_client(fake)
        response = client.post("/search/natural", json={**BODY, "query": "경쟁하면서 잠깐 동맹을 맺는 게임"})
        self.assertEqual(response.status_code, 200)
        game = response.json()["games"][0]
        self.assertFalse(has_tag(ns.eng.mechanics, game["BGGId"], "Cooperative Game"))

    def test_validation(self):
        for q, p, t in [(" ", 4, 60), ("x" * 301, 4, 60), ("q", 0, 60), ("q", 4, 0)]:
            r = client.post("/search/natural", json={"query": q, "players": p, "max_time": t})
            self.assertEqual(r.status_code, 400, (q[:5], p, t))

    def test_time_slot_validation(self):
        cases = [
            ({"min_time": -1}, "Min time must be 0 or greater"),
            ({"min_time": -1, "max_time": None}, "Min time must be 0 or greater"),
            ({"min_time": 60}, "Min time must be less than max time"),
            ({"min_time": 90}, "Min time must be less than max time"),
        ]
        for change, detail in cases:
            with self.subTest(change=change):
                r = client.post("/search/natural", json={**BODY, **change})
                self.assertEqual(r.status_code, 400)
                self.assertEqual(r.json()["detail"], detail)
        self.assertEqual(self.fake.calls, [])

    def test_search_respects_time_slot(self):
        r = client.post("/search/natural", json={**BODY, "min_time": 30})
        self.assertEqual(r.status_code, 200)
        games = r.json()["games"]
        self.assertEqual(len(games), 5)
        for g in games:
            self.assertGreaterEqual(g["ComMaxPlaytime"], 30)
            self.assertLessEqual(g["ComMaxPlaytime"], 60)

    def test_search_open_ended_time_slot(self):
        # "2 hr or more" 칸: max_time이 null이면 상한 없이 120분 이상 전체
        r = client.post("/search/natural", json={**BODY, "min_time": 120, "max_time": None})
        self.assertEqual(r.status_code, 200)
        games = r.json()["games"]
        self.assertEqual(len(games), 5)
        for g in games:
            self.assertGreaterEqual(g["ComMaxPlaytime"], 120)

    def test_complex_search_without_client_is_503(self):
        set_client(None)
        r = client.post("/search/natural", json=BODY)
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["detail"], "Natural language search is temporarily unavailable")

    def test_local_search_and_refresh_without_client(self):
        set_client(None)
        flags = client.get("/").json()
        self.assertTrue(flags["natural_search"])
        self.assertFalse(flags["explanations"])
        body = {**BODY, "query": "협력 보드게임 추천해 주세요.", "min_time": 30}
        first = client.post("/search/natural", json=body)
        self.assertEqual(first.status_code, 200)
        shown = {g["BGGId"] for g in first.json()["games"]}
        refreshed = client.post("/search/natural", json={**body, "exclude_ids": list(shown)})
        self.assertEqual(refreshed.status_code, 200)
        for game in refreshed.json()["games"]:
            self.assertNotIn(game["BGGId"], shown)
            self.assertEqual(game["MatchedMechanics"], ["Cooperative Game"])
            self.assertLessEqual(game["MinPlayers"], 4)
            self.assertGreaterEqual(game["MaxPlayers"], 4)
            self.assertTrue(30 <= game["ComMaxPlaytime"] <= 60)

    def test_refresh_exhaustion_and_rerank_outage_have_distinct_statuses(self):
        idx = idx_of("Pandemic")
        index = make_index(idx)
        index.present[:] = False
        index.present[idx] = True
        ns.set_index(index)
        self.fake.intent = QueryIntent("a thematic shared crisis")
        body = {**BODY, "query": "팀원들이 힘을 합쳐 위기를 해결하는 게임"}
        first = client.post("/search/natural", json=body)
        self.assertEqual(first.status_code, 200)
        shown = [g["BGGId"] for g in first.json()["games"]]
        refresh_body = {**body, "exclude_ids": shown}
        self.fake.rerank_error = GeminiError("mock service unavailable")
        self.fake.calls.clear()
        exhausted = client.post("/search/natural", json=refresh_body)
        self.assertEqual(exhausted.status_code, 404)
        self.assertEqual(exhausted.json()["reason"], "refresh_exhausted")
        self.assertEqual(exhausted.json()["detail"], "No games match the selected conditions")
        self.assertEqual(self.fake.calls, [])

        index.present[idx_of("Ghost Stories")] = True
        outage = client.post("/search/natural", json=refresh_body)
        self.assertEqual(outage.status_code, 503)
        self.assertEqual(outage.json()["reason"], "service_unavailable")
        self.assertEqual(outage.json()["detail"], "Natural language search is temporarily unavailable")
        self.assertEqual([call[0] for call in self.fake.calls], ["rerank"])


    def test_refresh_with_unreviewed_games_is_not_reported_as_exhausted(self):
        from unittest.mock import patch

        set_client(SelectiveGeminiClient(QueryIntent("a shared objective"), self.fake.query_vector))
        first = client.post("/search/natural", json=BODY)
        self.assertEqual(first.status_code, 200)
        shown = [g["BGGId"] for g in first.json()["games"]]
        with patch.object(ns, "MAX_REFRESH_BATCHES", 0):
            response = client.post("/search/natural", json={**BODY, "exclude_ids": shown})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["reason"], "validation_unavailable")

    def test_gemini_error_is_503(self):
        self.fake.error = GeminiError("boom")
        r = client.post("/search/natural", json=BODY)
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["detail"], "Natural language search is temporarily unavailable")

    def test_budget_exhausted_is_503(self):
        gemini.budget = DailyBudget(0)
        r = client.post("/search/natural", json=BODY)
        self.assertEqual(r.status_code, 503)

    def test_rate_limit_is_429(self):
        for _ in range(10):
            self.assertEqual(client.post("/search/natural", json=BODY).status_code, 200)
        r = client.post("/search/natural", json=BODY)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()["detail"], "Too many requests")

    def test_existing_recommend_unaffected_without_key(self):
        set_client(None)
        r = client.post("/recommend", json={"game_name": "Catan", "players": 4, "max_time": 120})
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
