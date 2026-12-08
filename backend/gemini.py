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
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

import numpy as np

try:
    from backend import limits
except ImportError:
    import limits

EXTRACT_MODEL = "gemini-4-hydrogen"
EXTRACT_FAST_MODEL = "gemini-3.5-flash-lite"
EXTRACT_THINKING_LEVEL = "LOW"
EXTRACT_FAST_THINKING_LEVEL = "MINIMAL"
EXTRACT_TIMEOUT_SECONDS = 10  # API 는 10초 미만 deadline 을 거부하므로 SDK 상한은 10초, 실제 상한은 벽시계로 건다
EXTRACT_RETRY_ATTEMPTS = 1
EXPLAIN_MODEL = "gemini-3.5-flash-lite"
EMBED_MODEL = "gemini-embedding-2"
EMBED_DIM = 768
EMBED_TIMEOUT_SECONDS = 10
EMBED_RETRY_ATTEMPTS = 1
TIMEOUT_SECONDS = 35
EXTRACT_MAX_TOKENS = 4096
EXPLAIN_MAX_TOKENS = 1024
PROFILE_MODEL = "gemini-3.5-flash-lite"
PROFILE_MAX_TOKENS = 4096  # 게임 10개 x (약 120단어 + 목록)
RERANK_MODEL = "gemini-3.8-flash"
RERANK_FAST_MODEL = "gemini-3.5-flash-lite"
RERANK_THINKING_LEVEL = "LOW"
RERANK_FAST_THINKING_LEVEL = "MINIMAL"
RERANK_TIMEOUT_SECONDS = 10
RERANK_MAX_TOKENS = 4096
WEB_MODEL = "gemini-3.5-flash-lite"
WEB_TIMEOUT_SECONDS = 5  # 벽시계 상한 (natural_search 가 남은 예산 내에서 건다)
WEB_SDK_TIMEOUT_SECONDS = 10  # API 는 10초 미만 deadline 을 거부한다
WEB_MAX_TOKENS = 1024
RETRY_ATTEMPTS = 3
RERANK_RETRY_ATTEMPTS = 1
RETRY_INITIAL_DELAY = 1.0
RETRY_MAX_DELAY = 4.0
RETRY_STATUS_CODES = (408, 429, 500, 502, 503, 504)


class GeminiError(Exception):
    """Gemini 호출 실패 (SDK 예외, 응답 파싱 실패 등)."""


class GeminiTimeoutError(GeminiError):
    """자연어 검색 전체 시간 예산 초과."""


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
    avoid: tuple[str, ...] = ()
    year_min: int | None = None
    year_max: int | None = None
    candidate_titles: tuple[str, ...] = ()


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


CATEGORY_NAMES = ("Thematic", "Strategy", "War", "Family", "CGS", "Abstract", "Party", "Childrens")
SORT_OPTIONS = ("relevance", "popularity", "rating", "newest")


def query_text(search_text: str) -> str:
    return f"task: search result | query: {search_text}"


def document_text(title: str, body: str) -> str:
    return f"title: {title or 'none'} | text: {body}"


