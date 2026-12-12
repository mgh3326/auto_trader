"""Markdown tables from a results file (hk 8846). Formatting only.

Every number comes from the results JSON; this module never decides a verdict.
"""

from __future__ import annotations

from typing import Any

from . import config as C

ARM_KO = {"F": "피보나치 F", "C": "대조 C", "P": "무작위 P"}
VERDICT_KO = {
    "SUPPORTED": "SUPPORTED (피보나치가 더 자주 반응)",
    "OPPOSITE": "OPPOSITE (대조 비율이 더 자주 반응)",
    "NO_DIFFERENCE": "NO_DIFFERENCE (차이가 ±2%p 안)",
    "INCONCLUSIVE": "INCONCLUSIVE (판정 불가)",
    "INSUFFICIENT_SAMPLE": "INSUFFICIENT_SAMPLE (표본 부족)",
}


def pct(x: float | None, digits: int = 1, sign: bool = False) -> str:
    if x is None:
        return "—"
    return f"{x * 100:{'+' if sign else ''}.{digits}f}%"


def ci(pair: list | None, digits: int = 1, sign: bool = True) -> str:
    if not pair or pair[0] is None or pair[1] is None:
        return "—"
    return f"[{pair[0] * 100:{'+' if sign else ''}.{digits}f}, {pair[1] * 100:{'+' if sign else ''}.{digits}f}]%p"


def num(x: float | None, digits: int = 3) -> str:
    return "—" if x is None else f"{x:+.{digits}f}"


def headline_table(res: dict[str, Any]) -> list[str]:
    lines = [
        "| 봉 | 레그 | 이벤트 F / C / P | F 반응률 | C 반응률 | P 반응률 | F−C (97.5% 구간) | 깊이 보정 F−C (97.5% 구간) | 판정 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for tf in C.TIMEFRAMES:
        r = res[tf]
        main = r["primary_leg_clustered"]
        pt, interval = main["point"], main["ci"]
        mix = r["outcome_mix"]
        n = {a: sum(mix[a].values()) for a in C.ARMS}
        lines.append(
            f"| {tf} | {r['legs']} | {n['F']} / {n['C']} / {n['P']} | {pct(pt['rate_F'])} | "
            f"{pct(pt['rate_C'])} | {pct(pt['rate_P'])} | {pct(pt['D'], sign=True)} {ci(interval['D'])} | "
            f"{pct(pt['D_adj'], sign=True)} {ci(interval['D_adj'])} | {VERDICT_KO[r['verdict']]} |"
        )
    return lines


def robustness_table(res: dict[str, Any]) -> list[str]:
    lines = [
        "| 봉 | F−C 레그 군집 | F−C 주(週) 군집 | F−P (보정 전, 레그 군집) | P 기울기 (반응률/비율) | ATR 정규화 순방향 수익 F−C |",
        "|---|---|---|---|---|---|",
    ]
    for tf in C.TIMEFRAMES:
        r = res[tf]
        a, w = r["primary_leg_clustered"], r["robustness_week_clustered"]
        lines.append(
            f"| {tf} | {pct(a['point']['D'], sign=True)} {ci(a['ci']['D'])} | "
            f"{pct(w['point']['D'], sign=True)} {ci(w['ci']['D'])} | "
            f"{pct(a['point']['F_minus_P'], sign=True)} {ci(a['ci']['F_minus_P'])} | "
            f"{num(a['point']['slope_P'])} {_raw_ci(a['ci']['slope_P'])} | "
            f"{num(a['point']['fwd_diff'])} ATR {_raw_ci(a['ci']['fwd_diff'])} |"
        )
    return lines


def _raw_ci(pair: list | None) -> str:
    if not pair or pair[0] is None:
        return ""
    return f"[{pair[0]:+.3f}, {pair[1]:+.3f}]"


def per_ratio_table(res: dict[str, Any], tf: str) -> list[str]:
    lines = [
        f"**{tf}** — 비율별 반응률 (이벤트는 레그가 겹쳐 서로 독립이 아님; 구간 없음)",
        "",
        "| 팔 | 비율 | 이벤트 | 반응 | 이탈 | 무반응 | 모호 | 반응률 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in res[tf]["per_ratio"]:
        lines.append(
            f"| {row['arm']} | {row['ratio']} | {row['events']} | {row['reaction']} | {row['break']} | "
            f"{row['none']} | {row['ambiguous']} | {pct(row['rate'])} |"
        )
    return lines


def per_symbol_table(res: dict[str, Any], tf: str) -> list[str]:
    lines = [
        f"**{tf}** — 심볼별",
        "",
        "| 심볼 | 레그 | F 반응률 | C 반응률 | P 반응률 | F−C (97.5% 구간) |",
        "|---|---|---|---|---|---|",
    ]
    for sym in C.SYMBOLS:
        s = res[tf]["per_symbol"][sym]
        pt, interval = s["point"], s["ci"]
        lines.append(
            f"| {sym} | {s['legs']} | {pct(pt['rate_F'])} | {pct(pt['rate_C'])} | {pct(pt['rate_P'])} | "
            f"{pct(pt['D'], sign=True)} {ci(interval['D'])} |"
        )
    return lines


def window_block(res: dict[str, Any]) -> str:
    out = [
        "#### 요약표",
        "",
        *headline_table(res),
        "",
        "#### 보조 지표",
        "",
        *robustness_table(res),
        "",
    ]
    for tf in C.TIMEFRAMES:
        out += per_symbol_table(res, tf) + [""]
    for tf in C.TIMEFRAMES:
        out += per_ratio_table(res, tf) + [""]
    return "\n".join(out)
