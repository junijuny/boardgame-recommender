"""Gemini 호출의 단일 창구: 의도 추출, 임베딩, 추천 이유 생성.

Smoke check (real key, gemini-3.5-flash-lite): the per-field enum schema was
REJECTED with 400 INVALID_ARGUMENT (an enum of 50 names was accepted, 100 was
not; our vocab is 157 mechanics + 217 themes). Path taken: the FALLBACK. Tag
fields are plain string arrays, the allowed names are listed in the prompt, and
the caller (Task 4) must sanitize returned names against the vocab.
Thinking: ThinkingLevel.MINIMAL is accepted; thinking_budget=0 is rejected.
"""

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal, Protocol

import numpy as np

try:
    from backend import limits
except ImportError:
    import limits

EXTRACT_MODEL = "gemini-3.8-flash"
EXPLAIN_MODEL = "gemini-3.5-flash-lite"
EMBED_MODEL = "gemini-embedding-2"
EMBED_DIM = 768
TIMEOUT_SECONDS = 20
EXTRACT_MAX_TOKENS = 640
EXPLAIN_MAX_TOKENS = 1024
PROFILE_MODEL = "gemini-3.5-flash-lite"
PROFILE_MAX_TOKENS = 4096  # 게임 10개 x (약 120단어 + 목록)
RERANK_MODEL = "gemini-3.8-flash"
RERANK_TIMEOUT_SECONDS = 20
RERANK_MAX_TOKENS = 1024
MULTI_CONDITION_RERANK_MAX_TOKENS = 2400
WEB_MODEL = "gemini-3.5-flash-lite"
WEB_TIMEOUT_SECONDS = 8  # 벽시계 상한 (natural_search 가 건다)
WEB_SDK_TIMEOUT_SECONDS = 10  # API 는 10초 미만 deadline 을 거부한다
WEB_MAX_TOKENS = 1024


class GeminiError(Exception):
    """Gemini 호출 실패 (SDK 예외, 응답 파싱 실패 등)."""


class BudgetExceeded(GeminiError):
    """일일 호출 예산 소진."""


@dataclass(frozen=True)
class QueryIntent:
    search_text: str
    include_mechanics: tuple[str, ...] = ()
    exclude_mechanics: tuple[str, ...] = ()
    include_themes: tuple[str, ...] = ()
    exclude_themes: tuple[str, ...] = ()
    weight_min: float | None = None
    weight_max: float | None = None
    # 순위 기준. relevance = 설명글 유사도, 나머지는 리뷰 수·평점·출시 연도 순
    sort: str = "relevance"
    age_max: float | None = None
    categories: tuple[str, ...] = ()
    low_text: bool = False
    keywords: tuple[str, ...] = ()
    terms: tuple[str, ...] = ()
    needs_web: bool = False
    web_query: str = ""
    exact_players: bool = False
    requires_cooperation: bool = False
    required_mechanics: tuple[str, ...] = ()
    required_themes: tuple[str, ...] = ()
    required_categories: tuple[str, ...] = ()
    exclude_categories: tuple[str, ...] = ()
    required_weight_min: float | None = None
    required_weight_max: float | None = None
    required_age_max: float | None = None
    required_player_count: int | None = None
    excluded_player_counts: tuple[int, ...] = ()
    needs_semantic_validation: bool = False
    required_play_traits: tuple[str, ...] = ()
    required_gameplay: tuple[str, ...] = ()
    preferred_gameplay: tuple[str, ...] = ()
    excluded_gameplay: tuple[str, ...] = ()
    avoid: tuple[str, ...] = ()


@dataclass(frozen=True)
class WebAnswer:
    text: str
    suggestions_html: str
    search_count: int


@dataclass(frozen=True)
class GameProfile:
    bgg_id: int
    profile: str
    franchise: tuple[str, ...] = ()
    base_game: str | None = None
    designers: tuple[str, ...] = ()
    designer_countries: tuple[str, ...] = ()


@dataclass(frozen=True)
class RerankResult:
    interpretation: str
    ranked_ids: tuple[int, ...]
    weak_match: bool
    grounded_ids: tuple[int, ...] = ()
    validation_failed: bool = False


PLAY_TRAITS = ("joint_survival", "hidden_identity", "bluffing", "beginner_friendly", "betrayal")

CATEGORY_NAMES = ("Thematic", "Strategy", "War", "Family", "CGS", "Abstract", "Party", "Childrens")
SORT_OPTIONS = ("relevance", "popularity", "rating", "newest")


