"""Markdown tables for the hk 8591 report, rendered from the JSON the commands write."""

from __future__ import annotations

from decimal import Decimal


def won(value: object) -> str:
    if value is None:
        return "—"
    try:
        return f"{Decimal(str(value)):,.0f}"
    except Exception:  # noqa: BLE001 - UNKNOWN strings pass through
        return str(value)


def pct(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value * 100:.{digits}f}%"


def _cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def md_table(header: list[str], rows: list[list[object]]) -> str:
    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join("---" for _ in header) + "|",
    ]
    lines += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


def _bar_text(v: dict) -> str:
    """One bar as text, or its UNKNOWN status when the candle is not available."""
    if "open" not in v:
        return str(v.get("status", "UNKNOWN"))
    return (
        f"{v['open_kst'][6:]}–{v['close_kst'][6:]} "
        f"O {won(v['open'])} H {won(v['high'])} L {won(v['low'])} C {won(v['close'])}"
    )


def _run_text(run: object) -> str:
    if not isinstance(run, dict):
        return str(run)
    buy = run["buy_row"]
    buy_txt = (
        str(buy)
        if not isinstance(buy, dict)
        else f"KRW-BTC rank={buy['rank']} 제외={buy['exclusion_reason']} "
        f"({'; '.join(str(d) for d in buy['exclusion_detail'])})"
    )
    board = run["buy_board"]
    state = board["state"] if isinstance(board, dict) else board
    return (
        f"{run['run_id'][:8]} (저장 {run['stored_at_kst'][6:]}, {run['age_min']:.0f}분 전) "
        f"매수 보드 {state}, {buy_txt}"
    )


def _plan_text(plan: object, nxt: object) -> str:
    if not isinstance(plan, dict):
        return str(plan)
    txt = (
        f"id {plan['plan_id']} v{plan['plan_version']} {plan['side']} {plan['state']} "
        f"reason_code={plan['reason_code']} stop {won(plan['stop_price'])} "
        f"무효화 {won(plan['invalidation_price'])} 만료 {plan['valid_until_kst']}"
    )
    if isinstance(nxt, dict):
        txt += f" (다음 저장: v{nxt['plan_version']} {nxt['batch_stored_at_kst']})"
    return txt


def _inval_text(items: list[dict]) -> str:
    out = []
    for i in items:
        head = f"{i['which']} v{i.get('plan_version', '?')}({i.get('side', '?')})"
        if "invalidation_price" in i:
            out.append(
                f"{head}: 무효화 {won(i['invalidation_price'])} vs 봉 저가 {won(i['bar_low'])} → "
                + ("이하" if i["price_at_or_below_invalidation"] else "위")
            )
        else:
            out.append(f"{i['which']}: {i['result']}")
    return "; ".join(out)


def _hold_text(hold: object) -> str:
    if not isinstance(hold, dict):
        return f"보유 {hold}"
    return f"보유 BTC {hold['btc_quantity']} (관측 {hold['observed_at_kst'][6:]}, 마크 없음)"


def _orders_text(orders: list[dict]) -> str:
    return (
        "; ".join(
            f"{o['kind']} {o['id']} {o.get('side', '')} {won(o.get('limit_price'))} "
            f"{o.get('status', o.get('rung_state', o.get('lifecycle_state')))} "
            f"체결={o.get('filled_qty', '—')}"
            for o in orders
        )
        or "없음"
    )


def _book_text(sb: object) -> str:
    if not isinstance(sb, dict):
        return str(sb)
    d = sb["depth_krw"]
    return (
        f"스냅샷 {sb['snapshot_id']} 수신 {sb['book_received_kst'][6:]}(거래소 조회시각 "
        f"{sb['book_exchange_time_kst'][6:]}, {sb['age_min']}분 전): 매수 {won(sb['best_bid'])} / "
        f"매도 {won(sb['best_ask'])} 스프레드 {sb['spread_bp']}bp, "
        f"10bp 깊이 매수 {won(d['bid_10bp'])}·매도 {won(d['ask_10bp'])} KRW "
        f"(25bp: 매수 {won(d['bid_25bp'])}·매도 {won(d['ask_25bp'])}, 일부 잘림)"
    )


