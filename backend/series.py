"""Series keys: group versions, expansions and spin-offs of one game under one key."""
import pickle
import re
import unicodedata
from pathlib import Path

import numpy as np
import pandas as pd

try:
    from backend import features, profiles, recommend_engine as eng
except ImportError:  # Docker image runs from backend/
    import features
    import profiles
    import recommend_engine as eng

MIN_REVIEWS = 1000

# BGG Family나 profile base_game 문자열이 대표 게임의 영문명과 다를 때 쓰는 이명 매핑
BASE_GAME_ALIASES: dict[str, str] = {
    "ganz schon clever": "that s pretty clever",
    "the settlers of catan": "catan",
    "settlers of catan": "catan",
    "eat poop you cat": "telestrations",
}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", str(s).lower())).strip()


def _ascii_norm(s: str) -> str:
    """악센트·발음 구별 기호를 제거한 정규화 (예: 'Ganz schön clever' -> 'ganz schon clever')."""
    text = unicodedata.normalize("NFKD", str(s))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return _norm(text)


def _label(family: str) -> str:
    return _norm(family.split(" (")[0])


def series_keys(
    df: pd.DataFrame, min_reviews: int, base_games: dict[int, str] | None = None
) -> np.ndarray:
    base_games = base_games or {}
    names = [_norm(n) for n in df["Name"]]
    ascii_names = [_ascii_norm(n) for n in df["Name"]]
    ids = df["BGGId"].tolist()
    families = [f if isinstance(f, str) else "" for f in df["Family"]]
    reviews = df["NumUserRatings"].tolist()
    keys = np.empty(len(df), dtype=object)

    # 괄호 출판사/디자이너 라벨('Two-player games (Kosmos)' 등)이 없는 순수 게임 시리즈 Family 판별:
    # 해당 Family에서 가장 리뷰가 많은 대표 게임 이름에 family 라벨이 포함되면, 외국어판(예: Tajemnicze Domostwo)도 같은 시리즈로 묶는다.
    family_top_idx: dict[str, int] = {}
    for i, family in enumerate(families):
        if family and " (" not in family:
            prev = family_top_idx.get(family)
            if prev is None or reviews[i] > reviews[prev]:
                family_top_idx[family] = i

    pure_series_families: set[str] = set()
    for family, top_i in family_top_idx.items():
        label = _label(family)
        if label and f" {label}" in f" {names[top_i]}":
            pure_series_families.add(family)

    family_labels: set[str] = set()
    for i, (family, name) in enumerate(zip(families, names)):
        label = _label(family) if family else ""
        if label and (family in pure_series_families or f" {label}" in f" {name}"):
            keys[i] = "f:" + label
            family_labels.add(label)

    # 대표 게임 자체는 Family 열이 비어 있지만 파생작이 Family를 갖는 경우(예: Kingdomino vs Kingdomino Duel) 키를 통일한다.
    # 단, 프로필에 명시적 base_game이 있으면 그쪽 연결을 우선한다.
    for i, name in enumerate(names):
        if keys[i] is None and ids[i] not in base_games and name in family_labels:
            keys[i] = "f:" + name

    # Most-reviewed row per normalized name (and per colon-prefix), among rows that can act as a base game.
    base_row: dict[str, int] = {}
    prefix_row: dict[str, int] = {}
    for i, (original, name, aname) in enumerate(zip(df["Name"], names, ascii_names)):
        if reviews[i] < min_reviews:
            continue
        for form in (name, aname):
            if form and (form not in base_row or reviews[i] > reviews[base_row[form]]):
                base_row[form] = i
        if ":" in original:
            head = _ascii_norm(original.split(":", 1)[0])
            if head and (head not in prefix_row or reviews[i] > reviews[prefix_row[head]]):
                prefix_row[head] = i

    profile_bases = {
        BASE_GAME_ALIASES.get(_ascii_norm(b), _ascii_norm(b))
        for b in base_games.values()
        if _ascii_norm(b)
    }

    for i, original in enumerate(df["Name"]):
        if keys[i] is not None:
            continue
        from_profile = False
        if ids[i] in base_games:
            base = _ascii_norm(base_games[ids[i]])
            from_profile = True
        elif ascii_names[i] in BASE_GAME_ALIASES:
            base = BASE_GAME_ALIASES[ascii_names[i]]
            from_profile = True
        elif ":" in original:
            base = _ascii_norm(original.split(":", 1)[0])
        else:
            base = ""

        base = BASE_GAME_ALIASES.get(base, base)
        j = base_row.get(base)
        via_prefix = False
        if j is None and base and (from_profile or base in profile_bases):
            j = prefix_row.get(base)
            via_prefix = j is not None
        if j is None or j == i:
            if base and (from_profile or base in profile_bases):
                keys[i] = "b:" + base
            else:
                keys[i] = "n:" + names[i]
            continue
        if keys[j] is None:
            keys[j] = ("b:" + base) if via_prefix else ("n:" + names[j])
        keys[i] = keys[j]
    return keys


def profile_base_games(df: pd.DataFrame, game_profiles: dict[int, dict]) -> dict[int, str]:
    """프로필의 base_game (자기 이름과 같은 값은 제외)"""
    names = dict(zip(df["BGGId"].tolist(), df["Name"].tolist()))
    out = {}
    for bgg_id, p in game_profiles.items():
        base = p.get("base_game")
        if base and bgg_id in names and _norm(base) != _norm(names[bgg_id]):
            out[bgg_id] = base
    return out


def load_or_compute_series_keys(
    df: pd.DataFrame,
    min_reviews: int = MIN_REVIEWS,
    game_profiles: dict[int, dict] | None = None,
    cache_path: Path = features.SERIES_CACHE_PATH,
) -> np.ndarray:
    """시리즈 키 캐시를 읽거나 없으면 계산해 저장한다 (서버 시작 시 정규식 반복 계산 생략)."""
    if cache_path.exists():
        try:
            sources = [
                p
                for p in (features.CLEAN_GAMES_PATH, profiles.PROFILES_PATH, Path(__file__))
                if p.exists()
            ]
            newest = max((p.stat().st_mtime for p in sources), default=0.0)
            if cache_path.stat().st_mtime >= newest:
                with open(cache_path, "rb") as f:
                    cached = pickle.load(f)
                if isinstance(cached, np.ndarray) and len(cached) == len(df):
                    return cached
        except Exception:
            pass

    gp = profiles.PROFILES if game_profiles is None else game_profiles
    keys = series_keys(df, min_reviews, base_games=profile_base_games(df, gp))
    features._atomic_pickle_dump(keys, cache_path)
    return keys


KEYS = load_or_compute_series_keys(eng.df, MIN_REVIEWS, profiles.PROFILES)


def set_keys(keys: np.ndarray) -> None:
    global KEYS
    KEYS = keys
