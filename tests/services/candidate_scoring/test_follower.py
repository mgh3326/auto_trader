"""Database-free acceptance checks for the long-running scoring follower."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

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
    ("market", "minutes"), [("kr", 5), ("us", 5), ("upbit", 15), ("binance", 15)]
)
async def test_debounce_coalesces_changes_against_latest_run(
    monkeypatch, market, minutes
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
        "research.kr_auction_minute_revisions",
        "research.kr_rsi_5m",
        "research.toss_investor_ranking_snapshots",
        "research.toss_sector_ranking_snapshots",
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
    source = "research.kr_candles_1m"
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
