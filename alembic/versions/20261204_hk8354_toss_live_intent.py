"""Admit Toss US live level-plan intents without changing legacy shapes (hk 8354).

Revision ID: 20261204_hk8354_toss_live_intent
Revises: 20261204_hk8394_mdata_holdings

A US regular-session level plan whose plan strategy is ``live`` for market ``us``
in the registry is issued as a live E1 v3 intent for the Toss live account. The
intent binds one level plan version exactly as the KIS live one does; only the
account, venue and session differ (``toss_live``/``us``/``US``/``us_regular``).

The v3 shape CHECK stays a closed OR of its existing branches; a new branch
admits only that one shape, so every existing row keeps its exact predicate. The
``*_krw`` columns carry whole USD cents on a Toss row (the columns are shared
with the KR path, whose unit is whole KRW) and the stage-one order bounds apply
in that unit.

The child guard admits the Toss live account's proven-unsent reasons alongside
the KIS live ones: a ``not_sent`` child of a Toss live intent is only written
with the same closed list, so a shape it cannot prove never reads as "nothing
sent" by accident.

Additive: two CHECK replacements and one trigger-function replacement. No new
table, sequence, column or grant (hard rule 18: the table-level privileges the
rows fall under already exist). Downgrade refuses while any Toss live intent or
its ``not_sent`` child exists, then restores the hk 8219 checks and guard.
"""

# The DDL is raw SQL kept as module constants (the test schema bootstrap installs
# the same statements), so the expand-contract lint cannot analyse this file and
# it carries the file marker.
# expand-contract: contract-step 8354
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from alembic import op

revision: str = "20261204_hk8354_toss_live_intent"
down_revision: str | None = "20261204_hk8394_mdata_holdings"
branch_labels: str | None = None
depends_on: str | None = None


def _load(filename: str, name: str) -> Any:
    path = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_KIS = _load("20261203_hk8219_kis_live_intent.py", "hk8219_for_hk8354")
_REDUCE = _load("20261202_hk8063_level_reduce_intent.py", "hk8063_for_hk8354")
#: The non-live v3 reason list the journal guard's SQL embeds (hk 6991).
_V3 = _load("20261127_hk6991_intent_v3.py", "hk6991_for_hk8354")

INTENT_ACCOUNT_BY_VERSION_SQL = (
    "(schema_version = 1 AND account = 'kis_mock' AND venue = 'krx') "
    "OR (schema_version = 2 AND account = 'upbit_live' AND venue = 'upbit') "
    "OR (schema_version = 3 AND account = 'kis_mock' AND venue = 'krx') "
    "OR (schema_version = 3 AND account = 'kis_live' AND venue IN ('krx', 'nxt')) "
    "OR (schema_version = 3 AND account = 'toss_live' AND venue = 'us')"
)

#: The reduce-era v3 shape (hk 8063) is the base ``_LIVE_KIS_BRANCH`` repeats; hk
#: 8219 widened its venue test for KIS and this change widens the same base for the
#: US venue, which only the Toss branch reads.
_LEGACY_V3_SHAPE_SQL = _REDUCE.INTENT_V3_SHAPE_SQL
_V3_LIVE_BASE_SQL = _LEGACY_V3_SHAPE_SQL.replace(
    "AND plan_venue = 'KRX' AND plan_session IS NOT NULL ",
    "AND plan_venue IN ('KRX', 'NXT', 'US') AND plan_session IS NOT NULL ",
)
#: hk 8354: the Toss US branch. Whole USD cents in the ``*_krw`` columns, a buy with
#: its invalidation price below the limit, and the inventory range a buy leaves
#: exactly ``[held, held + quantity]``. The hk 8217 stage-one order bound is cents
#: too: 1,500 USD = 150,000 cents, so an order is floor(cap / limit) whole shares
#: (one share only when the limit is at or below the cap).
_TOSS_LIVE_BRANCH = (
    "account = 'toss_live' AND schema_version = 3 AND (" + _V3_LIVE_BASE_SQL + ") "
    "AND level_plan_id IS NOT NULL AND level_plan_side = 'buy' "
    "AND level_plan_leg IS NULL AND level_plan_delivery IS NULL "
    "AND venue = 'us' AND plan_venue = 'US' AND plan_session = 'us_regular' "
    "AND invalidation_price_krw IS NOT NULL "
    "AND limit_price_krw IS NOT NULL AND max_notional_krw IS NOT NULL "
    "AND max_notional_krw >= max_quantity * limit_price_krw "
    "AND max_notional_krw <= 150000 "
    "AND max_quantity * limit_price_krw <= 150000 "
    "AND min_position_after = position_at_authorization "
    "AND max_position_after = position_at_authorization + max_quantity"
)
#: The previous definition, with the Toss account taken out of the legacy branch and
#: the new branch appended. Every KIS and legacy predicate is the previous bytes: a
#: stored row keeps the decision it had.
_LIVE_KIS_SQL = _KIS.INTENT_V3_WITH_LIVE_KIS_SQL.replace(
    "(account <> 'kis_live' AND (",
    "(account <> 'kis_live' AND account <> 'toss_live' AND (",
)
INTENT_V3_WITH_LIVE_SQL = _LIVE_KIS_SQL + " OR (" + _TOSS_LIVE_BRANCH + ")"

