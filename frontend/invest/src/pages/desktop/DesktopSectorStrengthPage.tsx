import { useEffect, useState } from "react";
import { fetchSectorStrength } from "../../api/sectorStrength";
import { DesktopShell } from "../../desktop/DesktopShell";
import { Card } from "../../ds";
import { PageSafetyNote } from "../../components/PageSafetyNote";
import type { SectorMetric, SectorStrengthMarket } from "../../types/sectorStrength";

const PERIODS = [
  ["1w", "1주"], ["1m", "1개월"], ["3m", "3개월"],
  ["6m", "6개월"], ["1y", "1년"], ["ytd", "YTD"],
] as const;

const REASON_LABEL: Record<string, string> = {
  insufficient_history: "일봉 이력 부족",
  insufficient_coverage: "유효 종목 커버리지 부족",
  no_members: "섹터 구성 종목 없음",
  not_enough_sectors: "비교 가능한 섹터 부족",
  stale_members: "최근 일봉 부족",
  no_current_session_bars: "당일 일봉 없음",
  no_previous_session_bars: "직전 거래일 일봉 없음",
};

function MetricCell({ metric, unit = "%" }: { metric: SectorMetric; unit?: string }) {
  if (metric.value == null) {
    const reason = metric.reason ? REASON_LABEL[metric.reason] ?? metric.reason : "데이터 없음";
    return <span title={reason}>— <small>({reason})</small></span>;
  }
  const sign = unit && metric.value >= 0 ? "+" : "";
  return <span>{`${sign}${metric.value.toFixed(1)}${unit}`}</span>;
}

function MarketView({ market }: { market: SectorStrengthMarket }) {
  if (market.state !== "ready") {
    const message = market.reason === "symbol_sector_mapping_below_threshold"
      ? "섹터 매핑 커버리지가 아직 충분하지 않습니다."
      : market.reason === "not_enough_mapped_sectors"
        ? "비교 가능한 섹터가 3개 미만입니다."
        : "표시할 일봉 데이터가 없습니다.";
    return <Card><div role="status" style={{ color: "var(--fg-2)" }}>{message}</div></Card>;
  }
  return (
    <Card>
      <div style={{ display: "flex", justifyContent: "space-between", gap: 12, flexWrap: "wrap", marginBottom: 12 }}>
        <div>
          <h2 style={{ margin: 0, fontSize: 18 }}>{market.market === "kr" ? "국내 섹터" : "미국 섹터"}</h2>
          <div style={{ color: "var(--fg-3)", fontSize: 12, marginTop: 4 }}>
            기준 {market.as_of ?? "—"} · 섹터 매핑 {market.mapped_coverage_pct == null ? "—" : `${(market.mapped_coverage_pct * 100).toFixed(1)}%`}
          </div>
        </div>
        <div style={{ color: "var(--fg-3)", fontSize: 12 }}>강도 점수는 구간별 섹터 백분위의 가중 평균입니다.</div>
      </div>
      <div style={{ overflowX: "auto" }}>
        <table className="screener-table" aria-label={`${market.market === "kr" ? "국내" : "미국"} 섹터 강도`}>
          <thead><tr>
            <th scope="col">순위</th><th scope="col">섹터</th><th scope="col">강도</th><th scope="col">4주 변화</th>
            {PERIODS.map(([key, label]) => <th scope="col" key={key}>{label}</th>)}
            <th scope="col">50일선 위</th><th scope="col">구성 종목</th><th scope="col">오늘의 리더</th>
          </tr></thead>
          <tbody>
            {market.sectors.map((row) => <tr key={row.sector_key}>
            <td>{row.rank ?? <span>— <small>({REASON_LABEL[row.strength_score.reason ?? ""] ?? "순위 계산 불가"})</small></span>}</td>
              <td><strong>{row.name}</strong></td>
            <td><MetricCell metric={row.strength_score} unit="" /></td>
              <td title={row.rank_change_reason ? REASON_LABEL[row.rank_change_reason] ?? row.rank_change_reason : undefined}>
              {row.rank_change_4w == null ? <>— <small>({REASON_LABEL[row.rank_change_reason ?? ""] ?? "순위 이력 부족"})</small></> : row.rank_change_4w > 0 ? `▲ ${row.rank_change_4w}` : row.rank_change_4w < 0 ? `▼ ${Math.abs(row.rank_change_4w)}` : "· 0"}
              </td>
              {PERIODS.map(([key]) => <td key={key}><MetricCell metric={row.returns[key]} /></td>)}
              <td title={row.above_50d_pct.reason ? REASON_LABEL[row.above_50d_pct.reason] ?? row.above_50d_pct.reason : undefined}>
                {row.above_50d_pct.value == null ? <MetricCell metric={row.above_50d_pct} /> : `${row.above_50d_pct.value.toFixed(1)}% (유효 ${row.above_50d_members}/${row.member_count})`}
              </td>
              <td>{row.covered_members}/{row.member_count}</td>
              <td>{row.leaders.length ? row.leaders.map((leader) => (
                <span key={leader.symbol} style={{ display: "block", whiteSpace: "nowrap" }}>
                  {leader.name} <span style={{ color: leader.day_change_pct >= 0 ? "var(--gain)" : "var(--loss)" }}>{leader.day_change_pct >= 0 ? "+" : ""}{leader.day_change_pct.toFixed(2)}%</span>
                </span>
              )) : (
                <>— <small>({REASON_LABEL[row.leaders_reason ?? ""] ?? "당일 일봉 없음"})</small></>
              )}</td>
            </tr>)}
          </tbody>
        </table>
      </div>
      <p style={{ color: "var(--fg-3)", fontSize: 12, margin: "10px 0 0" }}>
        기간 수익률은 구성 종목 동일가중입니다. `—`는 필요한 이력 또는 커버리지가 부족함을 뜻합니다.
      </p>
    </Card>
  );
}

