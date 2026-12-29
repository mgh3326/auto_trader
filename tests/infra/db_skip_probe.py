"""Child-process probe for the DB-skip contract.

The default run never collects this file (``python_files`` only matches
``test_*.py`` and ``*_test.py``). ``tests/infra/test_run_owned_database.py``
runs it explicitly as a child pytest process with
``AUTO_TRADER_TEST_DATABASE_URL`` and ``CI`` set or removed, one row of the
skip table at a time. The file holds one unit test and one DB test so each
child proves what happens to each kind of item.

When ``AUTO_TRADER_DB_PROBE_FORBID_CONNECT=1``, ``asyncpg.connect`` is replaced
at import time by a function that fails the run. A DB test that is skipped
never reaches it, so the child's exit code proves that no connection was
attempted.
"""

from __future__ import annotations

import os

import asyncpg
import pytest

FORBID_CONNECT_ENV = "AUTO_TRADER_DB_PROBE_FORBID_CONNECT"

if os.environ.get(FORBID_CONNECT_ENV) == "1":

    async def _forbidden_connect(*args: object, **kwargs: object) -> None:
        raise RuntimeError("probe: asyncpg.connect was attempted")

    asyncpg.connect = _forbidden_connect


def test_unit_probe_runs() -> None:
    assert True


@pytest.mark.integration
@pytest.mark.asyncio
async def test_db_probe(db_session) -> None:
    assert db_session is not None
