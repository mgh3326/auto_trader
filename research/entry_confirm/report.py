"""Markdown tables from a results file (hk 8853). Formatting only.

Every number comes from the results JSON; this module never decides a verdict.
"""

from __future__ import annotations

from typing import Any

from . import config as C

ARM_KO = {"Tc": "T 보수 (Tc)", "To": "T 낙관 (To)", "K": "K 마감 확인"}
SET_KO = {"F": "피보나치 F", "C": "대조 C"}
VERDICT_KO = {
    "K_BETTER": "K_BETTER (K 가 더 낫다)",
    "T_BETTER": "T_BETTER (T 가 더 낫다)",
    "NO_DIFFERENCE": "NO_DIFFERENCE (차이가 ±0.05R 안)",
    "INCONCLUSIVE": "INCONCLUSIVE (판정 불가)",
    "INSUFFICIENT_SAMPLE": "INSUFFICIENT_SAMPLE (표본 부족)",
}


def pct(x: float | None, digits: int = 1) -> str:
    return "—" if x is None else f"{x * 100:.{digits}f}%"


def r(x: float | None, digits: int = 3) -> str:
    return "—" if x is None else f"{x:+.{digits}f}"


def rci(pair: list | None, digits: int = 3) -> str:
    if not pair or pair[0] is None or pair[1] is None:
        return "—"
    return f"[{pair[0]:+.{digits}f}, {pair[1]:+.{digits}f}]"


def arm_table(tf_res: dict[str, Any], s: str) -> list[str]:
    """Per target, per arm: the metrics of the brief."""

    boot = tf_res["bootstrap"]
    pt, ci = boot["point"], boot["ci"]
    n = int(pt[f"{s}.n"] or 0)
    lines = [
        f"신호 {n}개, 레그 {tf_res['legs_with_signals'][s]}개",
        "",
        "| 목표 | 팔 | 체결률 | 승률 | 평균 R | 신호당 기대값 R (97.5% 구간) | MAE 평균 (R) | 평균 손절 거리 (ATR) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for k in ("1", "2"):
        for arm in C.ARMS:
            p = f"{s}.{arm}"
            lines.append(
                f"| {k}R | {ARM_KO[arm]} | {pct(pt[f'{p}.fill_rate'])} | "
                f"{pct(pt[f'{p}.{k}.win_rate'])} | {r(pt[f'{p}.{k}.avg_R'])} | "
                f"{r(pt[f'{p}.{k}.expectancy'])} {rci(ci[f'{p}.{k}.expectancy'])} | "
                f"{pt[f'{p}.{k}.mae']:.2f} | {pt[f'{p}.risk_atr']:.2f} |"
            )
    return lines


def diff_table(tf_res: dict[str, Any], s: str) -> list[str]:
    boot = tf_res["bootstrap"]
    pt, ci = boot["point"], boot["ci"]
    lines = [
        "| 목표 | K − To (낙관 T 대비) | K − Tc (보수 T 대비) |",
        "|---|---|---|",
    ]
    for k in ("1", "2"):
        a, b = f"{s}.K_minus_To.{k}", f"{s}.K_minus_Tc.{k}"
        lines.append(f"| {k}R | {r(pt[a])} {rci(ci[a])} | {r(pt[b])} {rci(ci[b])} |")
    return lines


def verdict_table(res: dict[str, Any]) -> list[str]:
    lines = [
        "| 봉 | F 판정 | C 판정 | F 와 C 같음 |",
        "|---|---|---|---|",
    ]
    for tf in C.TIMEFRAMES:
        v = res[tf]["verdict"]
        same = "예" if res[tf]["same_verdict_for_fib_and_control"] else "아니오"
        lines.append(f"| {tf} | {VERDICT_KO[v['F']]} | {VERDICT_KO[v['C']]} | {same} |")
    return lines


def status_table(tf_res: dict[str, Any], s: str) -> list[str]:
    st = tf_res["signal_status"][s]
    keys = sorted(k for k in st if k != "signals")
    lines = [
        f"신호 {st['signals']}개의 처리: " + ", ".join(f"{k}={st[k]}" for k in keys)
    ]
    return lines


def exit_table(tf_res: dict[str, Any], s: str) -> list[str]:
    lines = ["| 목표 | 팔 | 목표 | 손절 | 만기 |", "|---|---|---|---|---|"]
    for k in ("1", "2"):
        for arm in C.ARMS:
            m = tf_res["exit_mix"][f"{s}.{arm}.{k}"]
            lines.append(
                f"| {k}R | {ARM_KO[arm]} | {m['target']} | {m['stop']} | {m['time']} |"
            )
    return lines


def window_sections(res: dict[str, Any], sets=C.SETS) -> list[str]:
    out: list[str] = []
    for tf in C.TIMEFRAMES:
        for s in sets:
            out += [f"**{tf} · {SET_KO[s]}**", ""]
            out += arm_table(res[tf], s) + [""] + diff_table(res[tf], s) + [""]
            out += status_table(res[tf], s) + [""]
    return out
