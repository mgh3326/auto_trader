"""Admit the KIS live NXT not_sent reasons in the child guard (hk 8288).

Revision ID: 20261205_hk8288_kis_live_nxt
Revises: 20261204_hk8411_venue_val

A KIS live v3 intent whose plan venue is NXT is sent only through the P2 shared
journal's claim. A claim refusal proves nothing was sent, so its child ends
``not_sent`` with a closed reason: the NXT switch, or one pilot claim code. The
guard's ``kis_live`` reason list gains exactly those names; the Toss live and
non-live lists keep their bytes.

Additive: one trigger-function replacement. No table, column, sequence or grant
(hard rule 18). Downgrade refuses while any child carries a new reason, then
restores the hk 8354 guard.
"""

# expand-contract: contract-step 8288
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from alembic import op

revision: str = "20261205_hk8288_kis_live_nxt"
down_revision: str | None = "20261204_hk8411_venue_val"
branch_labels: str | None = None
depends_on: str | None = None


def _load(filename: str, name: str) -> Any:
    path = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_TOSS = _load("20261204_hk8354_toss_live_intent.py", "hk8354_for_hk8288")

#: The reasons a KIS live NXT child is proven unsent (literal copy of
#: ``live_authority.KIS_LIVE_NXT_NOT_SENT_REASONS``; a test keeps them equal).
NXT_NOT_SENT_REASONS = (
    "kis_live_nxt_disabled",
    "pilot_killed",
    "pilot_order_pending",
    "pilot_daily_order_limit",
    "pilot_daily_loss_limit",
    "pilot_global_kill",
    "pilot_account_binding",
    "pilot_position_open",
    "pilot_envelope_refused",
    "pilot_order_terms_refused",
    "pilot_sell_entry_mismatch",
)
LIVE_NOT_SENT_REASONS = (*_TOSS.LIVE_NOT_SENT_REASONS, *NXT_NOT_SENT_REASONS)

_OLD_KIS = (
    "(intent_account = 'kis_live' AND NEW.refusal_reason NOT IN "
    f"({_TOSS._live_reasons_sql('kis_live')}))"
)
_NEW_KIS = (
    "(intent_account = 'kis_live' AND NEW.refusal_reason NOT IN "
    f"({_TOSS._live_reasons_sql('kis_live')}, "
    + ", ".join(f"'{reason}'" for reason in NXT_NOT_SENT_REASONS)
    + "))"
)


def _guard() -> str:
    previous = _TOSS.GUARD_DDL[0]
    if previous.count(_OLD_KIS) != 1:
        raise RuntimeError("previous child guard changed")
    return previous.replace(_OLD_KIS, _NEW_KIS)


GUARD_DDL = (_guard(),)

DOWNGRADE_GUARD = (
    """
    DO $$ BEGIN
        LOCK TABLE review.execution_child_requests IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (
            SELECT 1 FROM review.execution_child_requests
            WHERE refusal_reason IN ("""
    + ", ".join(f"'{reason}'" for reason in NXT_NOT_SENT_REASONS)
    + """)
        ) THEN
            RAISE EXCEPTION 'refusing downgrade with KIS live NXT not_sent children'
                USING ERRCODE = 'restrict_violation';
        END IF;
    END $$
"""
)


def upgrade() -> None:
    for statement in GUARD_DDL:
        op.execute(statement)


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD)
    for statement in _TOSS.GUARD_DDL:
        op.execute(statement)
