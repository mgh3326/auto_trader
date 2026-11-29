"""hk 6890: fee-based meta and net P&L of closed Alpaca paper crypto episodes."""

from __future__ import annotations

import copy
import json
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.alpaca_paper_crypto_fee_feeds import FeeFeeds
from app.services.brokers.alpaca.schemas import AccountActivity, Fill
from app.services.mock_strategy.crypto_brokers import AlpacaCryptoPaper
from app.services.mock_strategy.crypto_runner import close_due, refresh_fees
from app.services.mock_strategy.recorder import merge_fee_evidence, merge_net_pnl

pytestmark = pytest.mark.unit

FIXTURE = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "fixtures/alpaca_paper_crypto_fee_activities.json"
    ).read_text()
)
FILLS = [
    Fill.model_validate(FIXTURE[k]["fill"]) for k in ("observed_btc_buy", "usd_sell")
]
BUY_FEE = AccountActivity.model_validate(FIXTURE["observed_btc_buy"]["fee"])
SELL_FEE = AccountActivity.model_validate(FIXTURE["usd_sell"]["fee"])
FILL_DAY = date(2026, 11, 28)
POSTING_WINDOW_CLOSED = date(2026, 12, 1)


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    for key in ("MOCK_STRATEGY_ENABLED", "ALPACA_PAPER_CRYPTO_ENABLED"):
        monkeypatch.setenv(key, "true")


def leg(cid: str, side: str, broker_order_id: str, qty: str, price: str, **changes):
    values = {
        "strategy_id": "rob1474.crypto.h3",
        "venue": "alpaca_paper_crypto",
        "account_ref": "paper-account",
        "episode_id": "episode-1",
        "client_order_id": cid,
        "symbol": "BTCUSDT",
        "side": side,
        "status": "closed" if side == "buy" else "filled",
        "broker_order_id": broker_order_id,
        "entry_price": Decimal(price),
        "realized_pnl": Decimal("0.5") if side == "buy" else None,
        "exit_due_at": datetime(2026, 11, 30, 0, 5, tzinfo=UTC)
        if side == "buy"
        else None,
        "meta": {"filled_qty": qty, **({"horizon": 3} if side == "buy" else {})},
        **changes,
    }
    return SimpleNamespace(**values)


class Journal:
    """The recorder's real merge rules over in-memory rows."""

    def __init__(self, *rows):
        self.rows = {row.client_order_id: row for row in rows}
        self.writes = 0

    async def list_orders(self, *, venue, account_ref=None):
        return list(self.rows.values())

    @asynccontextmanager
    async def account_lock(self, **kwargs):
        yield

    def _apply(self, cid, merged):
        if merged is not None:
            self.rows[cid].meta = merged
            self.writes += 1
        return self.rows[cid]

    async def record_fee_evidence(self, cid, *, account_ref, fee, reason):
        return self._apply(
            cid, merge_fee_evidence(self.rows[cid].meta, fee=fee, reason=reason)
        )

    async def record_net_pnl(self, cid, *, account_ref, net_pnl, reason):
        return self._apply(
            cid, merge_net_pnl(self.rows[cid].meta, net_pnl=net_pnl, reason=reason)
        )


class Account:
    account_ref = "paper-account"
    execution_symbol = staticmethod(AlpacaCryptoPaper.execution_symbol)

    def __init__(self, activities=(BUY_FEE, SELL_FEE), fills=tuple(FILLS)):
        self.activities, self.fills = list(activities), list(fills)
        self.reads: list[date] = []

    async def fee_feeds(self, since):
        self.reads.append(since)
        return FeeFeeds(since, tuple(self.fills), tuple(self.activities))

    async def aclose(self):
        pass


def episode() -> Journal:
    return Journal(
        leg("entry", "buy", "synthetic-btc-buy", "0.0007", "64000"),
        leg("exit", "sell", "synthetic-btc-sell", "0.000698249", "65000"),
    )


async def refresh(journal, account, *, today=POSTING_WINDOW_CLOSED, dry_run=False):
    return await refresh_fees(
        venue="alpaca_paper_crypto",
        broker=account,
        recorder=journal,
        dry_run=dry_run,
        confirm=True,
        today=today,
    )


def snapshot(journal) -> dict:
    return {
        cid: (row.status, row.realized_pnl, copy.deepcopy(row.meta))
        for cid, row in journal.rows.items()
    }


