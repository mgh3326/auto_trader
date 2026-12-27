"""hk 8546 — drafts generated from the latest level plans (no database).

Plan rows are built the way the reader serves them: stored columns mapped by the
real ``level_plans.service`` v2 projection, with a reduce row's ``held`` block
from the real held-position rule. The draft service runs against the same
in-memory store hk 8543 tests use.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services import order_draft_generator as generator
from app.services.level_plans import held, v2
from app.services.level_plans import service as plan_service
from app.services.order_drafts import service as draft_service
from app.services.order_drafts import store as draft_store
from app.services.order_drafts.vocabulary import (
    DraftCommand,
    OrderDraftRefused,
    normalize,
)
from tests.services.level_plans.test_held import _held, _request
from tests.services.order_drafts.test_service import FakeStore

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 2, 0, 30, tzinfo=UTC)
EXPIRY = datetime(2026, 12, 8, 14, 59, tzinfo=UTC)
RUN_ID = "22222222-2222-2222-2222-222222222222"
D = Decimal


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    """The draft service over the hk 8543 in-memory store."""
    fake_store = FakeStore()
    for name in (
        "lock_key",
        "latest_version",
        "insert_draft",
        "insert_event",
        "read_version",
        "read_latest",
        "read_all",
        "list_latest",
    ):
        monkeypatch.setattr(draft_store, name, getattr(fake_store, name))
    return fake_store


def _stored_row(symbol: str, market: str, **overrides: Any) -> SimpleNamespace:
    """One stored ``level_plans`` row as the v2 read selects it."""
    session, venue = {
        "kr": ("krx_regular", "KRX"),
        "kr_nxt": ("nxt_after", "NXT"),
        "us": ("us_regular", "US"),
        "upbit": ("crypto_24h", "UPBIT"),
    }[market]
    fields = v2.derive_buy(
        market=market,
        state="active",
        buy_limit_price=D("70000"),
        buy_max_price=D("71000"),
        quantity=D("10"),
        mock_only=False,
        cutoff_at=NOW.replace(hour=10),
    )
    columns: dict[str, Any] = {
        "id": 11,
        "batch_id": 5,
        "symbol": symbol,
        "plan_version": 3,
        "state": "active",
        "reason_code": None,
        "rationale_codes": [],
        "quote_currency": "KRW",
        "quantity": D("10"),
        "notional": D("700000"),
        "sell_target_price": D("80000"),
        "stop_price": D("66000"),
        "invalidation_price": D("65000"),
        "valid_until": EXPIRY,
        "budget": D("1500000"),
        "budget_source": "default",
        "data_cutoff": NOW,
        "last_bar_at": NOW,
        "mock_only": False,
        "atr": None,
        "support_price": None,
        "resistance_price": None,
        "reason_detail": None,
        "input_sha256": "x",
        "buy_limit_price": D("70000"),
        "buy_max_price": D("71000"),
        "scoring_run_id": "22222222-2222-2222-2222-222222222222",
        "session": session,
        "venue": venue,
        "account_type": "live",
        "side": "buy",
        "rule_version": fields.rule_version,
        "horizon": "short",
        "trigger_kind": fields.trigger_kind,
        "trigger_params": fields.trigger_params,
        "price_method": fields.price_method,
        "price_lower": fields.price_lower,
        "price_upper": fields.price_upper,
        "price_params": None,
        "judgement": None,
        "thesis_state": None,
        "next_review_date": None,
        "scoring_board": "buy",
        "scoring_rank": 1,
        "scoring_score": "0.9",
        "held": None,
    }
    columns.update(overrides)
    return SimpleNamespace(**columns)


def plan(symbol: str = "005930", market: str = "kr", **overrides: Any) -> dict:
    batch = SimpleNamespace(market=market, cutoff_at=NOW, rules_version="level-plan-v1")
    return plan_service._plan_v2(_stored_row(symbol, market, **overrides), batch)


def watch_plan(symbol: str = "005930", market: str = "kr", **overrides: Any) -> dict:
    return plan(
        symbol,
        market,
        state="watch",
        reason_code="stale_bars",
        trigger_kind=None,
        trigger_params=None,
        price_method=None,
        price_lower=None,
        price_upper=None,
        quantity=None,
        **overrides,
    )


def reduce_plan(**overrides: Any) -> dict:
    """An active reduce row exactly as the held-position rule produces it."""
    result = held.plan_held(_request(), _held())
    made, fields = result.plan, result.plan.v2
    assert made.state == "active" and fields.side == "reduce"
    columns = {
        "side": "reduce",
        "quantity": made.quantity,
        "sell_target_price": made.sell_target_price,
        "stop_price": made.stop_price,
        "invalidation_price": made.invalidation_price,
        "valid_until": made.valid_until,
        "buy_limit_price": None,
        "buy_max_price": None,
        "session": fields.session,
        "venue": fields.venue,
        "rule_version": fields.rule_version,
        "trigger_kind": fields.trigger_kind,
        "trigger_params": fields.trigger_params,
        "price_method": fields.price_method,
        "price_lower": fields.price_lower,
        "price_upper": fields.price_upper,
        "price_params": fields.price_params,
        "scoring_board": "sell",
        "held": result.record,
    }
    columns.update(overrides)
    return plan("234567", "kr", **columns)


def decide(plans: list[dict], drafts=(), market: str = "kr", row_kinds=None):
    return generator.decide(
        market, plans, row_kinds or {}, drafts, now=NOW, proof="proven"
    )


async def _stored(fake_store: FakeStore, command: DraftCommand):
    return await draft_service.save_draft(None, command, now=NOW)


def _latest(fake_store: FakeStore, now: datetime = NOW) -> list:
    """Latest version of every draft in the fake store."""
    keys = sorted({key for key, _ in fake_store.rows})
    out = []
    for key in keys:
        version = max(v for k, v in fake_store.rows if k == key)
        out.append(
            draft_store.version_view(
                fake_store.rows[(key, version)],
                events=fake_store._events(key, version),
                now=now,
            )
        )
    return out


def _dots(**overrides: Any) -> DraftCommand:
    base = {
        "draft_key": "dots-samsung",
        "kind": "buy",
        "account_mode": "kis_live",
        "market": "kr",
        "symbol": "005930",
        "session": "krx_regular",
        "side": "buy",
        "valid_until": EXPIRY,
        "created_by": "dots",
        "quantity": "1",
        "limit_price": "60000",
    }
    return DraftCommand(**{**base, **overrides})


# ---- acceptance 1: one test per table row ---------------------------------


def test_active_live_buy_fans_out_to_both_live_accounts_in_one_group() -> None:
    decision = decide([plan()])

    assert [c.draft_key for c in decision.saves] == [
        "gen:kr:005930:buy:kis_live",
        "gen:kr:005930:buy:toss_live",
    ]
    assert {c.group_key for c in decision.saves} == {"gen:kr:005930:buy"}
    command = decision.saves[0]
    assert (command.kind, command.side, command.source) == ("buy", "buy", "generator")
    assert command.session == "krx_regular"
    assert command.limit_price == "70000"
    assert command.quantity == "10"
    assert command.target_price == "80000"
    assert command.stop_price == "66000"
    assert command.valid_until == EXPIRY.isoformat()
    assert command.trigger["kind"] == "ask_at_or_below"
    assert command.trigger["params"]["price"] == "70000"
    assert command.source_ref == {
        "scoring_run_id": "22222222-2222-2222-2222-222222222222",
        "batch_id": 5,
        "plan_id": 11,
        "plan_version": 3,
        "rule_version": "level-plan-v2-rule-1",
    }
    # never a quote that nobody observed
    assert command.quote_price is None and command.quote_observed_at is None
    stored = [normalize(c, now=NOW) for c in decision.saves]
    assert {draft.currency for draft in stored} == {"KRW"}


@pytest.mark.parametrize(
    ("market", "symbol", "accounts"),
    [
        ("kr_nxt", "005930", ["kis_live", "toss_live"]),
        ("us", "BRK.B", ["kis_live", "toss_live"]),
        ("upbit", "KRW-BTC", ["upbit_live"]),
    ],
)
def test_the_fan_out_follows_the_account_markets(market, symbol, accounts) -> None:
    decision = decide([plan(symbol, market)], market=market)

    assert [c.account_mode for c in decision.saves] == accounts
    assert [c.draft_key for c in decision.saves] == [
        f"gen:{market}:{symbol}:buy:{mode}" for mode in accounts
    ]
    assert not decision.refused


def test_add_on_row_kind_or_sell_board_makes_an_add_on_draft() -> None:
    by_kind = decide([plan()], row_kinds={11: "add_on"})
    by_board = decide([plan(scoring_board="sell")])
    new_entry = decide([plan()], row_kinds={11: "new_entry"})

    assert {c.kind for c in by_kind.saves} == {"add_on"}
    assert {c.kind for c in by_board.saves} == {"add_on"}
    assert {c.kind for c in new_entry.saves} == {"buy"}


def test_active_reduce_is_a_sell_draft_with_its_take_profit_basis() -> None:
    row = reduce_plan()
    # the producer stores no reason on an active reduce row, so the basis is the
    # take-profit price basis
    assert row["held"]["reason"] is None
    assert row["held"]["take_profit"]["price_basis"] == "swing_resistance"

    decision = decide([row])

    assert [c.draft_key for c in decision.saves] == [
        "gen:kr:234567:sell:kis_live",
        "gen:kr:234567:sell:toss_live",
    ]
    command = decision.saves[0]
    assert (command.kind, command.side) == ("reduce", "sell")
    assert command.reduce_basis == "swing_resistance"
    assert command.limit_price == row["sell_target_price"] == "10900"
    assert command.stop_price == "9740"
    assert command.quantity == "100"
    assert command.trigger["kind"] == "bid_target_or_stop"
    assert command.target_price is None
    for saved in decision.saves:
        normalize(saved, now=NOW)


def test_a_stored_held_reason_is_preferred_over_the_price_basis() -> None:
    row = reduce_plan()
    row["held"] = {**row["held"], "reason": "operator_reason"}

    assert {c.reduce_basis for c in decide([row]).saves} == {"operator_reason"}


@pytest.mark.parametrize("block", [None, {}, {"reason": None, "take_profit": {}}])
def test_a_reduce_row_with_no_basis_is_reported_and_makes_no_draft(block) -> None:
    decision = decide([reduce_plan(held=block)])

    assert decision.saves == ()
    assert {(r.symbol, r.error) for r in decision.refused} == {
        ("234567", "reduce_basis_unknown")
    }
    assert len(decision.refused) == 2  # one per account key


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        ([watch_plan()], "plan_watch"),
        ([plan(account_type="mock", mock_only=True)], "plan_mock_only"),
        ([plan(account_type="demo", mock_only=True)], "plan_mock_only"),
        ([plan(account_type="shadow", mock_only=True)], "plan_mock_only"),
        ([plan(valid_until=NOW - timedelta(minutes=1))], "plan_expired"),
        ([plan("000660")], "plan_absent"),
        ([], "plan_absent"),
    ],
)
@pytest.mark.asyncio
async def test_a_plan_that_makes_no_draft_withdraws_the_open_generator_draft(
    fake: FakeStore,
    rows,
    reason,
) -> None:
    for command in decide([plan()]).saves:
        await _stored(fake, command)

    decision = decide(rows, _latest(fake))

    assert [c.symbol for c in decision.saves if c.symbol == "005930"] == []
    assert [(w.draft_key, w.reason) for w in decision.withdrawals] == [
        ("gen:kr:005930:buy:kis_live", reason),
        ("gen:kr:005930:buy:toss_live", reason),
    ]


@pytest.mark.asyncio
async def test_a_symbol_that_turned_into_a_reduce_plan_withdraws_the_buy_draft(
    fake: FakeStore,
) -> None:
    for command in decide([plan("234567")]).saves:
        await _stored(fake, command)

    decision = decide([reduce_plan()], _latest(fake))

    assert {c.side for c in decision.saves} == {"sell"}
    assert [(w.draft_key, w.reason) for w in decision.withdrawals] == [
        ("gen:kr:234567:buy:kis_live", "plan_absent"),
        ("gen:kr:234567:buy:toss_live", "plan_absent"),
    ]


@pytest.mark.asyncio
async def test_only_open_drafts_are_withdrawn_and_only_for_their_market(
    fake: FakeStore,
) -> None:
    for command in decide([plan()]).saves:
        await _stored(fake, command)
    await draft_service.withdraw_draft(
        None, "gen:kr:005930:buy:kis_live", actor=generator.ACTOR, now=NOW
    )
    later = EXPIRY + timedelta(minutes=1)

    def absent(market: str, drafts: list, now: datetime) -> generator.Decision:
        return generator.decide(market, [], {}, drafts, now=now, proof="proven")

    expired = absent("kr", _latest(fake, later), later)
    still_open = absent("kr", _latest(fake), NOW)
    other_market = absent("kr_nxt", _latest(fake), NOW)

    assert expired.withdrawals == ()  # an expired draft is not open
    assert [w.draft_key for w in still_open.withdrawals] == [
        "gen:kr:005930:buy:toss_live"  # the withdrawn one is left alone
    ]
    assert other_market.withdrawals == ()


# ---- the service round trip ------------------------------------------------


def _scoring(holdings_state: str | None = "ok", **extra: Any) -> dict:
    """``params`` of a batch built from a scoring run; ``None`` drops the state."""
    params: dict[str, Any] = {"scoring_run_id": RUN_ID, **extra}
    if holdings_state is not None:
        params["holdings_state"] = holdings_state
    return params


@pytest.fixture
def batch(monkeypatch: pytest.MonkeyPatch) -> dict:
    """The latest batch the generator reads; tests replace ``plans``."""
    current: dict[str, Any] = {
        "batch_id": 5,
        "plans": [plan()],
        "row_kinds": {},
        "params": _scoring(),
    }

    async def read_current_v2(_db, _market, **_kwargs):
        if current["plans"] is None:
            return None
        return {key: current[key] for key in ("batch_id", "plans", "params")}

    async def read_row_kinds(_db, _batch_id):
        return current["row_kinds"]

    async def verify(_db, _batch_id, _market, run_id):
        # hk 9129: the fake batch's link is judged from its params only.
        stored = (current["params"] or {}).get("scoring_run_id")
        if not stored:
            return "batch_unscored"
        if run_id is not None and run_id != stored:
            return "run_id_mismatch"
        return None

    monkeypatch.setattr(generator, "read_current_v2", read_current_v2)
    monkeypatch.setattr(generator, "read_row_kinds", read_row_kinds)

    async def newest_scored(_db, _market):
        return current.get("newest_scored", current["batch_id"])

    monkeypatch.setattr(generator, "_verify_batch", verify)
    monkeypatch.setattr(generator, "_newest_scored_batch", newest_scored)
    return current


def _db() -> SimpleNamespace:
    return SimpleNamespace(execute=AsyncMock())


async def _run(db=None, *, commit: bool = True, market: str = "kr") -> dict:
    return await generator.generate_market(db or _db(), market, now=NOW, commit=commit)


def _writes(fake_store: FakeStore) -> tuple[int, int]:
    return len(fake_store.rows), len(fake_store.events)


# ---- acceptance 2: idempotence ---------------------------------------------


@pytest.mark.asyncio
async def test_the_same_plan_version_twice_writes_nothing(
    fake: FakeStore,
    batch: dict,
) -> None:
    first = await _run()
    before = _writes(fake)
    # a later batch that restates the same version
    batch["batch_id"] = 6
    batch["plans"] = [plan(batch_id=6, id=99)]

    second = await _run()

    assert len(first["saves"]) == 2
    assert second["saves"] == [] and second["withdrawals"] == []
    assert second["unchanged"] == 2
    assert _writes(fake) == before == (2, 0)


@pytest.mark.asyncio
async def test_a_new_plan_version_writes_one_version_per_key(
    fake: FakeStore,
    batch: dict,
) -> None:
    await _run()
    batch["plans"] = [
        plan(plan_version=4, quantity=D("12")),
        plan("000660", plan_version=1),
    ]

    result = await _run()

    assert sorted(line["draft_key"] for line in result["saves"]) == [
        "gen:kr:000660:buy:kis_live",
        "gen:kr:000660:buy:toss_live",
        "gen:kr:005930:buy:kis_live",
        "gen:kr:005930:buy:toss_live",
    ]
    for mode in ("kis_live", "toss_live"):
        key = f"gen:kr:005930:buy:{mode}"
        history = await draft_service.get_draft(None, key, now=NOW)
        assert [v.version for v in history] == [1, 2]
        assert [e.kind for e in history[0].events] == ["superseded"]
        assert history[1].quantity == "12" and history[1].open


@pytest.mark.asyncio
async def test_a_changed_execution_field_writes_even_on_the_same_version(
    fake: FakeStore,
    batch: dict,
) -> None:
    await _run()
    batch["plans"] = [plan(quantity=D("11"))]

    result = await _run()

    assert len(result["saves"]) == 2


# ---- hk 8580: kind and reduce basis are part of "unchanged" -----------------


@pytest.mark.asyncio
async def test_a_changed_kind_on_the_same_version_writes_one_new_version(
    fake: FakeStore,
    batch: dict,
) -> None:
    batch["row_kinds"] = {11: "new_entry"}
    await _run()
    batch["row_kinds"] = {11: "add_on"}

    result = await _run()
    after = _writes(fake)
    again = await _run()

    assert [line["kind"] for line in result["saves"]] == ["add_on"] * 2
    for mode in ("kis_live", "toss_live"):
        key = f"gen:kr:005930:buy:{mode}"
        history = await draft_service.get_draft(None, key, now=NOW)
        assert [(v.version, v.kind) for v in history] == [(1, "buy"), (2, "add_on")]
        assert [e.kind for e in history[0].events] == ["superseded"]
        assert history[1].open
    assert again["saves"] == [] and _writes(fake) == after


@pytest.mark.asyncio
async def test_a_changed_reduce_basis_on_the_same_version_writes_one_new_version(
    fake: FakeStore,
    batch: dict,
) -> None:
    row = reduce_plan()
    batch["plans"] = [row]
    await _run()
    batch["plans"] = [{**row, "held": {**row["held"], "reason": "operator_reason"}}]

    result = await _run()
    after = _writes(fake)
    again = await _run()

    assert len(result["saves"]) == 2
    for mode in ("kis_live", "toss_live"):
        key = f"gen:kr:234567:sell:{mode}"
        history = await draft_service.get_draft(None, key, now=NOW)
        assert [(v.version, v.reduce_basis) for v in history] == [
            (1, "swing_resistance"),
            (2, "operator_reason"),
        ]
        assert [e.kind for e in history[0].events] == ["superseded"]
        assert history[1].open
    assert again["saves"] == [] and _writes(fake) == after


# ---- hk 8580: symbols a batch skipped because holdings were unread ----------


def _unread(symbols: list[str] | None) -> dict:
    """``params`` of a batch that could not match its holdings read (hk 8024).

    The run's own state is ``ok``, so only the skipped list protects a draft.
    """
    block: dict[str, Any] = {
        "sell_symbols": 1,
        "rows": 0,
        "skipped_reason": "holdings_snapshot_mismatch",
    }
    if symbols is not None:
        block["skipped_symbols"] = symbols
    return _scoring(held=block)


@pytest.mark.asyncio
async def test_a_skipped_symbol_keeps_its_drafts_and_an_absent_one_does_not(
    fake: FakeStore,
    batch: dict,
) -> None:
    batch["plans"] = [reduce_plan(), plan()]
    await _run()
    batch["plans"], batch["params"] = [], _unread(["234567"])
    before = _writes(fake)

    result = await _run()

    assert result["kept_holdings_unread"] == 2
    assert [(w["symbol"], w["reason"]) for w in result["withdrawals"]] == [
        ("005930", "plan_absent")
    ] * 2
    assert result["saves"] == []
    assert _writes(fake) == (before[0], before[1] + 2)
    for mode in ("kis_live", "toss_live"):
        key = f"gen:kr:234567:sell:{mode}"
        (kept,) = await draft_service.get_draft(None, key, now=NOW)
        assert kept.open


@pytest.mark.asyncio
async def test_without_a_skipped_list_the_runs_sell_board_is_kept(
    fake: FakeStore,
    batch: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batch["plans"] = [reduce_plan(), plan()]
    await _run()
    batch["plans"], batch["params"] = [], _unread(None)
    read = AsyncMock(return_value=frozenset({"234567"}))
    monkeypatch.setattr(generator, "read_sell_board_symbols", read)

    result = await _run()

    assert read.await_args.args[1] == RUN_ID
    assert result["kept_holdings_unread"] == 2
    assert {w["symbol"] for w in result["withdrawals"]} == {"005930"}


# ---- hk 8581: plan_absent needs a batch that proves its candidate set -------

SELL_KEYS = [f"gen:kr:234567:sell:{m}" for m in ("kis_live", "toss_live")]
ADD_ON_KEYS = [f"gen:kr:000660:buy:{m}" for m in ("kis_live", "toss_live")]
BUY_KEYS = [f"gen:kr:005930:buy:{m}" for m in ("kis_live", "toss_live")]


async def _open_reduce_add_on_and_buy(batch: dict) -> None:
    batch["plans"] = [reduce_plan(), plan("000660", id=12), plan()]
    batch["row_kinds"] = {12: "add_on"}
    saved = await _run()
    assert {(line["draft_key"], line["kind"]) for line in saved["saves"]} == {
        *((key, "reduce") for key in SELL_KEYS),
        *((key, "add_on") for key in ADD_ON_KEYS),
        *((key, "buy") for key in BUY_KEYS),
    }


async def _is_open(key: str) -> bool:
    return (await draft_service.get_draft(None, key, now=NOW))[-1].open


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state", ["read_failed", "unavailable", "unconfirmed", "not_recorded", None]
)
async def test_unproven_holdings_keep_reduce_and_add_on_but_not_new_entry(
    fake: FakeStore,
    batch: dict,
    state: str | None,
) -> None:
    await _open_reduce_add_on_and_buy(batch)
    # every account failed: an empty sell board, so no skipped list to go by
    batch["plans"] = []
    batch["params"] = _scoring(state, held={"sell_symbols": 0})

    result = await _run()

    assert result["kept_holdings_unread"] == 4
    assert result["kept_unproven_batch"] == 0
    assert [(w["draft_key"], w["reason"]) for w in result["withdrawals"]] == [
        (key, "plan_absent") for key in BUY_KEYS
    ]
    for key in SELL_KEYS + ADD_ON_KEYS:
        assert await _is_open(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["ok", "confirmed_empty", "not_applicable"])
async def test_proven_holdings_withdraw_every_absent_draft(
    fake: FakeStore,
    batch: dict,
    state: str,
) -> None:
    await _open_reduce_add_on_and_buy(batch)
    batch["plans"] = []
    batch["params"] = _scoring(state, held={"sell_symbols": 0})

    result = await _run()

    assert sorted((w["draft_key"], w["reason"]) for w in result["withdrawals"]) == [
        (key, "plan_absent") for key in sorted(SELL_KEYS + ADD_ON_KEYS + BUY_KEYS)
    ]
    assert result["kept_holdings_unread"] == 0
    assert result["kept_unproven_batch"] == 0


@pytest.mark.asyncio
async def test_a_buy_row_does_not_prove_a_reduce_draft_away(
    fake: FakeStore,
    batch: dict,
) -> None:
    # The symbol is still ranked on the buy board of a run that could not read
    # holdings: no row on the sell side says nothing about the reduce drafts.
    batch["plans"] = [reduce_plan()]
    await _run()
    batch["plans"] = [plan("234567")]
    batch["params"] = _scoring("read_failed", held={"sell_symbols": 0})

    result = await _run()

    assert result["withdrawals"] == []
    assert result["kept_holdings_unread"] == 2
    for key in SELL_KEYS:
        assert await _is_open(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [[], [plan("035420")]])
async def test_a_batch_without_a_scoring_run_withdraws_nothing_as_absent(
    fake: FakeStore,
    batch: dict,
    rows: list,
) -> None:
    await _open_reduce_add_on_and_buy(batch)
    batch["plans"], batch["params"] = rows, {"top_n": 20}  # screener fallback
    events = len(fake.events)

    # hk 9129: an unscored batch makes, changes and withdraws no draft at all.
    with pytest.raises(generator.BatchLinkRefused, match="batch_unscored"):
        await _run()

    assert len(fake.events) == events
    for key in SELL_KEYS + ADD_ON_KEYS + BUY_KEYS:
        assert await _is_open(key)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params", [{"top_n": 20}, _scoring("read_failed", held={"sell_symbols": 0})]
)
@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (watch_plan(), "plan_watch"),
        (plan(account_type="mock", mock_only=True), "plan_mock_only"),
        (plan(valid_until=NOW - timedelta(minutes=1)), "plan_expired"),
    ],
)
async def test_a_present_row_still_withdraws_in_an_unproven_batch(
    fake: FakeStore,
    batch: dict,
    params: dict,
    row: dict,
    reason: str,
) -> None:
    await _run()
    batch["plans"], batch["params"] = [row], params

    if "scoring_run_id" not in params:  # hk 9129: unscored, nothing is touched
        with pytest.raises(generator.BatchLinkRefused):
            await _run()
        return
    result = await _run()

    assert [(w["draft_key"], w["reason"]) for w in result["withdrawals"]] == [
        (key, reason) for key in BUY_KEYS
    ]


# ---- hk 8582: a plan row decides only the drafts of its own side -------------

OPPOSITE_ROWS = [
    pytest.param(watch_plan("234567"), id="watch"),
    pytest.param(plan("234567", account_type="mock", mock_only=True), id="mock_only"),
]


async def _open_reduce(batch: dict) -> None:
    batch["plans"] = [reduce_plan()]
    saved = await _run()
    assert [line["draft_key"] for line in saved["saves"]] == SELL_KEYS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "holdings_unread", "unproven_batch"),
    [
        pytest.param(
            _scoring("read_failed", held={"sell_symbols": 0}), 2, 0, id="read_failed"
        ),
        pytest.param({"top_n": 20}, 0, 2, id="no_scoring_run"),
    ],
)
@pytest.mark.parametrize("row", OPPOSITE_ROWS)
async def test_an_opposite_side_row_keeps_reduce_drafts_in_an_unproven_batch(
    fake: FakeStore,
    batch: dict,
    params: dict,
    holdings_unread: int,
    unproven_batch: int,
    row: dict,
) -> None:
    await _open_reduce(batch)
    batch["plans"], batch["params"] = [row], params
    before = _writes(fake)

    if "scoring_run_id" not in params:  # hk 9129: unscored, nothing is touched
        with pytest.raises(generator.BatchLinkRefused):
            await _run()
        assert _writes(fake) == before
        return
    result = await _run()

    assert result["withdrawals"] == []
    assert result["kept_holdings_unread"] == holdings_unread
    assert result["kept_unproven_batch"] == unproven_batch
    assert _writes(fake) == before
    for key in SELL_KEYS:
        assert await _is_open(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("row", OPPOSITE_ROWS)
async def test_a_proving_batch_with_only_an_opposite_side_row_is_plan_absent(
    fake: FakeStore,
    batch: dict,
    row: dict,
) -> None:
    await _open_reduce(batch)
    batch["plans"] = [row]

    result = await _run()

    assert [(w["draft_key"], w["reason"]) for w in result["withdrawals"]] == [
        (key, "plan_absent") for key in SELL_KEYS
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [_scoring(), _scoring("read_failed", held={"sell_symbols": 0}), {"top_n": 20}],
    ids=["proven", "read_failed", "no_scoring_run"],
)
async def test_a_same_side_watch_row_still_withdraws_a_reduce_draft(
    fake: FakeStore,
    batch: dict,
    params: dict,
) -> None:
    await _open_reduce(batch)
    held_back = reduce_plan(state="watch", reason_code="long_horizon_hold")
    batch["plans"], batch["params"] = [held_back], params

    if "scoring_run_id" not in params:  # hk 9129: unscored, nothing is touched
        with pytest.raises(generator.BatchLinkRefused):
            await _run()
        return
    result = await _run()

    assert [(w["draft_key"], w["reason"]) for w in result["withdrawals"]] == [
        (key, "plan_watch") for key in SELL_KEYS
    ]


@pytest.mark.asyncio
async def test_an_opposite_side_row_does_not_unskip_a_skipped_symbol(
    fake: FakeStore,
    batch: dict,
) -> None:
    await _open_reduce(batch)
    batch["plans"], batch["params"] = [watch_plan("234567")], _unread(["234567"])

    result = await _run()

    assert result["withdrawals"] == []
    assert result["kept_holdings_unread"] == 2


@pytest.mark.asyncio
async def test_a_draft_the_generator_withdrew_is_saved_again(
    fake: FakeStore,
    batch: dict,
) -> None:
    await _run()
    batch["plans"] = []  # the symbol drops out of the batch ...
    gone = await _run()
    batch["plans"] = [plan()]  # ... and returns on the same plan version

    back = await _run()

    assert [w["reason"] for w in gone["withdrawals"]] == ["plan_absent"] * 2
    assert len(back["saves"]) == 2
    history = await draft_service.get_draft(None, "gen:kr:005930:buy:kis_live", now=NOW)
    assert [v.version for v in history] == [1, 2]
    assert history[1].open


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", ["operator:robin", "dots"])
async def test_a_draft_somebody_else_withdrew_is_never_reopened(
    fake: FakeStore,
    batch: dict,
    actor: str,
) -> None:
    await _run()
    await draft_service.withdraw_draft(
        None, "gen:kr:005930:buy:kis_live", actor=actor, now=NOW
    )
    batch["plans"] = [plan(plan_version=9, quantity=D("20"))]

    result = await _run()

    assert [line["draft_key"] for line in result["saves"]] == [
        "gen:kr:005930:buy:toss_live"
    ]
    assert result["kept_withdrawn"] == ["gen:kr:005930:buy:kis_live"]
    history = await draft_service.get_draft(None, "gen:kr:005930:buy:kis_live", now=NOW)
    assert [v.version for v in history] == [1] and not history[0].open


@pytest.mark.asyncio
async def test_a_skipped_version_stays_skipped_until_the_plan_changes(
    fake: FakeStore,
    batch: dict,
) -> None:
    key = "gen:kr:005930:buy:kis_live"
    await _run()
    await draft_service.skip_draft(
        None, key, version=1, actor="operator:robin", reason="later", now=NOW
    )

    same = await _run()
    batch["plans"] = [plan(plan_version=9, quantity=D("20"))]
    changed = await _run()

    assert same["saves"] == [] and same["withdrawals"] == []
    assert key in [line["draft_key"] for line in changed["saves"]]
    history = await draft_service.get_draft(None, key, now=NOW)
    assert [(v.version, v.open) for v in history] == [(1, False), (2, True)]


@pytest.mark.asyncio
async def test_a_withdrawal_landing_before_the_key_lock_is_seen(
    fake: FakeStore,
    batch: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _run()
    batch["plans"] = [plan(plan_version=4)]
    real_lock = draft_service.lock_draft_key
    fired: list[str] = []

    async def operator_withdraws_first(db, key):
        if not fired:
            fired.append(key)
            await draft_service.withdraw_draft(
                None, "gen:kr:005930:buy:kis_live", actor="operator:robin", now=NOW
            )
        await real_lock(db, key)

    monkeypatch.setattr(draft_service, "lock_draft_key", operator_withdraws_first)

    result = await _run()

    assert result["kept_withdrawn"] == ["gen:kr:005930:buy:kis_live"]
    assert [line["account_mode"] for line in result["saves"]] == ["toss_live"]


@pytest.mark.asyncio
async def test_a_commit_run_holds_the_market_and_every_key_before_writing(
    fake: FakeStore,
    batch: dict,
) -> None:
    db = _db()

    await _run(db)

    statement, params = db.execute.await_args_list[0].args
    assert "pg_advisory_xact_lock" in str(statement)
    assert params == {"key": "review.order_drafts:generator:kr"}
    # both keys are locked by the run, and again by save_draft
    assert fake.locked.count("gen:kr:005930:buy:kis_live") == 2


# ---- acceptance 3: other sources are left alone ----------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("current", [[plan()], [watch_plan()], []])
async def test_an_open_dots_draft_is_never_withdrawn_or_superseded(
    fake: FakeStore,
    batch: dict,
    current: list,
) -> None:
    await _stored(fake, _dots())
    # a dots draft squatting on the generator's own key is not touched either
    await _stored(fake, _dots(draft_key="gen:kr:005930:buy:kis_live"))
    batch["plans"] = current

    result = await _run()

    for key in ("dots-samsung", "gen:kr:005930:buy:kis_live"):
        history = await draft_service.get_draft(None, key, now=NOW)
        assert [v.version for v in history] == [1]
        assert history[0].events == () and history[0].open
        assert history[0].source == "dots"
    assert all("kis_live" not in line["draft_key"] for line in result["saves"])
    if current and current[0]["state"] == "active":
        assert result["foreign"] == ["gen:kr:005930:buy:kis_live"]


@pytest.mark.asyncio
async def test_operator_owned_key_is_refused_and_other_saves_continue(
    fake: FakeStore, batch: dict
) -> None:
    key = "gen:kr:005930:buy:kis_live"
    original = await _stored(fake, _dots(draft_key=key, source="operator"))
    batch["plans"] = [plan()]

    result = await _run()

    assert result["refused"] == [
        {"symbol": "005930", "draft_key": key, "error": "operator_owned"}
    ]
    assert [line["draft_key"] for line in result["saves"]] == [
        "gen:kr:005930:buy:toss_live"
    ]
    assert await draft_service.get_draft(None, key, now=NOW) == [original]


# ---- refusals, dry run, missing batch --------------------------------------


@pytest.mark.asyncio
async def test_a_refused_save_is_reported_per_symbol_and_the_run_goes_on(
    fake: FakeStore,
    batch: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batch["plans"] = [plan(), plan("000660")]
    real_save = draft_service.save_draft

    async def refuse_samsung(db, command, **kwargs):
        if command.symbol == "005930":
            raise OrderDraftRefused("valid_until_past", field="valid_until")
        return await real_save(db, command, **kwargs)

    monkeypatch.setattr(draft_service, "save_draft", refuse_samsung)

    result = await _run()

    assert {(r["symbol"], r["error"]) for r in result["refused"]} == {
        ("005930", "valid_until_past")
    }
    assert len(result["refused"]) == 2
    assert [line["symbol"] for line in result["saves"]] == ["000660", "000660"]


@pytest.mark.asyncio
async def test_a_dry_run_lists_the_changes_and_writes_nothing(
    fake: FakeStore,
    batch: dict,
) -> None:
    await _run()
    batch["plans"] = [plan("000660")]
    before = _writes(fake)
    locked = list(fake.locked)

    result = await _run(commit=False)

    assert [line["symbol"] for line in result["saves"]] == ["000660", "000660"]
    assert [w["reason"] for w in result["withdrawals"]] == ["plan_absent"] * 2
    assert _writes(fake) == before and fake.locked == locked


@pytest.mark.asyncio
async def test_a_market_without_a_batch_writes_nothing(
    fake: FakeStore,
    batch: dict,
) -> None:
    await _run()
    batch["plans"] = None
    before = _writes(fake)

    result = await _run()

    assert result == {"batch_id": None, "reason": "no_batch"}
    assert _writes(fake) == before


# ---- one transaction per market ---------------------------------------------


class _Session:
    def __init__(self) -> None:
        self.execute = AsyncMock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    def begin(self):
        return _Session()


@pytest.mark.asyncio
async def test_one_failing_market_leaves_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions: list[_Session] = []

    def factory() -> _Session:
        sessions.append(_Session())
        return sessions[-1]

    async def per_market(_db, market, **_kwargs):
        if market == "kr":
            raise RuntimeError("fixture")
        return {"batch_id": 1}

    monkeypatch.setattr(generator, "generate_market", per_market)

    report = await generator.generate(factory, ("kr", "us"), commit=False, now=NOW)

    assert report["failures"] == {"kr": "RuntimeError"}
    assert report["markets"] == {"us": {"batch_id": 1}}
    assert report["mode"] == "dry_run"
    assert len(sessions) == 2
    # a dry run cannot write: its transaction is read only
    assert "SET TRANSACTION READ ONLY" in str(sessions[1].execute.await_args.args[0])


class _FailsOnCommit(_Session):
    def begin(self):
        return _FailingTransaction()


class _FailingTransaction(_Session):
    async def __aexit__(self, *_exc):
        raise ConnectionError("fixture")


@pytest.mark.asyncio
async def test_a_failed_commit_reports_no_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        generator, "generate_market", AsyncMock(return_value={"saves": ["x"]})
    )

    report = await generator.generate(_FailsOnCommit, ("kr",), commit=True, now=NOW)

    assert report["markets"] == {}
    assert report["failures"] == {"kr": "ConnectionError"}


@pytest.mark.asyncio
async def test_unknown_market_is_refused() -> None:
    with pytest.raises(ValueError):
        await generator.generate_market(None, "binance", now=NOW, commit=False)


# ---- hk 8583: held live accounts make sell drafts on a not-live reduce row -----

KIS = "kis:aaaaaaaaaaaaaaaa"
TOSS = "toss:bbbbbbbbbbbbbbbb"
UPBIT = "upbit:cccccccccccccccc"


def held_reduce(
    accounts: list[tuple[str, str]], *, quantity: str | None = None, **overrides: Any
) -> dict:
    """A mock, mock_only reduce row whose held block names ``accounts``."""
    row = reduce_plan(account_type="mock", mock_only=True, **overrides)
    block = {
        **row["held"],
        "quantity": {
            **row["held"]["quantity"],
            "accounts": [{"account_ref": r, "quantity": q} for r, q in accounts],
        },
    }
    row["held"] = block
    if quantity is not None:
        row["quantity"] = quantity
    return row


def test_one_held_live_account_makes_one_sell_draft_with_its_quantity() -> None:
    decision = decide([held_reduce([(KIS, "120")], quantity="100")])

    assert [c.draft_key for c in decision.saves] == ["gen:kr:234567:sell:kis_live"]
    command = decision.saves[0]
    assert (command.kind, command.side, command.account_mode) == (
        "reduce",
        "sell",
        "kis_live",
    )
    assert command.quantity == "100"
    assert command.limit_price == "10900"
    assert command.reduce_basis == "swing_resistance"
    assert command.source_ref["held_account_override"] is True
    assert decision.held_account_unmapped == ()
    normalize(command, now=NOW)


def test_two_held_accounts_each_stay_within_their_own_held_quantity() -> None:
    decision = decide([held_reduce([(KIS, "60"), (TOSS, "20")], quantity="40")])

    by_key = {c.draft_key: c for c in decision.saves}
    assert set(by_key) == {
        "gen:kr:234567:sell:kis_live",
        "gen:kr:234567:sell:toss_live",
    }
    assert by_key["gen:kr:234567:sell:kis_live"].quantity == "30"
    assert by_key["gen:kr:234567:sell:toss_live"].quantity == "10"
    assert {c.group_key for c in decision.saves} == {"gen:kr:234567:sell"}
    assert all(c.source_ref["held_account_override"] for c in decision.saves)


def test_a_share_is_capped_by_the_accounts_held_quantity() -> None:
    # a plan quantity above the held total never sells more than an account holds
    decision = decide([held_reduce([(KIS, "1"), (TOSS, "2")], quantity="10")])

    quantities = {c.account_mode: c.quantity for c in decision.saves}
    assert quantities == {"kis_live": "1", "toss_live": "2"}


def test_a_share_is_floored_to_whole_shares() -> None:
    decision = decide([held_reduce([(KIS, "4"), (TOSS, "5")], quantity="5")])

    # 5 x 4/9 = 2.22 -> 2 and 5 x 5/9 = 2.77 -> 2
    quantities = {c.account_mode: c.quantity for c in decision.saves}
    assert quantities == {"kis_live": "2", "toss_live": "2"}


def test_an_account_whose_share_floors_to_zero_makes_no_draft() -> None:
    decision = decide([held_reduce([(KIS, "1"), (TOSS, "99")], quantity="5")])

    assert [c.account_mode for c in decision.saves] == ["toss_live"]


def test_upbit_shares_are_floored_to_the_eighth_decimal() -> None:
    targets, unmapped = generator._held_targets(
        "upbit",
        {
            "quantity": "0.123456789",
            "held": {
                "quantity": {
                    "accounts": [{"account_ref": UPBIT, "quantity": "0.30000000"}]
                }
            },
        },
    )
    assert unmapped == []
    assert [(t.account_mode, t.quantity) for t in targets] == [
        ("upbit_live", "0.12345678")
    ]


def test_an_unmappable_account_is_skipped_and_reported() -> None:
    row = held_reduce(
        [(KIS, "100"), ("bogus:1234567890abcdef", "50"), ("kis:unidentified", "9")],
        quantity="100",
    )
    decision = decide([row])

    assert [c.account_mode for c in decision.saves] == ["kis_live"]
    assert decision.held_account_unmapped == (
        "234567:bogus:1234567890abcdef",
        "234567:kis:unidentified",
    )


def test_a_ref_of_a_broker_the_market_does_not_allow_is_unmapped() -> None:
    row = held_reduce([(UPBIT, "100")], quantity="100")
    decision = decide([row])  # kr market: upbit_live is not one of its modes

    assert decision.saves == ()
    assert decision.held_account_unmapped == (f"234567:{UPBIT}",)


@pytest.mark.parametrize("accounts", [[], [(KIS, "0")], [(KIS, "-3")]])
def test_no_held_account_makes_no_draft(accounts) -> None:
    decision = decide([held_reduce(accounts, quantity="100")])

    assert decision.saves == () and decision.held_account_unmapped == ()


def test_a_mock_buy_row_still_makes_no_draft() -> None:
    decision = decide([plan(account_type="mock", mock_only=True)])

    assert decision.saves == () and decision.held_account_unmapped == ()


def test_a_mock_account_batch_makes_no_override_draft() -> None:
    row = held_reduce([(KIS, "120")], quantity="100")
    decision = generator.decide(
        "kr", [row], {}, [], now=NOW, proof="proven", live_batch=False
    )

    assert decision.saves == ()


def test_an_expired_or_watch_reduce_row_makes_no_override_draft() -> None:
    expired = held_reduce([(KIS, "120")], valid_until=NOW - timedelta(minutes=1))
    watching = held_reduce([(KIS, "120")], state="watch", reason_code="stale_bars")

    assert decide([expired]).saves == ()
    assert decide([watching]).saves == ()


def test_a_live_reduce_row_keeps_the_all_accounts_fan_out() -> None:
    decision = decide([reduce_plan()])

    assert [c.account_mode for c in decision.saves] == ["kis_live", "toss_live"]
    assert all("held_account_override" not in c.source_ref for c in decision.saves)


@pytest.mark.asyncio
async def test_override_drafts_are_idempotent_on_the_same_plan_version(
    fake: FakeStore,
    batch: dict,
) -> None:
    batch["plans"] = [held_reduce([(KIS, "60"), (TOSS, "20")], quantity="40")]
    first = await _run()
    before = _writes(fake)
    # a later batch restating the same version
    batch["batch_id"] = 6
    batch["plans"] = [
        held_reduce([(KIS, "60"), (TOSS, "20")], quantity="40", batch_id=6, id=99)
    ]

    second = await _run()

    assert len(first["saves"]) == 2
    assert second["saves"] == [] and second["withdrawals"] == []
    assert second["unchanged"] == 2
    assert _writes(fake) == before


@pytest.mark.asyncio
async def test_an_account_that_stops_holding_the_symbol_has_its_draft_withdrawn(
    fake: FakeStore,
    batch: dict,
) -> None:
    batch["plans"] = [held_reduce([(KIS, "60"), (TOSS, "20")], quantity="40")]
    await _run()
    batch["plans"] = [held_reduce([(KIS, "60")], quantity="40")]

    report = await _run()

    assert {(w["draft_key"], w["reason"]) for w in report["withdrawals"]} == {
        ("gen:kr:234567:sell:toss_live", "held_account_absent")
    }
    # the account that still holds the symbol keeps its open draft
    assert [d.draft_key for d in _latest(fake) if d.open] == [
        "gen:kr:234567:sell:kis_live"
    ]


@pytest.mark.asyncio
async def test_a_mock_account_batch_writes_no_override_draft(
    fake: FakeStore,
    batch: dict,
) -> None:
    batch["plans"] = [held_reduce([(KIS, "120")], quantity="100")]
    batch["params"] = _scoring(account="kis_mock")

    report = await _run()

    assert report["saves"] == [] and _writes(fake) == (0, 0)


@pytest.mark.asyncio
async def test_the_report_counts_unmapped_held_accounts(
    fake: FakeStore,
    batch: dict,
) -> None:
    batch["plans"] = [
        held_reduce([(KIS, "100"), ("bogus:1234567890abcdef", "5")], quantity="100")
    ]

    report = await _run()

    assert len(report["saves"]) == 1
    assert report["held_account_unmapped"] == 1
    assert report["held_account_unmapped_accounts"] == ["234567:bogus:1234567890abcdef"]


# ---- hk 9129: the batch/run link and the pinned batch ------------------------


@pytest.mark.asyncio
async def test_a_pinned_batch_is_read_by_id_not_the_newest(
    fake: FakeStore, batch: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Race: an unscored batch stored right after the plan commit is the newest,
    yet the pinned run drafts from the committed batch."""
    batch["params"] = {"top_n": 20}  # the newest batch: a screener fallback
    pinned = {"batch_id": 4, "market": "kr", "plans": [plan()], "params": _scoring()}
    batch["newest_scored"] = 4  # the unscored newest batch is not a scored one
    read: list = []

    async def read_batch_v2(_db, batch_id):
        read.append(batch_id)
        return pinned

    async def verify(_db, batch_id, _market, run_id):
        return None if batch_id == 4 and run_id == RUN_ID else "run_id_mismatch"

    monkeypatch.setattr(generator, "read_batch_v2", read_batch_v2)
    monkeypatch.setattr(generator, "_verify_batch", verify)

    result = await generator.generate_market(
        _db(), "kr", now=NOW, commit=True, batch_id=4, run_id=RUN_ID
    )

    assert read == [4]
    assert result["batch_id"] == 4
    assert result["saves"]
    # The unpinned (standalone CLI) path reads the newest batch and refuses it.
    monkeypatch.setattr(generator, "_verify_batch", lambda *_a: _refuse())
    with pytest.raises(generator.BatchLinkRefused):
        await generator.generate_market(_db(), "kr", now=NOW, commit=True)


