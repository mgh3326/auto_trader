import { useEffect, useState } from "react";

import { fetchTraderScoring } from "./api";
import type {
  TraderScoringMarket,
  TraderScoringMarketResponse,
  TraderScoringRun,
} from "./types";

const MARKET_LABELS: Record<TraderScoringMarket, string> = {
  kr: "국내 주식",
  us: "미국 주식",
  upbit: "Upbit",
  binance: "Binance",
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function display(value: unknown): string {
  if (value === null || value === undefined || value === "") return "알 수 없음";
  if (typeof value === "string" || typeof value === "number") return String(value);
  if (typeof value === "boolean") return value ? "예" : "아니요";
  try {
    return JSON.stringify(value);
  } catch {
    return "알 수 없음";
  }
}

function boardRows(run: TraderScoringRun): Array<[string, Record<string, unknown>[]]> {
  return Object.entries(run)
    .filter(([name, value]) =>
      Array.isArray(value) && (
        name === "buy" || name === "sell" || value.some(isRecord)
      ),
    )
    .map(([name, value]) => [name, (value as unknown[]).filter(isRecord)]);
}

function genericFields(row: Record<string, unknown>): Array<[string, unknown]> {
  const known = new Set([
    "rank", "symbol", "symbol_name", "name", "buy_strength", "reduce_basis",
    "funding_priority", "short_strength", "score", "data_readiness", "factors",
  ]);
  return Object.entries(row).filter(([key]) => !known.has(key));
}

function ScoreBoard({ name, rows }: { name: string; rows: Record<string, unknown>[] }) {
  return (
    <section className="trader-score-board" aria-label={`${name} 보드`}>
      <h4>{name} 보드</h4>
      {rows.length === 0 ? <p className="trader-dim">후보 없음</p> : null}
      {rows.map((row, index) => {
        const symbol = display(row.symbol);
        const label = row.symbol_name ?? row.name;
        const score =
          row.buy_strength ?? row.reduce_basis ?? row.funding_priority
          ?? row.short_strength ?? row.score;
        const factors = isRecord(row.factors) ? Object.entries(row.factors) : [];
        const used = factors.filter(([, value]) =>
          isRecord(value) && isRecord(value.observation) && value.observation.value !== null,
        );
        const missing = factors.filter(([, value]) =>
          isRecord(value) && (!isRecord(value.observation) || value.observation.value === null),
        );
        const exclusion = isRecord(row.exclusion) ? row.exclusion : null;
        const exclusionReason = exclusion?.reason ?? exclusion?.value;
        return (
          <article className="trader-score-row" key={`${symbol}-${display(row.rank)}-${index}`}>
            <header className="trader-score-row-head">
              <strong>{display(row.rank)} · {symbol}</strong>
              {label !== undefined && label !== null ? <span>{display(label)}</span> : null}
            </header>
            <p className="trader-score-summary">
              점수 {display(score)} <span>· 준비도 {display(row.data_readiness)}</span>
            </p>
            {used.length > 0 ? (
              <div>
                <strong>사용 요인</strong>
                <ul className="trader-score-factor-list">
                  {used.map(([factor, raw]) => {
                    const item = raw as Record<string, unknown>;
                    const observation = item.observation as Record<string, unknown>;
                    return (
                      <li key={factor}>
                        {factor}: 값 {display(observation.value)}, 백분위 {display(item.percentile)},
                        데이터 시각 {display(observation.event_at ?? observation.first_observed_at)}
                      </li>
                    );
                  })}
                </ul>
              </div>
            ) : null}
            {missing.length > 0 ? (
              <div>
                <strong>누락 요인</strong>
                <ul className="trader-score-factor-list">
                  {missing.map(([factor, raw]) => (
                    <li key={factor}>
                      {factor}: {display(isRecord(raw) ? raw.reason : undefined)}
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}
            {exclusion ? <p>제외 사유: {display(exclusionReason ?? exclusion)}</p> : null}
            {genericFields(row).filter(([key]) => key !== "exclusion").length > 0 ? (
              <details className="trader-score-extra">
                <summary>기타 저장 필드</summary>
                <dl>
                  {genericFields(row).filter(([key]) => key !== "exclusion").map(([key, value]) => (
                    <div key={key}><dt>{key}</dt><dd>{display(value)}</dd></div>
                  ))}
                </dl>
              </details>
            ) : null}
          </article>
        );
      })}
    </section>
  );
}

function RunCard({
  data,
  onSelect,
  loading,
}: {
  data: TraderScoringMarketResponse;
  onSelect: (market: TraderScoringMarket, runId: string) => void;
  loading: boolean;
}) {
  const run = data.run;
  const market = data.market;
  return (
    <section className="trader-score-market" data-testid={`score-market-${market}`}>
      <header className="trader-score-market-head">
        <h3>{MARKET_LABELS[market] ?? market}</h3>
        <label>
          회차
          <select
            aria-label={`${MARKET_LABELS[market] ?? market} 회차`}
            value={run?.run_id ?? ""}
            disabled={loading || data.runs.length === 0}
            onChange={(event) => onSelect(market, event.target.value)}
          >
            {data.runs.length === 0 ? <option value="">저장 회차 없음</option> : null}
            {data.runs.map((item) => (
              <option key={item.run_id} value={item.run_id}>
                {item.cutoff_at ?? "시각 미상"} · {item.venue ?? "venue 미상"} · {item.run_id.slice(0, 8)}
              </option>
            ))}
          </select>
        </label>
      </header>
      {!run ? <p className="trader-dim">저장된 채점 회차가 없습니다.</p> : (
        <>
          <dl className="trader-score-meta">
            <div><dt>거래소</dt><dd>{display(run.venue)}</dd></div>
            <div><dt>세션</dt><dd>{display(run.session)}</dd></div>
            <div><dt>컷오프</dt><dd>{display(run.cutoff_at ?? run.as_of)}</dd></div>
            <div><dt>정책 버전</dt><dd>{display(run.policy_version)}</dd></div>
          </dl>
          <div className="trader-score-coverage">
            <strong>커버리지</strong>
            {isRecord(run.coverage) && Object.keys(run.coverage).length > 0 ? (
              <ul>{Object.entries(run.coverage).map(([key, value]) => <li key={key}>{key}: {display(value)}</li>)}</ul>
            ) : <span> 알 수 없음</span>}
          </div>
          <div className="trader-score-boards">
            {boardRows(run).map(([name, rows]) => <ScoreBoard key={name} name={name} rows={rows} />)}
          </div>
        </>
      )}
    </section>
  );
}

export function ScoringBoardsPanel() {
  const [markets, setMarkets] = useState<TraderScoringMarketResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadingMarket, setLoadingMarket] = useState<TraderScoringMarket | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    void fetchTraderScoring()
      .then((response) => {
        if (!active || !("markets" in response)) return;
        setMarkets(response.markets);
        setError(null);
      })
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)))
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, []);

  const selectRun = async (market: TraderScoringMarket, runId: string) => {
    if (!runId) return;
    setLoadingMarket(market);
    setError(null);
    try {
      const response = await fetchTraderScoring(market, runId);
      if (!("market" in response)) return;
      setMarkets((current) => current.map((item) => item.market === market ? response : item));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoadingMarket(null);
    }
  };

  return (
    <section className="trader-panel" data-testid="panel-scoring">
      <header className="trader-panel-head"><h2>후보 점수 보드</h2></header>
      {error ? <p className="trader-error">조회 실패: {error}</p> : null}
      {loading ? <p className="trader-dim">저장된 채점 회차 조회 중…</p> : null}
      {!loading && markets.length === 0 && !error ? <p className="trader-dim">저장된 채점 회차가 없습니다.</p> : null}
      <div className="trader-score-markets">
        {markets.map((item) => (
          <RunCard key={item.market} data={item} onSelect={selectRun} loading={loadingMarket === item.market} />
        ))}
      </div>
    </section>
  );
}

