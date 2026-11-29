import asyncio
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.services.brokers.dbsec import market_data as md
from scripts import collect_dbsec_mini_futures as cli

SYMBOL = "ZZ000001"


def test_downgrade_offline_sql_guards_tables_before_drop():
    from io import StringIO

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    spec = spec_from_file_location(
        "dbsec_migration", "alembic/versions/20261129_hk7326_dbsec_marketdata.py"
    )
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with patch.object(migration, "op", Operations(context)):
        migration.downgrade()
    sql = output.getvalue()
    first_drop = sql.index("DROP TABLE")
    assert sql.index("ACCESS EXCLUSIVE MODE") < sql.index("DO $$") < first_drop
    for table in (migration._DAY, migration._NIGHT):
        assert f"research.{table}" in sql[: sql.index("ACCESS EXCLUSIVE MODE")]
        assert sql.index(f"IF EXISTS (SELECT 1 FROM research.{table})") < first_drop
    assert "RAISE EXCEPTION" in sql[:first_drop]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cache_only", "gatewayd"])
async def test_non_owner_gets_cache_only(mode):
    client = md.DBSECClient(md.DBSECConfig("true", "key", "secret", issuance_mode=mode))
    client._tokens = AsyncMock()
    client._tokens.get_token.side_effect = [None, "cached"]
    with pytest.raises(md.DBSECError, match="cache miss"):
        await client._get_token()
    assert await client._get_token() == "cached"
    client._tokens.refresh_token_with_lock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["self", "cache_only"])
async def test_rest_token_rejection(mode):
    transport = httpx.MockTransport(
        lambda _: httpx.Response(400, json={"rsp_cd": "IGW00123"})
    )
    client = md.DBSECClient(
        md.DBSECConfig("true", "key", "secret", issuance_mode=mode), transport=transport
    )
    tokens = AsyncMock()
    client._tokens = tokens
    with patch.object(
        client, "_get_token", new_callable=AsyncMock, return_value="rejected"
    ) as token:
        with pytest.raises(md.DBSECError, match="cached token rejected"):
            await client.day_quote(SYMBOL)
    token.assert_awaited_once()
    if mode == "self":
        tokens.clear_token.assert_awaited_once_with(failed_token="rejected")
    else:
        tokens.clear_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_night_receives_and_drains_while_writer_stalls():
    first_write = asyncio.Event()
    all_received = asyncio.Event()
    written = []

    async def observations():
        yield 1
        await first_write.wait()
        yield 2
        yield 3
        all_received.set()
        await asyncio.Future()

    async def write(observation):
        if observation == 1:
            first_write.set()
            await all_received.wait()
            await asyncio.sleep(0.04)
        written.append(observation)

    async with asyncio.timeout(1):
        assert await cli._capture_night(observations(), 0.03, write) == 3
    assert written == [1, 2, 3]


@pytest.mark.asyncio
async def test_early_night_eof_reports_incomplete_after_draining():
    async def observations():
        yield 1

    write = AsyncMock()
    with pytest.raises(md.DBSECError, match="closed before"):
        await cli._capture_night(observations(), 10, write)
    write.assert_awaited_once_with(1)


@pytest.mark.asyncio
async def test_night_rejects_late_buffered_frame():
    import time

    async def observations():
        yield 1
        # Simulate processing buffered frames without suspending the event loop.
        time.sleep(0.04)
        yield 2
        await asyncio.Future()

    write = AsyncMock()
    assert await cli._capture_night(observations(), 0.02, write) == 1
    write.assert_awaited_once_with(1)


@pytest.mark.asyncio
async def test_night_ready_writer_can_drain_a_burst(monkeypatch):
    monkeypatch.setattr(cli, "_NIGHT_BUFFER_CAPACITY", 2)

    async def observations():
        for item in range(4):
            yield item
        await asyncio.Future()

    write = AsyncMock()
    assert await cli._capture_night(observations(), 0.05, write) == 4


@pytest.mark.asyncio
async def test_night_writer_overflow_reports_gap(monkeypatch):
    monkeypatch.setattr(cli, "_NIGHT_BUFFER_CAPACITY", 2)

    async def observations():
        for item in range(4):
            yield item

    async def stalled_write(_):
        await asyncio.sleep(0.01)

    write = AsyncMock(side_effect=stalled_write)
    with pytest.raises(md.DBSECError, match="buffer overflow"):
        await cli._capture_night(observations(), 10, write)
    assert [call.args for call in write.await_args_list] == [(0,), (1,), (2,)]


def test_dagu_pi_copy_invokes_deployed_app():
    from yaml import safe_load

    path = Path("deploy/dagu/at-dbsec-mini-futures/at-dbsec-mini-futures.yaml")
    dag = safe_load(path.read_text())
    assert "schedule" not in dag
    assert dag["worker_selector"] == {"host": "pi"}
    run = dag["steps"][0]["run"]
    assert "docker run --rm --init --network host --workdir /app" in run
    assert "--env-file /root/at-secrets/.env.api" in run
    assert "$(cat /root/at-run/deployed-digest)" in run
    assert "collect_dbsec_mini_futures.main_from_dagu" in run
    for name in ("SESSION", "SYMBOL", "DURATION", "COMMIT"):
        assert f"--env DBSEC_CAPTURE_{name}" in run
        assert f"${{DBSEC_CAPTURE_{name}}}" not in run
        assert f"${{{name}}}" not in run


def test_dagu_environment_is_parsed_as_literal_cli_data(monkeypatch):
    monkeypatch.setenv("DBSEC_CAPTURE_SESSION", "night")
    monkeypatch.setenv("DBSEC_CAPTURE_SYMBOL", "literal $ and space")
    monkeypatch.setenv("DBSEC_CAPTURE_DURATION", "15")
    monkeypatch.setenv("DBSEC_CAPTURE_COMMIT", "true")
    with patch.object(cli, "main", return_value=7) as main:
        assert cli.main_from_dagu() == 7
    main.assert_called_once_with(
        [
            "--session",
            "night",
            "--symbol",
            "literal $ and space",
            "--seconds",
            "15",
            "--commit",
        ]
    )