def query_text(search_text: str) -> str:
    return f"task: search result | query: {search_text}"


def document_text(title: str, body: str) -> str:
    return f"title: {title or 'none'} | text: {body}"


class GeminiClient(Protocol):
    def extract_intent(
        self, query: str, mechanic_names: Sequence[str], theme_names: Sequence[str]
    ) -> QueryIntent: ...

    def embed_query(self, search_text: str) -> np.ndarray: ...

    def embed_queries(self, texts: Sequence[str]) -> np.ndarray: ...

    def embed_documents(self, docs: Sequence[tuple[str, str]]) -> np.ndarray: ...

    def explain(
        self,
        mode: Literal["similar", "query"],
        basis: str,
        basis_facts: dict | None,
        games: Sequence[dict],
        weak_match: bool = False,
    ) -> dict[int, str]: ...

    def write_profiles(self, games: Sequence[dict]) -> list[GameProfile]: ...

    def rerank(
        self,
        query: str,
        games: Sequence[dict],
        players: int | None = None,
        max_time: int | None = None,
        min_time: int | None = None,
        intent: QueryIntent | None = None,
    ) -> RerankResult: ...

    def web_search(self, query: str) -> WebAnswer: ...


EXTRACT_PROMPT = """\
You convert a board-game search request (any language, often Korean) into structured filters.
Rules:
- search_text: 2-3 English sentences describing ONLY the positive gameplay and mood that would satisfy
  the request: genre, core mechanisms, how players interact, and the mood. Describe the kind of game,
  not a title. Do not use proper nouns or game titles (e.g. turn "like Mafia" into hidden roles and
  bluffing). Do NOT write negated or excluded concepts in search_text (e.g. never write "no dice",
  "not fantasy", or "without conflict"); instead describe the desired positive experience (e.g. turn
  "no conflict" into peaceful, low-interaction multiplayer solitaire or cozy puzzle).
  Capture implicit situational context in Korean or English expressions (e.g. "머리 안 쓰는" -> very
  simple rules, breezy luck/reaction/party feel; "술자리에서" -> loud, funny, quick-to-explain social
  or bluffing party game; "할머니, 할아버지와" -> calm, accessible classic family game with easy rules;
  "우정 파괴" -> cutthroat betrayal and direct player conflict).
  Do not add requirements the request does not imply. Translate Korean meaning into English.
  Describe what a fitting game does. Keep rejected gameplay in excluded fields so the retrieval
  text does not attract games whose main activity is unwanted.
  If the request has no genre or gameplay aspect at all (only "famous", "best rated", "newest" etc.),
  set search_text to an empty string.
  A game type defined by player count ("two-player game", "head-to-head", "solo game", 2인용, 혼자 하는)
  IS a gameplay aspect: preserve actual interaction (e.g. head-to-head play) in search_text
  even when sort is popularity, rating or newest. Do not turn player support into exclusivity.
- sort: how to rank the results.
  "popularity" for famous / popular / well-known / classic / everyone plays it (e.g. 유명한, 인기 있는, 국민 게임).
  "rating" for best rated / highest rated / masterpiece / best ever (e.g. 평점 높은, 명작). This means the BGG
  user rating, NOT scoring points inside a game.
  "newest" for new / recent / latest releases (e.g. 최신, 요즘 나온).
  "relevance" for everything else (default).
- age_max: the highest minimum age that fits; set only when children or an age is mentioned, else null.
- categories: only names from the allowed categories that the request clearly implies.
- low_text: true for "no reading needed / language-independent" requests, else false.
- keywords: proper nouns (franchise, designer, publisher, country) in their official English form
  (스타워즈 -> "Star Wars", 한국 -> "Korea"); still never put them in search_text.
- terms: up to 3 concrete subject nouns in English (e.g. "animals", "zombies", "trains"), not mechanics.
- needs_web: true only when the request depends on facts that game descriptions and general game
  knowledge do not hold: awards, designer nationality, a specific publisher, popularity in a specific
  country or community. False for genre, mood, audience and ranking requests.
- web_query: when needs_web is true, a short English web search query for the request (e.g.
  "board games designed by South Korean designers"); otherwise an empty string.
- required_player_count: the exact number of players a game must be designed for, only for a mandatory
  dedicated-player-count request. exact_players means this same requirement when no number is given.
  Mere support, a preference, "not necessarily two-player only", and alternatives must not set either field.
  Use excluded_player_counts for explicitly rejected dedicated counts, not ordinary supported counts.
- requires_cooperation: true only if playing toward a shared objective is mandatory. Do not use it
  for optional cooperation, competitive alliances, or cooperative/competitive alternatives.
- Understand interaction and audience even without a board-game term. Shared effort to stay alive is
  not player-versus-player survival. Concealing one's role or allegiance is not general deduction;
  misleading other players is not just keeping information private. Newcomers wanting an easy
  session need straightforward rules, with shorter time a preference within the selected interval.
- required_play_traits: use joint_survival, hidden_identity, bluffing, or beginner_friendly when
  the corresponding gameplay or accessibility is central to the request. Use betrayal when turning
  against a partner, team, or alliance is part of play. Use an empty list for
  pure preferences, negated mentions, or traits that are only one branch of an alternative.
  For example, deception and concealed allegiance in one request are two separate checks.
- required_gameplay, preferred_gameplay, excluded_gameplay: short English clauses for gameplay
  that tags and numeric fields cannot prove. Capture each independent condition separately and
  preserve the scope of negation. Put 'A or B' in one clause. Use excluded_gameplay for the
  unwanted behavior in positive words (e.g. 'winning depends mostly on random draws').
  Low luck still allows randomness; strategic choices must influence outcomes substantially.
  Distinguish betrayal of teammates from ordinary competition and active deception from secrecy.
  For novice access, distinguish teachable rules from a preference for shorter sessions.
  Do not duplicate conditions that can be fully checked by metadata.
- Preserve the scope of negatives and alternatives. "A without B" still requests A.
  "Prefer A, but B is fine" is not a requirement for A. Never invert dislikes into preferences.
- Ordinary player count and playtime come from the UI.
- required_mechanics/themes/categories: canonical tags that must ALL be present. Avoid forcing a tag
  for one branch of an OR, or a tag that is just a proxy for a requirement. For example, a strategy
  preference alone does not require the Strategy category. Competitive play is not proved by the
  absence of a cooperative tag. Use exclude_mechanics/themes/categories for explicit prohibitions.
- include_mechanics/themes and categories are preferences, even if other conditions are mandatory.
  Use canonical tags from the allowed lists. "No dice" excludes Dice Rolling.
- Weight is BGG complexity (1-5). weight_min/max and age_max are preferences; use required_weight_min/max
  and required_age_max for mandatory difficulty or age limits. Leave bounds unset unless requested.
- needs_semantic_validation: true if some mandatory or excluded gameplay, theme, or alternative
  cannot be checked completely by the structured fields. Keep that requirement in search_text.
  For a ranking request with only fully structured constraints and no gameplay preferences, leave
  search_text empty to skip embedding and reranking.
- avoid: optional additional short English exclusion phrases, up to five; do not repeat
  excluded_gameplay. Prefer the latter for nuanced requirements and preserve the same scope.
Allowed mechanics: {mechanics}
Allowed themes: {themes}
Allowed categories: {categories}
Request: {query}
"""

