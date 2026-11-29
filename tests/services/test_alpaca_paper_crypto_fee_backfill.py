"""hk 6890: feed reads, the fee backfill pass and the ledger write statements.

No database: the real ledger writes run in CI
(``test_alpaca_paper_crypto_fee_ledger_db.py``).
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy.dialects import postgresql

from app.models.review import AlpacaPaperOrderLedger
from app.services.alpaca_paper_crypto_fee_backfill import (
    AlpacaPaperCryptoFeeBackfill,
)
from app.services.alpaca_paper_crypto_fee_feeds import (
    read_crypto_fee_feeds,
)
from app.services.alpaca_paper_ledger_service import (
    CRYPTO_FEE_PENDING_REASONS,
    CRYPTO_FEE_RETIRED_REASONS,
    AlpacaPaperLedgerService,
)
from app.services.brokers.alpaca.config import AlpacaPaperSettings
from app.services.brokers.alpaca.endpoints import PAPER_TRADING_BASE_URL
from app.services.brokers.alpaca.schemas import AccountActivity, Fill
from app.services.brokers.alpaca.service import AlpacaPaperBrokerService

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = json.loads(
    (ROOT / "tests/fixtures/alpaca_paper_crypto_fee_activities.json").read_text()
)
BUY = FIXTURE["observed_btc_buy"]
# Past PENDING_FEE_DAYS of the 2026-11-28 fills, so a matching fee is final (hk 7225).
TODAY = date(2026, 12, 1)


def fill(**changes) -> Fill:
    return Fill.model_validate({**BUY["fill"], **changes})


def fee(**changes) -> AccountActivity:
    return AccountActivity.model_validate({**BUY["fee"], **changes})


class Feed:
    """Newest-first pages by ``page_token``; GET reads only."""

    def __init__(self, fills=(), cfee=(), fee_rows=()):
        self.fills = list(fills)
        self.activities = {"CFEE": list(cfee), "FEE": list(fee_rows)}
        self.calls: list[tuple[str, str | None]] = []
        self.fail = False

    def _page(self, rows, token, size):
        start = 0 if token is None else [r.id for r in rows].index(token) + 1
        return rows[start : start + size]

    async def list_fills(self, *, page_token, page_size, direction):
        assert direction == "desc"
        if self.fail:
            raise TimeoutError("synthetic")
        self.calls.append(("FILL", page_token))
        return self._page(self.fills, page_token, page_size)

    async def list_account_activities(
        self, activity_type, *, page_token, page_size, direction
    ):
        assert direction == "desc"
        self.calls.append((activity_type, page_token))
        return self._page(self.activities[activity_type], page_token, page_size)


def many_fills(count: int, day: str) -> list[Fill]:
    return [
        fill(
            id=f"{day}-{index}",
            order_id=f"order-{day}-{index}",
            symbol="ETH/USD",
            transaction_time=f"{day}T10:00:00Z",
        )
        for index in range(count)
    ]


@pytest.mark.asyncio
async def test_feeds_page_to_the_end_and_read_both_fee_types():
    feed = Feed(
        fills=[*many_fills(100, "2026-11-28"), fill()],
        cfee=[fee()],
        fee_rows=[fee(id="usd", activity_type="FEE")],
    )
    feeds = await read_crypto_fee_feeds(feed, since=date(2026, 11, 27))
    assert len(feeds.fills) == 101
    assert [row.id for row in feeds.activities] == [BUY["fee"]["id"], "usd"]
    assert feed.calls[:2] == [("FILL", None), ("FILL", "2026-11-28-99")]


@pytest.mark.asyncio
async def test_feeds_stop_after_a_whole_page_older_than_the_wanted_date():
    feed = Feed(fills=[*many_fills(100, "2026-11-28"), *many_fills(200, "2026-11-01")])
    feeds = await read_crypto_fee_feeds(feed, since=date(2026, 11, 27))
    assert len(feeds.fills) == 200
    assert len([c for c in feed.calls if c[0] == "FILL"]) == 2


@pytest.mark.asyncio
async def test_an_undated_row_does_not_end_the_read_early():
    old = many_fills(100, "2026-11-01")
    old[0] = old[0].model_copy(update={"transaction_time": None})
    feed = Feed(fills=[*old, fill()])
    feeds = await read_crypto_fee_feeds(feed, since=date(2026, 11, 27))
    assert len(feeds.fills) == 101


@pytest.mark.asyncio
async def test_a_page_limited_feed_returns_its_fully_covered_range():
    feed = Feed(fills=many_fills(200, "2026-11-28"))
    feeds = await read_crypto_fee_feeds(feed, since=date(2026, 11, 27), max_pages=1)
    assert len(feeds.fills) == 100
    assert feeds.since == date(2026, 11, 29)


@pytest.mark.asyncio
async def test_backfill_completes_after_more_than_ten_thousand_newer_fills():
    later = [
        fill(
            id=f"later-{index}",
            order_id=f"later-order-{index}",
            symbol="ETH/USD",
            side="sell",
            transaction_time=(date(2026, 11, 29) - timedelta(days=index)).isoformat()
            + "T10:00:00Z",
        )
        for index in range(10_000)
    ]
    old = ledger_row(
        1,
        broker_order_id="old-order",
        fee_evidence_reason="fee_activity_missing",
        created_at=datetime(1990, 1, 1, tzinfo=UTC),
        submitted_at=datetime(1990, 1, 1, tzinfo=UTC),
    )
    current = ledger_row(
        2,
        created_at=datetime(1990, 1, 1, tzinfo=UTC),
        submitted_at=datetime(1990, 1, 1, tzinfo=UTC),
    )
    ledger = Ledger(old, current)
    broker = Feed(fills=[later[0], fill(), *later[1:]], cfee=[fee()])

    report = await AlpacaPaperCryptoFeeBackfill(ledger, broker).run(
        commit=True, today=TODAY
    )

    assert [
        (item["ledger_id"], item["reason"], item["write"]) for item in report["items"]
    ] == [
        (2, None, "booked"),
    ]
    assert ledger.rows[1].fee_amount is None
    assert ledger.rows[1].fee_evidence_reason == "fee_activity_missing"
    assert ledger.rows[2].fee_amount == Decimal("0.000001751")
    assert len([call for call in broker.calls if call[0] == "FILL"]) == 100
    rerun = await AlpacaPaperCryptoFeeBackfill(ledger, broker).run(
        commit=True, today=TODAY
    )
    assert rerun == {"dry_run": False, "count": 0, "items": []}
    assert ledger.rows[1].fee_evidence_reason == "fee_activity_missing"


class DocumentedTransport:
    """Serves the activity endpoints' JSON to the real paper broker service."""

    def __init__(self):
        self.requests: list[tuple[str, str]] = []

    async def request(self, method, path, **kwargs):
        self.requests.append((method, path))
        body = {
            "/v2/account/activities/FILL": [BUY["fill"]],
            "/v2/account/activities/CFEE": [BUY["fee"]],
            "/v2/account/activities/FEE": [],
        }[path]
        return httpx.Response(200, json=body)


