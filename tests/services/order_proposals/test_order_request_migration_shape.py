"""Migration shape of the order request tables (hk 8471), offline.

The tables are append-only and granted conditionally; the account and outcome
CHECKs are evaluated by SQLite against the code's closed vocabularies. The
PostgreSQL round trip is ``test_order_request_db.py`` (CI).
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.script import ScriptDirectory

from app.services.order_requests.vocabulary import ACCOUNTS

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
REVISION = "20261205_hk8471_order_requests"
MIGRATION = ROOT / f"alembic/versions/{REVISION}.py"


class _Recorder:
    def __init__(self) -> None:
        self.tables: dict[str, tuple[Any, ...]] = {}
        self.statements: list[str] = []

    def create_table(self, name: str, *args: Any, **kwargs: Any) -> None:
        assert kwargs["schema"] == "review"
        self.tables[name] = args

    def create_index(self, *args: Any, **kwargs: Any) -> None:
        pass

    def execute(self, statement: Any) -> None:
        self.statements.append(str(statement))


def _upgrade() -> _Recorder:
    spec = importlib.util.spec_from_file_location("hk8471_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    recorder = _Recorder()
    module.op = recorder
    module.upgrade()
    return recorder


def _check(recorder: _Recorder, table: str, name: str) -> str:
    (check,) = [
        item
        for item in recorder.tables[table]
        if isinstance(item, sa.CheckConstraint) and item.name == name
    ]
    return str(check.sqltext)


def _accepts(check: str, row: dict[str, Any]) -> bool:
    db = sqlite3.connect(":memory:")
    db.execute(f"CREATE TABLE t ({', '.join(row)}, CHECK ({check}))")
    try:
        db.execute(
            f"INSERT INTO t VALUES ({', '.join('?' for _ in row)})", list(row.values())
        )
    except sqlite3.IntegrityError:
        return False
    return True


def test_the_revision_follows_the_board_channel_and_one_head_remains() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    assert (
        directory.get_revision(REVISION).down_revision
        == "20261205_hk8469_board_channel"
    )
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {r.revision for r in directory.iterate_revisions(heads[0], None)}


def test_the_tables_are_append_only_and_granted_conditionally() -> None:
    recorder = _upgrade()
    assert set(recorder.tables) == {"order_requests", "order_request_results"}
    joined = "\n".join(recorder.statements)
    for table in recorder.tables:
        assert f"BEFORE UPDATE OR DELETE OR TRUNCATE ON review.{table}\n" in joined
        assert f"GRANT SELECT, INSERT ON review.{table} TO at_app" in joined
    assert "IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app')" in joined
    assert "GRANT UPDATE" not in joined and "GRANT DELETE" not in joined


def _request(account: str, account_type: str) -> dict[str, Any]:
    live = account_type == "live"
    return {
        "account_type": account_type,
        "account": account,
        "proposal_id": "p" if live else None,
        "mock_ref": None if live else "orq-x",
    }


def test_the_account_check_is_the_account_vocabulary() -> None:
    check = _check(_upgrade(), "order_requests", "ck_order_requests_account")
    for account, spec in ACCOUNTS.items():
        assert _accepts(check, _request(account, spec.account_type))
        other = "mock" if spec.account_type == "live" else "live"
        assert not _accepts(check, _request(account, other))
    assert not _accepts(check, _request("binance_demo", "mock"))
    # Never both a proposal and a mock reference, never neither.
    assert not _accepts(check, {**_request("kis_live", "live"), "mock_ref": "orq-x"})
    assert not _accepts(check, {**_request("kis_mock", "mock"), "mock_ref": None})


@pytest.mark.parametrize(
    ("kind", "outcome", "accepted"),
    [
        ("dispatch", "pending_operator_approval", True),
        ("dispatch", "not_published", True),
        ("dispatch", "unresolved", True),
        ("mock_send", "accepted", True),
        ("mock_send", "rejected", True),
        ("mock_send", "uncertain", True),
        ("dispatch", "accepted", False),
        ("mock_send", "pending_operator_approval", False),
        ("made_up", "accepted", False),
    ],
)
def test_the_result_outcomes(kind, outcome, accepted) -> None:
    check = _check(
        _upgrade(), "order_request_results", "ck_order_request_results_outcome"
    )
    assert _accepts(check, {"kind": kind, "outcome": outcome}) is accepted
