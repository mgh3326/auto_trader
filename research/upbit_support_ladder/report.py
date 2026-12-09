"""Markdown report from ``results.json`` and the case-day JSON (hk 8590).

Formatting only: every number comes from the results files. The conclusion text
is written by hand and passed in; this module never decides a verdict.
"""

from __future__ import annotations

from typing import Any

from . import config as C
from .arms import ARM_NAMES, ARMS

REGIME_KO = {
    "drop": "drop(하락)",
    "range": "range(횡보 맥락)",
    "re_drop": "re-drop(재하락)",
}
PAIR_NAMES = {
    "d-a": "(d) − (a)",
    "d-b": "(d) − (b)",
    "d-c": "(d) − (c)",
    "a-c": "(a) − (c)",
    "b-c": "(b) − (c)",
    "b-a": "(b) − (a)",
}


def pct(x: float | None, digits: int = 2, sign: bool = True) -> str:
    if x is None:
        return "—"
    return f"{x * 100:{'+' if sign else ''}.{digits}f}%"


def num(x: float | None, digits: int = 2) -> str:
    return "—" if x is None else f"{x:.{digits}f}"


def _arm_table(table: dict[str, Any]) -> list[str]:
    head = (
        "| 팔 | 순 1h 평균 | 1h 중앙값 | 순 24h 평균 | 24h 중앙값 | 최악 추가 낙폭 평균 (최악) | "
        "체결 이벤트 비율 | 투입 비중 | 미체결 비용 24h | 정지 | 중단 | 평균 체결 회차 |"
    )
    lines = [head, "|" + "---|" * 12]
    for arm in ARMS:
        r = table["arms"][arm]
        lines.append(
            f"| ({arm}) {ARM_NAMES[arm]} | {pct(r['net_1h'])} | {pct(r.get('net_1h_median'))} | {pct(r['net_24h'])} | "
            f"{pct(r['net_24h_median'])} | {pct(r['worst_dd_mean'])} ({pct(r['worst_dd_min'])}) | "
            f"{pct(r['fill_rate_events'], 0, False)} | {pct(r['deployed_24h'], 0, False)} | "
            f"{pct(r['missed_24h'])} | {pct(r['stopped_share'], 0, False)} | "
            f"{pct(r['halted_share'], 0, False)} | {num(r['mean_tranches_filled'])} |"
        )
    return lines


def _primary_table(primary: dict[str, Any]) -> list[str]:
    lines = [
        "| 비교 | 평균 차이 (예산 대비) | 98.33% 구간 | 군집 |",
        "|---|---|---|---|",
    ]
    for key in ("d-a", "d-b", "d-c", "a-c", "b-c", "b-a"):
        d = primary["diffs"][key]
        tag = "" if key in ("d-a", "d-b", "d-c") else " (서술)"
        lines.append(
            f"| {PAIR_NAMES[key]}{tag} | {pct(d['mean'])} | "
            f"[{pct(d['lo'])}, {pct(d['hi'])}] | {d['n']} |"
        )
    return lines


def _counts_line(counts: dict[str, Any]) -> str:
    skipped = counts.get("skipped", {})
    return (
        f"이벤트 {counts['events']}건 → 군집 {counts['clusters']}개 "
        f"(체제별 이벤트 {counts['events_by_regime']}, 군집 {counts['clusters_by_regime']}), "
        f"지지 개수 분포 {counts['n_supports']}, 제외 {skipped}"
    )