class GeminiClient(Protocol):
    def extract_intent(
        self, query: str, mechanic_names: Sequence[str], theme_names: Sequence[str], fast: bool = False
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
        fast: bool = False,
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
  If the request has no genre or gameplay aspect at all (only "famous", "best rated", "newest", or a
  release year/decade + ranking such as "2000년 이전 명작", "90년대 인기 게임", "best games before 2000"),
  set search_text to an empty string. Do NOT write release years or decades in search_text.
  A game type defined by player count ("two-player game", "head-to-head", "solo game", 2인용, 혼자 하는)
  IS a gameplay aspect: keep it in search_text (e.g. "a game designed for exactly two players, head-to-head")
  even when sort is popularity, rating or newest.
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
  Do NOT extract literal nouns from figurative or hyperbolic expressions (e.g. in "동물들도 이해하기 쉬운 게임" /
  "so easy even animals can play", "animals" is hyperbole for extreme simplicity, NOT an animal theme or term).
- needs_web: true only when the request depends on facts that game descriptions and general game
  knowledge do not hold: awards, designer nationality, a specific publisher, popularity in a specific
  country or community. False for genre, mood, audience and ranking requests.
- web_query: when needs_web is true, a short English web search query for the request (e.g.
  "board games designed by South Korean designers"); otherwise an empty string.
- exact_players: true only when the request specifically asks for a game designed specifically for
  a single player count (e.g. "two-player game", "head-to-head", "duel", "solo game", 2인용, 1인용,
  혼자 하는 게임), else false.
- Ignore plain player counts and play time (e.g. "for 4 players", "30 minutes"); the UI supplies them.
- Weight is BGG complexity on a 1-5 scale. Map "light/easy" (e.g. 가벼운) to a low range such as 1.0-2.5,
  and "heavy/complex" to a high range such as 3.5-5.0. Leave weight_min/weight_max null if not implied.
- include_*/exclude_*: only tags clearly implied by the request. "No dice" means exclude Dice Rolling.
  Use only names from the allowed lists.
- avoid: up to 5 short English phrases for elements, moods, themes, or traits the request explicitly
  wants to avoid (e.g. "direct conflict", "high luck", "player elimination", "heavy reading",
  "fantasy theme"); empty list if none.
- year_min / year_max: inclusive integer release-year bounds ONLY when the request explicitly mentions a
  specific year, decade, or period; otherwise null (do NOT set them for plain "newest" / "최신").
  Examples:
  - "before 2000" / "2000년 이전" / "2000년 전" -> year_min: null, year_max: 1999
  - "up to 2000" / "2000년까지" / "2000년 이하" -> year_min: null, year_max: 2000
  - "since 2015" / "2015년 이후" / "2015년부터" -> year_min: 2015, year_max: null
  - "after 2015" -> year_min: 2016, year_max: null
  - "1990s" / "90년대" -> year_min: 1990, year_max: 1999
  - "2010-2015" / "2010년에서 2015년 사이" -> year_min: 2010, year_max: 2015
- candidate_titles: up to 10 official English BoardGameGeek titles of real, well-known published board games
  that strongly satisfy the request (especially for mood, audience, genre, and thematic queries). Never invent
  fake titles. Return an empty list [] when sort != "relevance" with empty search_text, when needs_web is true,
  or when the premise is absurd/impossible.
Allowed mechanics: {mechanics}
Allowed themes: {themes}
Allowed categories: {categories}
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
- ranked_ids: bgg_ids of the games that fit the request, best fit first. Omit poor fits. At most 20 ids.
- interpretation: one English sentence starting with "Read as:" saying how you understood the request.
  Do not mention any game names.
- weak_match: true when fewer than 3 of the games fit the request well, else false.
  Set weak_match to true if:
  (a) the request has an absurd, impossible, or non-board-game premise (e.g. a game animals can play),
      even if some words overlap with a game's title or theme; or
  (b) the request asks for a specific subject or domain (e.g. a specific modern technology, sport, or
      profession) that fewer than 3 candidates actually feature, even if a sub-word or metaphor overlaps
      (e.g. physical ore mining is NOT cryptocurrency mining).
- Judge only from the facts given for each game (including profile, mechanics, themes, categories,
  franchise, designers, designer_countries, text_dependency when present); do not rely on outside
  knowledge of the games.
- Strictly respect negations, exclusions, and contrasts in the request (e.g. "no luck", "no conflict",
  "without dice", "X 말고", "X 없는"): omit or strongly demote games whose mechanics, themes, or
  profile feature what the user wants to avoid.
- Pay close attention to implicit situational and cultural context (who is playing, occasion, mood,
  and desired tension/simplicity).
- For broad mood or audience queries without a complexity request, avoid ranking heavy multi-session
  campaign games (weight >= 3.5) above accessible, iconic fits.
- Prefer a well-rounded, diverse Top 5 across distinct gameplay styles rather than repeating 3-4
  near-identical sub-mechanics (e.g. four bluffing games or four reflex games) when varied strong fits exist.
- Never include two editions, foreign-language versions, or direct reimplementations of the same game.
- When weak_match is true because of hyperbole (e.g. "so easy even animals can understand"), rank
  fallbacks by the underlying practical intent (e.g. ultra-simple rules that fit Selected filters)
  rather than literal word overlap.
- When Selected filters are given, prefer games whose good_players includes the selected player count
  and whose playtime fits comfortably.
- When multiple games fit equally well, prefer well-known, well-reviewed representative games.
- web_mentioned, when present, only means the game was mentioned on the web for this request; it is a
  weak hint, not proof of fit, and takes priority over profile designer metadata when both appear.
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


def _opt_int(value) -> int | None:
    if value is None or value == "":
        return None
    return int(round(float(value)))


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
            exact_players=bool(data.get("exact_players")),
            avoid=_tags(data.get("avoid")),
            year_min=_opt_int(data.get("year_min")),
            year_max=_opt_int(data.get("year_max")),
            candidate_titles=_tags(data.get("candidate_titles")),
        )
    except (TypeError, ValueError, AttributeError) as exc:
        raise GeminiError(f"Unexpected intent response: {exc}") from exc


