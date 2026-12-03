"""Markdown report. Aggregates only: no symbol, listing or per-signal value."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

import pandas as pd

from research.kr_swing import config as C
from research.kr_swing.replay import SplitResult
from research.kr_swing.summary import entry_table, horizon_table, touch_table

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = REPO_ROOT / "research/experiments/manifests/hk-8230-kr-swing-200d.json"
EXPLORATION_REPORT = "hk-8230-kr-swing-200d.md"
# r1 (the first diagnostic report, look seq 1) is frozen and superseded.
DIAGNOSTIC_REPORT = "hk-8230-kr-swing-200d-diagnostic-r2.md"
SUPERSEDED_DIAGNOSTIC = "hk-8230-kr-swing-200d-diagnostic.md"

# Verbatim from research/kr_corpus/README.md "Critical consumer warning".
CORPUS_DISCLOSURE = """\
OHLC 트리거 로직(스탑·지정가·돌파)은 이 corpus 에서 낙관/비관 어느 쪽으로든 왜곡된다.

The overall backtest-bias risk is MEDIUM.  It is HIGH for OHLC-triggered
logic, including stop-loss and limit-fill simulation, high/low breakout
triggers, intraday-range features, and gap features.  The omission is
directional rather than random.  A close-to-close backtest that bridges a
missing session can capture less of this effect than OHLC-dependent logic, but
it must still treat the result as conditional on this limitation."""


def canonical_sha256(obj: Any) -> str:
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def manifest_hash(path: Path = MANIFEST_PATH) -> str:
    return canonical_sha256(json.loads(path.read_text(encoding="utf-8")))


def pct(value: float, digits: int = 2) -> str:
    return "n/a" if value is None or math.isnan(value) else f"{value * 100:.{digits}f}%"


def _table(header: list[str], body: list[list[str]]) -> str:
    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join(["---"] * len(header)) + "|",
    ]
    lines += ["| " + " | ".join(row) + " |" for row in body]
    return "\n".join(lines)


def _slices(result: SplitResult) -> dict[str, pd.DataFrame]:
    rows = result.rows
    return {g: rows[rows["group"] == g] if len(rows) else rows for g in C.GROUPS}


def section_close_to_close(result: SplitResult) -> str:
    slices = _slices(result)
    entry = {g: entry_table(df) for g, df in slices.items()}
    horizon = {g: horizon_table(df) for g, df in slices.items()}
    out = [
        f"### {result.name}: signals and next-open entry "
        f"(signal dates {result.first_session}..{result.last_session}, "
        f"{result.n_sessions} sessions)",
        "",
        _table(
            [
                "group",
                "signals",
                "entries",
                "unfilled",
                "unfilled rate",
                "no entry bar",
                "before-entry in-window",
                "listings",
                "dates",
                "mean missing of prior 200",
            ],
            [
                [
                    g,
                    str(e["signals"]),
                    str(e["entries"]),
                    str(e["unfilled"]),
                    pct(e["unfilled_rate"]),
                    str(e["no_entry_bar"]),
                    str(e["in_window_before_entry"]),
                    str(e["distinct_listings"]),
                    str(e["distinct_sessions"]),
                    "n/a"
                    if math.isnan(e["prior_missing_mean"])
                    else f"{e['prior_missing_mean']:.1f}",
                ]
                for g, e in entry.items()
            ],
        ),
        "",
        f"Unfilled = next open above signal close x {C.ENTRY_CAP}; the rate is over "
        "signals that have a confirmed next session. `no entry bar` = the next "
        "session is a no-trade or invalid_ohlc session, or the listing ended.",
        "",
        f"### {result.name}: close-to-close net return, net of "
        f"{C.ROUND_TRIP_COST * 1e4:.0f} bp round trip",
        "",
    ]
    body: list[list[str]] = []
    for g in C.GROUPS:
        for k in C.HORIZONS:
            h = horizon[g][k]
            body.append(
                [
                    g,
                    f"D+{k}",
                    str(h["completed"]),
                    pct(h["mean"]),
                    pct(h["median"]),
                    pct(h["win_rate"], 1),
                    str(h["terminal_settled"]),
                    str(h["in_window"]),
                    str(h["unknown"]),
                ]
            )
    out.append(
        _table(
            [
                "group",
                "horizon",
                "completed n",
                "mean",
                "median",
                "share > 0",
                "of which delist-settled",
                "in-window (apart)",
                "unknown close",
            ],
            body,
        )
    )
    out += [
        "",
        "D+k is the close of session t+k; the entry session t+1 is D+1. In-window "
        f"samples (fewer than {k_max()} sessions left before the split end) are "
        "counted apart and never enter the means.",
    ]
    return "\n".join(out)


def k_max() -> int:
    return max(C.HORIZONS)


def section_ohlc(result: SplitResult) -> str:
    slices = _slices(result)
    touch = {g: touch_table(df) for g, df in slices.items()}
    out = [
        f"### {result.name}: OHLC-triggered first touch "
        f"(target +{C.TARGET * 100:.0f}% / stop -{C.STOP * 100:.0f}% of entry), MFE/MAE",
        "",
        "Rates are over entries with a complete 20-session window. Same-bar "
        "target and stop is `unresolved` (the corpus has no minute bars). "
        "`unknown` = a bar in the window is missing (invalid_ohlc or no-trade) "
        "before a touch could be ruled out.",
        "",
        _table(
            [
                "group",
                "complete windows",
                "target first",
                "stop first",
                "unresolved same-bar",
                "no touch",
                "unknown",
                "MFE mean",
                "MFE median",
                "MAE mean",
                "MAE median",
                "MFE/MAE n",
            ],
            [
                [
                    g,
                    str(t["complete_windows"]),
                    pct(t["target_first"]),
                    pct(t["stop_first"]),
                    pct(t["unresolved_same_bar"]),
                    pct(t["no_touch"]),
                    pct(t["unknown"]),
                    pct(t["mfe_mean"]),
                    pct(t["mfe_median"]),
                    pct(t["mae_mean"]),
                    pct(t["mae_median"]),
                    str(t["mfe_n"]),
                ]
                for g, t in touch.items()
            ],
        ),
        "",
        "In-window entries (window still open at the split end; touches so far, apart):",
        "",
        _table(
            ["group", "entries", "target", "stop", "unresolved", "unknown", "pending"],
            [
                [
                    g,
                    *(
                        str(t["in_window"][k])
                        for k in (
                            "entries",
                            "target",
                            "stop",
                            "unresolved",
                            "unknown",
                            "pending",
                        )
                    ),
                ]
                for g, t in touch.items()
            ],
        ),
        "",
        "Ended entries (the listing was delisted inside the window and the end was "
        "knowable by the window's end or the split cutoff; apart):",
        "",
        _table(
            ["group", "entries", "target", "stop", "unresolved", "unknown", "no touch"],
            [
                [
                    g,
                    *(
                        str(t["ended"][k])
                        for k in (
                            "entries",
                            "target",
                            "stop",
                            "unresolved",
                            "unknown",
                            "ended_no_touch",
                        )
                    ),
                ]
                for g, t in touch.items()
            ],
        ),
    ]
    return "\n".join(out)


def _header(title: str, digest: str, look: str) -> list[str]:
    return [
        f"# {title}",
        "",
        f"Experiment-Manifest-Sha256: {digest}",
        f"Experiment-Test-Look: {look}",
        "",
    ]


def _handling(identity: dict[str, Any]) -> str:
    return "\n".join(
        [
            "## Data, rule and handling statements",
            "",
            f"- data: kr-corpus-v1 main scope via the causal export "
            f"`kr_daily_causal.v1.parquet` sha256 `{identity['parquet_sha256']}`, "
            f"export manifest sha256 `{identity['manifest_sha256']}`; the sealed "
            "holdout 2025-01..2026-07 is not read (the kr-corpus holdout guard runs "
            "before every read and raises).",
            f"- rule `{C.RULE_ID}`: confirmed close > highest high of the prior "
            f"{C.BREAKOUT_LOOKBACK} sessions (at least {C.MIN_PRIOR_HIGHS} known), "
            f"SMA{C.SMA_SHORT} > SMA{C.SMA_MID} > SMA{C.SMA_LONG} on closes through t "
            f"(each window needs {int(C.MIN_SMA_FRACTION * 100)}% known closes), and "
            f"{C.TV_WINDOW}-session median traded value >= "
            f"{C.TV_FLOOR_KRW:,.0f} KRW (known on >= {C.TV_MIN_KNOWN} sessions).",
            "- traded value: the export has no exchange-reported 거래대금, so traded "
            "value is close x volume (a proxy; a no-trade session counts as 0). The "
            "floor is therefore a proxy floor.",
            f"- entry: the next regular-session open, never the signal close; unfilled "
            f"when it opens above signal close x {C.ENTRY_CAP}. Cost "
            f"{C.ROUND_TRIP_COST * 1e4:.0f} bp round trip, once per entered trade.",
            "- delisting: a listing that ends inside the window settles at its last "
            "known close (the payout is an assumption, not a recorded amount; counted "
            "apart as `delist-settled`). A listing with no next session has no entry.",
            "- halts / no-trade: the export marks them `no_trade` (reference close, no "
            "OHLC) and the tradeable-rounding days `invalid_ohlc` (everything unknown). "
            "A signal needs a confirmed bar at t; an unknown bar is never filled.",
            "- corporate actions: prices are the corpus's adjusted series "
            "(`price_mode=adjusted`); no further adjustment is applied.",
            "- groups: B = breakout only on the same dates; B_floor = breakout + "
            "traded-value floor (extra); C = per date as many names as A, by the "
            "product of percentile ranks of the 60-session return and the "
            "20-session median traded value among floor-passing confirmed bars.",
            "- no fitted parameter exists: every number is a pre-registered literal. "
            "Outcomes never read past a split's last session, so no label window "
            "crosses a split boundary (purge/gap).",
        ]
    )


def _disclosure() -> str:
    return "\n".join(
        [
            "## Corpus disclosure (research/kr_corpus/README.md, Critical consumer warning)",
            "",
            *["> " + line if line else ">" for line in CORPUS_DISCLOSURE.splitlines()],
            "",
            "The breakout signal itself uses highs and the target/stop/MFE/MAE use "
            "highs and lows, so the OHLC-triggered section is HIGH risk; the "
            "close-to-close section is conditional on the same limitation. "
            "Tradeable-rounding sessions (invalid_ohlc) are removed from the "
            "corpus; they are 99.99% up-days, so strong closes are missing from "
            "both signals and windows. 99.2% of those exclusions are in 2015-2022, so "
            "the exploration and diagnostic splits are not comparable on this axis. "
            "OHLC-triggered results are not evidence of execution on their own.",
        ]
    )


def exploration_report(
    result: SplitResult, identity: dict[str, Any], digest: str, code: str
) -> str:
    parts = _header(
        "KR swing 200d breakout replay (hk 8230): exploration 2015-2022", digest, "no"
    )
    parts += [
        "## 요약 (한국어)",
        "",
        "한 가지 가격 규칙(200일 신고가 돌파 + 상향 정배열 + 거래대금 하한)을 PIT 패널에서 "
        "다음 시가 진입으로 재생한 탐색(2015-2022) 결과다. 비교군은 B(돌파만)와 C(동수 상대강도×거래대금 순위)다. "
        "판정(verdict)이 아니며, 2023-2024는 별도 진단 보고서, 2025+ 봉인 구간은 읽지 않았다. "
        "OHLC 기반(목표·손절·MFE/MAE) 결과는 corpus 경고 때문에 종가 기준 결과와 분리해 보고한다.",
        "",
        "INTERIM — no verdict. The verdict comes from the forward record (hk 8231), "
        "not from this replay.",
        "",
        f"- code at the run: `{code}`",
        "",
        _handling(identity),
        "",
        _disclosure(),
        "",
        "## Section 1 — close-to-close and next-open entry",
        "",
        section_close_to_close(result),
        "",
        "## Section 2 — OHLC-triggered (separate; HIGH corpus risk)",
        "",
        section_ohlc(result),
        "",
        "## Limits",
        "",
        "- Signals cluster in time (a breakout day lifts many names); n is not an "
        "independent-sample count and no significance test is claimed.",
        "- Group C can overlap A; the overlap is not removed.",
        f"- 2023-2024 diagnostic counts are in `{DIAGNOSTIC_REPORT}` (two looks spent, "
        f"k=2). The first diagnostic report `{SUPERSEDED_DIAGNOSTIC}` is frozen by "
        "its registered look and is superseded: it computed group B on every "
        "breakout date instead of A's dates, so its B and B_floor rows are wrong.",
        "",
    ]
    return "\n".join(parts)


def diagnostic_report(
    result: SplitResult, identity: dict[str, Any], digest: str, code: str
) -> str:
    parts = _header(
        "KR swing 200d breakout replay (hk 8230): diagnostic 2023-2024", digest, "yes"
    )
    parts += [
        "## 요약 (한국어)",
        "",
        "2023-2024 진단 읽기(이미 ROB-1441 감사에서 노출된 구간, 봉인 시험이 아님)다. "
        "탐색 보고서와 같은 규칙·표를 그대로 적용했고 판정이 아니다. 이 읽기는 look 2회째(k=2)이며 "
        "동결된 첫 진단 보고서를 대체한다(첫 보고서는 B를 A와 같은 날짜로 제한하지 않았다).",
        "",
        "INTERIM — no verdict. 2023-2024 was already exposed (ROB-1441 audit); "
        "this is a diagnostic read, not a sealed test. Method, handling and "
        "disclosure are those of `hk-8230-kr-swing-200d.md`. It is the second "
        f"diagnostic read (look seq 2) and supersedes `{SUPERSEDED_DIAGNOSTIC}`, whose "
        "B and B_floor rows used every breakout date rather than A's dates.",
        "",
        f"- code at the run: `{code}`",
        f"- data: parquet sha256 `{identity['parquet_sha256']}`, export manifest "
        f"sha256 `{identity['manifest_sha256']}`; sessions through 2024-12-31 only.",
        "",
        _disclosure(),
        "",
        "## Section 1 — close-to-close and next-open entry",
        "",
        section_close_to_close(result),
        "",
        "## Section 2 — OHLC-triggered (separate; HIGH corpus risk)",
        "",
        section_ohlc(result),
        "",
    ]
    return "\n".join(parts)
