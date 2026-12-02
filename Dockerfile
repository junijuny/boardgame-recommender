# 백엔드(FastAPI) 배포용 이미지 — Google Cloud Run(Docker) 기준
# 배포 방법: docs/deploy.md
FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# 의존성만 먼저 설치 (코드가 바뀌어도 이 단계는 캐시 재사용)
# 자연어 검색·설명(Gemini)은 HTTP API(google-genai)라서 무거운 의존성이 추가되지 않음
# (data/gemini_embeddings.npz 는 아래 COPY data 로 함께 들어가고, GEMINI_API_KEY 는 배포 시 환경 변수로 전달)
# 의미 기반 검색(sentence-transformers)은 설치하지 않음 → 추천은 embeddings.npz 로 정상 동작
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev

COPY backend ./backend
COPY data ./data

# 이미지 빌드 시 시작·TF-IDF·차트·시리즈 캐시를 모두 미리 생성하고, 런타임에 불필요한 원본 CSV(약 72MB)는 제거한다.
# - TF-IDF 캐시(tfidf_cache.pkl)는 scikit-learn import 없이 로드되므로 첫 자연어 검색 지연이 사라진다.
# - 원본 CSV를 최종 이미지에서 빼서 컨테이너 크기와 콜드스타트 로드 시간을 줄인다.
RUN cd backend && python -c "\
import charts, features; \
df, _, _ = features.load_startup_data(); \
features.load_or_compute_tfidf(df); \
charts.load_or_build_charts(df); \
import series; \
missing = [p for p in (features.STARTUP_CACHE_PATH, features.TFIDF_CACHE_PATH, features.CHARTS_CACHE_PATH, features.SERIES_CACHE_PATH) if not p.exists()]; \
assert not missing, f'Missing caches: {missing}'" && \
    rm -f /app/data/clean_games.csv /app/data/games.csv /app/data/mechanics.csv /app/data/themes.csv

# 최종 런타임 이미지 (uv 바이너리와 원본 CSV 레이어를 남기지 않는다)
FROM python:3.12-slim

ENV PATH="/app/.venv/bin:$PATH"

WORKDIR /app

RUN useradd -m -u 1000 user

COPY --from=builder --chown=user:user /app/.venv /app/.venv
COPY --from=builder --chown=user:user /app/backend /app/backend
COPY --from=builder --chown=user:user /app/data /app/data

USER user

WORKDIR /app/backend
# Cloud Run은 PORT 환경변수(기본 8080)로 포트를 알려줌
EXPOSE 8080
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]
