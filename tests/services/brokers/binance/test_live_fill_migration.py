from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import Mock

MIGRATION = Path("alembic/versions/20261214_hk8924_binance_fills.py")


def load_migration():
    spec = spec_from_file_location("live_fill_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_guards_and_grants(monkeypatch):
    migration = load_migration()
    op = Mock()
    monkeypatch.setattr(migration, "op", op)
    migration.upgrade()
    sql = "\n".join(call.args[0] for call in op.execute.call_args_list)
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE" in sql
    assert "ENABLE ALWAYS TRIGGER" in sql
    assert "UNIQUE (account_fingerprint, product, symbol, trade_id)" in sql
    assert "WHERE rolname = 'at_app'" in sql
    assert "GRANT SELECT, INSERT ON TABLE review.binance_live_fills TO at_app" in sql
    assert (
        "GRANT USAGE, SELECT ON SEQUENCE review.binance_live_fills_id_seq TO at_app"
        in sql
    )
    assert "WHERE rolname = 'at_factortrail_reader'" in sql
    assert (
        "AND EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'factortrail_board_login')"
        in sql
    )
    assert (
        "GRANT SELECT ON TABLE review.binance_live_fills TO at_factortrail_reader"
        in sql
    )
    assert "RAISE WARNING" in sql
    op.reset_mock()
    migration.downgrade()
    assert "ACCESS EXCLUSIVE" in op.execute.call_args_list[0].args[0]
    assert (
        "IF EXISTS (SELECT 1 FROM review.binance_live_fills)"
        in op.execute.call_args_list[1].args[0]
    )
