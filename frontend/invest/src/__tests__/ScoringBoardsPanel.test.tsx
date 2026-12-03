import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test, vi } from "vitest";

import { ScoringBoardsPanel } from "../trader/ScoringBoardsPanel";
import { fetchTraderScoring } from "../trader/api";
import type { TraderScoringMarketResponse } from "../trader/types";

vi.mock("../trader/api", () => ({ fetchTraderScoring: vi.fn() }));

const latest: TraderScoringMarketResponse = {
  market: "kr",
  runs: [
    {
      run_id: "run-latest",
      market: "kr",
      venue: "KRX",
      session: "regular",
      cutoff_at: "2026-11-30T06:00:00Z",
      stored_at: "2026-11-30T06:01:00Z",
      policy_version: "fixture-v1",
    },
    {
      run_id: "run-older",
      market: "kr",
      venue: "KRX",
      session: "closed",
      cutoff_at: "2026-11-29T06:00:00Z",
      stored_at: "2026-11-29T06:01:00Z",
      policy_version: "fixture-v1",
    },
  ],
  run: {
    run_id: "run-latest",
    market: "kr",
    venue: "KRX",
    session: "regular",
    cutoff_at: "2026-11-30T06:00:00Z",
    policy_version: "fixture-v1",
    coverage: { momentum: "available" },
    buy: [
      {
        rank: 1,
        symbol: "005930",
        symbol_name: "삼성전자",
        buy_strength: "0.82",
        data_readiness: "0.75",
        factors: {
          momentum: {
            observation: {
              value: "3.2",
              event_at: "2026-11-30T05:00:00Z",
              first_observed_at: "2026-11-30T05:01:00Z",
            },
            percentile: "0.9",
            reason: null,
          },
          disclosure_direction: { observation: null, percentile: null, reason: "no_recent_disclosure" },
        },
        exclusion: { value: "confirmed_market_risk", source: "market_alert" },
        later_field: "kept generically",
      },
    ],
    sell: [],
    quality: [{ rank: 1, symbol: "005930", score: "0.82" }],
  },
};

beforeEach(() => vi.mocked(fetchTraderScoring).mockReset());

test("renders stored factors, unknown values, exclusions, and future boards", async () => {
  vi.mocked(fetchTraderScoring).mockResolvedValue({ markets: [latest] });
  render(<ScoringBoardsPanel />);

  const panel = await screen.findByTestId("panel-scoring");
  expect(panel).toHaveTextContent("005930");
  expect(panel).toHaveTextContent("삼성전자");
  expect(panel).toHaveTextContent("momentum: 값 3.2, 백분위 0.9");
  expect(panel).toHaveTextContent("disclosure_direction: no_recent_disclosure");
  expect(panel).toHaveTextContent("제외 사유: confirmed_market_risk");
  expect(panel).toHaveTextContent("quality 보드");
  expect(panel).toHaveTextContent("sell 보드");
  expect(panel).toHaveTextContent("later_field");
  expect(panel).toHaveTextContent("정책 버전");
  expect(panel).toHaveTextContent("알 수 없음");
});

test("selecting an older run reloads it by run_id", async () => {
  const older = { ...latest, run: { ...latest.run!, run_id: "run-older", cutoff_at: "2026-11-29T06:00:00Z" } };
  vi.mocked(fetchTraderScoring)
    .mockResolvedValueOnce({ markets: [latest] })
    .mockResolvedValueOnce(older);
  const user = userEvent.setup();
  render(<ScoringBoardsPanel />);

  const picker = await screen.findByRole("combobox", { name: "국내 주식 회차" });
  await user.selectOptions(picker, "run-older");
  await waitFor(() => expect(fetchTraderScoring).toHaveBeenLastCalledWith("kr", "run-older"));
  expect(within(await screen.findByTestId("score-market-kr")).getByText("2026-11-29T06:00:00Z")).toBeInTheDocument();
});