@pytest.mark.asyncio
async def test_pending_then_booked_net_pnl_then_idempotent():
    journal, account = episode(), Account(activities=())
    first = await refresh(journal, account, today=FILL_DAY)
    (result,) = first["orders"]
    assert (result["status"], result["net_pnl_reason"]) == (
        "net_pnl_unknown",
        "fee_unbooked",
    )
    assert journal.rows["entry"].meta["fee_evidence_reason"] == "fee_pending_eod"
    assert "fee_amount" not in journal.rows["entry"].meta
    # The read starts before any fill this episode can hold.
    assert account.reads == [date(2026, 11, 26)]

    account.activities = [BUY_FEE, SELL_FEE]
    (result,) = (await refresh(journal, account))["orders"]
    assert result["status"] == "net_pnl_recorded"
    assert Decimal(result["net_pnl"]) == Decimal("0.476185")
    assert result["net_pnl_reason"] is None
    entry, close = journal.rows["entry"], journal.rows["exit"]
    assert (entry.meta["fee_amount"], entry.meta["fee_currency"]) == (
        "0.000001751",
        "BTC",
    )
    assert entry.meta["net_received_qty"] == "0.000698249"
    assert entry.meta["net_pnl_reason"] is None
    assert entry.meta["fee_evidence_reason"] is None
    assert (close.meta["fee_amount"], close.meta["fee_currency"]) == ("0.11", "USD")
    # Gross P&L, status and the sizing inputs are untouched.
    assert (entry.status, entry.realized_pnl) == ("closed", Decimal("0.5"))
    assert entry.meta["filled_qty"] == "0.0007"

    before, writes, reads = snapshot(journal), journal.writes, len(account.reads)
    assert (await refresh(journal, account))["orders"] == []
    assert snapshot(journal) == before
    assert (journal.writes, len(account.reads)) == (writes, reads)


@pytest.mark.asyncio
async def test_a_later_pass_never_resets_a_booked_fee():
    journal, account = episode(), Account(activities=(BUY_FEE,))
    journal.rows["entry"].exit_due_at = datetime(2026, 11, 29, tzinfo=UTC)
    await refresh(journal, account)
    assert journal.rows["entry"].meta["fee_amount"] == "0.000001751"
    assert journal.rows["exit"].meta["fee_evidence_reason"] == "fee_activity_missing"
    booked = snapshot(journal)

    # The feed now shows nothing at all: nothing proven may be lost.
    account.activities, account.fills = [], []
    writes = journal.writes
    (result,) = (await refresh(journal, account))["orders"]
    assert result["net_pnl_reason"] == "fee_activity_missing"
    assert journal.rows["entry"].meta["fee_amount"] == booked["entry"][2]["fee_amount"]
    assert (
        journal.rows["entry"].meta["fee_currency"] == booked["entry"][2]["fee_currency"]
    )
    assert journal.rows["entry"].meta["net_pnl_reason"] == "fee_activity_missing"
    assert journal.rows["exit"].meta["fee_evidence_reason"] == "fee_activity_missing"
    assert journal.writes == writes + 1  # only the unbooked leg's reason moved

    # D+3 missing evidence is terminal for that leg; a later feed change does
    # not revise the persisted disposition or net P&L.
    account.activities, account.fills = [SELL_FEE], list(FILLS)
    (result,) = (await refresh(journal, account))["orders"]
    assert result["net_pnl"] is None
    assert result["net_pnl_reason"] == "fee_activity_missing"
    assert journal.rows["exit"].meta.get("fee_amount") is None


@pytest.mark.asyncio
async def test_a_retired_episode_does_not_pin_the_fee_feed_start():
    old_entry = leg(
        "old-entry",
        "buy",
        "old-buy",
        "0.0007",
        "64000",
        episode_id="old-episode",
        exit_due_at=datetime(2020, 1, 1, tzinfo=UTC),
        meta={
            "filled_qty": "0.0007",
            "horizon": 3,
            "fee_evidence_reason": "fee_activity_missing",
        },
    )
    old_exit = leg(
        "old-exit",
        "sell",
        "old-sell",
        "0.0007",
        "65000",
        episode_id="old-episode",
        meta={"filled_qty": "0.0007", "fee_evidence_reason": "fee_activity_missing"},
    )
    old_zero_exit = leg(
        "old-zero-exit",
        "sell",
        "old-zero-sell",
        "0",
        "65000",
        episode_id="old-episode",
        status="canceled",
        meta={"filled_qty": "0"},
    )
    journal = Journal(old_entry, old_exit, old_zero_exit, *episode().rows.values())
    account = Account()

    await refresh(journal, account)

    assert account.reads == [date(2026, 11, 26)]


@pytest.mark.asyncio
async def test_retired_entry_reason_does_not_suppress_a_pending_exit_fee():
    journal = episode()
    journal.rows["entry"].exit_due_at = datetime(2026, 11, 29, tzinfo=UTC)
    journal.rows["entry"].meta["fee_evidence_reason"] = "fee_activity_missing"
    journal.rows["exit"].meta["fee_evidence_reason"] = "fee_pending_eod"
    account = Account()

    (result,) = (await refresh(journal, account))["orders"]

    assert account.reads == [date(2026, 11, 28)]
    assert journal.rows["exit"].meta["fee_amount"] == "0.11"
    assert result["net_pnl"] is None
    assert result["net_pnl_reason"] == "fee_activity_missing"


