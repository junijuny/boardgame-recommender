import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import gemini, profiles, rerank
from backend.gemini import GeminiError, RerankResult, set_client
from backend.limits import DailyBudget
from backend.recommend_engine import df
from tests.gemini_fake import FakeGeminiClient

IDS = [int(x) for x in df["BGGId"].iloc[:30]]


class RerankTest(unittest.TestCase):
    def setUp(self):
        self._client = gemini._client
        self._budget = gemini.budget
        self._profiles = dict(profiles.PROFILES)
        gemini.budget = DailyBudget(100)
        self.fake = FakeGeminiClient()
        set_client(self.fake)

    def tearDown(self):
        gemini._client = self._client
        gemini.budget = self._budget
        profiles.PROFILES.clear()
        profiles.PROFILES.update(self._profiles)

    def set_result(self, interp="Read as: fine.", ids=(), weak=False):
        self.fake.rerank_result = RerankResult(interp, tuple(ids), weak)

    def test_facts_fields(self):
        profiles.PROFILES.pop(IDS[0], None)
        profiles.PROFILES[IDS[1]] = {"profile": "A calm family game."}
        f0, f1 = rerank.rerank_facts(0), rerank.rerank_facts(1)
        for f in (f0, f1):
            for key in ("bgg_id", "name", "players", "playtime", "reviews", "rating"):
                self.assertIn(key, f)
            self.assertNotIn("web_mentioned", f)
            # 값이 None이거나 빈 배열이면 토큰 절감을 위해 생략된다
            for v in f.values():
                self.assertIsNotNone(v)
                if isinstance(v, list):
                    self.assertTrue(v)
        self.assertEqual(f1["profile"], "A calm family game.")
        desc = df.iloc[0]["Description"]
        self.assertEqual(f0["profile"], (desc if isinstance(desc, str) else "")[:150])
        self.assertLessEqual(len(f0["profile"]), 150)
        self.assertTrue(rerank.rerank_facts(0, frozenset({IDS[0]}))["web_mentioned"])
        self.assertFalse(rerank.rerank_facts(0, frozenset({-1}))["web_mentioned"])

    def test_facts_omits_unknown_weight_age_and_rounds_age(self):
        saved = (df.at[1, "GameWeight"], df.at[1, "ComAgeRec"], df.at[1, "GoodPlayers"])
        try:
            df.at[1, "GameWeight"] = 0.0
            df.at[1, "ComAgeRec"] = 0.0
            df.at[1, "GoodPlayers"] = ()
            f_empty = rerank.rerank_facts(1)
            df.at[1, "GameWeight"] = 2.345
            df.at[1, "ComAgeRec"] = 8.6666666
            df.at[1, "GoodPlayers"] = (2, 4)
            f_full = rerank.rerank_facts(1)
        finally:
            df.at[1, "GameWeight"], df.at[1, "ComAgeRec"], df.at[1, "GoodPlayers"] = saved
        for key in ("weight", "age", "good_players"):
            self.assertNotIn(key, f_empty)
        self.assertEqual(f_full["weight"], 2.35)
        self.assertEqual(f_full["age"], 8.7)
        self.assertEqual(f_full["good_players"], [2, 4])

    def test_facts_include_profile_metadata_and_valid_text_dependency(self):
        profiles.PROFILES[IDS[1]] = {
            "profile": "A calm family game.",
            "franchise": ["Star Wars", "Star Wars"],
            "designers": ["Reiner Knizia"],
            "designer_countries": ["Germany", "Germany"],
        }
        profiles.PROFILES[IDS[2]] = {"profile": "Plain game.", "franchise": [], "designers": []}
        saved = (df.at[1, "LanguageEase"], df.at[2, "LanguageEase"])
        try:
            df.at[1, "LanguageEase"] = 1.2
            df.at[2, "LanguageEase"] = 27.5  # 오염 값(>5)은 생략돼야 한다
            f1, f2 = rerank.rerank_facts(1), rerank.rerank_facts(2)
        finally:
            df.at[1, "LanguageEase"], df.at[2, "LanguageEase"] = saved
        self.assertEqual(f1["franchise"], ["Star Wars"])
        self.assertEqual(f1["designers"], ["Reiner Knizia"])
        self.assertEqual(f1["designer_countries"], ["Germany"])
        self.assertEqual(f1["text_dependency"], "minimal")
        for key in ("franchise", "designers", "designer_countries", "text_dependency"):
            self.assertNotIn(key, f2)
        self.assertEqual(rerank._text_dependency(2.4), "light")
        self.assertEqual(rerank._text_dependency(4.5), "heavy")
        self.assertIsNone(rerank._text_dependency(float("nan")))
        self.assertIsNone(rerank._text_dependency(0.5))

    def test_filters_unknown_and_duplicate_ids(self):
        self.set_result(ids=[IDS[2], 999999999, IDS[2], IDS[0], IDS[5]])
        out = rerank.rerank("q", [0, 1, 2])
        self.assertEqual(out.ranked_ids, (IDS[2], IDS[0]))

    def test_caps_at_max_ids(self):
        self.set_result(ids=IDS)
        out = rerank.rerank("q", list(range(30)))
        self.assertEqual(out.ranked_ids, tuple(IDS[:20]))

    def test_interpretation_cleaned(self):
        cases = {
            "  Read as: a calm game.  ": "Read as: a calm game.",
            "a calm game": "Read as: a calm game",
            "Read as: 협력 게임": "",
            "Read as: " + "x" * 300: "",
        }
        for raw, want in cases.items():
            self.set_result(interp=raw)
            self.assertEqual(rerank.rerank("q", [0]).interpretation, want, raw)

    def test_weak_match_passes_through(self):
        self.set_result(weak=True)
        self.assertTrue(rerank.rerank("q", [0]).weak_match)

    def test_forwards_players_and_time_range(self):
        rerank.rerank("q", [0], players=2, max_time=45, min_time=30)
        self.assertEqual(self.fake.calls[-1][3:], (2, 45, 30))

    def test_charges_budget_and_propagates_errors(self):
        rerank.rerank("q", [0])
        self.assertEqual(gemini.budget.try_spend(100), False)  # 1 already spent
        self.assertEqual(self.fake.calls[0][0], "rerank")
        self.assertEqual([g["bgg_id"] for g in self.fake.calls[0][2]], [IDS[0]])
        self.fake.error = GeminiError("boom")
        with self.assertRaises(GeminiError):
            rerank.rerank("q", [0])
        gemini.budget = DailyBudget(0)
        with self.assertRaises(gemini.BudgetExceeded):
            rerank.rerank("q", [0])


if __name__ == "__main__":
    unittest.main()
