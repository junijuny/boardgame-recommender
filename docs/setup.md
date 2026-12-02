# ⚙️ 개발 환경 세팅 가이드 (Setup Guide)

<div align="center">

![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)
![uv](https://img.shields.io/badge/uv-0.13+-DE5FE9?style=flat-square&logo=uv&logoColor=white)
![Node.js](https://img.shields.io/badge/Node.js-v20.19+-339933?style=flat-square&logo=node.js&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-19-61DAFB?style=flat-square&logo=react&logoColor=black)
![Antigravity](https://img.shields.io/badge/Built%20with-Antigravity-4285F4?style=flat-square&logo=google)

<br/>

**보드게임 추천 시스템 팀 프로젝트를 원활하게 진행하기 위한 공통 개발 환경 구축 가이드입니다.**  
팀원 4명 모두 동일한 환경을 구성하여 버전 차이로 인한 버그를 미연에 방지합니다.

[🏠 메인 README로 이동](../README.md) • [📖 상세 프로젝트 계획서 보기](project_plan.md) • [🏗️ 시스템 구조](architecture.md) • [🚀 배포 가이드](deploy.md)

</div>

---

## 📌 목차
1. [사전 필수 프로그램 설치](#1-사전-필수-프로그램-설치)
2. [uv 가상환경 및 의존성 동기화 (팀원 온보딩)](#2-uv-가상환경-및-의존성-동기화-팀원-온보딩)
3. [패키지 추가 및 코드 품질 관리 (필요 시)](#3-패키지-추가-및-코드-품질-관리-필요-시)
4. [VS Code & Jupyter 개발 환경 연동](#4-vs-code--jupyter-개발-환경-연동)
5. [백엔드 환경 설정 (FastAPI)](#5-백엔드-환경-설정-fastapi)
6. [프론트엔드 환경 설정 (React + Vite)](#6-프론트엔드-환경-설정-react--vite)
7. [자주 묻는 질문 및 트러블슈팅 (FAQ)](#7-자주-묻는-질문-및-트러블슈팅-faq)
8. [유용한 참고 링크](#8-유용한-참고-링크)

---

## 1. 사전 필수 프로그램 설치

프로젝트 시작 전, 다음 도구들이 설치되어 있어야 합니다.

| 프로그램 | 권장 버전 | 설명 및 다운로드 |
| :--- | :--- | :--- |
| **uv** | 최신 버전 | 초고속 파이썬 패키지 및 가상환경 관리자 ([공식 문서/설치](https://docs.astral.sh/uv/)) |
| **VS Code** | 최신 버전 | 메인 코드 에디터 ([다운로드](https://code.visualstudio.com/)) |
| **Git** | 2.x 이상 | 형상 관리 및 GitHub 협업 도구 ([다운로드](https://git-scm.com/)) |
| **Node.js** | v20.19 이상 (LTS 권장) | 프론트엔드 빌드 및 실행 도구. Vite 8 요구 사항 ([다운로드](https://nodejs.org/)) |

> [!NOTE]
> Rust 기반 초고속 패키지 관리자인 **`uv`**를 사용합니다. Python 3.12 바이너리 다운로드부터 가상환경 격리까지 모두 자동으로 처리됩니다.

---

## 2. uv 가상환경 및 의존성 동기화 (팀원 온보딩)

새로 저장소를 클론한 팀원은 복잡한 설정 없이 **단 한 줄의 명령어로 동일한 Python 3.12 가상환경 및 패키지를 세팅**할 수 있습니다.

```bash
# 프로젝트 루트 디렉터리(boardgame-recommender)에서 실행
uv sync
```

> [!TIP]
> - `uv sync`를 실행하면 시스템에 Python 3.12가 설치되어 있지 않아도 `uv`가 필요한 버전을 자동으로 다운로드하고 `.venv`를 생성하여 `uv.lock`에 정의된 패키지를 정확한 버전으로 설치합니다.
> - 프로젝트에 이미 `pyproject.toml`과 `uv.lock`이 구성되어 있으므로 **`uv init`은 다시 실행하지 않습니다.**
> - 가상환경을 수동 활성화(activate)하지 않아도 `uv run <명령어>`를 통해 가상환경 내에서 안전하게 스크립트를 실행할 수 있습니다.

---

## 3. 패키지 추가 및 코드 품질 관리 (필요 시)

### 3.1 신규 패키지 추가
새로운 라이브러리가 필요할 때만 아래 명령어를 사용합니다 (설치 시 `pyproject.toml`과 `uv.lock`이 자동 갱신됩니다):

```bash
# 일반 런타임 패키지 추가
uv add <패키지명>

# 개발/분석용 패키지 추가 (--dev)
uv add --dev <패키지명>
```

### 3.2 코드 품질 및 린트/포맷 검사 (Ruff)
코드 스타일 통일을 위해 초고속 린터/포매터인 `ruff`가 개발 그룹에 포함되어 있습니다:

```bash
# 코드 린트 검사
uv run ruff check .

# 코드 자동 수정 (린트 오류 자동 수정)
uv run ruff check --fix .

# 코드 포맷팅 (Black 스타일 코드 정렬)
uv run ruff format .
```

### 3.3 설치 정상 확인
아래 단일 명령어로 필수 패키지 임포트와 파이썬 버전을 테스트합니다:

```bash
uv run python -c "import pandas as pd, numpy as np, sklearn, matplotlib; print(f'Python: 3.12 | Pandas: {pd.__version__} | Scikit-Learn: {sklearn.__version__} - 환경 설정 완료!')"
```

출력 예시:
```text
Python: 3.12 | Pandas: 3.0.x | Scikit-Learn: 1.9.x - 환경 설정 완료!
```

---

## 4. VS Code & Jupyter 개발 환경 연동

### 4.1 필수 VS Code 확장 프로그램
VS Code 왼쪽 확장 탭(`Ctrl + Shift + X`)에서 아래 익스텐션을 설치합니다:
- **Python** (`ms-python.python`)
- **Jupyter** (`ms-toolsai.jupyter`)

### 4.2 주피터 노트북 커널 지정
1. VS Code에서 새 주피터 노트북(`.ipynb`)을 생성하거나 엽니다.
2. 노트북 우측 상단의 **[Select Kernel]** 버튼을 클릭합니다.
3. **[Python Environments...]** 선택 → 프로젝트 루트의 **`.venv (Python 3.12.x)`** 가상환경을 선택합니다.
4. 코드 셀을 실행(`Shift + Enter`)하여 정상 구동되는지 확인합니다.

> 💡 별도의 웹 브라우저에서 주피터 랩을 띄우려면 터미널에 `uv run jupyter lab`을 입력하세요.

---

## 5. 백엔드 환경 설정 (FastAPI)

추천 엔진을 웹 API로 서빙하기 위한 `FastAPI`, `Uvicorn`은 `pyproject.toml`에 포함되어 있어 `uv sync` 시 함께 설치됩니다.
추천·자연어 검색에 필요한 데이터(`data/clean_games.csv`, `mechanics.csv`, `themes.csv`, `embeddings.npz`, `cf_factors.npz`, `gemini_embeddings.npz`, `game_profiles.json`, `profile_embeddings.npz`)도 저장소에 포함되어 있어 별도 준비 없이 바로 실행됩니다.

### 5.1 백엔드 실행
프로젝트 루트 또는 `backend` 디렉토리에서 Uvicorn 서버를 실행합니다:

```bash
# 옵션 1: 프로젝트 루트에서 바로 실행 (권장)
uv run uvicorn backend.main:app --reload --port 8000

# 옵션 2: backend 디렉토리로 이동 후 실행
cd backend
uv run uvicorn main:app --reload --port 8000
```
- **서버 주소**: `http://localhost:8000`
- **인터랙티브 API 문서 (Swagger UI)**: `http://localhost:8000/docs`
- 서버 기동·첫 검색 속도를 위해 `data/`에 4종 캐시(`startup_cache.pkl`, `tfidf_cache.pkl`, `charts_cache.pkl`, `series_cache.pkl`)를 자동 생성해 재사용합니다. 특히 `tfidf_cache.pkl`은 경량 변환기(`LiteTfidfVectorizer`)로 읽어 런타임에 `scikit-learn`을 import하지 않으며, 서버 시작 직후 백그라운드(`lifespan`)에서 자연어 검색 캐시와 Gemini 클라이언트를 선제 적재합니다.
- `http://localhost:8000/` 응답의 `signals`에서 현재 사용 중인 추천 신호를 확인할 수 있습니다.

### 5.2 자동 테스트
서버를 따로 켜지 않아도 실행됩니다. Pull Request 및 `main` 브랜치 push 시 GitHub Actions(`.github/workflows/test.yml`)에서도 자동으로 실행됩니다.
```bash
uv run python -m unittest discover -s tests -v
```

### 5.3 선택 기능 (Gemini 자연어 검색·추천 이유)
Gemini 자연어 검색("By description" 탭)과 결과 이유 문장은 **선택**입니다. 저장소 루트의 `.env`(git 제외)에 키를 넣고 `--env-file`로 실행합니다:
```bash
# .env
GEMINI_API_KEY=여기에_키
```
```bash
uv run --env-file .env uvicorn backend.main:app --reload --port 8000
```
- 키가 없어도 앱은 정상 동작하며, "By description" 탭이 숨겨지고 결과 이유는 공통 메커니즘 칩으로 대체됩니다. 키는 프론트엔드에 넣지 않습니다.
- 서버 환경 변수로 동작을 조절할 수 있습니다.

  | 환경 변수 | 기본값 | 설명 |
  | :--- | :--- | :--- |
  | `GEMINI_API_KEY` | 없음 | Gemini API 키. 없으면 자연어 검색·이유 문장이 꺼짐 |
  | `GEMINI_DAILY_CALL_LIMIT` | 2000 | 인스턴스당 하루 Gemini 호출 수 |
  | `NATURAL_WEB_SEARCH` | 켜짐 | `0`이면 자연어 검색의 웹 검색(Google Search 근거)을 끔 |
  | `WEB_SEARCH_DAILY_LIMIT` | 100 | 인스턴스당 하루 웹 검색 수 |
  | `ALLOWED_ORIGINS` | `localhost:5173` 두 주소 | CORS 허용 주소 (쉼표 구분) |

- 데이터 파일(`gemini_embeddings.npz`, `game_profiles.json`, `profile_embeddings.npz`) 재생성과 검색 품질 평가는 [natural_search.md](natural_search.md)를 참고하세요.

### 5.4 선택 기능 (e5 시맨틱 검색, 모델 재생성)
- 이전 방식의 시맨틱 검색 API(`/games/semantic-search`, 화면에서는 미사용)는 `sentence-transformers`(용량 큼)가 필요하므로 선택 설치입니다:
  ```bash
  uv sync --extra semantic
  uv run --extra semantic uvicorn backend.main:app --reload --port 8000
  ```
- 임베딩·협업 필터링 재생성과 성능 평가 방법은 [recommendation_pipeline.md](recommendation_pipeline.md)를 참고하세요.
- API 명세와 오류 응답은 [backend_api.md](backend_api.md)를 참고하세요.

---

## 6. 프론트엔드 환경 설정 (React + Vite)

추천 웹 화면 구성을 위한 Node.js 기반 프론트엔드 세팅입니다.

### 6.1 Node.js 설치 확인
```bash
node -v   # v20.19 이상 확인
npm -v
```

### 6.2 프론트엔드 실행
```bash
cd frontend
npm install
npm run dev       # 개발 서버
npm run lint      # oxlint 검사
npm run typecheck # TypeScript 타입 검사
npm run build     # 배포용 빌드 (frontend/dist)
```
- **로컬 웹 접속 주소**: `http://localhost:5173`
- 백엔드(`http://localhost:8000`)를 먼저 켜 두어야 검색·추천이 동작합니다.

### 6.3 백엔드 주소 지정 (선택)
기본값은 `http://localhost:8000`입니다. 배포된 백엔드를 쓰려면 `frontend/.env.example`을 참고해 `frontend/.env`에 지정합니다 (끝에 `/` 없이):
```bash
VITE_BASE_URL=https://<서비스주소>.run.app
```
- 예전 이름 `VITE_API_URL`도 인식하며, 둘 다 있으면 `VITE_BASE_URL`을 씁니다.
- `npm run dev`에서는 요청을 `/api`로 보내고 Vite 개발 서버가 배포된 백엔드로 대신 전달하므로, 배포 백엔드의 CORS 허용 목록에 `localhost`가 없어도 됩니다. 자세한 내용은 [frontend/README.md](../frontend/README.md)를 참고하세요.

> [!NOTE]
> 개발 서버는 5173 포트만 씁니다(`strictPort`). 이미 사용 중이면 다른 포트로 바꾸지 않고 오류를 내므로, 5173을 쓰는 프로그램을 끄고 다시 실행하세요. 로컬 백엔드의 CORS 기본 허용 주소도 5173입니다.

---

## 7. 자주 묻는 질문 및 트러블슈팅 (FAQ)

### Q. 팀원과 동일한 패키지 버전을 유지하려면 어떻게 하나요?
**해결법**:
`uv add`로 패키지를 설치하면 `uv.lock` 파일에 정확한 의존성 버전이 기록됩니다. `uv.lock`을 Git에 커밋하고, 다른 팀원은 프로젝트 클론 후 아래 명령어를 실행하면 완벽하게 동일한 환경이 구성됩니다:
```bash
uv sync
```

### Q. Windows PowerShell에서 가상환경 활성화 시 스크립트 실행 오류가 발생해요.
**해결법**:
가상환경 활성화(`Activate.ps1`) 대신 **`uv run <명령어>`** (예: `uv run python script.py`, `uv run uvicorn main:app --reload`) 방식을 사용하면 가상환경 활성화 없이도 격리된 환경에서 안전하게 실행됩니다.

---

## 8. 유용한 참고 링크

- [uv 공식 문서](https://docs.astral.sh/uv/)
- [Pandas 공식 가이드](https://pandas.pydata.org/docs/getting_started/index.html)
- [Scikit-learn 공식 문서](https://scikit-learn.org/stable/)
- [FastAPI 공식 튜토리얼](https://fastapi.tiangolo.com/tutorial/)
- [마크다운(Markdown) 문법 정리 가이드](https://gist.github.com/ihoneymon/652be052a0727ad59601)