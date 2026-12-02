# 🚀 배포 가이드 (Deploy Guide)

[🏠 메인 README로 이동](../README.md) • [⚙️ 개발 환경 세팅 가이드](setup.md) • [🔎 자연어 검색](natural_search.md)

프론트엔드는 Vercel, 백엔드는 Google Cloud Run(서울 리전 `asia-northeast3`)에 배포합니다. `main` 브랜치에 push하면 두 서비스 모두 자동으로 다시 배포됩니다.

| 구분 | 서비스 | 주소 예시 |
| :--- | :--- | :--- |
| 백엔드 (FastAPI) | Google Cloud Run (`asia-northeast3`, Docker) | `https://boardgame-recommender-api-....run.app` |
| 프론트엔드 (React + Vite) | Vercel (Hobby) | `https://boardgame-recommender-nine.vercel.app` |

```mermaid
flowchart LR
    U["사용자 브라우저"] --> F["Vercel<br/>(React 정적 파일)"]
    U -- "API 요청 (VITE_BASE_URL)" --> B["Google Cloud Run · 서울<br/>(FastAPI + 데이터)"]
    B -- "자연어 검색·추천 이유" --> G["Google Gemini API"]
```

> [!NOTE]
> - 서버 메모리 사용량은 약 250MB(여유분 포함 `1Gi` 설정)입니다.
> - 이전 방식의 e5 시맨틱 검색(`sentence-transformers`)은 설치하지 않으므로 `/games/semantic-search` 만 꺼지고, 화면의 모든 기능은 정상 동작합니다. 화면의 자연어 검색은 Gemini API를 씁니다.
> - 추천·자연어 검색에 쓰는 `data/` 산출물(`embeddings.npz`, `cf_factors.npz`, `gemini_embeddings.npz`, `game_profiles.json`, `profile_embeddings.npz`)은 git에 포함되어 이미지에 그대로 들어갑니다. 다시 만들었다면 함께 커밋해야 배포에 반영됩니다.
> - 이미지를 빌드할 때 시작·TF-IDF·인기 차트·시리즈 캐시(`*_cache.pkl`)를 미리 만들고 원본 CSV 4개(약 72MB)는 최종 이미지에서 제거합니다. 특히 TF-IDF 캐시는 런타임에 `scikit-learn`을 import하지 않는 경량 변환기(`LiteTfidfVectorizer`)로 로드되므로 `By description` 첫 검색 지연이 크게 줄어듭니다.

---

## 1. 백엔드 배포 (Google Cloud Run · GitHub Actions OIDC)

[`.github/workflows/deploy-backend.yml`](../.github/workflows/deploy-backend.yml) 이 `main` 브랜치 push 시 Docker 이미지를 빌드해 Artifact Registry에 올리고 Cloud Run(`asia-northeast3`)에 배포합니다.

### 사전 GCP 설정 요약
1. **API 활성화**: Cloud Run Admin API, Artifact Registry API, Cloud Build API, IAM Service Account Credentials API, Cloud Scheduler API(주기적 워밍업용)
2. **Artifact Registry**: `asia-northeast3` 리전에 Docker 저장소(`boardgame-api`) 생성 + 최신 이미지 2~3개만 남기는 정리 정책 권장
3. **서비스 계정**: `boardgame-github-deployer` 에 아래 역할 부여
   - `Cloud Run 관리자` (`roles/run.admin`)
   - `Artifact Registry 작성자` (`roles/artifactregistry.writer`)
   - `서비스 계정 사용자` (`roles/iam.serviceAccountUser`)
   - `Cloud Scheduler 관리자` (`roles/cloudscheduler.admin`) — 배포 워크플로가 워밍업 스케줄러(`boardgame-recommender-warmup`)를 자동 생성·갱신할 때 사용 (미부여 상태에서도 배포 자체는 성공)
4. **Workload Identity Federation (OIDC)**: 키 파일 대신 GitHub OIDC 토큰으로 인증
   - Pool(`github-pool`)과 OIDC Provider(`github-provider`, 발급자 `https://token.actions.githubusercontent.com`) 생성
   - 속성 매핑: `google.subject=assertion.sub`, `attribute.repository=assertion.repository`
   - 속성 조건: `assertion.repository == '<소유자>/<저장소>'`
   - 서비스 계정에 `repository` 속성 기준으로 액세스 권한 부여

### Gemini API 키 (자연어 검색·설명)

