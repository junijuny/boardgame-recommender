# 🔎 자연어 검색 가이드 (`POST /search/natural`)

[🏠 메인 README로 이동](../README.md) • [🧠 추천 파이프라인](recommendation_pipeline.md) • [🔌 백엔드 API](backend_api.md)

한국어·영어 검색어("친구들과 가볍게 하는 협력 게임")를 Gemini로 이해해 5개를 추천하는 "By description" 탭의 동작을 정리한 문서. 로컬 모델(`sentence-transformers`)이 필요 없어 Cloud Run에서도 동작함.
모든 명령은 프로젝트 최상위 폴더에서 실행하고, 루트 `.env`(git 제외)에 `GEMINI_API_KEY=...`가 있어야 함.

관련 코드: `backend/natural_search.py`(파이프라인), `backend/gemini.py`(Gemini 호출), `backend/rerank.py`(재순위), `backend/web_search.py`(웹 검색), `backend/profiles.py`·`backend/series.py`(프로필·시리즈), `backend/explain.py`(이유 문장)

## 1. 전체 흐름

```mermaid
flowchart LR
    Q["검색어 + 인원 + 시간"] --> D{"게임 이름?"}
    D -- "games like Catan" --> G["By game 탭으로 전환"]
    D -- 아니면 --> I["1. 질의 이해<br/>(Gemini)"]
    I --> W["2. 웹 검색<br/>(필요할 때만)"]
    W --> F["3. 하드 필터"]
    F --> E["4. 질의 임베딩"]
    E --> S["5. 점수"]
    S --> R["6. 시리즈 묶기"]
    R --> K["7. Gemini 재순위<br/>Top 5"]
```

### 0. 게임 이름 감지 (Gemini 호출 전)

`recommend_engine.detect_game`이 검색어에서 게임 이름을 찾음.

- **"games like Catan"**, "something similar to Catan", **"카탄 같은 게임"**, **"스플렌더와 비슷한 보드게임"**처럼 명시적인 유사 게임 패턴이고 이름(주요 한국어 별칭 포함)이 데이터에 있으면 Gemini를 부르지 않고 `redirect_to_game: true`와 `suggested_game`을 돌려줌. 화면은 By game 탭으로 넘어가 같은 인원·시간으로 바로 추천함 (`exclude_ids`가 있는 Refresh 요청은 제외)
- 검색어 전체가 게임 이름과 정확히 같으면(예: "Catan", "카탄") 검색은 그대로 진행하고 `suggested_game`만 채움. 화면은 "Looking for games similar to Catan? [Switch to By game]" 안내를 띄움
- 같은 이름의 판본이 여러 개면 리뷰 수가 가장 많은 것을 고름

### 1. 질의 이해

`gemini-4-hydrogen`(`ThinkingLevel.LOW`, `EXTRACT_MAX_TOKENS=4096`, 벽시계 상한 `6.0초`, SDK 타임아웃 `10초`, 재시도 없음)가 검색어를 다음 조건으로 바꿈. 인원·시간은 화면 값만 사용함. 1차 모델이 시간 초과하거나 오류를 내면 경량 모델(`gemini-3.5-flash-lite`, `MINIMAL`, 상한 `2.2초`)로 즉시 폴백하고, 그마저 실패하면 원문 질의 임베딩 전용 검색으로 강등해 전체 검색이 11초를 넘지 않게 함(폴백 의도는 캐시하지 않음).

| 필드 | 의미 |
| --- | --- |
| `search_text` | 장르·핵심 메커니즘·플레이어 상호작용·분위기를 묘사하는 영어 2~3문장. 고유명사·게임 제목·출시 연도는 쓰지 않음 (예: "마피아 같은 게임" → 숨겨진 역할과 블러핑 묘사) |
| 포함·제외 메커니즘/테마 | 데이터의 이름 목록 안에서만 선택 |
| `weight_min`·`weight_max` | 난이도 범위 |
| `age_max` | 권장 나이 상한 |
| `year_min`·`year_max` | 출시 연도 범위 (예: "2000년 이전" → `year_max: 1999`, "2015년 이후" → `year_min: 2015`, "90년대" → `1990~1999`) |
| `categories` | BGG 카테고리 |
| `sort` | 순위 기준 (`relevance`·`popularity`·`rating`·`newest`, 아래 "순위 질의") |
| `low_text` | 설명이 짧은 게임을 찾는지 여부 |
| `keywords` | 메타데이터 키워드 (시리즈·제작자·국가) |
| `terms` | 단어 일치용 단어 (최대 3개; 과장·비유 표현의 문자적 명사는 제외) |
| `needs_web`, `web_query` | 바깥 사실이 필요한지, 필요하면 웹 검색어 |
| `exact_players` | 2인 전용·솔로 등 특정 인원 전용 게임 요청 여부 |
| `avoid` | 자유 형식 제외 요소 (최대 5개, 예: `"direct conflict"`, `"high luck"`) |
| `candidate_titles` | Reverse-RAG용 영문 BGG 공식 후보 제목 (최대 10개; 순위·웹·억지 질의는 빈 목록) |