@pytest.mark.asyncio
async def test_documented_json_through_the_real_broker_service_books_the_fee():
    transport = DocumentedTransport()
    broker = AlpacaPaperBrokerService(
        transport=transport,
        settings=AlpacaPaperSettings(
            api_key="pk-test", api_secret="sk-test", base_url=PAPER_TRADING_BASE_URL
        ),
    )
    ledger = Ledger(ledger_row(1))
    report = await AlpacaPaperCryptoFeeBackfill(ledger, broker).run(
        commit=True, today=TODAY
    )
    assert report["items"][0]["write"] == "booked"
    assert ledger.rows[1].fee_amount == Decimal("0.000001751")
    assert {method for method, _ in transport.requests} == {"GET"}


@pytest.mark.asyncio
async def test_a_matching_fee_inside_the_posting_window_stays_pending():
    # hk 7225: a sum that matches a valid rate can still be a partial posting, so
    # inside PENDING_FEE_DAYS of the fill day it is recorded as pending, not booked.
    transport = DocumentedTransport()
    broker = AlpacaPaperBrokerService(
        transport=transport,
        settings=AlpacaPaperSettings(
            api_key="pk-test", api_secret="sk-test", base_url=PAPER_TRADING_BASE_URL
        ),
    )
    ledger = Ledger(ledger_row(1))
    report = await AlpacaPaperCryptoFeeBackfill(ledger, broker).run(
        commit=True, today=date(2026, 11, 29)
    )
    assert report["items"][0]["write"] == "pending_recorded"
    assert report["items"][0]["reason"] == "fee_pending_eod"
    assert ledger.rows[1].fee_amount is None


