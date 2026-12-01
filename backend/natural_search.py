"""자연어 검색 엔진: Gemini 의도 추출 + 임베딩 유사도 + 태그 일치 + 평점."""

import concurrent.futures
import os
import re
import threading
import zipfile
from collections import OrderedDict
from copy import deepcopy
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
MAX_REFRESH_BATCHES = 2
MIN_REFRESH_APPROVALS = 4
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
_HANGUL = re.compile("[ㄱ-ㆎ가-힣]")
CACHE_SIZE = 256
# 프로필 임베딩이 있는 게임의 유사도 = (1-w)*원문 코사인 + w*프로필 코사인 (0 = 원문만, 1 = 프로필만)
PROFILE_VECTOR_WEIGHT = 0.5
PROFILE_DOC_VERSION = 1
# 점수 상위 이 개수(시리즈당 1개)를 재정렬에 보낸다
SHORTLIST_SIZE = 25
# Gemini API 는 10초 미만 deadline 을 거부하므로 재정렬의 상한은 벽시계로 직접 건다
RERANK_WALL_SECONDS = 12
# 웹 검색 벽시계 상한 (SDK deadline 은 10초 이상이어야 하므로 직접 건다)
WEB_WALL_SECONDS = gemini.WEB_TIMEOUT_SECONDS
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
# 복합 문장은 부분 일치로 전용 인원을 확정하지 않는다.
_EXCLUSIVE_ONLY = re.compile(
    r"(?:2\s*인\s*전용\s*(?:보드\s*)?게임"
    r"|(?:2|two)[- ]player(?:-only| only) (?:board )?games?"
    r"|(?:board )?games? for exactly two players)[.!?]?",
    re.IGNORECASE,
)

# Explicitly ambiguous requests are left to structured intent extraction.
_AMBIGUOUS_PLAY_TRAITS = re.compile(
    r"말고|제외|빼고|없이|않|아니|싫|피하고|필요\s*없|상관\s*없|또는|거나|이든|든지|"
    r"보다는|보단|대신|가능하면|되도록|가급적|선호|(?:이면|라면)\s*(?:좋|더)|\b(?:not|without|either|or|prefer|optional)\b",
    re.IGNORECASE,
)
_TRAIT_CUES = {
    "team": re.compile(r"협력|협동|팀워크|힘을?\s*(?:합|모)|서로\s*(?:돕|도우|도와)|공동", re.I),
    "shared_survival": re.compile(
        r"(?:다\s*같이|함께|모두)[^,.!?]{0,10}(?:살아\s*남|버티|생존)", re.I
    ),
    "survival": re.compile(r"살아\s*남|(?:함께|모두)\s*버티|생존|\bstay alive\b|\bsurviv", re.I),
    "hidden_identity": re.compile(
        r"(?:정체|신분|소속|진영|역할)[^,.!?]{0,12}(?:숨기|감추|들키지|비밀)"
        r"|(?:비밀|숨겨진)\s*(?:정체|역할|신분|진영)|\b(?:hidden|secret) (?:roles?|identit(?:y|ies))\b", re.I
    ),
    "bluffing": re.compile(r"거짓말|허풍|블러핑|허세|상대를?\s*속|서로[^,.!?]{0,12}속이|\bbluff", re.I),
    "betrayal": re.compile(
        r"배신|배반|변절|(?:동맹|같은\s*편)[^,.!?]{0,12}(?:깨|저버|등을\s*돌)|\bbetray", re.I
    ),
    "newcomers": re.compile(
        r"초보|입문|처음\s*(?:접|배|하|해|인)|게임\s*경험이?\s*(?:적|거의|없)|익숙하지|보드게임이?\s*낯선|\b(?:beginners?|newcomers?)\b", re.I
    ),
    "light": re.compile(r"가볍|쉽게|쉬운|간단|부담\s*없|금방\s*배|\b(?:easy|lightweight)\b", re.I),
}
_SURVIVAL_DESCRIPTION = (
    r"\b(?:surviv(?:e[ds]?|ing|al)|stay(?:ing)? alive|keep (?:everyone|the team) alive|"
    r"avoid (?:starvation|freezing|death)|make it out alive)\b"
)
_HIDDEN_IDENTITY_DESCRIPTION = (
    r"\b(?:hidden|secret|concealed|unknown) (?:roles?|identit(?:y|ies)|allegiances?|factions?)\b"
    r"|\b(?:roles?|identit(?:y|ies)|allegiances?|factions?) (?:are|remain|is|must be kept) (?:a )?(?:hidden|secret|concealed)\b"
)
_BLUFF_DESCRIPTION = r"\b(?:bluff(?:s|ed|ing)?|deceiv(?:e|es|ing)|lying to|tell(?:s|ing)? (?:lies|a lie)|mislead(?:s|ing)?)\b"
_BETRAYAL_DESCRIPTION = (
    r"\b(?:betray\w*|turn(?:s|ing)? against (?:your|their) (?:team|allies)|"
    r"switch(?:es|ing)? (?:sides|allegiances))\b"
)
# An explicit light beginner session uses a conservative dataset proxy.
BEGINNER_WEIGHT_MAX = 2.0

