"""Bilingual local preview double. No games, expected rankings or paid clients."""
import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend import gemini, semantic


@dataclass(frozen=True)
class Concept:
    label: str
    expressions: str
    field: str
    proof: str = ""


CONCEPTS = (
    Concept("Cooperative Game", r"\b(?:co-?op(?:erative|eration)?|cooperat(?:e|ing)|work together)\b|협력|협동|공동 목표", "mechanics"),
    Concept("Dice Rolling", r"\b(?:dice(?: rolling)?|roll (?:a die|dice))\b|주사위(?: 굴림)?", "mechanics"),
    Concept("Hidden Roles", r"\b(?:hidden|secret) (?:roles?|identit(?:y|ies)|allegiances?)\b|숨은 (?:정체|역할)|정체를 숨기|비밀 역할", "mechanics"),
    Concept("Strategy", r"\bstrateg(?:y|ic)\b|전략", "categories"),
    Concept("Deduction", r"\b(?:deduction|deductive reasoning)\b|추리", "mechanics"),
    Concept("beginner friendly", r"\b(?:beginner(?:s|[- ]friendly)?|newcomers?|easy to learn)\b|초보자?|입문|배우기 쉬", "weight"),
    Concept("betraying allies", r"\b(?:betray(?:al|ing)?(?: (?:your |their )?(?:allies|teammates))?|turn against (?:your |their )?(?:allies|teammates))\b|(?:동료를\s*)?배신|변절", "gameplay",
            r"\b(?:traitors?|betray\w*|saboteurs?|sabotag\w*|double.cross\w*)\b"),
)
PATTERNS = tuple((concept, re.compile(concept.expressions, re.I)) for concept in CONCEPTS)
BOUNDARY = re.compile(r"[,.!?;]|\b(?:and|but|with|while)\b|그리고|하지만|대신", re.I)
ALTERNATIVE = re.compile(r"\bor\b|또는|아니면|중 하나|이거나|어느 쪽|거나", re.I)
EN_NEG = re.compile(r"\b(?:no|not|without|avoid|exclude|skip)\s+(?:(?:any|a|an|the)\s+)?$", re.I)
EN_POST_NEG = re.compile(r"^[-\s]*(?:free\b|(?:games?\s+)?(?:excluded|forbidden)\b)", re.I)
EN_PREF = re.compile(r"\b(?:prefer|ideally|preferably|bonus if)\s+(?:(?:a|an|the)\s+)?$", re.I)
NEGATIVE_WORD = re.compile(
    r"\b(?:no|not|without|avoid|exclude|skip|forbidden|excluded)\b|-(?:free)\b|없이|없는|빼고|제외|말고|싫",
    re.I,
)
POST_PREF = re.compile(r"^\s*(?:is optional|would be nice|preferred|optional|이면 좋|였으면|선호|도 괜찮)", re.I)
KO_NEG = re.compile(r"^(?:\s|[이가은는을를도])*(?:게임(?:을|은)?\s*)?(?:없이|없는|빼고|제외|말고|싫)")
DICE_USE = re.compile(r"\broll(?:s|ing|ed)?\s+(?:(?:the|a|one|two|three|six|attack|custom)\s+)*(?:dice|die)\b", re.I)
QUOTE_NEG = re.compile(r"\b(?:no|not|without|never)\b", re.I)
EN_GLUE = frozenset((
    "a an the some any game games board boardgame boardgames i we want would like to play find recommend "
    "please me us for that is are has have using use it and but with while about of no not without avoid "
    "exclude skip forbidden excluded free prefer ideally preferably bonus if optional preferred be nice "
    "only must should require required"
).split())
KO_GLUE = re.compile(
    r"보드게임|게임|추천(?:해|해주세요)?|부탁|주세요|좋겠어|좋겠다|좋겠어요|좋아|였으면|이면|"
    r"선호|해볼|하고|하는|가진|할 수 있는|있어야|필수|있으면|없이|없는|빼고|제외|말고|싫|"
    r"그리고|하지만|대신|싶어|괜찮아|[이가은는을를도만]"
)
PREFERENCE_FIELDS = {"mechanics": "include_mechanics", "categories": "categories", "gameplay": "preferred_gameplay"}


def _scope(left, right):
    if EN_NEG.search(left) or EN_POST_NEG.match(right) or KO_NEG.match(right):
        return "exclude"
    if EN_PREF.search(left) or POST_PREF.match(right):
        return "prefer"
    return "required"



def _unsupported_text(query, mentions):
    remainder = []
    cursor = 0
    for start, end, _ in mentions:
        remainder.append(query[cursor:start])
        cursor = end
    remainder.append(query[cursor:])
    text = KO_GLUE.sub(" ", " ".join(remainder))
    words = re.findall(r"[^\W_]+", text.casefold())
    return any(word not in EN_GLUE for word in words)