def ledger_row(ledger_id: int, **changes) -> SimpleNamespace:
    values = {
        "id": ledger_id,
        "client_order_id": f"rob74-crypto-{ledger_id}",
        "broker_order_id": "synthetic-btc-buy",
        "execution_symbol": "BTC/USD",
        "side": "buy",
        "filled_qty": Decimal("0.000700000000000000"),
        "submitted_at": datetime(2026, 11, 28, 10, tzinfo=UTC),
        "created_at": datetime(2026, 11, 28, 10, tzinfo=UTC),
        "fee_amount": None,
        "fee_evidence_reason": None,
        **changes,
    }
    return SimpleNamespace(**values)


class Ledger:
    """In-memory stand-in with the service's no-overwrite results."""

    def __init__(self, *rows):
        self.rows = {row.id: row for row in rows}
        self.pages: list[int] = []
        self.fail_ids: set[int] = set()
        self.fail_once_ids: set[int] = set()
        self.fail_once_pending_ids: set[int] = set()
        self.session = SimpleNamespace(rollback=AsyncMock())

    async def list_crypto_fee_candidates(self, *, after_id, limit, client_order_id):
        self.pages.append(after_id)
        return [
            row
            for key, row in sorted(self.rows.items())
            if key > after_id
            and row.fee_amount is None
            and (
                client_order_id is not None
                or row.fee_evidence_reason not in CRYPTO_FEE_RETIRED_REASONS
            )
            and client_order_id in {None, row.client_order_id}
        ][:limit]

    async def count_crypto_fee_orders_by_broker_order_id(self, broker_order_ids):
        return {
            broker_order_id: sum(
                row.broker_order_id == broker_order_id for row in self.rows.values()
            )
            for broker_order_id in broker_order_ids
        }

    async def record_crypto_fee(self, ledger_id, **values):
        if ledger_id in self.fail_once_ids:
            self.fail_once_ids.remove(ledger_id)
            raise RuntimeError("synthetic write failure")
        if ledger_id in self.fail_ids:
            raise RuntimeError("synthetic write failure")
        row = self.rows[ledger_id]
        row.fee_amount = values["fee_amount"]
        row.fee_currency = values["fee_currency"]
        row.net_received_qty = values["net_received_qty"]
        row.fee_evidence_reason = None
        return "booked"

    async def record_crypto_fee_pending(self, ledger_id, *, reason, **_):
        if ledger_id in self.fail_once_pending_ids:
            self.fail_once_pending_ids.remove(ledger_id)
            raise RuntimeError("synthetic pending-write failure")
        row = self.rows[ledger_id]
        if row.fee_evidence_reason == reason:
            return "unchanged"
        row.fee_evidence_reason = reason
        return "pending_recorded"


def unresolved_then_resolvable() -> Ledger:
    """The oldest orders can never resolve; the newest one can."""
    return Ledger(
        ledger_row(1, broker_order_id=None),
        ledger_row(2, broker_order_id="order-without-fills"),
        ledger_row(3),
    )


