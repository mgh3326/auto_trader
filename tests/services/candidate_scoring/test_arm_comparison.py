"""hk 7590: arm comparison reader helpers, end-to-end build and CLI (no DB)."""

import ast
import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.candidate_scoring import arm_comparison as ac
from app.services.candidate_scoring import arm_rules as r
from app.services.retro_v1.symbol_event_versions import StoredEvent, StoredRevision

KR_DECISION = datetime(2026, 11, 27, 1, 0, tzinfo=UTC)  # Fri 10:00 KST
ROOT = Path(__file__).resolve().parents[3]


def _tick(
    ms,
    symbol="005930",
    session="krx_regular",
    ask="70100",
    ask_qty="50",
    bid="70000",
    bid_qty="30",
):
    ts = datetime.fromtimestamp(ms / 1000, UTC).isoformat().replace("+00:00", "Z")
    return (
        f"{ms}-0",
        {
            "symbol": symbol,
            "ts": ts,
            "price": "",
            "bid1": bid,
            "bid_qty": bid_qty,
            "ask1": ask,
            "ask_qty": ask_qty,
            "session": session,
        },
    )


def test_first_stream_quote_takes_the_next_tick_with_size():
    at_ms = int(KR_DECISION.timestamp() * 1000)
    entries = [
        _tick(at_ms - 1000),  # before the decision: not next
        _tick(at_ms + 100, symbol="000660"),
        _tick(at_ms + 200, ask_qty="0"),  # empty side skipped
        _tick(at_ms + 300, ask="70200", ask_qty="20"),
    ]
    found = ac.first_stream_quote(
        entries,
        market="kr",
        symbol="005930",
        side_field="ask",
        at=KR_DECISION,
        truncated=False,
    )
    assert found.quote is not None
    [tier] = found.quote.tiers
    assert (tier.price, tier.available_quantity) == (Decimal("70200"), Decimal(20))
    bid = ac.first_stream_quote(
        entries,
        market="kr",
        symbol="005930",
        side_field="bid",
        at=KR_DECISION,
        truncated=False,
    )
    assert bid.quote.tiers[0].price == Decimal("70000")
    late = [_tick(at_ms + 61_000)]
    assert (
        ac.first_stream_quote(
            late,
            market="kr",
            symbol="005930",
            side_field="ask",
            at=KR_DECISION,
            truncated=False,
        ).reason
        == "no_quote"
    )
    assert (
        ac.first_stream_quote(
            [],
            market="kr",
            symbol="005930",
            side_field="ask",
            at=KR_DECISION,
            truncated=True,
        ).reason
        == "quote_scan_truncated"
    )
    nxt = [_tick(at_ms + 100, session="nxt_pre")]
    assert (
        ac.first_stream_quote(
            nxt,
            market="kr",
            symbol="005930",
            side_field="ask",
            at=KR_DECISION,
            truncated=False,
        ).quote
        is None
    )


class FakePipeline:
    def __init__(self, head, window):
        self.head, self.window, self.calls = head, window, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def xrange(self, key, start, end, count=None):
        assert key == "quotes:toss"
        self.calls.append((start, end, count))

    async def execute(self):
        return [self.head, self.window]


class FakeRedis:
    def __init__(self, head, window):
        self.pipe = FakePipeline(head, window)
        self.transaction = None

    def pipeline(self, transaction):
        self.transaction = transaction
        return self.pipe


def test_toss_stream_reads_head_and_window_in_one_transaction():
    """hk 7590 review: a trimmed first quote is never replaced by a later one."""
    at_ms = int(KR_DECISION.timestamp() * 1000)
    later = _tick(at_ms + 30_000, ask="70500")
    # Trimmed: the head is after the decision, a later quote is still there.
    trimmed = FakeRedis([_tick(at_ms + 10_000)], [later])
    result = asyncio.run(
        ac.TossStreamQuotes(trimmed, "kr").next_quote("005930", "ask", KR_DECISION)
    )
    assert result.reason == "quote_history_unavailable"
    assert trimmed.transaction is True
    assert [c[0] for c in trimmed.pipe.calls] == ["-", str(at_ms)]
    kept = FakeRedis([_tick(at_ms - 60_000)], [later])
    ok = asyncio.run(
        ac.TossStreamQuotes(kept, "kr").next_quote("005930", "ask", KR_DECISION)
    )
    assert ok.quote.tiers[0].price == Decimal("70500")
    empty = FakeRedis([], [])
    assert (
        asyncio.run(
            ac.TossStreamQuotes(empty, "kr").next_quote("005930", "ask", KR_DECISION)
        ).reason
        == "quote_history_unavailable"
    )


