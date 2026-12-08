// ---------------------------------------------------------------------
// DescriptionSearch: "By description" 탭. 원하는 게임을 말로 설명하고, 인원과 플레이 시간을
// 고르면 설명에 맞는 보드게임 5개를 보여준다. (한국어로 써도 된다)
// 왼쪽(휴대폰에서는 위)은 조건 입력, 오른쪽(아래)은 결과. "Refresh"는 본 게임을 빼고 다음 5개.
//
// 받는 정보(props)
//   onShowDetail : 결과를 눌렀을 때 상세 팝업을 열어 달라고 부탁하는 함수 (팝업은 화면이 하나만 둔다)
// ---------------------------------------------------------------------
import clsx from "clsx";
import { useState } from "react";
import { RefreshCw, RotateCcw, Search, X } from "lucide-react";
import { ResultList, ResultSkeleton } from "./ResultList";
import { PlayerPicker, TimeSlotPicker } from "./ChoicePickers";
import { ErrorNotice, LoadingNotice, ServerWakeNotice } from "./LoadingParts";
import { NoMatchNotice } from "./SearchNotice";
import WebResultBox from "./WebResultBox";
import { errorResponse, isTimeoutError } from "../api";
import { DEFAULT_TIME_SLOT, PLAYER_OPTIONS } from "../filters";
import { formatHourRange } from "../format";
import { useExplanations, useIsSlow, useNaturalSearch, useServerInfo } from "../queries";
import { choiceColor, focusRing, noticeBox, primaryButton, resultCard, resultEmpty, resultHeader, resultNotices } from "../styles";
import type {
  GameSummary,
  GameSwitchOptions,
  NaturalSearchFilters,
  NaturalSearchRequest,
  PopularityMode,
  TimeRange,
} from "../types";

interface DescriptionSearchProps {
  onShowDetail: (bggId: number) => void;
  onSwitchToGame?: (game: GameSummary, options: GameSwitchOptions) => void;
}

