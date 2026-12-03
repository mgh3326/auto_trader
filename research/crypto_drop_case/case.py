"""Pure case reconstruction and offline fill feasibility."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

from research.upbit_book_replay.records import (
    NS,
    Book,
    Event,
    RecordError,
    day_path,
    day_range,
    format_ns,
    iter_market,
    parse_time_ns,
)

KST = ZoneInfo("Asia/Seoul")
MINUTE = timedelta(minutes=1)
MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-SOL", "KRW-XRP")
FEE = Decimal("0.0005")


def kst(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp).replace(tzinfo=KST)


START = kst("2026-12-03T06:00")
END = kst("2026-12-04T08:00")
REDUCES = (kst("2026-12-03T15:06:46"), kst("2026-12-03T18:48:15"))
LOW = kst("2026-12-03T21:55")
RETEST = kst("2026-12-04T05:07")
RULE = (
    "KST 12-03 15:06:46 및 18:48:15에 각각 잔여 수량의 50% 축소. "
    "12-03 21:55 저가와 12-04 05:07 재시험 봉 고가를 모두 초과하는 "
    "05:07 봉 이후 첫 1분 종가에서 누적 축소 수량 복원 또는 최초 수량의 50% 추가. "
    "ETH·SOL·XRP도 같은 시각을 기준으로 각 종목 자체 봉으로 확인. "
    "축소는 트리거 직후 분의 시가, 종가 확인은 확인 봉 직후 분의 시가를 비교 기준으로 사용. "
    "확인 종가와 다음 봉 시가의 시각은 같다. "
    "체결 검증은 판단 +1초부터 +6초까지 받은 첫 유효 호가의 잔량을 소진하여 계산. "
    "시작 시가 기준 1 KRW 상당의 기존 보유분을 마지막 봉 종가로 평가하고 "
    "가상 체결에만 편도 0.05% 수수료 적용."
)


def scoring_facts(row: dict) -> list[dict]:
    payload = row["payload"]
    run = {key: row[key] for key in ("id", "cutoff_at", "stored_at")}
    facts = []
    for board, state in payload.get("board_states", {}).items():
        candidates = [
            item for item in payload.get(board, []) if item.get("symbol") == "KRW-BTC"
        ]
        board_fact = {**run, "board": board, "state": state.get("state")}
        if not candidates and board in ("buy", "sell", "cash_raising"):
            facts.append(
                {**board_fact, "scope": "board", "reason": state.get("reason")}
            )
        for item in candidates:
            facts.append(
                {
                    **item,
                    **board_fact,
                    "scope": "candidate",
                    "reason": item.get("exclusion_reason")
                    or item.get("score_unavailable_reason")
                    or state.get("reason"),
                }
            )
    return facts


def observations(sources: dict[str, list[dict] | None]) -> list[dict]:
    facts = []
    for source, rows in sources.items():
        for row in rows or []:
            if row.get("market_unattributed"):
                continue
            if source == "review.candidate_scoring_runs":
                items = scoring_facts(row)
                at = row["stored_at"]
            elif source == "review.candidate_scoring_holdings":
                items = [
                    {
                        **{
                            key: value
                            for key, value in row.items()
                            if key != "holdings"
                        },
                        "positions": [
                            item
                            for item in row["holdings"]
                            if item.get("symbol") in ("BTC", "KRW-BTC")
                        ],
                    }
                ]
                at = row["observed_at"]
            else:
                items = [row]
                at = next(
                    row[key]
                    for key in (
                        "observed_at",
                        "first_received_at",
                        "occurred_at",
                        "created_at",
                    )
                    if key in row
                )
            for item in items:
                event = item.get("event", {})
                reason = (
                    item.get("rung_void_reason")
                    or item.get("reason")
                    or item.get("reason_code")
                    or item.get("rationale_codes")
                    or item.get("reasons")
                    or item.get("void_reason")
                    or item.get("exit_reason")
                    or item.get("thesis")
                    or event.get("reason")
                    or "reason_not_recorded"
                )
                judgement = (
                    item.get("rung_state")
                    or item.get("lifecycle_state")
                    or item.get("state")
                    or event.get("kind")
                )
                if "executable" in item:
                    judgement = "executable" if item["executable"] else "not_executable"
                order = (
                    item.get("order_no")
                    or item.get("broker_order_id")
                    or event.get("uuid")
                    or event.get("order_id")
                )
                if not order and event.get("kind") in ("submitted", "uncertain"):
                    key = event.get("key")
                    order = f"client_key:{key}" if key else None
                facts.append(
                    {
                        "source": source,
                        "time": at,
                        "signal": item.get("board")
                        or event.get("signal_id")
                        or item["id"],
                        "judgement": judgement or "judgement_not_recorded",
                        "order": order or "no order",
                        "reason": reason,
                        "stored": item,
                    }
                )
    orders = {
        row["stored"]["correlation_id"]: row["order"]
        for row in facts
        if row["source"] == "review.live_order_ledger"
        and row["stored"].get("correlation_id")
        and row["order"] != "no order"
    }
    for fact in facts:
        if (
            fact["source"].startswith("review.order_proposals")
            and fact["order"] == "no order"
        ):
            stored = fact["stored"]
            correlation = (
                stored.get("rung_correlation_id")
                if stored.get("rung_index") is not None
                else stored.get("correlation_id")
            )
            fact["order"] = orders.get(correlation, "no order")
    return sorted(facts, key=lambda item: item["time"])


def recorded_books(events: Iterable[Event], targets: list[int]) -> dict[int, Book]:
    books = {}
    pending = set(targets)
    for event in events:
        pending = {target for target in pending if event.at <= target + 5 * NS}
        if not pending:
            break
        if event.book is not None and event.book.depth():
            for target in tuple(pending):
                if event.at >= target:
                    books[target] = event.book
                    pending.remove(target)
    return books


def cost(book: Book, side: str, quantity: Decimal) -> Decimal | None:
    depth = book.depth()
    if depth is None:
        return None
    remaining = quantity
    funds = Decimal(0)
    for level in depth[0 if side == "buy" else 1]:
        taken = min(remaining, level.qty)
        funds += taken * level.price
        remaining -= taken
        if remaining == 0:
            return funds
    return None


def counterfactual(
    market: str, candles: list[dict], root: Path
) -> tuple[dict, list[dict]]:
    bars = {row["time"]: row for row in candles}
    first, last = bars.get(START), bars.get(END - MINUTE)
    low, retest = bars.get(LOW), bars.get(RETEST)
    checks = []
    for stamp, field, expected in (
        (REDUCES[0].replace(second=0) + MINUTE, "open", 77001000),
        (REDUCES[1].replace(second=0) + MINUTE, "open", 74772000),
        (LOW, "low", 70108000),
        (RETEST, "low", 70150000),
    ):
        if market == "KRW-BTC":
            actual = bars.get(stamp, {}).get(field)
            checks.append(
                {
                    "bar": stamp,
                    "field": field,
                    "expected": expected,
                    "stored": actual,
                    "state": "missing"
                    if actual is None
                    else "match"
                    if actual == expected
                    else "mismatch",
                }
            )

    confirmation = None
    trigger_gap = None
    if not low or not retest:
        trigger_gap = "retest_anchor_missing"
    else:
        stamp = RETEST + MINUTE
        while stamp < END:
            bar = bars.get(stamp)
            if not bar:
                trigger_gap = "confirmation_bar_missing"
                break
            if bar["close"] > max(low["low"], retest["high"]):
                confirmation = stamp + MINUTE
                break
            stamp += MINUTE

    reductions = [
        (decision, decision.replace(second=0) + MINUTE, "sell", fraction)
        for decision, fraction in zip(
            REDUCES, (Decimal("0.5"), Decimal("0.25")), strict=True
        )
    ]
    reenter, add = [], []
    if confirmation is not None and confirmation < END:
        reenter.append((confirmation, confirmation, "buy", Decimal("0.75")))
        add.append((confirmation, confirmation, "buy", Decimal("0.5")))
    strategies = {
        "hold": [],
        "reduce_then_reenter": reductions + reenter,
        "retest_add": add,
    }
    targets = [
        parse_time_ns(decision.isoformat()) + NS
        for legs in strategies.values()
        for decision, _, _, _ in legs
    ]
    days = day_range(START.astimezone(UTC).date(), END.astimezone(UTC).date())
    missing = [day.isoformat() for day in days if day_path(root, day, market) is None]
    recording_error = None
    books = {}
    if first and targets:
        try:
            books = recorded_books(iter_market(root, market, days, []), targets)
        except (RecordError, OSError, EOFError):
            recording_error = "recording_unreadable"

    result = {}
    for strategy, legs in strategies.items():
        trades = []
        verified = first is not None and last is not None
        quantity = Decimal(1) / first["open"] if first else None
        pnl = (last["close"] * quantity - 1) if quantity is not None and last else None
        benchmark = pnl
        if strategy != "hold" and trigger_gap:
            verified = False
        for decision, open_at, side, fraction in legs:
            qty = quantity * fraction if quantity is not None else None
            target = parse_time_ns(decision.isoformat()) + NS
            book = books.get(target)
            reference = bars.get(open_at, {}).get("open")
            funds = cost(book, side, qty) if book and qty is not None else None
            sign = 1 if side == "buy" else -1
            fee = funds * FEE if funds is not None else None
            if funds is None or reference is None:
                verified = False
            if pnl is not None and funds is not None:
                pnl += sign * (qty * last["close"] - funds) - fee
            if benchmark is not None and reference is not None:
                benchmark += qty * (
                    sign * (last["close"] - reference) - reference * FEE
                )
            else:
                benchmark = None
            trades.append(
                {
                    "decision_at": decision,
                    "bar_at": open_at,
                    "reference_open": reference,
                    "side": side,
                    "quantity": qty,
                    "book_target_at": format_ns(target),
                    "book_received_at": format_ns(book.at) if book else None,
                    "fill_state": "fill_verified"
                    if funds is not None
                    else "fill_unverified",
                    "fill_reason": None
                    if funds is not None
                    else "insufficient_depth"
                    if book and qty is not None
                    else "starting_bar_missing"
                    if qty is None
                    else "no_book_within_5s",
                    "book_vwap": funds / qty if funds is not None else None,
                    "adverse_slippage_krw": sign * (funds - qty * reference)
                    if funds is not None and reference is not None
                    else None,
                    "fee": fee,
                }
            )
        result[strategy] = {
            "trades": trades,
            "pnl": pnl if verified else None,
            "unverified_bar_only_pnl": benchmark
            if not verified and not (strategy != "hold" and trigger_gap)
            else None,
        }

    expected_bars = int((END - START) / MINUTE)
    gaps = [
        {
            "input": "public.crypto_candles_1m",
            "market": market,
            "state": "stored" if len(bars) == expected_bars else "fetchable-on-request",
            "stored_bars": len(bars),
            "expected_bars": expected_bars,
            "blocked": [
                reason
                for reason in (
                    "starting_bar_missing" if not first else None,
                    "ending_bar_missing" if not last else None,
                    trigger_gap,
                    "next_bar_open_missing"
                    if any(
                        trade["reference_open"] is None
                        for value in result.values()
                        for trade in value["trades"]
                    )
                    else None,
                )
                if reason
            ],
        },
        {
            "input": "fillwire",
            "market": market,
            "state": "stored" if len(missing) < len(days) else "missing",
            "missing_utc_dates": missing,
            "blocked": [
                reason
                for reason in (
                    recording_error,
                    "fill_unverified"
                    if any(
                        trade["fill_state"] == "fill_unverified"
                        for value in result.values()
                        for trade in value["trades"]
                    )
                    else None,
                )
                if reason
            ],
        },
    ]
    return {
        "confirmation_at": confirmation,
        "confirmation_at_window_end": confirmation == END,
        "btc_checks": checks,
        "strategies": result,
        "start_bar": first,
        "end_bar": last,
        "anchor_low": low["low"] if low else None,
        "retest_high": retest["high"] if retest else None,
    }, gaps


def build_case(
    sources: dict[str, list[dict] | None], bars: list[dict], root: Path
) -> dict:
    facts = observations(sources)
    gaps = []
    for source in sources:
        rows = [row for row in facts if row["source"] == source]
        gaps.append(
            {
                "input": source,
                "state": "stored" if rows else "missing",
                "blocked": (
                    ["source_unavailable"]
                    if sources[source] is None
                    else ["no_matching_stored_observations"]
                    if not rows
                    else []
                )
                + (
                    ["reason_not_recorded"]
                    if any(row["reason"] == "reason_not_recorded" for row in rows)
                    else []
                ),
            }
        )
    pilot_source = "public.upbit_execution_pilot_events"
    unattributed = [
        {
            "id": row["id"],
            "occurred_at": row["occurred_at"],
            "reason": row["event"].get("reason") or "reason_not_recorded",
        }
        for row in sources.get(pilot_source) or []
        if row.get("market_unattributed")
    ]
    if unattributed:
        gaps.append(
            {
                "input": pilot_source,
                "state": "stored",
                "blocked": ["legacy_decision_market_unattributed"],
                "decisions": unattributed,
            }
        )
    simulations = {}
    for market in MARKETS:
        simulations[market], market_gaps = counterfactual(
            market, [row for row in bars if row["market"] == market], root
        )
        gaps.extend(market_gaps)
    return {
        "part_1": {
            "window": [START, END],
            "facts": facts,
            "order_attribution": "no order는 해당 행에 연결된 저장 주문 식별자가 없음을 뜻한다. 주문 상태는 조회 시점의 저장 상태다.",
        },
        "part_2": {"label": "HYPOTHETICAL", "rule": RULE, "markets": simulations},
        "part_3": gaps,
    }


def _encode(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _json(value: object, **kwargs) -> str:
    return json.dumps(value, default=_encode, ensure_ascii=False, **kwargs)


def write_case(report: dict, output: Path) -> None:
    facts, hypothetical, gaps = (report[key] for key in ("part_1", "part_2", "part_3"))
    lines = [
        "# Upbit KRW-BTC 하락 사례",
        "",
        "## 1. 저장 관측과 실행 기록",
        "",
        f"{START.isoformat()} → {END.isoformat()}",
        "",
        facts["order_attribution"],
        "",
    ]
    for row in facts["facts"]:
        lines.append(
            f"- {_encode(row['time'])} · {row['source']} · "
            f"{_json(row['signal'])} → {_json(row['judgement'])} → {_json(row['order'])} · "
            f"{_json(row['reason'])} · {_json(row['stored'])}"
        )
    lines += ["", "## 2. HYPOTHETICAL", "", hypothetical["rule"], ""]
    for market, result in hypothetical["markets"].items():
        lines += [f"### {market}", "", "```json", _json(result, indent=2), "```", ""]
    lines += ["## 3. 입력과 판단 공백", ""]
    lines.extend(f"- {_json(gap)}" for gap in gaps)
    directory = output.parent
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise PermissionError(
            "output directory must be owned by the caller and private"
        )
    publish_private(output.with_suffix(".md"), "\n".join(lines) + "\n")
    publish_private(output.with_suffix(".json"), _json(report, indent=2) + "\n")


def publish_private(path: Path, content: str) -> None:
    stream = NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    )
    staged = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)
