"""hk 7464 — build_level_plans CLI: exit codes and the commit path."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.level_plans import producer, rules, scoring
from scripts import build_level_plans

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

NOW = datetime(2026, 11, 27, 0, 30, tzinfo=UTC)


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def begin(self) -> _Session:  # db.begin()
        return self


class _Factory(_Session):
    def __call__(self) -> _Session:
        return _Session()


def _batch(market: str = "kr") -> producer.MarketPlans:
    plan = rules.build_plan(
        rules.PlanRequest(
            market="kr",
            symbol="005930",
            bars=tuple(
                rules.Bar(
                    time=NOW - timedelta(days=40 - index),
                    open=Decimal("100") + Decimal(index) / Decimal("2"),
                    high=Decimal("100.6") + Decimal(index) / Decimal("2"),
                    low=Decimal("99.4") + Decimal(index) / Decimal("2"),
                    close=Decimal("100") + Decimal(index) / Decimal("2"),
                )
                for index in range(40)
            ),
            cutoff=NOW,
            observed_at=NOW,
            expires_at=datetime(2026, 12, 4, 14, 59, tzinfo=UTC),
        )
    )
    return producer.MarketPlans(
        market=market,
        observed_at=NOW,
        cutoff_at=NOW,
        session_date=date(2026, 11, 27),
        rules_version="level-plan-v1",
        params={"top_n": 20},
        watchlist_state="absent",
        warnings=(),
        plans=(plan,),
        inputs={"005930": {}},
    )


@pytest.mark.parametrize("value", ["kr,bogus", "bogus"])
async def test_unknown_market_refuses(value: str) -> None:
    with pytest.raises(ValueError):
        build_level_plans._markets(value)


async def test_invalid_top_n_is_a_refusal() -> None:
    args = build_level_plans.parse_args(["--top-n", "0", "--markets", "kr"])
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW
    )
    assert code == 2
    assert report["reason"] == "invalid_top_n"


async def test_dry_run_prints_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def build_market(db, market, **kwargs):
        return _batch(market)

    async def insert_batch(db, batch):
        raise AssertionError("dry run must not write")

    monkeypatch.setattr(producer, "build_market", build_market)
    monkeypatch.setattr("app.services.level_plans.store.insert_batch", insert_batch)
    args = build_level_plans.parse_args(["--markets", "kr"])
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW, top_n=20
    )
    assert code == 0
    assert report["status"] == "built"
    assert report["markets"]["kr"]["plans"][0]["symbol"] == "005930"
    assert "stored_batches" not in report


async def test_commit_stores_one_batch_per_market(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: dict[str, int] = {}

    async def build_market(db, market, **kwargs):
        return _batch(market)

    async def insert_batch(db, batch):
        stored[batch.market] = len(stored) + 1
        return stored[batch.market]

    monkeypatch.setattr(producer, "build_market", build_market)
    monkeypatch.setattr("app.services.level_plans.store.insert_batch", insert_batch)
    args = build_level_plans.parse_args(["--markets", "kr,upbit", "--commit"])
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW, top_n=20
    )
    assert code == 0
    assert report["status"] == "stored"
    assert set(report["stored_batches"]) == {"kr", "upbit"}


async def test_commit_preserves_binance_batch_on_inventory_failure(monkeypatch):
    current = {"binance": 41}

    async def build_market(db, market, **kwargs):
        batch = _batch(market)
        if market == "binance":
            return replace(batch, warnings=("binance_demo_positions_read_failed",))
        return batch

    async def insert_batch(db, batch):
        current[batch.market] = 42
        return 42

    monkeypatch.setattr(producer, "build_market", build_market)
    monkeypatch.setattr("app.services.level_plans.store.insert_batch", insert_batch)
    args = build_level_plans.parse_args(["--markets", "binance,upbit", "--commit"])
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW, top_n=20
    )
    assert current == {"binance": 41, "upbit": 42}
    assert code == 1
    assert report["not_stored_batches"] == {
        "binance": "binance_demo_positions_read_failed"
    }
    assert (
        "binance_demo_positions_read_failed" in report["markets"]["binance"]["warnings"]
    )


async def test_a_market_failure_still_builds_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def build_market(db, market, **kwargs):
        if market == "kr":
            raise RuntimeError("boom")
        return _batch(market)

    monkeypatch.setattr(producer, "build_market", build_market)
    args = build_level_plans.parse_args(["--markets", "kr,upbit"])
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW, top_n=20
    )
    assert code == 1
    assert report["failures"] == {"kr": "RuntimeError"}
    assert "upbit" in report["markets"]


def _batch_with_failures(failed_symbols: list[str], total: int = 3):
    batch = _batch()
    bars = tuple(
        rules.Bar(
            time=NOW - timedelta(days=40 - index),
            open=Decimal("100") + Decimal(index) / Decimal("2"),
            high=Decimal("100.6") + Decimal(index) / Decimal("2"),
            low=Decimal("99.4") + Decimal(index) / Decimal("2"),
            close=Decimal("100") + Decimal(index) / Decimal("2"),
        )
        for index in range(40)
    )
    plans = []
    for index in range(total):
        symbol = f"{index + 1:06d}"
        request = rules.PlanRequest(
            market="kr",
            symbol=symbol,
            bars=bars,
            cutoff=NOW,
            observed_at=NOW,
            expires_at=datetime(2026, 12, 4, 14, 59, tzinfo=UTC),
        )
        plans.append(
            rules.failed_plan(request)
            if symbol in failed_symbols
            else rules.build_plan(request)
        )
    params = dict(batch.params)
    params["plan_computation_failures"] = {
        "reason": "plan_computation_failed",
        "symbols": sorted(failed_symbols),
    }
    return replace(
        batch,
        params=params,
        warnings=("plan_computation_failed",),
        plans=tuple(plans),
    )


async def test_symbol_rule_failure_is_reported_and_partial_batch_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batch = _batch_with_failures(["000001"])
    stored: list[str] = []

    async def build_market(db, market, **kwargs):
        return batch

    async def insert_batch(db, value):
        stored.append(value.market)
        return 1

    monkeypatch.setattr(producer, "build_market", build_market)
    monkeypatch.setattr("app.services.level_plans.store.insert_batch", insert_batch)
    args = build_level_plans.parse_args(["--markets", "kr", "--commit"])
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW
    )

    assert code == 1
    assert report["failures"] == {"kr": "plan_computation_failed"}
    assert report["markets"]["kr"]["params"]["plan_computation_failures"] == {
        "reason": "plan_computation_failed",
        "symbols": ["000001"],
    }
    assert report["markets"]["kr"]["warnings"] == ["plan_computation_failed"]
    assert stored == ["kr"]


async def test_majority_rule_failures_do_not_replace_the_latest_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batch = _batch_with_failures(["000001", "000002"])
    inserted = False

    async def build_market(db, market, **kwargs):
        return batch

    async def insert_batch(db, value):
        nonlocal inserted
        inserted = True
        return 1

    monkeypatch.setattr(producer, "build_market", build_market)
    monkeypatch.setattr("app.services.level_plans.store.insert_batch", insert_batch)
    args = build_level_plans.parse_args(["--markets", "kr", "--commit"])
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW
    )

    assert code == 1
    assert not inserted
    assert report["not_stored_batches"] == {"kr": "plan_computation_failure_majority"}


# ---- hk 7906: --from-scoring-run ------------------------------------------

RUN_ID = "11111111-1111-4111-8111-111111111111"


async def test_invalid_run_id_is_a_refusal() -> None:
    args = build_level_plans.parse_args(
        ["--markets", "kr", "--from-scoring-run", "not-a-run"]
    )
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW
    )
    assert code == 2
    assert report["reason"] == "invalid_scoring_run_id"


async def test_binance_is_skipped_without_a_batch() -> None:
    async def insert_batch(db, batch):
        raise AssertionError("a skipped market must not store a batch")

    args = build_level_plans.parse_args(
        ["--markets", "binance", "--from-scoring-run", "latest"]
    )
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW
    )
    assert code == 0
    assert report["markets"] == {}
    assert report["from_scoring_run"]["skipped"] == {
        "binance": "plan_product_unsupported"
    }


async def test_latest_run_is_passed_to_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    async def resolve(db, market: str, selection: str, now: datetime):
        run = scoring.parse_run(
            {
                "id": RUN_ID,
                "market": market,
                "cutoff_at": NOW,
                "stored_at": NOW,
                "payload": {"buy": [], "sell": []},
            }
        )
        return scoring.Resolution(status="used", reason=None, run=run)

    async def build_market(db, market, **kwargs):
        seen[market] = kwargs.get("scoring_run")
        return _batch(market)

    monkeypatch.setattr(scoring, "resolve", resolve)
    monkeypatch.setattr(producer, "build_market", build_market)
    args = build_level_plans.parse_args(
        ["--markets", "kr,kr_nxt", "--from-scoring-run", "latest"]
    )
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW
    )
    assert code == 0
    assert set(seen) == {"kr", "kr_nxt"}
    assert all(run is not None and run.run_id == RUN_ID for run in seen.values())
    assert report["from_scoring_run"]["runs"] == {"kr": RUN_ID, "kr_nxt": RUN_ID}


async def test_no_recent_run_falls_back_to_the_screener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    async def resolve(db, market: str, selection: str, now: datetime):
        return scoring.Resolution("fallback", "no_recent_scoring_run", None)

    async def build_market(db, market, **kwargs):
        seen[market] = kwargs.get("scoring_run")
        return _batch(market)

    monkeypatch.setattr(scoring, "resolve", resolve)
    monkeypatch.setattr(producer, "build_market", build_market)
    args = build_level_plans.parse_args(
        ["--markets", "kr", "--from-scoring-run", "latest"]
    )
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW
    )
    assert code == 0
    assert seen == {"kr": None}
    assert "kr" in report["markets"]
    assert report["from_scoring_run"]["fallback"] == {"kr": "no_recent_scoring_run"}


async def test_required_run_does_not_store_fallback_plans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def resolve(db, market, selection, now):
        assert selection == RUN_ID
        return scoring.Resolution("fallback", "scoring_run_not_found", None)

    monkeypatch.setattr(scoring, "resolve", resolve)
    args = build_level_plans.parse_args(
        ["--markets", "kr", "--commit", "--from-scoring-run", RUN_ID]
    )
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW, require_scoring_run=True
    )
    assert code == 1
    assert report["failures"] == {"kr": "scoring_run_not_found"}
    assert report["markets"] == {}
    assert report["stored_batches"] == {}


async def test_long_term_theses_are_declared_per_symbol_and_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    async def build_market(db, market, **kwargs):
        seen[market] = kwargs.get("long_term_theses")
        return _batch(market)

    monkeypatch.setattr(producer, "build_market", build_market)
    args = build_level_plans.parse_args(
        [
            "--markets",
            "kr",
            "--long-term-thesis",
            "005930=intact",
            "--long-term-thesis",
            "000660=weakened",
        ]
    )
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW
    )
    assert code == 0
    assert seen["kr"] == {"005930": "intact", "000660": "weakened"}
    # the report names the side of every plan and carries the batch params
    assert report["markets"]["kr"]["plans"][0]["side"] == "buy"
    assert report["markets"]["kr"]["params"] == {"top_n": 20}


@pytest.mark.parametrize(
    "value", ["005930", "005930=great", "=intact", "005930=intact,000660=intact"]
)
async def test_a_malformed_thesis_declaration_is_a_refusal(value: str) -> None:
    args = build_level_plans.parse_args(
        ["--markets", "kr", "--long-term-thesis", value]
    )
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW
    )
    assert (code, report["reason"]) == (2, "invalid_long_term_thesis")


async def test_a_symbol_declared_twice_is_a_refusal() -> None:
    args = build_level_plans.parse_args(
        [
            "--markets",
            "kr",
            "--long-term-thesis",
            "005930=intact",
            "--long-term-thesis",
            "005930=weakened",
        ]
    )
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW
    )
    assert (code, report["reason"]) == (2, "invalid_long_term_thesis")


# ---- hk 9129: a scoring-based CLI build never falls back --------------------


async def test_cli_latest_older_than_six_hours_fails_and_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from app.core import db as db_module
    from app.services.level_plans import readers, store

    stored: list = []
    since: list = []

    async def scoring_run(db, *, market=None, run_id=None, since=None):
        # The only run is 7 hours old: the 6-hour bound finds nothing.
        seen_since.append(since)
        return None

    seen_since = since

    async def build_market(db, market, **kwargs):
        raise AssertionError("no unscored batch may be built")

    async def insert_batch(db, batch):
        stored.append(batch)
        return 1

    monkeypatch.setattr(readers, "scoring_run", scoring_run)
    monkeypatch.setattr(producer, "build_market", build_market)
    monkeypatch.setattr(store, "insert_batch", insert_batch)
    monkeypatch.setattr(db_module, "AsyncSessionLocal", _Factory())
    args = build_level_plans.parse_args(
        ["--markets", "kr,kr_nxt", "--commit", "--from-scoring-run", "latest"]
    )

    code = await build_level_plans._main(args)

    assert code == 1
    assert stored == []
    report = __import__("json").loads(capsys.readouterr().out)
    assert report["failures"] == {
        "kr": "no_recent_scoring_run",
        "kr_nxt": "no_recent_scoring_run",
    }
    assert report["stored_batches"] == {}
    assert since and all(s is not None for s in since)


async def test_an_explicit_run_id_must_resolve_to_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = "33333333-3333-3333-3333-333333333333"

    async def resolve(db, market, selection, now):
        run = scoring.parse_run(
            {
                "id": other,
                "market": market,
                "cutoff_at": NOW,
                "stored_at": NOW,
                "payload": {"buy": [], "sell": []},
            }
        )
        return scoring.Resolution(status="used", reason=None, run=run)

    monkeypatch.setattr(scoring, "resolve", resolve)
    args = build_level_plans.parse_args(
        ["--markets", "kr", "--commit", "--from-scoring-run", RUN_ID]
    )
    code, report = await build_level_plans.run(
        args, session_factory=_Factory(), now=NOW, require_scoring_run=True
    )
    assert code == 1
    assert report["failures"] == {"kr": "scoring_run_id_mismatch"}
    assert report["stored_batches"] == {}
