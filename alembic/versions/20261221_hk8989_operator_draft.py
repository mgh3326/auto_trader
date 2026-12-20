"""Widen the draft source CHECK to include operator (hk 8989)."""

# expand-contract: contract-step 8989

from alembic import op

revision = "20261221_hk8989_operator_draft"
down_revision = "20261217_hk9273_noretention"
branch_labels = None
depends_on = None

_TABLE = "review.order_drafts"
_CHECK = "ck_order_drafts_source"
_MCP_AND_GENERATOR = "'dots','design_session','generator'"


def upgrade() -> None:
    # The original revision can have a doubled name under Base.metadata.
    op.execute(
        f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS ck_order_drafts_{_CHECK}, "
        f"DROP CONSTRAINT IF EXISTS {_CHECK}, "
        f"ADD CONSTRAINT {_CHECK} CHECK "
        f"(source IN ({_MCP_AND_GENERATOR},'operator')) NOT VALID"
    )


def downgrade() -> None:
    op.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT FROM review.order_drafts WHERE source = 'operator'
            ) THEN
                RAISE EXCEPTION 'cannot downgrade with operator order drafts';
            END IF;
        END
        $$;
    """)
    op.execute(
        f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_CHECK}, "
        f"ADD CONSTRAINT {_CHECK} CHECK (source IN ({_MCP_AND_GENERATOR}))"
    )
