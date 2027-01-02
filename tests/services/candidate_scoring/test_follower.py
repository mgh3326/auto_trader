"""Database-free acceptance checks for the long-running scoring follower."""

import asyncio
import traceback
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from asyncpg import exceptions as asyncpg_errors
from sqlalchemy import exc as sa_errors
from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg

from app.services.candidate_scoring import attempts
from app.services.candidate_scoring.changes import detect_changes
from app.services.candidate_scoring.policy import load_policy
from scripts import candidate_scoring_follower as follower

BASE_ID = "11111111-1111-1111-1111-111111111111"
RUN_ID = UUID("22222222-2222-2222-2222-222222222222")
START = datetime(2026, 11, 30, 14, 30, tzinfo=UTC)


@asynccontextmanager
async def _savepoint():
    yield


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("market", "minutes", "plan_markets"),
    [
        ("kr", 5, "kr,kr_nxt"),
        ("us", 5, "us"),
        ("upbit", 15, "upbit"),
        ("binance", 15, None),
    ],
)
async def test_debounce_coalesces_changes_against_latest_run(
    monkeypatch, caplog, market, minutes, plan_markets
):
    now = START if market != "kr" else START.replace(hour=1)
    base = {"run_id": BASE_ID, "cutoff_at": now.isoformat()}
    received = [now + timedelta(minutes=1), now + timedelta(minutes=3)]

    async def detect(_db, _market, run, cutoff):
        hits = [
            t
            for t in received
            if datetime.fromisoformat(run["cutoff_at"]) <= t < cutoff
        ]
        if hits:
            return {
                "kind": "change",
                "symbols": len(hits),
                "base_run_id": run["run_id"],
            }
        return None

    def build(_db, _market, cutoff, _policy, trigger):
        assert trigger["symbols"] == 2
        base.update(run_id=str(RUN_ID), cutoff_at=cutoff.isoformat())
        return RUN_ID

    reader = AsyncMock(return_value=base)
    writer = AsyncMock(side_effect=build)
    monkeypatch.setattr(follower, "read_run", reader)
    monkeypatch.setattr(follower, "detect_changes", detect)
    monkeypatch.setattr(attempts, "build_run", writer)
    db = SimpleNamespace(
        commit=AsyncMock(), execute=AsyncMock(), begin_nested=_savepoint
    )
    redis = SimpleNamespace(xadd=AsyncMock())

    async def build_plans(args, **kwargs):
        db.commit.assert_awaited_once()
        redis.xadd.assert_awaited_once()
        assert args.from_scoring_run == str(RUN_ID)
        assert args.markets == plan_markets
        assert args.commit is True
        assert kwargs["require_scoring_run"] is True
        return 0, {}

    plans = AsyncMock(side_effect=build_plans)
    monkeypatch.setattr(follower.build_level_plans, "run", plans)
    caplog.set_level("INFO", logger=follower.__name__)
    policy = load_policy()
    stop = asyncio.Event()

    for offset in (1, 3, minutes - 1, minutes):
        await follower._tick(
            db, redis, market, policy, now + timedelta(minutes=offset), stop
        )
    writer.assert_awaited_once()
    db.commit.assert_awaited_once()
    redis.xadd.assert_awaited_once_with(
        f"scoring:runs:{market}",
        {
            "run_id": str(RUN_ID),
            "market": market,
            "cutoff_at": (now + timedelta(minutes=minutes)).isoformat(),
            "trigger_kind": "change",
        },
        maxlen=1000,
        approximate=True,
    )
    # An eligible poll after the commit has no changes since the new cutoff.
    await follower._tick(
        db, redis, market, policy, now + timedelta(minutes=2 * minutes), stop
    )
    assert writer.await_count == 1
    if plan_markets is None:
        plans.assert_not_awaited()
        assert f"run_id={RUN_ID} reason=plan_product_unsupported" in caplog.text
    else:
        plans.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [True, False])
