export type SectorMetric = {
  value: number | null;
  reason: string | null;
};

export type SectorLeader = {
  symbol: string;
  name: string;
  day_change_pct: number;
};

export type SectorStrengthRow = {
  sector_key: string;
  name: string;
  rank: number | null;
  rank_change_4w: number | null;
  rank_change_reason: string | null;
  strength_score: SectorMetric;
  returns: Record<"1w" | "1m" | "3m" | "6m" | "1y" | "ytd", SectorMetric>;
  above_50d_pct: SectorMetric;
  above_50d_members: number;
  member_count: number;
  covered_members: number;
  leaders: SectorLeader[];
  leaders_reason: string | null;
};

export type SectorStrengthMarket = {
  market: "kr" | "us";
  state: "ready" | "insufficient_sector_coverage" | "no_data";
  reason: string | null;
  as_of: string | null;
  mapped_coverage_pct: number | null;
  sectors: SectorStrengthRow[];
};

export type SectorStrengthResponse = {
  markets: SectorStrengthMarket[];
  score_definition: string;
  return_definition: string;
};
