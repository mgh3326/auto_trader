"""hk 9590: grant Factortrail and Fillwire readers explicit SELECT access."""

# expand-contract: contract-step 9590
from alembic import op

revision = "20261221_hk9590_reader_grants"
down_revision = "20261221_hk8989_draft_source_val"
branch_labels = None
depends_on = None

FACTORTRAIL_ROLE = "at_factortrail_reader"
FACTORTRAIL_LOGIN = "factortrail_board_login"
FACTORTRAIL_TABLES = (
    "public.kr_swing_entries",
    "public.kr_swing_sessions",
    "public.level_plan_batches",
    "public.level_plans",
    "public.operator_watchlist_history",
    "public.strategy_stage_events",
    "review.candidate_scoring_attempts",
    "review.strategy_approvals",
)

FILLWIRE_ROLE = "at_marketdata_writer"
FILLWIRE_LOGIN = "fillwire_marketdata_login"
FILLWIRE_TABLES = (
    "public.level_plan_batches",
    "public.level_plans",
    "public.operator_watchlist_history",
    "public.strategy_stage_events",
    "review.strategy_approvals",
)


def _statements(
    verb: str, direction: str, role: str, tables: tuple[str, ...], grant: bool
) -> str:
    return "\n".join(
        f"""
        IF pg_catalog.to_regclass('{table}') IS NOT NULL THEN
            {verb} SELECT ON TABLE {table} {direction} {role};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing reader grant object {table}';
        END IF;
        """
        for table in tables
    )


def _acl(
    *, grant: bool, role: str, login: str, tables: tuple[str, ...], label: str
) -> None:
    if grant:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{role}'
            ) AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{login}'
            ) THEN
                {_statements("GRANT", "TO", role, tables, True)}
            ELSE
                RAISE WARNING '{label} reader grants skipped: group or login is absent';
            END IF;
        """
    else:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{role}'
            ) THEN
                {_statements("REVOKE", "FROM", role, tables, False)}
            END IF;
        """
    op.execute(f"""
        DO $$
        BEGIN
            {body}
        END $$;
    """)


def upgrade() -> None:
    _acl(
        grant=True,
        role=FACTORTRAIL_ROLE,
        login=FACTORTRAIL_LOGIN,
        tables=FACTORTRAIL_TABLES,
        label="Factortrail",
    )
    _acl(
        grant=True,
        role=FILLWIRE_ROLE,
        login=FILLWIRE_LOGIN,
        tables=FILLWIRE_TABLES,
        label="Fillwire",
    )


def downgrade() -> None:
    _acl(
        grant=False,
        role=FACTORTRAIL_ROLE,
        login=FACTORTRAIL_LOGIN,
        tables=FACTORTRAIL_TABLES,
        label="Factortrail",
    )
    _acl(
        grant=False,
        role=FILLWIRE_ROLE,
        login=FILLWIRE_LOGIN,
        tables=FILLWIRE_TABLES,
        label="Fillwire",
    )
