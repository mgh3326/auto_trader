"""Evaluate the live-KIS v3 CHECKs without a database server."""

import importlib.util
import sqlite3
from pathlib import Path

import pytest

from app.models.execution_intent import (
    INTENT_ACCOUNT_BY_VERSION_SQL,
    INTENT_V3_WITH_LIVE_KIS_SQL,
)
from app.services.execution_intent_gateway.live_authority import LIVE_NOT_SENT_REASONS

VERSIONS = Path(__file__).resolve().parents[3] / "alembic/versions"
PATH = VERSIONS / "20261203_hk8219_kis_live_intent.py"
SPEC = importlib.util.spec_from_file_location("hk8219_for_test", PATH)
assert SPEC is not None and SPEC.loader is not None
MIGRATION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MIGRATION)
# hk 8354 added the Toss live branch on top of these checks: the model and the
# bootstrap carry that newest text, this module keeps hk 8219's own.
NEWEST = VERSIONS / "20261204_hk8354_toss_live_intent.py"
NEWEST_SPEC = importlib.util.spec_from_file_location("hk8354_for_test", NEWEST)
assert NEWEST_SPEC is not None and NEWEST_SPEC.loader is not None
TOSS = importlib.util.module_from_spec(NEWEST_SPEC)
NEWEST_SPEC.loader.exec_module(TOSS)

COLUMNS = (
    "schema_version",
    "account",
    "venue",
    "side",
    "max_quantity",
    "max_notional_krw",
    "limit_price_krw",
    "max_slippage_bps",
    "position_at_authorization",
    "min_position_after",
    "max_position_after",
    "mandate_id",
    "sleeve_id",
    "execution_mode",
    "strategy_code_sha",
    "decision_ref",
    "origin",
    "operator_exit_id",
    "max_quantity_decimal",
    "position_at_authorization_decimal",
    "min_position_after_decimal",
    "max_position_after_decimal",
    "plan_head_id",
    "plan_version",
    "plan_row_key",
    "plan_account_ref",
    "plan_venue",
    "plan_session",
    "plan_action",
    "invalidation_price_krw",
    "level_plan_id",
    "level_plan_batch_id",
    "scoring_run_id",
    "level_plan_side",
    "level_plan_leg",
    "level_plan_delivery",
)


def live_row(**changes):
    return {
        "schema_version": 3,
        "account": "kis_live",
        "venue": "krx",
        "side": "buy",
        "max_quantity": 10,
        "max_notional_krw": 1_000_000,
        "limit_price_krw": 100_000,
        "max_slippage_bps": 0,
        "position_at_authorization": 0,
        "min_position_after": 0,
        "max_position_after": 10,
        "plan_version": 1,
        "plan_account_ref": "acct_" + "a" * 32,
        "plan_venue": "KRX",
        "plan_session": "krx_regular",
        "invalidation_price_krw": 90_000,
        "level_plan_id": 1,
        "level_plan_batch_id": 1,
        "scoring_run_id": "run",
        "level_plan_side": "buy",
        **changes,
    }


def accepts(row):
    with sqlite3.connect(":memory:") as db:
        db.execute(
            f"CREATE TABLE intents ({', '.join(COLUMNS)}, "
            f"CHECK ({INTENT_ACCOUNT_BY_VERSION_SQL}), "
            f"CHECK ({INTENT_V3_WITH_LIVE_KIS_SQL}))"
        )
        try:
            db.execute(
                f"INSERT INTO intents VALUES ({', '.join('?' for _ in COLUMNS)})",
                [row.get(name) for name in COLUMNS],
            )
        except sqlite3.IntegrityError:
            return False
    return True


def test_model_and_migration_use_the_same_checks():
    assert INTENT_ACCOUNT_BY_VERSION_SQL == (
        TOSS.INTENT_ACCOUNT_BY_VERSION_SQL
        + " OR (schema_version = 3 AND account = 'upbit_live' AND venue = 'upbit')"
    )
    assert TOSS.INTENT_V3_WITH_LIVE_SQL == INTENT_V3_WITH_LIVE_KIS_SQL
    # hk 8219's own definition is this one with the Toss account taken back out.
    assert TOSS.INTENT_V3_WITH_LIVE_SQL.startswith(
        MIGRATION.INTENT_V3_WITH_LIVE_KIS_SQL.replace(
            "(account <> 'kis_live' AND (",
            "(account <> 'kis_live' AND account <> 'toss_live' AND (",
        )
    )


def test_mock_and_live_kr_and_nxt_shapes_remain_supported():
    assert accepts(live_row())
    assert accepts(live_row(account="kis_mock"))
    assert accepts(live_row(venue="nxt", plan_venue="NXT", plan_session="nxt_pre"))
    assert accepts(live_row(venue="nxt", plan_venue="NXT", plan_session="nxt_after"))


@pytest.mark.parametrize(
    "changes",
    [
        {"account": "toss_live"},
        {"venue": "nxt", "plan_venue": "KRX"},
        {"plan_session": "nxt_pre"},
        {"level_plan_id": None},
        {"scoring_run_id": None},
        {"max_notional_krw": 1_000_001},
        {"max_quantity": 11, "max_position_after": 11},
        {"limit_price_krw": None},
        {"min_position_after": 1},
    ],
)
def test_invalid_live_shapes_are_refused(changes):
    assert not accepts(live_row(**changes))


