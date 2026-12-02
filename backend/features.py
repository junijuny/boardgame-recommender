"""
backend/features.py
추천에 사용하는 게임 특징(feature) 행렬을 만들고 불러오는 모듈

- 메커니즘 / 테마: data/mechanics.csv, data/themes.csv 의 0/1 표를 IDF 가중치로 변환
  (흔한 메커니즘인 'Dice Rolling'보다 드문 'Worker Placement'가 더 큰 의미를 갖게 함)
- 카테고리: games.csv 의 Cat:* 컬럼 + 난이도(GameWeight)
- 설명글 TF-IDF: 기존 방식 (임베딩이 없을 때의 대체 수단)
- 문장 임베딩(선택): backend/build_embeddings.py 로 미리 만든 data/embeddings.npz
- 협업 필터링(선택): backend/build_cf.py 로 미리 만든 data/cf_factors.npz
- 시작 캐시: 게임 표 + 메커니즘/테마 행렬을 미리 만들어 둔 data/startup_cache.pkl
  (CSV를 매번 읽고 가공하지 않아 서버 시작(콜드스타트)이 빨라짐. Docker 이미지 빌드 때 생성)

모든 행렬의 행 순서는 load_games()가 돌려주는 DataFrame의 행 순서와 같다.
"""

import ast
import math
import os
import pickle
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import sparse

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

CLEAN_GAMES_PATH = DATA_DIR / "clean_games.csv"
RAW_GAMES_PATH = DATA_DIR / "games.csv"
MECHANICS_PATH = DATA_DIR / "mechanics.csv"
THEMES_PATH = DATA_DIR / "themes.csv"
USER_RATINGS_PATH = DATA_DIR / "user_ratings.csv"

TFIDF_CACHE_PATH = DATA_DIR / "tfidf_cache.pkl"
STARTUP_CACHE_PATH = DATA_DIR / "startup_cache.pkl"
CHARTS_CACHE_PATH = DATA_DIR / "charts_cache.pkl"
SERIES_CACHE_PATH = DATA_DIR / "series_cache.pkl"
EMBEDDINGS_PATH = DATA_DIR / "embeddings.npz"
GEMINI_EMBEDDINGS_PATH = DATA_DIR / "gemini_embeddings.npz"
PROFILE_EMBEDDINGS_PATH = DATA_DIR / "profile_embeddings.npz"
CF_PATH = DATA_DIR / "cf_factors.npz"

CATEGORY_COLUMNS = [
    "Cat:Thematic", "Cat:Strategy", "Cat:War", "Cat:Family",
    "Cat:CGS", "Cat:Abstract", "Cat:Party", "Cat:Childrens",
]

# 협업 필터링 학습에서 빼 두고 평가(evaluate.py)에만 쓰는 사용자 비율 (1/10)
EVAL_USER_MODULO = 10


def _parse_good_players(value) -> tuple[int, ...]:
    """"['2', '3']" 형태의 문자열을 (2, 3)으로. 없거나 깨진 값은 빈 튜플"""
    try:
        return tuple(int(v) for v in ast.literal_eval(value))
    except (ValueError, SyntaxError, TypeError):
        return ()


def load_games() -> pd.DataFrame:
    """정제 데이터(clean_games.csv)에 원본(games.csv)의 Family·카테고리 컬럼을 붙여 반환"""
    df = pd.read_csv(CLEAN_GAMES_PATH)
    df["Description"] = df["Description"].fillna("")
    # 이미지 주소가 없는 게임(15개)이 NaN이면 JSON 변환 실패로 500 오류가 나므로 빈 문자열로 채움
    df["ImagePath"] = df["ImagePath"].fillna("")

    raw = pd.read_csv(
        RAW_GAMES_PATH, usecols=["BGGId", "Family", "ComAgeRec", "LanguageEase", "GoodPlayers", *CATEGORY_COLUMNS],
    )
    df = df.merge(raw, on="BGGId", how="left")
    df["Family"] = df["Family"].fillna("")
    df[CATEGORY_COLUMNS] = df[CATEGORY_COLUMNS].fillna(0).astype(np.float32)
    # 추천 연령(없으면 0 = 모름), 언어 의존도(없으면 NaN), 추천 인원 수 목록(없거나 깨지면 빈 튜플)
    df["ComAgeRec"] = pd.to_numeric(df["ComAgeRec"], errors="coerce").fillna(0.0).astype(float)
    df["LanguageEase"] = pd.to_numeric(df["LanguageEase"], errors="coerce").astype(float)
    df["GoodPlayers"] = df["GoodPlayers"].map(_parse_good_players)
    return df.reset_index(drop=True)