export default function DescriptionSearch({ onShowDetail, onSwitchToGame }: DescriptionSearchProps) {
  const [query, setQuery] = useState("");
  const [players, setPlayers] = useState(4);
  // 플레이 시간 범위 (분)
  const [time, setTime] = useState<TimeRange>(DEFAULT_TIME_SLOT);
  // 인기도 범위: 전체(1k+) / 대표작(5k+) / 숨은 명작(300~5k & 평점 6.2+)
  const [popularityMode, setPopularityMode] = useState<PopularityMode>("all");
  // 마지막 전체 검색(rerank 포함)에 썼던 인기도 모드: 토글을 원래 모드로 되돌릴 때 캐시된 재순위 결과를 복원한다
  const [initialPopularityMode, setInitialPopularityMode] = useState<PopularityMode>("all");
  // 사용자가 조건 칩에서 편집한 필터 오버라이드 (null이면 AI 추출 필터 그대로)
  const [filterOverrides, setFilterOverrides] = useState<NaturalSearchFilters | null>(null);
  // 404 등 재검색 실패 시에도 칩을 유지해 사용자가 조건을 완화·초기화할 수 있게 보관
  const [lastFilters, setLastFilters] = useState<NaturalSearchFilters | null>(null);
  // 칩·토글 즉시 재정렬 시 이전 interpretation 문장을 유지
  const [lastInterpretation, setLastInterpretation] = useState<string | null>(null);
  // 지금 조건으로 지금까지 보여 준 게임 ID ("Refresh"를 누를 때 이 게임들은 빼고 받는다)
  const [shownIds, setShownIds] = useState<number[]>([]);

  const search = useNaturalSearch();
  const loading = search.isPending;
  const serverInfo = useServerInfo();
  const serverWaking = serverInfo.isPending;
  // 자연어 검색은 최대 11초 예산으로 동작하므로, 3초 뒤에는 분석 중 안내를,
  // 7초가 지나면 마무리 중임을 알리고 11초를 넘기면 즉시 중단해 재시도·빠른 검색을 안내한다.
  const slow = useIsSlow(loading, 3000);
  const verySlow = useIsSlow(loading, 7000);
  // 한 문장 추천 이유: 서버가 켜 둔 경우에만, 검색이 성공한 뒤에 요청한다.
  const explanationsOn = serverInfo.data?.explanations === true;
  const results = search.data?.games;
  const explanations = useExplanations(
    explanationsOn && results && results.length > 0 && search.variables
      ? { mode: "query", basis: search.variables.query, game_ids: results.map((g) => g.BGGId),
          weak_match: search.data?.weak_match,
          from_web: search.data?.web != null }
      : null,
  );

  // 조건을 바꾸면 이전 결과는 지운다 (지금 조건과 안 맞으므로)
  function clearResults() {
    search.reset();
    setShownIds([]);
    setFilterOverrides(null);
    setLastFilters(null);
    setLastInterpretation(null);
  }

  // 검색 요청 보내기. exclude: 결과에서 뺄 게임 ID
  function requestSearch(exclude: number[], request?: NaturalSearchRequest) {
    const body: NaturalSearchRequest = request ?? {
      query: query.trim(),
      players,
      min_time: time.min,
      max_time: time.max,
      exclude_ids: exclude,
      popularity_mode: popularityMode,
      filter_overrides: filterOverrides,
      skip_rerank: false,
    };
    if (!body.query || loading) return;
    search.mutate(body, {
      onSuccess: (data) => {
        if (data.redirect_to_game && data.suggested_game && onSwitchToGame) {
          search.reset();
          setShownIds([]);
          setFilterOverrides(null);
          setLastFilters(null);
          setLastInterpretation(null);
          onSwitchToGame(data.suggested_game, {
            players: body.players,
            minTime: body.min_time ?? DEFAULT_TIME_SLOT.min,
            maxTime: body.max_time,
            autoSearch: true,
          });
          return;
        }
        if (data.interpretation) {
          setLastInterpretation(data.interpretation);
        }
        if (data.filters) {
          setLastFilters(data.filters);
        }
        setShownIds([...exclude, ...data.games.map((g) => g.BGGId)]);
      },
    });
  }

  // "Get recommendations": 처음부터 다시 (편집한 칩 초기화 후 전체 파이프라인 실행)
  function handleSearch() {
    setFilterOverrides(null);
    setLastInterpretation(null);
    setInitialPopularityMode(popularityMode);
    requestSearch([], {
      query: query.trim(),
      players,
      min_time: time.min,
      max_time: time.max,
      exclude_ids: [],
      popularity_mode: popularityMode,
      filter_overrides: null,
      skip_rerank: false,
    });
  }

  // 인기도 토글 변경: 이미 결과가 있으면 즉시 재정렬(~50ms).
  // 원래 검색했던 인기도 모드로 돌아오고 칩 편집도 없으면 skip_rerank=false로 캐시된 재순위 결과를 그대로 복원한다.
  function handlePopularityChange(nextMode: PopularityMode) {
    setPopularityMode(nextMode);
    if ((search.isSuccess || search.isError) && query.trim()) {
      const restoredOriginal = nextMode === initialPopularityMode && filterOverrides === null;
      requestSearch([], {
        query: query.trim(),
        players,
        min_time: time.min,
        max_time: time.max,
        exclude_ids: [],
        popularity_mode: nextMode,
        filter_overrides: filterOverrides,
        skip_rerank: !restoredOriginal,
      });
    }
  }

  // 조건 칩 편집: 칩을 뺄 때는 즉시 재정렬(~50ms), Reset(null) 시 원래 모드로 복귀하면 캐시된 재순위 결과를 복원한다.
  function handleUpdateFilters(nextFilters: NaturalSearchFilters | null) {
    setFilterOverrides(nextFilters);
    if (!query.trim()) return;
    const restoredOriginal = nextFilters === null && popularityMode === initialPopularityMode;
    requestSearch([], {
      query: query.trim(),
      players,
      min_time: time.min,
      max_time: time.max,
      exclude_ids: [],
      popularity_mode: popularityMode,
      filter_overrides: nextFilters,
      skip_rerank: !restoredOriginal,
    });
  }

  // "Refresh": 지금까지 본 게임을 빼고 다음 5개 (현재 활성 칩·인기도 모드 유지)
  function handleRefresh() {
    const last = search.variables;
    requestSearch(shownIds, {
      query: last?.query ?? query.trim(),
      players: last?.players ?? players,
      min_time: last?.min_time ?? time.min,
      max_time: last ? last.max_time : time.max,
      exclude_ids: shownIds,
      popularity_mode: last?.popularity_mode ?? popularityMode,
      filter_overrides: last ? (last.filter_overrides ?? null) : filterOverrides,
      skip_rerank: last?.skip_rerank ?? false,
    });
  }

  // 실패한 요청을 보냈던 조건 그대로 다시 보내기
  function handleRetry() {
    const last = search.variables;
    if (last) requestSearch(last.exclude_ids ?? [], last);
  }

  // 시간 초과 시 재순위를 건너뛰는 빠른 검색으로 즉시 재시도
  function handleQuickSearch() {
    const last = search.variables;
    const base: NaturalSearchRequest = last ?? {
      query: query.trim(),
      players,
      min_time: time.min,
      max_time: time.max,
      exclude_ids: [],
      popularity_mode: popularityMode,
      filter_overrides: filterOverrides,
      skip_rerank: true,
    };
    requestSearch(base.exclude_ids ?? [], { ...base, skip_rerank: true });
  }

  const activeFilters = filterOverrides ?? search.data?.filters ?? lastFilters;
  const shownInterpretation = search.data?.interpretation ?? lastInterpretation;

  return (
    <div className="flex flex-wrap items-stretch gap-6">
      <form
        aria-label="Description search filters"
        onSubmit={(event) => {
          event.preventDefault();
          handleSearch();
        }}
        className="flex min-w-0 flex-[1_1_340px] flex-col gap-7 rounded-[20px] border border-line bg-card p-5 sm:p-7"
      >
        <div className="flex flex-col gap-2.5">
          <label htmlFor="description-query" className="font-bold">Describe the game you want</label>
          <input
            id="description-query"
            type="text"
            value={query}
            maxLength={300}
            disabled={loading}
            autoComplete="off"
            placeholder="e.g. a cooperative game with no dice, under an hour"
            onChange={(event) => {
              setQuery(event.target.value);
              clearResults();
            }}
            className="min-h-12 w-full rounded-xl border-[1.5px] border-ink/35 bg-page px-3.5 text-base focus:border-primary-dark focus:outline-none disabled:opacity-60"
          />
        </div>
        <PlayerPicker
          options={PLAYER_OPTIONS}
          value={players}
          disabled={loading}
          onChange={(value) => { setPlayers(value); clearResults(); }}
        />
        <TimeSlotPicker
          value={time}
          disabled={loading}
          onChange={(value) => { setTime(value); clearResults(); }}
        />
        <PopularityPicker
          value={popularityMode}
          disabled={loading}
          onChange={handlePopularityChange}
        />
        <button type="submit" disabled={loading || !query.trim()} className={clsx(primaryButton, "w-full text-lg")}>
          <Search className="h-5 w-5" aria-hidden="true" />
          Get recommendations
        </button>
      </form>

      {/* 결과 카드: 왼쪽 입력 카드와 같은 모양. 제목 줄 -> 구분선 -> 안내 -> 결과 목록 */}
      <section
        aria-labelledby="description-result-title"
        aria-live="polite"
        aria-busy={loading}
        className={resultCard}
      >
        <div className={resultHeader}>
          <div className="flex min-w-0 flex-col gap-1.5">
            <h2 id="description-result-title" className="font-display text-[26px] font-extrabold tracking-[-0.01em]">Results</h2>
            {search.variables && <p className="break-words text-[15px] text-ink/70">{summarize(search.variables)}</p>}
            {shownInterpretation && <p className="break-words text-[15px] text-ink/70">{shownInterpretation}</p>}
          </div>
          {/* 불러오는 동안에도 (돌아가는 아이콘으로) 자리를 지켜서 제목 줄 높이가 바뀌지 않게 한다 */}
          {(search.isSuccess || loading) && (
            <button
              type="button"
              onClick={handleRefresh}
              disabled={loading}
              className={clsx(
                "inline-flex min-h-11 items-center gap-2 rounded-xl border-[1.5px] border-primary bg-card px-4 text-[15px] font-bold text-primary transition-colors hover:bg-line disabled:opacity-60",
                focusRing,
              )}
            >
              <RefreshCw className={clsx("h-[18px] w-[18px]", loading && "motion-safe:animate-spin")} aria-hidden="true" />
              Refresh
            </button>
          )}
        </div>

        {/* 안내 줄: 보여 줄 안내가 없으면 비어 있어서 empty:hidden으로 숨는다 */}
        <div className={resultNotices}>
          {slow &&
            (serverWaking ? (
              <ServerWakeNotice />
            ) : verySlow ? (
              <LoadingNotice
                title="Wrapping up your results"
                description="Checking the best fits now. If this takes over 11 seconds, we'll stop and let you run a quick search."
              />
            ) : (
              <LoadingNotice
                title="Analyzing your description"
                description="Matching games and ranking the best fits. This usually takes a few seconds."
              />
            ))}
          {search.isError && (
            <DescriptionError
              error={search.error}
              afterRefresh={(search.variables?.exclude_ids?.length ?? 0) > 0}
              serverWaking={serverWaking}
              onRetry={handleRetry}
              onQuickSearch={handleQuickSearch}
              onStartOver={handleSearch}
            />
          )}
          {(search.isSuccess || search.isError) && activeFilters && (
            <FilterChipBar
              filters={activeFilters}
              edited={filterOverrides !== null}
              disabled={loading}
              onUpdate={handleUpdateFilters}
              onReset={() => handleUpdateFilters(null)}
            />
          )}
          {search.isSuccess && search.data.fallback && (
            <div className={clsx(noticeBox, "flex flex-wrap items-center justify-between gap-3")}>
              <p>Some search steps took longer than usual, so we returned faster results.</p>
              <button
                type="button"
                onClick={handleSearch}
                disabled={loading}
                className={clsx(
                  "min-h-10 rounded-lg border-[1.5px] border-primary bg-card px-3.5 text-sm font-bold text-primary transition-colors hover:bg-line disabled:opacity-50",
                  focusRing,
                )}
              >
                Retry full search
              </button>
            </div>
          )}
          {/* "최신 게임" 검색: 데이터셋이 2021년 출시작까지라 그보다 새 게임은 나올 수 없음을 알린다 */}
          {search.isSuccess && search.data.games[0]?.SortedBy === "newest" && (
            <p className={noticeBox}>
              Our game data covers releases up to {DATA_LAST_YEAR}, so these are the newest games in it.
            </p>
          )}
          {search.isSuccess && search.data.weak_match && (
            <p className={noticeBox}>
              We couldn't find a close match. These are the nearest games.
            </p>
          )}
          {search.isSuccess && search.data.web && <WebResultBox web={search.data.web} />}
          {search.isSuccess && !search.data.redirect_to_game && search.data.suggested_game && onSwitchToGame && (
            <div className={clsx(noticeBox, "flex flex-wrap items-center justify-between gap-3")}>
              <p>
                Looking for games similar to <strong>{search.data.suggested_game.Name}</strong>?
              </p>
              <button
                type="button"
                onClick={() =>
                  onSwitchToGame(search.data.suggested_game!, {
                    players: search.variables?.players ?? players,
                    minTime: search.variables?.min_time ?? time.min,
                    // max_time의 null은 "상한 없음"이므로 ??로 바꾸지 않는다
                    maxTime: search.variables ? search.variables.max_time : time.max,
                    autoSearch: true,
                  })
                }
                className={clsx(
                  "min-h-10 rounded-lg border-[1.5px] border-primary bg-card px-3.5 text-sm font-bold text-primary transition-colors hover:bg-line",
                  focusRing,
                )}
              >
                Switch to By game
              </button>
            </div>
          )}
        </div>
        {loading && <ResultSkeleton className="flex-1" label="Finding games" />}
        {search.isSuccess && (
          <ResultList
            className="flex-1"
            items={search.data.games.map((g) => ({ game: g, chips: [...g.MatchedMechanics, ...g.MatchedThemes].slice(0, 3) }))}
            reasons={explanations.data?.reasons}
            reasonsLoading={explanations.isFetching}
            onSelect={onShowDetail}
          />
        )}
        {search.isIdle && (
          <p className={resultEmpty}>
            Describe the kind of game you want to play.
          </p>
        )}
      </section>
    </div>
  );
}