async def test_plan_failure_keeps_published_run_and_retries_on_next_change(
    monkeypatch, caplog, raises
):
    initial = {"run_id": BASE_ID, "cutoff_at": START.isoformat()}
    second_id = UUID("33333333-3333-3333-3333-333333333333")
    db = SimpleNamespace(
        commit=AsyncMock(), execute=AsyncMock(), begin_nested=_savepoint
    )
    redis = SimpleNamespace(xadd=AsyncMock())
    results = iter([RUN_ID, second_id])
    base = initial.copy()

    async def build(_db, _market, cutoff, _policy, _trigger):
        run_id = next(results)
        base.update(run_id=str(run_id), cutoff_at=cutoff.isoformat())
        return run_id

    async def plans(args, **_kwargs):
        assert db.commit.await_count == redis.xadd.await_count
        if args.from_scoring_run == str(RUN_ID):
            if raises:
                raise RuntimeError("fixture")
            return 1, {
                "failures": {"us": "plan_computation_failed"},
                "not_stored_batches": {"us": "plan_computation_failure_majority"},
            }
        return 0, {}

    plan_builder = AsyncMock(side_effect=plans)
    monkeypatch.setattr(follower, "read_run", AsyncMock(return_value=base))
    monkeypatch.setattr(
        follower, "detect_changes", AsyncMock(return_value={"kind": "change"})
    )
    monkeypatch.setattr(attempts, "build_run", build)
    monkeypatch.setattr(follower.build_level_plans, "run", plan_builder)

    for offset in (5, 10):
        await follower._tick(
            db,
            redis,
            "us",
            load_policy(),
            START + timedelta(minutes=offset),
            asyncio.Event(),
        )

    assert [call.args[0].from_scoring_run for call in plan_builder.await_args_list] == [
        str(RUN_ID),
        str(second_id),
    ]
    assert db.commit.await_count == 2
    assert [call.args[1]["run_id"] for call in redis.xadd.await_args_list] == [
        str(RUN_ID),
        str(second_id),
    ]
    assert f"level plans failed run_id={RUN_ID}" in caplog.text
    assert (
        "RuntimeError" if raises else "plan_computation_failure_majority"
    ) in caplog.text


@pytest.mark.parametrize(
    ("market", "zone", "day", "hour", "minute", "active"),
    [
        ("kr", "Asia/Seoul", 30, 8, 0, True),
        ("kr", "Asia/Seoul", 30, 8, 50, False),
        ("kr", "Asia/Seoul", 30, 15, 35, False),
        ("kr", "Asia/Seoul", 30, 15, 40, True),
        ("kr", "Asia/Seoul", 30, 20, 0, False),
        ("kr", "Asia/Seoul", 29, 10, 0, False),
        ("us", "America/New_York", 30, 4, 0, True),
        ("us", "America/New_York", 30, 17, 0, True),
        ("us", "America/New_York", 30, 20, 0, False),
        ("us", "America/New_York", 26, 10, 0, False),
    ],
)
def test_equity_session_windows(market, zone, day, hour, minute, active):
    instant = datetime(2026, 11, day, hour, minute, tzinfo=ZoneInfo(zone))
    assert follower._in_session(market, instant) is active


@pytest.mark.asyncio
async def test_outside_session_does_not_read_or_build(monkeypatch):
    read = AsyncMock()
    monkeypatch.setattr(follower, "read_run", read)
    await follower._tick(
        None, None, "us", load_policy(), START.replace(hour=4), asyncio.Event()
    )
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_redis_failure_preserves_committed_run_and_next_tick(monkeypatch, caplog):
    base = {"run_id": BASE_ID, "cutoff_at": START.isoformat()}
    pending = {}
    stored = {}
    stop = asyncio.Event()

    async def commit():
        stored.update(pending)

    async def build(_db, _market, cutoff, _policy, _trigger):
        pending.update(run_id=str(RUN_ID), cutoff_at=cutoff.isoformat())
        return RUN_ID

    async def xadd(*args, **kwargs):
        assert stored["run_id"] == str(RUN_ID)
        raise ConnectionError("fixture")

    redis = SimpleNamespace(xadd=AsyncMock(side_effect=xadd))
    db = SimpleNamespace(commit=commit, execute=AsyncMock(), begin_nested=_savepoint)
    read = AsyncMock(side_effect=lambda *_, **__: stored or base)
    detect = AsyncMock(side_effect=[{"kind": "change"}, None])
    writer = AsyncMock(side_effect=build)
    monkeypatch.setattr(follower, "read_run", read)
    monkeypatch.setattr(follower, "detect_changes", detect)
    monkeypatch.setattr(attempts, "build_run", writer)
    monkeypatch.setattr(
        follower.build_level_plans, "run", AsyncMock(return_value=(0, {}))
    )

    for offset in (5, 10):
        await follower._tick(
            db, redis, "us", load_policy(), START + timedelta(minutes=offset), stop
        )

    assert stored["run_id"] == str(RUN_ID)
    assert detect.await_count == 2
    assert detect.await_args.args[2] == stored
    assert "candidate scoring publish failed" in caplog.text
    writer.assert_awaited_once()
    redis.xadd.assert_awaited_once()