def test_upbit_tiers_bound_quantity_conservatively():
    """hk 7590 review: bid depth never proves more units than the book shows."""
    row = {
        "best_bid": Decimal("99990"),
        "best_ask": Decimal("100010"),
        "book_received_at": KR_DECISION,
        "event_at": KR_DECISION,
        # 1,000,000 KRW of bids all at 99,990: 10.001 units.
        "depth": {"bid_10bp": "1000000", "bid_25bp": "1000000", "ask_10bp": "500000"},
    }
    bid = ac.upbit_band_quote(row, "bid").quote
    mid = Decimal(100000)
    assert bid.tiers[0].price == mid * Decimal("0.999")
    shown = Decimal(1000000) / Decimal(99990)
    assert all(tier.available_quantity <= shown for tier in bid.tiers)
    # 10.005 units would pass a notional check at the band edge; not here.
    assert (
        r.fill(r.QuoteLookup(bid), market="upbit", quantity=Decimal("10.005")).outcome
        == r.OUT_UNFILLED
    )
    ask = ac.upbit_band_quote(row, "ask").quote
    cap = mid * Decimal("1.001")
    assert ask.tiers[0] == r.QuoteTier(cap, Decimal(500000) / cap)
    crossed = {**row, "best_bid": Decimal("100020")}
    assert ac.upbit_band_quote(crossed, "ask").reason == "stored_book_unusable"


def test_upbit_exit_uses_the_wider_band_for_a_larger_position():
    """hk 7590 review: band choice follows the open quantity, not the notional."""
    row = {
        "best_bid": Decimal("99"),
        "best_ask": Decimal("101"),
        "book_received_at": KR_DECISION,
        "event_at": KR_DECISION,
        "depth": {"bid_10bp": "990000", "bid_25bp": "5000000"},
    }
    bid = ac.upbit_band_quote(row, "bid")
    # 12 units: the 10 bp band proves 10,000, the 25 bp band about 50,505.
    result = r.fill(bid, market="upbit", quantity=Decimal(12000))
    assert (result.outcome, result.price) == (
        r.OUT_FILLED,
        Decimal(100) * Decimal("0.9975"),
    )


def test_account_state_confirms_holdings_and_cash():
    rows = [
        {
            "account": "kis:main",
            "holdings": [
                {"symbol": "005930", "quantity": "3", "currency": "KRW"},
                {"symbol": "AAPL", "quantity": "1", "currency": "USD"},
            ],
            "cash": {"KRW": "0", "USD": "12.5"},
            "reasons": [],
            "observed_at": KR_DECISION - timedelta(hours=2),
        },
        {
            "account": "upbit:main",
            "holdings": [],
            "cash": {"KRW": "1"},
            "reasons": [],
            "observed_at": KR_DECISION,
        },
    ]
    kr = ac.account_state("kr", rows, KR_DECISION)
    assert (kr.held, kr.holdings_state, kr.cash) == (
        {"005930": Decimal(3)},
        "confirmed",
        Decimal(0),
    )
    us = ac.account_state("us", rows, KR_DECISION)
    assert (us.held, us.cash) == ({"AAPL": Decimal(1)}, Decimal("12.5"))
    stale = ac.account_state("kr", rows, KR_DECISION + timedelta(days=8))
    assert stale.holdings_state == "stale"
    partial = [
        {**rows[0], "reasons": ["holdings_completeness_unknown"], "cash": {"KRW": None}}
    ]
    state = ac.account_state("kr", partial, KR_DECISION)
    assert (state.holdings_state, state.cash) == ("unconfirmed", None)
    assert (
        ac.account_state("binance", rows, KR_DECISION).holdings_state == "unavailable"
    )


