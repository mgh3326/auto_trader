"""Reproduction table for KRW-BTC on 2026-12-05 KST (hk 8591).

Pure: takes public-REST bars and rows AT stored (both already loaded) and
builds one record per required moment. Exchange time and our first-receipt
time are separate columns, never merged; anything the inputs cannot show is
the string ``UNKNOWN: <reason>`` instead of a filled-in value.

Recorded books and public trades live in the fillwire recorder files, and
2026-12-05 is inside hk 6024's sealed window, so those columns are always
``UNKNOWN`` here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

from research.btc_1205_replay.fetch import Bar

KST = timezone(timedelta(hours=9))
SEALED_NOTE = (
    "UNKNOWN: 2026-12-05 녹화는 hk 6024 봉인 창(2026-11-30..12-13) 안이라 읽지 않음"
)


def unknown(reason: str) -> str:
    return f"UNKNOWN: {reason}"


def parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def kst_text(dt: datetime, *, ms: bool = False) -> str:
    out = dt.astimezone(KST)
    return (
        out.strftime("%m-%d %H:%M:%S.%f")[:-3] if ms else out.strftime("%m-%d %H:%M:%S")
    )


def kst_at(day: int, hour: int, minute: int) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=KST)


@dataclass(frozen=True)
class Moment:
    key: str
    label: str
    #: bar the moment is about: (unit minutes, KST open time)
    bar_unit: int
    bar_open: datetime
    #: 1m bar whose AT first receipt marks "when AT could have known"
    knowledge_bar_open: datetime
    note: str


MOMENTS = (
    Moment(
        "m1933",
        "19:33 기존 계획 무효",
        1,
        kst_at(5, 19, 33),
        kst_at(5, 19, 33),
        "1분봉 19:33의 저가가 당일 직전 저점 아래로 내려간 분",
    ),
    Moment(
        "m2210",
        "22:10 저가 56,950,000",
        1,
        kst_at(5, 22, 10),
        kst_at(5, 22, 10),
        "당일 저가가 찍힌 1분봉",
    ),
    Moment(
        "m2245",
        "22:45 확정봉 58,485,000",
        15,
        kst_at(5, 22, 30),
        kst_at(5, 22, 44),
        "15분봉 22:30의 종가가 22:45:00에 확정됨(마지막 1분봉 22:44)",
    ),
    Moment(
        "m2300",
        "23:00 재시험 종료 58,340,000",
        15,
        kst_at(5, 22, 45),
        kst_at(5, 22, 59),
        "15분봉 22:45의 종가가 23:00:00에 확정됨(마지막 1분봉 22:59)",
    ),
)


def _index(bars: list[Bar]) -> dict[datetime, Bar]:
    return {b.open_utc: b for b in bars}


def bar_view(bar: Bar | None, unit: int, as_of: datetime | None) -> dict:
    """OHLC of one bar with its exchange times, and whether it was confirmed at ``as_of``."""
    if bar is None:
        return {"unit": unit, "status": unknown("REST에 이 봉이 없음")}
    close_at = bar.open_utc + timedelta(minutes=unit)
    return {
        "unit": unit,
        "open_kst": kst_text(bar.open_utc),
        "close_kst": kst_text(close_at),
        "open": str(bar.open),
        "high": str(bar.high),
        "low": str(bar.low),
        "close": str(bar.close),
        "exchange_last_trade_kst": kst_text(
            datetime.fromtimestamp(bar.last_trade_ms / 1000, tz=UTC), ms=True
        )
        if bar.last_trade_ms
        else unknown("거래소 마지막 체결 시각 없음"),
        "confirmed_at_kst": kst_text(close_at),
        "confirmed_at_as_of": (as_of >= close_at) if as_of else None,
    }


def first_receipt(stored_bar: dict | None) -> datetime | None:
    """AT's first receipt of a stored 1m bar: the later of ingest and event-page time."""
    if not stored_bar:
        return None
    times = [
        parse_ts(stored_bar[k])
        for k in ("ingested_at", "source_event_at")
        if stored_bar.get(k)
    ]
    return max(times) if times else None


def _latest_before(rows: list[dict], key: str, at: datetime) -> dict | None:
    best, best_t = None, None
    for row in rows:
        t = parse_ts(row[key])
        if t <= at and (best_t is None or t > best_t):
            best, best_t = row, t
    return best


