"""자연어 검색 엔진: Gemini 의도 추출 + 임베딩 유사도 + 태그 일치 + 평점."""

import concurrent.futures
import inspect
import os
import re
import threading
import time
import zipfile
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

try:
    from backend import features, gemini, profiles, recommend_engine as eng, rerank, series, web_search
except ImportError:
    import features
    import gemini
    import profiles
    import recommend_engine as eng
    import rerank
    import series
    import web_search

MIN_RATING = 5.5
# 리뷰가 적은 무명 게임은 설명글이 짧고 일반적이라("우주를 탐험하는 게임입니다") 짧은 질의와
# 가장 가깝게 나와 대표 게임을 밀어낸다. 장르 화면과 같은 기준(리뷰 1,000개 이상)으로 후보를 제한
MIN_REVIEWS = 1000
POPULARITY_MODES = ("all", "mainstream", "hidden_gems")
MAINSTREAM_MIN_REVIEWS = 5000
HIDDEN_GEM_MIN_REVIEWS = 300
HIDDEN_GEM_MAX_REVIEWS = 5000
HIDDEN_GEM_MIN_RATING = 6.2
MAX_CANDIDATE_TITLES = 12
MAX_CANDIDATE_TITLE_CHARS = 80
LLM_CANDIDATE_PIN_MAX = 10
# "가장 유명한/평점 높은/최신" 질의는 설명글 유사도가 아니라 이 열의 값 순으로 고른다
SORT_COLUMNS = {"popularity": "NumUserRatings", "rating": "BayesAvgRating", "newest": "YearPublished"}
# 순위 질의에 장르 묘사도 있으면("가장 유명한 우주 게임") 임베딩 상위 이 개수 안에서만 정렬
SORT_POOL = 50
# 유사도 = 임베딩 + 태그 일치 + 단어 일치 (없는 신호는 빼고 나머지 비중으로 다시 맞춘다)
EMBEDDING_WEIGHT = 0.7
TAG_WEIGHT = 0.15
WORD_WEIGHT = 0.15
# 최종 점수 = 유사도 + 평점 + 보조 신호(추천 인원 적합도, 언어 의존도)
SIMILARITY_WEIGHT = 0.65
RATING_WEIGHT = 0.2
SOFT_WEIGHT = 0.15
MAX_WORDS = 3
MAX_AVOID = 5
MAX_WORD_CHARS = 40
AGE_RANGE = (2.0, 18.0)
YEAR_RANGE = (-4000, 2100)
_HANGUL = re.compile("[ㄱ-ㆎ가-힣]")
CACHE_SIZE = 256
# 프로필 임베딩이 있는 게임의 유사도 = (1-w)*원문 코사인 + w*프로필 코사인 (0 = 원문만, 1 = 프로필만)
PROFILE_VECTOR_WEIGHT = 0.5
PROFILE_DOC_VERSION = 1
# 점수·Reverse-RAG 합집합 상위 이 개수(시리즈당 1개)를 재정렬에 보낸다
SHORTLIST_SIZE = 18
# Reverse-RAG 후보가 DB에 이 개수 이상 매칭되면 경량 재순위 모델로 빠르게 처리한다
RERANK_CANDIDATE_FAST_MIN = 3
# 자연어 검색 전체 벽시계 예산 (네트워크·직렬화 여유 포함 사용자 체감 11초 이내 목표)
SEARCH_WALL_SECONDS = 10.2
# 1단계 의도 추출(gemini-4-hydrogen) 벽시계 상한: 초과·실패 시 경량 모델로 즉시 폴백
EXTRACT_WALL_SECONDS = 6.0
# 1단계 경량 모델(flash-lite) 폴백 상한
EXTRACT_FALLBACK_WALL_SECONDS = 2.2
# 임베딩 벽시계 상한
EMBED_WALL_SECONDS = 2.5
# Gemini API 는 10초 미만 deadline 을 거부하므로 재정렬의 상한은 벽시계로 직접 건다 (남은 전체 예산 내로 추가 절삭)
RERANK_WALL_SECONDS = 5.0
# 남은 예산이 이보다 적으면 느린 재순위(gemini-3.8-flash) 대신 경량 재순위(flash-lite)로 자동 강등
SLOW_RERANK_MIN_SECONDS = 3.2
# 남은 예산이 이보다 적으면 재순위를 건너뛰고 MMR 점수 순위를 즉시 반환
RERANK_MIN_SECONDS = 1.0
# 웹 검색 벽시계 상한 (SDK deadline 은 10초 이상이어야 하므로 직접 건다)
WEB_WALL_SECONDS = gemini.WEB_TIMEOUT_SECONDS
# 웹 검색 실행 시 이후 재순위를 위해 남겨 둘 최소 여유 시간 및 웹 검색 최소 허용 시간
WEB_RESERVE_SECONDS = 1.8
WEB_MIN_SECONDS = 1.0
# 웹 근거 id 가 이 개수 이상 필터를 통과하면 필수 조건, 미만이면 태그 하나로 쓴다
WEB_HARD_MIN = 5
WEB_WEAK_MIN = 3  # 웹 검색 성공 시 페이지의 웹 확인 게임이 이보다 적으면 약한 일치
# 프로필 메타데이터 키워드 하드 필터 최소 시리즈 수 (미만이면 소프트 가점 + 후보 상단 고정)
META_HARD_MIN = 5
# 난이도·연령 하드 필터 여유 마진 (경계선 대표 게임 탈락 방지, 범위 밖은 소프트 점수에서 감점)
WEIGHT_MARGIN = 0.4
AGE_MARGIN = 2.0
# 이중 질의 임베딩에서 원문 query 반영 비율 (0 = search_text만 사용)
RAW_QUERY_VECTOR_WEIGHT = 0.3
RANKING_COPY = {
    "popularity": "Ranked by number of BGG reviews.",
    "rating": "Ranked by BGG rating.",
    "newest": "Ranked by release year.",
}
_extract_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="extract")
_embed_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="embed")
_rerank_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="rerank")
_web_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="web")


def web_search_enabled() -> bool:
    """NATURAL_WEB_SEARCH=0 이면 웹 검색을 끈다 (평가 스크립트 등: 근거 검색 결과는 평가에 쓸 수 없다)"""
    return os.environ.get("NATURAL_WEB_SEARCH", "1").strip() != "0"


@dataclass
class NaturalResult:
    games: list[dict]
    interpretation: str | None
    weak_match: bool
    shortlist_ids: list[int]
    web: dict | None = None
    filters: dict | None = None
    timings_ms: dict[str, float] | None = None
    fallback: bool = False
    fallback_reason: str | None = None


@dataclass
class GeminiIndex:
    vectors: np.ndarray  # float32 (len(df), dim), 없는 게임은 0 행
    present: np.ndarray  # bool (len(df),)
    profile_vectors: np.ndarray | None = None  # float32 (프로필 있는 게임 수, dim)
    profile_pos: np.ndarray | None = None  # int (len(df),), profile_vectors 의 행 번호, 없으면 -1


