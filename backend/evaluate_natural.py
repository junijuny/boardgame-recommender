"""자연어 검색 품질 평가: 질의 세트에 대한 hit@5, precision@5, recall@N 등을 계산한다.

실행: uv run --env-file .env python -m backend.evaluate_natural --label <name> [--fresh-intents]
"""

import argparse
import dataclasses
import json
import os
import time
from pathlib import Path

import numpy as np

try:
    from backend import gemini, natural_search, series
    from backend import recommend_engine as eng
except ImportError:  # Docker image runs from backend/
    import gemini
    import natural_search
    import recommend_engine as eng
    import series

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
QUERY_FILE = DATA_DIR / "natural_eval_queries.json"
CACHE_FILE = DATA_DIR / "natural_eval_cache.json"
RESULTS_DIR = DATA_DIR / "natural_eval_results"
K = 5
QUERY_RETRY_ATTEMPTS = 3
QUERY_RETRY_DELAY_SECONDS = 2.0


def hit_at_k(ids: list[int], good: set[int], k: int) -> bool:
    return any(i in good for i in ids[:k])


def precision_at_k(ids: list[int], good: set[int], k: int) -> float:
    return sum(i in good for i in ids[:k]) / k


def has_series_duplicate(ids: list[int]) -> bool:
    position = {int(b): i for i, b in enumerate(eng.df["BGGId"])}
    keys = [series.KEYS[position[int(i)]] for i in ids]
    return len(set(keys)) < len(keys)


def unreachable(entry: dict) -> list[int]:
    """good 중 이 항목의 인원·시간 조건에서 검색 후보 풀에 들어가지 못하는 게임."""
    df = eng.df
    pool = eng._condition_mask(entry["players"], entry["max_time"], natural_search.MIN_RATING)
    pool = pool.to_numpy() & (df["NumUserRatings"].to_numpy() >= natural_search.MIN_REVIEWS)
    index = natural_search._index
    if index is not None:
        pool &= index.present
    reachable = set(df["BGGId"].to_numpy()[pool].tolist())
    return [g for g in entry["good"] if g not in reachable]


def _mean(values: list[float], digits: int = 4) -> float | None:
    return round(float(np.mean(values)), digits) if values else None


def _percentile(values: list[float], q: float, digits: int = 1) -> float | None:
    return round(float(np.percentile(values, q)), digits) if values else None


_TOKEN_KEYS = ("calls", "prompt_tokens", "cached_tokens", "candidates_tokens", "thoughts_tokens")


def _usage_snapshot() -> dict[str, int] | None:
    client = gemini.get_client()
    if client is None:
        return None
    if hasattr(client, "usage_snapshot"):
        snap = client.usage_snapshot()
    elif isinstance(getattr(client, "usage", None), dict):
        snap = dict(client.usage)
    else:
        return None
    return {k: int(snap.get(k, 0)) for k in _TOKEN_KEYS}


def _usage_delta(before: dict[str, int] | None, after: dict[str, int] | None) -> dict[str, int] | None:
    if before is None or after is None:
        return None
    return {k: max(0, after[k] - before[k]) for k in _TOKEN_KEYS}


def _summarize_latency(rows: list[dict]) -> dict | None:
    timings = [r["timings_ms"] for r in rows if isinstance(r.get("timings_ms"), dict)]
    totals = [float(t["total_ms"]) for t in timings if "total_ms" in t]
    if not totals:
        return None
    out: dict[str, float | None] = {
        "mean": _mean(totals, 1),
        "p50": _percentile(totals, 50, 1),
        "p95": _percentile(totals, 95, 1),
    }
    for stage in ("extract_ms", "embed_ms", "rerank_ms"):
        vals = [float(t[stage]) for t in timings if stage in t]
        if vals:
            out[stage.removesuffix("_ms") + "_mean"] = _mean(vals, 1)
    return out


def _summarize_tokens(rows: list[dict]) -> dict | None:
    toks = [r["tokens"] for r in rows if isinstance(r.get("tokens"), dict)]
    if not toks:
        return None
    return {
        "calls_total": sum(int(t.get("calls", 0)) for t in toks),
        "prompt_mean": _mean([float(t.get("prompt_tokens", 0)) for t in toks], 1),
        "cached_mean": _mean([float(t.get("cached_tokens", 0)) for t in toks], 1),
        "candidates_mean": _mean([float(t.get("candidates_tokens", 0)) for t in toks], 1),
        "thoughts_mean": _mean([float(t.get("thoughts_tokens", 0)) for t in toks], 1),
        "thoughts_total": sum(int(t.get("thoughts_tokens", 0)) for t in toks),
    }