@pytest.mark.asyncio
async def test_dry_run_reports_without_writing():
    journal = episode()
    before = snapshot(journal)
    (result,) = (await refresh(journal, Account(), dry_run=True))["orders"]
    assert Decimal(result["net_pnl"]) == Decimal("0.476185")
    assert snapshot(journal) == before
    assert journal.writes == 0


@pytest.mark.asyncio
async def test_a_residual_leaves_net_pnl_unknown_with_a_reason():
    part = FILLS[1].model_copy(update={"qty": Decimal("0.0006")})
    journal = Journal(
        leg("entry", "buy", "synthetic-btc-buy", "0.0007", "64000"),
        leg("exit", "sell", "synthetic-btc-sell", "0.0006", "65000"),
    )
    account = Account(
        activities=(BUY_FEE, SELL_FEE.model_copy(update={"net_amount": "-0.10"})),
        fills=(FILLS[0], part),
    )
    (result,) = (await refresh(journal, account))["orders"]
    assert journal.rows["exit"].meta["fee_amount"] == "0.10"
    assert (result["net_pnl"], result["net_pnl_reason"]) == (
        None,
        "round_trip_incomplete",
    )


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"status": "uncertain"}, "exit_leg_unresolved"),
        ({"meta": {"filled_qty": "bad"}}, "fill_evidence_missing"),
    ],
)
@pytest.mark.asyncio
async def test_an_unresolved_exit_leg_blocks_net_pnl(change, reason):
    journal = episode()
    for key, value in change.items():
        setattr(journal.rows["exit"], key, value)
    (result,) = (await refresh(journal, Account()))["orders"]
    assert (result["net_pnl"], result["net_pnl_reason"]) == (None, reason)


@pytest.mark.asyncio
async def test_one_failing_episode_does_not_stop_the_next():
    journal = episode()
    broken = leg(
        "other", "buy", "x", "1", "1", episode_id="episode-2", symbol="not-a-pair"
    )
    journal.rows = {"other": broken, **journal.rows}
    results = (await refresh(journal, Account()))["orders"]
    assert [r["status"] for r in results] == ["unresolved", "net_pnl_recorded"]


@pytest.mark.asyncio
async def test_malformed_fill_is_closed_with_safe_episode_and_activity_identity():
    from app.services.brokers.alpaca.service import _parse_fill_activity

    malformed_row = {
        "activity_type": "FILL",
        "cum_qty": "0.0007",
        "id": "20261128100000000::00000000-0000-4000-8000-000000000002",
        "leaves_qty": "0",
        "price": "64000",
        "qty": "",
        "side": "buy",
        "symbol": "BTC/USD",
        "transaction_time": "2026-11-28T10:00:00.000Z",
        "order_id": "synthetic-btc-buy",
        "type": "fill",
        "order_status": "filled",
        "private_payload_marker": "must-not-be-returned",
    }
    malformed_fill = _parse_fill_activity(malformed_row)

    (result,) = (await refresh(episode(), Account(fills=(malformed_fill, FILLS[1]))))[
        "orders"
    ]

    assert result["status"] == "net_pnl_unknown"
    assert result["episode_id"] == "episode-1"
    assert result["net_pnl_reason"] == "fee_unbooked"
    buy_leg = result["legs"][0]
    assert buy_leg["reason"] == "fee_fill_set_incomplete"
    assert buy_leg["activity_type"] == "FILL"
    assert buy_leg["activity_id"] == malformed_row["id"]
    assert "private_payload_marker" not in str(result)
    assert "paper-account" not in str(result)


@pytest.mark.asyncio
async def test_open_episodes_other_venues_and_missing_gates_are_refused(monkeypatch):
    journal = episode()
    journal.rows["entry"].status = "filled"
    account = Account()
    assert (await refresh(journal, account))["orders"] == []
    assert account.reads == []
    with pytest.raises(ValueError):
        await refresh_fees(venue="binance_spot_demo", broker=account, recorder=journal)
    with pytest.raises(ValueError):
        await refresh_fees(
            venue="alpaca_paper_crypto",
            broker=account,
            recorder=journal,
            dry_run=False,
        )
    monkeypatch.delenv("MOCK_STRATEGY_ENABLED")
    with pytest.raises(ValueError):
        await refresh(episode(), account)