def _event(**overrides):
    base = {
        "id": 1,
        "event_uuid": "u",
        "source": "dart",
        "category": "disclosure",
        "market": "kr",
        "source_event_id": "20261127000123",
        "source_url": None,
        "symbol": "005930",
        "symbols": None,
        "event_date": date(2026, 11, 27),
        "status": None,
        "first_received_at": datetime(2026, 11, 27, 0, 40, tzinfo=UTC),
        "updated_at": datetime(2026, 11, 27, 0, 40, tzinfo=UTC),
        "receipt_text": "2026-11-27 09:31",
    }
    return StoredEvent(**{**base, **overrides})


def _record(event, *, family=r.FAMILY_DISCLOSURE, revisions=(), clock=None):
    return ac.EventRecord(family, event, tuple(revisions), clock, None)


def _at(record, market="kr", symbol="005930", decision=KR_DECISION):
    return ac.event_input_at(record, market=market, symbol=symbol, decision=decision)


W18 = KR_DECISION - timedelta(hours=18)


def test_dart_row_unchanged_since_the_decision_is_usable():
    item = _at(_record(_event()))
    assert item.source_id == "20261127000123"
    assert item.published_at == datetime(2026, 11, 27, 0, 31, tzinfo=UTC)
    assert (
        r.classify_input(item, decision=KR_DECISION, window_start=W18) == r.INPUT_USABLE
    )


def test_dart_receipt_time_enriched_after_the_decision_is_not_usable():
    """hk 7590 review: a later rewrite cannot open arm B."""
    later = _event(updated_at=KR_DECISION + timedelta(hours=8))
    item = _at(_record(later))
    assert item.published_at is None and item.version_state == r.VERSION_REWRITTEN
    assert (
        r.classify_input(item, decision=KR_DECISION, window_start=W18)
        == r.INPUT_REVISED
    )


def test_dart_symbol_backfilled_later_proves_no_link():
    backfilled = _event(symbol_resolution_reason="no_registry_match")
    item = _at(_record(backfilled))
    assert item.version_state == r.VERSION_UNPROVEN
    state = r.classify_input(item, decision=KR_DECISION, window_start=W18)
    assert state == r.INPUT_VERSION_UNPROVEN


def _benzinga(status, revisions=(), clock="bmo", **overrides):
    fields = {
        "source": "benzinga",
        "category": "earnings",
        "market": "us",
        "symbol": "AAPL",
        "source_event_id": "bz-1",
        "status": status,
        "event_date": date(2026, 11, 27),
        "receipt_text": None,
        "first_received_at": datetime(2026, 11, 26, 20, tzinfo=UTC),
        "updated_at": datetime(2026, 11, 26, 20, tzinfo=UTC),
    }
    event = _event(**{**fields, **overrides})
    return _record(event, family=r.FAMILY_EARNINGS, revisions=revisions, clock=clock)


US_DECISION = datetime(2026, 11, 27, 14, 35, tzinfo=UTC)  # 09:35 ET


def test_scheduled_benzinga_entry_never_opens_b():
    """hk 7590 review: a passed schedule clock is not a release."""
    assert (
        _at(_benzinga("scheduled"), market="us", symbol="AAPL", decision=US_DECISION)
        is None
    )
    assert (
        _at(_benzinga("tentative"), market="us", symbol="AAPL", decision=US_DECISION)
        is None
    )


def test_benzinga_release_needs_the_released_version_known_at_the_decision():
    seen = datetime(2026, 11, 26, 20, tzinfo=UTC)
    released_late = US_DECISION + timedelta(hours=2)
    log = [
        StoredRevision(
            1,
            seen,
            None,
            {
                "ticker": "AAPL",
                "date": "2026-11-27",
                "time": "07:00:00",
                "date_confirmed": 1,
            },
        ),
        StoredRevision(
            2,
            released_late,
            None,
            {"ticker": "AAPL", "date": "2026-11-27", "time": "07:00:00", "eps": "1.2"},
        ),
    ]
    # The row is released now, but at 09:35 ET only the scheduled version existed.
    later = _benzinga("released", revisions=log, updated_at=released_late)
    assert _at(later, market="us", symbol="AAPL", decision=US_DECISION) is None
    on_time = _benzinga(
        "released",
        revisions=[
            StoredRevision(
                1,
                seen,
                None,
                {
                    "ticker": "AAPL",
                    "date": "2026-11-27",
                    "time": "07:00:00",
                    "eps": "1.2",
                },
            )
        ],
    )
    item = _at(on_time, market="us", symbol="AAPL", decision=US_DECISION)
    assert item.published_at == datetime(2026, 11, 27, 12, tzinfo=UTC)
    window = US_DECISION - timedelta(hours=18)
    assert (
        r.classify_input(item, decision=US_DECISION, window_start=window)
        == r.INPUT_USABLE
    )