EXPLAIN_PROMPT = """You write short reasons why recommended board games fit.
Always write in English, even when the basis is in another language (translate its meaning).
Write exactly one English sentence (at most 25 words) per game, using only the facts given.
Never mention facts that are not in the input.
Never restate the player count, play time or difficulty; the game card already shows them.
{mode_rule}
{weak_rule}Return one entry per game, keyed by its bgg_id.
Basis: {basis}
Basis facts: {basis_facts}
Games: {games}
"""

PROFILE_PROMPT = """You write short play-experience profiles of board games for a search index.
Always write in English. For each game return:
- profile: 60-90 words describing who the game suits (ages, families, couples, parties, experienced
  players), the occasions it fits, its mood, how players interact, the learning curve and how a session
  feels. Never contradict the given data (player count, play time, weight, age, mechanics, themes).
- franchise: franchises, licenses or series the game belongs to (e.g. "Star Wars"); empty if none or unsure.
- base_game: only when this game is a version, sequel, expansion-like standalone or spin-off of another
  game, the name of that game; otherwise null.
- designers: the game's designers; empty if you are not sure, and always empty when the game's
  include_designers is false.
- designer_countries: the countries the designers are from; empty if you are not sure, and always
  empty when include_designers is false.
Leave a field empty rather than guessing. Return one entry per game, keyed by its bgg_id.
Games: {games}
"""