@pytest.mark.asyncio
async def test_backfill_advances_past_unresolved_orders():
    ledger = unresolved_then_resolvable()
    broker = Feed(fills=[fill()], cfee=[fee()])
    report = await AlpacaPaperCryptoFeeBackfill(ledger, broker).run(
        commit=True, today=TODAY, batch_size=1
    )
    assert [(i["ledger_id"], i["reason"], i["write"]) for i in report["items"]] == [
        (1, "broker_order_id_missing", "pending_recorded"),
        (2, "fee_fill_set_incomplete", "pending_recorded"),
        (3, None, "booked"),
    ]
    assert ledger.pages == [0, 1, 2, 3]
    assert ledger.rows[3].fee_amount == Decimal("0.000001751")
    assert ledger.rows[3].net_received_qty == Decimal("0.000698249")
    assert report["items"][2]["fee_amount"] == "0.000001751"


@pytest.mark.asyncio
async def test_a_second_pass_is_idempotent():
    ledger = unresolved_then_resolvable()
    broker = Feed(fills=[fill()], cfee=[fee()])
    service = AlpacaPaperCryptoFeeBackfill(ledger, broker)
    await service.run(commit=True, today=TODAY)
    booked = vars(ledger.rows[3]).copy()
    second = await service.run(commit=True, today=TODAY)
    assert [i["ledger_id"] for i in second["items"]] == [2]
    assert {i["write"] for i in second["items"]} == {"unchanged"}
    assert vars(ledger.rows[3]) == booked


@pytest.mark.asyncio
async def test_the_read_starts_before_the_claim_even_if_the_submit_was_recorded_late():
    late = ledger_row(3, submitted_at=datetime(2026, 12, 5, tzinfo=UTC))
    report = await AlpacaPaperCryptoFeeBackfill(
        Ledger(late), Feed(fills=[fill()], cfee=[fee()])
    ).run(today=date(2026, 12, 6))
    assert report["items"][0]["reason"] is None


@pytest.mark.asyncio
async def test_preview_writes_nothing():
    ledger = Ledger(ledger_row(3))
    report = await AlpacaPaperCryptoFeeBackfill(
        ledger, Feed(fills=[fill()], cfee=[fee()])
    ).run(today=TODAY)
    assert report["dry_run"] is True
    assert "write" not in report["items"][0]
    assert ledger.rows[3].fee_amount is None


@pytest.mark.asyncio
async def test_a_failed_write_does_not_stop_later_orders():
    eth = fill(id="eth", order_id="eth-buy", symbol="ETH/USD")
    ledger = Ledger(
        ledger_row(1),
        ledger_row(2, broker_order_id="eth-buy", execution_symbol="ETH/USD"),
    )
    ledger.fail_ids = {1}
    report = await AlpacaPaperCryptoFeeBackfill(
        ledger,
        Feed(fills=[fill(), eth], cfee=[fee(), fee(id="eth-fee", symbol="ETHUSD")]),
    ).run(commit=True, today=TODAY)
    first, second = report["items"]
    assert (first["write"], first["error_class"]) == ("failed", "RuntimeError")
    assert second["write"] == "booked"
    ledger.session.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_retired_duplicate_still_blocks_booking_after_a_sibling_write_fails():
    ledger = Ledger(
        ledger_row(1, broker_order_id="same-order"),
        ledger_row(2, broker_order_id="same-order"),
    )
    ledger.fail_once_pending_ids = {2}
    service = AlpacaPaperCryptoFeeBackfill(ledger, Feed(fills=[fill()], cfee=[fee()]))

    first = await service.run(commit=True, today=TODAY)
    assert [(item["reason"], item.get("write")) for item in first["items"]] == [
        ("fee_activity_unattributable", "pending_recorded"),
        ("fee_activity_unattributable", "failed"),
    ]
    second = await service.run(commit=True, today=TODAY)

    assert [(item["reason"], item["write"]) for item in second["items"]] == [
        ("fee_activity_unattributable", "pending_recorded")
    ]
    assert all(row.fee_amount is None for row in ledger.rows.values())


@pytest.mark.asyncio
async def test_targeted_recheck_includes_a_retired_unbooked_order():
    row = ledger_row(1, fee_evidence_reason="fee_activity_coverage_incomplete")
    ledger = Ledger(row)

    report = await AlpacaPaperCryptoFeeBackfill(
        ledger, Feed(fills=[fill()], cfee=[fee()])
    ).run(
        commit=True,
        client_order_id=row.client_order_id,
        today=TODAY,
        max_pages=1000,
    )

    assert report["items"][0]["write"] == "booked"
    assert ledger.rows[1].fee_amount == Decimal("0.000001751")