export function DesktopSectorStrengthPage() {
  const [data, setData] = useState<Awaited<ReturnType<typeof fetchSectorStrength>> | null>(null);
  const [error, setError] = useState(false);
  const [marketKey, setMarketKey] = useState<"kr" | "us">("kr");

  useEffect(() => {
    let cancelled = false;
    fetchSectorStrength().then((value) => {
      if (!cancelled) { setData(value); setError(false); }
    }).catch(() => { if (!cancelled) setError(true); });
    return () => { cancelled = true; };
  }, []);

  useEffect(() => {
    if (!data) return;
    const preferred = data.markets.find((item) => item.market === "kr" && item.state === "ready")
      ?? data.markets.find((item) => item.market === "us" && item.state === "ready");
    if (preferred) setMarketKey(preferred.market);
  }, [data]);

  const market = data?.markets.find((item) => item.market === marketKey);
  const availableMarkets = data?.markets.filter((item) => item.state === "ready") ?? [];
  return (
    <DesktopShell center={<div style={{ display: "grid", gap: 16 }}>
      <PageSafetyNote routeId="sector-strength" heading="읽기 전용 원칙" tag="섹터 강도" items={[
        "Auto Trader에 저장된 일봉과 섹터 분류만 읽습니다.",
        "주문·정책·스케줄러에 연결되지 않습니다.",
      ]} />
      <div>
        <h1 style={{ margin: 0, fontSize: 28, letterSpacing: "-0.05em" }}>섹터 강도</h1>
        <p style={{ color: "var(--fg-2)", margin: "6px 0 0", fontSize: 14 }}>국내 섹터의 상대 성과, breadth와 당일 리더를 확인합니다.</p>
      </div>
      {data && availableMarkets.length > 1 && <div className="screener-market-toggle" role="group" aria-label="시장 선택">
        {availableMarkets.map((item) => <button key={item.market} type="button" className={marketKey === item.market ? "is-active" : ""} aria-pressed={marketKey === item.market} onClick={() => setMarketKey(item.market)}>
          {item.market === "kr" ? "국내" : "미국"}
        </button>)}
      </div>}
      {error && <Card><span role="alert" style={{ color: "var(--danger)" }}>섹터 데이터를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.</span></Card>}
      {!data && !error && <Card>섹터 데이터를 불러오는 중…</Card>}
      {data && market && <MarketView market={market} />}
      {data && market && <p style={{ color: "var(--fg-3)", fontSize: 12, margin: 0 }}>{data.score_definition} · {data.return_definition}</p>}
    </div>} />
  );
}
