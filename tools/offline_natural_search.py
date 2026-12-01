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
    retrieval: str = ""


CONCEPTS = (
    Concept("Cooperative Game", r"\b(?:co-?op(?:erative|eration)?|cooperat(?:e|ing)|work together)\b|협력|협동|공동 목표", "mechanics"),
    Concept("Dice Rolling", r"\b(?:dice(?: rolling)?|roll (?:a die|dice))\b|주사위(?:\s*굴림)?", "mechanics"),
    Concept("Hidden Roles", r"\b(?:hidden|secret) (?:roles?|identit(?:y|ies)|allegiances?)\b|숨은 (?:정체|역할)|(?:정체|신분|역할)(?:를|을)?\s*(?:숨기|감추)|비밀 역할", "mechanics"),
    Concept("Strategy", r"\bstrateg(?:y|ic)\b|전략", "categories"),
    Concept("Deduction", r"\b(?:deduction|deductive reasoning)\b|추리", "mechanics"),
    Concept("beginner friendly", r"\b(?:beginner(?:s|[- ]friendly)?|newcomers?|easy to learn|new to board games)\b|초보자?|입문|배우기 쉬(?:운|운지)?|(?:보드게임을?\s*)?처음\s*(?:접하는|하는|해보는)\s*(?:친구들?|사람들?)?", "weight"),
    Concept("Player Elimination", r"\b(?:player elimination|knocked out players|players? (?:getting )?eliminated)\b|(?:중도\s*)?탈락(?:하는\s*(?:사람|플레이어))?|게임 중 탈락", "mechanics"),
    Concept("betraying allies", r"\b(?:betray(?:al|ing)?(?: (?:your |their )?(?:allies|teammates))?|turn against (?:your |their )?(?:allies|teammates))\b|(?:동료를\s*)?배신|변절", "gameplay",
            r"\b(?:traitors?|betray\w*|saboteurs?|sabotag\w*|double.cross\w*)\b"),
    Concept("decisions outweigh luck", r"\b(?:skill (?:and strategy )?(?:over|rather than) luck|low luck|minimal luck|little luck|deterministic play)\b|운(?:보다는?|에\s*기대기\s*보다)\s*(?:실력|전략)(?:과\s*(?:실력|전략))?(?:이|가)?\s*중요(?:하고|한|하다)?|운의\s*영향이\s*(?:적은|작은)|운이\s*거의\s*없는", "gameplay",
            r"\b(?:no (?:luck|randomness|element of luck)|(?:little|minimal|very little) (?:luck|randomness)|deterministic|skill rather than luck|almost no luck|no random elements?)\b"),
    Concept("overcome a shared crisis", r"\b(?:overcome (?:a |the )?(?:shared )?crisis|avert (?:a |the )?disaster)\b|위기(?:를)?\s*(?:극복|해결|넘기)|공동의 위기", "gameplay",
            r"\b(?:defeat|fight|stop|prevent|survive|overcome|save|defend|rescue|escape|thwart)\w*\b.{0,55}\b(?:monsters?|disaster|crisis|fire|invasion|threat|attack|outbreak|pandemic|danger|flood|starvation|diseases?|plagues?|enemy forces|aliens?|the world)\b|\b(?:crisis|disaster|outbreak|invasion)\b.{0,55}\b(?:stop|prevent|survive|overcome|defend|fight)\w*\b"),
    Concept("deliberately mislead other players", r"\b(?:bluff(?:ing)?|lying to (?:the )?other players|mislead(?:ing)? other players)\b|서로\s*거짓말(?:하면서|하고|하는)?|거짓말(?:하면서|하고|하는)?|블러핑|상대(?:를)?\s*속이", "gameplay",
            r"\b(?:bluff\w*|deceiv\w*|mislead\w*|tell\w* (?:lies|a lie)|lying to|pretend\w* to be)\b"),
    Concept("identify the culprit from clues", r"\b(?:deduce|identify|find|work out) (?:the |a )?(?:culprit|murderer|killer|perpetrator)(?: from (?:the )?clues)?\b|(?:단서를?\s*(?:모아서?|조합해서?)\s*)?(?:범인|살인범)(?:을)?\s*(?:추리|추적|찾|밝히)", "gameplay",
            r"(?=.*\b(?:murder(?:er|ed)?|crime|culprit|killer|perpetrator|criminal)\b)(?=.*\b(?:clues?|evidence|investigat\w*|deduc\w*|solv\w*|question\w*|suspects?)\b)",
            "criminal investigation, solving a murder mystery by examining clues and questioning suspects"),
    Concept("read or mislead other players", r"\b(?:read (?:the )?other players|guess (?:their|opponents') intentions|mind games|psychological (?:play|duel))\b|(?:서로\s*)?눈치(?:를)?\s*보면서\s*심리전|심리전(?:을)?\s*(?:펼치|하)?", "gameplay",
            r"\b(?:bluff\w*|mislead\w*|read (?:other|the other) players|guess (?:their|your opponents') intentions|outguess\w*|psycholog\w* (?:battle|game|duel))\b"),
)
STAY_IN_PLAY = "all players stay in the game until the end"
EXPLICIT_NEGATIVE_PROOF = {
    STAY_IN_PLAY: r"\b(?:no (?:player )?elimination|no one (?:is )?eliminated|no players? (?:are |is )?eliminated|players? (?:are |is )?never eliminated|everyone (?:stays|plays) (?:in the game )?(?:until|to) the end|all players (?:stay|play|remain) (?:in the game )?(?:until|to) the end|(?:everyone|all players) (?:remain|stay) involved throughout the game)\b",
    "decisions outweigh luck": r"\b(?:no (?:luck|randomness|element of luck)|(?:little|minimal|very little) (?:luck|randomness)|deterministic|skill rather than luck|almost no luck|no random elements?)\b",
}