def test_event_received_after_the_decision_is_late():
    late = _event(first_received_at=KR_DECISION + timedelta(minutes=1))
    item = _at(_record(late))
    assert (
        r.classify_input(item, decision=KR_DECISION, window_start=W18)
        == r.INPUT_RECEIVED_LATE
    )


def test_news_inputs_use_the_link_first_sighting():
    rows = [
        {
            "symbol": "005930",
            "id": 9,
            "feed_source": "naver_item_news",
            "published_at": KR_DECISION - timedelta(hours=1),
            "published_precision": "minute",
            "first_received_at": KR_DECISION - timedelta(minutes=55),
            "revised_at": None,
            "first_seen_at": datetime(2026, 11, 27, 1, 5),  # naive UTC, after decision
            "status": "confirmed",
            "judged_at": datetime(2026, 11, 27, 0, 50),
        }
    ]
    [item] = ac.news_inputs(rows, {"005930": "005930"})
    assert item.first_received_at == datetime(2026, 11, 27, 1, 5, tzinfo=UTC)
    state = r.classify_input(
        item, decision=KR_DECISION, window_start=KR_DECISION - timedelta(hours=18)
    )
    assert state == r.INPUT_RECEIVED_LATE


def test_exit_schedule_is_shared_and_bounded():
    at, reason = ac.exit_time(r.SOURCE_DETECTION, "kr", KR_DECISION, "30m")
    assert (at, reason) == (KR_DECISION + timedelta(minutes=30), None)
    session, _ = ac.exit_time(r.SOURCE_DETECTION, "kr", KR_DECISION, "session")
    assert session == datetime(2026, 11, 27, 6, 15, tzinfo=UTC)  # 15:15 KST
    late = datetime(2026, 11, 27, 6, 0, tzinfo=UTC)
    assert ac.exit_time(r.SOURCE_DETECTION, "kr", late, "30m") == (
        None,
        r.H_CROSSES_SESSION_END,
    )
    next_day, _ = ac.exit_time(r.SOURCE_RUN, "kr", KR_DECISION, "1d")
    assert next_day == datetime(2026, 11, 30, 6, 15, tzinfo=UTC)  # Monday
    crypto, _ = ac.exit_time(r.SOURCE_RUN, "upbit", KR_DECISION, "3d")
    assert crypto == KR_DECISION + timedelta(days=3)


def test_event_window_starts_at_the_previous_close():
    assert ac.event_window_start("kr", KR_DECISION) == datetime(
        2026, 11, 26, 6, 30, tzinfo=UTC
    )
    assert ac.event_window_start("upbit", KR_DECISION) == KR_DECISION - timedelta(
        hours=24
    )


def _run():
    factors = {name: {"percentile": "9/10"} for name in r.CORE_PRICE_FACTORS}
    low = {name: {"percentile": "1/2"} for name in r.CORE_PRICE_FACTORS}
    return {
        "id": "11111111-1111-1111-1111-111111111111",
        "market": "kr",
        "session": "regular",
        "cutoff_at": KR_DECISION,
        "payload": {
            "rules": {
                side: {
                    name: {"weight": "1", "direction": 1}
                    for name in r.CORE_PRICE_FACTORS
                }
                for side in ("buy", "sell")
            },
            "buy": [
                {
                    "symbol": "005930",
                    "buy_strength": "3/4",
                    "factors": factors,
                    "exclusion_reason": None,
                },
                {
                    "symbol": "000660",
                    "buy_strength": "2/3",
                    "factors": factors,
                    "exclusion_reason": None,
                },
                {
                    "symbol": "035420",
                    "buy_strength": "1/2",
                    "factors": low,
                    "exclusion_reason": None,
                },
                {
                    "symbol": "122630",
                    "buy_strength": None,
                    "factors": factors,
                    "exclusion_reason": "leveraged_or_inverse_etf",
                },
            ],
            "sell": [
                {
                    "symbol": "005930",
                    "reduce_basis": "1/2",
                    "factors": factors,
                    "exclusion_reason": None,
                },
                {
                    "symbol": "999999",
                    "reduce_basis": "1/2",
                    "factors": factors,
                    "exclusion_reason": None,
                },
            ],
        },
    }