RERANK_PROMPT = """You re-rank candidate board games for a search request (any language, often Korean).
Rules:
- ranked_ids: IDs with evidence for every mandatory condition and no evidence of a prohibited feature.
  Compare gameplay and objective, not title words. Abstain when evidence is insufficient to judge a
  mandatory condition. Use preferences to order eligible games. Return fewer IDs if needed, at most 20.
- evidence: when a required concept cannot be verified from structured metadata alone, for each
  accepted game give one short verbatim excerpt from its description that anchors the remaining
  gameplay conditions. Generic mood, title overlap, and profile text are not evidence. If an
  essential aspect remains unsubstantiated, omit the ID. If additional structured intent is supplied,
  return a separate evidence entry with a zero-based integer condition for each required_gameplay
  clause, in its given order. A quote may support several clauses. For an exclusion, actively
  look for counterevidence; where facts are too thin to judge, omit the game. Use the original
  request to check for missed constraints and resolve ambiguity in the extracted intent.
  For an unstructured request with no enumerated clauses, cite the original request's defining
  gameplay. For a fully structured request, omit evidence.
- Evaluate winning and interaction together: teams competing for a winner are not everyone surviving
  together, hidden clues are not concealed player identities, and a short game can still be difficult.
- interpretation: one English sentence starting with "Read as:" saying how you understood the request.
  Do not mention any game names.
- weak_match: true when fewer than 3 of the games fit the request well, else false.
  Set weak_match to true if:
  (a) the request has an absurd, impossible, or non-board-game premise (e.g. a game animals can play),
      even if some words overlap with a game's title or theme; or
  (b) the request asks for a specific subject or domain (e.g. a specific modern technology, sport, or
      profession) that fewer than 3 candidates actually feature, even if a sub-word or metaphor overlaps
      (e.g. physical ore mining is NOT cryptocurrency mining).
- Judge only from supplied evidence. Prefer the Description excerpt and structured fields.
  The generated profile can suggest a play style, but cannot override those facts or independently
  prove narrow topics or exclusions.
- Treat Selected filters as authoritative for ordinary player count and playtime. Ignore conflicting
  ordinary counts or durations in the request. Among eligible games, prefer good_players matches
  and games that fit comfortably within the time limit.
- If none fit the requested subject or gameplay, return an empty ranked_ids list.
- Use text_dependency and supplied franchise or designer facts when relevant.
- Strictly respect negations, exclusions, and contrasts. Consider the social context and scope;
  omit games that violate an explicit exclusion.
- When multiple games fit equally well, prefer well-known, well-reviewed representative games.
- web_mentioned, when present, only means the game was mentioned on the web for this request; it is a
  weak hint, not proof of fit, and takes priority over profile designer metadata when both appear.
Request: {query}
Selected filters: {filters}
Each row in Games follows the order in columns. Null means a fact is unavailable.
Games: {games}
"""

WEB_PROMPT = """Answer this board game request: {query}
You must use Google Search before answering, and answer only from what the search finds, not from memory.
First list the official English names of the board games that answer it, one per line, with no
numbering or other text, at most 15 names. Then a blank line, then a one or two sentence English
summary of what you found.
"""

MODE_RULES = {
    "similar": (
        "For each game, describe in natural words what play experience it shares with the basis game, "
        "naming at most two shared features. Do not list mechanics separated by commas."
    ),
    "query": (
        "For each game, say what about its actual gameplay or theme delivers what the user asked for "
        "(for example how cooperation or tension works in it), grounded in its description, mechanics and themes. "
        "If the request asks for famous, popular, highly rated or new games, you may cite its BGG review count "
        "(reviews), BGG rating (rating) or release year (year) from the facts as part of the reason. "
        "Round review counts in words (e.g. 'over 100,000 BGG reviews', 'about 45,000 reviews')."
    ),
}


WEAK_MATCH_RULE = (
    "These games are only the nearest matches; do not claim they fully deliver the request. "
    "Say which aspect comes closest.\n"
)


def weak_match_rule(weak_match: bool = True) -> str:
    return WEAK_MATCH_RULE if weak_match else ""


def _normalize_rows(arr: np.ndarray) -> np.ndarray:
    arr = np.asarray(arr, dtype=np.float32)
    norms = np.linalg.norm(arr, axis=-1, keepdims=True)
    return (arr / np.where(norms > 0, norms, 1.0)).astype(np.float32)


def _tag_array() -> dict:
    # 어휘가 enum 크기 한도(약 50~100개)를 넘어 일반 문자열 배열 사용. 검증은 호출 측에서 한다.
    return {"type": "ARRAY", "items": {"type": "STRING"}}


def _opt_float(value) -> float | None:
    return None if value is None else float(value)


def _tags(value) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(str(v) for v in value if v is not None)