@pytest.mark.asyncio
async def test_two_ledger_rows_of_one_broker_order_book_neither():
    ledger = Ledger(ledger_row(1), ledger_row(2))
    report = await AlpacaPaperCryptoFeeBackfill(
        ledger, Feed(fills=[fill()], cfee=[fee()])
    ).run(commit=True, today=TODAY)
    assert {i["reason"] for i in report["items"]} == {"fee_activity_unattributable"}
    assert all(row.fee_amount is None for row in ledger.rows.values())


@pytest.mark.asyncio
async def test_a_feed_failure_writes_nothing_and_no_candidates_reads_nothing():
    ledger = Ledger(ledger_row(1))
    broker = Feed()
    broker.fail = True
    with pytest.raises(TimeoutError):
        await AlpacaPaperCryptoFeeBackfill(ledger, broker).run(commit=True, today=TODAY)
    assert ledger.rows[1].fee_evidence_reason is None
    empty = await AlpacaPaperCryptoFeeBackfill(Ledger(), broker).run(today=TODAY)
    assert empty == {"dry_run": True, "count": 0, "items": []}


def _crypto_service(db) -> AlpacaPaperLedgerService:
    return AlpacaPaperLedgerService(db, account_mode="alpaca_paper_crypto")


def _compiled(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


@pytest.mark.asyncio
async def test_a_pending_write_sets_only_the_reason_and_only_without_a_fee():
    db = AsyncMock()
    db.execute.return_value = MagicMock(rowcount=1)
    outcome = await _crypto_service(db).record_crypto_fee_pending(
        7,
        broker_order_id="b",
        filled_qty=Decimal("1"),
        reason="fee_pending_eod",
    )
    assert outcome == "pending_recorded"
    sql = _compiled(db.execute.call_args.args[0])
    assignments, _, predicate = sql.partition(" WHERE ")
    assert "fee_evidence_reason=" in assignments
    for column in ("fee_amount", "fee_currency", "net_received_qty"):
        assert column not in assignments
    assert "fee_amount IS NULL" in predicate
    assert "filled_qty = " in predicate


@pytest.mark.asyncio
async def test_a_booking_write_is_conditional_on_an_unbooked_matching_snapshot():
    db = AsyncMock()
    row = ledger_row(7, execution_symbol="BTC/USD", side="buy")
    db.execute.side_effect = [
        MagicMock(scalar_one_or_none=MagicMock(return_value=row)),
        MagicMock(rowcount=1),
    ]
    outcome = await _crypto_service(db).record_crypto_fee(
        7,
        broker_order_id="b",
        filled_qty=Decimal("0.0007"),
        fee_amount=Decimal("0.000001751"),
        fee_currency="BTC",
        net_received_qty=Decimal("0.000698249"),
    )
    assert outcome == "booked"
    sql = _compiled(db.execute.call_args_list[1].args[0])
    predicate = sql.partition(" WHERE ")[2]
    assert "fee_amount IS NULL" in predicate
    assert "broker_order_id = " in predicate
    assert "NOT (EXISTS" in predicate


class ExpiringRow(SimpleNamespace):
    """Like an ORM row in an async session: unreadable once rolled back."""

    def __getattribute__(self, name):
        if not name.startswith("_") and object.__getattribute__(self, "__dict__").get(
            "_expired"
        ):
            raise RuntimeError("expired row read after rollback")
        return object.__getattribute__(self, name)


@pytest.mark.parametrize(
    ("stored", "outcome"),
    [
        (Decimal("0.000001751"), "already_booked"),
        (Decimal("0.000001750"), "booked_fee_kept"),
        (None, "stale_snapshot"),
    ],
)
@pytest.mark.asyncio
async def test_a_refused_booking_reports_before_it_rolls_back(stored, outcome):
    values = vars(ledger_row(7)) | {
        "fee_amount": stored,
        "fee_currency": "BTC",
        "net_received_qty": Decimal("0.000698249"),
    }
    row = ExpiringRow(**values)
    db = AsyncMock()
    db.execute.side_effect = [
        MagicMock(scalar_one_or_none=MagicMock(return_value=row)),
        MagicMock(rowcount=0),
        MagicMock(scalar_one_or_none=MagicMock(return_value=row)),
    ]
    db.rollback.side_effect = lambda: row.__dict__.__setitem__("_expired", True)
    assert (
        await _crypto_service(db).record_crypto_fee(
            7,
            broker_order_id="b",
            filled_qty=Decimal("0.0007"),
            fee_amount=Decimal("0.000001751"),
            fee_currency="BTC",
            net_received_qty=Decimal("0.000698249"),
        )
        == outcome
    )
    db.commit.assert_not_awaited()


@pytest.mark.parametrize(
    "changes",
    [
        {"fee_currency": "USD"},
        {"net_received_qty": Decimal("0.0007")},
        {"net_received_qty": None},
        {"fee_amount": Decimal("0")},
        {"fee_amount": 0.000001751},
        {"fee_amount": Decimal("0.0000000000000000001")},
    ],
)
@pytest.mark.asyncio
async def test_the_ledger_refuses_a_fee_that_does_not_add_up(changes):
    db = AsyncMock()
    db.execute.return_value = MagicMock(
        scalar_one_or_none=MagicMock(return_value=ledger_row(7))
    )
    values = {
        "broker_order_id": "b",
        "filled_qty": Decimal("0.0007"),
        "fee_amount": Decimal("0.000001751"),
        "fee_currency": "BTC",
        "net_received_qty": Decimal("0.000698249"),
        **changes,
    }
    with pytest.raises(ValueError):
        await _crypto_service(db).record_crypto_fee(7, **values)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_fee_writes_are_crypto_account_only_with_closed_reasons():
    db = AsyncMock()
    with pytest.raises(ValueError):
        await AlpacaPaperLedgerService(db).list_crypto_fee_candidates()
    with pytest.raises(ValueError):
        await _crypto_service(db).record_crypto_fee_pending(
            1, broker_order_id="b", filled_qty=Decimal("1"), reason="free text"
        )
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_retired_fee_reasons_are_excluded_from_candidate_query():
    db = AsyncMock()
    db.execute.return_value = MagicMock(
        scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))
    )

    await _crypto_service(db).list_crypto_fee_candidates()

    sql = _compiled(db.execute.call_args.args[0])
    assert "fee_evidence_reason IS NULL" in sql
    assert "fee_evidence_reason NOT IN" in sql

    await _crypto_service(db).list_crypto_fee_candidates(
        client_order_id="targeted-order"
    )
    targeted_sql = _compiled(db.execute.call_args.args[0])
    assert "fee_evidence_reason NOT IN" not in targeted_sql


@pytest.mark.asyncio
async def test_duplicate_counts_include_retired_and_booked_ledger_rows():
    db = AsyncMock()
    db.execute.return_value = MagicMock(all=MagicMock(return_value=[("same", 2)]))

    counts = await _crypto_service(db).count_crypto_fee_orders_by_broker_order_id(
        {"same"}
    )

    sql = _compiled(db.execute.call_args.args[0])
    assert "broker_order_id IN" in sql
    assert "fee_evidence_reason" not in sql
    assert "fee_amount" not in sql
    assert counts == {"same": 2}


def test_every_written_reason_is_allowed_by_the_model_and_the_migration():
    (check,) = [
        str(constraint.sqltext)
        for constraint in AlpacaPaperOrderLedger.__table__.constraints
        if str(constraint.name).endswith("fee_evidence_reason")
    ]
    migration = (
        ROOT / "alembic/versions/20261126_hk6784_alpaca_crypto_fees.py"
    ).read_text()
    for reason in CRYPTO_FEE_PENDING_REASONS:
        assert f"'{reason}'" in check
        assert f"'{reason}'" in migration