def _quotes(description):
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+", str(description or ""))
            if len(part.split()) >= 4 and not QUOTE_NEG.search(part)]


class OfflineClient:
    def extract_intent(self, query, mechanic_names, theme_names):
        if ALTERNATIVE.search(query):
            return gemini.QueryIntent(query, needs_semantic_validation=True)
        mentions = sorted(
            ((match.start(), match.end(), concept) for concept, pattern in PATTERNS for match in pattern.finditer(query)),
            key=lambda item: item[0],
        )
        if not mentions or _unsupported_text(query, mentions):
            return gemini.QueryIntent(query, needs_semantic_validation=True)
        fields = {}
        positive = []
        scoped_negatives = 0
        for i, (start, end, concept) in enumerate(mentions):
            before = query[mentions[i - 1][1] if i else 0:start]
            after = query[end:mentions[i + 1][0] if i + 1 < len(mentions) else len(query)]
            left, right = BOUNDARY.split(before)[-1], BOUNDARY.split(after)[0]
            scope = _scope(left, right)
            scoped_negatives += scope == "exclude"
            if concept.field == "weight":
                if scope == "required":
                    fields["required_weight_max"] = 2.0
                elif scope == "prefer":
                    fields["weight_max"] = 2.0
                else:
                    # Excluding beginners does not logically imply a complexity lower bound.
                    return gemini.QueryIntent(query, needs_semantic_validation=True)
            else:
                if scope == "prefer":
                    field = PREFERENCE_FIELDS[concept.field]
                elif scope == "exclude" and concept.field == "gameplay":
                    field = "excluded_gameplay"
                else:
                    field = f"{scope}_{concept.field}"
                fields[field] = (*fields.get(field, ()), concept.label)
            if scope != "exclude":
                positive.append(concept.label.casefold())
        if len(NEGATIVE_WORD.findall(query)) > scoped_negatives:
            # An unmatched negative clause must not disappear from the preview.
            return gemini.QueryIntent(query, needs_semantic_validation=True)
        needs_proof = bool(fields.get("required_gameplay") or fields.get("excluded_gameplay"))
        return gemini.QueryIntent(", ".join(dict.fromkeys(positive)) or "board games", **fields,
                                  needs_semantic_validation=needs_proof)

    def embed_query(self, text):
        return semantic.encode_query(text)

    def assess(self, query, games, intent=None):
        intent = intent or self.extract_intent(query, (), ())
        recognized_proofs = {concept.label: re.compile(concept.proof, re.I)
                             for concept in CONCEPTS if concept.proof}
        ranked, evidence = [], []
        for game in games:
            game_id = game["bgg_id"]
            descriptions = _quotes(game.get("description"))
            for field in ("mechanics", "categories"):
                labels = set(game.get(field) or ())
                if (not set(getattr(intent, f"required_{field}")).issubset(labels)
                        or set(getattr(intent, f"exclude_{field}")) & labels):
                    break
            else:
                if "Dice Rolling" in intent.exclude_mechanics and any(DICE_USE.search(quote) for quote in descriptions):
                    continue
                if intent.required_weight_max is not None:
                    value = game.get("weight")
                    if value is None or not 0 < value <= intent.required_weight_max:
                        continue
                if intent.excluded_gameplay:
                    continue
                game_evidence = []
                for i, condition in enumerate(intent.required_gameplay):
                    pattern = recognized_proofs.get(condition)
                    quote = next((q for q in descriptions if pattern and pattern.search(q)), None)
                    if quote is None:
                        break
                    game_evidence.append({"bgg_id": game_id, "quote": quote, "condition": i})
                else:
                    if not intent.needs_semantic_validation or game_evidence:
                        ranked.append(game_id)
                        evidence.extend(game_evidence)
        return ranked, evidence

    def rerank(self, query, games, players=None, max_time=None, min_time=None, intent=None):
        intent = intent or self.extract_intent(query, (), ())
        ranked, evidence = self.assess(query, games, intent)
        return gemini.RerankResult(
            "Read as: bilingual offline test double using catalog tags and literal description evidence.",
            tuple(ranked), len(ranked) < 3,
            gemini._grounded_ids(games, evidence, len(intent.required_gameplay)),
            validation_failed=bool(intent.needs_semantic_validation and games and not ranked),
        )

    def explain(self, *args, **kwargs):
        return {}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18087)
    args = parser.parse_args()
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        os.environ.pop(key, None)
    os.environ.update(NATURAL_WEB_SEARCH="0", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    from backend import main, natural_search, recommend_engine
    import uvicorn

    index = recommend_engine.embeddings
    if index is None or index.model_name != semantic.MODEL_NAME:
        raise SystemExit("Local E5 index unavailable")
    natural_search.set_index(natural_search.GeminiIndex(index.vectors, index.present))
    gemini.set_client(OfflineClient())
    semantic.load_model()
    uvicorn.run(main.app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