// 게임 데이터(BGG 데이터셋)에 들어 있는 가장 최근 출시 연도. 데이터를 새로 받으면 함께 바꾼다
const DATA_LAST_YEAR = 2021;

const POPULARITY_OPTIONS: { value: PopularityMode; label: string }[] = [
  { value: "all", label: "All" },
  { value: "mainstream", label: "Popular" },
  { value: "hidden_gems", label: "Hidden gems" },
];

interface PopularityPickerProps {
  value: PopularityMode;
  onChange: (value: PopularityMode) => void;
  disabled?: boolean;
}

function PopularityPicker({ value, onChange, disabled }: PopularityPickerProps) {
  return (
    <fieldset disabled={disabled}>
      <legend className="mb-3 font-bold">Popularity</legend>
      <div className="grid grid-cols-3 gap-2">
        {POPULARITY_OPTIONS.map((option) => {
          const selected = option.value === value;
          return (
            <button
              key={option.value}
              type="button"
              onClick={() => {
                if (option.value !== value) onChange(option.value);
              }}
              aria-pressed={selected}
              className={clsx(
                "flex min-h-12 items-center justify-center rounded-[14px] border-[1.5px] px-2 text-center text-[14px] leading-tight font-bold transition-colors disabled:opacity-60",
                focusRing,
                choiceColor(selected),
              )}
            >
              {option.label}
            </button>
          );
        })}
      </div>
    </fieldset>
  );
}

