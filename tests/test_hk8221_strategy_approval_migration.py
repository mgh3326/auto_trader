"""hk 8221: offline shape of the approval table, function and role grants."""

import re

import pytest
from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

pytestmark = pytest.mark.unit

FUNCTION = "review.record_strategy_approval(text, text, text, text, text, text)"


def _render(monkeypatch) -> tuple[str, str]:
    module = (
        ScriptDirectory(str(ROOT / "alembic"))
        .get_revision("20261203_hk8221_approval")
        .module
    )
    upgrade = offline_sql(module)
    with monkeypatch.context() as patch:
        patch.setattr(module, "upgrade", module.downgrade)
        return upgrade, offline_sql(module)


def _grants(sql: str, role: str) -> list[str]:
    return [
        " ".join(g.split())
        for g in re.findall(rf"GRANT ((?:(?!GRANT|;).)+?) TO {role};", sql, re.DOTALL)
    ]


def test_at_app_can_reach_live_and_paused_only_through_the_function(monkeypatch):
    upgrade, _ = _render(monkeypatch)
    assert _grants(upgrade, "at_app") == [
        "SELECT ON TABLE public.strategy_stage_events",
        f"EXECUTE ON FUNCTION {FUNCTION}",
    ]
    assert "REVOKE ALL ON TABLE review.strategy_approvals FROM at_app;" in upgrade
    assert f"REVOKE ALL ON FUNCTION {FUNCTION} FROM PUBLIC" in upgrade
    # The function at_app already had now refuses both stages.
    assert "IF event.stage IN ('live', 'paused') THEN" in upgrade
    assert f"ALTER FUNCTION {FUNCTION} OWNER TO at_strategy_approver;" in upgrade


def test_approver_role_holds_no_more_than_the_two_transitions_need(monkeypatch):
    upgrade, _ = _render(monkeypatch)
    assert "CREATE ROLE at_strategy_approver NOLOGIN NOINHERIT" in upgrade
    assert _grants(upgrade, "at_strategy_approver") == [
        "USAGE ON SCHEMA public, review",
        "SELECT ON TABLE public.strategy_registry_current",
        "SELECT, INSERT ON TABLE public.strategy_stage_events, review.strategy_approvals",
        "CREATE ON SCHEMA review",
    ]
    assert "REVOKE CREATE ON SCHEMA review FROM at_strategy_approver;" in upgrade
    assert "EXCEPTION WHEN insufficient_privilege THEN" in upgrade


def test_approvals_are_append_only_and_downgrade_refuses_recorded_rows(monkeypatch):
    upgrade, downgrade = _render(monkeypatch)
    assert re.search(
        r"BEFORE UPDATE OR DELETE OR TRUNCATE ON review\.strategy_approvals", upgrade
    )
    assert "ENABLE ALWAYS TRIGGER reject_history_mutation" in upgrade
    guard = downgrade.index("refusing to drop recorded strategy approvals")
    assert "EXISTS (SELECT FROM review.strategy_approvals)" in downgrade[:guard]
    assert "stage = 'paused'" in downgrade[:guard]
    assert "DROP" not in downgrade[:guard]
    # Same order as the approval function, so the two cannot deadlock.
    assert re.search(
        r"LOCK TABLE review\.strategy_approvals, public\.strategy_stage_events",
        downgrade[:guard],
    )


def test_downgrade_restores_the_hk7454_function_bodies(monkeypatch):
    _, downgrade = _render(monkeypatch)
    original = offline_sql(
        ScriptDirectory(str(ROOT / "alembic"))
        .get_revision("20261130_hk7454_registry")
        .module
    )

    def body(sql: str, name: str) -> str:
        found = re.search(rf"FUNCTION public\.{name}\(.*?\$\$(.*?)\$\$", sql, re.DOTALL)
        assert found
        return " ".join(found.group(1).split())

    assert body(downgrade, "enforce_strategy_promotion") == body(
        original, "enforce_strategy_promotion"
    )
    restored = body(downgrade, "append_non_live_strategy_event")
    assert "IF event.stage IN ('live') THEN" in restored
    assert (
        restored.split("END IF;", 1)[1]
        == (body(original, "append_non_live_strategy_event").split("END IF;", 1)[1])
    )


def test_functions_search_the_callers_temp_schema_last(monkeypatch):
    # Without an explicit entry PostgreSQL resolves types in pg_temp first.
    for sql in _render(monkeypatch):
        paths = re.findall(r"SET search_path = (.+?) AS ", sql)
        assert paths and set(paths) == {"pg_catalog, pg_temp"}