@pytest.mark.asyncio
async def test_second_instance_exits_on_held_lock(monkeypatch):
    connection = SimpleNamespace(
        scalar=AsyncMock(return_value=False), commit=AsyncMock()
    )
    engine = MagicMock()
    engine.connect.return_value.__aenter__.return_value = connection
    tick = AsyncMock()
    monkeypatch.setattr(follower, "_tick", tick)

    assert (
        await follower.follow(
            engine, None, ["kr"], load_policy(), asyncio.Event(), "same-host"
        )
        == 75
    )

    lock_query, params = connection.scalar.await_args.args
    assert "pg_try_advisory_lock" in str(lock_query)
    assert params == {"key": "candidate-scoring-follower:same-host"}
    connection.commit.assert_not_awaited()
    tick.assert_not_awaited()
    engine.connect.return_value.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
async def test_crypto_changes_map_base_asset_to_tracked_venue_symbol(monkeypatch):
    from app.services.candidate_scoring import inputs

    monkeypatch.setattr(inputs, "read_watchlist", AsyncMock(return_value=[]))

    def execute(statement, params):
        if str(statement).lstrip().startswith("SELECT venue_symbol, base_asset"):
            return [("KRW-BTC", "BTC")]
        rows = []
        if "symbol_news_relevance" in str(statement):
            assert params["symbols"] == ["BTC", "KRW-BTC"]
            assert params["event_market"] == "crypto"
            rows = [{"symbol": "BTC", "new_receipt": True, "prior_digest": None}]
        return SimpleNamespace(mappings=lambda: rows)

    db = SimpleNamespace(execute=AsyncMock(side_effect=execute))
    base = {
        "run_id": BASE_ID,
        "cutoff_at": START.isoformat(),
        "buy": [{"symbol": "KRW-BTC"}],
    }
    assert await detect_changes(db, "upbit", base, START + timedelta(minutes=15)) == {
        "kind": "change",
        "base_run_id": BASE_ID,
        "sources": ["public.symbol_news_relevance"],
        "symbols": 1,
    }


@pytest.mark.asyncio
async def test_missing_optional_relations_are_skipped(monkeypatch):
    from app.services.candidate_scoring import inputs

    monkeypatch.setattr(
        inputs, "read_watchlist", AsyncMock(return_value=[{"symbol": "005930"}])
    )
    db = SimpleNamespace(
        scalar=AsyncMock(return_value=False),
        execute=AsyncMock(return_value=SimpleNamespace(mappings=list)),
    )
    assert (
        await detect_changes(
            db,
            "kr",
            {"run_id": BASE_ID, "cutoff_at": START.isoformat()},
            START + timedelta(minutes=5),
        )
        is None
    )
    assert all(
        "toss_" not in str(call.args[0]) and "kr_rsi_5m" not in str(call.args[0])
        for call in db.execute.await_args_list
    )
    assert {call.args[1]["name"] for call in db.scalar.await_args_list} == {
        "public.kr_auction_minute_revisions",
        "public.toss_investor_ranking_snapshots",
        "public.toss_sector_ranking_snapshots",
    }