def is_eval_user(usernames: pd.Series) -> np.ndarray:
    """사용자 이름으로 평가용 사용자 여부를 결정 (실행할 때마다 같은 결과)"""
    hashes = pd.util.hash_pandas_object(usernames.astype("string"), index=False)
    return (hashes.to_numpy() % EVAL_USER_MODULO) == 0


@dataclass
class BinaryFeatures:
    """0/1 특징(메커니즘·테마)과 IDF 가중치를 적용해 정규화한 행렬"""
    names: np.ndarray            # 특징 이름 (열 순서)
    binary: sparse.csr_matrix    # 게임 x 특징, 0/1
    weighted: sparse.csr_matrix  # IDF 가중 + L2 정규화 (행끼리 내적 = 코사인 유사도)
    idf: np.ndarray              # 특징별 IDF (추천 이유를 드문 특징 순으로 보여줄 때 사용)

    def shared(self, target_idx: int, other_idx: int, limit: int = 3) -> list[str]:
        """두 게임이 공통으로 가진 특징 이름을 드문 것부터 반환"""
        common = self.binary[target_idx].multiply(self.binary[other_idx]).indices
        if len(common) == 0:
            return []
        order = np.argsort(-self.idf[common])
        return [str(self.names[common[i]]) for i in order[:limit]]


def load_binary_features(path: Path, bgg_ids: pd.Series) -> BinaryFeatures:
    table = pd.read_csv(path).set_index("BGGId").reindex(bgg_ids, fill_value=0)
    binary = sparse.csr_matrix((table.to_numpy() > 0).astype(np.float32))
    # TfidfTransformer(norm="l2", smooth_idf=True)와 동일한 계산을 sklearn import 없이 수행
    n_samples = binary.shape[0]
    doc_freq = np.asarray(binary.sum(axis=0)).ravel()
    idf = np.log((1.0 + n_samples) / (1.0 + doc_freq)) + 1.0
    weighted = (binary @ sparse.diags(idf)).tocsr()
    row_norms = np.sqrt(weighted.multiply(weighted).sum(axis=1)).A1
    inv_norms = np.divide(1.0, row_norms, out=np.zeros_like(row_norms), where=row_norms > 0)
    weighted = (sparse.diags(inv_norms) @ weighted).tocsr().astype(np.float32)
    return BinaryFeatures(
        names=table.columns.to_numpy(),
        binary=binary,
        weighted=weighted,
        idf=idf,
    )


def build_category_matrix(df: pd.DataFrame) -> np.ndarray:
    """Cat:* 0/1 값을 L2 정규화 (카테고리가 없는 게임은 0 벡터)"""
    arr = df[CATEGORY_COLUMNS].to_numpy(dtype=np.float32)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    return np.divide(arr, norms, out=np.zeros_like(arr), where=norms > 0)


_TFIDF_TOKEN_RE = re.compile(r"(?u)\b\w\w+\b")