interface FilterChipItem {
  id: string;
  label: string;
  exclude?: boolean;
  remove: () => NaturalSearchFilters;
}

function buildFilterChips(filters: NaturalSearchFilters): FilterChipItem[] {
  const chips: FilterChipItem[] = [];
  for (const cat of filters.categories) {
    chips.push({
      id: `cat:${cat}`,
      label: cat,
      remove: () => ({ ...filters, categories: filters.categories.filter((c) => c !== cat) }),
    });
  }
  for (const mech of filters.include_mechanics) {
    chips.push({
      id: `inc_m:${mech}`,
      label: mech,
      remove: () => ({ ...filters, include_mechanics: filters.include_mechanics.filter((m) => m !== mech) }),
    });
  }
  for (const theme of filters.include_themes) {
    chips.push({
      id: `inc_t:${theme}`,
      label: theme,
      remove: () => ({ ...filters, include_themes: filters.include_themes.filter((t) => t !== theme) }),
    });
  }
  for (const mech of filters.exclude_mechanics) {
    chips.push({
      id: `exc_m:${mech}`,
      label: `No ${mech}`,
      exclude: true,
      remove: () => ({ ...filters, exclude_mechanics: filters.exclude_mechanics.filter((m) => m !== mech) }),
    });
  }
  for (const theme of filters.exclude_themes) {
    chips.push({
      id: `exc_t:${theme}`,
      label: `No ${theme}`,
      exclude: true,
      remove: () => ({ ...filters, exclude_themes: filters.exclude_themes.filter((t) => t !== theme) }),
    });
  }
  if (filters.weight_min != null || filters.weight_max != null) {
    const label =
      filters.weight_min != null && filters.weight_max != null
        ? `Difficulty ${filters.weight_min.toFixed(1)}–${filters.weight_max.toFixed(1)}`
        : filters.weight_min != null
          ? `Difficulty ≥ ${filters.weight_min.toFixed(1)}`
          : `Difficulty ≤ ${filters.weight_max!.toFixed(1)}`;
    chips.push({
      id: "weight",
      label,
      remove: () => ({ ...filters, weight_min: null, weight_max: null }),
    });
  }
  if (filters.age_max != null) {
    chips.push({
      id: "age",
      label: `Age ≤ ${Math.round(filters.age_max)}`,
      remove: () => ({ ...filters, age_max: null }),
    });
  }
  if (filters.year_min != null || filters.year_max != null) {
    const label =
      filters.year_min != null && filters.year_max != null
        ? `${filters.year_min}–${filters.year_max}`
        : filters.year_min != null
          ? `Since ${filters.year_min}`
          : `Up to ${filters.year_max}`;
    chips.push({
      id: "year",
      label,
      remove: () => ({ ...filters, year_min: null, year_max: null }),
    });
  }
  if (filters.low_text) {
    chips.push({
      id: "low_text",
      label: "Low text",
      remove: () => ({ ...filters, low_text: false }),
    });
  }
  if (filters.exact_players) {
    chips.push({
      id: "exact_players",
      label: "Exact player count",
      remove: () => ({ ...filters, exact_players: false }),
    });
  }
  return chips;
}