def _compact_json(obj) -> str:
    """프롬프트 내 JSON 직렬화 시 불필요한 공백을 빼 정보 손실 없이 토큰을 줄인다."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


_VALID_THINKING_LEVELS = ("MINIMAL", "LOW", "MEDIUM", "HIGH")


def _configured_thinking_level(env_var: str, default: str) -> str:
    """환경 변수로 ThinkingLevel을 실험·오버라이드할 수 있게 하되, 잘못된 값은 기본값을 쓴다."""
    val = os.environ.get(env_var, "").strip().upper()
    return val if val in _VALID_THINKING_LEVELS else default


def _empty_usage() -> dict[str, int]:
    return {
        "calls": 0,
        "prompt_tokens": 0,
        "cached_tokens": 0,
        "candidates_tokens": 0,
        "thoughts_tokens": 0,
        "output_tokens": 0,
    }


class GoogleGeminiClient:
    def __init__(self, api_key: str):
        from google import genai

        self._types = genai.types
        self._client = genai.Client(
            api_key=api_key,
            http_options=self._types.HttpOptions(retry_options=self._retry_options(RETRY_ATTEMPTS)),
        )
        self._usage_lock = threading.Lock()
        self._extract_sys_cache: dict[tuple[tuple[str, ...], tuple[str, ...]], str] = {}
        self.usage = _empty_usage()  # 오프라인 작업 비용·토큰 집계용

    def _record_usage(self, resp) -> None:
        meta = getattr(resp, "usage_metadata", None)
        prompt_tok = getattr(meta, "prompt_token_count", 0) or 0
        cached_tok = getattr(meta, "cached_content_token_count", 0) or 0
        cand_tok = getattr(meta, "candidates_token_count", 0) or 0
        thought_tok = getattr(meta, "thoughts_token_count", 0) or 0
        lock = getattr(self, "_usage_lock", None)
        if lock is not None:
            lock.acquire()
        try:
            self.usage["calls"] = self.usage.get("calls", 0) + 1
            self.usage["prompt_tokens"] = self.usage.get("prompt_tokens", 0) + prompt_tok
            self.usage["cached_tokens"] = self.usage.get("cached_tokens", 0) + cached_tok
            self.usage["candidates_tokens"] = self.usage.get("candidates_tokens", 0) + cand_tok
            self.usage["thoughts_tokens"] = self.usage.get("thoughts_tokens", 0) + thought_tok
            self.usage["output_tokens"] = self.usage.get("output_tokens", 0) + cand_tok + thought_tok
        finally:
            if lock is not None:
                lock.release()

    def usage_snapshot(self) -> dict[str, int]:
        lock = getattr(self, "_usage_lock", None)
        if lock is not None:
            with lock:
                return dict(self.usage)
        return dict(self.usage)

    def _retry_options(self, attempts: int):
        return self._types.HttpRetryOptions(
            attempts=attempts,
            initial_delay=RETRY_INITIAL_DELAY,
            max_delay=RETRY_MAX_DELAY,
            http_status_codes=list(RETRY_STATUS_CODES),
        )

    def _http_options(self, timeout_seconds: int = TIMEOUT_SECONDS, retry_attempts: int | None = None):
        # HttpOptions.timeout 단위는 밀리초
        kwargs: dict = {"timeout": timeout_seconds * 1000}
        if retry_attempts is not None and hasattr(self._types, "HttpRetryOptions"):
            kwargs["retry_options"] = self._retry_options(retry_attempts)
        return self._types.HttpOptions(**kwargs)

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
        retry_attempts: int | None = None,
        thinking_level=None,
        system_instruction: str | None = None,
    ) -> dict:
        t = self._types
        if thinking_level is None:
            level = self._thinking_level(model)
        elif isinstance(thinking_level, str):
            level = getattr(t.ThinkingLevel, thinking_level)
        else:
            level = thinking_level
        config_kwargs: dict = {
            "response_mime_type": "application/json",
            "response_schema": schema,
            "max_output_tokens": max_output_tokens,
            "thinking_config": t.ThinkingConfig(thinking_level=level),
            "http_options": self._http_options(timeout_seconds, retry_attempts=retry_attempts),
        }
        if system_instruction:
            config_kwargs["system_instruction"] = system_instruction
        try:
            resp = self._client.models.generate_content(
                model=model,
                contents=prompt,
                config=t.GenerateContentConfig(**config_kwargs),
            )
            self._record_usage(resp)
            return json.loads(resp.text)
        except Exception as exc:
            raise GeminiError(f"Gemini request failed: {exc}") from exc

    def _extract_system_instruction(self, mechanic_names: Sequence[str], theme_names: Sequence[str]) -> str:
        key = (tuple(mechanic_names), tuple(theme_names))
        cache = getattr(self, "_extract_sys_cache", None)
        if cache is not None and key in cache:
            return cache[key]
        text = EXTRACT_PROMPT.format(
            mechanics=_compact_json(list(key[0])),
            themes=_compact_json(list(key[1])),
            categories=_compact_json(list(CATEGORY_NAMES)),
        )
        if cache is not None:
            cache[key] = text
        return text

    def extract_intent(self, query, mechanic_names, theme_names, fast: bool = False) -> QueryIntent:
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
                "avoid": _tag_array(),
                "year_min": {"type": "INTEGER", "nullable": True},
                "year_max": {"type": "INTEGER", "nullable": True},
                "candidate_titles": _tag_array(),
            },
            "required": ["search_text"],
        }
        model = EXTRACT_FAST_MODEL if fast else EXTRACT_MODEL
        level = (
            _configured_thinking_level("GEMINI_EXTRACT_FAST_THINKING", EXTRACT_FAST_THINKING_LEVEL)
            if fast
            else _configured_thinking_level("GEMINI_EXTRACT_THINKING", EXTRACT_THINKING_LEVEL)
        )
        data = self._generate(
            model,
            f"Request: {query}",
            schema,
            EXTRACT_MAX_TOKENS,
            timeout_seconds=EXTRACT_TIMEOUT_SECONDS,
            retry_attempts=1 if fast else EXTRACT_RETRY_ATTEMPTS,
            thinking_level=level,
            system_instruction=self._extract_system_instruction(mechanic_names, theme_names),
        )
        return _intent_from_dict(data)

    def _embed(
        self,
        texts: list[str],
        *,
        timeout_seconds: int = TIMEOUT_SECONDS,
        retry_attempts: int | None = None,
    ) -> np.ndarray:
        t = self._types
        try:
            resp = self._client.models.embed_content(
                model=EMBED_MODEL,
                # 문서마다 별도 Content: 문자열 리스트를 그대로 넣으면 하나로 합쳐진 벡터가 나온다
                contents=[t.Content(parts=[t.Part(text=text)]) for text in texts],
                config=t.EmbedContentConfig(
                    output_dimensionality=EMBED_DIM,
                    http_options=self._http_options(timeout_seconds, retry_attempts=retry_attempts),
                ),
            )
            arr = np.array([e.values for e in resp.embeddings], dtype=np.float32)
        except Exception as exc:
            raise GeminiError(f"Gemini embedding failed: {exc}") from exc
        if arr.shape != (len(texts), EMBED_DIM):
            raise GeminiError(f"Unexpected embedding shape {arr.shape}")
        return _normalize_rows(arr)

    def embed_query(self, search_text: str) -> np.ndarray:
        return self._embed(
            [query_text(search_text)],
            timeout_seconds=EMBED_TIMEOUT_SECONDS,
            retry_attempts=EMBED_RETRY_ATTEMPTS,
        )[0]

    def embed_queries(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, EMBED_DIM), dtype=np.float32)
        return self._embed(
            [query_text(t) for t in texts],
            timeout_seconds=EMBED_TIMEOUT_SECONDS,
            retry_attempts=EMBED_RETRY_ATTEMPTS,
        )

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
            basis_facts=_compact_json(basis_facts),
            games=_compact_json(list(games)),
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
        prompt = PROFILE_PROMPT.format(games=_compact_json(list(games)))
        data = self._generate(PROFILE_MODEL, prompt, schema, PROFILE_MAX_TOKENS)
        try:
            out = (_profile_from_dict(r) for r in data["profiles"])
            return [p for p in out if p is not None]
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise GeminiError(f"Unexpected profile response: {exc}") from exc

    def rerank(self, query, games, players=None, max_time=None, min_time=None, fast: bool = False) -> RerankResult:
        # 검색 도구는 쓰지 않는다
        schema = {
            "type": "OBJECT",
            "properties": {
                "interpretation": {"type": "STRING"},
                "ranked_ids": {"type": "ARRAY", "items": {"type": "INTEGER"}},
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
        prompt = f"Request: {query}\nSelected filters: {filters}\nGames: {_compact_json(list(games))}"
        model = RERANK_FAST_MODEL if fast else RERANK_MODEL
        level = (
            _configured_thinking_level("GEMINI_RERANK_FAST_THINKING", RERANK_FAST_THINKING_LEVEL)
            if fast
            else _configured_thinking_level("GEMINI_RERANK_THINKING", RERANK_THINKING_LEVEL)
        )
        data = self._generate(
            model,
            prompt,
            schema,
            RERANK_MAX_TOKENS,
            RERANK_TIMEOUT_SECONDS,
            retry_attempts=RERANK_RETRY_ATTEMPTS,
            thinking_level=level,
            system_instruction=RERANK_PROMPT,
        )
        try:
            interpretation = data["interpretation"]
            return RerankResult(
                interpretation="" if interpretation is None else str(interpretation),
                ranked_ids=tuple(int(i) for i in data["ranked_ids"]),
                weak_match=bool(data.get("weak_match")),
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
                    http_options=self._http_options(WEB_SDK_TIMEOUT_SECONDS, retry_attempts=1),
                ),
            )
            self._record_usage(resp)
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
_client_lock = threading.Lock()

budget = limits.DailyBudget(int(os.environ.get("GEMINI_DAILY_CALL_LIMIT", "2000")))


def get_client() -> GeminiClient | None:
    global _client
    if _client is _UNSET:
        with _client_lock:
            if _client is _UNSET:
                key = os.environ.get("GEMINI_API_KEY", "").strip()
                _client = GoogleGeminiClient(key) if key else None
    return _client


def set_client(client: GeminiClient | None) -> None:
    global _client
    with _client_lock:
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
