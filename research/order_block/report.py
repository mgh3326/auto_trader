"""Markdown tables from a results file (hk 8862). Formatting only; no verdict is decided here."""

from __future__ import annotations

from typing import Any

VERDICT_KO = {
    "E_BETTER": "E_BETTER (오더블록이 더 낫다)",
    "CONTROL_BETTER": "CONTROL_BETTER (일반 지지 구간이 더 낫다)",
    "NO_DIFFERENCE": "NO_DIFFERENCE (차이가 ±0.05R 안)",
    "INCONCLUSIVE": "INCONCLUSIVE (판정 불가)",
    "INSUFFICIENT_SAMPLE": "INSUFFICIENT_SAMPLE (표본 부족)",
}
ARM_KO = {
    "E": "E 오더블록 전체",
    "ES": "ES 스윕(저점 사냥) 블록",
    "EC": "EC 채널 하단 블록",
}


def pct(x: float | None, d: int = 1) -> str:
    return "—" if x is None else f"{x * 100:.{d}f}%"


def r(x: float | None, d: int = 3) -> str:
    return "—" if x is None else f"{x:+.{d}f}"


def rci(pair: list | None, d: int = 3) -> str:
    if not pair or pair[0] is None or pair[1] is None:
        return "—"
    return f"[{pair[0]:+.{d}f}, {pair[1]:+.{d}f}]"


def window_tables(res: dict[str, Any]) -> list[str]:
    """One window: per timeframe, arm vs control, differences with intervals."""

    out: list[str] = []
    for tf, t in res.items():
        wk, leg = t["primary_week_clustered"], t["robustness_leg_clustered"]
        out += [
            f"### {tf}: 판정 `{VERDICT_KO[t['verdict']]}`",
            "",
            f"후보 E {t['candidates_E']}개 · 대조 C {t['candidates_C']}개 · 주 군집 {wk['n_clusters']}개 · 레그 군집 {leg['n_clusters']}개",
            "",
            "| 집합 | 후보 | 재방문률 | 깊이 위/중간/아래 | 손절률 | T1 도달률 | 순R/후보 | 총R/후보 | 체결당 순R |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for name, pair in t["arms"].items():
            for label, a in (
                (ARM_KO[name], pair["arm"]),
                (f"{name} 대조", pair["control"]),
            ):
                d = a["deepest"]
                out.append(
                    f"| {label} | {a['candidates']} | {pct(a['retest_rate'])} | "
                    f"{d['top']}/{d['mid']}/{d['bottom']} | {pct(a['stop_rate'])} | {pct(a['t1_rate'])} | "
                    f"{r(a['net_R'])} | {r(a['gross_R'])} | {r(a['net_R_per_filled'])} |"
                )
        out += [
            "",
            "차이(팔 − 대조), 97.5% 구간 — 주 군집(판정) / 레그 군집(강건성):",
            "",
            "| 비교 | 지표 | 점추정 | 주 군집 구간 | 레그 군집 구간 |",
            "|---|---|---|---|---|",
        ]
        for key, label in (("D", "E−C"), ("DS", "ES−CS"), ("DC", "EC−CC")):
            for m, ml in (
                ("net", "순R"),
                ("gross", "총R"),
                ("retest", "재방문률"),
                ("stop", "손절률"),
                ("t1", "T1률"),
            ):
                k = f"{key}.{m}"
                f = pct if m in ("retest", "stop", "t1") else r
                p = wk["point"].get(k)
                out.append(
                    f"| {label} | {ml} | {f(p)} | {_ci(wk['ci'].get(k), f)} | {_ci(leg['ci'].get(k), f)} |"
                )
        out += ["", "E 의 절대 순R (0 과 비교):", ""]
        out.append(
            f"- 순R {r(wk['point'].get('E.net'))}, 구간은 부트스트랩 점추정만 보고(판정 아님); 보드 의미(invalidated=0R) {r(wk['point'].get('E.inv0'))}"
        )
        a = t["arms"]["E"]["arm"]
        out += [
            "",
            f"청산 구성 E: {a['exit_mix']}; 봉 단위 상태 E: {a['rule_state_mix']}; 분 단위 모호(E): {a['ambiguous_1m']}",
            "",
            "방향별/심볼별 순R(E / C):",
            "",
            "| 구분 | n_E | n_C | 순R E | 순R C |",
            "|---|---|---|---|---|",
        ]
        for group in ("by_direction", "by_symbol"):
            for k, v in t[group].items():
                out.append(
                    f"| {k} | {v['n_E']} | {v['n_C']} | {r(v['E'])} | {r(v['C'])} |"
                )
        out.append("")
    return out


def _ci(pair, f) -> str:
    if not pair or pair[0] is None or pair[1] is None:
        return "—"
    return f"[{f(pair[0])}, {f(pair[1])}]"