def repro_tables(rows: list[dict]) -> dict[str, str]:
    """Four tables with the columns kept apart: times, bars, AT-stored state, book/trades.

    Every cell tolerates the builder's ``UNKNOWN`` strings and missing candles."""
    t_times, t_bars, t_at, t_book = [], [], [], []
    for r in rows:
        ex, fr = r["exchange"], r["first_receipt"]
        bar, one = ex["bar"], ex["deciding_1m_bar"]
        tick = (
            f"1분봉 {one['open_kst'][6:]} Upbit 마지막 틱 저장시각 {one['upbit_last_tick_stored_kst']}"
            if "open_kst" in one
            else _bar_text(one)
        )
        t_times.append(
            [
                r["label"],
                tick,
                fr["at_first_receipt_kst"],
                f"{fr['lag_s_after_bar_close']}초"
                if fr["lag_s_after_bar_close"] is not None
                else "UNKNOWN",
                bar.get("confirmed_at_kst", _bar_text(bar)),
                fr["db_written_latest_kst"],
            ]
        )
        t_bars.append(
            [
                r["label"],
                _bar_text(one),
                _bar_text(bar) if bar["unit"] == 15 else "(15분봉: 아래)",
            ]
        )
        a = r["at_stored"]
        if isinstance(a, str):
            t_at.append([r["label"], a, "", "", ""])
        else:
            t_at.append(
                [
                    r["label"],
                    _run_text(a["scoring_run"]),
                    _plan_text(a["level_plan"], a["next_level_plan"]),
                    f"{_inval_text(a['invalidation'])}. {_hold_text(a['holdings'])}",
                    _orders_text(a["orders"]),
                ]
            )
        t_book.append(
            [
                r["label"],
                _book_text(r.get("stored_book_at_t")),
                r["recorded_book_levels"],
                r["recorded_public_trades"],
            ]
        )
    return {
        "times": md_table(
            [
                "시점",
                "거래소 시각(Upbit 1분봉 마지막 틱 저장시각)",
                "AT 최초 수신",
                "봉 마감→수신",
                "확정(봉 마감) 시각",
                "DB 기록 시각(ingested_at, 참고)",
            ],
            t_times,
        ),
        "bars": md_table(["시점", "확정 1분봉(결정 봉)", "확정 15분봉"], t_bars),
        "at_stored": md_table(
            ["시점", "점수 회차", "레벨 플랜", "무효화 판정·보유", "주문"], t_at
        ),
        "book": md_table(
            [
                "시점",
                "AT 저장 호가 스냅샷(hk 7356, 녹화 아님)",
                "녹화 호가 가격대별 수량",
                "녹화 공개 체결",
            ],
            t_book,
        ),
    }


