import unittest

from backend import gemini
from tools.offline_natural_search import OfflineClient


PAIRS = (
    ("협력하는 게임", "a cooperative game", {"required_mechanics": ("Cooperative Game",)}),
    ("주사위 없이 협력하는 게임", "cooperative game with no dice",
     {"required_mechanics": ("Cooperative Game",), "exclude_mechanics": ("Dice Rolling",)}),
    ("숨은 정체를 가진 게임", "a game with hidden identities",
     {"required_mechanics": ("Hidden Roles",)}),
    ("동료를 배신하는 게임", "a game about betraying allies",
     {"required_gameplay": ("betraying allies",), "needs_semantic_validation": True}),
    ("전략 게임", "a strategy game", {"required_categories": ("Strategy",)}),
    ("초보자도 할 수 있는 게임", "a game for beginners", {"required_weight_max": 2.0}),
    ("주사위 없이 협동하고 추리였으면 좋겠어", "cooperative game without dice, preferably deduction",
     {"required_mechanics": ("Cooperative Game",), "exclude_mechanics": ("Dice Rolling",),
      "include_mechanics": ("Deduction",)}),
    ("주사위 없는 전략 게임, 초보자였으면 좋겠어", "strategy game without dice, preferably beginner friendly",
     {"required_categories": ("Strategy",), "exclude_mechanics": ("Dice Rolling",), "weight_max": 2.0}),
    ("비밀 역할 빼고 추리하는 게임", "a deduction game without hidden roles",
     {"required_mechanics": ("Deduction",), "exclude_mechanics": ("Hidden Roles",)}),
    ("협력 말고 전략 게임", "a strategy game, no cooperation",
     {"required_categories": ("Strategy",), "exclude_mechanics": ("Cooperative Game",)}),
    ("배신 없는 협력 게임", "a cooperative game without betrayal",
     {"required_mechanics": ("Cooperative Game",), "excluded_gameplay": ("betraying allies",)}),
    ("협력 중 하나 또는 전략", "cooperative or strategy", {"needs_semantic_validation": True}),
)


class OfflineNaturalSearchTest(unittest.TestCase):
    def setUp(self):
        self.double = OfflineClient()

    def test_bilingual_intent_parity(self):
        for korean, english, fields in PAIRS:
            with self.subTest(query=english):
                ko = self.double.extract_intent(korean, (), ())
                en = self.double.extract_intent(english, (), ())
                for name, expected in fields.items():
                    self.assertEqual(getattr(ko, name), expected)
                    self.assertEqual(getattr(en, name), expected)
                if ko.search_text != korean:
                    self.assertEqual(ko, en)

    def test_dice_negation_never_becomes_a_positive_tag(self):
        for query in (
            "주사위를 사용하지 않는 협력 게임",
            "협동 게임, 주사위를 쓰지 않는",
            "주사위를 굴리지 않고 협력하는 게임",
            "a cooperative game without any dice",
            "strategy game, dice-free",
            "운보다 실력과 전략이 중요하고 주사위를 사용하지 않는 게임",
            "cooperative escape rooms with no dice",
        ):
            with self.subTest(query=query):
                intent = self.double.extract_intent(query, (), ())
                self.assertIn("Dice Rolling", intent.exclude_mechanics)
                self.assertNotIn("Dice Rolling", intent.required_mechanics)
                self.assertNotIn("dice", intent.search_text.casefold())

    def test_explicit_crime_inquiry_requires_both_subject_and_investigation(self):
        facts = [
            {"bgg_id": 1, "description": "The players gather clues to identify the murderer."},
            {"bgg_id": 2, "description": "Compare clues to calculate the value of the potion."},
            {"bgg_id": 3, "description": "The players are criminals competing to steal a prize."},
        ]
        result = self.double.rerank("identify the culprit from clues", facts)
        self.assertEqual(result.ranked_ids, (1,))
        self.assertEqual(result.grounded_ids, (1,))

    def test_shared_crisis_excludes_an_explicit_opposing_player(self):
        facts = [
            {"bgg_id": 1, "mechanics": ["Cooperative Game"],
             "description": "Players work together to defeat the monsters."},
            {"bgg_id": 2, "mechanics": ["Cooperative Game"],
             "description": "Players try to defeat the monsters. One player acts as the overlord."},
        ]
        result = self.double.rerank("cooperative game to overcome a shared crisis", facts)
        self.assertEqual(result.ranked_ids, (1,))

    def test_elimination_exclusion_needs_affirmative_evidence_of_continued_play(self):
        facts = [
            {"bgg_id": 1, "mechanics": ["Party"], "description": "There is no player elimination in this game."},
            {"bgg_id": 2, "mechanics": ["Party"], "description": "Everyone starts with three action cards."},
            {"bgg_id": 3, "mechanics": ["Player Elimination"], "description": "There is no player elimination in this game."},
        ]
        result = self.double.rerank("a game without player elimination", facts)
        self.assertEqual(result.ranked_ids, (1,))
        self.assertEqual(result.grounded_ids, (1,))

    def test_grounding_is_literal_and_negated_excerpt_is_not_evidence(self):
        facts = [
            {"bgg_id": 1, "description": "One player is a traitor who sabotages their teammates."},
            {"bgg_id": 2, "description": "No player is a traitor in this game."},
            {"bgg_id": 3, "description": "Players work together to deliver passengers."},
        ]
        ranked, evidence = self.double.assess("betraying allies", facts)
        self.assertEqual(ranked, [1])
        self.assertIn(evidence[0]["quote"], facts[0]["description"])
        self.assertEqual(gemini._grounded_ids(facts, evidence, 1), (1,))
        self.assertEqual(self.double.rerank("betraying allies", facts).grounded_ids, (1,))

    def test_dice_use_in_description_vetoes_missing_tag(self):
        facts = [
            {"bgg_id": 1, "mechanics": ["Cooperative Game"], "description": "The players roll two dice each turn."},
            {"bgg_id": 2, "mechanics": ["Cooperative Game"], "description": "Players use cards to solve puzzles as a team."},
            {"bgg_id": 3, "mechanics": ["Cooperative Game", "Dice Rolling"], "description": "Use cards to face enemies."},
        ]
        result = self.double.rerank("cooperative game with no dice", facts)
        self.assertEqual(result.ranked_ids, (2,))
        self.assertEqual(result.grounded_ids, ())

    def test_unknown_exclusion_and_alternative_do_not_approve_candidates(self):
        game = {"bgg_id": 1, "mechanics": ["Cooperative Game"], "description": "Everyone plays together to win."}
        for query in ("cooperative or strategic", "cooperative game with no player elimination", "cooperative horror game"):
            with self.subTest(query=query):
                result = self.double.rerank(query, [game])
                self.assertFalse(result.ranked_ids)
                self.assertTrue(result.validation_failed)