def _first_after(rows: list[dict], key: str, at: datetime) -> dict | None:
    best, best_t = None, None
    for row in rows:
        t = parse_ts(row[key])
        if t > at and (best_t is None or t < best_t):
            best, best_t = row, t
    return best


def plan_view(plan: dict | None, at: datetime) -> dict:
    if plan is None:
        return unknown("이 시각 이전에 저장된 plan 없음")
    return {
        "plan_id": plan["id"],
        "plan_version": plan["plan_version"],
        "batch_stored_at_kst": kst_text(parse_ts(plan["created_at"])),
        "age_min": round((at - parse_ts(plan["created_at"])).total_seconds() / 60, 1),
        "state": plan["state"],
        "reason_code": plan["reason_code"] or "reason_not_recorded",
        "side": plan["side"],
        "buy_limit_price": plan.get("buy_limit_price"),
        "stop_price": plan.get("stop_price"),
        "invalidation_price": plan.get("invalidation_price"),
        "sell_target_price": plan.get("sell_target_price"),
        "valid_until_kst": kst_text(parse_ts(plan["valid_until"])),
        "scoring_run_id": plan.get("scoring_run_id"),
        "rationale_codes": plan.get("rationale_codes"),
    }


def run_view(run: dict | None, at: datetime) -> dict:
    if run is None:
        return unknown("이 시각 이전에 저장된 점수 회차 없음")
    buy = (run.get("btc_buy_rows") or [None])[0]
    sell = (run.get("btc_sell_rows") or [None])[0]

    def row(item: dict | None) -> dict | str:
        if item is None:
            return unknown("회차 보드에 KRW-BTC 행 없음")
        return {
            "rank": item.get("rank"),
            "exclusion_reason": item.get("exclusion_reason"),
            "exclusion_detail": [
                d.get("detail") for d in item.get("exclusion_details") or []
            ],
            "score_unavailable_reason": item.get("score_unavailable_reason"),
            "data_readiness": item.get("data_readiness"),
        }

    return {
        "run_id": run["id"],
        "cutoff_at_kst": kst_text(parse_ts(run["cutoff_at"])),
        "stored_at_kst": kst_text(parse_ts(run["stored_at"])),
        "age_min": round((at - parse_ts(run["stored_at"])).total_seconds() / 60, 1),
        "buy_board": (run.get("board_states") or {}).get("buy"),
        "buy_row": row(buy),
        "sell_row": row(sell),
    }


def book_view(snapshot: dict | None, at: datetime) -> dict:
    """AT's own stored top-of-book snapshot (hk 7356), not a recording."""
    if snapshot is None:
        return unknown("이 시각 이전에 저장된 호가 스냅샷 없음")
    book = snapshot.get("book") or {}
    received = (
        parse_ts(snapshot["book_received_at"])
        if snapshot.get("book_received_at")
        else None
    )
    return {
        "snapshot_id": snapshot["id"],
        "observed_at_kst": kst_text(parse_ts(snapshot["observed_at"])),
        "book_received_kst": kst_text(received, ms=True)
        if received
        else unknown("수신 시각 없음"),
        "book_exchange_time_kst": kst_text(parse_ts(book["exchange_time"]), ms=True)
        if book.get("exchange_time")
        else unknown("거래소 시각 없음"),
        "exchange_time_basis": book.get("exchange_time_basis"),
        "age_min": round((at - received).total_seconds() / 60, 1) if received else None,
        "best_bid": book.get("best_bid"),
        "best_ask": book.get("best_ask"),
        "spread_bp": book.get("spread_bp"),
        "depth_krw": book.get("depth_krw"),
        "depth_truncated": book.get("depth_truncated"),
        "executable": snapshot.get("executable"),
        "reasons": snapshot.get("reasons"),
        "levels": unknown("가격대별 수량은 15단계 녹화에만 있음(봉인 창)"),
    }


def holdings_view(rows: list[dict], at: datetime) -> dict:
    row = _latest_before(rows, "observed_at", at)
    if row is None:
        return unknown("이 시각 이전 보유 관측 없음")
    btc = next((h for h in row["holdings"] if h.get("symbol") == "KRW-BTC"), None)
    return {
        "observed_at_kst": kst_text(parse_ts(row["observed_at"])),
        "btc_quantity": btc["quantity"] if btc else "0 (관측에 BTC 행 없음)",
        "btc_mark": btc.get("mark") if btc else None,
    }