@pytest.mark.asyncio
async def test_schedule_cli_stores_trigger_and_publishes_after_commit(monkeypatch):
    from app.core import db as db_module
    from app.services.candidate_scoring import build, inputs
    from scripts import candidate_scoring

    async def append(*args, trigger, receipt_state):
        assert receipt_state == {
            "tracked": [],
            "sources": {},
            "last_received_at": None,
        }
        assert trigger == {"kind": "schedule"}
        return RUN_ID

    db = MagicMock(commit=AsyncMock(), execute=AsyncMock())
    db.__aenter__.return_value = db

    async def xadd(_name, fields, **_kwargs):
        db.commit.assert_awaited_once()
        assert fields["trigger_kind"] == "schedule"

    redis = MagicMock(xadd=AsyncMock(side_effect=xadd))
    redis.__aenter__.return_value = redis
    monkeypatch.setattr(db_module, "AsyncSessionLocal", lambda: db)
    monkeypatch.setattr(inputs, "load_candidates", AsyncMock(return_value=({}, {}, {})))
    monkeypatch.setattr(inputs, "read_watchlist", AsyncMock(return_value=[]))
    monkeypatch.setattr(build, "append_run", AsyncMock(side_effect=append))
    monkeypatch.setattr(candidate_scoring, "run_stream", lambda _url: redis)
    args = SimpleNamespace(
        action="build", market="us", cutoff=START, config=follower.DEFAULT_CONFIG
    )

    result = await candidate_scoring._run(args)

    assert result["run_id"] == str(RUN_ID)
    redis.xadd.assert_awaited_once()


@pytest.mark.asyncio
async def test_late_commit_is_detected_once_after_new_baseline(monkeypatch):
    from app.services.candidate_scoring import changes, inputs

    monkeypatch.setattr(inputs, "read_watchlist", AsyncMock(return_value=[]))
    source = "public.kr_candles_1m"
    receipt = START - timedelta(seconds=1)

    def execute(statement, params):
        rows = []
        if source in str(statement) and params["floor"] <= receipt < params["cutoff"]:
            rows = [
                {
                    "symbol": "005930",
                    "new_receipt": receipt >= params["since"],
                    "prior_digest": "fixture",
                }
            ]
        return SimpleNamespace(mappings=lambda: rows)

    def legacy_scalars(statement, params):
        # The reviewed head used the run cutoff as its only lower bound.
        rows = (
            ["005930"]
            if source in str(statement)
            and params["since"] <= receipt < params["cutoff"]
            else []
        )
        return SimpleNamespace(all=lambda: rows)

    db = SimpleNamespace(
        execute=AsyncMock(side_effect=execute),
        scalar=AsyncMock(return_value=False),
        scalars=AsyncMock(side_effect=legacy_scalars),
    )
    base = {
        "run_id": BASE_ID,
        "cutoff_at": START.isoformat(),
        "buy": [{"symbol": "005930"}],
        "_receipt_digests": {"tracked": ["005930"], "sources": {source: {}}},
    }
    new_cutoff = START + timedelta(minutes=5)
    trigger = await detect_changes(db, "kr", base, new_cutoff)
    assert trigger is not None
    assert trigger["sources"] == [source]
    base.update(cutoff_at=new_cutoff.isoformat())
    base["_receipt_digests"] = await changes.receipt_digests(
        db, "kr", {"005930"}, new_cutoff
    )
    assert (
        await detect_changes(db, "kr", base, new_cutoff + timedelta(minutes=5)) is None
    )


def _stored(*markets, run_id=RUN_ID):
    """A plan report whose ``markets`` committed a batch from ``run_id`` (hk 9129)."""
    return {
        "stored_batches": {m: 100 + i for i, m in enumerate(markets)},
        "from_scoring_run": {"runs": {m: str(run_id) for m in markets}},
    }


def _change_tick(monkeypatch, *, market="kr", plan_result=(0, _stored("kr", "kr_nxt"))):
    """One eligible change tick with the scoring and plan builds replaced."""
    now = START.replace(hour=1) if market == "kr" else START
    calls: list = []
    db = SimpleNamespace(
        commit=AsyncMock(), execute=AsyncMock(), begin_nested=_savepoint
    )
    redis = SimpleNamespace(xadd=AsyncMock())
    base = {"run_id": BASE_ID, "cutoff_at": now.isoformat()}

    async def plans(_args, **_kwargs):
        calls.append("plans")
        if isinstance(plan_result, Exception):
            raise plan_result
        return plan_result

    monkeypatch.setattr(follower, "read_run", AsyncMock(return_value=base))
    monkeypatch.setattr(
        follower, "detect_changes", AsyncMock(return_value={"kind": "change"})
    )
    monkeypatch.setattr(attempts, "build_run", AsyncMock(return_value=RUN_ID))
    monkeypatch.setattr(follower.build_level_plans, "run", plans)

    async def tick(offset=15):
        await follower._tick(
            db,
            redis,
            market,
            load_policy(),
            now + timedelta(minutes=offset),
            asyncio.Event(),
        )

    return tick, calls


