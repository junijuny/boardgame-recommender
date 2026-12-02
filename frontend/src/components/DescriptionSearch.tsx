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
import { RefreshCw, Search } from "lucide-react";
import { ResultList, ResultSkeleton } from "./ResultList";
import { PlayerPicker, TimeSlotPicker } from "./ChoicePickers";
import { ErrorNotice, LoadingNotice, ServerWakeNotice } from "./LoadingParts";
import { NoMatchNotice } from "./SearchNotice";
import WebResultBox from "./WebResultBox";
import { errorResponse } from "../api";
import { DEFAULT_TIME_SLOT, PLAYER_OPTIONS } from "../filters";
import { formatHourRange } from "../format";
import { useExplanations, useIsSlow, useNaturalSearch, useServerInfo } from "../queries";
import { focusRing, noticeBox, primaryButton, resultCard, resultEmpty, resultHeader, resultNotices } from "../styles";
import type { GameSummary, GameSwitchOptions, NaturalSearchRequest, TimeRange } from "../types";

interface DescriptionSearchProps {
  onShowDetail: (bggId: number) => void;
  onSwitchToGame?: (game: GameSummary, options: GameSwitchOptions) => void;
}

export default function DescriptionSearch({ onShowDetail, onSwitchToGame }: DescriptionSearchProps) {
  const [query, setQuery] = useState("");
  const [players, setPlayers] = useState(4);
  // 플레이 시간 범위 (분)
  const [time, setTime] = useState<TimeRange>(DEFAULT_TIME_SLOT);
  // 지금 조건으로 지금까지 보여 준 게임 ID ("Refresh"를 누를 때 이 게임들은 빼고 받는다)
  const [shownIds, setShownIds] = useState<number[]>([]);

  const search = useNaturalSearch();
  const loading = search.isPending;
  const serverInfo = useServerInfo();
  const serverWaking = serverInfo.isPending;
  // 자연어 검색은 서버가 깨어 있어도 Gemini 분석·재정렬에 몇 초가 걸리므로,
  // 3초 뒤에는 분석 중 안내를, 12초 이상 길어질 때만 서버 기동 가능성을 함께 알린다.
  const slow = useIsSlow(loading, 3000);
  const verySlow = useIsSlow(loading, 12000);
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
  }

  // 검색 요청 보내기. exclude: 결과에서 뺄 게임 ID
  function requestSearch(exclude: number[], request?: NaturalSearchRequest) {
    const body = request ?? { query: query.trim(), players, min_time: time.min, max_time: time.max, exclude_ids: exclude };
    if (!body.query || loading) return;
    search.mutate(body, {
      onSuccess: (data) => {
        if (data.redirect_to_game && data.suggested_game && onSwitchToGame) {
          search.reset();
          setShownIds([]);
          onSwitchToGame(data.suggested_game, {
            players: body.players,
            minTime: body.min_time ?? DEFAULT_TIME_SLOT.min,
            maxTime: body.max_time,
            autoSearch: true,
          });
          return;
        }
        setShownIds([...exclude, ...data.games.map((g) => g.BGGId)]);
      },
    });
  }

  // "Get recommendations": 처음부터 다시
  function handleSearch() {
    requestSearch([]);
  }

  // "Refresh": 지금까지 본 게임을 빼고 다음 5개
  function handleRefresh() {
    requestSearch(shownIds);
  }

  // 실패한 요청을 보냈던 조건 그대로 다시 보내기
  function handleRetry() {
    const last = search.variables;
    if (last) requestSearch(last.exclude_ids ?? [], last);
  }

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
            {search.data?.interpretation && <p className="break-words text-[15px] text-ink/70">{search.data.interpretation}</p>}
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
                title="Taking a little longer"
                description="The server may be waking up after a quiet period, or checking extra matches."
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
              onRetry={handleRetry}
              onStartOver={handleSearch}
            />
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

// 결과 위의 조건 요약. 예) 'Matching "co-op, no dice", 4 players, 0.5 ~ 1 hr'
function summarize({ query, players, min_time, max_time }: NaturalSearchRequest) {
  return `Matching "${query}", ${players} players, ${formatHourRange(min_time ?? 0, max_time)}`;
}

// 검색 실패: 조건에 맞는 게임이 없으면 안내, 그 밖에는 오류 메시지
interface DescriptionErrorProps {
  error: unknown;
  afterRefresh: boolean;
  onRetry: () => void;
  onStartOver: () => void;
}

function DescriptionError({ error, afterRefresh, onRetry, onStartOver }: DescriptionErrorProps) {
  const response = errorResponse(error);
  const status = response?.status;
  const detail = response?.data?.detail;

  if (status === 404 && detail === "No games match the selected conditions") {
    return <NoMatchNotice afterRefresh={afterRefresh} onStartOver={onStartOver} />;
  }
  if (status === 429) {
    return <ErrorNotice message="Too many searches. Wait a minute and try again." />;
  }
  if (status === 503) {
    return <ErrorNotice message='Description search is unavailable right now. Try "By game" instead.' />;
  }
  if (status === 400 || status === 422) {
    return <ErrorNotice message="Check the description, player count and play time." />;
  }
  if (!response) {
    return <ErrorNotice message="Can't reach the server." onRetry={onRetry} />;
  }
  return <ErrorNotice message="Couldn't load recommendations." onRetry={onRetry} />;
}