PATTERNS = tuple((concept, re.compile(concept.expressions, re.I)) for concept in CONCEPTS)
BOUNDARY = re.compile(r"[,.!?;]|\b(?:and|but|with|while)\b|그리고|하지만|대신", re.I)
ALTERNATIVE = re.compile(r"\bor\b|또는|아니면|중 하나|이거나|어느 쪽|거나", re.I)
EN_NEG = re.compile(r"\b(?:no|not|without|avoid|exclude|skip)\s+(?:(?:any|a|an|the)\s+)?$", re.I)
EN_POST_NEG = re.compile(r"^[-\s]*(?:free\b|(?:games?\s+)?(?:excluded|forbidden)\b)", re.I)
EN_PREF = re.compile(r"\b(?:prefer|ideally|preferably|bonus if)\s+(?:(?:a|an|the)\s+)?$", re.I)
NEGATIVE_WORD = re.compile(
    r"\b(?:no|not|without|avoid|exclude|skip|forbidden|excluded)\b|-(?:free)\b|없이|없는|빼고|제외|말고|싫|(?:사용하|쓰|굴리)지\s*않\w*",
    re.I,
)
POST_PREF = re.compile(r"^\s*(?:is optional|would be nice|preferred|optional|이면 좋|였으면|선호|도 괜찮)", re.I)
KO_NEG = re.compile(r"^(?:\s|[이가은는을를도])*(?:게임(?:을|은)?\s*)?(?:없이|없는|빼고|제외|말고|싫|(?:사용하|쓰|굴리)지\s*않(?:는|고|아야|도록|기))")
DICE_USE = re.compile(r"\broll(?:s|ing|ed)?\s+(?:(?:the|a|one|two|three|six|attack|custom)\s+)*(?:dice|die)\b", re.I)
OPPOSING_PLAYER = re.compile(
    r"\b(?:one|another|a) player\b.{0,75}\b(?:overlord|antagonist|enemy)\b"
    r"|\bone player\b.{0,55}\bagainst (?:the )?(?:other players|rest of the group)\b", re.I,
)
QUOTE_NEG = re.compile(r"\b(?:no|not|without|never)\b", re.I)
EN_GLUE = frozenset((
    "a an the some any game games board boardgame boardgames i we want would like to play find recommend "
    "please me us for that is are has have using use it and but with while about of no not without avoid "
    "exclude skip forbidden excluded free prefer ideally preferably bonus if optional preferred be nice "
    "only must should require required"
).split())
KO_GLUE = re.compile(
    r"보드게임|게임|추천(?:해|해주세요)?|부탁|주세요|좋겠어|좋겠다|좋겠어요|좋아|였으면|이면|"
    r"선호|해볼|하고|하는|해서|가진|할 수 있는|있어야|필수|있으면|없이|없는|빼고|제외|말고|싫|(?:사용하|쓰|굴리)지\s*않(?:는|고|아야|도록|기)|"
    r"그리고|하지만|대신|싶어|괜찮아|다 같이|같이|함께|끝까지|펼치는|가볍게|즐길 수 있는|즐기는|즐길|극복|친구들과|[이가은는을를도만과게해고]"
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
            if len(part.split()) >= 4]