#: The live accounts whose children may be proven unsent with a closed list.
LIVE_ACCOUNTS = ("kis_live", "toss_live")
#: Reasons that hold for either live account (both are real-money paths with the
#: same guards below the gate).
_SHARED_LIVE_REASONS = (
    "account_mismatch",
    "authorization_expired",
    "broker_rejected",
    "lower_guard_refused",
    "session_closed",
    "stage_one_cap_exceeded",
    "strategy_not_live",
    "strategy_unavailable",
    "submissions_killed",
    "venue_unavailable",
)
#: Each account's own gate reason: it proves nothing about the other account, so
#: the two lists are separate and neither may borrow the other's.
_LIVE_ACCOUNT_REASONS = {
    "kis_live": "kis_live_disabled",
    "toss_live": "toss_live_us_disabled",
}
#: The union, for callers that only ask "is this a live reason at all".
LIVE_NOT_SENT_REASONS = (*_SHARED_LIVE_REASONS, *_LIVE_ACCOUNT_REASONS.values())


def _swap_check(name: str, expression: str) -> tuple[str, str]:
    return (
        f"ALTER TABLE review.execution_intents DROP CONSTRAINT IF EXISTS {name}",
        f"ALTER TABLE review.execution_intents ADD CONSTRAINT {name} CHECK ({expression})",
    )


ALTER_DDL = (
    *_swap_check(
        "ck_execution_intents_account_by_version", INTENT_ACCOUNT_BY_VERSION_SQL
    ),
    *_swap_check("ck_execution_intents_v3_shape", INTENT_V3_WITH_LIVE_SQL),
)


#: The hk 8219 reason clause exactly as installed: the live branch filters its closed
#: list, and the other branch keeps the non-live v3 one.
_KIS_REASON_CLAUSE = (
    "((intent_account = 'kis_live' AND NEW.refusal_reason NOT IN ("
    "'plan_version_stale', 'prior_intent_unsettled', 'account_mismatch', "
    "'authorization_expired', 'broker_rejected', 'kis_live_disabled', "
    "'lower_guard_refused', 'session_closed', 'stage_one_cap_exceeded', "
    "'strategy_not_live', 'strategy_unavailable', 'submissions_killed', "
    "'venue_unavailable')) OR (intent_account IS DISTINCT FROM 'kis_live' "
    "AND NEW.refusal_reason NOT IN ('plan_version_stale', 'prior_intent_unsettled')))"
)


def _live_reasons_sql(account: str) -> str:
    """The closed reason SQL list one live account's ``not_sent`` child may carry."""
    return ", ".join(
        f"'{reason}'"
        for reason in (
            *_V3.V3_NOT_SENT_REASONS,
            *_SHARED_LIVE_REASONS,
            _LIVE_ACCOUNT_REASONS[account],
        )
    )


def _live_child_guard(previous: str) -> str:
    """The hk 8219 guard, rebuilt so its live branch uses **this** reason list.

    The reason list lives in SQL, so replacing only the account predicates leaves
    ``toss_live_us_disabled`` absent from the installed trigger and a Toss child
    ended ``not_sent`` with it is rejected by PostgreSQL. The whole v3 reason
    clause is regenerated from :data:`LIVE_NOT_SENT_REASONS`, which must still be
    the hk 8219 list plus the Toss gate (asserted here, so the two cannot drift).
    """
    # The hk 8219 list must be exactly the shared reasons plus the KIS gate: this
    # migration only splits that list per account, it does not widen it.
    kis_expected = (
        "account_mismatch",
        "authorization_expired",
        "broker_rejected",
        "kis_live_disabled",
        "lower_guard_refused",
        "session_closed",
        "stage_one_cap_exceeded",
        "strategy_not_live",
        "strategy_unavailable",
        "submissions_killed",
        "venue_unavailable",
    )
    if tuple(_KIS.LIVE_NOT_SENT_REASONS) != kis_expected:
        raise RuntimeError("the hk 8219 live reason list changed")

    def _reasons(account: str) -> str:
        return _live_reasons_sql(account)

    old_reasons = ", ".join(f"'{reason}'" for reason in _V3.V3_NOT_SENT_REASONS)
    new_clause = (
        f"((intent_account = 'kis_live' AND NEW.refusal_reason NOT IN "
        f"({_reasons('kis_live')})) OR "
        f"(intent_account = 'toss_live' AND NEW.refusal_reason NOT IN "
        f"({_reasons('toss_live')})) OR "
        "(intent_account IS DISTINCT FROM 'kis_live' "
        "AND intent_account IS DISTINCT FROM 'toss_live' "
        f"AND NEW.refusal_reason NOT IN ({old_reasons})))"
    )
    if previous.count(_KIS_REASON_CLAUSE) != 1:
        raise RuntimeError("previous child guard changed")
    return previous.replace(_KIS_REASON_CLAUSE, new_clause)


GUARD_DDL = (_live_child_guard(_KIS.GUARD_DDL[0]),)

DOWNGRADE_GUARD = """
    DO $$ BEGIN
        LOCK TABLE review.execution_child_requests, review.execution_intents
            IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (
            SELECT 1 FROM review.execution_intents WHERE account = 'toss_live'
        ) THEN
            RAISE EXCEPTION 'refusing downgrade with Toss live intents'
                USING ERRCODE = 'restrict_violation';
        END IF;
    END $$
"""


def upgrade() -> None:
    for statement in (*ALTER_DDL, *GUARD_DDL):
        op.execute(statement)


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD)
    op.execute(_KIS.GUARD_DDL[0])
    for statement in (
        *_swap_check(
            "ck_execution_intents_account_by_version",
            _KIS.INTENT_ACCOUNT_BY_VERSION_SQL,
        ),
        *_swap_check("ck_execution_intents_v3_shape", _KIS.INTENT_V3_WITH_LIVE_KIS_SQL),
    ):
        op.execute(statement)