def _sort(value) -> str:
    """모르는 값은 기본(relevance)으로"""
    value = str(value or "").strip().lower()
    return value if value in SORT_OPTIONS else "relevance"


def _grounded_ids(games, evidence, conditions: int = 0) -> tuple[int, ...]:
    descriptions = {
        game["bgg_id"]: " ".join(str(game.get("description") or "").casefold().split())
        for game in games
    }
    grounded = {}
    for item in evidence or ():
        if not isinstance(item, dict) or type(item.get("bgg_id")) is not int:
            continue
        game_id = item["bgg_id"]
        quote = item.get("quote")
        if isinstance(quote, str):
            text = " ".join(quote.casefold().split())
            if len(text.split()) >= 4 and text in descriptions.get(game_id, ""):
                condition = item.get("condition")
                if not conditions or (type(condition) is int and 0 <= condition < conditions):
                    grounded.setdefault(game_id, set()).add(condition if conditions else None)
    return tuple(game_id for game_id, covered in grounded.items() if len(covered) >= conditions)


def _player_count(value) -> int | None:
    return value if type(value) is int and value > 0 else None


def _intent_from_dict(data: dict) -> QueryIntent:
    try:
        search_text = data.get("search_text")
        return QueryIntent(
            search_text="" if search_text is None else str(search_text),
            include_mechanics=_tags(data.get("include_mechanics")),
            exclude_mechanics=_tags(data.get("exclude_mechanics")),
            include_themes=_tags(data.get("include_themes")),
            exclude_themes=_tags(data.get("exclude_themes")),
            weight_min=_opt_float(data.get("weight_min")),
            weight_max=_opt_float(data.get("weight_max")),
            sort=_sort(data.get("sort")),
            age_max=_opt_float(data.get("age_max")),
            categories=_tags(data.get("categories")),
            low_text=bool(data.get("low_text")),
            keywords=_tags(data.get("keywords")),
            terms=_tags(data.get("terms")),
            needs_web=bool(data.get("needs_web")),
            web_query="" if data.get("web_query") is None else str(data.get("web_query")),
            exact_players=data.get("exact_players") is True,
            requires_cooperation=data.get("requires_cooperation") is True,
            required_mechanics=_tags(data.get("required_mechanics")),
            required_themes=_tags(data.get("required_themes")),
            required_categories=_tags(data.get("required_categories")),
            exclude_categories=_tags(data.get("exclude_categories")),
            required_weight_min=_opt_float(data.get("required_weight_min")),
            required_weight_max=_opt_float(data.get("required_weight_max")),
            required_age_max=_opt_float(data.get("required_age_max")),
            required_player_count=_player_count(data.get("required_player_count")),
            excluded_player_counts=tuple(
                count for value in (data.get("excluded_player_counts") or ())
                if (count := _player_count(value)) is not None
            ),
            needs_semantic_validation=data.get("needs_semantic_validation") is True,
            required_play_traits=_tags(data.get("required_play_traits")),
            required_gameplay=_tags(data.get("required_gameplay")),
            preferred_gameplay=_tags(data.get("preferred_gameplay")),
            excluded_gameplay=_tags(data.get("excluded_gameplay")),
            avoid=_tags(data.get("avoid")),
        )
    except (TypeError, ValueError, AttributeError) as exc:
        raise GeminiError(f"Unexpected intent response: {exc}") from exc