def _read_npz(path: Path, label: str):
    """(ids, vectors) 또는 None. 모델·차원이 다르면 None"""
    if not path.exists():
        return None
    try:
        with np.load(path, allow_pickle=False) as data:
            if str(data["model_name"]) != gemini.EMBED_MODEL or int(data["dim"]) != gemini.EMBED_DIM:
                return None
            if label == "profile" and int(data["doc_version"]) != PROFILE_DOC_VERSION:
                return None
            return data["ids"], data["vectors"]
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        print(f"Warning: could not load Gemini {"" if label == "document" else label + " "}embeddings from {path}: {exc}")
        return None


def _place(ids: np.ndarray, stored: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """저장된 벡터를 eng.df 행 순서로 배치 -> (present, vectors)"""
    bgg_arr = eng.df["BGGId"].to_numpy()
    if np.array_equal(ids, bgg_arr):
        present = np.ones(len(bgg_arr), dtype=bool)
        vectors = stored if stored.dtype == np.float32 else stored.astype(np.float32)
        return present, vectors
    position = pd.Series(np.arange(len(ids)), index=ids)
    rows = position.reindex(bgg_arr)
    present = rows.notna().to_numpy()
    vectors = np.zeros((len(eng.df), stored.shape[1]), dtype=np.float32)
    vectors[present] = stored[rows[present].astype(int).to_numpy()].astype(np.float32)
    return present, vectors


def load_index(
    path: Path = features.GEMINI_EMBEDDINGS_PATH, profile_path: Path = features.PROFILE_EMBEDDINGS_PATH
) -> GeminiIndex | None:
    base = _read_npz(path, "document")
    if base is None:
        return None
    present, vectors = _place(*base)
    index = GeminiIndex(vectors=vectors, present=present)
    prof = _read_npz(profile_path, "profile")
    if prof is not None and prof[1].shape[1] == vectors.shape[1]:
        has, pvecs = _place(*prof)
        rows = np.flatnonzero(has)
        pos = np.full(len(has), -1, dtype=np.int64)
        pos[rows] = np.arange(len(rows))
        index.profile_vectors, index.profile_pos = pvecs[rows], pos
    return index


_index: GeminiIndex | None = load_index()


def set_index(index: GeminiIndex | None) -> None:
    global _index
    _index = index


def natural_search_available() -> bool:
    return gemini.get_client() is not None and _index is not None


class _LRU:
    def __init__(self, size: int = CACHE_SIZE):
        self._size = size
        self._data: OrderedDict = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                return self._data[key]
        return None

    def put(self, key, value) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._size:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


_intent_cache = _LRU()
_vector_cache = _LRU()
_rerank_cache = _LRU()


def clear_caches() -> None:
    _intent_cache.clear()
    _vector_cache.clear()
    _rerank_cache.clear()
    global _text_lower
    _text_lower = None


def _clean_tags(names, vocab: set[str], drop: set[str] = frozenset()) -> tuple[str, ...]:
    canonical = {v.lower(): v for v in vocab}
    out: list[str] = []
    for name in names:
        name = canonical.get(str(name).strip().lower())
        if name is not None and name not in drop and name not in out:
            out.append(name)
    return tuple(out)


def _clean_words(words, limit: int = MAX_WORDS) -> tuple[str, ...]:
    """영어 단어·구문만 (한글 제외), 40자 이하, 대소문자 무시 중복 제거, 최대 limit개"""
    out: list[str] = []
    for word in words:
        word = str(word).strip()
        if not word or len(word) > MAX_WORD_CHARS or _HANGUL.search(word):
            continue
        if word.lower() not in (w.lower() for w in out):
            out.append(word)
    return tuple(out[:limit])


def _clean_candidate_titles(titles) -> tuple[str, ...]:
    """Reverse-RAG 후보 게임 제목 정리: 비어 있거나 한글 포함·너무 긴 값 제외, 중복 제거."""
    out: list[str] = []
    seen: set[str] = set()
    for title in titles:
        text = str(title).strip()
        if not text or len(text) > MAX_CANDIDATE_TITLE_CHARS or _HANGUL.search(text):
            continue
        low = text.lower()
        if low not in seen:
            seen.add(low)
            out.append(text)
    return tuple(out[:MAX_CANDIDATE_TITLES])


_CANDIDATE_ALIASES = {
    "settlers of catan": "catan",
    "the settlers of catan": "catan",
    "clue": "cluedo",
    "incan gold": "diamant",
    "liars dice": "perudo",
    "avalon": "the resistance avalon",
    "werewolf": "ultimate werewolf",
    "one night werewolf": "one night ultimate werewolf",
}
_title_exact: dict[str, int] | None = None
_title_base: dict[str, int] | None = None


def _build_title_index() -> tuple[dict[str, int], dict[str, int]]:
    """Reverse-RAG 후보 제목을 BGGId로 매핑하는 이름 인덱스 (리뷰 수 많은 판본 우선)."""
    global _title_exact, _title_base
    if _title_exact is None or _title_base is None:
        exact: dict[str, int] = {}
        base: dict[str, int] = {}
        order = np.argsort(-eng.df["NumUserRatings"].to_numpy(dtype=float), kind="stable")
        ids = eng.df["BGGId"].to_numpy()
        names = eng.df["Name"].tolist()
        for idx in order:
            bid = int(ids[idx])
            raw_name = str(names[idx])
            norm = web_search._web_norm(raw_name)
            if norm and norm not in exact:
                exact[norm] = bid
            head = web_search._web_norm(raw_name.split(":", 1)[0])
            if head and head not in base:
                base[head] = bid
        _title_exact, _title_base = exact, base
    return _title_exact, _title_base


def _match_candidate_ids(titles) -> list[int]:
    """LLM이 제안한 후보 게임 제목 목록을 DB에 실존하는 BGGId 순서 목록으로 변환한다."""
    if not titles:
        return []
    exact, base = _build_title_index()
    out: list[int] = []
    seen: set[int] = set()
    for title in titles:
        norm = web_search._web_norm(title)
        norm = _CANDIDATE_ALIASES.get(norm, norm)
        bid = exact.get(norm)
        if bid is None and norm.startswith("the "):
            bid = exact.get(norm[4:])
        if bid is None and norm:
            bid = exact.get(f"the {norm}")
        if bid is None:
            head = web_search._web_norm(str(title).split(":", 1)[0])
            head = _CANDIDATE_ALIASES.get(head, head)
            bid = exact.get(head) or base.get(head)
        if bid is not None and bid not in seen:
            seen.add(bid)
            out.append(bid)
    return out


EDITABLE_FILTER_KEYS = (
    "include_mechanics",
    "exclude_mechanics",
    "include_themes",
    "exclude_themes",
    "categories",
    "weight_min",
    "weight_max",
    "age_max",
    "year_min",
    "year_max",
    "low_text",
    "exact_players",
)


def serialize_filters(intent: gemini.QueryIntent) -> dict:
    """프론트엔드 조건 칩에 표시·편집할 수 있는 구조화 필터 dict를 반환한다."""
    return {
        "include_mechanics": list(intent.include_mechanics),
        "exclude_mechanics": list(intent.exclude_mechanics),
        "include_themes": list(intent.include_themes),
        "exclude_themes": list(intent.exclude_themes),
        "categories": list(intent.categories),
        "weight_min": intent.weight_min,
        "weight_max": intent.weight_max,
        "age_max": intent.age_max,
        "year_min": intent.year_min,
        "year_max": intent.year_max,
        "low_text": bool(intent.low_text),
        "exact_players": bool(intent.exact_players),
    }


def apply_filter_overrides(intent: gemini.QueryIntent, overrides: dict | None, raw_query: str) -> gemini.QueryIntent:
    """사용자가 편집한 조건 칩(filter_overrides)을 기존 QueryIntent 위에 덮어쓰고 재검증한다."""
    if not overrides:
        return intent
    data = {
        "search_text": intent.search_text,
        "include_mechanics": intent.include_mechanics,
        "exclude_mechanics": intent.exclude_mechanics,
        "include_themes": intent.include_themes,
        "exclude_themes": intent.exclude_themes,
        "weight_min": intent.weight_min,
        "weight_max": intent.weight_max,
        "sort": intent.sort,
        "age_max": intent.age_max,
        "categories": intent.categories,
        "low_text": intent.low_text,
        "keywords": intent.keywords,
        "terms": intent.terms,
        "needs_web": intent.needs_web,
        "web_query": intent.web_query,
        "exact_players": intent.exact_players,
        "avoid": intent.avoid,
        "year_min": intent.year_min,
        "year_max": intent.year_max,
        "candidate_titles": intent.candidate_titles,
    }
    for key in EDITABLE_FILTER_KEYS:
        if key not in overrides:
            continue
        val = overrides[key]
        if key in ("include_mechanics", "exclude_mechanics", "include_themes", "exclude_themes", "categories"):
            data[key] = tuple(str(v) for v in (val or ()))
        elif key in ("low_text", "exact_players"):
            data[key] = bool(val)
        elif key in ("weight_min", "weight_max", "age_max"):
            data[key] = None if val is None else float(val)
        elif key in ("year_min", "year_max"):
            data[key] = None if val is None else int(val)
    return sanitize_intent(gemini.QueryIntent(**data), raw_query)


def _override_fingerprint(overrides: dict | None) -> tuple:
    if not overrides:
        return ()
    parts = []
    for key in EDITABLE_FILTER_KEYS:
        if key in overrides:
            val = overrides[key]
            if isinstance(val, list):
                val = tuple(val)
            parts.append((key, val))
    return tuple(parts)


MAX_WEB_QUERY_CHARS = 120


def _clean_web_query(text) -> str:
    text = str(text or "").strip()
    return "" if len(text) > MAX_WEB_QUERY_CHARS or _HANGUL.search(text) else text


def sanitize_intent(intent: gemini.QueryIntent, raw_query: str) -> gemini.QueryIntent:
    mech_vocab = {str(n) for n in eng.mechanics.names}
    theme_vocab = {str(n) for n in eng.themes.names}
    exclude_mechanics = _clean_tags(intent.exclude_mechanics, mech_vocab)
    exclude_themes = _clean_tags(intent.exclude_themes, theme_vocab)

    low, high = intent.weight_min, intent.weight_max
    low = None if low is None else min(max(float(low), 1.0), 5.0)
    high = None if high is None else min(max(float(high), 1.0), 5.0)
    if low is not None and high is not None and low > high:
        low, high = high, low

    y_min, y_max = intent.year_min, intent.year_max
    y_min = None if y_min is None else min(max(int(y_min), YEAR_RANGE[0]), YEAR_RANGE[1])
    y_max = None if y_max is None else min(max(int(y_max), YEAR_RANGE[0]), YEAR_RANGE[1])
    if y_min is not None and y_max is not None and y_min > y_max:
        y_min, y_max = y_max, y_min

    sort = intent.sort if intent.sort in gemini.SORT_OPTIONS else "relevance"
    search_text = (intent.search_text or "").strip()
    # 순위 질의("가장 유명한 게임", "2000년 이전 명작")는 장르 묘사가 없을 수 있다 → 빈 문장이면 임베딩 없이 정렬만 한다
    if not search_text and sort == "relevance":
        search_text = raw_query

    return gemini.QueryIntent(
        search_text=search_text,
        include_mechanics=_clean_tags(intent.include_mechanics, mech_vocab, set(exclude_mechanics)),
        exclude_mechanics=exclude_mechanics,
        include_themes=_clean_tags(intent.include_themes, theme_vocab, set(exclude_themes)),
        exclude_themes=exclude_themes,
        weight_min=low,
        weight_max=high,
        sort=sort,
        age_max=None if intent.age_max is None else min(max(float(intent.age_max), AGE_RANGE[0]), AGE_RANGE[1]),
        categories=_clean_tags(intent.categories, set(gemini.CATEGORY_NAMES)),
        low_text=bool(intent.low_text),
        keywords=_clean_words(intent.keywords),
        terms=_clean_words(intent.terms),
        needs_web=bool(intent.needs_web),
        web_query=_clean_web_query(intent.web_query),
        exact_players=bool(intent.exact_players),
        avoid=_clean_words(intent.avoid, limit=MAX_AVOID),
        year_min=y_min,
        year_max=y_max,
        candidate_titles=_clean_candidate_titles(intent.candidate_titles),
    )


def _supports_fast_arg(fn) -> bool:
    try:
        return "fast" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _get_intent(
    client, query: str, deadline: float | None = None
) -> tuple[gemini.QueryIntent, str | None, bool]:
    """(QueryIntent, fallback_reason, raw_fallback) 반환.
    1차 모델(gemini-4-hydrogen)이 시간 초과·오류이면 경량 모델(flash-lite)로 즉시 폴백하고,
    그마저 실패·초과하면 원문 임베딩 전용 의도(raw_fallback=True)로 강등한다.
    폴백 의도는 캐시하지 않아 다음 검색에서 정상 모델을 다시 시도한다."""
    key = query.strip().lower()
    cached = _intent_cache.get(key)
    if cached is not None:
        return cached, None, False

    mech_names = [str(n) for n in eng.mechanics.names]
    theme_names = [str(n) for n in eng.themes.names]
    remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
    primary_timeout = (
        EXTRACT_WALL_SECONDS if remaining is None else min(EXTRACT_WALL_SECONDS, max(0.05, remaining))
    )

    gemini.charge()
    primary_timed_out = False
    future = _extract_pool.submit(client.extract_intent, query, mech_names, theme_names)
    try:
        raw = future.result(timeout=primary_timeout)
        intent = sanitize_intent(raw, query)
        _intent_cache.put(key, intent)
        return intent, None, False
    except gemini.BudgetExceeded:
        raise
    except concurrent.futures.TimeoutError:
        future.cancel()
        primary_timed_out = True
    except gemini.GeminiError:
        pass

    # 1차 폴백: 경량 모델(gemini-3.5-flash-lite MINIMAL)로 빠르게 구조화 의도 추출
    if _supports_fast_arg(client.extract_intent):
        rem = None if deadline is None else deadline - time.monotonic()
        if rem is None or rem >= 1.5:
            fb_timeout = (
                EXTRACT_FALLBACK_WALL_SECONDS
                if rem is None
                else min(EXTRACT_FALLBACK_WALL_SECONDS, max(0.1, rem - 0.8))
            )
            gemini.charge()
            fb_future = _extract_pool.submit(
                client.extract_intent, query, mech_names, theme_names, fast=True
            )
            try:
                raw = fb_future.result(timeout=fb_timeout)
                reason = "extract_timeout_fast" if primary_timed_out else "extract_error_fast"
                return sanitize_intent(raw, query), reason, False
            except gemini.BudgetExceeded:
                raise
            except concurrent.futures.TimeoutError:
                fb_future.cancel()
                primary_timed_out = True
            except gemini.GeminiError:
                pass

    # 2차 폴백: 원문 질의를 그대로 임베딩 검색에 사용 (임베딩까지 실패하면 상위에서 503/504 반환)
    reason = "extract_timeout_raw" if primary_timed_out else "extract_error_raw"
    return sanitize_intent(gemini.QueryIntent(search_text=query), query), reason, True


def _get_query_vector(
    client,
    search_text: str,
    dim: int,
    raw_query: str = "",
    use_raw: bool = True,
    deadline: float | None = None,
) -> np.ndarray:
    raw_clean = raw_query.strip()
    use_dual = (
        use_raw
        and RAW_QUERY_VECTOR_WEIGHT > 0
        and bool(raw_clean)
        and raw_clean.lower() != search_text.strip().lower()
        and hasattr(client, "embed_queries")
    )
    cache_key = f"{search_text}\x1f{raw_clean.lower()}" if use_dual else search_text
    cached = _vector_cache.get(cache_key)
    if cached is not None:
        return cached
    remaining = None if deadline is None else deadline - time.monotonic()
    if remaining is not None and remaining <= 0.05:
        raise gemini.GeminiTimeoutError("Embedding deadline exceeded")
    emb_timeout = EMBED_WALL_SECONDS if remaining is None else min(EMBED_WALL_SECONDS, remaining)
    gemini.charge()
    if use_dual:
        future = _embed_pool.submit(client.embed_queries, [search_text, raw_clean])
        try:
            raw_vecs = future.result(timeout=emb_timeout)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise gemini.GeminiTimeoutError("Gemini embedding timed out") from exc
        vecs = np.asarray(raw_vecs, dtype=np.float32)
        if vecs.shape != (2, dim):
            raise gemini.GeminiError(f"Unexpected query vector shape {vecs.shape}")
        vec = (1.0 - RAW_QUERY_VECTOR_WEIGHT) * vecs[0] + RAW_QUERY_VECTOR_WEIGHT * vecs[1]
        norm = float(np.linalg.norm(vec))
        if norm > 0:
            vec = (vec / norm).astype(np.float32)
    else:
        future = _embed_pool.submit(client.embed_query, search_text)
        try:
            raw_vec = future.result(timeout=emb_timeout)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise gemini.GeminiTimeoutError("Gemini embedding timed out") from exc
        vec = np.asarray(raw_vec, dtype=np.float32)
        if vec.shape != (dim,):
            raise gemini.GeminiError(f"Unexpected query vector shape {vec.shape}")
    _vector_cache.put(cache_key, vec)
    return vec


def _tag_columns(features_, names: tuple[str, ...]) -> np.ndarray:
    lookup = {str(n): i for i, n in enumerate(features_.names)}
    return np.array([lookup[n] for n in names], dtype=int)


_text_lower: pd.Series | None = None
_text_lower_lock = threading.Lock()


def _get_text_lower() -> pd.Series:
    global _text_lower
    if _text_lower is None:
        with _text_lower_lock:
            if _text_lower is None:
                _text_lower = (eng.df["Name"].fillna("") + " " + eng.df["Description"]).str.lower()
    return _text_lower


def warm_caches() -> None:
    """첫 자연어 검색에서 지연이 생기지 않도록 TF-IDF와 소문자 설명글·제목 캐시를 미리 적재한다."""
    try:
        eng._get_tfidf_matrix()
    except ImportError:
        pass
    _get_text_lower()
    _build_title_index()


def _whole_word(text: pd.Series, word: str) -> np.ndarray:
    return text.str.contains(r"(?<!\w)" + re.escape(word.lower()) + r"(?!\w)", regex=True).to_numpy()


def _metadata_text(cand_idx: np.ndarray) -> pd.Series:
    """후보마다 프로필의 franchise, designers, designer_countries 를 이어 붙인 소문자 문자열"""
    ids = eng.df["BGGId"].to_numpy()[cand_idx]
    rows = []
    for bgg_id in ids:
        p = profiles.PROFILES.get(int(bgg_id), {})
        rows.append(" | ".join(
            str(v) for key in ("franchise", "designers", "designer_countries") for v in p.get(key) or ()
        ).lower())
    return pd.Series(rows, dtype=object)


def keyword_matches(cand_idx: np.ndarray, keywords: tuple[str, ...]) -> tuple[np.ndarray, np.ndarray]:
    """(이름+설명 일치, 프로필 메타데이터 일치) 후보 x 키워드 bool 행렬. 모두 통단어, 대소문자 무시"""
    text = _get_text_lower().iloc[cand_idx]
    meta_text = _metadata_text(cand_idx)
    text_hit = np.zeros((len(cand_idx), len(keywords)), dtype=bool)
    meta_hit = np.zeros_like(text_hit)
    for j, word in enumerate(keywords):
        text_hit[:, j] = _whole_word(text, word)
        meta_hit[:, j] = _whole_word(meta_text, word)
    return text_hit, meta_hit


def keyword_hits(cand_idx: np.ndarray, keywords: tuple[str, ...]) -> np.ndarray:
    """후보 x 키워드 bool 행렬: 이름+설명 또는 프로필 메타데이터에 키워드가 통단어로 들어 있는가"""
    text_hit, meta_hit = keyword_matches(cand_idx, keywords)
    return text_hit | meta_hit


def _word_score(cand_idx: np.ndarray, terms: tuple[str, ...]) -> np.ndarray | None:
    """설명글 TF-IDF 와 terms 의 코사인, 후보 안 최댓값 기준 0~1. 쓸 수 없으면 None"""
    if not terms:
        return None
    try:
        matrix = eng._get_tfidf_matrix()  # 임베딩이 있으면 지연 로드되므로 먼저 불러온다
    except ImportError:  # scikit-learn 이 없으면 단어 일치 신호는 끈다
        return None
    if eng.tfidf is None:
        return None
    query = eng.tfidf.transform([" ".join(terms)])
    raw = np.asarray((matrix[cand_idx] @ query.T).todense()).ravel()
    top = raw.max()
    return raw / top if top > 0 else np.zeros(len(cand_idx))


def _soft_score(cand_idx: np.ndarray, players: int, intent: gemini.QueryIntent) -> np.ndarray:
    """보조 신호 평균: 추천 인원 적합도, 언어 의존도, 난이도·연령 여유 구간 적합도, 전용 인원 적합도"""
    df = eng.df
    good = df["GoodPlayers"].to_numpy()[cand_idx]
    signals = [np.array([players in g for g in good], dtype=float)]
    if intent.low_text:
        pct = pd.Series(df["LanguageEase"].to_numpy(dtype=float)[cand_idx]).rank(pct=True).to_numpy()
        signals.append(np.where(np.isnan(pct), 0.5, 1.0 - pct))
    if intent.weight_min is not None or intent.weight_max is not None:
        w = df["GameWeight"].to_numpy(dtype=float)[cand_idx]
        known = w > 0
        dist = np.zeros(len(cand_idx), dtype=float)
        if intent.weight_min is not None:
            dist = np.maximum(dist, intent.weight_min - w)
        if intent.weight_max is not None:
            dist = np.maximum(dist, w - intent.weight_max)
        fit = np.clip(1.0 - dist / max(WEIGHT_MARGIN, 1e-6), 0.0, 1.0)
        signals.append(np.where(known, fit, 0.5))
    if intent.age_max is not None:
        age = df["ComAgeRec"].to_numpy(dtype=float)[cand_idx]
        known = age > 0
        over = np.maximum(0.0, age - intent.age_max)
        fit = np.clip(1.0 - over / max(AGE_MARGIN, 1e-6), 0.0, 1.0)
        signals.append(np.where(known, fit, 0.5))
    if intent.exact_players:
        min_p = df["MinPlayers"].to_numpy()[cand_idx]
        max_p = df["MaxPlayers"].to_numpy()[cand_idx]
        dedicated = (min_p == players) & (max_p == players)
        best_p = df["BestPlayers"].to_numpy()[cand_idx] == players if "BestPlayers" in df.columns else np.zeros(len(cand_idx), dtype=bool)
        signals.append(np.where(dedicated, 1.0, np.where(best_p, 0.75, 0.0)))
    return np.mean(signals, axis=0)


def _normalize_embedding(raw: np.ndarray) -> np.ndarray:
    """임베딩 유사도를 0~1로 환산. 단일 최댓값 이상치 왜곡과 소규모 풀 과절단을 막기 위해 백분위(25~99%)를 쓴다."""
    if len(raw) >= 4:
        low, high = float(np.percentile(raw, 25)), float(np.percentile(raw, 99))
    else:
        low, high = float(raw.min()), float(raw.max())
    return np.clip((raw - low) / max(high - low, 1e-6), 0.0, 1.0)


def _idf_weights(feats, cols: np.ndarray) -> np.ndarray:
    """특징별 IDF를 평균 1.0 기준으로 정규화한 가중치 (드문 핵심 태그일수록 비중이 크다)."""
    idf = getattr(feats, "idf", None)
    if idf is None or len(idf) == 0:
        return np.ones(len(cols), dtype=float)
    mean_idf = float(np.mean(idf))
    return idf[cols] / (mean_idf if mean_idf > 0 else 1.0)


def natural_search(
    query: str,
    players: int,
    max_time: int | None,
    exclude_ids: list[int] | None = None,
    top_n: int = 5,
    allow_web: bool = True,
    min_time: int = 0,
    popularity_mode: str = "all",
    filter_overrides: dict | None = None,
    skip_rerank: bool = False,
) -> NaturalResult:
    """플레이 시간은 양 끝을 포함한 구간 [min_time, max_time] (분). min_time을 생략하면 max_time 이하 전체,
    max_time이 None이면 min_time 이상 전체"""
    client = gemini.get_client()
    index = _index
    if client is None or index is None:
        raise RuntimeError("Natural language search is not available")

    t_start = time.perf_counter()
    deadline = time.monotonic() + SEARCH_WALL_SECONDS
    extract_ms = 0.0
    web_ms = 0.0
    embed_ms = 0.0
    rerank_ms = 0.0
    fallback_reasons: list[str] = []

    def _mark_fallback(reason: str) -> None:
        if reason and reason not in fallback_reasons:
            fallback_reasons.append(reason)

    def _fallback_summary() -> tuple[bool, str | None]:
        return bool(fallback_reasons), (",".join(fallback_reasons) if fallback_reasons else None)

    def _timings() -> dict[str, float]:
        return {
            "extract_ms": extract_ms,
            "web_ms": web_ms,
            "embed_ms": embed_ms,
            "rerank_ms": rerank_ms,
            "total_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
        }

    mode = popularity_mode if popularity_mode in POPULARITY_MODES else "all"
    t0 = time.perf_counter()
    intent, extract_fb, raw_fallback = _get_intent(client, query, deadline=deadline)
    extract_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    if extract_fb:
        _mark_fallback(extract_fb)
    if filter_overrides:
        intent = apply_filter_overrides(intent, filter_overrides, query)
    active_filters = serialize_filters(intent)
    sort_column = SORT_COLUMNS.get(intent.sort)
    has_negation = bool(intent.exclude_mechanics or intent.exclude_themes or intent.avoid)

    df = eng.df
    min_rating = HIDDEN_GEM_MIN_RATING if mode == "hidden_gems" else MIN_RATING
    mask = eng._condition_mask(players, max_time, min_rating, min_time).to_numpy() & index.present
    reviews_arr = df["NumUserRatings"].to_numpy()
    if mode == "mainstream":
        mask &= reviews_arr >= MAINSTREAM_MIN_REVIEWS
    elif mode == "hidden_gems":
        mask &= (reviews_arr >= HIDDEN_GEM_MIN_REVIEWS) & (reviews_arr <= HIDDEN_GEM_MAX_REVIEWS)
    else:
        mask &= reviews_arr >= MIN_REVIEWS
    if exclude_ids:
        mask &= eng.exclude_mask(exclude_ids).to_numpy()
    weight = df["GameWeight"].to_numpy(dtype=float)
    known = weight > 0
    if intent.weight_min is not None:
        mask &= ~known | (weight >= intent.weight_min - WEIGHT_MARGIN)
    if intent.weight_max is not None:
        mask &= ~known | (weight <= intent.weight_max + WEIGHT_MARGIN)
    if intent.age_max is not None:
        age = df["ComAgeRec"].to_numpy(dtype=float)
        mask &= ~(age > 0) | (age <= intent.age_max + AGE_MARGIN)
    if intent.year_min is not None or intent.year_max is not None:
        # BGG 데이터에서 YearPublished == 0 은 출시 연도 미상이므로 연도 조건이 있으면 제외한다
        year = df["YearPublished"].to_numpy(dtype=int)
        mask &= year != 0
        if intent.year_min is not None:
            mask &= year >= intent.year_min
        if intent.year_max is not None:
            mask &= year <= intent.year_max
    for feats, names in ((eng.mechanics, intent.exclude_mechanics), (eng.themes, intent.exclude_themes)):
        if names:
            hit = feats.binary[:, _tag_columns(feats, names)].sum(axis=1)
            mask &= np.asarray(hit).ravel() == 0

    cand_idx = np.flatnonzero(mask)
    if len(cand_idx) == 0:
        return _empty_result(active_filters, _timings())

    # 웹 근거 결과는 이 응답에만 쓰고 캐시·로그에 남기지 않는다 (Gemini API 추가 약관)
    # 웹 검색과 질의 임베딩은 서로 독립이므로 병렬로 실행해 전체 지연을 줄인다
    use_web = bool(intent.needs_web) and allow_web and web_search_enabled()
    web_ids: frozenset[int] = frozenset()
    web_info: dict | None = None
    prefetched_vec: np.ndarray | None = None
    embed_timed_out = False
    if use_web:
        available_web = deadline - time.monotonic() - WEB_RESERVE_SECONDS
        if available_web < WEB_MIN_SECONDS:
            _mark_fallback("web_skipped_deadline")
        else:
            t_web = time.perf_counter()
            web_future = _web_pool.submit(web_search.lookup, intent.web_query or query)
            web_deadline = time.monotonic() + min(WEB_WALL_SECONDS, available_web)
            if intent.search_text and not sort_column:
                t_emb = time.perf_counter()
                try:
                    prefetched_vec = _get_query_vector(
                        client,
                        intent.search_text,
                        index.vectors.shape[1],
                        raw_query=query,
                        use_raw=not has_negation,
                        deadline=deadline,
                    )
                except gemini.GeminiTimeoutError:
                    embed_timed_out = True
                except Exception:
                    web_future.cancel()
                    raise
                embed_ms = round((time.perf_counter() - t_emb) * 1000.0, 1)
            found, web_timed_out = _collect_web_lookup_status(web_future, web_deadline)
            web_ms = round((time.perf_counter() - t_web) * 1000.0, 1)
            if web_timed_out:
                _mark_fallback("web_timeout")
            if found is not None:
                web_ids, web_info = found

    # 키워드가 프로필 메타데이터(시리즈·제작자·국가)에 걸리는 후보가 충분하면(META_HARD_MIN 시리즈 이상 또는 순위 질의)
    # 필수 조건으로 쓰고, 적으면 소프트 가점 + 후보 상단 고정으로 넘겨 전체 후보가 붕괴하는 것을 막는다.
    # 웹 검색이 성공했으면 웹 근거가 필수 신호이고 프로필 제작자 정보는 부정확할 수 있어 태그로만 쓴다.
    meta_pin: np.ndarray | None = None
    if intent.keywords and web_info is None:
        text_hit, meta_hit = keyword_matches(cand_idx, intent.keywords)
        hard = meta_hit.any(axis=0)
        if hard.any():
            keep = (text_hit | meta_hit)[:, hard].all(axis=1)
            if sort_column or len(set(series.KEYS[cand_idx[keep]])) >= META_HARD_MIN:
                cand_idx = cand_idx[keep]
                if len(cand_idx) == 0:
                    return _empty_result(active_filters, _timings())
            elif keep.any():
                meta_pin = keep

    web_tag = None
    if web_ids:
        in_web = np.isin(df["BGGId"].to_numpy()[cand_idx], list(web_ids))
        # 결과는 시리즈당 1개라, 같은 시리즈 id 여럿(콜론 규칙)은 하나로 센다
        if len(set(series.KEYS[cand_idx[in_web]])) >= WEB_HARD_MIN:
            cand_idx = cand_idx[in_web]
        else:
            web_tag = in_web

    # 순위 질의에서 2인 전용/솔로 등 전용 인원 조건이 명시되면 구조화 컬럼으로 먼저 걸러낸다
    exact_applied = False
    if sort_column and intent.exact_players:
        dedicated = (df["MinPlayers"].to_numpy()[cand_idx] == players) & (
            df["MaxPlayers"].to_numpy()[cand_idx] == players
        )
        if len(set(series.KEYS[cand_idx[dedicated]])) >= top_n:
            cand_idx = cand_idx[dedicated]
            exact_applied = True
        elif "BestPlayers" in df.columns:
            best_fit = dedicated | (df["BestPlayers"].to_numpy()[cand_idx] == players)
            if len(set(series.KEYS[cand_idx[best_fit]])) >= top_n:
                cand_idx = cand_idx[best_fit]
                exact_applied = True

    tag_hits = np.zeros(len(cand_idx))
    weighted_hits = np.zeros(len(cand_idx))
    tag_weight_total = 0.0
    include_total = (
        len(intent.include_mechanics) + len(intent.include_themes) + len(intent.categories) + len(intent.keywords)
    ) + (web_tag is not None and bool(web_tag.any()))
    matched: dict[str, np.ndarray] = {}
    tag_ratio = None
    if include_total:
        for key, feats, names in (
            ("mech", eng.mechanics, intent.include_mechanics),
            ("theme", eng.themes, intent.include_themes),
        ):
            if names:
                cols = _tag_columns(feats, names)
                sub = feats.binary[cand_idx][:, cols].toarray() > 0
                weights = _idf_weights(feats, cols)
                matched[key] = sub
                tag_hits += sub.sum(axis=1)
                weighted_hits += sub @ weights
                tag_weight_total += float(weights.sum())
        if intent.categories:
            cat_cols = [f"Cat:{n}" for n in intent.categories]
            cat_hit = (df[cat_cols].to_numpy()[cand_idx] > 0).sum(axis=1)
            tag_hits += cat_hit
            weighted_hits += cat_hit
            tag_weight_total += len(intent.categories)
        if intent.keywords:
            kw_hit = keyword_hits(cand_idx, intent.keywords).sum(axis=1)
            tag_hits += kw_hit
            weighted_hits += kw_hit
            tag_weight_total += len(intent.keywords)
        if web_tag is not None and web_tag.any():
            tag_hits += web_tag
            weighted_hits += web_tag
            tag_weight_total += 1.0
        if sort_column:
            # "가장 유명한 협력 게임": 태그가 하나라도 있는 게임 안에서만 순위를 매긴다
            keep = tag_hits > 0
            if not keep.any():
                return _empty_result(active_filters, _timings())
            cand_idx, tag_hits, weighted_hits = cand_idx[keep], tag_hits[keep], weighted_hits[keep]
            matched = {k: v[keep] for k, v in matched.items()}
        tag_ratio = weighted_hits / max(tag_weight_total, 1e-6)

    # 장르 묘사가 없는 순위 질의("가장 유명한 게임")는 임베딩을 계산하지 않는다 (Gemini 호출도 줄어듦)
    # 부정·제외 조건이 있는 질의는 원문의 부정어가 밀집 벡터를 오염시키므로 긍정 search_text만 임베딩한다
    embedding = None
    if intent.search_text and not (sort_column and exact_applied and not include_total and not intent.terms):
        query_vec: np.ndarray | None = None
        if prefetched_vec is not None:
            query_vec = prefetched_vec
        elif not embed_timed_out:
            t_emb = time.perf_counter()
            try:
                query_vec = _get_query_vector(
                    client,
                    intent.search_text,
                    index.vectors.shape[1],
                    raw_query=query,
                    use_raw=not has_negation,
                    deadline=deadline,
                )
            except gemini.GeminiTimeoutError:
                embed_timed_out = True
            embed_ms = round((time.perf_counter() - t_emb) * 1000.0, 1)
        if query_vec is None and embed_timed_out:
            # 의도 추출이 성공해 태그·단어·후보·정렬 신호가 있으면 임베딩 없이 진행하고,
            # 원문 폴백이거나 다른 질의 신호가 전혀 없으면 504 시간 초과로 응답한다
            has_structured_signal = bool(
                include_total or intent.terms or intent.candidate_titles or sort_column or web_ids
            )
            if raw_fallback or not has_structured_signal:
                raise gemini.GeminiTimeoutError("Natural language search timed out")
            _mark_fallback("embed_timeout")
        if query_vec is not None:
            raw = index.vectors[cand_idx] @ query_vec
            if index.profile_vectors is not None and PROFILE_VECTOR_WEIGHT > 0:
                pos = index.profile_pos[cand_idx]
                has = pos >= 0
                if has.any():
                    prof_cos = index.profile_vectors[pos[has]] @ query_vec
                    raw[has] = (1 - PROFILE_VECTOR_WEIGHT) * raw[has] + PROFILE_VECTOR_WEIGHT * prof_cos
            embedding = _normalize_embedding(raw)

    word = _word_score(cand_idx, intent.terms)
    parts = [(w, v) for w, v in (
        (EMBEDDING_WEIGHT, embedding), (TAG_WEIGHT, tag_ratio), (WORD_WEIGHT, word)) if v is not None]
    if parts:
        similarity = sum(w * v for w, v in parts) / sum(w for w, _ in parts)
    else:
        similarity = np.zeros(len(cand_idx))

    interpretation: str | None = None
    weak_match = False
    if sort_column:
        ranked = _sorted_positions(
            cand_idx, similarity, sort_column, max(top_n, SHORTLIST_SIZE), narrow=embedding is not None,
            tag_hits=tag_hits,
        )
        picked = ranked[:top_n]
        shortlist = ranked[:SHORTLIST_SIZE]
        interpretation = RANKING_COPY[intent.sort]
        # 정렬 질의의 Score는 순위 목록(ranked, 최대 max(top_n, SHORTLIST_SIZE)개) 전체에 걸쳐
        # 1.0에서 0에 가까워지도록 고르게 퍼진다 (1위가 가장 높음)
        score = np.zeros(len(cand_idx))
        score[ranked] = 1.0 - np.arange(len(ranked)) / max(len(ranked), 1)
    else:
        score = (
            SIMILARITY_WEIGHT * similarity
            + RATING_WEIGHT * eng.rating_score(cand_idx)
            + SOFT_WEIGHT * _soft_score(cand_idx, players, intent)
        )
        # 같은 시리즈(확장·버전·외전)는 한 게임만 남기고 다양화한다
        prefer_col = "BayesAvgRating" if mode == "hidden_gems" else "NumUserRatings"
        ordered = group_series(cand_idx, score, tag_hits, prefer_col)
        pin = web_tag if (web_tag is not None and web_tag.any()) else meta_pin
        if pin is not None and pin.any():
            # 웹 또는 소수 메타데이터가 확인한 대표 게임은 점수가 낮아도 재정렬 후보에 보이도록 맨 앞에 둔다
            front = pin[ordered]
            ordered = np.concatenate([ordered[front], ordered[~front]])
        shortlist = _build_shortlist(ordered, cand_idx, intent.candidate_titles, pin)
        if skip_rerank:
            result = None
        else:
            t_rr = time.perf_counter()
            want_fast = _use_fast_rerank(intent)
            result, rr_fb = _get_rerank(
                query, players, max_time, cand_idx[shortlist], bool(exclude_ids),
                web_ids=web_ids, use_cache=not use_web, min_time=min_time,
                fast=want_fast,
                cache_extra=(
                    ()
                    if mode == "all" and not filter_overrides
                    else (mode, _override_fingerprint(filter_overrides))
                ),
                deadline=deadline,
                allow_cache_write=not raw_fallback,
            )
            rerank_ms = round((time.perf_counter() - t_rr) * 1000.0, 1)
            if rr_fb:
                _mark_fallback(rr_fb)
        if result is None:  # 재정렬 생략 또는 실패 -> 기존 순서
            picked = ordered[eng.diversify(cand_idx[ordered], score[ordered], top_n)]
        else:
            picked, padded = _compose_page(result.ranked_ids, ordered, cand_idx, top_n)
            interpretation = result.interpretation or None
            weak_match = bool(result.weak_match) or padded

    if web_info is not None:
        # 웹 검색이 성공했는데 이번 페이지에 웹이 확인한 게임이 3개 미만이면 약한 일치로 알린다
        on_page = np.isin(df["BGGId"].to_numpy()[cand_idx[picked]], list(web_ids)).sum()
        if on_page < WEB_WEAK_MIN:
            weak_match = True

    results = []
    for pos in picked:
        record = df.loc[int(cand_idx[pos]), eng.DEFAULT_COLUMNS].to_dict()
        record["Similarity"] = float(similarity[pos])
        record["Score"] = float(score[pos])
        record["MatchedMechanics"] = (
            [n for n, h in zip(intent.include_mechanics, matched["mech"][pos]) if h] if "mech" in matched else []
        )
        record["MatchedThemes"] = (
            [n for n, h in zip(intent.include_themes, matched["theme"][pos]) if h] if "theme" in matched else []
        )
        record["SortedBy"] = intent.sort
        results.append(record)
    shortlist_ids = [int(b) for b in df["BGGId"].to_numpy()[cand_idx[shortlist]]]
    is_fallback, fb_reason = _fallback_summary()
    return NaturalResult(
        results, interpretation, weak_match, shortlist_ids, web_info, active_filters, _timings(),
        fallback=is_fallback, fallback_reason=fb_reason,
    )


def _build_shortlist(
    ordered: np.ndarray,
    cand_idx: np.ndarray,
    candidate_titles: tuple[str, ...],
    pin: np.ndarray | None,
) -> np.ndarray:
    """Reverse-RAG 후보 합집합: DB 하드 필터를 통과한 LLM 제안 후보(최대 LLM_CANDIDATE_PIN_MAX개)와
    임베딩·점수 상위 후보(ordered)를 합쳐 SHORTLIST_SIZE개의 재순위 후보를 만든다."""
    llm_ids = _match_candidate_ids(candidate_titles)
    if not llm_ids or len(ordered) == 0:
        return ordered[:SHORTLIST_SIZE]

    bgg_arr = eng.df["BGGId"].to_numpy()[cand_idx]
    id_to_pos = {int(b): pos for pos, b in enumerate(bgg_arr)}
    cand_keys = series.KEYS[cand_idx]
    key_to_rep = {cand_keys[int(pos)]: int(pos) for pos in ordered}

    # 웹·메타데이터 핀이 걸린 항목은 최우선 유지
    pinned_positions: list[int] = []
    seen_pos: set[int] = set()
    if pin is not None and pin.any():
        for pos in ordered:
            p = int(pos)
            if pin[p] and p not in seen_pos:
                pinned_positions.append(p)
                seen_pos.add(p)

    # DB 하드 필터를 통과한 LLM 후보를 시리즈 대표 위치로 변환해 추가
    llm_positions: list[int] = []
    for bid in llm_ids:
        pos = id_to_pos.get(bid)
        if pos is None:
            continue
        rep = key_to_rep.get(cand_keys[pos], pos)
        if rep not in seen_pos:
            llm_positions.append(rep)
            seen_pos.add(rep)
            if len(llm_positions) >= LLM_CANDIDATE_PIN_MAX:
                break

    combined = pinned_positions + llm_positions
    for pos in ordered:
        if len(combined) >= SHORTLIST_SIZE:
            break
        p = int(pos)
        if p not in seen_pos:
            combined.append(p)
            seen_pos.add(p)
    return np.array(combined[:SHORTLIST_SIZE], dtype=int)


def _empty_result(filters: dict | None = None, timings_ms: dict[str, float] | None = None) -> NaturalResult:
    return NaturalResult([], None, False, [], None, filters, timings_ms)


def _collect_web_lookup_status(future: concurrent.futures.Future, deadline: float):
    """진행 중인 웹 검색 결과를 deadline까지 기다린다. (결과 또는 None, 시간 초과 여부) 반환."""
    remaining = max(0.0, deadline - time.monotonic())
    try:
        return future.result(timeout=remaining), False
    except concurrent.futures.TimeoutError:
        future.cancel()
        return None, True
    except Exception:
        future.cancel()
        return None, False


def _collect_web_lookup(future: concurrent.futures.Future, deadline: float):
    """진행 중인 웹 검색 결과를 deadline까지 기다린다. 실패·시간 초과면 None"""
    found, _ = _collect_web_lookup_status(future, deadline)
    return found


def _web_lookup(query: str):
    """웹 검색 (ids, 정보) 또는 None. 벽시계 상한을 넘기면 None"""
    future = _web_pool.submit(web_search.lookup, query)
    return _collect_web_lookup(future, time.monotonic() + WEB_WALL_SECONDS)


def _use_fast_rerank(intent: gemini.QueryIntent) -> bool:
    """자유 형식 제외(avoid)가 없는 질의에서 구체적 태그/키워드·웹 근거 질의이거나,
    1단계 gemini-4-hydrogen의 Reverse-RAG 후보가 DB에 충분히 매칭되면 경량 모델(flash-lite MINIMAL)로 빠르게 재순위한다.
    자유 부정어(avoid)가 있거나 후보 매칭이 부족한 까다로운 질의만 풀 모델(RERANK_MODEL)로 에스컬레이션한다."""
    if intent.avoid:
        return False
    if intent.include_mechanics or intent.include_themes or intent.keywords or intent.needs_web:
        return True
    return len(_match_candidate_ids(intent.candidate_titles)) >= RERANK_CANDIDATE_FAST_MIN


def _get_rerank(
    query: str, players: int, max_time: int | None, rows: np.ndarray, refresh: bool,
    web_ids: frozenset[int] = frozenset(), use_cache: bool = True, min_time: int = 0,
    fast: bool = False, cache_extra: tuple = (),
    deadline: float | None = None, allow_cache_write: bool = True,
):
    """(캐시된 또는 새 재정렬 결과 | None, fallback_reason | None) 반환.
    남은 전체 예산이 부족하면 느린 재순위를 경량 모델로 자동 강등하거나 재순위를 건너뛰어
    전체 검색 시간이 11초를 넘기지 않도록 보장한다."""
    base_key = (query.strip().lower(), players, min_time, max_time)
    key = base_key if not cache_extra else (*base_key, cache_extra)
    if use_cache:
        cached = _rerank_cache.get(key)
        if cached is not None:
            return cached, None

    remaining = None if deadline is None else deadline - time.monotonic()
    if remaining is not None and remaining < RERANK_MIN_SECONDS:
        return None, "rerank_skipped_deadline"

    downgraded = False
    if not fast and remaining is not None and remaining < SLOW_RERANK_MIN_SECONDS:
        fast = True
        downgraded = True

    timeout = RERANK_WALL_SECONDS if remaining is None else min(RERANK_WALL_SECONDS, remaining)
    kwargs: dict = {"players": players, "max_time": max_time, "min_time": min_time}
    if web_ids:
        kwargs["web_ids"] = web_ids
    if fast:
        kwargs["fast"] = True
    future = _rerank_pool.submit(rerank.rerank, query, [int(r) for r in rows], **kwargs)
    try:
        result = future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        future.cancel()
        return None, "rerank_timeout"
    except Exception:  # GeminiError 포함: 재정렬 실패는 기존 순서로 대체
        future.cancel()
        return None, "rerank_error"
    if use_cache and allow_cache_write and not refresh and not downgraded:
        _rerank_cache.put(key, result)
    return result, ("rerank_fast_downgrade" if downgraded else None)


def _compose_page(
    ranked_ids, ordered: np.ndarray, cand_idx: np.ndarray, top_n: int
) -> tuple[np.ndarray, bool]:
    """재정렬 순서(후보에 아직 남은 id) 뒤에 기존 순서를 이어 붙여 top_n개, 시리즈당 1개.
    반환: (cand_idx 안 위치 배열, 기존 순서로 채운 게임이 있는가)"""
    pos_of = {int(b): i for i, b in enumerate(eng.df["BGGId"].to_numpy()[cand_idx])}
    keys = series.KEYS[cand_idx]
    picked: list[int] = []
    used: set = set()
    for bgg_id in ranked_ids:
        pos = pos_of.get(int(bgg_id))
        if pos is None or keys[pos] in used:
            continue
        picked.append(pos)
        used.add(keys[pos])
        if len(picked) == top_n:
            return np.array(picked, dtype=int), False
    padded = False
    for pos in ordered:
        if keys[pos] in used:
            continue
        picked.append(int(pos))
        used.add(keys[pos])
        padded = True
        if len(picked) == top_n:
            break
    return np.array(picked, dtype=int), padded


def group_series(
    cand_idx: np.ndarray, score: np.ndarray, tag_hits: np.ndarray, prefer_col: str
) -> np.ndarray:
    """시리즈마다 대표 한 게임의 cand_idx 안 위치를 반환 (시리즈 최고 점수 내림차순).
    대표 = 태그 일치가 가장 많은 구성원 중 prefer_col 이 큰 것 (같으면 리뷰 수가 많은 것)."""
    if len(cand_idx) == 0:
        return np.zeros(0, dtype=int)
    codes, _ = pd.factorize(series.KEYS[cand_idx])
    df = eng.df
    prefer = df[prefer_col].to_numpy(dtype=float)[cand_idx]
    reviews = df["NumUserRatings"].to_numpy(dtype=float)[cand_idx]
    order = np.lexsort((-reviews, -prefer, -np.asarray(tag_hits, dtype=float)))  # 마지막 키가 1순위
    _, first = np.unique(codes[order], return_index=True)
    reps = order[first]
    best = np.full(codes.max() + 1, -np.inf)
    np.maximum.at(best, codes, score)
    return reps[np.argsort(-best[codes[reps]], kind="stable")]


def _sorted_positions(
    cand_idx: np.ndarray, similarity: np.ndarray, column: str, top_n: int, narrow: bool,
    tag_hits: np.ndarray | None = None,
) -> np.ndarray:
    """정렬 질의: (장르 묘사가 있으면 유사도 상위 SORT_POOL개 안에서) column 값이 큰 순, 같으면 리뷰 수 순.
    반환값은 cand_idx 안에서의 위치 배열."""
    pos = np.arange(len(cand_idx))
    if narrow:
        pos = np.argsort(-similarity, kind="stable")[:SORT_POOL]
    df = eng.df
    values = df[column].to_numpy(dtype=float)[cand_idx[pos]]
    reviews = df["NumUserRatings"].to_numpy(dtype=float)[cand_idx[pos]]
    order = np.lexsort((-reviews, -values))  # 마지막 키가 1순위
    pos = pos[order]
    # 같은 시리즈는 한 게임만: 정렬 순위를 점수로 삼아 시리즈별 대표를 고른다
    hits = np.zeros(len(cand_idx)) if tag_hits is None else tag_hits
    rank_score = 1.0 - np.arange(len(pos)) / max(len(pos), 1)
    return pos[group_series(cand_idx[pos], rank_score, hits[pos], column)][:top_n]
