
import logging
import os
import threading
from contextlib import asynccontextmanager
from functools import cache
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

try:
    from backend import gemini
    from backend.charts import load_or_build_charts
    from backend.explain import explain_games
    from backend.genres import build_genres, genre_games
    from backend.limits import RateLimiter, client_ip
    from backend.natural_search import natural_search, natural_search_available, warm_caches
    from backend.recommend_engine import (
        active_signals,
        df,
        mechanics,
        semantic_search_available,
        validate_time_range,
    )
    from backend.recommend_engine import (
        detect_game as engine_detect_game,
    )
    from backend.recommend_engine import (
        filter_games as engine_filter_games,
    )
    from backend.recommend_engine import (
        recommend_games as engine_recommend_games,
    )
    from backend.recommend_engine import (
        search_games as engine_search_games,
    )
    from backend.recommend_engine import (
        semantic_search as engine_semantic_search,
    )
except ImportError:
    import gemini
    from charts import load_or_build_charts
    from explain import explain_games
    from genres import build_genres, genre_games
    from limits import RateLimiter, client_ip
    from natural_search import natural_search, natural_search_available, warm_caches
    from recommend_engine import (
        active_signals,
        df,
        mechanics,
        semantic_search_available,
        validate_time_range,
    )
    from recommend_engine import (
        detect_game as engine_detect_game,
    )
    from recommend_engine import (
        filter_games as engine_filter_games,
    )
    from recommend_engine import (
        recommend_games as engine_recommend_games,
    )
    from recommend_engine import (
        search_games as engine_search_games,
    )
    from recommend_engine import (
        semantic_search as engine_semantic_search,
    )


def _warmup_runtime() -> None:
    """서버 기동 직후 백그라운드에서 자연어 검색용 캐시와 Gemini 클라이언트를 미리 준비한다."""
    try:
        warm_caches()
    except Exception:
        pass
    try:
        gemini.get_client()
    except Exception:
        pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    threading.Thread(target=_warmup_runtime, name="startup-warmup", daemon=True).start()
    yield


app = FastAPI(title="BoardGame Recommender API", lifespan=lifespan)
logger = logging.getLogger("boardgame.natural_search")

# 장르별 대표 게임은 서버 시작 시 한 번만 계산
GENRE_LIST = build_genres(df, mechanics)


# 인기 차트는 처음 요청할 때 한 번만 읽고 기억 (빌드 시 만든 캐시가 있으면 즉시 반환)
@cache
def chart_list():
    return load_or_build_charts(df)


# 프론트엔드 접근 허용 주소
DEFAULT_ORIGINS = "http://localhost:5173,http://127.0.0.1:5173"

ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.environ.get(
        "ALLOWED_ORIGINS", DEFAULT_ORIGINS
    ).split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
    expose_headers=["Server-Timing"],
)


# POST /recommend 요청 데이터
class RecommendRequest(BaseModel):
    game_name: str
    players: int
    # 플레이 시간 구간 (분): 게임의 최대 플레이 시간이 min_time 이상 ~ max_time 이하
    # (경계 값의 게임은 양쪽 구간에 모두 들어감). min_time을 보내지 않으면 0 (예전처럼 max_time 이하 전체)
    # max_time이 null이거나 없으면 상한 없음 (슬라이더의 "2 hr or more" 칸 = min_time 120, max_time null)
    min_time: int = 0
    max_time: int | None = None

    # 새 기능: 이전에 추천한 게임 ID 목록
    # 전달하지 않으면 기존 추천 방식 그대로 동작
    exclude_ids: list[int] = Field(default_factory=list)


# POST /search/natural 요청 데이터
class NaturalSearchRequest(BaseModel):
    query: str
    players: int
    # RecommendRequest와 같은 플레이 시간 구간
    min_time: int = 0
    max_time: int | None = None
    exclude_ids: list[int] = Field(default_factory=list)
    popularity_mode: Literal["all", "mainstream", "hidden_gems"] = "all"
    filter_overrides: dict | None = None
    skip_rerank: bool = False


MAX_NATURAL_QUERY_LENGTH = 300

# 테스트에서 교체할 수 있도록 모듈 전역으로 둔다
natural_limiter = RateLimiter(10, 60)


# POST /explain 요청 데이터
class ExplainRequest(BaseModel):
    mode: Literal["similar", "query"]
    basis: str
    game_ids: list[int]
    weak_match: bool = False
    from_web: bool = False


MAX_EXPLAIN_BASIS_LENGTH = 300
MAX_EXPLAIN_GAMES = 10

explain_limiter = RateLimiter(30, 60)


