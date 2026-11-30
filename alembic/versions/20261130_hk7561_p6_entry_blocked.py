"""Allow the P6 journal to record refused entries as ``entry_blocked`` (hk 7561).

An ``entry_blocked`` row is a record, not an order: it names the requested
symbol and the closed reason its entry was not sent. The table stays
insert-only; only the event-kind CHECK widens.
"""

# expand-contract: contract-step 7561
from sqlalchemy import text

from alembic import op

revision = "20261130_hk7561_p6_entry_block"
down_revision = "20261130_hk7545_early"
branch_labels = None
depends_on = None

TABLE = "review.kis_us_daymarket_pilot_events"
CHECK = "ck_kis_us_daymarket_event_kind"
OLD_KINDS = (
    "'claim', 'ack', 'unresolved', 'filled', 'cancel_claim', "
    "'cancel_ack', 'cancelled', 'rejected', 'position_report', 'kill'"
)
NEW_KINDS = OLD_KINDS + ", 'entry_blocked'"


def upgrade() -> None:
    # The journal holds a few rows per day, so validating in place is cheap.
    # expand-contract: contract-step 7561
    op.execute(f"ALTER TABLE {TABLE} DROP CONSTRAINT {CHECK}")
    # expand-contract: contract-step 7561
    op.execute(
        f"ALTER TABLE {TABLE} ADD CONSTRAINT {CHECK} CHECK (kind IN ({NEW_KINDS}))"
    )


def downgrade() -> None:
    op.execute(f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        text(f"SELECT EXISTS (SELECT 1 FROM {TABLE} WHERE kind = 'entry_blocked')")
    ):
        raise RuntimeError(
            "P6 journal has entry_blocked rows. Preserve them during rollback."
        )
    op.execute(f"ALTER TABLE {TABLE} DROP CONSTRAINT {CHECK}")
    op.execute(
        f"ALTER TABLE {TABLE} ADD CONSTRAINT {CHECK} CHECK (kind IN ({OLD_KINDS}))"
    )