검색어를 짧게 옮기면("game exploring space") 제목이나 설명글에 같은 단어가 들어간 게임이 올라와서 `search_text`를 묘사 문장으로 쓰게 함.

### 2. 웹 검색 (필요할 때만)

`needs_web`이면 필터링 **전에** `gemini-3.5-flash-lite`가 Google Search 근거로 해당하는 게임 이름을 찾고, 이름을 우리 데이터의 게임과 맞춰 `web_ids`를 만듦. 자세한 규칙은 아래 "웹 검색" 절.

### 3. 하드 필터

- 인원, 플레이 시간 구간, **인기도 모드(`popularity_mode`)**:
  - `all` (기본): 평점 5.5 이상, 리뷰 1,000개 이상 (장르 화면과 같은 기준)
  - `mainstream` (`Popular`): 평점 5.5 이상, 리뷰 5,000개 이상 (대표 인기작 풀)
  - `hidden_gems` (`Hidden gems`): 평점 6.2 이상, 리뷰 300~5,000개 (숨은 명작 풀, 시리즈 대표 선택 시 평점 우선)
- **편집 가능한 조건 오버라이드(`filter_overrides`)**: 응답의 `filters`로 내려간 추출 조건(카테고리·포함/제외 태그·난이도·나이·연도·`low_text`·`exact_players`)을 사용자가 화면 칩에서 수정해 보내면 캐시된 의도 위에 덮어쓰고 재검증함
- 제외 태그를 가진 게임 제외. 난이도(`±0.4`)·권장 나이(`+2세`)는 여유 마진을 두고 필터링하며, 요청 범위를 벗어난 정도는 소프트 점수에서 선형 감점함 (난이도·나이를 모르는 게임은 남김)
- **출시 연도 필터**: `year_min` 또는 `year_max`가 있으면 출시 연도 미상(`YearPublished == 0`)을 제외하고 해당 구간에 속하는 게임만 남김 (예: "2000년 이전 명작" → 1999년 이하 게임만 평점순 정렬)
- `exclude_ids`의 게임과, 그 게임과 **이름이 같은 다른 판본**도 제외 (`recommend_engine.exclude_mask`)
- 리뷰가 적은 무명 게임은 설명글이 짧고 일반적이라 짧은 질의와 가장 가깝게 나와 대표 게임을 밀어냄. 그래서 후보에서 뺌
- **메타데이터 키워드 필터**: `keywords`가 게임 프로필 메타데이터(시리즈·제작자·국가)에 걸리는 후보가 5개 시리즈 이상(`META_HARD_MIN`)이거나 순위 질의면 필수 조건으로 씀. 그보다 적으면 후보는 유지하되 일치 대표 게임을 후보 상단에 고정(`meta_pin`)함. 웹 검색이 성공했으면 웹 근거가 필수 신호이고 프로필 제작자 정보는 틀릴 수 있어 태그로만 셈
- **웹 하드 필터**: 필터를 통과한 후보 중 웹이 확인한 게임이 5개 시리즈 이상(`WEB_HARD_MIN`)이면 그 게임들만 후보로 남김. 그보다 적으면 후보는 그대로 두고 웹 일치를 포함 태그 하나로 셈
- **전용 인원 순위 필터**: 순위 질의에서 `exact_players`가 true면 `MinPlayers == MaxPlayers == 인원`(부족하면 `BestPlayers == 인원` 포함)으로 먼저 걸러내어 임베딩 `SORT_POOL` 절단 없이 대표 게임을 정렬함

### 4. 질의 임베딩