class FakeQuotes:
    def __init__(self):
        self.calls = []

    async def next_quote(self, symbol, side_field, at):
        self.calls.append((symbol, side_field, at))
        price = Decimal("70000") if at == KR_DECISION else Decimal("71000")
        tier = r.QuoteTier(price, Decimal("1e9"))
        return r.QuoteLookup(r.Quote((tier,), at, at, "fake"))


def test_compare_end_to_end(monkeypatch):
    disclosure = _record(
        _event(
            receipt_text="2026-11-27 09:30",
            first_received_at=KR_DECISION - timedelta(minutes=20),
            updated_at=KR_DECISION - timedelta(minutes=20),
        )
    )

    async def inputs(db, market, symbols, floor, ceiling):
        return {"005930": [disclosure]}, []

    async def partitions(db, market, start, end):
        return []

    async def account(db, market, cutoff):
        return ac.AccountState({"005930": Decimal(1)}, "confirmed", Decimal("5000000"))

    monkeypatch.setattr(ac, "load_inputs", inputs)
    monkeypatch.setattr(ac, "load_partitions", partitions)
    monkeypatch.setattr(ac, "load_account_state", account)
    stored = ac.decisions_from_run(_run())
    quotes = FakeQuotes()
    as_of = KR_DECISION + timedelta(days=30)
    comparison = asyncio.run(ac.compare(None, stored, quotes, as_of=as_of))
    choices = comparison.choices
    run = "run:11111111-1111-1111-1111-111111111111"
    assert choices[f"{run}:buy:005930"]["B"].entered
    assert not choices[f"{run}:buy:000660"]["B"].entered
    assert choices[f"{run}:buy:000660"]["B"].reason == "event_not_collected"
    assert (
        choices[f"{run}:buy:122630"]["A"].reason == "excluded:leveraged_or_inverse_etf"
    )
    assert choices[f"{run}:sell:999999"]["A"].reason == "not_held"
    # C has B's single trade: the tie at 9/10 breaks on the symbol.
    assert choices[f"{run}:buy:000660"]["C"].entered
    body = ac.report(
        comparison,
        market="kr",
        start=KR_DECISION - timedelta(days=1),
        end=KR_DECISION + timedelta(days=1),
        as_of=as_of,
        sources=(r.SOURCE_RUN,),
        quote_source="fake",
        include_trades=True,
    )
    json.dumps(body, default=str)
    groups = {(g["side"], g["horizon"], g["arm"]): g for g in body["groups"]}
    a1 = groups[("buy", "1d", "A")]
    assert a1["sample_count"] == 2 and a1["entry_outcomes"] == {r.OUT_FILLED: 2}
    b1 = groups[("buy", "1d", "B")]
    assert b1["sample_count"] == 1 and Decimal(b1["gains_missed"]) > 0
    assert body["event_states"]["scoring_run"]["found"] == 2  # buy + sell 005930
    # One entry quote per decision, shared by its arms; one exit per horizon.
    entry_calls = [c for c in quotes.calls if c[2] == KR_DECISION]
    assert len(entry_calls) == len(set(entry_calls))
    # The confirmed holding is one share, so the sale is one share.
    sells = [t for t in body["trades"] if t["key"] == f"{run}:sell:005930"]
    assert sells and {t["quantity"] for t in sells} == {"1"}
    rows = {row["key"]: row for row in body["decision_rows"]}
    [disclosure_row] = rows[f"{run}:buy:005930"]["events"]["inputs"]
    assert disclosure_row["state"] == r.INPUT_USABLE
    assert disclosure_row["source_id"] == "20261127000123"