_LOCAL_KOREAN = re.compile(
    r"(?:(?P<rank>가장\s+유명한|인기\s*있는|평점\s*높은|최신)\s+)?"
    r"(?:(?P<coop>협력(?:형)?)\s*)?(?:보드\s*)?게임"
    r"(?:을?\s*추천(?:\s*해\s*줘(?:요)?|\s*해\s*주세요)?)?[.!?]?"
)
_LOCAL_SORTS = {"가장유명한": "popularity", "인기있는": "popularity", "평점높은": "rating", "최신": "newest"}
RANKING_COPY = {
    "popularity": "Ranked by number of BGG reviews.",
    "rating": "Ranked by BGG rating.",
    "newest": "Ranked by release year.",
}
_rerank_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="rerank")
_web_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="web")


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
    empty_reason: str | None = None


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
    position = pd.Series(np.arange(len(ids)), index=ids)
    rows = position.reindex(eng.df["BGGId"].to_numpy())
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
    return _index is not None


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
_refresh_locks = [threading.Lock() for _ in range(64)]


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


MAX_WEB_QUERY_CHARS = 120


def _clean_web_query(text) -> str:
    text = str(text or "").strip()
    return "" if len(text) > MAX_WEB_QUERY_CHARS or _HANGUL.search(text) else text


def _play_traits(query: str) -> tuple[str, ...]:
    if _AMBIGUOUS_PLAY_TRAITS.search(re.sub(r"부담\s*없이", "", query)):
        return ()
    cues = {name for name, pattern in _TRAIT_CUES.items() if pattern.search(query)}
    if "shared_survival" in cues:
        cues.update(("team", "survival"))
    return tuple(
        trait for trait, required_cues in (
            ("joint_survival", {"team", "survival"}),
            ("hidden_identity", {"hidden_identity"}),
            ("bluffing", {"bluffing"}),
            ("betrayal", {"betrayal"}),
            ("beginner_friendly", {"newcomers", "light"}),
        )
        if required_cues <= cues
    )


def _play_evidence(rows: np.ndarray, traits: tuple[str, ...]) -> np.ndarray:
    games = eng.df.iloc[rows]
    descriptions = games["Description"].fillna("")
    matches = np.ones(len(rows), dtype=bool)

    def tagged(name):
        columns = _tag_columns(eng.mechanics, _clean_tags((name,), set(eng.mechanics.names)))
        return eng.mechanics.binary[rows][:, columns].getnnz(axis=1) > 0

    if "joint_survival" in traits:
        matches &= tagged("Cooperative Game") & descriptions.str.contains(_SURVIVAL_DESCRIPTION, case=False).to_numpy()
    if "hidden_identity" in traits:
        matches &= tagged("Hidden Roles") | descriptions.str.contains(_HIDDEN_IDENTITY_DESCRIPTION, case=False).to_numpy()
    if "bluffing" in traits:
        matches &= tagged("Betting and Bluffing") | descriptions.str.contains(_BLUFF_DESCRIPTION, case=False).to_numpy()
    if "betrayal" in traits:
        matches &= tagged("Traitor Game") | descriptions.str.contains(_BETRAYAL_DESCRIPTION, case=False).to_numpy()
    if "beginner_friendly" in traits:
        weights = games["GameWeight"].to_numpy()
        matches &= (weights > 0) & (weights <= BEGINNER_WEIGHT_MAX)
    return matches


def _clean_clauses(clauses: tuple[str, ...], limit: int = 8) -> tuple[str, ...]:
    unique = {}
    for clause in clauses:
        cleaned = " ".join(clause.split())[:180]
        if cleaned:
            unique.setdefault(cleaned.casefold(), cleaned)
    return tuple(unique.values())[:limit]


