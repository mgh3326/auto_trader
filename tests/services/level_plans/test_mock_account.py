"""hk 8051 — the kis_mock plan set: held rows from the mock account, bound to the run."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.kis_mock_level_plan_holdings import (
    BALANCE_BASIS,
    LEDGER_BASIS,
    read_kis_mock_holdings,
)
from app.services.level_plans import mock_account as mock_rules
from app.services.level_plans import producer, readers, scoring
from app.services.level_plans.rules import WatchlistBound
from scripts import build_level_plans as cli
from tests.services.level_plans.test_producer import (
    NOW,
    RUN_ID,
    _excluding_run,
    _held_run,
    _patch,
    _peak_patch,
)

pytestmark = pytest.mark.unit

MOCK_REF = "acct_" + "ab" * 16
GOLDEN = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "level_plans"
    / "hk8051_live_batch_golden.json"
)


def _account(quantities: dict[str, str] | None, *, basis: str = BALANCE_BASIS):
    quantities = quantities or {}
    decimals = {symbol: Decimal(qty) for symbol, qty in quantities.items()}
    return mock_rules.MockAccount(
        positions=scoring.HeldPositions(
            True,
            None,
            decimals,
            {symbol: ((MOCK_REF, qty),) for symbol, qty in decimals.items()},
        ),
        state="ok" if decimals else "confirmed_empty",
        basis=basis,
        observed_at=NOW,
        account_ref=MOCK_REF,
    )


def _unread(state: str, reason: str) -> mock_rules.MockAccount:
    return mock_rules.MockAccount(
        positions=scoring.HeldPositions(False, reason),
        state=state,
        observed_at=NOW,
        account_ref=MOCK_REF,
    )


async def _build(monkeypatch, account, *, run=None, **patches):
    _peak_patch(monkeypatch, **patches)
    return await producer.build_market(
        None,
        "kr",
        top_n=20,
        now=NOW,
        scoring_run=run or _held_run(),
        mock_account=account,
    )


@pytest.mark.asyncio
async def test_a_mock_held_symbol_gets_a_reduce_row_bound_to_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict = {}

    async def sell_reservations(db, market, cutoff, **kwargs):
        seen.update(kwargs)
        return readers.SellReservations(True, None, {"000270": Decimal("20")})

    batch = await _build(
        monkeypatch,
        _account({"000270": "120"}),
        sell_reservations=sell_reservations,
    )

    reduce = next(plan for plan in batch.plans if plan.symbol == "000270")
    assert reduce.state == "active" and reduce.v2.side == "reduce"
    assert reduce.quantity == Decimal(100)  # 120 held less 20 on open mock sells
    assert reduce.v2.account_type == "mock" and reduce.mock_only is True
    assert (reduce.v2.venue, reduce.v2.session) == ("KRX", "krx_regular")
    assert seen == {"kis_mock_only": True}
    assert batch.params["scoring_run_id"] == RUN_ID
    assert batch.params["account"] == "kis_mock"
    assert batch.params["holdings_state"] == "ok"
    held = batch.inputs["000270"]["held"]
    assert held["decision"] == "reduce"
    assert held["quantity"]["accounts"] == [
        {"account_ref": MOCK_REF, "quantity": "120"}
    ]
    assert batch.params["held"]["reduce_rows"] == 1
    # the ranked buy row is an ordinary buy plan, mock too
    buy = next(plan for plan in batch.plans if plan.symbol == "005930")
    assert buy.v2 is None and buy.mock_only is True
    # every row names the account and the run, ranked or not
    for symbol, record in batch.inputs.items():
        assert record["account"] == "kis_mock", symbol
        assert record["scoring_run_id"] == RUN_ID, symbol
        assert record["mock_holdings_basis"] == BALANCE_BASIS


@pytest.mark.asyncio
async def test_the_runs_live_sell_board_is_not_the_mock_account_holdings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 068270 is on the run's (live) sell board; the mock account holds nothing.
    batch = await _build(monkeypatch, _account({}))

    assert "068270" not in {plan.symbol for plan in batch.plans}
    assert batch.params["held"] == {"sell_symbols": 0}
    assert batch.params["holdings_state"] == "confirmed_empty"
    assert "mock_holdings_unavailable" not in batch.warnings


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("read_failed", "kis_mock_balance_read_failed; kis_mock_ledger_read_failed"),
        ("unavailable", "kis_mock_not_configured; kis_mock_ledger_no_rows"),
    ],
)
@pytest.mark.asyncio
async def test_an_unread_mock_account_yields_no_reduce_rows_and_says_why(
    monkeypatch: pytest.MonkeyPatch, state: str, reason: str
) -> None:
    async def never(*args, **kwargs):
        raise AssertionError("reservations are not read without positions")

    batch = await _build(monkeypatch, _unread(state, reason), sell_reservations=never)

    assert all(plan.v2 is None or plan.v2.side != "reduce" for plan in batch.plans)
    assert batch.params["held"] == {
        "sell_symbols": 0,
        "rows": 0,
        "skipped_reason": reason,
        "skipped_symbols": [],
    }
    assert batch.params["holdings_state"] == state
    assert {"mock_holdings_unavailable", "held_reduce_skipped"} <= set(batch.warnings)
    # the buy rows are still built, as mock rows
    assert [plan.symbol for plan in batch.plans] == ["005930"]


@pytest.mark.asyncio
async def test_a_symbol_listed_for_live_is_left_out_of_the_mock_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = WatchlistBound(
        market="kr", symbol="000270", budget_krw=Decimal("600000"), allowed_side="both"
    )

    async def watchlist_bounds(db, market: str):
        return {"000270": bound}

    batch = await _build(
        monkeypatch, _account({"000270": "10"}), watchlist_bounds=watchlist_bounds
    )

    assert "000270" not in {plan.symbol for plan in batch.plans}
    assert "mock_account_live_listed_skipped" in batch.warnings
    assert batch.params["mock_account"]["live_listed_skipped"] == ["000270"]
    assert batch.params["held"] == {"sell_symbols": 0}


@pytest.mark.asyncio
async def test_a_mock_build_needs_a_run_and_a_supported_market(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch)
    with pytest.raises(ValueError, match="mock_account_requires_scoring_run"):
        await producer.build_market(
            None, "kr", top_n=20, now=NOW, mock_account=_account({})
        )
    with pytest.raises(ValueError, match="mock_account_market_unsupported"):
        await producer.build_market(
            None,
            "upbit",
            top_n=20,
            now=NOW,
            scoring_run=_excluding_run(),
            mock_account=_account({}),
        )


def _golden_payload(batch: producer.MarketPlans) -> dict:
    return json.loads(
        json.dumps(
            {"batch": cli._plan_payload(batch), "inputs": batch.inputs},
            sort_keys=True,
            default=str,
        )
    )


@pytest.mark.asyncio
async def test_live_batches_are_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Byte-for-byte what the same builds produced before hk 8051 (golden)."""
    golden = json.loads(GOLDEN.read_text())

    _peak_patch(monkeypatch)
    scored = await producer.build_market(
        None, "kr", top_n=20, now=NOW, scoring_run=_held_run()
    )
    assert _golden_payload(scored) == golden["scoring_run_live"]

    _patch(monkeypatch)
    screened = await producer.build_market(None, "kr", top_n=20, now=NOW)
    assert _golden_payload(screened) == golden["screener_live"]