`gemini-embedding-2`(768차원)로 `search_text`와 원문 `query`를 배치 1회 호출로 함께 벡터화(`0.7·search_text + 0.3·원문`)해 `data/gemini_embeddings.npz`의 게임 벡터와 코사인 유사도를 계산함. 게임 프로필 임베딩이 있는 게임은 `0.5·원문 코사인 + 0.5·프로필 코사인`(`PROFILE_VECTOR_WEIGHT`)을 쓰고, 백분위(25%~99%) 기준으로 0~1 정규화함. `search_text`가 비면(순위 질의) 임베딩은 계산하지 않음.

### 5. 점수

- 유사도 = 0.7·임베딩 + 0.15·IDF 가중 포함 태그 일치 비율 + 0.15·단어 일치(`terms`). 없는 신호는 빼고 나머지 비중으로 다시 맞춤
- 최종 점수 = 0.65·유사도 + 0.2·평점 + 0.15·보조 신호(추천 인원 적합도, 언어 의존도, 난이도·연령 여유 구간 적합도, 전용 인원 적합도)

### 6. 시리즈 묶기 & Reverse-RAG 후보 합집합

- 같은 시리즈(확장·버전·외전·외국어판·리임플리멘테이션)는 대표 한 게임만 남김 (태그 일치가 많은 것, 같으면 리뷰 수·숨은 명작 모드에서는 평점이 높은 것). `backend/series.py`는 출판사·디자이너 괄호 라벨이 없는 순수 게임 시리즈 `Family` 전체(예: `Mysterium`↔`Tajemnicze Domostwo`), 대표 게임과 `Family` 키 통일(`Kingdomino`↔`Kingdomino Duel`), 악센트·접두사·이명 매핑(`Twice as Clever!`↔`That's Pretty Clever!`, `Eat Poop You Cat`↔`Telestrations`, `Brass: Lancashire`↔`Brass: Birmingham`)까지 통합함
- **Reverse-RAG 후보 합집합(`_build_shortlist`)**: 1단계에서 LLM이 제안한 `candidate_titles` 중 DB에 실존하고 **모든 하드 필터를 통과한 게임**(최대 10개)을 시리즈 대표로 변환해, 임베딩·점수 상위 후보와 합집합으로 총 18개(`SHORTLIST_SIZE`)의 재순위 후보를 구성함. 웹 또는 소수 메타데이터가 확인한 대표 게임은 최우선 고정

### 7. Gemini 재순위 (스마트 라우팅 & 즉시 재정렬)

- 점수·Reverse-RAG 합집합 상위 후보 18개(`SHORTLIST_SIZE`)와 선택된 인원·시간(`Selected filters`)을 Gemini(`RERANK_MAX_TOKENS=4096`)에 넘겨 질문에 맞는 순서로 다시 정하고, 질문 해석 한 줄(`interpretation`, "Read as: ...")과 약한 일치 여부(`weak_match`)를 함께 돌려줌. 프롬프트 정적 규칙은 `system_instruction`으로 분리해 Implicit Context Caching을 활용하며, `rerank_facts`는 `None`·빈 배열 필드를 생략해 무손실 압축함. 프롬프트에 메커니즘 다양성, 일반 분위기 질의의 헤비 캠페인(`weight >= 3.5`) 상단 노출 방지, 이명·외국어판 중복 금지, 과장 표현 `weak_match` 의도 우선 규칙이 포함됨. 재순위 결과 뒤에 기존 순서를 이어 붙여 시리즈당 1개로 5개를 채움
- **스마트 라우팅**: 자유 형식 제외(`avoid`)가 없는 질의 중 구체적 메커니즘·테마·키워드·웹 근거(`needs_web`)가 있거나 1단계 `gemini-4-hydrogen` Reverse-RAG 후보가 DB에 3개 이상(`RERANK_CANDIDATE_FAST_MIN`) 매칭되는 질의는 `gemini-3.5-flash-lite`(`MINIMAL`)로 빠르게(~0.8초) 재순위함. 자유 부정어(`avoid`)가 포함되거나 후보 매칭이 부족한 까다로운 질의만 `gemini-3.8-flash`(`LOW`)로 에스컬레이션해 정밀도와 다양성을 지킴
- **11초 전체 시간 예산 & 자동 강등**: 자연어 검색 전체를 `SEARCH_WALL_SECONDS=10.2초` 단일 예산으로 관리함(프론트엔드 `POST /search/natural` 요청도 11초 제한). 남은 예산이 `3.2초` 미만이면 느린 재순위를 경량 모델(`flash-lite`)로 자동 강등하고(캐시 미저장), `1.0초` 미만이면 재순위를 건너뛰고 MMR 로컬 점수 순위를 즉시 반환함. 웹 검색도 남은 예산(`WEB_RESERVE_SECONDS=1.8초` 확보) 안에서 최대 `5초`로 제한함. 폴백이 발생하면 응답의 `fallback: true`와 `Server-Timing` 헤더로 알리며, 화면은 안내와 "Retry full search" 버튼을 표시함. 콜드스타트·네트워크 장애 등으로 브라우저에서 11초를 넘기면 요청을 중단하고 "Try again"과 "Quick search"(`skip_rerank: true`) 조치를 제공함
- **즉시 재정렬(`skip_rerank: true`)**: 사용자가 조건 칩을 끄거나 인기도 토글을 바꿀 때는 캐시된 의도·임베딩 벡터를 재사용하고 재순위를 생략해 추가 LLM 호출 없이(~50ms) MMR 로컬 재정렬 결과를 반환함. 원래 조건으로 `Reset filters`하거나 최초 인기도 모드로 되돌릴 때는 `skip_rerank: false`로 캐시된 재순위 결과를 그대로 복원함
- 재순위 호출이 남은 예산(`RERANK_WALL_SECONDS=5초` 이내) 안에 끝나지 않거나 실패하면 건너뛰고, 이때만 기존 점수 순서에서 MMR(다양성 재정렬)로 5개를 고름
- 결과는 질의·인원·시간 구간·인기도 모드·필터 오버라이드별로 캐시해 "Refresh"와 원복 시 다시 호출하지 않음
- `weak_match`가 true면 화면이 "We couldn't find a close match. These are the nearest games."를 띄우고, `/explain`은 `weak_match`를 받아 이유 문장을 부드럽게 씀. 재순위 결과를 기존 순서로 채워야 했을 때도 true