@dataclass
class LiteTfidfVectorizer:
    """scikit-learn import 없이 쿼리를 TF-IDF 희소 벡터로 변환 (TfidfVectorizer.transform 호환)."""

    vocabulary_: dict[str, int]
    idf_: np.ndarray

    def transform(self, raw_documents) -> sparse.csr_matrix:
        rows: list[int] = []
        cols: list[int] = []
        vals: list[float] = []
        n_features = len(self.idf_)
        for row_idx, doc in enumerate(raw_documents):
            counts: dict[int, int] = {}
            for tok in _TFIDF_TOKEN_RE.findall(str(doc).lower()):
                col = self.vocabulary_.get(tok)
                if col is not None:
                    counts[col] = counts.get(col, 0) + 1
            if not counts:
                continue
            norm_sq = 0.0
            weighted: list[tuple[int, float]] = []
            for col, tf in counts.items():
                w = float(tf) * float(self.idf_[col])
                weighted.append((col, w))
                norm_sq += w * w
            inv_norm = 1.0 / math.sqrt(norm_sq) if norm_sq > 0 else 0.0
            for col, w in weighted:
                rows.append(row_idx)
                cols.append(col)
                vals.append(w * inv_norm)
        return sparse.csr_matrix(
            (np.asarray(vals, dtype=np.float32), (rows, cols)),
            shape=(len(raw_documents), n_features),
        )


