"""Series keys: group versions, expansions and spin-offs of one game under one key."""
import pickle
import re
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


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", str(s).lower())).strip()


def _label(family: str) -> str:
    return _norm(family.split(" (")[0])


def series_keys(
    df: pd.DataFrame, min_reviews: int, base_games: dict[int, str] | None = None
) -> np.ndarray:
    base_games = base_games or {}
    names = [_norm(n) for n in df["Name"]]
    ids = df["BGGId"].tolist()
    families = [f if isinstance(f, str) else "" for f in df["Family"]]
    reviews = df["NumUserRatings"].tolist()
    keys = np.empty(len(df), dtype=object)

    for i, (family, name) in enumerate(zip(families, names)):
        label = _label(family) if family else ""
        if label and f" {label}" in f" {name}":
            keys[i] = "f:" + label

    # Most-reviewed row per normalized name, among rows that can act as a base game.
    base_row: dict[str, int] = {}
    for i, name in enumerate(names):
        if reviews[i] >= min_reviews and (name not in base_row or reviews[i] > reviews[base_row[name]]):
            base_row[name] = i

    for i, original in enumerate(df["Name"]):
        if keys[i] is not None:
            continue
        if ids[i] in base_games:
            base = _norm(base_games[ids[i]])
        elif ":" in original:
            base = _norm(original.split(":", 1)[0])
        else:
            base = ""
        j = base_row.get(base)
        if j is None or j == i:
            keys[i] = "n:" + names[i]
            continue
        if keys[j] is None:
            keys[j] = "n:" + names[j]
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