def _summarize(rows: list[dict]) -> dict:
    scored = [r for r in rows if r["hit_at_5"] is not None]
    weak = [r["weak_match"] for r in rows if r["weak_match"] is not None]
    out = {
        "queries": len(rows),
        "hit_at_5": _mean([float(r["hit_at_5"]) for r in scored]),
        "precision_at_5": _mean([r["precision_at_5"] for r in scored]),
        "recall_at_n": _mean([r["recall_at_n"] for r in scored]),
        "series_duplicate_rate": _mean([float(r["series_duplicate"]) for r in rows]),
        "bad_in_top5_rate": _mean([float(r["bad_in_top5"]) for r in rows]),
        "weak_match_rate": _mean([float(w) for w in weak]) if weak else None,
    }
    latency = _summarize_latency(rows)
    if latency is not None:
        out["latency_ms"] = latency
    tokens = _summarize_tokens(rows)
    if tokens is not None:
        out["tokens"] = tokens
    return out


def _search_with_retry(
    search,
    entry: dict,
    attempts: int = QUERY_RETRY_ATTEMPTS,
    retry_delay: float = QUERY_RETRY_DELAY_SECONDS,
):
    """일시적 GeminiError(504 등)만 백오프 재시도한다. 예산 소진(BudgetExceeded)은 즉시 중단."""
    total = max(1, attempts)
    for attempt in range(1, total + 1):
        try:
            # 근거 검색 결과는 평가에 쓸 수 없다: 웹 검색은 항상 끈다
            return search(entry["query"], entry["players"], entry["max_time"], top_n=K, allow_web=False)
        except gemini.BudgetExceeded:
            raise
        except gemini.GeminiError as exc:
            if attempt >= total:
                raise
            wait = retry_delay * (2 ** (attempt - 1))
            print(f"Warning: retrying '{entry['query']}' ({attempt}/{total}) in {wait:.1f}s: {exc}")
            if wait > 0:
                time.sleep(wait)


def run(
    entries: list[dict],
    label: str,
    search=natural_search.natural_search,
    recall_n: int | None = None,
    on_step=None,
    retries: int = QUERY_RETRY_ATTEMPTS,
    retry_delay: float = QUERY_RETRY_DELAY_SECONDS,
    verbose: bool = False,
) -> dict:
    limit = natural_search.SHORTLIST_SIZE if recall_n is None else recall_n
    per_query = []
    total_n = len(entries)
    for idx, entry in enumerate(entries, start=1):
        good, bad = set(entry["good"]), set(entry["bad"])
        before = _usage_snapshot()
        t0 = time.perf_counter()
        found = _search_with_retry(search, entry, attempts=retries, retry_delay=retry_delay)
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        after = _usage_snapshot()
        timings = dict(found.timings_ms) if getattr(found, "timings_ms", None) else {"total_ms": wall_ms}
        rows = found.games
        top = [int(r["BGGId"]) for r in rows][:K]
        # 재현율은 재정렬 전 후보 묶음(상위 recall_n)에서 계산한다
        ids = [int(i) for i in found.shortlist_ids][:limit]
        scored = bool(good)
        item = {
            "query": entry["query"],
            "type": entry["type"],
            "ids": top,
            "names": [r["Name"] for r in rows[:K]],
            "hit_at_5": hit_at_k(top, good, K) if scored else None,
            "precision_at_5": precision_at_k(top, good, K) if scored else None,
            "recall_at_n": len(good & set(ids)) / len(good) if scored else None,
            "series_duplicate": has_series_duplicate(top),
            "bad_in_top5": any(i in bad for i in top),
            "weak_match": bool(found.weak_match),
            "expect_weak_match": entry["expect_weak_match"],
            "timings_ms": timings,
        }
        token_delta = _usage_delta(before, after)
        if token_delta is not None:
            item["tokens"] = token_delta
        per_query.append(item)
        if verbose:
            extr = timings.get("extract_ms", 0.0) / 1000.0
            rrnk = timings.get("rerank_ms", 0.0) / 1000.0
            tot = timings.get("total_ms", wall_ms) / 1000.0
            thk = token_delta["thoughts_tokens"] if token_delta is not None else 0
            print(
                f"[{idx:>2}/{total_n}] {entry['type']:<9} {tot:>5.1f}s "
                f"(extr {extr:>4.1f}s, rrnk {rrnk:>4.1f}s, thk {thk:>4}) {entry['query'][:32]}",
                flush=True,
            )
        if on_step is not None:
            on_step()
    summary = _summarize(per_query)
    summary["by_type"] = {
        t: _summarize([r for r in per_query if r["type"] == t])
        for t in sorted({r["type"] for r in per_query})
    }
    return {"label": label, "summary": summary, "per_query": per_query}