@app.get("/")
def root():
    return {
        "message": "BoardGame Recommender API",
        "total_games": len(df),
        "signals": active_signals(),
        "semantic_search": semantic_search_available(),
        "natural_search": natural_search_available(),
        "explanations": gemini.get_client() is not None,
    }


@app.get("/games/search")
def search_games(query: str):
    query = query.strip()

    if not query:
        raise HTTPException(
            status_code=400,
            detail="Search query cannot be empty"
        )

    # 기존 게임 검색 기능 유지
    results = engine_search_games(query, limit=10)
    return results


@app.get("/games/filter")
def filter_games(players: int, max_time: int):
    if players <= 0:
        raise HTTPException(
            status_code=400,
            detail="Players must be greater than 0"
        )

    if max_time <= 0:
        raise HTTPException(
            status_code=400,
            detail="Max time must be greater than 0"
        )

    results = engine_filter_games(
        players=players,
        max_time=max_time,
        limit=10,
    )
    return results


@app.get("/genres")
def list_genres():
    return GENRE_LIST


@app.get("/genres/{key}/games")
def list_genre_games(
    key: str,
    players: int | None = None,
    max_time: int | None = None,
    # 이미 보여 준 게임 Id. 주소에 ?exclude_ids=13&exclude_ids=822처럼 여러 번 붙여서 보냄
    exclude_ids: list[int] = Query(default=[]),
):
    if players is not None and players <= 0:
        raise HTTPException(
            status_code=400,
            detail="Players must be greater than 0"
        )

    if max_time is not None and max_time <= 0:
        raise HTTPException(
            status_code=400,
            detail="Max time must be greater than 0"
        )

    try:
        return genre_games(
            df,
            mechanics,
            key,
            players=players,
            max_time=max_time,
            exclude_ids=exclude_ids,
        )
    except ValueError:
        raise HTTPException(
            status_code=404,
            detail="Genre not found"
        )


@app.get("/charts")
def list_charts():
    return chart_list()


@app.get("/charts/{key}")
def get_chart(key: str):
    for chart in chart_list():
        if chart["key"] == key:
            return chart
    raise HTTPException(
        status_code=404,
        detail="Chart not found"
    )


@app.post("/recommend")
def recommend_games(request: RecommendRequest):
    try:
        results = engine_recommend_games(
            target_game_name=request.game_name,
            players=request.players,
            min_time=request.min_time,
            max_time=request.max_time,
            top_n=5,
            exclude_ids=request.exclude_ids,
        )

        if not results:
            raise HTTPException(
                status_code=404,
                detail="No games match the selected conditions"
            )

        return results

    except ValueError as e:
        error_msg = str(e)

        if "Game not found" in error_msg:
            raise HTTPException(
                status_code=404,
                detail="Game not found"
            )

        raise HTTPException(
            status_code=400,
            detail=error_msg
        )


def _format_server_timing(
    timings_ms: dict[str, float] | None, fallback_reason: str | None = None
) -> str:
    if not timings_ms:
        return ""
    parts = [
        f"{name};dur={timings_ms[key]:.1f}"
        for name, key in (
            ("extract", "extract_ms"),
            ("web", "web_ms"),
            ("embed", "embed_ms"),
            ("rerank", "rerank_ms"),
            ("total", "total_ms"),
        )
        if key in timings_ms
    ]
    if fallback_reason:
        safe_desc = fallback_reason.replace('"', "")
        parts.append(f'fallback;desc="{safe_desc}"')
    return ", ".join(parts)