def orders_view(ledger: list[dict], proposals: list[dict], at: datetime) -> list[dict]:
    out = []
    for row in ledger:
        if parse_ts(row["created_at"]) <= at:
            out.append(
                {
                    "kind": "live_order_ledger",
                    "id": row["id"],
                    "created_kst": kst_text(parse_ts(row["created_at"])),
                    "side": row["side"],
                    "limit_price": row["price"],
                    "quantity": row["quantity"],
                    "status": row["status"],
                    "filled_qty": row["filled_qty"]
                    if row["filled_qty"] is not None
                    else unknown("체결 수량 미기록"),
                    "reconciled_at": row["reconciled_at"] or unknown("대사 시각 없음"),
                }
            )
    for row in proposals:
        if parse_ts(row["created_at"]) <= at:
            out.append(
                {
                    "kind": "order_proposal",
                    "id": row["id"],
                    "created_kst": kst_text(parse_ts(row["created_at"])),
                    "lifecycle_state": row["lifecycle_state"],
                    "rung_state": row["rung_state"],
                    "thesis": row["thesis"],
                }
            )
    return out


def invalidation_check(plans: list[dict], bar: dict, at: datetime) -> list[dict]:
    """Was the bar's low at or below each plan's invalidation price?

    Reported for the plan in force at ``at`` and for the last stored *buy*
    plan before it, because the first is not the one a reader usually means by
    "the existing plan".
    """
    in_force = _latest_before(plans, "created_at", at)
    last_buy = None
    for plan in sorted(plans, key=lambda p: p["created_at"]):
        if parse_ts(plan["created_at"]) <= at and plan["side"] == "buy":
            last_buy = plan
    out = []
    for name, plan in (
        ("저장된 현행 plan", in_force),
        ("직전 저장 매수 plan", last_buy),
    ):
        if plan is None or plan.get("invalidation_price") is None:
            out.append({"which": name, "result": unknown("plan 또는 무효화 가격 없음")})
            continue
        inv = Decimal(str(plan["invalidation_price"]))
        out.append(
            {
                "which": name,
                "plan_id": plan["id"],
                "plan_version": plan["plan_version"],
                "side": plan["side"],
                "state_stored": plan["state"],
                "invalidation_price": str(inv),
                "bar_low": bar["low"],
                "price_at_or_below_invalidation": Decimal(bar["low"]) <= inv,
            }
        )
    return out


def build_table(
    bars_1m: list[Bar], bars_15m: list[Bar], stored: dict, *, moments=MOMENTS
) -> list[dict]:
    one, fifteen = _index(bars_1m), _index(bars_15m)
    stored_candles = {parse_ts(c["time"]): c for c in stored["candles_1m"]}
    rows = []
    for m in moments:
        open_utc = m.bar_open.astimezone(UTC)
        key_bar = (one if m.bar_unit == 1 else fifteen).get(open_utc)
        knowledge_open = m.knowledge_bar_open.astimezone(UTC)
        knowledge_stored = stored_candles.get(knowledge_open)
        received = first_receipt(knowledge_stored)
        knowledge_rest = one.get(knowledge_open)
        # as-of for "what AT had stored": AT's own first receipt of the deciding bar
        at = received
        row: dict = {
            "key": m.key,
            "label": m.label,
            "note": m.note,
            "exchange": {
                "bar": bar_view(key_bar, m.bar_unit, at),
                "deciding_1m_bar": bar_view(knowledge_rest, 1, at),
            },
            "first_receipt": {
                "basis": "AT crypto_candles_1m: later of ingested_at, source_event_at, of the deciding 1m bar",
                "deciding_1m_bar_open_kst": kst_text(knowledge_open),
                "at_first_receipt_kst": kst_text(received, ms=True)
                if received
                else unknown("AT에 이 1분봉이 저장돼 있지 않음"),
                "lag_s_after_bar_close": round(
                    (
                        received - (knowledge_open + timedelta(minutes=1))
                    ).total_seconds(),
                    1,
                )
                if received
                else None,
                "stored_source": knowledge_stored["source"]
                if knowledge_stored
                else None,
                "rest_reread": "공개 REST 재조회(2026-12-09) — 최초 수신이 아님",
            },
        }
        if m.bar_unit == 15 and key_bar is not None:
            # a 15m bar is "first known" when its last 1m bar was first received
            row["first_receipt"]["note_15m"] = (
                "15분봉은 AT에 저장되지 않음; 마지막 1분봉의 최초 수신이 확정을 안 시각"
            )
        if at is None:
            row["at_stored"] = unknown("최초 수신 시각을 몰라 기준 시각을 정할 수 없음")
        else:
            plans = stored["level_plans"]
            snap_book = _latest_before(
                stored["exec_candidate_snapshots"], "created_at", at
            )
            row["at_stored"] = {
                "as_of_kst": kst_text(at, ms=True),
                "scoring_run": run_view(
                    _latest_before(stored["scoring_runs"], "stored_at", at), at
                ),
                "level_plan": plan_view(_latest_before(plans, "created_at", at), at),
                "next_level_plan": plan_view(_first_after(plans, "created_at", at), at),
                "invalidation": invalidation_check(
                    plans,
                    {"low": str(key_bar.low if key_bar else knowledge_rest.low)},  # type: ignore[union-attr]
                    at,
                ),
                "holdings": holdings_view(stored["holdings"], at),
                "orders": orders_view(stored["live_orders"], stored["proposals"], at),
                "notices": stored["notices"] or "저장된 BTC 공지 없음(12-05..12-06)",
            }
            row["stored_book_at_t"] = book_view(snap_book, at)
        row["recorded_book_levels"] = SEALED_NOTE
        row["recorded_public_trades"] = SEALED_NOTE
        rows.append(row)
    return rows


