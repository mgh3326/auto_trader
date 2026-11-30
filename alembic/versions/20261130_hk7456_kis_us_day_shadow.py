"""Add the isolated v4 KIS US day-market shadow journal."""

# expand-contract: contract-step 7456
from alembic import op

revision = "20261130_hk7456_us_day_shadow"
down_revision = "20261129_hk7372_upbit_pilot"
branch_labels = None
depends_on = None

ACCOUNT = "kis_live_us_day"
CONTROL = "review.execution_account_control"
LEGACY_ACCOUNTS = (
    "'upbit_live', 'kis_live_kr', 'kis_live_us', 'toss_live_kr', 'toss_live_us'"
)
TABLES = (
    "kis_us_day_shadow_mandates",
    "kis_us_day_shadow_intents",
    "kis_us_day_shadow_children",
)

TABLE_DDL = (
    """
    CREATE TABLE review.kis_us_day_shadow_mandates (
        id uuid PRIMARY KEY,
        sleeve_id bigint NOT NULL REFERENCES review.strategy_sleeves(id) ON DELETE RESTRICT,
        terms jsonb NOT NULL,
        CONSTRAINT ck_kis_us_day_shadow_mandates_scope CHECK (
            (terms->>'account' = 'kis_live_us_day'
             AND terms->>'execution_mode' = 'shadow') IS TRUE
        )
    )
    """,
    """
    CREATE TABLE review.kis_us_day_shadow_intents (
        id uuid PRIMARY KEY,
        mandate_id uuid NOT NULL
            REFERENCES review.kis_us_day_shadow_mandates(id) ON DELETE RESTRICT,
        terms jsonb NOT NULL,
        CONSTRAINT ck_kis_us_day_shadow_intents_scope CHECK (
            (terms->>'schema_version' = '4'
             AND terms->>'account' = 'kis_live_us_day'
             AND terms->>'venue' = 'kis_us_day'
             AND terms->>'execution_mode' = 'shadow') IS TRUE
        )
    )
    """,
    """
    CREATE TABLE review.kis_us_day_shadow_children (
        key text PRIMARY KEY,
        intent_id uuid NOT NULL REFERENCES review.kis_us_day_shadow_intents(id) ON DELETE RESTRICT,
        digest text NOT NULL,
        status text NOT NULL,
        reason text,
        result jsonb,
        created_at timestamptz NOT NULL,
        CONSTRAINT ck_kis_us_day_shadow_children_status CHECK (status IN ('shadowed', 'refused')),
        CONSTRAINT ck_kis_us_day_shadow_children_reason CHECK ((status = 'refused') = (reason IS NOT NULL)),
        CONSTRAINT ck_kis_us_day_shadow_children_result CHECK (
            (status = 'refused' AND result IS NULL) OR
            (status = 'shadowed'
             AND (result @> '{"shadow": true, "sent": false}'::jsonb) IS TRUE
             AND NOT (result ? 'broker_order_id'))
        )
    )
    """,
    "CREATE INDEX ix_kis_us_day_shadow_children_intent ON review.kis_us_day_shadow_children (intent_id)",
)

BOOTSTRAP_DDL = (
    """
    CREATE OR REPLACE FUNCTION review.kis_us_day_shadow_append_only() RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'restrict_violation';
    END;
    $$ LANGUAGE plpgsql
    """,
    *(
        f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON review.{table}"
        for table in TABLES
    ),
    *(
        f"CREATE TRIGGER trg_{table}_append_only "
        f"BEFORE UPDATE OR DELETE OR TRUNCATE ON review.{table} "
        "FOR EACH STATEMENT EXECUTE FUNCTION review.kis_us_day_shadow_append_only()"
        for table in TABLES
    ),
    f"ALTER TABLE {CONTROL} DROP CONSTRAINT IF EXISTS ck_execution_account_control_account",
    f"ALTER TABLE {CONTROL} ADD CONSTRAINT ck_execution_account_control_account "
    f"CHECK (account IN ({LEGACY_ACCOUNTS}, '{ACCOUNT}'))",
    f"INSERT INTO {CONTROL} (account, mode, reason, updated_by) "
    f"VALUES ('{ACCOUNT}', 'GLOBAL_FREEZE', 'initial_control_row', 'migration-hk7456') "
    "ON CONFLICT (account) DO NOTHING",
)

UPGRADE_DDL = (
    *TABLE_DDL,
    *BOOTSTRAP_DDL,
    """
    DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
            GRANT SELECT, INSERT ON review.kis_us_day_shadow_mandates,
                review.kis_us_day_shadow_intents, review.kis_us_day_shadow_children TO at_app;
        END IF;
    END $$
    """,
)

DOWNGRADE_GUARD = f"""
DO $$ BEGIN
    LOCK TABLE {CONTROL}, review.kis_us_day_shadow_mandates,
        review.kis_us_day_shadow_intents, review.kis_us_day_shadow_children
        IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM review.kis_us_day_shadow_mandates)
       OR EXISTS (SELECT 1 FROM review.kis_us_day_shadow_intents)
       OR EXISTS (SELECT 1 FROM review.kis_us_day_shadow_children)
       OR EXISTS (SELECT 1 FROM {CONTROL} WHERE account = '{ACCOUNT}' AND (
            mode <> 'GLOBAL_FREEZE' OR reason <> 'initial_control_row'
            OR updated_by <> 'migration-hk7456'
       )) THEN
        RAISE EXCEPTION 'KIS US day shadow records exist' USING ERRCODE = 'restrict_violation';
    END IF;
END $$
"""


def upgrade() -> None:
    for statement in UPGRADE_DDL:
        op.execute(statement)


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD)
    op.execute(
        f"ALTER TABLE {CONTROL} DISABLE TRIGGER trg_execution_account_control_delete"
    )
    op.execute(f"DELETE FROM {CONTROL} WHERE account = '{ACCOUNT}'")
    op.execute(
        f"ALTER TABLE {CONTROL} ENABLE TRIGGER trg_execution_account_control_delete"
    )
    op.execute(
        f"ALTER TABLE {CONTROL} DROP CONSTRAINT ck_execution_account_control_account"
    )
    op.execute(
        f"ALTER TABLE {CONTROL} ADD CONSTRAINT ck_execution_account_control_account "
        f"CHECK (account IN ({LEGACY_ACCOUNTS}))"
    )
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE review.{table}")
    op.execute("DROP FUNCTION review.kis_us_day_shadow_append_only()")