interface FilterChipBarProps {
  filters: NaturalSearchFilters;
  edited: boolean;
  disabled?: boolean;
  onUpdate: (next: NaturalSearchFilters) => void;
  onReset: () => void;
}

function FilterChipBar({ filters, edited, disabled, onUpdate, onReset }: FilterChipBarProps) {
  const chips = buildFilterChips(filters);
  if (chips.length === 0 && !edited) return null;
  return (
    <div className="flex flex-wrap items-center gap-2" aria-label="Detected search filters">
      {chips.map((chip) => (
        <button
          key={chip.id}
          type="button"
          disabled={disabled}
          onClick={() => onUpdate(chip.remove())}
          aria-label={`Remove filter ${chip.label}`}
          className={clsx(
            "inline-flex min-h-8 items-center gap-1.5 rounded-full border px-3 py-1 text-[13px] font-semibold transition-colors disabled:opacity-50",
            chip.exclude
              ? "border-primary/40 bg-page text-ink/85 hover:border-primary"
              : "border-line bg-page text-ink hover:border-primary",
            focusRing,
          )}
        >
          <span>{chip.label}</span>
          <X className="h-3.5 w-3.5 text-ink/60" aria-hidden="true" />
        </button>
      ))}
      {edited && (
        <button
          type="button"
          disabled={disabled}
          onClick={onReset}
          className={clsx(
            "inline-flex min-h-8 items-center gap-1 rounded-full px-2.5 py-1 text-[13px] font-bold text-primary hover:underline disabled:opacity-50",
            focusRing,
          )}
        >
          <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
          Reset filters
        </button>
      )}
    </div>
  );
}

