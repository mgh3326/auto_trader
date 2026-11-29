from __future__ import annotations

from pathlib import Path
from runpy import run_path


def test_tradingview_migration_is_additive_and_grants_select_insert_only() -> None:
    path = Path("alembic/versions/20261129_hk7406_tradingview_alerts.py")
    source = path.read_text()
    assert 'revision: str = "20261129_hk7406_tv_alerts"' in source
    assert 'schema="research"' in source
    assert (
        'UniqueConstraint("signal_id", name="uq_tradingview_alerts_signal_id")'
        in source
    )
    assert "GRANT SELECT, INSERT ON research.tradingview_alerts TO at_app" in source
    assert '"tradingview_alert_duplicates"' in source
    assert (
        "GRANT SELECT, INSERT ON research.tradingview_alert_duplicates TO at_app"
        in source
    )
    assert (
        "GRANT USAGE, SELECT ON SEQUENCE research.tradingview_alerts_id_seq TO at_app"
        in source
    )
    assert "IF EXISTS (SELECT 1 FROM research.tradingview_alerts LIMIT 1)" in source
    assert "research.tradingview_alert_duplicates LIMIT 1" in source
    assert "IN ACCESS EXCLUSIVE MODE" in source
    assert "op.drop_table" in source
    guard_ddl = run_path(str(path))["GUARD_DDL"]
    assert any(
        statement.startswith(
            "CREATE OR REPLACE FUNCTION public.tradingview_alerts_reject_mutation()"
        )
        for statement in guard_ddl
    )
    assert "BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW" in source
    assert "BEFORE TRUNCATE ON {table} FOR EACH STATEMENT" in source
    assert "for statement in GUARD_DDL:" in source
    assert "DROP FUNCTION public.{_GUARD_FUNCTION}()" in source
    for table in ("tradingview_alerts", "tradingview_alert_duplicates"):
        qualified = f"research.{table}"
        assert any(
            f"BEFORE UPDATE OR DELETE ON {qualified}" in statement
            for statement in guard_ddl
        )
        assert any(
            f"BEFORE TRUNCATE ON {qualified}" in statement for statement in guard_ddl
        )


def test_alert_model_declares_the_migration_contract_index() -> None:
    from app.models.tradingview_alert import TradingViewAlert

    indexes = {index.name for index in TradingViewAlert.__table__.indexes}
    assert "ix_tradingview_alerts_contract_bar_close" in indexes


def test_alert_model_has_no_token_column() -> None:
    source = Path("app/models/tradingview_alert.py").read_text()
    assert "token:" not in source
    assert "signal_id" in source
    assert "received_at" in source


def test_ingest_and_comparison_modules_have_no_order_or_fill_surface() -> None:
    files = (
        Path("app/routers/tradingview_alerts.py"),
        Path("app/services/tradingview_alerts.py"),
        Path("app/services/brokers/binance/trend/tradingview_comparison.py"),
        Path("scripts/compare_tradingview_signals.py"),
    )
    for path in files:
        source = path.read_text().lower()
        assert "trend.executor" not in source
        assert "execution_ledger" not in source
        assert "app.services.brokers.binance.trend.executor" not in source
