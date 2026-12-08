# 🔌 백엔드 API 실행·연동·검증 가이드

[🏠 메인 README로 이동](../README.md) • [🧠 추천 파이프라인](recommendation_pipeline.md) • [🔎 자연어 검색](natural_search.md)

모든 명령어는 `pyproject.toml`이 있는 프로젝트 최상위 폴더에서 실행
(실제 `data/clean_games.csv`와 `backend/recommend_engine.py`를 사용)

## 1. 설치와 실행

```bash
uv sync --locked
uv run --locked uvicorn backend.main:app --reload --port 8000
```

- 서버 상태: http://localhost:8000/
- 클릭해서 요청을 보낼 수 있는 Swagger 문서: http://localhost:8000/docs
- 서버 종료: 실행한 터미널에서 `Ctrl+C`
- `.python-version`에 지정된 Python 3.12와 `uv.lock`의 패키지 버전을 사용함
- 서버 기동·첫 자연어 검색 속도를 위해 `data/`에 4종 캐시(`startup_cache.pkl`, `tfidf_cache.pkl`, `charts_cache.pkl`, `series_cache.pkl`)를 사용하며, `tfidf_cache.pkl`은 런타임에 `scikit-learn`을 import하지 않는 `LiteTfidfVectorizer`로 로드함. 서버 시작 직후 `lifespan` 백그라운드 스레드에서 자연어 검색 캐시와 Gemini 클라이언트를 선제 적재함
- 추천 알고리즘과 선택 기능(임베딩, 협업 필터링, 평가) 준비 방법은 [recommendation_pipeline.md](recommendation_pipeline.md), Gemini 자연어 검색은 [natural_search.md](natural_search.md) 참고

## 2. 요청과 응답

| 메서드·경로 | 입력 | 성공 응답 |
| --- | --- | --- |
| `GET /` | 없음 | 서버 이름, `total_games`, 사용 중인 추천 신호 `signals`, `GET /games/semantic-search` 사용 가능 여부 `semantic_search`, Gemini 자연어 검색 가능 여부 `natural_search`, 설명 문장 가능 여부 `explanations` (모두 bool) |
| `GET /games/search` | 쿼리 `query` | 최대 10개 게임 목록. 이름이 정확히 같은 게임 → 검색어로 시작하는 게임 → 포함하는 게임 순, 같은 순위는 리뷰 수 순 |
| `GET /games/filter` | 쿼리 `players`, `max_time` | 조건을 만족하는 최대 10개 게임, 평점 내림차순 (플레이 시간이 0으로 기록된 게임 제외) |
| `POST /recommend` | JSON `game_name`, `players`, 선택 `max_time`(없거나 `null`이면 상한 없음), 선택 `min_time`(기본 `0`), 선택 `exclude_ids` | 조건을 만족하는 최대 5개 추천 게임 |
| `GET /games/semantic-search` | 쿼리 `query`, 선택 `players`, `max_time` | 자연어(한국어 가능) 설명에 맞는 최대 10개 게임. 임베딩 미준비 시 `503` |
| `POST /search/natural` | JSON `query`, `players`, 선택 `max_time`(없거나 `null`이면 상한 없음), 선택 `min_time`(기본 `0`), 선택 `exclude_ids`, 선택 `popularity_mode`(`all`·`mainstream`·`hidden_gems`, 기본 `all`), 선택 `filter_overrides`, 선택 `skip_rerank`(기본 `false`) | 검색어(한국어·영어)에 맞는 최대 5개 게임과 추출된 편집 가능 필터 `filters`. 항목은 게임 필드와 `Similarity`, `Score`, `MatchedMechanics`, `MatchedThemes`, `SortedBy`. "가장 유명한/평점 높은/최신" 같은 순위 질의는 리뷰 수·평점·출시 연도 순. "games like Catan"처럼 쓰면 검색 없이 By game 전환 안내(`redirect_to_game`). 키·임베딩이 없으면 `503` |
| `POST /explain` | JSON `mode`(`similar` 또는 `query`), `basis`, `game_ids`, 선택 `weak_match`(기본 `false`), 선택 `from_web`(기본 `false`; 검색 응답의 `web`이 null이 아니면 `true`로 보낸다. 웹 근거 검색으로 고른 게임이므로 설명 캐시를 읽지도 쓰지도 않는다) | `{"reasons": {"<BGGId>": "영어 한 문장"}}`. 키가 없으면 `503` |
| `GET /games/{bgg_id}` | 경로의 게임 ID(`BGGId`) | 게임 한 개의 상세 정보(설명, 난이도, 인원, 시간, 평점) |
| `GET /genres` | 없음 | 장르 8개와 장르별 대표 게임 최대 6개 |
| `GET /genres/{key}/games` | 경로의 장르 `key`, 선택 쿼리 `players`, `max_time`, `exclude_ids` | 조건(최소 평점 5.5, 인원·시간)에 맞는 장르 게임 최대 6개. 리뷰 1,000개 이상 게임 우선, 그 안에서 평점순. `exclude_ids`의 게임은 제외(`?exclude_ids=13&exclude_ids=822`처럼 여러 번 붙임). 없으면 빈 목록 |
| `GET /charts` | 없음 | 인기 차트 4개(`top`, `most_owned`, `most_wanted`, `new`)와 차트별 게임 10개 |
| `GET /charts/{key}` | 경로의 차트 `key` | 차트 하나와 게임 10개. 없는 `key`면 `404` |