def sanitize_intent(intent: gemini.QueryIntent, raw_query: str) -> gemini.QueryIntent:
    mech_vocab = {str(n) for n in eng.mechanics.names}
    theme_vocab = {str(n) for n in eng.themes.names}
    exclude_mechanics = _clean_tags(intent.exclude_mechanics, mech_vocab)
    exclude_themes = _clean_tags(intent.exclude_themes, theme_vocab)
    category_vocab = set(gemini.CATEGORY_NAMES)
    exclude_categories = _clean_tags(intent.exclude_categories, category_vocab)
    required_mechanics = _clean_tags(intent.required_mechanics, mech_vocab)
    if intent.requires_cooperation and "Cooperative Game" in mech_vocab:
        required_mechanics = tuple(dict.fromkeys((*required_mechanics, "Cooperative Game")))
    required_themes = _clean_tags(intent.required_themes, theme_vocab)
    required_categories = _clean_tags(intent.required_categories, category_vocab)
    unknown_tags = any(
        {str(tag).strip().lower() for tag in names} - {name.lower() for name in vocab}
        for names, vocab in (
            (intent.required_mechanics + intent.exclude_mechanics, mech_vocab),
            (intent.required_themes + intent.exclude_themes, theme_vocab),
            (intent.required_categories + intent.exclude_categories, category_vocab),
        )
    )

    low, high = intent.weight_min, intent.weight_max
    low = None if low is None else min(max(float(low), 1.0), 5.0)
    high = None if high is None else min(max(float(high), 1.0), 5.0)
    if low is not None and high is not None and low > high:
        low, high = high, low

    traits = _clean_tags(intent.required_play_traits, set(gemini.PLAY_TRAITS))
    sort = intent.sort if intent.sort in gemini.SORT_OPTIONS else "relevance"
    search_text = (intent.search_text or "").strip()
    missing_search_text = not search_text
    # 순위 질의("가장 유명한 게임")는 장르 묘사가 없을 수 있다 → 빈 문장이면 임베딩 없이 정렬만 한다
    required_gameplay = _clean_clauses(intent.required_gameplay)
    avoid = _clean_words(intent.avoid, limit=MAX_AVOID)
    excluded_gameplay = _clean_clauses((*_clean_clauses(intent.excluded_gameplay), *avoid), limit=8 + MAX_AVOID)
    has_exclusions = bool(exclude_mechanics or exclude_themes or exclude_categories
                          or excluded_gameplay or intent.excluded_player_counts)
    if not search_text and sort == "relevance" and not has_exclusions:
        search_text = raw_query

    return gemini.QueryIntent(
        search_text=search_text,
        include_mechanics=_clean_tags(intent.include_mechanics, mech_vocab, set(exclude_mechanics) | set(required_mechanics)),
        exclude_mechanics=exclude_mechanics,
        include_themes=_clean_tags(intent.include_themes, theme_vocab, set(exclude_themes) | set(required_themes)),
        exclude_themes=exclude_themes,
        weight_min=low,
        weight_max=high,
        sort=sort,
        age_max=None if intent.age_max is None else min(max(float(intent.age_max), AGE_RANGE[0]), AGE_RANGE[1]),
        categories=_clean_tags(intent.categories, category_vocab, set(exclude_categories) | set(required_categories)),
        low_text=bool(intent.low_text),
        keywords=_clean_words(intent.keywords),
        terms=_clean_words(intent.terms),
        needs_web=bool(intent.needs_web),
        web_query=_clean_web_query(intent.web_query),
        exact_players=bool(intent.exact_players),
        avoid=avoid,
        requires_cooperation=intent.requires_cooperation,
        required_mechanics=required_mechanics,
        required_themes=required_themes,
        required_categories=required_categories,
        exclude_categories=exclude_categories,
        required_weight_min=intent.required_weight_min,
        required_weight_max=intent.required_weight_max,
        required_age_max=intent.required_age_max,
        required_player_count=intent.required_player_count,
        excluded_player_counts=intent.excluded_player_counts,
        required_gameplay=required_gameplay,
        preferred_gameplay=_clean_clauses(intent.preferred_gameplay),
        excluded_gameplay=excluded_gameplay,
        needs_semantic_validation=(
            intent.needs_semantic_validation or unknown_tags or bool(required_gameplay or excluded_gameplay)
            or (sort == "relevance" and missing_search_text)
        ) or bool(
            {tag.strip().lower() for tag in intent.required_play_traits} - set(traits)
        ),
        required_play_traits=tuple(dict.fromkeys((
            *traits,
            *_play_traits(raw_query),
        ))),
    )


def _local_intent(query: str) -> gemini.QueryIntent | None:
    if _EXCLUSIVE_ONLY.fullmatch(query):
        return gemini.QueryIntent("", sort="popularity", required_player_count=2)
    match = _LOCAL_KOREAN.fullmatch(query)
    if match is None or not (match["rank"] or match["coop"]):
        return None
    rank = "".join((match["rank"] or "").split())
    return gemini.QueryIntent(
        "",
        sort=_LOCAL_SORTS.get(rank, "popularity"),
        required_mechanics=("Cooperative Game",) if match["coop"] else (),
    )


def _get_intent(client, query: str) -> gemini.QueryIntent:
    key = query.strip().lower()
    cached = _intent_cache.get(key)
    if cached is not None:
        return cached
    gemini.charge()
    raw = client.extract_intent(
        query, [str(n) for n in eng.mechanics.names], [str(n) for n in eng.themes.names]
    )
    intent = sanitize_intent(raw, query)
    _intent_cache.put(key, intent)
    return intent


