"""후보 게임 재정렬: Gemini에 후보의 사실 정보를 주고 순서·해석·약한 매칭 여부를 받아 걸러낸다."""

import math

try:
    from backend import features, gemini, profiles, recommend_engine as eng
    from backend.explain import _HANGUL, _names, _range
except ImportError:
    import features
    import gemini
    import profiles
    import recommend_engine as eng
    from explain import _HANGUL, _names, _range

RERANK_MAX_IDS = 20
MAX_INTERPRETATION_CHARS = 200
MAX_PROFILE_CHARS = 180
DESCRIPTION_CHARS = 600
PREFIX = "Read as: "


def _text_dependency(value) -> str | None:
    """BGG LanguageEase(유효 구간 1~5)를 텍스트 의존도 라벨로 변환. 5 초과 오염 값과 NaN은 생략."""
    try:
        val = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(val) or val < 1.0 or val > 5.0:
        return None
    if val <= 1.5:
        return "minimal"
    if val <= 3.0:
        return "light"
    return "heavy"


def rerank_facts(idx: int, web_ids: frozenset[int] = frozenset()) -> dict:
    row = eng.df.iloc[idx]
    bgg_id = int(row["BGGId"])
    weight = float(row["GameWeight"])
    age = float(row["ComAgeRec"])
    entry = profiles.PROFILES.get(bgg_id)
    text = entry.get("profile") if entry else None
    description = row["Description"]
    has_profile = isinstance(text, str) and bool(text.strip())
    if not has_profile:
        text = None
    else:
        text = " ".join(text.split())
        if len(text) > MAX_PROFILE_CHARS:
            prefix = text[:MAX_PROFILE_CHARS]
            text = prefix.rsplit(" ", 1)[0] or prefix
    facts = {
        "bgg_id": bgg_id,
        "name": str(row["Name"]),
        "year": int(row["YearPublished"]),
        "mechanics": _names(eng.mechanics, idx),
        "themes": _names(eng.themes, idx),
        "categories": [c.removeprefix("Cat:") for c in features.CATEGORY_COLUMNS if row[c] > 0],
        "weight": round(weight, 2) if weight > 0 else None,
        "age": age if age > 0 else None,
        "players": _range(row["MinPlayers"], row["MaxPlayers"]),
        "good_players": [int(p) for p in row["GoodPlayers"]],
        "playtime": _range(row["ComMinPlaytime"], row["ComMaxPlaytime"], " min"),
        "reviews": int(row["NumUserRatings"]),
        "rating": round(float(row["BayesAvgRating"]), 1),
        "profile": text,
    }
    if isinstance(description, str) and description.strip():
        facts["description"] = " ".join(description.split())[:DESCRIPTION_CHARS]
    text_dep = _text_dependency(row["LanguageEase"]) if "LanguageEase" in row.index else None
    if text_dep is not None:
        facts["text_dependency"] = text_dep
    if entry:
        for key in ("franchise", "designers", "designer_countries"):
            vals = [str(v).strip() for v in (entry.get(key) or ()) if str(v).strip()]
            deduped = list(dict.fromkeys(vals))
            if deduped:
                facts[key] = deduped
    if web_ids:
        facts["web_mentioned"] = bgg_id in web_ids
    return facts


def _clean_interpretation(text) -> str:
    text = text.strip() if isinstance(text, str) else ""
    if not text or len(text) > MAX_INTERPRETATION_CHARS or _HANGUL.search(text):
        return ""
    if not text.startswith(PREFIX):
        text = PREFIX + text
    return text


def rerank(
    query: str,
    cand_rows: list[int],
    web_ids: frozenset[int] = frozenset(),
    players: int | None = None,
    max_time: int | None = None,
    min_time: int | None = None,
    intent: gemini.QueryIntent | None = None,
) -> gemini.RerankResult:
    client = gemini.get_client()
    if client is None:
        raise gemini.GeminiError("Gemini client is not configured")
    gemini.charge()
    games = [rerank_facts(i, web_ids) for i in cand_rows]
    if intent is not None:
        raw = client.rerank(query, games, players=players, max_time=max_time, min_time=min_time, intent=intent)
    elif players is not None or max_time is not None or min_time is not None:
        raw = client.rerank(query, games, players=players, max_time=max_time, min_time=min_time)
    else:
        raw = client.rerank(query, games)
    allowed = {g["bgg_id"] for g in games}
    ids = [i for i in dict.fromkeys(raw.ranked_ids) if i in allowed]
    return gemini.RerankResult(
        interpretation=_clean_interpretation(raw.interpretation),
        ranked_ids=tuple(ids[:RERANK_MAX_IDS]),
        weak_match=bool(raw.weak_match),
        grounded_ids=tuple(i for i in raw.grounded_ids if i in allowed),
        validation_failed=raw.validation_failed,
    )