게임 이름은 데이터에 저장된 영어 이름을 사용함. 검색 결과의 `Name`을 추천 요청의 `game_name`으로 전달하면 되며, 대소문자와 앞뒤 공백은 무시함.

### 게임 검색

```bash
curl 'http://localhost:8000/games/search?query=Catan'
```

- 검색 결과 항목의 필드: `BGGId`, `Name`, `YearPublished`, `ImagePath`
- 검색 결과가 없으면 `200`과 빈 배열 `[]`을 반환함.

### 조건 필터

```bash
curl 'http://localhost:8000/games/filter?players=4&max_time=90'
```

4명이 플레이할 수 있고 최대 시간이 90분 이내이며 평점이 5.5 이상인 게임을 반환함. 조건에 맞는 게임이 없으면 `200`과 `[]`을 반환함.

### 추천

```bash
curl -X POST 'http://localhost:8000/recommend' \
  -H 'Content-Type: application/json' \
  -d '{"game_name":"Catan","players":4,"min_time":60,"max_time":90}'
```

`players`와 `max_time`은 1 이상의 정수이고, 시간 단위는 분.
`min_time`과 `max_time`은 플레이 시간 구간으로, 게임의 최대 플레이 시간(`ComMaxPlaytime`)이 `min_time` 이상 `max_time` 이하인 게임만 남김. 프론트엔드 슬라이더의 칸(0\~30, 30\~60, 60\~90, 90\~120분, 120분 이상)을 그대로 보내며, 경계 값의 게임은 양쪽 칸에 모두 들어감(예: 60분 게임은 30\~60분 칸과 60\~90분 칸 모두). 마지막 "2 hr or more" 칸은 `"min_time":120,"max_time":null`로 보내고, `max_time`이 `null`이거나 없으면 상한 없이 `min_time` 이상 전체를 대상으로 함. 플레이 시간이 0으로 기록된 게임은 항상 제외. `min_time`은 0 이상이고 `max_time`이 있으면 그보다 작아야 하며(아니면 `400`), 보내지 않으면 `0`이라 예전처럼 `max_time` 이하 전체를 대상으로 함. `POST /search/natural`도 같은 규칙.
`exclude_ids`(게임 ID 목록)를 보내면 그 게임들과, 이름이 같은 다른 판본까지 빼고 추천함. "Refresh"(다른 게임 5개)에서 지금까지 보여준 게임 ID를 쌓아서 보내는 용도이며, 남은 후보가 없으면 `404`.
조건 필터를 통과한 게임을 하이브리드 유사도(메커니즘·테마·카테고리·텍스트·협업 필터링)와 평점을 합친 `Score`로 정렬한 뒤, 서로 너무 비슷한 게임이 몰리지 않게 다양성 재정렬하여 반환함. 기준 게임 자체는 제외하고, 같은 시리즈 변형판은 감점함. 자세한 내용은 [recommendation_pipeline.md](recommendation_pipeline.md).