def _mentions(query):
    spans = sorted(
        ((m.start(), m.end(), concept) for concept, pattern in PATTERNS for m in pattern.finditer(query)),
        key=lambda item: (item[0], -(item[1] - item[0])),
    )
    found = []
    for span in spans:
        if not found or span[0] >= found[-1][1]:
            found.append(span)
    return found


def _proof(pattern, description, allow_negative):
    # Two adjacent Description sentences can jointly identify the mystery and its investigative action.
    passages = [*description, *(" ".join(pair) for pair in zip(description, description[1:]))]
    return next((p for p in passages if pattern.search(p) and (allow_negative or not QUOTE_NEG.search(p))), None)


class OfflineClient:
    def extract_intent(self, query, mechanic_names, theme_names):
        if ALTERNATIVE.search(query):
            return gemini.QueryIntent(query, needs_semantic_validation=True)
        mentions = _mentions(query)
        if not mentions:
            return gemini.QueryIntent(query, needs_semantic_validation=True)
        unknown = _unsupported_text(query, mentions)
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
                if scope == "exclude" and concept.label == "Player Elimination":
                    fields["required_gameplay"] = (*fields.get("required_gameplay", ()), STAY_IN_PLAY)
            if scope != "exclude":
                positive.append(concept.retrieval or concept.label.casefold())
        embedded_negatives = sum(len(NEGATIVE_WORD.findall(query[start:end])) for start, end, _ in mentions)
        if unknown or len(NEGATIVE_WORD.findall(query)) - embedded_negatives > scoped_negatives:
            # Retain independently understood exclusions, but decline the unexplained part.
            fields["required_gameplay"] = (*fields.get("required_gameplay", ()), "unparsed requirement")
        needs_proof = bool(fields.get("required_gameplay") or fields.get("excluded_gameplay"))
        return gemini.QueryIntent(", ".join(dict.fromkeys(positive)) or "board games", **fields,
                                  needs_semantic_validation=needs_proof)

    def embed_query(self, text):
        return semantic.encode_query(text)

    def assess(self, query, games, intent=None):
        intent = intent or self.extract_intent(query, (), ())
        recognized_proofs = {concept.label: re.compile(concept.proof, re.I)
                             for concept in CONCEPTS if concept.proof}
        recognized_proofs.update((name, re.compile(pattern, re.I)) for name, pattern in EXPLICIT_NEGATIVE_PROOF.items())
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
                if "Dice Rolling" in intent.exclude_mechanics and any(DICE_USE.search(quote) and not QUOTE_NEG.search(quote) for quote in descriptions):
                    continue
                if intent.required_weight_max is not None:
                    value = game.get("weight")
                    if value is None or not 0 < value <= intent.required_weight_max:
                        continue
                if intent.excluded_gameplay:
                    continue
                if ("overcome a shared crisis" in intent.required_gameplay
                        and OPPOSING_PLAYER.search(str(game.get("description") or ""))):
                    continue
                game_evidence = []
                for i, condition in enumerate(intent.required_gameplay):
                    pattern = recognized_proofs.get(condition)
                    quote = _proof(pattern, descriptions, condition in EXPLICIT_NEGATIVE_PROOF) if pattern else None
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