## 2. 웹 검색

질문에 바깥 사실이 필요하면("Spiel des Jahres 수상작", "한국인이 만든 게임") 필터링 앞 단계에서 Gemini가 Google Search 근거로 게임 이름을 찾음. 응답의 `web`에 요약과 Google 검색어 추천 위젯 HTML이 담기고 화면은 "From the web" 상자로 보여 줌. 재순위에는 후보마다 "웹이 언급했는가"가 사실로 전달되고 프로필 메타데이터보다 웹을 우선함.

- 웹 검색이 성공했는데 결과 페이지에 웹이 확인한 게임이 3개 미만(`WEB_WEAK_MIN`)이면 `weak_match`를 true로 정함 (재순위 결과와 무관하게)
- 웹 결과가 쓰인 검색은 서버 캐시에 넣지 않으며(약관), 화면은 `/explain`에 `from_web: true`를 보내 이유도 캐시하지 않고 클라이언트 쿼리 캐시에도 남기지 않음
- 웹 질문에서 "Refresh"를 누르면 같은 질문으로 웹 검색을 다시 실행함(캐시를 쓰지 않으므로)
- 일일 한도(`WEB_SEARCH_DAILY_LIMIT`, 기본 100)를 넘거나 `NATURAL_WEB_SEARCH=0`이면 웹 없이 동작함
- 자동 평가(`evaluate_natural`)는 근거 결과를 저장·평가에 쓸 수 없어 항상 웹 검색을 끄고 실행함. 그래서 이 단계의 품질은 평가 점수에 안 잡히고 직접 확인해야 함
- 약관 요약과 배포 시 주의점은 [deploy.md](deploy.md) 참고

## 3. 순위 질의 ("가장 유명한 게임", "평점 높은 명작", "최신 게임")

"유명한", "평점 높은", "최신"은 장르가 아니라 순위 기준이고, 이 정보는 설명글이 아니라 리뷰 수·평점·출시 연도 열에 있음. 그래서 질의 이해 단계에서 Gemini가 `sort`도 함께 정함 (추가 호출 없음).

| `sort` | 예시 표현 | 정렬 열 |
| --- | --- | --- |
| `relevance` (기본) | 그 밖의 모든 질의 | 위 4~7번 그대로 |
| `popularity` | 유명한, 인기 있는, 국민 게임, 입문용 | `NumUserRatings` (리뷰 수) |
| `rating` | 평점 높은, 명작 (BGG 평점이지 게임 안의 점수가 아님) | `BayesAvgRating` |
| `newest` | 최신, 요즘 나온 | `YearPublished` (데이터는 2021년 출시작까지) |