async def _refuse() -> str:
    return "batch_unscored"


@pytest.mark.asyncio
async def test_a_wrong_run_id_writes_nothing(fake: FakeStore, batch: dict) -> None:
    before = _writes(fake)
    with pytest.raises(generator.BatchLinkRefused, match="run_id_mismatch"):
        await generator.generate_market(
            _db(),
            "kr",
            now=NOW,
            commit=True,
            run_id="33333333-3333-3333-3333-333333333333",
        )
    assert _writes(fake) == before


@pytest.mark.asyncio
async def test_a_batch_a_newer_scored_batch_supersedes_is_refused(
    fake: FakeStore, batch: dict
) -> None:
    """Even when the newer batch only withdrew drafts or changed nothing: the
    check reads the batches, not what the drafts recorded."""
    await _run()
    batch["batch_id"], batch["newest_scored"] = 4, 5
    before = _writes(fake)

    with pytest.raises(generator.BatchLinkRefused, match="batch_superseded"):
        await _run()
    assert _writes(fake) == before


@pytest.mark.asyncio
async def test_generate_pins_each_market_and_refuses_unpinned_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list = []

    async def per_market(_db, market, *, now, commit, batch_id=None, run_id=None):
        seen.append((market, batch_id, run_id))
        if market == "us":
            raise generator.BatchLinkRefused("run_missing")
        return {"batch_id": batch_id}

    monkeypatch.setattr(generator, "generate_market", per_market)
    report = await generator.generate(
        _Factory,
        ("kr", "kr_nxt", "us"),
        commit=True,
        now=NOW,
        batches={"kr": 7, "us": 8},
        runs={"kr": RUN_ID, "us": RUN_ID},
    )

    assert seen == [("kr", 7, RUN_ID), ("us", 8, RUN_ID)]
    assert report["markets"] == {"kr": {"batch_id": 7}}
    assert report["failures"] == {
        "kr_nxt": "batch_link:batch_not_pinned",
        "us": "batch_link:run_missing",
    }


class _Factory:
    """A session whose ``begin`` and context do nothing."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    def begin(self):
        return self

    async def execute(self, *_a, **_k):
        return None
