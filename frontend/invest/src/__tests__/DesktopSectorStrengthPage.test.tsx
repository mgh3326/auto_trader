import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { DesktopSectorStrengthPage } from "../pages/desktop/DesktopSectorStrengthPage";
import * as api from "../api/sectorStrength";

vi.mock("../desktop/DesktopShell", () => ({
  DesktopShell: ({ center }: { center: React.ReactNode }) => <>{center}</>,
}));
vi.mock("../components/PageSafetyNote", () => ({ PageSafetyNote: () => null }));

const row = {
  sector_key: "semiconductors", name: "반도체", rank: 1, rank_change_4w: 2,
  rank_change_reason: null, strength_score: { value: 87.5, reason: null },
  returns: {
    "1w": { value: 1.2, reason: null }, "1m": { value: 5, reason: null },
    "3m": { value: 12, reason: null }, "6m": { value: 22, reason: null },
    "1y": { value: 30, reason: null }, ytd: { value: 14, reason: null },
  },
  above_50d_pct: { value: 80, reason: null }, above_50d_members: 4,
  member_count: 5, covered_members: 5,
  leaders_reason: null,
  leaders: [{ symbol: "005930", name: "삼성전자", day_change_pct: 2.4 }],
};

describe("DesktopSectorStrengthPage", () => {
  beforeEach(() => {
    vi.spyOn(api, "fetchSectorStrength").mockResolvedValue({
      markets: [
        { market: "kr", state: "ready", reason: null, as_of: "2026-11-27", mapped_coverage_pct: 0.92, sectors: [row] },
        { market: "us", state: "insufficient_sector_coverage", reason: "symbol_sector_mapping_below_threshold", as_of: null, mapped_coverage_pct: 0.4, sectors: [] },
      ],
      score_definition: "sector rank percentile score",
      return_definition: "session returns",
    });
  });

  it("shows sector returns, rank movement, breadth, and leaders from AT data", async () => {
    render(<DesktopSectorStrengthPage />);

    expect(await screen.findByRole("table", { name: "국내 섹터 강도" })).toBeInTheDocument();
    expect(screen.getByText("반도체")).toBeInTheDocument();
    expect(screen.getByText("▲ 2")).toBeInTheDocument();
    expect(screen.getByText("삼성전자")).toBeInTheDocument();
    expect(screen.getByText("80.0% (유효 4/5)")).toBeInTheDocument();
    expect(api.fetchSectorStrength).toHaveBeenCalledTimes(1);
  });

  it("does not offer a US market switch when mapping coverage is insufficient", async () => {
    render(<DesktopSectorStrengthPage />);
    await waitFor(() => expect(screen.getByText("반도체")).toBeInTheDocument());
    expect(screen.queryByRole("button", { name: "미국" })).toBeNull();
  });

  it("shows a reason beside unknown metrics instead of rendering zero", async () => {
    vi.spyOn(api, "fetchSectorStrength").mockResolvedValue({
      markets: [{
        market: "kr", state: "ready", reason: null, as_of: "2026-11-27",
        mapped_coverage_pct: 0.92,
        sectors: [{ ...row, returns: { ...row.returns, "1w": { value: null, reason: "insufficient_history" } } }],
      }],
      score_definition: "sector rank percentile score",
      return_definition: "session returns",
    });
    render(<DesktopSectorStrengthPage />);

    expect(await screen.findByTitle("일봉 이력 부족")).toBeInTheDocument();
  });

  it("explains when sector members lack the previous session bar", async () => {
    vi.spyOn(api, "fetchSectorStrength").mockResolvedValue({
      markets: [{
        market: "kr", state: "ready", reason: null, as_of: "2026-11-27",
        mapped_coverage_pct: 0.92,
        sectors: [{ ...row, leaders: [], leaders_reason: "no_previous_session_bars" }],
      }],
      score_definition: "sector rank percentile score",
      return_definition: "session returns",
    });
    render(<DesktopSectorStrengthPage />);

    expect(await screen.findByText(/직전 거래일 일봉 없음/)).toBeInTheDocument();
  });
});