# ---- the holdings reader ------------------------------------------------------


class _Db:
    """The savepoint the ledger fallback runs in; the repository is replaced."""

    def begin_nested(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _ledger(monkeypatch, net=None, error=None):
    class Repo:
        def __init__(self, db):
            pass

        async def net_quantity_by_match_key_since(self, *, cutover):
            if error is not None:
                raise error
            return net

    monkeypatch.setattr(
        "app.services.execution_ledger.repository.ExecutionLedgerRepository", Repo
    )


def _key(symbol, *, mode="mock", broker="kis", instrument="equity_kr", currency="KRW"):
    return (broker, mode, "krx", instrument, symbol, currency)


async def _read(monkeypatch, *, balance=None, configured=True, ref=MOCK_REF):
    async def balance_reader():
        if isinstance(balance, Exception):
            raise balance
        return balance

    return await read_kis_mock_holdings(
        _Db(),
        now=NOW,
        balance_reader=balance_reader,
        configured=lambda: configured,
        account_ref=lambda: ref,
    )


@pytest.mark.asyncio
async def test_a_complete_balance_read_is_the_first_choice(monkeypatch) -> None:
    _ledger(monkeypatch, error=AssertionError("the ledger is only a fallback"))
    rows = {
        "complete": True,
        "rows": [
            {"pdno": "000270", "hldg_qty": "120"},
            {"pdno": "005930", "hldg_qty": "3"},
        ],
    }
    account = await _read(monkeypatch, balance=rows)

    assert account.state == "ok" and account.basis == BALANCE_BASIS
    assert account.positions.quantities == {
        "000270": Decimal(120),
        "005930": Decimal(3),
    }
    assert account.positions.by_account["000270"] == ((MOCK_REF, Decimal(120)),)
    # the stored record names the basis and the state, never an account number
    assert set(account.record) == {
        "account",
        "holdings_state",
        "holdings_basis",
        "holdings_observed_at",
        "holdings_reason",
        "holdings_note",
    }


@pytest.mark.asyncio
async def test_an_empty_complete_balance_is_confirmed_empty(monkeypatch) -> None:
    account = await _read(monkeypatch, balance={"complete": True, "rows": []})
    assert account.state == "confirmed_empty" and account.positions.usable


@pytest.mark.parametrize(
    "balance",
    [
        {"complete": False, "rows": [{"pdno": "000270", "hldg_qty": "1"}]},
        {"complete": True, "rows": [{"pdno": "000270", "hldg_qty": "x"}]},
        {"complete": True, "rows": "nope"},
        RuntimeError("boom"),
    ],
    ids=["incomplete", "bad_quantity", "bad_rows", "exception"],
)
@pytest.mark.asyncio
async def test_a_balance_that_proves_nothing_is_not_an_empty_list(
    monkeypatch, balance
) -> None:
    _ledger(monkeypatch, net={})  # no kis mock row either: nothing proves flat
    account = await _read(monkeypatch, balance=balance)

    assert account.state == "read_failed" and not account.positions.usable
    assert account.positions.quantities == {}
    assert "kis_mock_ledger_no_rows" in account.positions.reason


@pytest.mark.asyncio
async def test_the_ledger_is_the_fallback_and_records_its_basis(monkeypatch) -> None:
    _ledger(
        monkeypatch,
        net={
            _key("000270"): Decimal(5),
            _key("005930"): Decimal(0),
            _key("035420", mode="live"): Decimal(9),  # not this account
            _key("AAPL", instrument="equity_us", currency="USD"): Decimal(4),
        },
    )
    account = await _read(monkeypatch, configured=False)

    assert account.basis == LEDGER_BASIS and account.state == "ok"
    assert account.positions.quantities == {"000270": Decimal(5)}
    assert account.note == "kis_mock_not_configured"


@pytest.mark.asyncio
async def test_a_negative_ledger_net_is_unusable(monkeypatch) -> None:
    _ledger(monkeypatch, net={_key("000270"): Decimal(-1)})
    account = await _read(monkeypatch, configured=False)
    assert not account.positions.usable
    assert "kis_mock_ledger_net_negative" in account.positions.reason


@pytest.mark.asyncio
async def test_an_unidentified_account_is_unusable(monkeypatch) -> None:
    account = await _read(monkeypatch, balance={"complete": True, "rows": []}, ref=None)
    assert account.state == "unavailable"
    assert account.positions.reason == "kis_mock_account_unidentified"


def test_state_and_usability_cannot_disagree() -> None:
    with pytest.raises(ValueError):
        mock_rules.MockAccount(positions=scoring.HeldPositions(False, "x"), state="ok")


# ---- the CLI ---------------------------------------------------------------


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def begin(self):
        return self


def _factory():
    return _Session()


def _args(**overrides):
    args = cli.parse_args(["--account", "kis_mock", "--from-scoring-run"])
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


@pytest.mark.asyncio
async def test_the_account_flag_needs_a_scoring_run_and_market_kr() -> None:
    code, report = await cli.run(
        cli.parse_args(["--account", "kis_mock"]), session_factory=_factory, now=NOW
    )
    assert (code, report["reason"]) == (2, "account_requires_scoring_run")

    code, report = await cli.run(
        _args(markets="kr,us"), session_factory=_factory, now=NOW
    )
    assert (code, report["reason"]) == (2, "account_market_unsupported")


@pytest.mark.asyncio
async def test_the_cli_builds_only_kr_with_the_account(monkeypatch) -> None:
    built: list = []

    async def resolve(db, market, selection, now):
        return scoring.Resolution("used", None, _held_run())

    async def build_market(db, market, **kwargs):
        built.append((market, kwargs["scoring_run"], kwargs["mock_account"]))
        _peak_patch(monkeypatch)
        raise readers.CalendarUnavailable("stop")

    async def reader(session_factory, now):
        return _account({"000270": "5"})

    monkeypatch.setattr(cli.scoring, "resolve", resolve)
    monkeypatch.setattr(cli.producer, "build_market", build_market)
    code, report = await cli.run(
        _args(), session_factory=_factory, now=NOW, mock_account_reader=reader
    )

    assert [item[0] for item in built] == ["kr"]
    assert built[0][2].positions.quantities == {"000270": Decimal(5)}
    assert report["account"] == "kis_mock"
    assert code == 1 and report["failures"] == {"kr": "calendar_unavailable:stop"}


@pytest.mark.asyncio
async def test_without_a_usable_run_the_mock_build_builds_nothing(monkeypatch) -> None:
    async def resolve(db, market, selection, now):
        return scoring.Resolution("fallback", "no_recent_scoring_run", None)

    async def never(*args, **kwargs):
        raise AssertionError("no screener fallback for a mock build")

    monkeypatch.setattr(cli.scoring, "resolve", resolve)
    monkeypatch.setattr(cli.producer, "build_market", never)
    code, report = await cli.run(_args(), session_factory=_factory, now=NOW)

    assert code == 0 and report["markets"] == {}
    assert report["from_scoring_run"]["skipped"] == {"kr": "no_recent_scoring_run"}


def test_the_default_markets_are_unchanged_without_the_account() -> None:
    from app.services.level_plans.vocabulary import MARKETS

    assert cli._markets(cli.parse_args([]).markets) == list(MARKETS)


# ---- acceptance 2: a mock row replays into exactly one E1 intent -------------------


def _api_response(batch: producer.MarketPlans, symbol: str) -> dict:
    """The level-plans/v2 read response of one stored mock buy row."""
    from app.services.level_plans import v2

    plan = next(p for p in batch.plans if p.symbol == symbol)
    fields = v2.derive_buy(
        market=plan.market,
        state=plan.state,
        buy_limit_price=plan.buy_limit_price,
        buy_max_price=plan.buy_max_price,
        quantity=plan.quantity,
        mock_only=plan.mock_only,
        cutoff_at=batch.cutoff_at,
    )
    return {
        "success": True,
        "schema_version": "level-plans/v2",
        "market": "kr",
        "batch_id": 7001,
        "scoring_run_id": batch.params["scoring_run_id"],
        "cutoff_at": batch.cutoff_at.isoformat(),
        "session_date": batch.session_date.isoformat(),
        "plans": [
            {
                "plan_id": 71001,
                "batch_id": 7001,
                "plan_version": 1,
                "scoring_run_id": batch.params["scoring_run_id"],
                "symbol": plan.symbol,
                "state": plan.state,
                "reason_code": plan.reason_code,
                "session": fields.session,
                "venue": fields.venue,
                "account_type": fields.account_type,
                "side": fields.side,
                "rule_version": fields.rule_version,
                "horizon": fields.horizon,
                "trigger": {
                    "kind": fields.trigger_kind,
                    "params": fields.trigger_params,
                },
                "order_price": {
                    "method": fields.price_method,
                    "lower_bound": v2.plain(fields.price_lower),
                    "upper_bound": v2.plain(fields.price_upper),
                },
                "quantity": v2.plain(plan.quantity),
                "expiry": plan.valid_until.isoformat(),
                "invalidation_price": v2.plain(plan.invalidation_price),
                "mock_only": plan.mock_only,
                "data_cutoff": plan.data_cutoff.isoformat(),
            }
        ],
    }


@pytest.mark.asyncio
async def test_a_mock_row_replays_into_one_intent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import yaml

    from scripts import level_plan_intent_replay as replay_cli

    _patch(monkeypatch)
    batch = await producer.build_market(
        None,
        "kr",
        top_n=20,
        now=NOW,
        scoring_run=_held_run(),
        mock_account=_account({}),
    )
    response = _api_response(batch, "005930")
    row = response["plans"][0]
    assert (row["account_type"], row["venue"], row["session"]) == (
        "mock",
        "KRX",
        "krx_regular",
    )
    assert row["scoring_run_id"] == RUN_ID

    plans = tmp_path / "plans.yaml"
    plans.write_text(yaml.safe_dump(response))
    code = await asyncio.to_thread(
        replay_cli.main,
        [
            "--plans",
            str(plans),
            "--account-ref",
            MOCK_REF,
            "--now",
            NOW.isoformat(),
            "--expect-sends",
            "1",
        ],
    )
    assert code == 0  # exactly one order would reach the broker

    from app.services.execution_intent_gateway.level_plan_replay import (
        default_events,
        replay,
    )

    report = await replay(
        response, default_events(response), account_ref=MOCK_REF, now=NOW
    )
    assert report["intents"] == 1 and report["sends"] == {"place": 1}


# ---- review finding: a mock batch must not become the live "current" batch --------


def test_every_live_batch_reader_leaves_the_mock_batches_out() -> None:
    """The mock batch shares the live batch's market, so each live read excludes it."""
    from app.services.kr_symbol_funnel import reader as funnel
    from app.services.level_plans import outcomes, service

    predicate = "params ->> 'account' IS DISTINCT FROM 'kis_mock'"
    statements = {
        "service._BATCH": str(service._BATCH),
        "service._DERIVED": str(service._DERIVED),
        "service._AS_OF": str(service._AS_OF),
        "outcomes._COHORT": str(outcomes._COHORT),
        "funnel.plans": funnel.QUERIES["plans"],
        "funnel.plan_batches": funnel.QUERIES["plan_batches"],
    }
    for name, sql in statements.items():
        assert predicate in sql, name
    # the cohort's "newest batch" subquery is a second reader of the same table
    assert str(outcomes._COHORT).count(predicate) == 2
    assert mock_rules.live_batch_predicate("b") == f"b.{predicate}"


@pytest.mark.asyncio
async def test_failed_mock_read_keeps_buy_ranked_stored_thesis_watch(monkeypatch):
    from app.services.long_horizon_thesis import Thesis

    thesis = Thesis(
        id=7,
        account_ref=MOCK_REF,
        market="kr",
        symbol="005930",
        thesis="durable demand",
        non_price_invalidation="customer loss",
        non_price_invalidated=True,
        recorded_by="operator:tester",
        next_review_date=NOW.date(),
        created_at=NOW,
    )

    async def latest(*args, **scope):
        return [thesis]

    batch = await _build(
        monkeypatch,
        _unread("read_failed", "mock_holdings_read_failed"),
        latest_theses=latest,
    )
    (plan,) = batch.plans
    assert plan.state == "watch" and plan.v2.trigger_kind is None
    assert batch.params["held"]["rows"] == 1
    assert batch.params["held"]["skipped_symbols"] == []