def compare_stored_and_rest(stored_candles: list[dict], bars_1m: list[Bar]) -> dict:
    """AT's stored 1m closes against the public REST re-read, minute by minute."""
    rest = _index(bars_1m)
    diff, missing = [], []
    for c in stored_candles:
        t = parse_ts(c["time"])
        b = rest.get(t)
        if b is None:
            missing.append(kst_text(t))
            continue
        want = (
            Decimal(str(c["open"])),
            Decimal(str(c["high"])),
            Decimal(str(c["low"])),
            Decimal(str(c["close"])),
        )
        if want != (b.open, b.high, b.low, b.close):
            diff.append(kst_text(t))
    return {
        "stored_rows": len(stored_candles),
        "rest_rows": len(bars_1m),
        "ohlc_mismatch_minutes": diff,
        "stored_minutes_absent_in_rest": missing,
        "rest_minutes_absent_in_stored": len(
            set(rest) - {parse_ts(c["time"]) for c in stored_candles}
        ),
    }


def aggregate_15m(bars_1m: list[Bar]) -> list[Bar]:
    """15m bars rebuilt from 1m (complete buckets only), to cross-check REST 15m."""
    buckets: dict[datetime, list[Bar]] = {}
    for b in bars_1m:
        start = b.open_utc.replace(minute=b.open_utc.minute - b.open_utc.minute % 15)
        buckets.setdefault(start, []).append(b)
    out = []
    for start, items in sorted(buckets.items()):
        if len(items) != 15:
            continue
        items.sort(key=lambda b: b.open_utc)
        out.append(
            Bar(
                open_utc=start,
                open=items[0].open,
                high=max(b.high for b in items),
                low=min(b.low for b in items),
                close=items[-1].close,
                volume=sum((b.volume for b in items), Decimal(0)),
                quote_volume=sum((b.quote_volume for b in items), Decimal(0)),
                last_trade_ms=None,
            )
        )
    return out


def order_reach(bars_1m: list[Bar], limit: Decimal, placed_at: datetime) -> dict:
    """Did a 1m bar low reach a resting buy limit placed at ``placed_at``?

    The bar that contains ``placed_at`` is ambiguous (the low may precede the order)
    and is reported separately; a reach is never a fill.
    """
    placed = placed_at.astimezone(UTC)
    minute = placed.replace(second=0, microsecond=0)
    ambiguous = next((b for b in bars_1m if b.open_utc == minute), None)
    first = next((b for b in bars_1m if b.open_utc > minute and b.low <= limit), None)
    return {
        "limit": str(limit),
        "placed_kst": kst_text(placed, ms=True),
        "same_minute_bar_low": str(ambiguous.low)
        if ambiguous
        else unknown("해당 1분봉 없음"),
        "same_minute_bar_reached": bool(ambiguous and ambiguous.low <= limit),
        "first_reach_bar_kst": kst_text(first.open_utc) if first else None,
        "first_reach_bar_low": str(first.low) if first else None,
        "reach_kind": None
        if first is None
        else ("through" if first.low < limit else "touch"),
        "fill": unknown(
            "가격 도달, 체결 검증 불가 — 봉인 창 녹화 미열람, AT 원장 체결 미기록"
        ),
    }