// 결과 위의 조건 요약. 예) 'Matching "co-op, no dice", 4 players, 0.5 ~ 1 hr'
function summarize({ query, players, min_time, max_time, popularity_mode }: NaturalSearchRequest) {
  const modeLabel =
    popularity_mode === "mainstream"
      ? ", popular"
      : popularity_mode === "hidden_gems"
        ? ", hidden gems"
        : "";
  return `Matching "${query}", ${players} players, ${formatHourRange(min_time ?? 0, max_time)}${modeLabel}`;
}

// 검색 실패: 조건에 맞는 게임이 없으면 안내, 그 밖에는 오류 메시지
interface DescriptionErrorProps {
  error: unknown;
  afterRefresh: boolean;
  serverWaking: boolean;
  onRetry: () => void;
  onQuickSearch: () => void;
  onStartOver: () => void;
}

function DescriptionError({
  error,
  afterRefresh,
  serverWaking,
  onRetry,
  onQuickSearch,
  onStartOver,
}: DescriptionErrorProps) {
  const response = errorResponse(error);
  const status = response?.status;
  const detail = response?.data?.detail;

  if (status === 404 && detail === "No games match the selected conditions") {
    return <NoMatchNotice afterRefresh={afterRefresh} onStartOver={onStartOver} />;
  }
  if (isTimeoutError(error)) {
    return (
      <ErrorNotice
        message={
          serverWaking
            ? "The server was waking up and took over 11 seconds. It should be ready now — try again."
            : "Search took longer than 11 seconds and was stopped. Try again or run a quick search."
        }
        onRetry={onRetry}
        onSecondary={onQuickSearch}
        secondaryLabel="Quick search"
      />
    );
  }
  if (status === 429) {
    return <ErrorNotice message="Too many searches. Wait a minute and try again." />;
  }
  if (status === 503) {
    return (
      <ErrorNotice
        message='Description search is unavailable right now. Try again or use "By game" instead.'
        onRetry={onRetry}
      />
    );
  }
  if (status === 400 || status === 422) {
    return <ErrorNotice message="Check the description, player count and play time." />;
  }
  if (!response) {
    return <ErrorNotice message="Can't reach the server." onRetry={onRetry} />;
  }
  return <ErrorNotice message="Couldn't load recommendations." onRetry={onRetry} />;
}