def _atomic_pickle_dump(data, path: Path) -> None:
    """임시 파일에 먼저 쓴 뒤 교체해 깨진 캐시가 남지 않게 저장한다."""
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp_path, "wb") as f:
            pickle.dump(data, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def load_or_compute_tfidf(df: pd.DataFrame, cache_path: Path = TFIDF_CACHE_PATH):
    """설명글 TF-IDF 행렬 (디스크 캐시가 최신이면 scikit-learn import 없이 즉시 로드)"""
    if cache_path.exists():
        try:
            source_mtime = CLEAN_GAMES_PATH.stat().st_mtime if CLEAN_GAMES_PATH.exists() else 0.0
            if cache_path.stat().st_mtime >= source_mtime:
                with open(cache_path, "rb") as f:
                    cached = pickle.load(f)
                matrix = cached["tfidf_matrix"]
                if matrix.shape[0] == len(df):
                    return (
                        LiteTfidfVectorizer(vocabulary_=cached["vocabulary"], idf_=cached["idf"]),
                        matrix,
                    )
        except Exception:
            pass

    from sklearn.feature_extraction.text import TfidfVectorizer

    vectorizer = TfidfVectorizer(stop_words="english", max_features=3000)
    matrix = vectorizer.fit_transform(df["Description"]).astype(np.float32)
    vocab = dict(vectorizer.vocabulary_)
    idf = np.asarray(vectorizer.idf_, dtype=np.float32)
    _atomic_pickle_dump({"vocabulary": vocab, "idf": idf, "tfidf_matrix": matrix}, cache_path)
    return LiteTfidfVectorizer(vocabulary_=vocab, idf_=idf), matrix


# 시작 캐시를 만들 때 쓰는 원본 파일 (이 중 하나라도 캐시보다 새로우면 캐시를 다시 만든다)
# 이 파일(features.py)도 포함: load_games() 등 캐시 내용을 만드는 코드만 바뀌어도 (git pull 등) 다시 만들게
STARTUP_SOURCES = (CLEAN_GAMES_PATH, RAW_GAMES_PATH, MECHANICS_PATH, THEMES_PATH, Path(__file__))


def load_startup_data(cache_path: Path = STARTUP_CACHE_PATH):
    """서버 시작 때 쓰는 (게임 표, 메커니즘, 테마)를 돌려준다.

    CSV 4개를 읽고 가공하는 데 약 0.9초가 걸려서(로컬 기준), 결과를 pickle 파일로 저장해 두고
    다음부터는 그 파일만 읽는다(약 0.03초). 캐시가 원본 CSV나 이 코드보다 오래됐거나 깨졌으면 새로 만든다.
    Docker 슬림 이미지처럼 원본 CSV가 없는 환경에서는 미리 만든 캐시를 그대로 사용한다.
    pickle 은 열기만 해도 안의 코드가 실행될 수 있으므로, 이 함수가 만든 캐시 파일만 이 경로에 두어야 한다.
    """
    if cache_path.exists():
        try:
            existing_sources = [p for p in STARTUP_SOURCES if p.exists()]
            newest_source = max((p.stat().st_mtime for p in existing_sources), default=0.0)
            if cache_path.stat().st_mtime >= newest_source:
                with open(cache_path, "rb") as f:
                    cached = pickle.load(f)
                return cached["df"], BinaryFeatures(**cached["mechanics"]), BinaryFeatures(**cached["themes"])
        except Exception:
            pass  # 캐시가 깨졌거나 pandas 버전이 달라 못 읽으면 CSV에서 다시 만든다

    df = load_games()
    mechanics = load_binary_features(MECHANICS_PATH, df["BGGId"])
    themes = load_binary_features(THEMES_PATH, df["BGGId"])
    # 클래스 대신 값(dict)만 저장 (features / backend.features 어느 이름으로 불러와도 읽히게)
    _atomic_pickle_dump({"df": df, "mechanics": vars(mechanics), "themes": vars(themes)}, cache_path)
    return df, mechanics, themes


@dataclass
class Embeddings:
    vectors: np.ndarray   # 게임 x 차원, L2 정규화 (없는 게임은 0 벡터)
    baseline: float       # 임의의 두 게임 사이 평균 유사도 (이 값 이하는 0으로 봄)
    model_name: str
    present: np.ndarray   # 게임별 임베딩 존재 여부

    def rescale(self, raw: np.ndarray) -> np.ndarray:
        """임베딩 코사인은 대부분 0.7~0.9 에 몰려 있으므로 baseline~1 구간을 0~1로 펼침"""
        return np.clip((raw - self.baseline) / (1.0 - self.baseline), 0.0, 1.0)


def load_embeddings(bgg_ids: pd.Series, path: Path = EMBEDDINGS_PATH) -> Embeddings | None:
    if not path.exists():
        return None
    bgg_arr = bgg_ids.to_numpy()
    with np.load(path, allow_pickle=False) as data:
        ids = data["ids"]
        raw_vectors = data["vectors"]
        baseline = float(data["baseline"])
        model_name = str(data["model_name"])
    if np.array_equal(ids, bgg_arr):
        vectors = raw_vectors if raw_vectors.dtype == np.float32 else raw_vectors.astype(np.float32)
        present = np.ones(len(bgg_arr), dtype=bool)
    else:
        position = pd.Series(np.arange(len(ids)), index=ids)
        rows = position.reindex(bgg_arr)
        present = rows.notna().to_numpy()
        vectors = np.zeros((len(bgg_arr), raw_vectors.shape[1]), dtype=np.float32)
        vectors[present] = raw_vectors[rows[present].astype(int).to_numpy()]
    return Embeddings(
        vectors=vectors,
        baseline=baseline,
        model_name=model_name,
        present=present,
    )


@dataclass
class CollaborativeFactors:
    factors: np.ndarray     # 게임 x 잠재요인, L2 정규화 (평점 데이터가 없는 게임은 0 벡터)
    confidence: np.ndarray  # 평점 수에 따른 신뢰도 0~1 (평점이 적으면 CF 유사도를 덜 믿음)


# 평점이 이 개수 이상이면 CF 유사도를 온전히 신뢰
CF_FULL_CONFIDENCE_RATINGS = 200


def load_cf(bgg_ids: pd.Series, path: Path = CF_PATH) -> CollaborativeFactors | None:
    if not path.exists():
        return None
    bgg_arr = bgg_ids.to_numpy()
    with np.load(path, allow_pickle=False) as data:
        ids = data["ids"]
        raw_factors = data["factors"]
        raw_counts = data["counts"]
    if np.array_equal(ids, bgg_arr):
        factors = raw_factors if raw_factors.dtype == np.float32 else raw_factors.astype(np.float32)
        counts = raw_counts.astype(np.float32, copy=False)
    else:
        position = pd.Series(np.arange(len(ids)), index=ids)
        rows = position.reindex(bgg_arr)
        present = rows.notna().to_numpy()
        picked = rows[present].astype(int).to_numpy()
        factors = np.zeros((len(bgg_arr), raw_factors.shape[1]), dtype=np.float32)
        factors[present] = raw_factors[picked]
        counts = np.zeros(len(bgg_arr), dtype=np.float32)
        counts[present] = raw_counts[picked]
    confidence = np.clip(counts / CF_FULL_CONFIDENCE_RATINGS, 0.0, 1.0)
    return CollaborativeFactors(factors=factors, confidence=confidence)