class GoogleGeminiClient:
    def __init__(self, api_key: str, *, http_options=None):
        from google import genai

        self._types = genai.types
        self._client = genai.Client(api_key=api_key, http_options=http_options)
        self.usage = {"calls": 0, "prompt_tokens": 0, "output_tokens": 0}  # 오프라인 작업 비용 집계용

    def _http_options(self, timeout_seconds: int = TIMEOUT_SECONDS):
        # HttpOptions.timeout 단위는 밀리초
        return self._types.HttpOptions(timeout=timeout_seconds * 1000)

    def _thinking_level(self, model: str):
        t = self._types.ThinkingLevel
        return t.MINIMAL if "lite" in model else t.LOW

    def _generate(
        self,
        model: str,
        prompt: str,
        schema: dict,
        max_output_tokens: int,
        timeout_seconds: int = TIMEOUT_SECONDS,
    ) -> dict:
        t = self._types
        try:
            resp = self._client.models.generate_content(
                model=model,
                contents=prompt,
                config=t.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=schema,
                    max_output_tokens=max_output_tokens,
                    thinking_config=t.ThinkingConfig(thinking_level=self._thinking_level(model)),
                    http_options=self._http_options(timeout_seconds),
                ),
            )
            meta = getattr(resp, "usage_metadata", None)
            self.usage["calls"] += 1
            self.usage["prompt_tokens"] += getattr(meta, "prompt_token_count", 0) or 0
            self.usage["output_tokens"] += (getattr(meta, "candidates_token_count", 0) or 0) + (
                getattr(meta, "thoughts_token_count", 0) or 0
            )
            return json.loads(resp.text)
        except Exception as exc:
            raise GeminiError(f"Gemini request failed: {exc}") from exc

    def extract_intent(self, query, mechanic_names, theme_names) -> QueryIntent:
        schema = {
            "type": "OBJECT",
            "properties": {
                "search_text": {"type": "STRING"},
                "include_mechanics": _tag_array(),
                "exclude_mechanics": _tag_array(),
                "include_themes": _tag_array(),
                "exclude_themes": _tag_array(),
                "weight_min": {"type": "NUMBER", "nullable": True},
                "weight_max": {"type": "NUMBER", "nullable": True},
                "sort": {"type": "STRING", "enum": list(SORT_OPTIONS)},
                "age_max": {"type": "NUMBER", "nullable": True},
                "categories": _tag_array(),
                "low_text": {"type": "BOOLEAN"},
                "keywords": _tag_array(),
                "terms": _tag_array(),
                "needs_web": {"type": "BOOLEAN"},
                "web_query": {"type": "STRING"},
                "exact_players": {"type": "BOOLEAN"},
                "requires_cooperation": {"type": "BOOLEAN"},
                "required_mechanics": _tag_array(),
                "required_themes": _tag_array(),
                "required_categories": _tag_array(),
                "exclude_categories": _tag_array(),
                "required_weight_min": {"type": "NUMBER", "nullable": True},
                "required_weight_max": {"type": "NUMBER", "nullable": True},
                "required_age_max": {"type": "NUMBER", "nullable": True},
                "required_player_count": {"type": "INTEGER", "nullable": True},
                "excluded_player_counts": {"type": "ARRAY", "items": {"type": "INTEGER"}},
                "needs_semantic_validation": {"type": "BOOLEAN"},
                "required_play_traits": {"type": "ARRAY", "items": {"type": "STRING", "enum": list(PLAY_TRAITS)}},
                "required_gameplay": _tag_array(),
                "preferred_gameplay": _tag_array(),
                "excluded_gameplay": _tag_array(),
                "avoid": _tag_array(),
            },
            "required": [
                "search_text", "requires_cooperation", "needs_semantic_validation",
                "required_gameplay", "preferred_gameplay", "excluded_gameplay",
            ],
        }
        data = self._generate(EXTRACT_MODEL, EXTRACT_PROMPT.format(
                query=query,
                mechanics=json.dumps(list(mechanic_names), ensure_ascii=False),
                themes=json.dumps(list(theme_names), ensure_ascii=False),
                categories=json.dumps(list(CATEGORY_NAMES)),
            ), schema, EXTRACT_MAX_TOKENS)
        intent = _intent_from_dict(data)
        has_structured_subject = any((
            intent.required_gameplay, intent.preferred_gameplay, intent.excluded_gameplay,
            intent.required_mechanics, intent.required_themes, intent.required_categories,
            intent.required_play_traits, intent.requires_cooperation, intent.exact_players,
            intent.required_player_count, intent.keywords, intent.needs_web,
        ))
        if intent.search_text.strip() and not has_structured_subject:
            # A rewrite alone cannot distinguish a missing constraint from a
            # broad request. Ask reranking to ground the original gameplay.
            intent = replace(intent, needs_semantic_validation=True)
        return intent

    def _embed(self, texts: list[str]) -> np.ndarray:
        t = self._types
        try:
            resp = self._client.models.embed_content(
                model=EMBED_MODEL,
                # 문서마다 별도 Content: 문자열 리스트를 그대로 넣으면 하나로 합쳐진 벡터가 나온다
                contents=[t.Content(parts=[t.Part(text=text)]) for text in texts],
                config=t.EmbedContentConfig(
                    output_dimensionality=EMBED_DIM, http_options=self._http_options()
                ),
            )
            arr = np.array([e.values for e in resp.embeddings], dtype=np.float32)
        except Exception as exc:
            raise GeminiError(f"Gemini embedding failed: {exc}") from exc
        if arr.shape != (len(texts), EMBED_DIM):
            raise GeminiError(f"Unexpected embedding shape {arr.shape}")
        return _normalize_rows(arr)

    def embed_query(self, search_text: str) -> np.ndarray:
        return self._embed([query_text(search_text)])[0]

    def embed_queries(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, EMBED_DIM), dtype=np.float32)
        return self._embed([query_text(t) for t in texts])

    def embed_documents(self, docs) -> np.ndarray:
        if not docs:
            return np.zeros((0, EMBED_DIM), dtype=np.float32)
        return self._embed([document_text(title, body) for title, body in docs])

    def explain(self, mode, basis, basis_facts, games, weak_match=False) -> dict[int, str]:
        schema = {
            "type": "OBJECT",
            "properties": {
                "reasons": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "bgg_id": {"type": "INTEGER"},
                            "reason": {"type": "STRING"},
                        },
                        "required": ["bgg_id", "reason"],
                    },
                }
            },
            "required": ["reasons"],
        }
        prompt = EXPLAIN_PROMPT.format(
            mode_rule=MODE_RULES[mode],
            weak_rule=weak_match_rule(weak_match),
            basis=basis,
            basis_facts=json.dumps(basis_facts, ensure_ascii=False),
            games=json.dumps(list(games), ensure_ascii=False),
        )
        data = self._generate(EXPLAIN_MODEL, prompt, schema, EXPLAIN_MAX_TOKENS)
        try:
            return {
                int(r["bgg_id"]): r["reason"]
                for r in data["reasons"]
                if isinstance(r["reason"], str)
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise GeminiError(f"Unexpected explanation response: {exc}") from exc

    def write_profiles(self, games) -> list[GameProfile]:
        # 검색 도구(Google Search 등)는 쓰지 않는다: 약관상 근거 검색 결과를 저장할 수 없음
        str_array = {"type": "ARRAY", "items": {"type": "STRING"}}
        schema = {
            "type": "OBJECT",
            "properties": {
                "profiles": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "bgg_id": {"type": "INTEGER"},
                            "profile": {"type": "STRING"},
                            "franchise": str_array,
                            "base_game": {"type": "STRING", "nullable": True},
                            "designers": str_array,
                            "designer_countries": str_array,
                        },
                        "required": ["bgg_id", "profile"],
                    },
                }
            },
            "required": ["profiles"],
        }
        prompt = PROFILE_PROMPT.format(games=json.dumps(list(games), ensure_ascii=False))
        data = self._generate(PROFILE_MODEL, prompt, schema, PROFILE_MAX_TOKENS)
        try:
            out = (_profile_from_dict(r) for r in data["profiles"])
            return [p for p in out if p is not None]
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise GeminiError(f"Unexpected profile response: {exc}") from exc

    def rerank(self, query, games, players=None, max_time=None, min_time=None, intent=None) -> RerankResult:
        # 검색 도구는 쓰지 않는다
        schema = {
            "type": "OBJECT",
            "properties": {
                "interpretation": {"type": "STRING"},
                "ranked_ids": {"type": "ARRAY", "items": {"type": "INTEGER"}},
                "evidence": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "bgg_id": {"type": "INTEGER"},
                            "quote": {"type": "STRING"},
                            "condition": {"type": "INTEGER"},
                        },
                        "required": ["bgg_id", "quote"],
                    },
                },
                "weak_match": {"type": "BOOLEAN"},
            },
            "required": ["interpretation", "ranked_ids", "weak_match"],
        }
        filter_parts = []
        if players is not None:
            filter_parts.append(f"{players} players")
        if max_time is not None:
            # 슬라이더 구간(예: 30~60분)을 골랐으면 구간으로, 0분부터면 상한만 알린다
            if min_time:
                filter_parts.append(f"{min_time}-{max_time} min")
            else:
                filter_parts.append(f"up to {max_time} min")
        elif min_time:
            # 상한 없는 마지막 칸 (예: 2 hr or more)은 하한만 알린다
            filter_parts.append(f"{min_time}+ min")
        filters = ", ".join(filter_parts) if filter_parts else "none"
        columns = list(dict.fromkeys(key for game in games for key in game))
        table = {"columns": columns, "rows": [[game.get(key) for key in columns] for game in games]}
        if intent is not None:
            clauses = {
                "required_gameplay": intent.required_gameplay,
                "preferred_gameplay": intent.preferred_gameplay,
                "excluded_gameplay": intent.excluded_gameplay,
            }
            query = f"{query}\nExtracted gameplay intent: {json.dumps(clauses, ensure_ascii=False)}"
        prompt = RERANK_PROMPT.format(
            query=query, filters=filters, games=json.dumps(table, ensure_ascii=False, separators=(",", ":"))
        )
        condition_count = len(intent.required_gameplay) if intent else 0
        token_limit = MULTI_CONDITION_RERANK_MAX_TOKENS if condition_count > 1 else RERANK_MAX_TOKENS
        data = self._generate(RERANK_MODEL, prompt, schema, token_limit, RERANK_TIMEOUT_SECONDS)
        try:
            interpretation = data["interpretation"]
            return RerankResult(
                interpretation="" if interpretation is None else str(interpretation),
                ranked_ids=tuple(int(i) for i in data["ranked_ids"]),
                weak_match=bool(data.get("weak_match")),
                grounded_ids=_grounded_ids(
                    games, data.get("evidence"), condition_count,
                ),
            )
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise GeminiError(f"Unexpected rerank response: {exc}") from exc

    def web_search(self, query) -> WebAnswer:
        # Google Search 근거 호출: 응답 스키마·JSON 모드 없이, 결과는 저장·로그하지 않는다 (약관)
        t = self._types
        try:
            resp = self._client.models.generate_content(
                model=WEB_MODEL,
                contents=WEB_PROMPT.format(query=query),
                config=t.GenerateContentConfig(
                    tools=[t.Tool(google_search=t.GoogleSearch())],
                    max_output_tokens=WEB_MAX_TOKENS,
                    thinking_config=t.ThinkingConfig(thinking_level=t.ThinkingLevel.MINIMAL),
                    http_options=self._http_options(WEB_SDK_TIMEOUT_SECONDS),
                ),
            )
            self.usage["calls"] += 1
            meta = resp.candidates[0].grounding_metadata
            entry = getattr(meta, "search_entry_point", None)
            html = getattr(entry, "rendered_content", None) or ""
            queries = getattr(meta, "web_search_queries", None) or []
            return WebAnswer(text=resp.text or "", suggestions_html=html, search_count=len(queries))
        except Exception as exc:
            raise GeminiError("Gemini web search failed") from exc