def test_recorder_merge_rules_never_rewrite_a_booked_value():
    booked = {"fee_amount": "0.1", "fee_currency": "USD"}
    assert merge_fee_evidence(booked, fee=None, reason="fee_pending_eod") is None
    assert merge_fee_evidence(booked, fee={"fee_amount": "9"}, reason=None) is None
    assert merge_net_pnl({"net_pnl": "1"}, net_pnl=None, reason="x") is None
    assert merge_net_pnl({"net_pnl": "1"}, net_pnl="2", reason=None) is None
    pending = {"net_pnl_reason": "fee_unbooked"}
    assert merge_net_pnl(pending, net_pnl=None, reason="fee_unbooked") is None
    done = merge_net_pnl(pending, net_pnl="2", reason=None)
    assert (done["net_pnl"], done["net_pnl_reason"]) == ("2", None)


@pytest.mark.asyncio
async def test_close_due_recompute_leaves_fee_meta_alone():
    from tests.services.mock_strategy.test_crypto import (
        Broker,
        Recorder,
        signals,
    )

    recorder = Recorder()
    broker = Broker(recorder)
    from app.services.mock_strategy.crypto_runner import run_lists

    await run_lists(
        signals(),
        venue="alpaca_paper_crypto",
        asof=date(2023, 12, 31),
        broker=broker,
        recorder=recorder,
        dry_run=False,
        confirm=True,
        now=datetime(2024, 1, 1, 0, 5, tzinfo=UTC),
    )
    entry = next(iter(recorder.rows.values()))
    fee_meta = {"fee_amount": "0.1", "fee_currency": "COIN0", "net_pnl": "3"}
    entry.meta.update(fee_meta)
    broker.partial = True  # leaves the entry open for another recompute
    due = datetime(2024, 2, 1, tzinfo=UTC)
    for _ in range(2):
        await close_due(
            venue="alpaca_paper_crypto",
            asof=due,
            broker=broker,
            recorder=recorder,
            dry_run=False,
            confirm=True,
        )
        assert {key: entry.meta.get(key) for key in fee_meta} == fee_meta


def test_cli_status_exposes_net_pnl_only_for_alpaca_entries():
    from scripts.mock_strategy_crypto import _net_pnl_fields

    closed = leg("entry", "buy", "b", "1", "1")
    assert _net_pnl_fields(closed) == {
        "net_pnl": None,
        "net_pnl_reason": "fee_refresh_pending",
    }
    for status in ("rejected", "canceled"):
        terminal = leg("entry", "buy", "b", "1", "1", status=status)
        assert _net_pnl_fields(terminal) == {
            "net_pnl": None,
            "net_pnl_reason": "episode_not_filled",
        }
    closed.meta["net_pnl"] = "1.5"
    assert _net_pnl_fields(closed) == {"net_pnl": "1.5", "net_pnl_reason": None}
    assert _net_pnl_fields(leg("exit", "sell", "b", "1", "1")) == {}
    spot = leg("entry", "buy", "b", "1", "1", venue="binance_spot_demo")
    assert _net_pnl_fields(spot) == {}


@pytest.mark.asyncio
async def test_cli_refresh_fees_needs_no_asof_but_other_commands_still_do(
    monkeypatch, capsys
):
    from scripts import mock_strategy_crypto as cli

    args = cli.parser().parse_args(
        ["refresh-fees", "--venue", "alpaca_paper_crypto", "--confirm"]
    )
    assert args.asof is None
    with pytest.raises(SystemExit):
        cli.main(["close-due", "--venue", "alpaca_paper_crypto", "--confirm"])
    capsys.readouterr()
    wrong_venue = cli.parser().parse_args(
        ["refresh-fees", "--venue", "binance_spot_demo", "--confirm"]
    )
    with pytest.raises(ValueError, match="Alpaca paper crypto only"):
        await cli.execute(wrong_venue)


@pytest.mark.asyncio
async def test_cli_read_only_refresh_dry_run_needs_no_confirm(monkeypatch):
    from app.services.brokers.alpaca.service import _parse_fill_activity
    from scripts import mock_strategy_crypto as cli

    malformed = _parse_fill_activity(
        {
            "activity_type": "FILL",
            "id": "fill-activity-1",
            "price": "64000",
            "qty": "",
            "side": "buy",
            "symbol": "BTC/USD",
            "transaction_time": "2026-11-28T10:00:00Z",
            "order_id": "synthetic-btc-buy",
        }
    )
    journal = episode()
    account = Account(fills=(malformed, FILLS[1]))
    calls = []

    async def build(venue, *, confirm, read_only=False):
        calls.append((venue, confirm, read_only))
        return account

    monkeypatch.setattr(cli, "build_broker", build)
    monkeypatch.setattr(cli, "MockStrategyRecorder", lambda: journal)
    args = cli.parser().parse_args(
        ["refresh-fees", "--venue", "alpaca_paper_crypto", "--dry-run"]
    )

    result = await cli.execute(args)

    assert calls == [("alpaca_paper_crypto", False, True)]
    assert result["orders"][0]["episode_id"] == "episode-1"
    assert result["orders"][0]["legs"][0]["reason"] == "fee_fill_set_incomplete"
