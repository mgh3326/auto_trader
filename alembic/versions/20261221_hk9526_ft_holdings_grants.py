"""hk 9526: grant Factortrail read access to holdings snapshots."""

# expand-contract: contract-step 9526
from alembic import op

revision = "20261221_hk9526_ft_holdings_grants"
down_revision = "20261217_hk9273_noretention"
branch_labels = None
depends_on = None

ROLE = "at_factortrail_reader"
LOGIN_ROLE = "factortrail_board_login"
TABLE = "review.candidate_scoring_holdings"


def _acl(*, grant: bool) -> None:
    if grant:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{LOGIN_ROLE}'
            ) THEN
                IF pg_catalog.to_regclass('{TABLE}') IS NOT NULL THEN
                    GRANT SELECT ON TABLE {TABLE} TO {ROLE};
                ELSIF current_user = 'at_migration_owner' THEN
                    RAISE EXCEPTION 'Missing Factortrail reader object {TABLE}';
                END IF;
            ELSE
                RAISE WARNING 'Factortrail holdings grants skipped: group or login is absent';
            END IF;
        """
    else:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) AND pg_catalog.to_regclass('{TABLE}') IS NOT NULL THEN
                REVOKE SELECT ON TABLE {TABLE} FROM {ROLE};
            END IF;
        """
    op.execute(f"""
        DO $$
        BEGIN
            {body}
        END $$;
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
