// =====================================================================
// types.ts: 백엔드가 돌려주는 데이터의 모양 (TypeScript 타입)
// 필드 이름은 백엔드(BGG 데이터셋 컬럼)와 똑같이 맞춘다.
// =====================================================================

// 게임 이름 검색 결과 한 개 (GET /games/search)
// 다른 응답들도 모두 이 항목은 갖고 있어서 "게임 하나"를 나타내는 기본 모양으로 쓴다.
export interface GameSummary {
  BGGId: number;
  Name: string;
  YearPublished: number;
  ImagePath: string | null;
}

// 장르 화면의 게임 카드 한 장 (GET /genres 안의 games)
export interface GenreGame extends GameSummary {
  GameWeight: number | null;
  ComMinPlaytime: number;
  ComMaxPlaytime: number;
  BayesAvgRating: number | null;
}

// 장르 하나와 그 장르의 대표 게임 (GET /genres)
export interface Genre {
  key: string;
  label: string;
  description: string;
  games: GenreGame[];
}

// 인기 차트의 게임 한 개 (GET /charts 안의 games): 장르 게임 + 차트 숫자
export interface ChartGame extends GenreGame {
  BggRank: number;        // BGG 전체 순위 (1이 가장 높음)
  NumOwned: number;       // 게임을 가진 사람 수
  NumWish: number;        // 위시리스트에 넣은 사람 수
  NumUserRatings: number; // 평점을 남긴 사람 수
}

// 인기 차트 하나 (GET /charts). games는 이미 1위부터 순서대로 정렬되어 온다
export interface Chart {
  key: "top" | "most_owned" | "most_wanted" | "new";
  label: string;
  description: string;
  games: ChartGame[];
}

// 조건 필터 결과 한 개 (GET /games/filter)
export interface FilteredGame extends GameSummary {
  GameWeight: number | null;
  MinPlayers: number;
  MaxPlayers: number;
  ComMinPlaytime: number;
  ComMaxPlaytime: number;
  BayesAvgRating: number | null;
  NumUserRatings: number | null;
}

// 추천 결과 한 개 (POST /recommend): 필터 결과 + 유사도와 추천 이유
export interface RecommendedGame extends FilteredGame {
  Similarity: number;
  Score: number;
  // 기준 게임과 공통으로 가진 메커니즘·테마 (추천 이유)
  SharedMechanics: string[];
  SharedThemes: string[];
}

// 게임 상세 정보 (GET /games/{id})
export interface GameDetail extends GameSummary {
  Description: string | null;
  GameWeight: number | null;
  MinPlayers: number;
  MaxPlayers: number;
  BestPlayers: number;
  ComMinPlaytime: number;
  ComMaxPlaytime: number;
  BayesAvgRating: number | null;
  NumUserRatings: number | null;
}

// 추천 요청 바디 (POST /recommend)
export interface RecommendRequest {
  game_name: string;
  players: number;
  // 플레이 시간 구간의 시작 (분). 백엔드는 최대 플레이 시간이 min_time 이상 ~ max_time 이하인 게임만 고른다
  // (경계 값의 게임은 양쪽 구간에 모두 나온다. 예: 60분 게임은 0.5 ~ 1 hr와 1 ~ 1.5 hr)
  // 보내지 않으면 서버가 0으로 본다 (max_time 이하 전체)
  min_time?: number;
  // null이면 상한 없음 (슬라이더의 "2 hr or more" 칸: min_time 이상 전체)
  max_time: number | null;
  // 결과에서 뺄 게임 ID (이미 보여 준 게임). 추천 결과의 "Refresh"에서 사용
  exclude_ids?: number[];
}

// 서버가 켜 둔 기능 (GET /)
export interface ServerInfo {
  natural_search: boolean;
  explanations: boolean;
}

// 인기도 모드: all = 전체(리뷰 1,000+), mainstream = 대표작(5,000+), hidden_gems = 숨은 명작(300~5,000 & 평점 6.2+)
export type PopularityMode = "all" | "mainstream" | "hidden_gems";

// 자연어 검색에서 추출되어 칩으로 편집할 수 있는 구조화 필터
export interface NaturalSearchFilters {
  include_mechanics: string[];
  exclude_mechanics: string[];
  include_themes: string[];
  exclude_themes: string[];
  categories: string[];
  weight_min: number | null;
  weight_max: number | null;
  age_max: number | null;
  year_min: number | null;
  year_max: number | null;
  low_text: boolean;
  exact_players: boolean;
}

// 자연어 검색 요청 바디 (POST /search/natural)
export interface NaturalSearchRequest {
  query: string;
  players: number;
  // RecommendRequest의 min_time, max_time과 같음
  min_time?: number;
  max_time: number | null;
  exclude_ids?: number[];
  popularity_mode?: PopularityMode;
  filter_overrides?: Partial<NaturalSearchFilters> | null;
  skip_rerank?: boolean;
}

// 자연어 검색 결과 한 개: 필터 결과 + 유사도와 겹친 메커니즘·테마
export interface NaturalGame extends FilteredGame {
  Similarity: number;
  Score: number;
  MatchedMechanics: string[];
  MatchedThemes: string[];
  // 결과를 고른 기준. relevance = 설명과 비슷한 순, 나머지는 리뷰 수·평점·출시 연도 순
  SortedBy: "relevance" | "popularity" | "rating" | "newest";
}

// 웹 검색 결과 (화면 표시는 이후 작업에서 추가)
export interface WebResult {
  summary: string;
  suggestions_html: string;
}

// 자연어 검색 응답: 게임 목록 + 질문 해석 + 약한 일치 여부 + 추출된 필터
export interface NaturalSearchResponse {
  games: NaturalGame[];
  interpretation: string | null;
  weak_match: boolean;
  web: WebResult | null;
  filters?: NaturalSearchFilters | null;
  suggested_game?: GameSummary | null;
  redirect_to_game?: boolean;
  fallback?: boolean;
}

// 플레이 시간 구간 (단위: 분). 예) { min: 30, max: 60 } = 0.5 ~ 1 hr
// max가 null이면 상한 없음. 예) { min: 120, max: null } = 2 hr or more
export interface TimeRange {
  min: number;
  max: number | null;
}

// "By description"에서 "By game" 탭으로 전환할 때 넘기는 조건
export interface GameSwitchOptions {
  players: number;
  minTime: number;
  // null이면 상한 없음 (TimeRange.max와 같음)
  maxTime: number | null;
  autoSearch: boolean;
}

// 추천 이유 요청 (POST /explain): "similar" = 기준 게임 이름, "query" = 검색 설명문
export type ExplainMode = "similar" | "query";

export interface ExplainRequest {
  mode: ExplainMode;
  basis: string;
  game_ids: number[];
  // 검색 결과가 질문과 잘 맞지 않을 때 true (이유 문장을 부드럽게 쓰도록)
  weak_match?: boolean;
  // 검색 결과가 웹 검색(근거)을 거쳤을 때 true. 서버는 이 이유를 캐시하지 않는다
  from_web?: boolean;
}

// 추천 이유 응답: BGGId(문자열) -> 한 문장
export interface ExplainResponse {
  reasons: Record<string, string>;
}

// 백엔드가 오류일 때 돌려주는 바디 (FastAPI의 HTTPException)
export interface ApiErrorBody {
  detail?: string;
}

// 앱 안의 화면 이름: "start" = 시작, "recommend" = 비슷한 게임 찾기, "genres" = 장르, "charts" = 인기 차트
export type Screen = "start" | "recommend" | "genres" | "charts";