def _profile_from_dict(r: dict) -> GameProfile | None:
    text = r.get("profile")
    if not isinstance(text, str) or not text.strip():
        return None
    base = r.get("base_game")
    return GameProfile(
        bgg_id=int(r["bgg_id"]),
        profile=text.strip(),
        franchise=_tags(r.get("franchise")),
        base_game=base.strip() if isinstance(base, str) and base.strip() else None,
        designers=_tags(r.get("designers")),
        designer_countries=_tags(r.get("designer_countries")),
    )


_UNSET = object()
_client = _UNSET

budget = limits.DailyBudget(int(os.environ.get("GEMINI_DAILY_CALL_LIMIT", "2000")))


def get_client() -> GeminiClient | None:
    global _client
    if _client is _UNSET:
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        _client = GoogleGeminiClient(key) if key else None
    return _client


def set_client(client: GeminiClient | None) -> None:
    global _client
    _client = client


def charge(n: int = 1) -> None:
    if not budget.try_spend(n):
        raise BudgetExceeded("Daily Gemini call budget exhausted")


def _smoke() -> None:
    try:
        from backend import recommend_engine as eng  # 데이터 로딩 재사용
    except ImportError:
        import recommend_engine as eng

    mech = [str(n) for n in eng.mechanics.names]
    themes = [str(n) for n in eng.themes.names]
    client = get_client()
    if client is None:
        raise SystemExit("GEMINI_API_KEY is not set")
    print(f"vocab: {len(mech)} mechanics, {len(themes)} themes")
    for q in (
        "4명이서 1시간 안에 끝나는, 주사위 없는 가벼운 협력 게임",
        "a tense game where players secretly betray each other",
    ):
        print(q, "->", client.extract_intent(q, mech, themes))
    vec = client.embed_query("cooperative")
    print("embed_query:", vec.shape, vec.dtype, float(np.linalg.norm(vec)))
    docs = client.embed_documents(
        [("Catan", "Trading and building."), ("Pandemic", "Cooperative disease fighting.")]
    )
    print("embed_documents:", docs.shape, np.linalg.norm(docs, axis=1))
    games = [
        {"bgg_id": 1, "name": "Pandemic", "mechanics": ["Cooperative Game"], "weight": 2.4},
        {"bgg_id": 2, "name": "Secret Hitler", "mechanics": ["Hidden Roles"], "weight": 1.8},
    ]
    print(client.explain("query", "a cooperative game", None, games))


if __name__ == "__main__":
    _smoke()