def _retrieval_text(intent: gemini.QueryIntent) -> str:
    text = intent.search_text
    if intent.required_gameplay:
        text = "\n".join(filter(None, (text, "Required gameplay: " + "; ".join(intent.required_gameplay))))
    return text


def _get_query_vector(
    client, search_text: str, dim: int, raw_query: str = "", use_raw: bool = True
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
    gemini.charge()
    if use_dual:
        vecs = np.asarray(client.embed_queries([search_text, raw_clean]), dtype=np.float32)
        if vecs.shape != (2, dim):
            raise gemini.GeminiError(f"Unexpected query vector shape {vecs.shape}")
        vec = (1.0 - RAW_QUERY_VECTOR_WEIGHT) * vecs[0] + RAW_QUERY_VECTOR_WEIGHT * vecs[1]
        norm = float(np.linalg.norm(vec))
        if norm > 0:
            vec = (vec / norm).astype(np.float32)
    else:
        vec = np.asarray(client.embed_query(search_text), dtype=np.float32)
        if vec.shape != (dim,):
            raise gemini.GeminiError(f"Unexpected query vector shape {vec.shape}")
    _vector_cache.put(cache_key, vec)
    return vec


def _tag_columns(features_, names: tuple[str, ...]) -> np.ndarray:
    lookup = {str(n): i for i, n in enumerate(features_.names)}
    return np.array([lookup[n] for n in names], dtype=int)


_text_lower: pd.Series | None = None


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
    global _text_lower
    if _text_lower is None:
        _text_lower = (eng.df["Name"].fillna("") + " " + eng.df["Description"]).str.lower()
    text = _text_lower.iloc[cand_idx]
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
        signals.append(np.where(known, fit, 0.0))
    if intent.age_max is not None:
        age = df["ComAgeRec"].to_numpy(dtype=float)[cand_idx]
        known = age > 0
        over = np.maximum(0.0, age - intent.age_max)
        fit = np.clip(1.0 - over / max(AGE_MARGIN, 1e-6), 0.0, 1.0)
        signals.append(np.where(known, fit, 0.0))
    if intent.exact_players:
        min_p = df["MinPlayers"].to_numpy()[cand_idx]
        max_p = df["MaxPlayers"].to_numpy()[cand_idx]
        dedicated = (min_p == players) & (max_p == players)
        best_p = df["BestPlayers"].to_numpy()[cand_idx] == players if "BestPlayers" in df.columns else np.zeros(len(cand_idx), dtype=bool)
        signals.append(np.where(dedicated, 1.0, np.where(best_p, 0.75, 0.0)))
    if "beginner_friendly" in intent.required_play_traits:
        duration = df["ComMaxPlaytime"].to_numpy(dtype=float)[cand_idx]
        signals.append(np.clip((90 - duration) / 60, 0.0, 1.0))
    return np.mean(signals, axis=0)


def _relevance_score(
    cand_idx: np.ndarray, players: int, intent: gemini.QueryIntent, similarity: np.ndarray,
    has_embedding: bool,
) -> np.ndarray:
    # Keep the original blend for candidates with explicit gameplay or reliable local evidence.
    # When the open-ended text is the primary retrieval signal, reduce the popularity prior.
    open_ended = has_embedding and not (
        intent.required_play_traits or intent.required_gameplay or intent.keywords or intent.needs_web
    )
    similarity_weight, rating_weight, soft_weight = (
        (0.80, 0.10, 0.10) if open_ended else (SIMILARITY_WEIGHT, RATING_WEIGHT, SOFT_WEIGHT)
    )
    return (
        similarity_weight * similarity
        + rating_weight * eng.rating_score(cand_idx)
        + soft_weight * _soft_score(cand_idx, players, intent)
    )


def _normalize_embedding(raw: np.ndarray) -> np.ndarray:
    """임베딩 유사도를 0~1로 환산. 단일 최댓값 이상치 왜곡과 소규모 풀 과절단을 막기 위해 백분위(25~99%)를 쓴다."""
    if len(raw) >= 4:
        low, high = np.percentile(raw, [25, 99])
    else:
        low, high = raw.min(), raw.max()
    return np.clip((raw - low) / max(high - low, 1e-6), 0.0, 1.0)


def _idf_weights(feats, cols: np.ndarray) -> np.ndarray:
    """특징별 IDF를 평균 1.0 기준으로 정규화한 가중치 (드문 핵심 태그일수록 비중이 크다)."""
    idf = getattr(feats, "idf", None)
    if idf is None or len(idf) == 0:
        return np.ones(len(cols), dtype=float)
    mean_idf = float(np.mean(idf))
    return idf[cols] / (mean_idf if mean_idf > 0 else 1.0)


_in_flight: dict[tuple, concurrent.futures.Future[NaturalResult]] = {}
_in_flight_lock = threading.Lock()


def natural_search(
    query: str,
    players: int,
    max_time: int | None,
    exclude_ids: list[int] | None = None,
    top_n: int = 5,
    allow_web: bool = True,
    min_time: int = 0,
) -> NaturalResult:
    """Share the active search for identical requests, including its Gemini calls."""
    query = query.strip()
    excluded = tuple(sorted(set(exclude_ids or ())))
    key = (query, players, min_time, max_time, excluded, top_n, allow_web)
    with _in_flight_lock:
        pending = _in_flight.get(key)
        if pending is None:
            pending = _in_flight[key] = concurrent.futures.Future()
            owner = True
        else:
            owner = False

    if not owner:
        return deepcopy(pending.result())
    try:
        result = _search(query, players, max_time, excluded, top_n, allow_web, min_time)
        pending.set_result(deepcopy(result))
        return result
    except BaseException as exc:
        pending.set_exception(exc)
        raise
    finally:
        with _in_flight_lock:
            del _in_flight[key]


def _search(
    query: str, players: int, max_time: int | None, exclude_ids: tuple[int, ...],
    top_n: int, allow_web: bool, min_time: int,
) -> NaturalResult:
    """플레이 시간은 양 끝을 포함한 구간 [min_time, max_time] (분). min_time을 생략하면 max_time 이하 전체,
    max_time이 None이면 min_time 이상 전체"""
    index = _index
    if index is None:
        raise RuntimeError("Natural language search is not available")
    local_intent = _local_intent(query)
    if top_n <= 0:
        return _empty_result()

    df = eng.df
    ui_mask = eng._condition_mask(players, max_time, 0, min_time).to_numpy()
    if not ui_mask.any():
        return _empty_result("player_time_no_match")
    mask = ui_mask & index.present & (df["BayesAvgRating"].to_numpy() >= MIN_RATING)
    mask &= df["NumUserRatings"].to_numpy() >= MIN_REVIEWS
    if not mask.any():
        return _empty_result()
    no_match_reason = "refresh_exhausted" if exclude_ids else "description_no_match"
    if exclude_ids:
        mask &= eng.exclude_mask(exclude_ids).to_numpy()

    if not mask.any():
        return _empty_result(no_match_reason)

    client = gemini.get_client() if local_intent is None else None
    if local_intent is None and client is None:
        raise gemini.GeminiError("Gemini client is not configured")
    intent = local_intent or _get_intent(client, query)
    guided = bool(intent.required_gameplay or intent.preferred_gameplay or intent.excluded_gameplay)
    sort_column = SORT_COLUMNS.get(intent.sort)
    required_count = intent.required_player_count
    if required_count is not None and required_count != players:
        return _empty_result(no_match_reason)
    min_players = df["MinPlayers"].to_numpy()
    max_players = df["MaxPlayers"].to_numpy()
    dedicated = min_players == max_players
    if required_count is not None or intent.exact_players:
        mask &= dedicated & (min_players == players)
    if intent.excluded_player_counts:
        mask &= ~(dedicated & np.isin(min_players, intent.excluded_player_counts))
    for feats, required, excluded in (
        (eng.mechanics, intent.required_mechanics, intent.exclude_mechanics),
        (eng.themes, intent.required_themes, intent.exclude_themes),
    ):
        if required:
            counts = feats.binary[:, _tag_columns(feats, required)].getnnz(axis=1)
            mask &= counts == len(required)
        if excluded:
            hits = feats.binary[:, _tag_columns(feats, excluded)].getnnz(axis=1)
            mask &= (hits == 0) & (feats.binary.getnnz(axis=1) > 0)
    if intent.required_categories:
        cols = [f"Cat:{name}" for name in intent.required_categories]
        mask &= (df[cols].to_numpy() > 0).all(axis=1)
    if intent.exclude_categories:
        cols = [f"Cat:{name}" for name in intent.exclude_categories]
        mask &= ~(df[cols].to_numpy() > 0).any(axis=1)
        mask &= (df[features.CATEGORY_COLUMNS].to_numpy() > 0).any(axis=1)

    weight = df["GameWeight"].to_numpy(dtype=float)
    if intent.required_weight_min is not None:
        mask &= (weight > 0) & (weight >= intent.required_weight_min)
    if intent.required_weight_max is not None:
        mask &= (weight > 0) & (weight <= intent.required_weight_max)
    if intent.required_age_max is not None:
        age = df["ComAgeRec"].to_numpy(dtype=float)
        mask &= (age > 0) & (age <= intent.required_age_max)

    cand_idx = np.flatnonzero(mask)
    # When gameplay clauses require direct validation, tags and local patterns
    # help surface candidates but do not stand in for that validation.
    if intent.required_play_traits and not intent.required_gameplay:
        cand_idx = cand_idx[_play_evidence(cand_idx, intent.required_play_traits)]
    if len(cand_idx) == 0:
        return _empty_result(no_match_reason)

    # 웹 근거 결과는 응답에만 쓰고 캐시·로그에 남기지 않는다.
    use_web = intent.needs_web and allow_web and web_search_enabled()
    web_ids: frozenset[int] = frozenset()
    web_info: dict | None = None
    if use_web:
        found = _web_lookup(intent.web_query or query)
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
                    return _empty_result(no_match_reason)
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

    if sort_column and intent.keywords and not intent.search_text and web_info is None:
        cand_idx = cand_idx[keyword_hits(cand_idx, intent.keywords).all(axis=1)]
        if not len(cand_idx):
            return _empty_result(no_match_reason)

    tag_hits = np.zeros(len(cand_idx))
    weighted_hits = np.zeros(len(cand_idx))
    tag_weight_total = 0.0
    preferred_tag_count = (
        len(intent.include_mechanics) + len(intent.include_themes) + len(intent.categories) + len(intent.keywords)
    )
    include_total = preferred_tag_count + (web_tag is not None and bool(web_tag.any()))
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
        tag_ratio = weighted_hits / max(tag_weight_total, 1e-6)

    embedding = None
    local_evidence = None
    # 구조화된 순위 조건으로 충분하면 임베딩 호출을 생략한다.
    needs_validation = intent.needs_semantic_validation or bool(intent.terms)
    structured_sort = sort_column and not needs_validation and not guided and (
        not intent.search_text or intent.exact_players
    )
    has_exclusions = bool(intent.exclude_mechanics or intent.exclude_themes or intent.exclude_categories
                          or intent.excluded_gameplay or intent.excluded_player_counts)
    retrieval_text = _retrieval_text(intent)
    if retrieval_text and not structured_sort:
        query_vec = _get_query_vector(
            client, retrieval_text, index.vectors.shape[1], raw_query=query, use_raw=not has_exclusions,
        )
        raw = index.vectors[cand_idx] @ query_vec
        if index.profile_vectors is not None and PROFILE_VECTOR_WEIGHT > 0:
            pos = index.profile_pos[cand_idx]
            has = pos >= 0
            if has.any():
                prof_cos = index.profile_vectors[pos[has]] @ query_vec
                raw[has] = (1 - PROFILE_VECTOR_WEIGHT) * raw[has] + PROFILE_VECTOR_WEIGHT * prof_cos
        embedding = _normalize_embedding(raw)
        if intent.required_gameplay and intent.required_play_traits:
            local_evidence = _play_evidence(cand_idx, intent.required_play_traits)
            embedding = 0.8 * embedding + 0.2 * local_evidence

    word = _word_score(cand_idx, intent.terms)
    parts = [(w, v) for w, v in (
        (EMBEDDING_WEIGHT, embedding), (TAG_WEIGHT, tag_ratio), (WORD_WEIGHT, word)) if v is not None]
    if parts:
        similarity = sum(w * v for w, v in parts) / sum(w for w, _ in parts)
    else:
        similarity = np.zeros(len(cand_idx))

    interpretation: str | None = None
    weak_match = False
    result = None
    if sort_column:
        ranked_limit = SORT_POOL if exclude_ids and embedding is not None else SHORTLIST_SIZE
        ranked = _sorted_positions(
            cand_idx, similarity, sort_column, max(top_n, ranked_limit), narrow=embedding is not None,
            tag_hits=tag_hits, preference=similarity + _soft_score(cand_idx, players, intent),
        )
        shortlist_rows = cand_idx[ranked[:SHORTLIST_SIZE]]
        if not structured_sort:
            result, shortlist_rows = _get_rerank(
                query, players, max_time, cand_idx[ranked], exclude_ids,
                web_ids=web_ids, use_cache=not use_web, min_time=min_time,
                require_grounding=intent.needs_semantic_validation,
                intent=intent if guided else None, page_size=top_n,
            )
            if result is not None:
                approved = np.isin(df["BGGId"].to_numpy()[cand_idx[ranked]], result.ranked_ids)
                ranked = ranked[approved]
                weak_match = result.weak_match
            elif len(shortlist_rows):
                raise gemini.GeminiError("Unable to validate ranked candidates")
            else:
                ranked = ranked[:0]
        picked = ranked[:top_n]
        weak_match = weak_match or len(picked) < min(top_n, 3)
        interpretation = RANKING_COPY[intent.sort]
        # 정렬 질의의 Score는 순위 목록(ranked, 최대 max(top_n, SHORTLIST_SIZE)개) 전체에 걸쳐
        # 1.0에서 0에 가까워지도록 고르게 퍼진다 (1위가 가장 높음)
        score = np.zeros(len(cand_idx))
        score[ranked] = 1.0 - np.arange(len(ranked)) / max(len(ranked), 1)
    else:
        score = _relevance_score(cand_idx, players, intent, similarity, embedding is not None)
        # 같은 시리즈(확장·버전·외전)는 한 게임만 남기고 다양화한다
        ordered = _relevance_candidates(cand_idx, score, tag_hits, intent, embedding is not None)
        pin = web_tag if (web_tag is not None and web_tag.any()) else meta_pin
        if local_evidence is not None:
            # Preserve the strongest locally supported leads while leaving room
            # for gameplay that the catalog tags and text patterns missed.
            documented = ordered[local_evidence[ordered]][:SHORTLIST_SIZE // 2]
            ordered = np.concatenate([documented, ordered[~np.isin(ordered, documented)]])
        if pin is not None and pin.any():
            front = pin[ordered]
            ordered = np.concatenate([ordered[front], ordered[~front]])
        result, shortlist_rows = _get_rerank(
            query, players, max_time, cand_idx[ordered], exclude_ids,
            web_ids=web_ids, use_cache=not use_web, min_time=min_time,
            require_grounding=intent.needs_semantic_validation,
            intent=intent if guided else None, page_size=top_n,
        )
        if result is None:
            if len(shortlist_rows):
                raise gemini.GeminiError("Unable to validate ranked candidates")
            return _empty_result(no_match_reason)
        picked = _compose_page(result.ranked_ids, cand_idx, top_n)
        interpretation = result.interpretation or None
        weak_match = result.weak_match or len(picked) < min(top_n, 3)

    empty_reason = None
    if not len(picked):
        empty_reason = "validation_unavailable" if result is not None and result.validation_failed else no_match_reason
        if not len(shortlist_rows):
            return _empty_result(empty_reason)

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
        record["MatchedMechanics"] = list(intent.required_mechanics) + (
            [n for n, h in zip(intent.include_mechanics, matched["mech"][pos]) if h] if "mech" in matched else []
        )
        record["MatchedThemes"] = list(intent.required_themes) + (
            [n for n, h in zip(intent.include_themes, matched["theme"][pos]) if h] if "theme" in matched else []
        )
        record["SortedBy"] = intent.sort
        results.append(record)
    shortlist_ids = [int(b) for b in df["BGGId"].to_numpy()[list(shortlist_rows)]]
    return NaturalResult(results, interpretation, weak_match, shortlist_ids, web_info, empty_reason)


def _empty_result(reason: str = "description_no_match") -> NaturalResult:
    return NaturalResult([], None, False, [], empty_reason=reason)


def _web_lookup(query: str):
    """웹 검색 (ids, 정보) 또는 None. 벽시계 상한을 넘기면 None"""
    future = _web_pool.submit(web_search.lookup, query)
    try:
        return future.result(timeout=WEB_WALL_SECONDS)
    except Exception:  # 시간 초과 포함: 웹 검색 실패는 건너뛴다
        future.cancel()
        return None


def _get_rerank(
    query: str, players: int, max_time: int | None, rows: np.ndarray, excluded: tuple[int, ...],
    web_ids: frozenset[int] = frozenset(), use_cache: bool = True, min_time: int = 0,
    require_grounding: bool = False, intent: gemini.QueryIntent | None = None, page_size: int = 5,
):
    """Reuse eligible approvals and review at most one new batch per refresh."""
    key = (query.strip().lower(), players, min_time, max_time)
    options = dict(web_ids=web_ids, use_cache=use_cache, require_grounding=require_grounding,
                   intent=intent, page_size=page_size)
    if excluded and use_cache:
        with _refresh_locks[hash(key) % len(_refresh_locks)]:
            return _rerank_page(key, query, rows, excluded, **options)
    return _rerank_page(key, query, rows, excluded, **options)


def _rerank_page(key, query, rows, excluded, web_ids, use_cache, require_grounding, intent, page_size):
    _, players, min_time, max_time = key
    refresh = bool(excluded)
    request_key = (*key, excluded, page_size) if refresh else key
    if use_cache and (cached := _rerank_cache.get(request_key)) is not None:
        return cached

    initial = _rerank_cache.get(key) if refresh and use_cache else None
    history_key = (*key, "refresh history")
    history = (_rerank_cache.get(history_key) or ()) if refresh and use_cache else ()
    pages = ((initial,) if initial is not None else ()) + history
    approved = tuple(dict.fromkeys(game_id for result, _ in pages for game_id in result.ranked_ids))
    checked = tuple(dict.fromkeys(row for _, batch in pages for row in batch))
    previous = pages[0][0] if pages else None
    if refresh and checked:
        rows_to_review = rows[~np.isin(rows, checked)]
    else:
        rows_to_review = rows
    batch = tuple(int(row) for row in rows_to_review[:SHORTLIST_SIZE])
    available_approvals = len(_compose_page(approved, rows, page_size)) if approved else 0
    attempt_key = (*key, "refresh attempts")
    attempts = (_rerank_cache.get(attempt_key) or 0) if refresh and use_cache else 0
    if available_approvals >= min(page_size, MIN_REFRESH_APPROVALS) or not batch or attempts >= MAX_REFRESH_BATCHES:
        if not available_approvals:
            # Classify interrupted review separately from a fully checked pool.
            if attempts > len(history):
                raise gemini.GeminiError("Unable to validate ranked candidates")
            if batch or any(result.validation_failed for result, _ in pages):
                return gemini.RerankResult("", (), True, validation_failed=True), ()
            return None, ()
        result = gemini.RerankResult(previous.interpretation, approved, previous.weak_match)
        checked_set = set(checked)
        available = tuple(int(row) for row in rows if row in checked_set)
        return result, available[:SHORTLIST_SIZE]

    kwargs: dict = {"players": players, "max_time": max_time, "min_time": min_time}
    if web_ids:
        kwargs["web_ids"] = web_ids
    if intent is not None:
        kwargs["intent"] = intent
    if refresh and use_cache:
        _rerank_cache.put(attempt_key, attempts + 1)
    future = _rerank_pool.submit(rerank.rerank, query, list(batch), **kwargs)
    try:
        result = future.result(timeout=RERANK_WALL_SECONDS)
    except Exception:
        future.cancel()
        if available_approvals:
            return gemini.RerankResult(previous.interpretation, approved, True), batch
        return None, batch
    if require_grounding:
        grounded = set(result.grounded_ids)
        ids = tuple(game_id for game_id in result.ranked_ids if game_id in grounded)
        result = gemini.RerankResult(
            result.interpretation, ids, result.weak_match,
            validation_failed=result.validation_failed or bool(result.ranked_ids and not ids),
        )
    if refresh:
        if use_cache:
            _rerank_cache.put(history_key, (*history, (result, batch)))
        interpretation = previous.interpretation if previous else result.interpretation
        weak_match = result.weak_match and (previous is None or previous.weak_match)
        ranked_ids = tuple(dict.fromkeys((*approved, *result.ranked_ids)))
        incomplete = result.validation_failed or any(previous_result.validation_failed for previous_result, _ in pages)
        result = gemini.RerankResult(interpretation, ranked_ids, weak_match, validation_failed=incomplete)
    page = (result, batch)
    if use_cache:
        _rerank_cache.put(request_key, page)
    return page


def _compose_page(ranked_ids, cand_idx: np.ndarray, top_n: int) -> np.ndarray:
    """재정렬에서 승인한 후보를 순서대로 선택한다. 시리즈당 한 게임만 반환한다."""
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
            break
    return np.array(picked, dtype=int)


def _relevance_candidates(
    rows: np.ndarray, score: np.ndarray, tag_hits: np.ndarray, intent: gemini.QueryIntent, has_embedding: bool,
) -> np.ndarray:
    if (not has_embedding or not len(rows) or intent.keywords or intent.needs_web
            or not np.any(tag_hits != tag_hits[0])):
        return group_series(rows, score, tag_hits, "NumUserRatings")

    # Required tags already hold for every eligible row. Count each tag once.
    required_only = sum(len(set(required) - set(preferred)) for required, preferred in (
        (intent.required_mechanics, intent.include_mechanics),
        (intent.required_themes, intent.include_themes),
        (intent.required_categories, intent.categories),
    ))
    coverage = (tag_hits + required_only) / (tag_hits.max() + required_only)
    fused = .90 * score + .10 * coverage
    order = np.lexsort((rows, -score, -fused))
    # Choose representatives from the same fused ranking used to select candidates.
    _, first = np.unique(series.KEYS[rows[order]], return_index=True)
    return order[np.sort(first)]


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
    tag_hits: np.ndarray | None = None, preference: np.ndarray | None = None,
) -> np.ndarray:
    """정렬 질의: (장르 묘사가 있으면 유사도 상위 SORT_POOL개 안에서) column 값이 큰 순, 같으면 리뷰 수 순.
    반환값은 cand_idx 안에서의 위치 배열."""
    pos = np.arange(len(cand_idx))
    if narrow:
        pos = np.argsort(-similarity, kind="stable")[:SORT_POOL]
    df = eng.df
    values = df[column].to_numpy(dtype=float)[cand_idx[pos]]
    reviews = df["NumUserRatings"].to_numpy(dtype=float)[cand_idx[pos]]
    preferred = np.zeros(len(pos)) if preference is None else preference[pos]
    order = np.lexsort((-reviews, -preferred, -values))  # 마지막 키가 1순위
    pos = pos[order]
    # 같은 시리즈는 한 게임만: 정렬 순위를 점수로 삼아 시리즈별 대표를 고른다
    hits = np.zeros(len(cand_idx)) if tag_hits is None else tag_hits
    rank_score = 1.0 - np.arange(len(pos)) / max(len(pos), 1)
    return pos[group_series(cand_idx[pos], rank_score, hits[pos], column)][:top_n]
