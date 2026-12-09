from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def migration(monkeypatch):
    path = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261209_hk8611_market_temperature.py"
    )
    spec = spec_from_file_location("market_temperature_migration", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "op", Mock())
    return module


def test_append_only_and_explicit_conditional_grants(migration):
    migration.upgrade()
    sql = "\n".join(call.args[0] for call in migration.op.execute.call_args_list)
    assert "PRIMARY KEY (session_date, definition_version)" in sql
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE" in sql
    assert "FOR EACH STATEMENT" in sql
    assert "ENABLE ALWAYS TRIGGER" in sql
    assert "RAISE EXCEPTION" in sql
    assert "WHERE rolname = 'at_app'" in sql
    assert "GRANT SELECT, INSERT ON research.kr_market_temperature TO at_app;" in sql
    assert "WHERE rolname = 'at_factortrail_reader'" in sql
    assert (
        "GRANT SELECT ON research.kr_market_temperature TO at_factortrail_reader;"
        in sql
    )


@pytest.mark.parametrize("has_rows", [True, False])
def test_downgrade_checks_under_lock(migration, has_rows):
    connection = migration.op.get_bind.return_value
    connection.exec_driver_sql.return_value.scalar_one.return_value = has_rows
    if has_rows:
        with pytest.raises(RuntimeError, match="contains records"):
            migration.downgrade()
        migration.op.execute.assert_not_called()
    else:
        migration.downgrade()
        assert migration.op.execute.call_args_list[0].args[0] == (
            "DROP TABLE research.kr_market_temperature"
        )
    assert [call.args[0] for call in connection.exec_driver_sql.call_args_list] == [
        "LOCK TABLE research.kr_market_temperature IN ACCESS EXCLUSIVE MODE",
        "SELECT EXISTS (SELECT FROM research.kr_market_temperature)",
    ]