추천 결과의 각 항목에는 다음 필드가 있으며, 대문자로 시작하는 키 이름을 그대로 사용함.

| 필드 | 의미 |
| --- | --- |
| `BGGId`, `Name` | 게임 ID와 이름 |
| `YearPublished`, `ImagePath` | 출시 연도와 이미지 주소. 이미지가 없으면 빈 문자열 |
| `GameWeight` | 난이도 |
| `MinPlayers`, `MaxPlayers` | 최소·최대 인원 |
| `ComMinPlaytime`, `ComMaxPlaytime` | 최소·최대 플레이 시간(분) |
| `BayesAvgRating`, `NumUserRatings` | 평점과 평가 수 |
| `Similarity` | 기준 게임과의 하이브리드 유사도(0\~1). 추천·자연어 검색 응답에만 포함 |
| `Score` | 유사도와 평점을 합친 최종 점수. 추천·자연어 검색 응답에만 포함 |
| `SharedMechanics`, `SharedThemes` | 기준 게임과 공통인 메커니즘·테마 (드문 것부터 최대 3개). 추천 응답에만 포함 |

### 자연어 검색 (Gemini)

```bash
curl -X POST 'http://localhost:8000/search/natural' \
  -H 'Content-Type: application/json' \
  -d '{"query":"친구들과 가볍게 하는 협력 게임","players":4,"min_time":30,"max_time":60}'
```

- Gemini(`gemini-4-hydrogen`)가 검색어를 조건(포함·제외 메커니즘/테마, 난이도·출시 연도 범위, 영어 검색 문장)과 Reverse-RAG 대표 후보 제목(`candidate_titles`)으로 바꾸고, `gemini-embedding-2`(768차원)로 만든 `data/gemini_embeddings.npz` 유사도 후보와 DB 하드 필터를 통과한 LLM 후보를 합집합으로 모아 스마트 라우팅(`gemini-4-hydrogen` / `gemini-3.5-flash-lite`)으로 상위 25개를 재순위함. 인원·시간은 요청 값만 사용함
- 선택 필드: `popularity_mode`(`all`: 리뷰 1,000+·평점 5.5+, `mainstream`: 리뷰 5,000+·평점 5.5+, `hidden_gems`: 리뷰 300~5,000·평점 6.2+), `filter_overrides`(응답의 `filters` 중 사용자가 칩에서 수정한 조건 덮어쓰기), `skip_rerank`(`true`이면 캐시된 의도·임베딩 기반으로 재순위를 건너뛰고 로컬 MMR로 즉시 재정렬)
- 응답은 추천과 같은 게임 필드에 `Similarity`, `Score`, `MatchedMechanics`, `MatchedThemes`(검색어에서 뽑은 태그 중 게임이 가진 것), `SortedBy`(`relevance`·`popularity`·`rating`·`newest` 중 결과를 고른 기준)를 더한 5개. 순위 질의일 때 `Score`는 순위 목록 전체에 걸쳐 고르게 줄어드는 값(`1.0 - i/목록 길이`, 1위 1.0). `exclude_ids`로 이미 본 게임을 빼고 다시 받을 수 있음
- 응답 본문은 `{"games": [...], "interpretation": "Read as: ...", "weak_match": false, "web": null, "filters": {...}, "suggested_game": null, "redirect_to_game": false, "fallback": false}`이며 `Server-Timing` 헤더에 단계별 지연 시간(`extract`, `web`, `embed`, `rerank`, `total`)을 담아 반환함. `fallback`은 전체 시간 예산(10.2초) 보호를 위해 경량 모델 폴백·웹 생략·재순위 강등/생략이 발생했을 때 `true`. `filters`는 프론트엔드 조건 칩에 표시·편집할 수 있는 구조화 필터(`include_mechanics`, `exclude_mechanics`, `include_themes`, `exclude_themes`, `categories`, `weight_min`, `weight_max`, `age_max`, `year_min`, `year_max`, `low_text`, `exact_players`), `interpretation`은 검색어를 어떻게 이해했는지 한 문장(없으면 `null`), `weak_match`는 일치하는 게임이 3개 미만이라 가장 가까운 결과만 보여 준다는 뜻, `web`은 질문에 바깥 사실(수상 목록, 제작자 국적 등)이 필요할 때만 `{"summary": "...", "suggestions_html": "..."}`(Google 웹 검색 요약과 검색어 추천 위젯 HTML), 아니면 `null`. 웹 호출은 인스턴스당 하루 `WEB_SEARCH_DAILY_LIMIT`회(기본 100)이고 `NATURAL_WEB_SEARCH=0`이면 꺼짐
- `suggested_game`은 검색어에서 게임 이름을 찾았을 때의 게임 요약(`BGGId`, `Name`, `YearPublished`, `ImagePath`), 아니면 `null`
  - "games like Catan", "board games similar to Catan", "something similar to Catan" 같은 패턴이면 Gemini를 부르지 않고 `games: []`, `redirect_to_game: true`를 돌려줌. 화면은 By game 탭으로 넘어가 같은 인원·시간으로 추천함. `exclude_ids`가 있는 요청(Refresh)에는 적용하지 않음
  - 검색어 전체가 게임 이름과 같으면(예: `"Catan"`) 검색은 그대로 하고 `suggested_game`만 채움 (`redirect_to_game: false`). 화면은 "Switch to By game" 버튼을 띄움