1. **`main`에 merge하기 전에** GitHub 저장소 **Settings → Secrets and variables → Actions** 에 저장소 시크릿 `GEMINI_API_KEY`를 등록합니다. 등록 전에 배포되면 키가 비어 새 기능(`/search/natural`, `/explain`)만 `503`이고 기존 기능은 정상입니다.
2. 워크플로가 `--set-env-vars "^@^ALLOWED_ORIGINS=...@GEMINI_API_KEY=${{ secrets.GEMINI_API_KEY }}"`로 키를 Cloud Run에 전달합니다.
   (`ALLOWED_ORIGINS`가 쉼표로 여러 주소를 받으므로, gcloud의 대체 구분자 `^@^`를 써서 변수끼리 `@`로 구분합니다.)
3. `--set-env-vars`는 기존 환경 변수를 **모두 덮어씁니다**. Cloud Run 콘솔에서 손으로 넣은 값은 다음 배포 때 사라지므로, 필요한 값은 워크플로에 넣습니다.
4. 키는 Cloud Run 서비스에 **일반 환경 변수로 보입니다** (콘솔에서 서비스 편집 권한이 있는 사람이 볼 수 있음). 키는 백엔드에만 두고 Vercel/프론트엔드에는 절대 넣지 않습니다.
5. `GEMINI_DAILY_CALL_LIMIT`(코드 기본 2000, UTC 자정 초기화)은 워크플로의 `--set-env-vars`에 `@GEMINI_DAILY_CALL_LIMIT=300`으로 이미 들어 있습니다(검색 1회가 Gemini를 여러 번 부르므로 비용 보호용). 값을 바꾸려면 그 부분을 고칩니다. 이 카운터는 **인스턴스 메모리에만** 있어서 인스턴스가 새로 시작될 때(scale-to-zero 후 재시작, 배포, 크래시)마다 0으로 돌아갑니다. 따라서 하루 전체의 엄격한 상한이 아니라 **느슨한 안전장치**입니다.
6. **공개하기 전에 Google 쪽에 하드 한도를 설정합니다.** 진짜 최종 방어선은 Google 쪽입니다. Gemini API 키가 속한 프로젝트에 하루 요청 수(requests per day) 쿼터를 걸고, 결제 계정에는 예산 알림(billing budget alert)을 설정합니다 (Google AI Studio / Google Cloud Console에서 설정. 재순위 호출이 추가되어 검색당 호출이 늘었으니 예산 알림은 꼭 켜 두세요, 메뉴 위치는 화면 구성이 바뀔 수 있어 생략).
7. IP별 요청 제한(60초에 30회)은 `X-Forwarded-For`의 가장 왼쪽 값을 클라이언트 IP로 씁니다. 운영 환경의 실제 헤더 형식에서 이 값이 의도한 IP인지 확인해 두세요.
8. **웹 검색(Google Search 근거) 약관 요약** (`WEB_SEARCH_DAILY_LIMIT=100`은 워크플로에 이미 들어 있습니다). 배포 전에 [Gemini API 추가 약관](https://ai.google.dev/gemini-api/terms)의 근거(grounding) 부분 **전문을 직접 읽으세요**. 요약:
   - 근거 검색 결과와 검색어 추천을 **캐시·저장하지 않습니다**(서버 캐시, 평가 데이터, 브라우저 저장소 모두). 코드는 웹 결과가 쓰인 검색을 캐시하지 않고, `/explain`에 `from_web`을 보내 이유도 캐시하지 않습니다.
   - Google 검색어 추천은 **수정 없이** 결과와 함께 보여 주고, 결과는 요청한 사용자에게만 보여 줍니다.
   - Google은 근거 검색에 쓴 프롬프트와 결과를 30일간 보관합니다.
9. `data/gemini_embeddings.npz`는 이미지에 포함되어 배포됩니다. 파일이 없으면 자연어 검색은 `503`입니다. 게임 프로필(`game_profiles.json`, `profile_embeddings.npz`)이 없으면 자연어 검색은 프로필 없이 설명글 임베딩만으로 동작합니다.

### 배포 실행 및 주소 확인
1. `main` 브랜치에 push하거나 GitHub **Actions → Deploy Backend to Cloud Run → Run workflow** 를 실행합니다.
2. 마지막 **배포 URL 확인** 단계 로그(또는 GCP 콘솔 Cloud Run 서비스 상세)에서 `https://...run.app` 주소를 복사합니다.
3. 브라우저에서 `<Cloud Run URL>/docs` 가 열리면 백엔드 배포 성공입니다.

---

## 2. 프론트엔드 배포 (Vercel)

1. [vercel.com](https://vercel.com) 에 GitHub 계정으로 가입합니다.
2. **Add New → Project** 에서 `boardgame-recommender` 저장소를 가져옵니다.
3. 설정:

   | 항목 | 값 |
   | :--- | :--- |
   | Root Directory | `frontend` |
   | Framework Preset | Vite (자동 인식) |
4. **Environment Variables** 에 백엔드 주소를 추가합니다.
   - Key: `VITE_BASE_URL` (예전 이름 `VITE_API_URL`도 인식하며, 둘 다 있으면 `VITE_BASE_URL`을 씀)
   - Value: 1번에서 확인한 Cloud Run 주소 (끝에 `/` 없이)
   - Type: **Config** (Secret 으로 저장하면 경고가 나오고, 나중에 Config 로 바꿀 수 없어 지우고 다시 만들어야 함)
5. **Deploy** 를 누르면 `https://<프로젝트이름>.vercel.app` 주소가 생깁니다.
   대표 주소는 **Settings → Domains** 에서 확인합니다.

> [!IMPORTANT]
> `VITE_BASE_URL` 은 빌드할 때 코드에 들어갑니다. 값을 바꾸면 **Deployments → ⋯ → Redeploy** 해야 반영됩니다.
> 이 값은 브라우저에 공개되는 주소일 뿐이라 공개되어도 괜찮습니다. 토큰 같은 비밀값은 `VITE_` 변수에 넣지 않습니다.

---

## 3. 서로 연결 확인

- Vercel 주소가 바뀌면 [`.github/workflows/deploy-backend.yml`](../.github/workflows/deploy-backend.yml) 의 `ALLOWED_ORIGINS` 를 수정해 재배포합니다.
- Cloud Run 주소가 바뀌면 Vercel의 `VITE_BASE_URL` 을 바꾸고 Redeploy 합니다.

PowerShell에서 CORS 설정을 확인하는 방법:

```powershell
curl.exe -s -i -H "Origin: https://boardgame-recommender-nine.vercel.app" https://<서비스주소>.run.app/genres | Select-String "access-control-allow-origin"
```

`access-control-allow-origin: https://boardgame-recommender-nine.vercel.app` 이 출력되면 정상입니다.

---

## 4. 자주 묻는 질문

**Q. 한동안 안 쓰다가 접속하면 첫 요청이 조금 느려요.**
- `min-instances=0` 설정에서는 일정 시간 요청이 없으면 컨테이너가 내려가고, 다음 요청 시 다시 시작됩니다.
- 콜드스타트와 `By description` 첫 검색 지연을 줄이기 위해 아래 최적화가 적용되어 있습니다.
  - **인프라·Cloud Scheduler 워밍업**: Startup CPU Boost(`--cpu-boost`) + [`.github/workflows/deploy-backend.yml`](../.github/workflows/deploy-backend.yml)이 GCP Cloud Scheduler 작업(`boardgame-recommender-warmup`, 월 3개 무료 티어 내)을 한국시간 **09:00~23:50 사이 10분마다** `GET /`을 호출하도록 자동 동기화합니다. (최초 1회 GCP에서 **Cloud Scheduler API 활성화** 및 `boardgame-github-deployer` 서비스 계정에 `roles/cloudscheduler.admin` 역할 부여 필요. 직접 CLI로 만들려면 `gcloud scheduler jobs create http boardgame-recommender-warmup --location asia-northeast3 --schedule "*/10 9-23 * * *" --time-zone "Asia/Seoul" --uri "https://<서비스주소>.run.app/" --http-method GET --attempt-deadline 60s`)
  - **프론트엔드 선제 워밍업**: 어느 화면으로 접속하든 [`App.tsx`](../frontend/src/App.tsx) 마운트 시 `GET /`(`useServerInfo()`)를 바로 호출해 검색어를 입력하는 동안 백엔드를 미리 깨웁니다.
  - **백엔드 기동·첫 검색 최적화**: Docker 빌드 시 시작·TF-IDF·차트·시리즈 캐시를 미리 생성하고 원본 CSV를 제거하며, 서버 기동 직후 백그라운드(`lifespan`)에서 `scikit-learn` 없이 TF-IDF 캐시와 `google.genai` 클라이언트를 선제 적재합니다.

**Q. 화면에서 검색이 안 돼요.**
- F12 → Console 에 `blocked by CORS policy` 가 있으면 `ALLOWED_ORIGINS` 가 Vercel 주소와 정확히 같은지 확인합니다.
- F12 → Network 의 요청 주소가 `localhost:8000` 이면 Vercel의 `VITE_BASE_URL` 설정 후 Redeploy 합니다.

**Q. 로컬 개발에는 영향이 없나요?**
- 없습니다. 환경변수를 지정하지 않으면 기존처럼 `http://localhost:8000` 과 `http://localhost:5173` 을 사용합니다.