def _drafts(monkeypatch, calls, *, enabled, error=None):
    from app.core.config import settings

    async def generate(_session_factory, markets, *, commit, **_pins):
        calls.append(("drafts", list(markets), commit))
        if error is not None:
            raise error
        return {"mode": "commit", "markets": {}, "failures": {}}

    monkeypatch.setattr(settings, "ORDER_DRAFTS_ENABLED", enabled)
    monkeypatch.setattr(follower.order_draft_generator, "generate", generate)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_drafts_follow_the_plan_build_only_when_the_gate_is_on(
    monkeypatch, enabled
):
    tick, calls = _change_tick(monkeypatch)
    _drafts(monkeypatch, calls, enabled=enabled)

    await tick()

    assert calls == (
        ["plans", ("drafts", ["kr", "kr_nxt"], True)] if enabled else ["plans"]
    )


@pytest.mark.asyncio
async def test_drafts_run_for_the_markets_that_stored_when_a_plan_market_failed(
    monkeypatch,
):
    tick, calls = _change_tick(
        monkeypatch, plan_result=(1, {"failures": {"kr_nxt": "x"}, **_stored("kr")})
    )
    _drafts(monkeypatch, calls, enabled=True)

    await tick()

    # hk 9129: the failed market makes no drafts.
    assert calls == ["plans", ("drafts", ["kr"], True)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("market", "plan_result", "expected"),
    [
        ("kr", RuntimeError("fixture"), ["plans"]),  # nothing was built
        ("binance", (0, {}), []),  # no plan market at all
    ],
)
async def test_no_plan_build_means_no_drafts(
    monkeypatch, market, plan_result, expected
):
    tick, calls = _change_tick(monkeypatch, market=market, plan_result=plan_result)
    _drafts(monkeypatch, calls, enabled=True)

    await tick()

    assert calls == expected


@pytest.mark.asyncio
async def test_a_draft_failure_is_logged_and_the_follower_keeps_ticking(
    monkeypatch, caplog
):
    tick, calls = _change_tick(monkeypatch)
    _drafts(monkeypatch, calls, enabled=True, error=RuntimeError("fixture"))

    await tick()
    await tick(30)

    assert [call for call in calls if call == "plans"] == ["plans", "plans"]
    assert len([call for call in calls if call != "plans"]) == 2
    assert f"order drafts failed run_id={RUN_ID} error=RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_draft_refusals_and_market_failures_are_logged(monkeypatch, caplog):
    from app.core.config import settings

    async def generate(_session_factory, _markets, *, commit, **_pins):
        return {
            "mode": "commit",
            "markets": {
                "kr": {
                    "saves": [{"symbol": "005930"}],
                    "withdrawals": [],
                    "refused": [{"symbol": "000660", "error": "valid_until_past"}],
                    "kept_holdings_unread": 2,
                    "kept_unproven_batch": 3,
                }
            },
            "failures": {"kr_nxt": "OperationalError"},
        }

    tick, _calls = _change_tick(monkeypatch)
    monkeypatch.setattr(settings, "ORDER_DRAFTS_ENABLED", True)
    monkeypatch.setattr(follower.order_draft_generator, "generate", generate)
    caplog.set_level("INFO", logger=follower.__name__)

    await tick()

    assert "market=kr saved=1 withdrawn=0" in caplog.text
    assert "kept_holdings_unread=2 kept_unproven_batch=3" in caplog.text
    assert "('000660', 'valid_until_past')" in caplog.text
    assert "'kr_nxt': 'OperationalError'" in caplog.text


@pytest.mark.asyncio
async def test_drafts_are_pinned_to_the_committed_batch_and_the_actual_run(
    monkeypatch,
):
    """hk 9129: generate gets the committed batch ids and the run; a market whose
    batch came from another run, or that stored nothing, makes no drafts."""
    from app.core.config import settings

    seen: list = []

    async def generate(_sf, markets, *, commit, batches=None, runs=None):
        seen.append((list(markets), batches, runs))
        return {"mode": "commit", "markets": {}, "failures": {}}

    report = _stored("kr")
    report["stored_batches"]["kr_nxt"] = 999
    report["from_scoring_run"]["runs"]["kr_nxt"] = BASE_ID  # another run
    tick, _calls = _change_tick(monkeypatch, plan_result=(1, report))
    monkeypatch.setattr(settings, "ORDER_DRAFTS_ENABLED", True)
    monkeypatch.setattr(follower.order_draft_generator, "generate", generate)

    await tick()

    assert seen == [(["kr"], {"kr": 100}, {"kr": str(RUN_ID)})]