def fills_table(payload: dict) -> str:
    rows = []
    for r in payload["rows"]:
        tk = r.get("taker_same_tau") or {}
        rows.append(
            [
                r["dist_bp"],
                r["episodes_used"],
                pct(r["p_reach"], 1),
                f"{r['n_reach_through']}/{r['n_reach_touch_only']}",
                pct(r["p_fill_any"], 1),
                pct(r["p_fill_full"], 1),
                "—"
                if r["p_fill_given_through"] is None
                else pct(r["p_fill_given_through"], 1),
                "—"
                if r["p_fill_given_touch_only"] is None
                else f"{pct(r['p_fill_given_touch_only'], 1)} (n={r['n_reach_touch_only']})",
                "—"
                if r["p_partial_given_fill"] is None
                else pct(r["p_partial_given_fill"], 1),
                "—"
                if r["median_first_fill_s"] is None
                else f"{r['median_first_fill_s']:.0f}",
                pct(r["worst_drop_1h_median"], 2),
                pct(r["worst_drop_24h_median"], 2),
                pct(r["after_fill_net_1h_median"], 2),
                pct(r["after_fill_net_24h_median"], 2),
                pct((tk.get("unfilled") or {}).get("mean_net_1h"), 2),
            ]
        )
    return md_table(
        [
            "거리(bp)",
            "에피소드",
            "도달률",
            "도달 관통/접촉만",
            "체결 ≥1",
            "전량 체결",
            "관통 시 체결",
            "접촉만 시 체결",
            "체결 중 부분",
            "첫 체결 중앙(초)",
            "체결 후 1h 최대낙폭(중앙)",
            "24h 최대낙폭(중앙)",
            "체결 후 순 1h(중앙)",
            "순 24h(중앙)",
            "미체결 시 테이커 순 1h 평균(놓친 몫)",
        ],
        rows,
    )


def options_tables(report: dict) -> dict[str, str]:
    by = {(r["option"], r["reading"]): r for r in report["results"]}
    names = {
        "immediate": "A0 T0 즉시 테이커(기준)",
        "ladder": "A 지지 분할 지정가",
        "recover_retest": "B 15분 회복·되눌림 후 분할",
        "combo": "D 선대기+회복 조합",
        "cash": "C 현금 유지",
    }
    main_rows = []
    for opt in ("immediate", "ladder", "recover_retest", "combo", "cash"):
        for reading in ("reach_full", "through_only", "measured"):
            r = by[(opt, reading)]
            if (
                opt in ("immediate", "recover_retest", "cash")
                and reading != "reach_full"
            ):
                continue  # taker/cash options do not depend on the fill reading
            h1, h24 = r["h1"], r["h24"]

            def cell(h: dict, key: str, fmt) -> str:  # noqa: ANN001
                return fmt(h.get(key)) if h and h.get(key) is not None else "—"

            cost = r.get("cost_of_unfilled_at_immediate_return") or {}
            main_rows.append(
                [
                    names[opt]
                    + (
                        ""
                        if opt in ("immediate", "recover_retest", "cash")
                        else f" [{reading}]"
                    ),
                    r["first_fill_kst"] or "—",
                    pct(r["fill_rate"], 1),
                    won(r["unfilled_budget"]),
                    f"{won(h1.get('pnl_krw'))} ({pct(h1.get('pnl_pct_of_budget'))})"
                    if h1.get("pnl_krw")
                    else "UNKNOWN",
                    f"{won(h24.get('pnl_krw'))} ({pct(h24.get('pnl_pct_of_budget'))})"
                    if h24.get("pnl_krw")
                    else "UNKNOWN",
                    cell(h1, "worst_drop_after_first_fill", pct),
                    cell(h24, "worst_drop_after_first_fill", pct),
                    f"{won(cost.get('h1'))} / {won(cost.get('h24'))}" if cost else "—",
                ]
            )
    reach_rows = []
    for opt in ("ladder", "combo"):
        r = by[(opt, "reach_full")]
        for name, v in r["limit_reach"].items():
            reach_rows.append(
                [
                    names[opt],
                    name,
                    won(v["level"]),
                    v["reach"],
                    v["reach_at_kst"] or "—",
                ]
            )
    return {
        "main": md_table(
            [
                "옵션 [체결 해석]",
                "첫 체결 KST",
                "체결률(예산 대비)",
                "미체결 예산(KRW)",
                "순 1h KRW(예산 대비)",
                "순 24h KRW(예산 대비)",
                "첫 체결 후 최대낙폭 1h",
                "최대낙폭 24h",
                "미체결 기회비용 1h / 24h(KRW, 즉시 테이커 수익률 기준)",
            ],
            main_rows,
        ),
        "reach": md_table(
            ["옵션", "단계", "지정가", "도달", "도달 1분봉 KST"], reach_rows
        ),
    }