- `exclude_ids`의 게임은 이름이 같은 다른 판본까지 제외함
- 검색어는 300자 이하. IP당 60초에 10회까지
- 파이프라인 단계별 설명은 [natural_search.md](natural_search.md)

### 설명 문장

```bash
curl -X POST 'http://localhost:8000/explain' \
  -H 'Content-Type: application/json' \
  -d '{"mode":"similar","basis":"Catan","game_ids":[822,13]}'
```

- `mode="similar"`는 `basis`를 기준 게임 이름으로, `mode="query"`는 사용자 검색어로 보고 각 게임이 왜 맞는지 영어 한 문장으로 설명함. 게임 정보(메커니즘·테마·난이도·인원·시간·설명글 앞부분)만 근거로 씀
- `weak_match: true`(검색 응답의 `weak_match` 값)이면 "가장 가까운 결과일 뿐"이라는 규칙을 프롬프트에 더해, 요청을 완전히 충족한다고 말하지 않고 가장 가까운 측면을 짚게 함. 캐시 키에도 포함됨
- `from_web: true`(검색 응답의 `web`이 null이 아닐 때 화면이 보냄)이면 이유 캐시를 읽지도 쓰지도 않음. 근거 검색 결과에서 나온 내용은 약관상 캐시할 수 없기 때문임
- `basis`는 300자 이하, `game_ids`는 1~10개. IP당 60초에 30회까지
- 응답 예: `{"reasons": {"822": "One English sentence."}}`. 실패하면 화면은 설명 없이 공통 메커니즘 칩을 보여 줌
- Gemini 호출은 `GEMINI_DAILY_CALL_LIMIT`회(기본 2000, UTC 자정 초기화)로 제한하되, 카운터가 인스턴스 메모리에만 있어 인스턴스가 새로 시작되면 0으로 돌아가는 느슨한 안전장치임. 실제 하드 한도는 Google 쪽 쿼터·예산 알림으로 설정함 ([deploy.md](deploy.md) 참고). 같은 검색어·설명은 서버 메모리에 캐시함

### 장르별 대표 게임

