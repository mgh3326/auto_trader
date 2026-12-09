"""Driver: ``python -m research.upbit_data_recon.run --data DIR --out aggregates.json``.

``DIR`` holds ``pub/`` (public REST pulls), ``raw/`` (per-file recording
aggregates from the read-only pi scan), ``db_1m.psv``, ``db_1d.psv`` and
``notices.psv`` (read-only SELECT dumps). Nothing here writes anywhere but
``--out``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np

from . import auxtest as A
from . import quantus as Q
from . import recon as R
from .load import (
    CUTOFF,
    MARKETS,
    RECORDED,
    WINDOW_START,
    load_at_1d,
    load_at_1m,
    load_notices,
    load_recording,
    load_rest,
    load_rest_days,
    parse_utc,
    recording_candles,
)

LATE_SECONDS = 300
ASOF = date(2026, 12, 8)


def _spans_out(
    parts: list[tuple[R.Span, str, str]], rest: dict[int, Any], rec: Any = None
) -> list[dict[str, Any]]:
    out = []
    for span, reason, detail in parts:
        in_rest = [m for m in range(span.first, span.last + 1) if m in rest]
        out.append(
            {
                "span": R.span_label(span),
                "minutes": span.minutes,
                "rest_trade_minutes": len(in_rest),
                "rest_volume": str(sum((rest[m][4] for m in in_rest), Decimal(0))),
                "records_present": sum(
                    rec.ob_count.get(m, 0)
                    + (rec.trades[m][0] if m in rec.trades else 0)
                    for m in range(span.first, span.last + 1)
                )
                if rec
                else 0,
                "reason": reason,
                "detail": detail,
            }
        )
    return out


def _summarise(spans: list[dict[str, Any]], top: int = 200) -> dict[str, Any]:
    by_reason: dict[str, dict[str, int]] = {}
    for s in spans:
        slot = by_reason.setdefault(
            s["reason"], {"spans": 0, "minutes": 0, "rest_trade_minutes": 0}
        )
        slot["spans"] += 1
        slot["minutes"] += s["minutes"]
        slot["rest_trade_minutes"] += s["rest_trade_minutes"]
    big = sorted(spans, key=lambda s: -s["minutes"])[:top]
    return {"by_reason": by_reason, "largest": big, "span_count": len(spans)}


def gap_tables(data: Path, at_dir: Path | None = None) -> dict[str, Any]:
    pub, raw = data / "pub", data / "raw"
    at = load_at_1m((at_dir or data) / "db_1m.psv")
    out: dict[str, Any] = {}
    for market in MARKETS:
        rest = {
            m: c
            for m, c in load_rest(pub, market, "1m").items()
            if WINDOW_START <= m < CUTOFF
        }
        window = CUTOFF - WINDOW_START
        entry: dict[str, Any] = {
            "window_minutes": window,
            "rest_trade_minutes": len(rest),
            "no_trade_minutes": window - len(rest),
        }
        # AT 1m
        a = at.get(market)
        a_min = {m for m in (a.candles if a else {}) if m < CUTOFF}
        started = min(a_min) if a_min else None
        miss = R.missing_spans(rest.keys(), a_min, bridge_unexpected=True)
        parts = [p for s in miss for p in R.explain_store_span(s, started)]
        late_set = {
            m
            for m in a_min
            if a and a.ingest_lag[m] > LATE_SECONDS and m >= (started or 0) + 60
        }
        late = R.missing_spans(
            rest.keys(), rest.keys() - late_set, bridge_unexpected=True
        )
        late_parts = [
            (
                s,
                "late_backfill_ingested_after_gap",
                "present now, ingested >5 min after the minute closed",
            )
            for s in late
        ]
        entry["at_1m"] = {
            "first_minute": R.minute_iso(started) if started else None,
            "present": len(a_min),
            "present_not_in_rest": len(a_min - rest.keys()),
            "missing_vs_rest": len(rest.keys() - a_min),  # REST candles AT lacks
            "missing_elapsed_minutes": sum(s.minutes for s in miss),
            "gap_spans": _summarise(_spans_out(parts, rest)),
            "late_ingested": {
                "candles": len(late_set & rest.keys()),  # REST candles ingested late
                "elapsed_minutes": sum(s.minutes for s in late),
                "spans": _summarise(_spans_out(late_parts, rest), top=200),
                "lag_p50_s": float(np.percentile([a.ingest_lag[m] for m in a_min], 50))
                if a
                else None,
                "lag_p95_s": float(np.percentile([a.ingest_lag[m] for m in a_min], 95))
                if a
                else None,
            },
        }
        # recording
        rec = load_recording(raw, market) if market in RECORDED else None
        if rec is None or rec.started is None:
            span_all = R.Span(WINDOW_START, CUTOFF - 1)
            entry["recording"] = {
                "files": 0,
                "trades": _summarise(
                    _spans_out(
                        [
                            (
                                R.Span(min(rest), max(rest)),
                                R.NO_RECORDING,
                                "no recording files exist for this symbol",
                            )
                        ],
                        rest,
                    )
                ),
                "orderbook": _summarise(
                    _spans_out(
                        [
                            (
                                span_all,
                                R.NO_RECORDING,
                                "no recording files exist for this symbol",
                            )
                        ],
                        rest,
                    )
                ),
            }
        else:
            stops = R.restarts(rec.events, CUTOFF, WINDOW_START)
            t_present = {m for m in rec.trades if m < CUTOFF}
            t_parts = [
                p
                for s in R.missing_spans(rest.keys(), t_present, bridge_unexpected=True)
                for p in R.explain_recording_span(s, rec.started, CUTOFF, stops)
            ]
            ob_present = {m for m, n in rec.ob_count.items() if n > 0 and m < CUTOFF}
            ob_exp = range(WINDOW_START, CUTOFF)
            ob_parts = [
                p
                for s in R.missing_spans(ob_exp, ob_present)
                for p in R.explain_recording_span(s, rec.started, CUTOFF, stops)
            ]
            vol_total = sum((c[4] for c in rest.values()), Decimal(0))
            vol_lost = sum((rest[m][4] for m in rest if m not in t_present), Decimal(0))
            vol_total_post = sum(
                (c[4] for m, c in rest.items() if m >= rec.started), Decimal(0)
            )
            vol_lost_post = sum(
                (rest[m][4] for m in rest if m not in t_present and m >= rec.started),
                Decimal(0),
            )
            entry["recording"] = {
                "files": rec.files,
                "started": R.minute_iso(rec.started),
                "kinds": rec.kinds,
                "dup_trades": rec.dup_trades,
                "gap_records": len(stops),
                "gap_record_reasons": dict(Counter(r.reason for r in stops)),
                "episodes": [
                    {
                        "span": R.span_label(R.Span(e.start, e.end)),
                        "window_minutes": e.end - e.start + 1,
                        "dark_orderbook_minutes": sum(
                            1
                            for m in range(e.start, e.end + 1)
                            if rec.ob_count.get(m, 0) == 0
                        ),
                        "reasons": e.reason,
                    }
                    for e in R.episodes(stops)
                    if e.end - e.start >= 1
                ],
                "episode_count": len(R.episodes(stops)),
                "episode_dark_orderbook_minutes": sum(
                    1
                    for e in R.episodes(stops)
                    for m in range(e.start, e.end + 1)
                    if rec.ob_count.get(m, 0) == 0
                ),
                "trade_minutes_present": len(t_present),
                "trade_minutes_in_rest_only": len(rest.keys() - t_present),
                "trade_minutes_not_in_rest": len(t_present - rest.keys()),
                "rest_volume_share_in_missing_trade_minutes_post_start": float(
                    vol_lost_post / vol_total_post
                )
                if vol_total_post
                else None,
                "rest_volume_share_in_missing_trade_minutes": float(
                    vol_lost / vol_total
                )
                if vol_total
                else None,
                "trades": _summarise(_spans_out(t_parts, rest, rec)),
                "orderbook": _summarise(_spans_out(ob_parts, rest, rec)),
                "daily_boundary": _boundary_outage(stops),
            }
        out[market] = entry
    return out


def _boundary_outage(stops: list[R.Restart]) -> dict[str, Any]:
    """Short restart episodes starting 00:00-00:11 UTC (09:00-09:11 KST, the daily bar roll).

    Retry records are merged into episodes first, so each UTC date counts once."""
    hits = [
        e
        for e in R.episodes(stops)
        if e.start % 1440 < 12 and e.end - e.start + 1 <= 30
    ]
    dates = sorted({R.minute_iso(e.start)[:10] for e in hits})
    windows = sorted(e.end - e.start + 1 for e in hits)
    return {
        "dates_with_boundary_episode": len(dates),
        "dates": dates,
        "window_minutes_p50": float(np.median(windows)) if windows else None,
        "window_minutes_max": max(windows) if windows else None,
    }


def agreement(data: Path, at_dir: Path | None = None) -> dict[str, Any]:
    pub, raw = data / "pub", data / "raw"
    at = load_at_1m((at_dir or data) / "db_1m.psv")
    at1d = load_at_1d((at_dir or data) / "db_1d.psv")
    out: dict[str, Any] = {}
    for market in MARKETS:
        r1 = {m: c for m, c in load_rest(pub, market, "1m").items() if m < CUTOFF}
        r15 = {m: c for m, c in load_rest(pub, market, "15m").items() if m < CUTOFF}
        agg15 = R.aggregate(r1, 15)
        e: dict[str, Any] = {
            "rest15_vs_rest1m_aggregated": R.compare_candles(
                r15, {m: c for m, c in agg15.items() if m in r15}
            )
        }
        if market in at:
            e["at1m_vs_rest1m"] = R.compare_candles(
                r1, {m: c for m, c in at[market].candles.items() if m < CUTOFF}
            )
        if market in RECORDED:
            rec = load_recording(raw, market)
            rc = recording_candles(rec)
            tol = Decimal("0.00000005")
            e["recording_trades_vs_rest1m"] = R.compare_candles(
                r1, rc, volume_tolerance=tol
            )
            bad = R.mismatch_minutes(r1, rc, volume_tolerance=tol)
            any_bad = set().union(*bad.values())
            dark = set(range(WINDOW_START, CUTOFF)) - {
                m for m, n in rec.ob_count.items() if n > 0
            }
            near = {m for m in any_bad if {m - 1, m, m + 1} & dark}
            e["recording_price_compare_excludes"] = {
                "sealed_window_counts_only_trade_minutes": sum(
                    1
                    for m, v in rec.trades.items()
                    if v[1] is None and WINDOW_START <= m < CUTOFF
                ),
                "compared_minutes": len(rec.trades.keys() & r1.keys() & rc.keys()),
            }
            e["recording_mismatch_minutes"] = {
                "any_field": len(any_bad),
                "next_to_a_dark_orderbook_minute": len(near),
                "elsewhere": len(any_bad - near),
            }
        # daily: REST day vs REST 1m sum on UTC days fully covered, and AT 1d vs REST 1d
        days = {r["candle_date_time_utc"][:10]: r for r in load_rest_days(pub, market)}
        agg_day = R.aggregate(r1, 1440)
        by_day = {
            datetime.fromtimestamp(m * 60, UTC).date().isoformat(): c
            for m, c in agg_day.items()
        }
        rest_day = {
            d: R.candle_from_rest(days[d])
            for d in days
            if "2026-11-16" <= d <= "2026-12-08"
        }
        e["rest_day_vs_rest1m_aggregated"] = _compare_days(rest_day, by_day)
        if market in at1d:
            e["at1d_vs_rest_day"] = _compare_days(
                rest_day, {d: v[:4] + (v[4],) for d, v in at1d[market].items()}
            )
        out[market] = e
    return out


def _compare_days(a: dict[str, Any], b: dict[str, Any]) -> dict[str, int]:
    keys = sorted(set(a) & set(b))
    idx = {k: i for i, k in enumerate(keys)}
    return R.compare_candles(
        {idx[k]: a[k] for k in keys},
        {idx[k]: b[k] for k in keys},
        volume_tolerance=Decimal("0.0001"),
    )


def quantus_alignment(data: Path) -> dict[str, Any]:
    pub = data / "pub"
    rows = load_rest_days(pub, "KRW-BTC")
    bars = Q.closed_bars(rows, ASOF)
    hist = {d: v for d, v in bars.items() if d >= "2026-04-03"}
    cl_all, cl = Q.closes(bars), Q.closes(hist)
    lows = [(float(hist[d]["low_price"]), d) for d in hist]
    highs = [(float(hist[d]["high_price"]), d) for d in hist]
    asof_close = cl[-1]
    r1 = load_rest(pub, "KRW-BTC", "1m")
    day_end = int(datetime(2026, 12, 9, tzinfo=UTC).timestamp()) // 60
    nxt = load_rest_days(pub, "KRW-BTC")
    d09 = next(r for r in nxt if r["candle_date_time_utc"].startswith("2026-12-09"))
    low_day = bars["2026-12-05"]
    low_minute = [
        m
        for m, c in r1.items()
        if m // 1440 == int(datetime(2026, 12, 5, tzinfo=UTC).timestamp()) // 86400
        and c[2] == Decimal(str(low_day["low_price"]))
    ]
    pos_pct = [(-37.7, "1m"), (-40.0, "3m"), (-31.1, "6m")]
    return {
        "asof_bar": ASOF.isoformat(),
        "close": asof_close,
        "change_rate_upbit": bars[ASOF.isoformat()]["change_rate"],
        "history_start_quantus": "2026-04-03",
        "bars_since_history_start": len(hist),
        "bars_available_from_upbit": len(bars),
        "range_low": min(lows),
        "range_high": max(highs),
        "range_high_if_full_upbit_history": max(
            (float(b["high_price"]), d) for d, b in bars.items()
        ),
        "drop_vs_range_high": asof_close / max(highs)[0] - 1,
        "drop_vs_highest_close": Q.drawdown_from_peak(cl)[0],
        "deepest_close_drawdown": Q.drawdown_from_peak(cl)[1],
        "vol365_log_sample": Q.annualised_vol(cl),
        "vol365_simple_sample": Q.annualised_vol(cl, log=False),
        "calendar_month_returns_pct": {
            f"{m}m": round(
                (
                    (
                        asof_close
                        / float(
                            bars[Q.calendar_month_back(ASOF, m).isoformat()][
                                "trade_price"
                            ]
                        )
                    )
                    - 1
                )
                * 100,
                2,
            )
            for m in (1, 3, 6)
        },
        "matching_bar_lookbacks": {
            label: Q.matching_lookbacks(cl_all, tgt) for tgt, label in pos_pct
        },
        "rsi14": {
            "wilder_sma_seed_since_04_03": Q.rsi_wilder_sma_seed(cl),
            "wilder_sma_seed_full_history": Q.rsi_wilder_sma_seed(cl_all),
            "at_ewm_since_04_03": Q.rsi_ewm_style(cl),
            "at_ewm_full_history": Q.rsi_ewm_style(cl_all),
        },
        "low_minute_check": {
            "daily_low": low_day["low_price"],
            "rest_1m_minutes_with_that_low": [R.minute_iso(m) for m in low_minute],
            "source": "public Upbit REST day and 1m bars only (the recorder is not read: 12-05 is inside the hk 6024 sealed window)",
        },
        "close_at_0900_kst": {
            "daily_close_1208": bars["2026-12-08"]["trade_price"],
            "last_1m_of_bar": {
                "minute": R.minute_iso(day_end - 1),
                "close": str(r1[day_end - 1][3]) if day_end - 1 in r1 else None,
            },
            "first_1m_of_next_bar_open": str(r1[day_end][0]) if day_end in r1 else None,
            "next_day_open": d09["opening_price"],
        },
        "live_vs_bar": {
            "last_rest_1m_before_cutoff": {
                "minute": R.minute_iso(CUTOFF - 1),
                "close": str(r1[CUTOFF - 1][3]) if CUTOFF - 1 in r1 else None,
            }
        },
        "volume_surge_last_60_days": _surge_table(hist),
    }


def _surge_table(hist: dict[str, Any]) -> dict[str, int]:
    days = sorted(hist)
    base = [float(hist[d]["candle_acc_trade_volume"]) for d in days]
    quote = [float(hist[d]["candle_acc_trade_price"]) for d in days]
    out: dict[str, int] = {}
    for label, series in (("base_volume", base), ("quote_volume", quote)):
        for incl in (False, True):
            flagged = sum(
                Q.volume_surge(series[: i + 1], include_today=incl)
                for i in range(len(series) - 60, len(series))
            )
            out[f"{label}_today_{'in' if incl else 'out_of'}_mean"] = flagged
    return out


def point_in_time_notices(notices: list[dict], cutoff_ts: int) -> list[dict]:
    """Upbit notices received within an hour of their provider time, frozen at the
    study cutoff (nothing created or received after it, so a shift cannot pull a
    post-cutoff notice into the window)."""
    return [
        n
        for n in notices
        if n["source"] == "upbit_notice"
        and n["first_rx"]
        and parse_utc(n["first_rx"]).timestamp() < cutoff_ts
        and parse_utc(n["provider_created"]).timestamp() < cutoff_ts
        and (
            parse_utc(n["first_rx"]) - parse_utc(n["provider_created"])
        ).total_seconds()
        <= 3600
    ]


def aux_inputs(
    data: Path, notice_shift_days: int = 0, at_dir: Path | None = None
) -> dict[str, Any]:
    pub = data / "pub"
    t0 = int(datetime(2026, 11, 16, tzinfo=UTC).timestamp())
    t1 = CUTOFF * 60
    slots = np.arange(t0, t1, A.BAR)
    notices = load_notices((at_dir or data) / "notices.psv")
    # Only notices first received within an hour of their provider time count as
    # point-in-time; the rest were back-filled by a later collection run.
    up_notices = point_in_time_notices(notices, CUTOFF * 60)
    shift = notice_shift_days * 86400
    rx = [parse_utc(n["first_rx"]).timestamp() + shift for n in up_notices]
    pair_to_bin = {m: m.replace("KRW-", "") + "USDT" for m in MARKETS}
    cols: dict[str, list[np.ndarray]] = {}
    times, syms = [], []
    filled_slots = {}
    for market in MARKETS:
        r15 = {
            rest["candle_date_time_utc"]: rest
            for rest in json.loads((pub / f"{market}.15m.json").read_text())
        }
        close = np.full(len(slots), np.nan)
        high, low, vol = (
            np.zeros(len(slots)),
            np.zeros(len(slots)),
            np.zeros(len(slots)),
        )
        filled = 0
        for i, s in enumerate(slots):
            key = datetime.fromtimestamp(int(s), UTC).strftime("%Y-%m-%dT%H:%M:%S")
            row = r15.get(key)
            if row:
                close[i], high[i], low[i], vol[i] = (
                    float(row["trade_price"]),
                    float(row["high_price"]),
                    float(row["low_price"]),
                    float(row["candle_acc_trade_volume"]),
                )
            elif i > 0 and not np.isnan(close[i - 1]):
                close[i] = high[i] = low[i] = close[i - 1]
                filled += 1
        filled_slots[market] = filled
        sym = pair_to_bin[market]
        bk = json.loads((pub / f"{sym}.bk15m.json").read_text())
        bclose_map = {int(k[0]) // 1000: float(k[4]) for k in bk}
        bclose = np.array([bclose_map.get(int(s), np.nan) for s in slots])
        oi = {
            int(r["timestamp"]) // 1000: float(r["sumOpenInterest"])
            for r in json.loads((pub / f"{sym}.oi1h.json").read_text())
        }
        oi_t, oi_v = sorted(oi), [oi[k] for k in sorted(oi)]
        fund = json.loads((pub / f"{sym}.funding.json").read_text())
        f_t = [int(r["fundingTime"]) // 1000 for r in fund]
        f_v = [float(r["fundingRate"]) for r in fund]
        at_close = slots + A.BAR  # features at the bar close
        r15m = A.trailing_return(close, 1)
        volr = np.log1p(vol) - np.log1p(
            np.array(
                [
                    vol[max(0, i - 96) : i].mean() if i else np.nan
                    for i in range(len(vol))
                ]
            )
        )
        oi_now = A.asof_values(oi_t, oi_v, at_close, max_age=3600 + A.BAR)
        oi_1h = A.asof_values(oi_t, oi_v, at_close - 3600, max_age=3600 + A.BAR)
        oi_4h = A.asof_values(oi_t, oi_v, at_close - 4 * 3600, max_age=3600 + A.BAR)
        f_last = A.asof_values(f_t, f_v, at_close, max_age=9 * 3600)
        cm = {
            "u_r15": r15m,
            "u_r1h": A.trailing_return(close, 4),
            "u_r4h": A.trailing_return(close, 16),
            "u_rv2h": A.rolling_std(r15m, 8),
            "u_volratio": volr,
            "b_r15": A.trailing_return(bclose, 1),
            "b_r1h": A.trailing_return(bclose, 4),
            "b_r4h": A.trailing_return(bclose, 16),
            "oi_chg_1h": np.log(oi_now / oi_1h),
            "oi_chg_4h": np.log(oi_now / oi_4h),
            "funding": f_last,
            "n_all_1h": A.count_before(rx, at_close, 3600),
            "n_all_24h": A.count_before(rx, at_close, 86400),
            "fwd_ret": A.forward_return(close, 4),
            "fwd_range": A.forward_range(high, low, close, 4),
        }
        for k, v in cm.items():
            cols.setdefault(k, []).append(v)
        times.append(at_close)
        syms.extend([market] * len(slots))
    panel = A.Panel(
        times=np.concatenate(times),
        symbols=np.array(syms),
        columns={k: np.concatenate(v) for k, v in cols.items()},
    )
    return {"panel": panel, "filled_slots": filled_slots, "n_notices_rx": len(rx)}


PRICE_ONLY = ["u_r15", "u_r1h", "u_r4h", "u_rv2h", "u_volratio"]
GROUPS = {
    "binance_drop": ["b_r15", "b_r1h", "b_r4h"],
    "binance_open_interest": ["oi_chg_1h", "oi_chg_4h"],
    "binance_funding": ["funding"],
    "upbit_notices": ["n_all_1h", "n_all_24h"],
}


def aux_results(panel: A.Panel) -> dict[str, Any]:
    def window(start: str) -> A.Panel:
        keep = panel.times >= int(
            datetime.fromisoformat(start).replace(tzinfo=UTC).timestamp()
        )
        return A.Panel(
            panel.times[keep],
            panel.symbols[keep],
            {k: v[keep] for k, v in panel.columns.items()},
        )

    out: dict[str, Any] = {}
    plan = {
        "window_A_from_2026-11-18T10:00Z": (
            "2026-11-18T10:00:00",
            ["binance_drop", "binance_open_interest", "binance_funding"],
        ),
        "window_B_from_2026-11-30T02:00Z": (
            "2026-11-30T02:00:00",
            [
                "binance_drop",
                "binance_open_interest",
                "binance_funding",
                "upbit_notices",
            ],
        ),
    }
    for wname, (start, groups) in plan.items():
        wp = window(start)
        res: dict[str, Any] = {}
        for target in ("fwd_ret", "fwd_range"):
            per = {
                g: A.evaluate_group(wp, target, PRICE_ONLY, GROUPS[g]) for g in groups
            }
            per["all_groups"] = A.evaluate_group(
                wp, target, PRICE_ONLY, [c for g in groups for c in GROUPS[g]]
            )
            res[target] = per
        usable = ~np.isnan(wp.columns["fwd_ret"])
        for n in PRICE_ONLY + sum((GROUPS[g] for g in groups), []):
            usable &= ~np.isnan(wp.columns[n])
        res["rows_usable"] = int(usable.sum())
        out[wname] = res
    out["drop_conditional"] = _drop_conditional(window("2026-11-18T10:00:00"))
    return out


def _drop_conditional(wp: A.Panel, thresh: float = -0.02) -> dict[str, Any]:
    c = wp.columns
    sel = (c["u_r1h"] <= thresh) & ~np.isnan(c["fwd_ret"]) & ~np.isnan(c["b_r1h"])
    both = sel & (c["b_r1h"] <= thresh)
    only = sel & (c["b_r1h"] > thresh)
    rng = np.random.default_rng(8592)
    days = (wp.times // 86400).astype(int)
    ud = np.unique(days[sel])

    def mean_by_day(mask: np.ndarray) -> dict[int, tuple[float, int]]:
        return {
            int(d): (
                float(c["fwd_ret"][mask & (days == d)].sum()),
                int((mask & (days == d)).sum()),
            )
            for d in ud
        }

    mb, mo = mean_by_day(both), mean_by_day(only)
    diffs = []
    for _ in range(2000):
        pick = rng.choice(ud, len(ud))
        sb = sum(mb[int(d)][0] for d in pick)
        nb = sum(mb[int(d)][1] for d in pick)
        so = sum(mo[int(d)][0] for d in pick)
        no = sum(mo[int(d)][1] for d in pick)
        if nb and no:
            diffs.append(sb / nb - so / no)
    return {
        "threshold_log_return_1h": thresh,
        "upbit_drop_rows": int(sel.sum()),
        "binance_also_dropped_rows": int(both.sum()),
        "upbit_only_rows": int(only.sum()),
        "mean_fwd_ret_binance_also_dropped": float(c["fwd_ret"][both].mean())
        if both.any()
        else None,
        "mean_fwd_ret_upbit_only": float(c["fwd_ret"][only].mean())
        if only.any()
        else None,
        "diff_ci95": [
            float(np.quantile(diffs, 0.025)),
            float(np.quantile(diffs, 0.975)),
        ]
        if diffs
        else None,
        "drop_days": int(len(ud)),
    }


def notice_placebo(data: Path, at_dir: Path | None = None) -> dict[str, Any]:
    """Window-B notice group with the notice clock moved by whole days.

    A real notice effect needs the true timing to beat the same notices at the
    wrong time, so a gain that placebo shifts match is not evidence."""
    out: dict[str, Any] = {}
    for k in (-4, -3, -2, -1, 0, 1, 2, 3, 4):
        panel = aux_inputs(data, k, at_dir)["panel"]
        keep = panel.times >= int(datetime(2026, 11, 30, 2, tzinfo=UTC).timestamp())
        wp = A.Panel(
            panel.times[keep],
            panel.symbols[keep],
            {c: v[keep] for c, v in panel.columns.items()},
        )
        out[str(k)] = {
            t: A.evaluate_group(wp, t, PRICE_ONLY, GROUPS["upbit_notices"])
            for t in ("fwd_ret", "fwd_range")
        }
    return out


def resolve_at_dir(data: Path) -> Path:
    """The AT snapshot generation to read: the `at/current` pointer resolved once, or the
    legacy flat layout only when no pointer exists. A pointer that does not resolve to a
    directory is an error, never a reason to fall back to stale flat files."""
    pointer = data / "at" / "current"
    if not pointer.is_symlink() and not pointer.exists():
        return data
    resolved = pointer.resolve()
    if not resolved.is_dir():
        raise SystemExit(
            f"AT snapshot pointer {pointer} does not resolve to a directory"
        )
    return resolved


def input_manifest(data: Path, at_dir: Path | None = None) -> dict[str, str]:
    out = {}
    for p in sorted((data / "pub").glob("*.json")):
        out[f"pub/{p.name}"] = hashlib.sha256(p.read_bytes()).hexdigest()
    for name in ("db_1m.psv", "db_1d.psv", "notices.psv"):
        out[name] = hashlib.sha256(((at_dir or data) / name).read_bytes()).hexdigest()
    raw = sorted((data / "raw").glob("*.KRW-*.json"))
    out[f"raw/({len(raw)} files)"] = hashlib.sha256(
        b"".join(p.read_bytes() for p in raw)
    ).hexdigest()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument(
        "--skip", nargs="*", default=[], choices=["gaps", "agree", "quantus", "aux"]
    )
    args = ap.parse_args()
    # resolve the AT snapshot generation once; everything below reads (and hashes) it
    at_dir = resolve_at_dir(args.data)
    res: dict[str, Any] = {
        "window": "2026-11-16T00:00Z..2026-12-09T05:00Z",
        "inputs_sha256": input_manifest(args.data, at_dir),
    }
    if "gaps" not in args.skip:
        res["gaps"] = gap_tables(args.data, at_dir)
    if "agree" not in args.skip:
        res["agreement"] = agreement(args.data, at_dir)
    if "quantus" not in args.skip:
        res["quantus"] = quantus_alignment(args.data)
    if "aux" not in args.skip:
        built = aux_inputs(args.data, 0, at_dir)
        placebo = notice_placebo(args.data, at_dir)
        res["aux"] = {
            "notice_placebo_shift_days": placebo,
            "filled_slots": built["filled_slots"],
            "upbit_notices_received_within_1h": built["n_notices_rx"],
            **aux_results(built["panel"]),
        }
    args.out.write_text(json.dumps(res, indent=1, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