- 장르 묘사가 없으면(`search_text`가 빈 문장) 임베딩 없이 조건에 맞는 게임 전체를 정렬함 → "가장 유명한 게임": Pandemic, Carcassonne, Catan…
- 포함 태그가 있으면 그 태그를 가진 게임 안에서만 정렬함 → "가장 유명한 협력 게임": Pandemic, Gloomhaven, Forbidden Island…
- 장르 묘사가 있으면 임베딩 상위 50개(`SORT_POOL`) 안에서 정렬함 → "명작으로 꼽히는 우주 게임": Terraforming Mars, Race for the Galaxy…
- 같은 값이면 리뷰 수가 많은 순. 다양성 재정렬은 하지 않음. 응답의 `SortedBy`로 어떤 기준이었는지 알 수 있고, 화면은 `newest`일 때 "데이터는 2021년 출시작까지" 안내를 띄움
- `Score`는 순위 목록 전체에 걸쳐 `1.0 - i/목록 길이`로 줄어듦 (1위 1.0)
- 설명 문장에는 리뷰 수·평점·출시 연도를 근거로 쓸 수 있음 (예: "over 100,000 BGG reviews")

## 4. 추천 이유 (`POST /explain`)

결과 5개의 이유를 Gemini 한 번 호출로 영어 한 문장씩 만듦 (메커니즘·테마·난이도·인원·시간·설명글 앞부분 등 주어진 게임 정보만 근거). "By game" 결과에도 같은 설명이 붙음. 실패하면 화면은 공통 메커니즘 칩을 보여 줌.

## 5. 데이터 준비

필요한 파일은 모두 git에 포함되어 있음. 게임 데이터를 바꿨을 때만 다시 만들어 커밋함 (배포 이미지에 포함됨).

```bash
# 설명글 Gemini 임베딩 → data/gemini_embeddings.npz (게임 21,125개, 약 7분, 약 $1.7, 이어서 실행 지원)
uv run --env-file .env python -m backend.build_gemini_embeddings

# 게임 프로필 → data/game_profiles.json
uv run --env-file .env python -m backend.build_game_profiles --sample   # 시범 약 50개 (결과를 직접 검토)
uv run --env-file .env python -m backend.build_game_profiles            # 전체 (중단 후 다시 실행하면 이어서 진행)

# 프로필 임베딩 → data/profile_embeddings.npz (약 1분, 약 400원)
uv run --env-file .env python -m backend.build_profile_embeddings
```

- 파일에 저장된 모델·차원이 코드와 다르면 자연어 검색이 꺼짐. 기존 `embeddings.npz`(e5)는 "비슷한 게임" 추천용으로 그대로 사용함
- 게임 프로필은 Gemini가 쓴 플레이 경험 설명 + franchise·base_game·제작자·국가 정보. 리뷰 1,000개 이상 게임(약 2,900개)이 대상이고, 제작자·국가는 리뷰 3,000개 이상 게임만 채움. 검색에만 쓰이고 화면에는 보이지 않음
- `natural_search.PROFILE_VECTOR_WEIGHT`(0~1)로 프로필 임베딩 반영 비율을 정함 (평가: `stage3_blend0/30/50.json`, `stage3_profilevec.json`). franchise·제작자·국가는 키워드 일치와 시리즈 묶기에 쓰임

## 6. 호출 제한과 설정

| 항목 | 값 |
| --- | --- |
| 검색어 길이 | 300자 이하 |
| `/search/natural` IP별 제한 | 60초에 10회 |
| `/explain` IP별 제한 | 60초에 30회 |
| `GEMINI_DAILY_CALL_LIMIT` | 인스턴스당 하루 Gemini 호출 수 (코드 기본 2000, 배포 300, UTC 자정 초기화) |
| `WEB_SEARCH_DAILY_LIMIT` | 인스턴스당 하루 웹 검색 수 (기본 100) |
| `NATURAL_WEB_SEARCH` | `0`이면 웹 검색 끔 (기본 켜짐) |

일일 카운터는 인스턴스 메모리에만 있어 재시작하면 0이 되는 느슨한 안전장치임. 실제 하드 한도는 Google 쪽 쿼터·예산 알림으로 설정함 ([deploy.md](deploy.md)). 같은 검색어·설명은 서버 메모리에 캐시함.

## 7. 검색 품질 평가