@pytest.mark.asyncio
async def test_no_stored_batch_means_no_drafts(monkeypatch):
    tick, calls = _change_tick(monkeypatch, plan_result=(1, {"failures": {"kr": "x"}}))
    _drafts(monkeypatch, calls, enabled=True)

    await tick()

    assert calls == ["plans"]


def _db_error(cause, *, kind=sa_errors.DBAPIError, invalidated=False):
    """The shape SQLAlchemy raises: wrapper -> dialect error -> asyncpg error."""
    orig = PGDialect_asyncpg.import_dbapi().Error(f"{type(cause)}: {cause}")
    orig.pgcode = orig.sqlstate = getattr(cause, "sqlstate", None)
    orig.__cause__ = cause
    error = kind(
        "SELECT secret_sql",
        {"token": "secret_parameter"},
        orig,
        connection_invalidated=invalidated,
    )
    error.__cause__ = orig
    return error


def _production_error():
    return _db_error(
        asyncpg_errors.ConnectionDoesNotExistError(
            "connection was closed in the middle of operation"
        )
    )


class _Connection:
    def __init__(self, outcome):
        self.outcome = outcome  # lock result, or the exception connect raises
        self.invalidated = False
        self.backend_closed = False
        self.lock_requests = 0

    async def __aenter__(self):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self

    async def __aexit__(self, *_):
        return False

    async def scalar(self, _query, _params):
        self.lock_requests += 1
        return self.outcome

    async def commit(self):
        pass

    async def get_raw_connection(self):
        backend = SimpleNamespace(is_closed=lambda: self.backend_closed)
        return SimpleNamespace(driver_connection=backend)


