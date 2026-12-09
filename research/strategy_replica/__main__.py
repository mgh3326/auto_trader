"""Run replication against reference captures and external public price files."""

import argparse
import csv
import json
from pathlib import Path

import pandas as pd

from research.strategy_replica.daily import crossover, metrics
from research.strategy_replica.monthly import (
    MACRO_STRATEGIES,
    STRATEGIES,
    Unemployment,
    replay,
)

DAILY_SYMBOLS = {
    "bitcoin": "BTC",
    "nasdaq-100": "QQQ",
    "nvidia": "NVDA",
    "samsung-electronics": "005930",
    "sk-hynix": "000660",
    "tesla": "TSLA",
    "tqqq": "TQQQ",
}


def bars(path: Path) -> pd.DataFrame:
    return pd.read_csv(path, index_col="date", parse_dates=True)[["open", "close"]]


def percentage(text: str) -> float:
    return float(text.replace("−", "-").replace(",", "").rstrip("%")) / 100


def daily(prices: Path, reference: Path) -> None:
    results = json.loads((reference / "public_backtest_results.json").read_text())
    for row in results.values():
        asset, rule = row["slug"].split("/")
        ticker = DAILY_SYMBOLS[asset]
        start, end = row["period"].split(" ~ ")
        fast, slow = (50, 200) if rule == "golden-cross" else (1, 20)
        fee = percentage(row["fee"])
        adjusted = prices / f"{ticker}-dividends.csv"
        raw = prices / f"{ticker}-splits.csv"
        selected = prices / "BTC.csv" if ticker == "BTC" else adjusted
        frame = bars(selected).loc[start:end]
        run = crossover(frame, fast, slow, fee)
        close_fill = crossover(frame.assign(open=frame.close), fast, slow, fee)
        split_only = (
            crossover(bars(raw).loc[start:end], fast, slow, fee)
            if raw.exists()
            else None
        )
        alternative = prices / f"{ticker}.csv"
        alternative_cagr = None
        alternative_close_cagr = None
        if alternative.exists() and alternative != selected:
            alt = bars(alternative).loc[start:end]
            # The older Samsung segment contains a split discontinuity.
            # Compare providers on the primary feed's dates.
            if ticker == "005930":
                alt = alt.loc[frame.index[0] :]
            alternative_cagr = metrics(crossover(alt, fast, slow, fee).nav)[1]
            alternative_close_cagr = metrics(
                crossover(alt.assign(open=alt.close), fast, slow, fee).nav
            )[1]
        print(
            json.dumps(
                {
                    "case": row["slug"],
                    "source_start": str(frame.index[0].date()),
                    "source_end": str(frame.index[-1].date()),
                    "archive": [
                        percentage(row[k]) for k in ("cum_return", "cagr", "mdd")
                    ],
                    "replay": metrics(run.nav),
                    "buys": run.buys,
                    "sells": run.sells,
                    "alternate_source_cagr": alternative_cagr,
                    "alternate_source_next_close_cagr": alternative_close_cagr,
                    "next_close_cagr": metrics(close_fill.nav)[1],
                    "split_only_cagr": metrics(split_only.nav)[1]
                    if split_only
                    else None,
                }
            )
        )


def read_heatmap(rows: list[list[str]]) -> pd.Series:
    header = ["연도", *(f"{m} 월" for m in range(1, 13)), "EOY"]
    first = rows.index(header) + 1
    months = {}
    for row in rows[first:]:
        if not row or len(row) != len(header) or not row[0].isdigit():
            break
        for month, value in enumerate(row[1:13], start=1):
            months[pd.Period(year=int(row[0]), month=month, freq="M")] = percentage(
                value
            )
    return pd.Series(months, name="quantus", dtype=float)


def monthly(prices: Path, reference: Path, output: Path) -> None:
    tickers = sorted(
        {t for s in STRATEGIES.values() for t in s.tickers}
        | {t for tickers, _ in MACRO_STRATEGIES.values() for t in tickers}
    )
    frame = pd.concat(
        {t: bars(prices / f"{t}-dividends.csv").close for t in tickers},
        axis=1,
        sort=True,
    )
    fx = pd.read_csv(
        prices / "USDKRW.csv", index_col="observation_date", parse_dates=True
    )["DEXKOUS"].dropna()
    macro = pd.read_csv(prices / "UNRATE.csv", parse_dates=["signal"])
    unemployment = {
        r.signal: Unemployment(r.last, r.mean13, r.lag12)
        for r in macro.itertuples(index=False)
    }
    reports = json.loads((reference / "strategy_report_tables.json").read_text())
    with (reference / "strategy_reports_summary.csv").open() as source:
        periods = {
            r["slug"]: (pd.Timestamp(r["start"]), pd.Timestamp(r["end"]))
            for r in csv.DictReader(source)
        }
    output.mkdir(parents=True, exist_ok=True)
    for slug in (*STRATEGIES, *MACRO_STRATEGIES):
        start, end = periods[slug]
        nav, audit = replay(frame, slug, start, end, unemployment)
        fx_at_close = fx.reindex(
            nav.index, method="ffill", tolerance=pd.Timedelta(days=5)
        )
        if fx_at_close.isna().any():
            raise ValueError(f"incomplete exchange rates for {slug}")
        values = pd.DataFrame(
            {
                "usd": nav,
                "replica": nav * (fx_at_close / fx_at_close.iloc[0]),
                "fx": fx_at_close / fx_at_close.iloc[0],
            }
        )
        end_nav = values.groupby(nav.index.to_period("M")).last()
        returns = end_nav / end_nav.shift(fill_value=1.0) - 1
        url = f"https://www.quantus.kr/strategies/{slug}/report"
        quantus = read_heatmap(reports[url])
        joined = (
            pd.concat([returns, quantus], axis=1)
            .sort_index()
            .loc[start.to_period("M") : end.to_period("M")]
        )
        joined["difference"] = joined.replica - joined.quantus
        joined["comparable"] = (
            (joined.index > nav.index[0].to_period("M"))
            & (joined.index < end.to_period("M"))
            & joined.difference.notna()
        )
        joined.to_csv(output / f"{slug}.csv", index_label="month")
        pairs = joined.loc[joined.comparable]
        worst = pairs.difference.abs().nlargest(3).index
        holdings = {r["trade"].to_period("M"): r["weights"] for r in audit}
        print(
            json.dumps(
                {
                    "strategy": slug,
                    "first_trade": str(nav.index[0].date()),
                    "months": len(pairs),
                    "correlation": pairs.replica.corr(pairs.quantus),
                    "usd_correlation": pairs.usd.corr(pairs.quantus),
                    "usd_monthly_tracking_error": (pairs.usd - pairs.quantus).std(
                        ddof=1
                    ),
                    "monthly_tracking_error": pairs.difference.std(ddof=1),
                    "worst": [
                        {
                            "month": str(m),
                            "replay": pairs.replica[m],
                            "archive": pairs.quantus[m],
                            "usd": pairs.usd[m],
                            "fx": pairs.fx[m],
                            "new_target": holdings.get(m),
                            "previous_target": holdings.get(m - 1),
                        }
                        for m in worst
                    ],
                }
            )
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    for mode in ("daily", "monthly"):
        command = commands.add_parser(mode)
        command.add_argument("prices", type=Path)
        command.add_argument("reference", type=Path)
        if mode == "monthly":
            command.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.mode == "daily":
        daily(args.prices, args.reference)
    else:
        monthly(args.prices, args.reference, args.output)


if __name__ == "__main__":
    main()