```bash
curl 'http://localhost:8000/genres'
```

```json
[
  {
    "key": "strategy",
    "label": "Strategy",
    "description": "Deep planning and clever moves",
    "games": [{"BGGId": 174430, "Name": "Gloomhaven", "YearPublished": 2017, "ImagePath": "...",
               "GameWeight": 3.87, "ComMinPlaytime": 60, "ComMaxPlaytime": 120, "BayesAvgRating": 8.51}]
  }
]
```

장르 순서는 `strategy`(Strategy), `family`(Family), `party`(Party), `thematic`(Thematic), `war`(Wargames), `childrens`(Children's), `cgs`(Card Games), `deduction`(Deduction). 화면이 영어라 `label`, `description`도 영어로 반환함.
전략은 BGG 카테고리 `Cat:Strategy` 또는 `Cat:Abstract`, 추리는 메커니즘 `Deduction`, 나머지는 같은 이름의 `Cat:*` 카테고리로 판정함.
리뷰 1,000개 이상인 게임 중 `BayesAvgRating` 내림차순으로 최대 6개를 담음. 한 게임이 여러 장르에 나올 수 있음. 목록은 서버 시작 시 한 번 계산함.

### 인기 차트

```bash
curl 'http://localhost:8000/charts'
```

```json
[
  {
    "key": "top",
    "label": "Top Ranked",
    "description": "Highest overall BoardGameGeek rank",
    "games": [{"BGGId": 174430, "Name": "Gloomhaven", "YearPublished": 2017, "ImagePath": "...",
               "GameWeight": 3.87, "ComMinPlaytime": 60, "ComMaxPlaytime": 120, "BayesAvgRating": 8.51,
               "BggRank": 1, "NumOwned": 76471, "NumWish": 17499, "NumUserRatings": 42055}]
  }
]
```

고를 게임도 장르도 없는 사용자에게 처음 보여 줄 목록. 차트 순서와 기준은 다음과 같고, `games`는 이미 순위대로 정렬되어 있어 배열 순서(1위부터)를 그대로 쓰면 됨.

| `key` | `label` | 기준 |
| --- | --- | --- |
| `top` | Top Ranked | BGG 전체 순위(`BggRank`) 오름차순 |
| `most_owned` | Most Owned | 게임을 가진 사람 수(`NumOwned`) 내림차순 |
| `most_wanted` | Most Wanted | 위시리스트에 넣은 사람 수(`NumWish`) 내림차순 |
| `new` | New & Popular | 데이터의 최근 3년(2019\~2021년) 출시작 중 리뷰 1,000개 이상, `BayesAvgRating` 내림차순 |

게임 필드는 장르 게임 필드에 `BggRank`, `NumOwned`, `NumWish`, `NumUserRatings`를 더한 것. 데이터가 2021년 BGG 스냅샷이라 "요즘 뜨는 게임"이 아니라 데이터셋 기준 순위임.
순위·보유 수·위시 수는 `games.csv`에서 미리 계산해 `data/charts_cache.pkl`로 캐시해 두고(Docker 배포 이미지에는 빌드 시 생성, 로컬에서는 첫 요청 시 생성 후 재사용) 메모리에도 기억함. `GET /charts/most_owned`처럼 차트 하나만 받을 수도 있음.

## 3. 오류 처리

| 상황 | 상태 코드 | 응답의 `detail` |
| --- | --- | --- |
| 검색어가 빈 문자열 또는 공백 | 400 | `Search query cannot be empty` |
| 추천 게임명이 공백 | 400 | `Game name cannot be empty` |
| 인원이 0 이하 | 400 | `Players must be greater than 0` |
| 시간이 0 이하 | 400 | `Max time must be greater than 0` |
| 존재하지 않는 기준 게임 | 404 | `Game not found` |
| 추천 조건에 맞는 후보가 없음 | 404 | `No games match the selected conditions` |
| 필수 필드 누락 또는 잘못된 자료형 | 422 | FastAPI 검증 오류 목록 |
| 추천 주소를 GET으로 호출 | 405 | `Method Not Allowed` |
| 존재하지 않는 게임 ID로 상세 조회 | 404 | `Game not found` |
| 자연어 검색 검색어가 너무 김(300자 초과) | 400 | `Search query is too long` |
| 설명 요청의 `basis`가 비었거나 300자 초과, `game_ids`가 1~10개가 아님 | 400 | `Basis cannot be empty` / `Basis is too long` / `Provide between 1 and 10 game ids` |
| `GEMINI_API_KEY` 또는 `gemini_embeddings.npz`가 없을 때 `POST /search/natural` | 503 | `Natural language search is not available` |
| `GEMINI_API_KEY`가 없을 때 `POST /explain` | 503 | `Explanations are not available` |
| `POST /search/natural`이 IP 제한(분당 10회) 초과 | 429 | `Too many requests` |
| `POST /explain`이 IP 제한(분당 30회) 초과 | 429 | `Too many requests` |
| 자연어 검색 전체 시간 예산 초과(폴백까지 모두 시간 초과) | 504 | `Natural language search timed out` |
| Gemini 호출 실패 또는 일일 호출 상한(`GEMINI_DAILY_CALL_LIMIT`) 소진 | 503 | `Natural language search is temporarily unavailable` / `Explanations are temporarily unavailable` |
| 자연어 검색 조건에 맞는 게임이 없음 | 404 | `No games match the selected conditions` |
| 설명 요청의 `mode`가 `similar`인데 `basis`가 알려진 게임이 아님 | 404 | `Game not found` (`game_ids`에 없는 ID는 오류 없이 무시되어 `200`) |
| 임베딩 파일이 없거나 `semantic` 패키지 미설치 상태에서 자연어 검색 | 503 | `Semantic search is not available` |
| 존재하지 않는 장르 키로 장르 게임 조회 | 404 | `Genre not found` |
| 존재하지 않는 차트 키로 차트 조회 | 404 | `Chart not found` |

검색·필터의 결과 없음은 `200 + []`, 추천의 결과 없음은 `404`인 기존 API 동작을 유지함. `detail`은 400·404에서는 문자열, 422에서는 배열이므로 프론트에서 구분함.

## 4. 프론트엔드 연결

다음 두 개발 화면 주소를 허용함.

- `http://localhost:5173`
- `http://127.0.0.1:5173`

화면 주소의 프로토콜, 호스트, 포트를 함께 비교함. 프론트 포트가 5174로 바뀌면 5173으로 맞추거나 환경변수 `ALLOWED_ORIGINS`에 실제 주소를 지정해야 함.

`ALLOWED_ORIGINS`를 지정하면 위 기본 목록을 대신하므로, 필요한 주소를 모두 쉼표로 구분해 넣음. 배포 서버(Google Cloud Run)에는 Vercel 주소를 지정함 ([deploy.md](deploy.md) 참고).

```bash
ALLOWED_ORIGINS=https://boardgame-recommender.vercel.app,http://localhost:5173
```

CORS는 브라우저가 응답을 읽을 수 있도록 허용하는 설정이며, 로그인이나 서버 접근 권한을 대신하지 않음. 현재 API는 쿠키 인증을 사용하지 않으므로 `allow_credentials=False`.

```javascript
async function getRecommendations() {
  const response = await fetch("http://localhost:8000/recommend", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ game_name: "Catan", players: 4, max_time: 90 }),
  });
  const data = await response.json();
  if (!response.ok) {
    const message = typeof data.detail === "string"
      ? data.detail
      : "게임명, 인원수, 시간을 확인해 주세요.";
    throw new Error(message);
  }
  return data; // [{ Name, ImagePath, Similarity, ... }, ...]
}
```

브라우저는 다른 출처로 JSON을 POST하기 전에 `OPTIONS` 사전 확인 요청을 보냄. `CORSMiddleware`가 이 요청과 실제 응답에 필요한 허용 헤더를 처리함. Swagger는 백엔드와 같은 출처에서 열리므로 Swagger 성공만으로 CORS 연동을 검증할 수는 없음.

## 5. 자동 테스트

서버를 별도로 켜지 않아도 실행됨. Python 기본 `unittest`와 FastAPI의 `TestClient`를 사용하고, 필요한 `httpx`는 개발 의존성에 명시되어 있음. GitHub Actions(`.github/workflows/test.yml`)를 통해 Pull Request 및 `main` 브랜치 push 시에도 자동으로 실행됨.

```bash
uv sync --locked
uv run --locked python -m unittest discover -s tests -v
uv run --locked ruff check backend/main.py tests/test_api.py
```

Gemini를 쓰는 테스트는 `tests/gemini_fake.py`의 가짜 클라이언트를 써서 키 없이, 실제 API 호출 없이 실행됨.

| 테스트 파일 | 대상 |
| --- | --- |
| `test_api.py` | 검색·필터·추천·상세·장르 API, 오류 응답, CORS, 게임 이름 감지, 같은 이름 판본 제외 |
| `test_natural_api.py`, `test_natural_search.py` | `POST /search/natural`과 자연어 검색 파이프라인 (필터, 점수, 순위 질의, 시리즈 묶기, 웹 검색, 재순위) |
| `test_explain.py` | `POST /explain` 이유 문장 생성·검증·캐시 |
| `test_gemini.py`, `test_rerank.py`, `test_web_search.py` | Gemini 응답 처리, 재순위 결과 검증, 웹 검색 결과 이름 맞추기 |
| `test_game_profiles.py`, `test_profiles.py`, `test_series.py` | 게임 프로필 생성·읽기, 시리즈 키 |
| `test_limits.py` | IP별 요청 제한, 일일 호출 예산 |
| `test_charts.py` | 인기 차트 계산(`charts.py`)과 `GET /charts`, `GET /charts/{key}` 응답 |
| `test_startup_cache.py` | 시작·TF-IDF(`sklearn` 미import 포함)·차트·시리즈 캐시 생성·재사용·복구 검증 |
| `test_evaluate_natural.py`, `test_semantic_documents.py` | 자연어 검색 평가 지표, e5 임베딩 문서 구성 |

`test_api.py`의 테스트 메서드가 다음을 검증함. 여러 입력을 확인하는 하위 테스트도 포함.

- 실제 데이터 로딩, 검색(정확히 일치·접두어·포함 순 정렬), 조건 필터(플레이 시간 0인 게임 제외), 추천 순위와 기준 게임 제외
- `exclude_ids`를 이용한 중복 없는 재추천(Refresh), 같은 이름 판본 제외, 남은 후보 없음 처리
- "games like Catan" 패턴과 정확한 이름 일치의 게임 이름 감지
- 빈 입력, 누락된 필드, 잘못된 자료형, 존재하지 않는 게임, 후보 없음
- 추천 요청의 POST 사용
- 두 개발 화면 출처의 사전 확인 요청과 정상·오류 응답의 CORS 헤더
- 허용 목록에 없는 출처에는 CORS 허용 헤더를 제공하지 않음
- 장르 8개의 순서, 장르별 인기·정렬·개수 조건, 전략의 추상 게임 포함, 추리의 Deduction 판정
- `GET /genres/{key}/games`의 인원·시간 조건 필터링, 인기 게임 우선 정렬, 잘못된 조건·장르 처리

테스트는 저장소의 실제 데이터에 `Catan`이 존재하는 것을 전제로 함. 데이터셋을 교체하면 해당 기준 게임도 점검해야 함.

## 참고

- [FastAPI CORS 공식 문서](https://fastapi.tiangolo.com/tutorial/cors/)
- [FastAPI 테스트 공식 문서](https://fastapi.tiangolo.com/tutorial/testing/)
- [uv 버전 고정 및 환경 동기화](https://docs.astral.sh/uv/concepts/projects/sync/)