@app.post("/search/natural")
def search_natural(body: NaturalSearchRequest, request: Request, response: Response):
    query = body.query.strip()

    if not query:
        raise HTTPException(
            status_code=400,
            detail="Search query cannot be empty"
        )

    if len(query) > MAX_NATURAL_QUERY_LENGTH:
        raise HTTPException(
            status_code=400,
            detail="Search query is too long"
        )

    if body.players <= 0:
        raise HTTPException(
            status_code=400,
            detail="Players must be greater than 0"
        )

    try:
        validate_time_range(body.min_time, body.max_time)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    if not natural_search_available():
        raise HTTPException(
            status_code=503,
            detail="Natural language search is not available"
        )

    if not natural_limiter.allow(client_ip(request)):
        raise HTTPException(
            status_code=429,
            detail="Too many requests"
        )

    detected = engine_detect_game(query)
    if detected is not None:
        suggested_game, redirect_to_game = detected
    else:
        suggested_game, redirect_to_game = None, False

    # "games like Catan" 등 명시적 유사 게임 패턴이면 Gemini 호출 없이 By game 전환을 안내
    if redirect_to_game and not body.exclude_ids and body.filter_overrides is None and body.popularity_mode == "all":
        return {
            "games": [],
            "interpretation": None,
            "weak_match": False,
            "web": None,
            "filters": None,
            "suggested_game": suggested_game,
            "redirect_to_game": True,
            "fallback": False,
        }

    try:
        result = natural_search(
            query,
            players=body.players,
            min_time=body.min_time,
            max_time=body.max_time,
            exclude_ids=body.exclude_ids,
            top_n=5,
            popularity_mode=body.popularity_mode,
            filter_overrides=body.filter_overrides,
            skip_rerank=body.skip_rerank,
        )
    except gemini.GeminiTimeoutError:
        logger.warning("natural_search timed out (skip_rerank=%s)", body.skip_rerank)
        raise HTTPException(
            status_code=504,
            detail="Natural language search timed out"
        )
    except gemini.GeminiError:
        raise HTTPException(
            status_code=503,
            detail="Natural language search is temporarily unavailable"
        )

    server_timing = _format_server_timing(result.timings_ms, result.fallback_reason)
    if server_timing:
        response.headers["Server-Timing"] = server_timing
    total_ms = (result.timings_ms or {}).get("total_ms", 0.0)
    if result.fallback or total_ms >= 8000.0:
        logger.info(
            "natural_search timings=%s fallback=%s reason=%s",
            result.timings_ms,
            result.fallback,
            result.fallback_reason,
        )

    if not result.games:
        raise HTTPException(
            status_code=404,
            detail="No games match the selected conditions"
        )

    return {
        "games": result.games,
        "interpretation": result.interpretation,
        "weak_match": result.weak_match,
        "web": result.web,
        "filters": result.filters,
        "suggested_game": suggested_game,
        "redirect_to_game": False,
        "fallback": bool(result.fallback),
    }


@app.post("/explain")
def explain(body: ExplainRequest, request: Request):
    basis = body.basis.strip()

    if not basis:
        raise HTTPException(
            status_code=400,
            detail="Basis cannot be empty"
        )

    if len(basis) > MAX_EXPLAIN_BASIS_LENGTH:
        raise HTTPException(
            status_code=400,
            detail="Basis is too long"
        )

    if not body.game_ids or len(body.game_ids) > MAX_EXPLAIN_GAMES:
        raise HTTPException(
            status_code=400,
            detail=f"Provide between 1 and {MAX_EXPLAIN_GAMES} game ids"
        )

    if gemini.get_client() is None:
        raise HTTPException(
            status_code=503,
            detail="Explanations are not available"
        )

    if not explain_limiter.allow(client_ip(request)):
        raise HTTPException(
            status_code=429,
            detail="Too many requests"
        )

    try:
        reasons = explain_games(body.mode, basis, body.game_ids, body.weak_match, body.from_web)
    except LookupError:
        raise HTTPException(
            status_code=404,
            detail="Game not found"
        )
    except gemini.GeminiError:
        raise HTTPException(
            status_code=503,
            detail="Explanations are temporarily unavailable"
        )

    return {"reasons": {str(k): v for k, v in reasons.items()}}


# /games/{bgg_id}보다 먼저 선언해야 함
@app.get("/games/semantic-search")
def semantic_search(
    query: str,
    players: int | None = None,
    max_time: int | None = None,
):
    query = query.strip()

    if not query:
        raise HTTPException(
            status_code=400,
            detail="Search query cannot be empty"
        )

    if players is not None and players <= 0:
        raise HTTPException(
            status_code=400,
            detail="Players must be greater than 0"
        )

    if max_time is not None and max_time <= 0:
        raise HTTPException(
            status_code=400,
            detail="Max time must be greater than 0"
        )

    if not semantic_search_available():
        raise HTTPException(
            status_code=503,
            detail="Semantic search is not available"
        )

    return engine_semantic_search(
        query=query,
        players=players,
        max_time=max_time,
        limit=10,
    )


# 게임 상세 정보에 포함할 항목
DETAIL_COLUMNS = [
    "BGGId",
    "Name",
    "YearPublished",
    "ImagePath",
    "Description",
    "GameWeight",
    "MinPlayers",
    "MaxPlayers",
    "BestPlayers",
    "ComMinPlaytime",
    "ComMaxPlaytime",
    "BayesAvgRating",
    "NumUserRatings",
]


@app.get("/games/{bgg_id}")
def get_game_detail(bgg_id: int):
    matches = df[df["BGGId"] == bgg_id]

    if matches.empty:
        raise HTTPException(
            status_code=404,
            detail="Game not found"
        )

    return matches[DETAIL_COLUMNS].to_dict(
        orient="records"
    )[0]