class _Engine:
    """One outcome per connect(); later connections win the lock."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.connections = []

    def connect(self):
        outcome = self.outcomes.pop(0) if self.outcomes else True
        self.connections.append(_Connection(outcome))
        return self.connections[-1]

    async def dispose(self):
        pass


class _Session:
    def __init__(self, bind):
        self.bind = bind

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class _Time:
    """A monotonic clock that only the fake wait (or a test) advances."""

    def __init__(self):
        self.now = 1000.0
        self.waits = []

    def __call__(self):
        return self.now

    async def wait(self, _stop, seconds):
        self.waits.append(seconds)
        self.now += seconds


def _fake_ticks(monkeypatch, *steps):
    """Each step is one tick: raise it, call it, or pass. Then stop."""
    remaining = list(steps)
    ticked = []

    async def tick(db, _redis, _market, _policy, _cutoff, stop):
        ticked.append(db.bind)
        if not remaining:
            stop.set()
            return
        step = remaining.pop(0)
        if isinstance(step, BaseException):
            raise step
        if step is not None:
            step(db)

    monkeypatch.setattr(follower, "_tick", tick)
    monkeypatch.setattr(follower, "AsyncSession", _Session)
    monkeypatch.setattr(follower, "_POLL_SECONDS", 0)
    return ticked


async def _reconnecting(engine, clock, stop=None, **overrides):
    return await follower.follow_reconnecting(
        engine,
        None,
        ["upbit"],
        None,
        stop or asyncio.Event(),
        "host",
        **{"monotonic": clock, "wait": clock.wait} | overrides,
    )


@pytest.mark.asyncio
async def test_run_reconnects_after_the_production_disconnect(monkeypatch):
    engine = _Engine()
    ticked = _fake_ticks(monkeypatch, _production_error())

    @asynccontextmanager
    async def stream(_url):
        yield None

    monkeypatch.setattr(
        asyncio.get_running_loop(), "add_signal_handler", lambda *_: None
    )
    monkeypatch.setattr(follower, "create_async_engine", lambda *_, **__: engine)
    monkeypatch.setattr(follower, "run_stream", stream)
    monkeypatch.setattr(follower, "_host_id", lambda: "host")
    monkeypatch.setattr(follower, "_BACKOFF_SECONDS", (0,), raising=False)

    assert await follower._run(("upbit",), follower.DEFAULT_CONFIG) == 0

    first, second = engine.connections
    assert (first.lock_requests, second.lock_requests) == (1, 1)
    # One failed tick, then a finished pass on the second connection.
    assert ticked == [first, second]


def _invalidate(db):
    db.bind.invalidated = True


def _swallow_and_reconnect(db):
    # The tick returns, and `invalidated` is false again on a new backend.
    db.bind.backend_closed = True


def _fail_after_a_swallowed_loss(db):
    db.bind.backend_closed = True
    raise sa_errors.PendingRollbackError("fixture")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "loss",
    [
        pytest.param(_production_error(), id="wrapped-does-not-exist"),
        pytest.param(
            _db_error(RuntimeError("fixture"), invalidated=True), id="invalidated"
        ),
        pytest.param(
            asyncpg_errors.ConnectionDoesNotExistError("fixture"), id="bare-gone"
        ),
        pytest.param(
            _db_error(
                asyncpg_errors.InterfaceError("connection is closed"),
                kind=sa_errors.InterfaceError,
            ),
            id="wrapped-closed",
        ),
        pytest.param(
            asyncpg_errors.InterfaceError(
                "cannot perform operation: connection is closed"
            ),
            id="bare-closed",
        ),
        pytest.param(
            _db_error(asyncpg_errors.ConnectionFailureError("fixture")), id="08006"
        ),
        pytest.param(asyncpg_errors.PostgresConnectionError("fixture"), id="08000"),
        pytest.param(
            _db_error(asyncpg_errors.AdminShutdownError("fixture")), id="57P01"
        ),
        pytest.param(asyncpg_errors.CrashShutdownError("fixture"), id="57P02"),
        pytest.param(asyncpg_errors.CannotConnectNowError("fixture"), id="57P03"),
        pytest.param(_invalidate, id="lost-lock-connection"),
        pytest.param(_swallow_and_reconnect, id="lock-backend-closed"),
        pytest.param(_fail_after_a_swallowed_loss, id="error-after-swallowed-loss"),
    ],
)
async def test_each_kind_of_loss_is_retried(monkeypatch, loss):
    engine, clock = _Engine(), _Time()
    ticked = _fake_ticks(monkeypatch, loss)

    assert await _reconnecting(engine, clock) == 0

    assert clock.waits == [30]
    assert ticked == engine.connections
    assert len(engine.connections) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError("fixture"),
        TimeoutError(),
        OSError("fixture"),
        asyncpg_errors.CannotConnectNowError("fixture"),
    ],
)
async def test_a_failed_connect_is_retried(monkeypatch, error):
    engine, clock = _Engine(error), _Time()
    ticked = _fake_ticks(monkeypatch)

    assert await _reconnecting(engine, clock) == 0

    assert clock.waits == [30]
    assert ticked == engine.connections[1:]


def _programming_error_while_handling_a_loss():
    error = ValueError("fixture")
    error.__context__ = _production_error()
    return error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            _db_error(
                asyncpg_errors.UndefinedColumnError("fixture"),
                kind=sa_errors.ProgrammingError,
            ),
            id="programming",
        ),
        pytest.param(
            _db_error(asyncpg_errors.QueryCanceledError("fixture")), id="57014"
        ),
        pytest.param(
            _db_error(
                asyncpg_errors.NumericValueOutOfRangeError("fixture"),
                kind=sa_errors.DataError,
            ),
            id="data",
        ),
        pytest.param(
            asyncpg_errors.InterfaceError("another operation is in progress"),
            id="other-interface",
        ),
        pytest.param(OSError("fixture"), id="oserror-after-connect"),
        pytest.param(TimeoutError(), id="timeout-after-connect"),
        pytest.param(sa_errors.PendingRollbackError("fixture"), id="pending-rollback"),
        pytest.param(
            _programming_error_while_handling_a_loss(), id="context-is-not-cause"
        ),
    ],
)
async def test_other_errors_end_the_process(monkeypatch, error):
    engine, clock = _Engine(), _Time()
    _fake_ticks(monkeypatch, error)

    with pytest.raises(type(error)) as raised:
        await _reconnecting(engine, clock)

    assert raised.value is error
    assert clock.waits == []
    assert len(engine.connections) == 1


@pytest.mark.asyncio
async def test_waits_grow_to_five_minutes(monkeypatch):
    engine, clock = _Engine(), _Time()
    _fake_ticks(monkeypatch, *[_production_error() for _ in range(5)])

    assert await _reconnecting(engine, clock) == 0

    assert clock.waits == [30, 60, 120, 300, 300]


@pytest.mark.asyncio
async def test_a_whole_pass_resets_the_waits(monkeypatch):
    engine, clock = _Engine(), _Time()
    loss = _production_error()
    ticked = _fake_ticks(monkeypatch, loss, loss, None, loss)

    assert await _reconnecting(engine, clock) == 0

    assert clock.waits == [30, 60, 30]
    # The passing tick and the next loss share one connection.
    assert ticked[2] is ticked[3]


@pytest.mark.asyncio
async def test_a_partial_pass_does_not_reset_the_waits(monkeypatch):
    engine, clock = _Engine(), _Time()
    loss = _production_error()
    _fake_ticks(monkeypatch, loss, None, loss)

    assert (
        await follower.follow_reconnecting(
            engine,
            None,
            ["upbit", "binance"],
            None,
            asyncio.Event(),
            "host",
            monotonic=clock,
            wait=clock.wait,
        )
        == 0
    )

    assert clock.waits == [30, 60]


@pytest.mark.asyncio
async def test_stop_ends_a_real_wait_without_a_new_connection(monkeypatch):
    engine, clock, stop = _Engine(), _Time(), asyncio.Event()

    def lose(_db):
        # Runs after the loop has started to wait.
        asyncio.get_running_loop().call_soon(stop.set)
        raise _production_error()

    _fake_ticks(monkeypatch, lose)

    async with asyncio.timeout(5):  # the real wait is 30 s
        assert (
            await _reconnecting(engine, clock, stop, wait=follower._wait_for_stop) == 0
        )

    assert len(engine.connections) == 1


@pytest.mark.asyncio
async def test_lock_held_at_the_first_attempt_is_not_retried(monkeypatch):
    engine, clock = _Engine(False), _Time()
    ticked = _fake_ticks(monkeypatch)

    assert await _reconnecting(engine, clock) == 75

    assert clock.waits == []
    assert len(engine.connections) == 1
    assert ticked == []


@pytest.mark.asyncio
async def test_lock_held_after_a_loss_is_retried_and_never_ticks(monkeypatch, caplog):
    engine, clock = _Engine(True, False, True), _Time()
    ticked = _fake_ticks(monkeypatch, _production_error())
    caplog.set_level("INFO", logger=follower.__name__)

    assert await _reconnecting(engine, clock) == 0

    first, refused, third = engine.connections
    assert clock.waits == [30, 60]
    assert refused.lock_requests == 1
    assert ticked == [first, third]
    losses = [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and "disconnected" in r.getMessage()
    ]
    assert losses == [
        "candidate scoring follower disconnected error=DBAPIError attempt=1 "
        "wait_seconds=30",
        "candidate scoring follower disconnected error=LockNotWon attempt=2 "
        "wait_seconds=60",
    ]
    assert caplog.text.count("reconnected away_seconds=90") == 1
    assert "secret_" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("lock_stays_held", [False, True])
async def test_an_hour_without_a_whole_pass_fails_without_sql(
    monkeypatch, caplog, lock_stays_held
):
    clock = _Time()
    engine = _Engine(True, *[False] * 20) if lock_stays_held else _Engine()
    _fake_ticks(monkeypatch, *[_production_error() for _ in range(20)])
    started = clock.now

    with pytest.raises(follower.FollowerGaveUp) as raised:
        await _reconnecting(engine, clock)

    # The first failure past the hour gives up; the one before it still waits.
    assert clock.now - started >= 3600 > clock.now - started - clock.waits[-1]
    assert "gave up" in caplog.text
    assert caplog.records[-1].levelname == "ERROR"
    assert "secret_" not in caplog.text
    assert "secret_" not in "".join(traceback.format_exception(raised.value))


@pytest.mark.asyncio
async def test_the_hour_restarts_at_each_whole_pass(monkeypatch):
    engine, clock = _Engine(), _Time()
    loss = _production_error()

    def much_later(_db):
        clock.now += 3000

    _fake_ticks(monkeypatch, much_later, *[loss for _ in range(20)])
    passed = clock.now + 3000

    with pytest.raises(follower.FollowerGaveUp):
        await _reconnecting(engine, clock)

    assert clock.now - passed >= 3600