class DiskCache:
    """평가 중 만든 의도·질의 벡터를 파일에 저장해 재실행 시 Gemini 호출을 줄인다."""

    def __init__(self, path: Path):
        self.path = path

    def load(self, fresh_intents: bool = False) -> None:
        if not self.path.exists():
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        fields = {f.name for f in dataclasses.fields(gemini.QueryIntent)}
        if not fresh_intents:
            for key, raw in data.get("intents", {}).items():
                kwargs = {k: tuple(v) if isinstance(v, list) else v for k, v in raw.items() if k in fields}
                natural_search._intent_cache.put(key, gemini.QueryIntent(**kwargs))
        for text, vec in data.get("vectors", {}).items():
            natural_search._vector_cache.put(text, np.asarray(vec, dtype=np.float32))

    def save(self) -> None:
        data = {
            "intents": {k: dataclasses.asdict(v) for k, v in natural_search._intent_cache._data.items()},
            "vectors": {k: v.tolist() for k, v in natural_search._vector_cache._data.items()},
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)


def _fmt(value) -> str:
    return "  -  " if value is None else f"{value:.2f}"


def _fmt_num(value, width: int = 6) -> str:
    return "-".rjust(width) if value is None else f"{value:{width}.0f}"


def print_table(result: dict) -> None:
    print(f"== {result['label']} ==")
    print(f"{'type':<11}{'n':>3}  hit@5  prec@5  recall  dup   bad   weak")
    groups = {"ALL": result["summary"], **result["summary"]["by_type"]}
    for name, s in groups.items():
        print(
            f"{name:<11}{s['queries']:>3}  {_fmt(s['hit_at_5'])}  {_fmt(s['precision_at_5'])}   "
            f"{_fmt(s['recall_at_n'])}   {_fmt(s['series_duplicate_rate'])}  "
            f"{_fmt(s['bad_in_top5_rate'])}  {_fmt(s['weak_match_rate'])}"
        )
    if "latency_ms" in result["summary"]:
        print("\nLatency (ms):")
        print(f"{'type':<11}{'mean':>6} {'p50':>6} {'p95':>6} {'extr':>6} {'emb':>6} {'rrnk':>6}")
        for name, s in groups.items():
            lat = s.get("latency_ms") or {}
            print(
                f"{name:<11}{_fmt_num(lat.get('mean'))} {_fmt_num(lat.get('p50'))} {_fmt_num(lat.get('p95'))} "
                f"{_fmt_num(lat.get('extract_mean'))} {_fmt_num(lat.get('embed_mean'))} {_fmt_num(lat.get('rerank_mean'))}"
            )
    if "tokens" in result["summary"]:
        tok = result["summary"]["tokens"]
        print(
            "\nTokens (ALL mean/query): "
            f"prompt={tok['prompt_mean']}, cached={tok['cached_mean']}, "
            f"output={tok['candidates_mean']}, thoughts={tok['thoughts_mean']} "
            f"(thoughts_total={tok['thoughts_total']}, calls={tok['calls_total']})"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True)
    parser.add_argument("--fresh-intents", action="store_true", help="저장된 의도를 무시(프롬프트 변경 후)")
    parser.add_argument("--no-cache", action="store_true", help="디스크 캐시를 읽지 않고 실호출 지연 시간 측정")
    args = parser.parse_args()

    entries = json.loads(QUERY_FILE.read_text(encoding="utf-8"))
    cache = DiskCache(CACHE_FILE)
    if not args.no_cache:
        cache.load(fresh_intents=args.fresh_intents)
    try:
        result = run(entries, args.label, on_step=None if args.no_cache else cache.save, verbose=True)
    finally:
        if not args.no_cache:
            cache.save()
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out = RESULTS_DIR / f"{args.label}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print_table(result)
    print(f"saved {out}")


if __name__ == "__main__":
    main()