질의 40개(`data/natural_eval_queries.json`, 정답 `good` / 오답 `bad` 게임 id 포함)로 hit@5, precision@5, recall@N, 시리즈 중복, bad 비율, 단계별 지연 시간(mean/p50/p95) 및 토큰 사용량을 측정함.

```bash
uv run --env-file .env python -m backend.evaluate_natural --label <이름>
# 디스크 캐시 없이 실호출 지연 시간까지 함께 재려면
uv run --env-file .env python -m backend.evaluate_natural --label <이름> --no-cache
```

- 결과는 `data/natural_eval_results/<이름>.json`에 저장되고 표가 출력됨
- 의도와 질의 벡터는 `data/natural_eval_cache.json`(git 제외)에 저장되어 재실행 시 Gemini 호출을 줄임
- 의도 추출 프롬프트를 바꿨다면 `--fresh-intents`로 저장된 의도를 무시하고 다시 추출함
- 비용: 캐시 없는 전체 실행 1회에 약 200~300원 (질의당 Gemini 호출 약 2회)

### 평가 결과

유형별 Hit@5 / Precision@5. baseline/stage2/stage3/stage4는 이전 단계, **stage5 = `gemini-3.8-flash` + 파이프라인 개선 (현재)**.

| 유형 (질의 수) | baseline | stage2 | stage3 | stage4 | stage5 |
| --- | --- | --- | --- | --- | --- |
| 전체 (40) | 0.82 / 0.35 | 0.88 / 0.36 | 0.88 / 0.42 | 0.97 / 0.53 | **1.00 / 0.58** |
| audience (7) | 0.71 / 0.23 | 0.71 / 0.23 | 0.71 / 0.23 | 1.00 / 0.60 | **1.00 / 0.69** |
| external (5) | 0.50 / 0.20 | 1.00 / 0.30 | 1.00 / 0.60 | 1.00 / 0.70 | **1.00 / 0.80** |
| genre (6) | 0.83 / 0.30 | 0.83 / 0.27 | 0.83 / 0.27 | 0.83 / 0.33 | **1.00 / 0.33** |
| mood (7) | 0.86 / 0.26 | 0.86 / 0.26 | 0.86 / 0.34 | 1.00 / 0.37 | **1.00 / 0.37** |
| ranking (4) | 1.00 / 0.85 | 1.00 / 0.90 | 1.00 / 0.90 | 1.00 / 0.90 | **1.00 / 1.00** |
| series (5) | 1.00 / 0.40 | 1.00 / 0.44 | 1.00 / 0.44 | 1.00 / 0.48 | **1.00 / 0.48** |
| no_answer (6) | - | - | - | 약한 일치 0.83 | **약한 일치 1.00** |

- 5단계: 전체 Hit@5 0.97 → **1.00**, Precision@5 0.53 → **0.58**, Recall@25 0.64 → **0.66**, `no_answer` 약한 일치 0.83 → **1.00** (정상 질의 오탐 0). 시리즈 중복률 0, 나쁜 게임 비율 0 유지
- 2인 순위 질의(`Most popular two-player game`) Precision@5 0.60 → 1.00 / Recall@25 0.30 → 0.90, `"할머니, 할아버지"` Precision@5 0.20 → 1.00, `"A pirate-themed game"` Hit@5 0.00 → 1.00 개선
- `SHORTLIST_SIZE` 18. 현재 운영 모델은 의도 추출(Reverse-RAG 포함)에 `gemini-4-hydrogen`(`LOW`, 시간 초과 시 `gemini-3.5-flash-lite` 폴백), 일반 재순위·이유·웹 검색에 `gemini-3.5-flash-lite`(`MINIMAL`), 자유 부정어(`avoid`)·소수 후보 에스컬레이션 재순위에 `gemini-3.8-flash`(`LOW`)를 사용하며 전체 검색 예산 `SEARCH_WALL_SECONDS` 10.2초(`RERANK_WALL_SECONDS` 5초, 프론트 11초 상한)로 꼬리 지연을 차단함 (40개 질의 벤치마크 기준 Hit@5 **1.00**, Precision@5 **0.62**, `no_answer` **1.00**, `dup`/`bad` **0.00**, 재순위 평균 **3.04초 → 0.96초** 단축)

설계 배경은 [superpowers/specs/2026-11-15-natural-search-accuracy-design.md](superpowers/specs/2026-11-15-natural-search-accuracy-design.md) 참고.