def test_limits_cut_whole_decision_groups():
    """hk 7590 review: a cap never splits one detection time or cutoff."""
    end = KR_DECISION + timedelta(days=1)
    t1, t2 = KR_DECISION, KR_DECISION + timedelta(minutes=5)
    rows = [{"detected_at": t1, "symbol": s} for s in ("A", "B")] + [
        {"detected_at": t2, "symbol": s} for s in ("A", "B")
    ]
    kept, cover = ac.cut_whole_groups(rows[:4], 3, "detected_at", end)
    assert [row["detected_at"] for row in kept] == [t1, t1]
    assert (cover.truncated, cover.effective_end, cover.rows) == (True, t2, 2)
    kept, cover = ac.cut_whole_groups(rows[:2], 3, "detected_at", end)
    assert (len(kept), cover.truncated, cover.effective_end) == (2, False, end)


def test_report_flags_truncation():
    body = ac.report(
        ac.Comparison(),
        market="kr",
        start=KR_DECISION,
        end=KR_DECISION + timedelta(days=1),
        as_of=KR_DECISION + timedelta(days=2),
        sources=(r.SOURCE_DETECTION,),
        quote_source="none",
        include_trades=False,
        coverage={r.SOURCE_DETECTION: ac.SourceCoverage(2, True, KR_DECISION)},
    )
    assert body["truncated"] is True
    assert (
        body["coverage"][r.SOURCE_DETECTION]["effective_end"] == KR_DECISION.isoformat()
    )


def test_decision_from_detection_uses_the_stored_candidate():
    row = {
        "symbol": "005930",
        "rule": "scored_sell_v1",
        "session_date": date(2026, 11, 27),
        "detected_at": KR_DECISION,
        "payload": {
            "candidate": {"symbol": "005930", "factors": {}},
            "rules": {},
            "score": "1/3",
        },
    }
    item = ac.decision_from_detection(row, "kr")
    assert (item.side, item.session, item.stored_score) == ("sell", "regular", "1/3")
    assert item.group.endswith(":sell")


def test_cli_parse_and_atomic_write(tmp_path):
    from scripts import candidate_arm_comparison as cli

    args = cli.parse_args(
        [
            "--market",
            "kr",
            "--from",
            "2026-11-01T00:00:00+09:00",
            "--to",
            "2026-12-01T00:00:00+09:00",
            "--out",
            str(tmp_path / "r.json"),
        ]
    )
    assert args.source == "both" and args.limit == 500
    with pytest.raises(SystemExit):
        cli.parse_args(
            [
                "--market",
                "kr",
                "--from",
                "2026-11-01T00:00:00",
                "--to",
                "2026-12-01T00:00:00+09:00",
                "--out",
                "x",
            ]
        )
    with pytest.raises(SystemExit):
        cli.parse_args(
            [
                "--market",
                "kr",
                "--from",
                "2026-12-01T00:00:00+09:00",
                "--to",
                "2026-11-01T00:00:00+09:00",
                "--out",
                "x",
            ]
        )
    cli.write_report(tmp_path / "r.json", {"a": Decimal(1)})
    assert json.loads((tmp_path / "r.json").read_text()) == {"a": "1"}
    assert [p.name for p in tmp_path.iterdir()] == ["r.json"]


def test_cli_opens_a_read_only_transaction():
    from scripts import candidate_arm_comparison as cli

    seen = []

    class Db:
        async def execute(self, statement):
            seen.append(str(statement))

    asyncio.run(cli.begin_read_only(Db()))
    assert seen[0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    assert seen[1].startswith("SET LOCAL statement_timeout")


def _imports(path):
    tree = ast.parse(path.read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


@pytest.mark.parametrize(
    "path",
    [
        "app/services/candidate_scoring/arm_rules.py",
        "app/services/candidate_scoring/arm_comparison.py",
        "scripts/candidate_arm_comparison.py",
    ],
)
def test_no_broker_order_or_writer_imports(path):
    banned = ("app.services.brokers", "order", "ledger", "approval", "early_store")
    for name in _imports(ROOT / path):
        assert not any(word in name for word in banned), name


def test_reader_sql_only_selects():
    source = (
        (ROOT / "app/services/candidate_scoring/arm_comparison.py").read_text().upper()
    )
    for word in (
        "INSERT ",
        "UPDATE ",
        "DELETE ",
        "TRUNCATE ",
        "XADD",
        "XGROUP",
        "XACK",
    ):
        assert word not in source, word


def test_rules_module_has_no_io_imports():
    names = _imports(ROOT / "app/services/candidate_scoring/arm_rules.py")
    assert not any(n.startswith(("sqlalchemy", "redis", "app.")) for n in names)