def render(
    results: dict[str, Any],
    case: dict[str, Any] | None,
    *,
    manifest_sha256: str,
    conclusion: str,
    commands: str,
    registered_copy: str | None = None,
    exploratory: bool = False,
) -> str:
    test = results["test"]
    out: list[str] = []
    add = out.append
    title = "v1 탐색 결과" if exploratory else "사전등록과 시험 결과"
    add(f"# 8590 Upbit 급락 지지 사다리 비교: {title}")
    add("")
    if registered_copy is None:
        add(f"Experiment-Manifest-Sha256: {manifest_sha256}")
        add("Experiment-Test-Look: yes")
    else:
        add(
            f"레지스트리에 등록된 사본(manifest 해시 인용·시험 열람 계수): `{registered_copy}`. 이 문서는 같은 내용이다."
        )
    add("")
    add(
        "가설 `HK-8590-upbit-support-ladder`, 시험 열람(look) 1회. 연구 전용이다(주문·websocket·DB 쓰기·스케줄러·정책 변경 없음). "
        "규칙은 `research/upbit_support_ladder/PREREG.md` 로 결과 계산 전에 고정했다. 결과는 예산 `B` 대비 %이며 1% = 예산 100만 원 기준 1만 원이다."
    )
    add("")
    if exploratory:
        add(
            "> v1 탐색 결과. 예정된 시험 구간의 군집 수를 비교해 깊이 15를 골랐다. "
            "아래 숫자와 판정 문자열은 기존 열람의 기록이다."
        )
        add("")
    add("## 1. 결론")
    add("")
    add(conclusion.strip())
    add("")
    add("## 2. 데이터와 창")
    add("")
    add(
        f"- 데이터: Upbit 공개 REST 1분 봉(`/v1/candles/minutes/1`), 마켓 {', '.join(C.MARKETS)}. 데이터셋 manifest sha256 `{results['dataset_manifest_sha256']}`."
    )
    add(
        "- 수집 창 2025-06-24T00:00Z ~ 2026-12-04T15:00Z(배타) = KST 2026-12-05 00:00 직전. 12-05 봉은 성과 데이터에 없다."
    )
    add(
        f"- 개발 {C.DEV_START} ~ {C.DEV_END}, 시험 {C.TEST_START} ~ {C.TEST_END}(트리거 결정 시각, 배타)."
    )
    add(f"- 규칙 상수: `{results['constants']}`")
    add(f"- 시험 구간 {_counts_line(test['counts'])}")
    add("")
    comparison = "v1 탐색 비교" if exploratory else "사전등록 주 비교"
    add(f"## 3. {comparison} (시험, 24시간 순결과, 군집 단위)")
    add("")
    add(
        f"{'v1 출력' if exploratory else '판정'}: **{test['primary']['verdict']}** (군집 {test['primary']['n_clusters']}개, 비교당 α = {test['primary']['alpha_per_comparison']:.4f})."
    )
    add("")
    out += _primary_table(test["primary"])
    add("")
    add("## 4. 팔별 결과 — 전체(시험, 군집 평균)")
    add("")
    add(f"이벤트 {test['all']['n_events']}건, 독립 군집 {test['all']['n_clusters']}개.")
    add("")
    out += _arm_table(test["all"])
    add("")
    add("## 5. 체제별")
    add("")
    for regime in ("drop", "range", "re_drop"):
        t = test["per_regime"][regime]
        add(
            f"### {REGIME_KO[regime]} — 이벤트 {t['n_events']}건, 독립 군집 {t['n_clusters']}개"
        )
        add("")
        if t["n_clusters"]:
            out += _arm_table(t)
        else:
            add("이벤트 없음.")
        add("")
    add("## 6. BTC 단독 (BTC 먼저)")
    add("")
    btc = test["btc_only"]
    add(
        f"이벤트 {btc['n_events']}건, 독립 군집 {btc['n_clusters']}개, 판정 {test['btc_primary']['verdict']}."
    )
    add("")
    if btc["n_clusters"]:
        out += _arm_table(btc)
        add("")
        out += _primary_table(test["btc_primary"])
    add("")
    add("## 7. 비용 민감도(주 비교만, 서술)")
    add("")
    add("| 슬리피지(시장가형, 편도) | (d)−(a) | (d)−(b) | (d)−(c) | 판정 |")
    add("|---|---|---|---|---|")
    for sens in results["sensitivity"].values():
        p = sens["primary"]
        cells = [
            f"{pct(p['diffs'][k]['mean'])} [{pct(p['diffs'][k]['lo'])}, {pct(p['diffs'][k]['hi'])}]"
            for k in ("d-a", "d-b", "d-c")
        ]
        add(
            f"| {sens['slip'] * 100:.2f}% | "
            + " | ".join(cells)
            + f" | {p['verdict']} |"
        )
    add("")
    add("## 8. 개발 구간 점검 (규칙 변경에 쓰지 않음)")
    add("")
    dev = results["dev"]
    add(f"개발 구간 {_counts_line(dev['counts'])}")
    add("")
    out += _arm_table(dev["all"])
    add("")
    out += _primary_table(dev["primary"])
    add("")
    add("## 9. 2026-12-05(KST) 재현 — 성과가 아니다")
    add("")
    if case is None:
        add("재현 결과 없음.")
    else:
        strict, ext = case["strict"], case["extended"]
        add(
            "동결 규칙을 코드 변경 없이 이벤트 당일에 적용했다. 이 날의 봉은 성과 표본에 없고, 규칙·임계값은 이 날을 보기 전에 고정했다. "
            f"결정 시각이 KST 12-05(UTC {strict['window'][0]} ~ {strict['window'][1]}) 안인 이벤트는 **{strict['n_events']}건**이다."
        )
        if strict["skipped"]:
            add(f"그 안의 제외 트리거: {strict['skipped']}.")
        add("")
        add(
            f"### 9.1 왜 그날 이벤트가 없는가 (트리거 깊이 {case['d_trigger']:g}, 재무장 {case['d_rearm']:g} ATR_BASE)"
        )
        add("")
        add(
            "| 마켓 | 12-05 최대 깊이 | 시각(UTC) | 24h 고가 대비 | 당일 이전 마지막 트리거 | 그 뒤 최소 깊이 |"
        )
        add("|---|---|---|---|---|---|")
        for market, prof in case["depth_profile"].items():
            last = prof["last_trigger_before_day"]
            last_txt = (
                "없음" if last is None else f"{last['at_utc'][5:16]} {last['kind']}"
            )
            add(
                f"| {market} | {prof['max_depth_atr']} | {prof['at_utc'][5:16]} | -{prof['drop_from_24h_high_pct']}% | {last_txt} | "
                f"{num(prof['min_depth_since_that_trigger'])} |"
            )
        add("")
        add(
            f"깊이는 재무장 기준 {case['d_rearm']:g} 아래로 내려온 적이 없으면 같은 하락 안에서 새 트리거를 내지 않는다(한 하락 = 이벤트 하나). "
            "표의 '그 뒤 최소 깊이'가 그 값보다 크면 코인은 12-05 의 더 깊은 구간에서도 해제된 채였다."
        )
        add("")
        add(
            f"### 9.2 같은 하락의 앞 구간에서 동결 규칙이 낸 이벤트 (결정 UTC {ext['window'][0]} ~ {ext['window'][1]}, 24시간 마크가 12-05 에 걸림)"
        )
        add("")
        add(
            "시험 구간(결정 12-03T15:00Z 이전)과 이벤트 당일 사이의 하루는 어느 성과 표에도 없다. 그 안의 이벤트는 마크가 12-05 에 걸리므로 여기에서만 서술한다."
        )
        add("")
        if not ext["events"]:
            add("이벤트 없음.")
        for ev in ext["events"]:
            add(
                f"- **{ev['market']}** 결정 {ev['decision_utc']} 체제 {ev['regime']}, P0 {ev['p0']:,.0f}, 깊이 {ev['depth_atr']}ATR, "
                f"지지 {[round(s[1]) for s in ev['supports']]}, 지정가 {[round(x) for x in ev['limits']]}, 정지 {ev['stop_level']:,.0f}, "
                f"이후 24h 최저 {ev['fwd_min_low_24h']:,.0f}, 1h 종가 {ev['fwd_close_1h']:,.0f}, 24h 종가 {ev['fwd_close_24h']:,.0f}."
            )
            for arm in ARMS:
                a = ev[arm]
                fills = (
                    ", ".join(
                        f"T{f['tranche']} {f['kind']} {f['price']:,.0f} @{f['utc'][5:16]}"
                        for f in a["fills"]
                    )
                    or "없음"
                )
                add(
                    f"  - ({arm}) 1h {pct(a['net_1h'])} / 24h {pct(a['net_24h'])}, 낙폭 {pct(a['worst_dd'])}, 체결 {fills}, "
                    f"정지 {a['stopped']}, 중단 {a['halted']}, 릴리스 {a['releases']}"
                )
        if ext["skipped"]:
            add("")
            add(f"- 같은 구간의 제외 트리거: {ext['skipped']}")
        add("")
        add(
            f"- 재현 데이터 manifest sha256 `{case['dataset_repro_sha256']}` (성과 데이터 `{case['dataset_perf_sha256']}`)."
        )
    add("")
    add("## 10. 한계와 확인하지 못한 것")
    add("")
    add("- 지정가 체결에 호가 큐가 없다(낙관). 호가 단위 체결은 hk 8591.")
    add(
        "- 2026년은 BTC 가 길게 내린 해다. 가격이 직전 저점 근처이면 지정가 자격을 가진 지지가 없어 이벤트가 `no_support` 로 모든 팔에서 빠진다(시험 구간 트리거의 약 37%, 개수는 §2). 그래서 결과는 ‘아래에 지지가 있던 하락’에 한정된다."
    )
    add("- 군집 수가 적으면 구간이 넓다. 체제별 표는 서술이며 판정에 쓰지 않았다.")
    add("- 1시간·24시간 결과는 같은 경로의 두 시점이며 독립 표본이 아니다.")
    add(
        "- Pine 미러는 TradingView 컴파일러 없이 작성했다. 첫 컴파일이 교차 점검의 일부다."
    )
    add("")
    add("## 11. 재현")
    add("")
    add(commands.strip())
    add("")
    return "\n".join(out)