def test_one_share_exception_has_a_hard_per_share_ceiling():
    one = live_row(
        max_quantity=1,
        max_notional_krw=1_500_000,
        limit_price_krw=1_500_000,
        max_position_after=1,
    )
    assert accepts(one)
    assert not accepts({**one, "max_notional_krw": 1_500_001})
    assert not accepts({**one, "limit_price_krw": 1_500_001})


def toss_row(**changes):
    """One live Toss US regular-session buy in whole USD cents."""
    values = {
        "account": "toss_live",
        "venue": "us",
        "plan_venue": "US",
        "plan_session": "us_regular",
        "max_quantity": 7,
        "limit_price_krw": 14_950,
        "max_notional_krw": 7 * 14_950,
        "max_position_after": 7,
        "invalidation_price_krw": 14_100,
    }
    values.update(changes)
    return live_row(**values)


def test_a_toss_live_us_buy_is_admitted_and_other_shapes_are_refused():
    assert accepts(toss_row())
    # Anything but the one US regular-session buy shape is refused.
    for changes in (
        {"venue": "krx", "plan_venue": "KRX", "plan_session": "krx_regular"},
        {"plan_session": "us_pre"},
        {"plan_venue": "KRX"},
        {"level_plan_side": "reduce"},
        {"level_plan_leg": "target"},
        {"invalidation_price_krw": None},
        {"invalidation_price_krw": 20_000},
        {"min_position_after": 1},
        {"max_notional_krw": 1},
    ):
        assert not accepts(toss_row(**changes)), changes


def test_the_downgrade_refuses_while_a_toss_intent_exists():
    assert "refusing downgrade with Toss live intents" in TOSS.DOWNGRADE_GUARD
    assert "LOCK TABLE review.execution_child_requests, review.execution_intents" in (
        TOSS.DOWNGRADE_GUARD
    )


def test_the_toss_upgrade_swaps_only_checks_and_the_guard():
    joined = "\n".join((*TOSS.ALTER_DDL, *TOSS.GUARD_DDL))
    for forbidden in (
        "CREATE TABLE",
        "ADD COLUMN",
        "DROP COLUMN",
        "DROP TABLE",
        "GRANT ",
        "CREATE SEQUENCE",
    ):
        assert forbidden not in joined
    assert joined.count("ALTER TABLE review.execution_intents DROP CONSTRAINT") == 2
    assert joined.count("ALTER TABLE review.execution_intents ADD CONSTRAINT") == 2
    assert joined.count("CREATE OR REPLACE FUNCTION") == 1


def _guard_clause(guard: str, account: str) -> str:
    """The NOT IN list the guard applies to one live account."""
    marker = f"intent_account = '{account}' AND NEW.refusal_reason NOT IN ("
    return guard.split(marker, 1)[1].split("))", 1)[0]


def test_the_emitted_guard_accepts_each_accounts_own_gate_reason_only():
    """Each live account has its own list; neither borrows the other's gate."""
    guard = TOSS.GUARD_DDL[0]
    kis = _guard_clause(guard, "kis_live")
    toss = _guard_clause(guard, "toss_live")
    assert "'toss_live_us_disabled'" not in kis
    assert "'kis_live_disabled'" not in toss
    assert "'toss_live_us_disabled'" in toss
    assert "'kis_live_disabled'" in kis
    # The KIS list is hk 8219's, unchanged: a Toss gate cannot clear a KIS child.
    assert set(TOSS._live_reasons_sql("kis_live").split(", ")) >= {
        f"'{reason}'" for reason in MIGRATION.LIVE_NOT_SENT_REASONS
    }
    # ...and the non-live v3 list keeps its closed set.
    other = guard.split("intent_account IS DISTINCT FROM 'kis_live'", 1)[1]
    assert "'toss_live_us_disabled'" not in other.split("))", 1)[0]


def test_child_guard_keeps_new_not_sent_reasons_account_scoped():
    # hk 8354 widens the guard's closed list to the Toss live gate; the newest
    # migration (and so the deployed DB) is what the code must agree with.
    guard = TOSS.GUARD_DDL[0]
    # hk 8288 adds the KIS live NXT reasons on top; code agrees with that head.
    nxt_spec = importlib.util.spec_from_file_location(
        "hk8288_for_test", VERSIONS / "20261205_hk8288_kis_live_nxt.py"
    )
    assert nxt_spec is not None and nxt_spec.loader is not None
    nxt = importlib.util.module_from_spec(nxt_spec)
    nxt_spec.loader.exec_module(nxt)
    assert set(nxt.LIVE_NOT_SENT_REASONS) == LIVE_NOT_SENT_REASONS
    kis = _guard_clause(nxt.GUARD_DDL[0], "kis_live")
    toss = _guard_clause(nxt.GUARD_DDL[0], "toss_live")
    assert all(f"'{r}'" in kis for r in nxt.NXT_NOT_SENT_REASONS)
    assert not any(f"'{r}'" in toss for r in nxt.NXT_NOT_SENT_REASONS)
    assert "intent_account = 'kis_live' AND NEW.refusal_reason NOT IN" in guard
    assert "intent_account = 'toss_live' AND NEW.refusal_reason NOT IN" in guard
    assert (
        "intent_account IS DISTINCT FROM 'kis_live' "
        "AND intent_account IS DISTINCT FROM 'toss_live'" in guard
    )
    assert "strategy_not_live" in guard
    assert "request fields are immutable" in guard
    assert "only a shadow intent can be shadowed" in guard
    assert "refusing downgrade with KIS live intents" in MIGRATION.DOWNGRADE_GUARD
