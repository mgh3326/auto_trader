"""Add the append-only Upbit P1 execution-quality journal."""

# expand-contract: expand-step 7372

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261129_hk7372_upbit_pilot"
down_revision = "20261130_hk7422_kis_us_daymarket"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "upbit_execution_pilot_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event", JSONB(), nullable=False),
        sa.CheckConstraint(
            """jsonb_typeof(event) = 'object' AND event ? 'kind' AND event ? 'at'
            AND (event->>'kind') IS NOT NULL
            AND event->>'kind' IN ('enrolled', 'kill', 'claim', 'send_entered',
                'submitted', 'uncertain', 'cancel_entered', 'cancel_result',
                'terminal', 'decision', 'handoff', 'handoff_settled')
            AND (event->>'kind' NOT IN ('claim', 'send_entered', 'terminal')
                OR NULLIF(event->>'key', '') IS NOT NULL)
            AND (event->>'kind' NOT IN ('cancel_entered', 'cancel_result')
                OR (NULLIF(event->>'attempt', '') IS NOT NULL AND NULLIF(event->>'key', '') IS NOT NULL))
            AND (event->>'kind' NOT IN ('enrolled', 'claim')
                OR NULLIF(event->>'account_ref', '') IS NOT NULL)""",
            name="ck_upbit_pilot_event_shape",
        ),
        schema="public",
    )
    # expand-contract: contract-step 7372
    op.execute("""
        CREATE UNIQUE INDEX uq_upbit_pilot_enrollment
        ON public.upbit_execution_pilot_events ((event->>'kind'))
        WHERE event->>'kind' = 'enrolled'
    """)
    # expand-contract: contract-step 7372
    op.execute("""
        CREATE UNIQUE INDEX uq_upbit_pilot_leg_event
        ON public.upbit_execution_pilot_events ((event->>'key'), (event->>'kind'))
        WHERE event->>'kind' IN ('claim', 'send_entered', 'terminal')
    """)
    # expand-contract: contract-step 7372
    op.execute("""
        CREATE UNIQUE INDEX uq_upbit_pilot_cancel_attempt_event
        ON public.upbit_execution_pilot_events ((event->>'attempt'), (event->>'kind'))
        WHERE event->>'kind' IN ('cancel_entered', 'cancel_result')
    """)
    # expand-contract: contract-step 7372
    op.execute("""
        CREATE UNIQUE INDEX uq_upbit_pilot_handoff_event
        ON public.upbit_execution_pilot_events ((event->>'signal_id'), (event->>'kind'))
        WHERE event->>'kind' IN ('handoff', 'handoff_settled')
    """)
    # expand-contract: contract-step 7372
    op.execute("""
        CREATE FUNCTION public.reject_upbit_pilot_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Upbit execution pilot journal is insert-only'
                USING ERRCODE = 'restrict_violation';
        END
        $$
    """)
    # expand-contract: contract-step 7372
    op.execute("""
        CREATE TRIGGER upbit_pilot_no_update_or_delete
        BEFORE UPDATE OR DELETE ON public.upbit_execution_pilot_events
        FOR EACH ROW EXECUTE FUNCTION public.reject_upbit_pilot_mutation()
    """)
    # expand-contract: contract-step 7372
    op.execute("""
        CREATE TRIGGER upbit_pilot_no_truncate
        BEFORE TRUNCATE ON public.upbit_execution_pilot_events
        FOR EACH STATEMENT EXECUTE FUNCTION public.reject_upbit_pilot_mutation()
    """)
    # expand-contract: contract-step 7372
    op.execute("""
        DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
            GRANT SELECT, INSERT ON TABLE public.upbit_execution_pilot_events TO at_app;
            GRANT USAGE ON SEQUENCE public.upbit_execution_pilot_events_id_seq TO at_app;
        END IF; END $$
    """)


def downgrade() -> None:
    op.execute(
        "LOCK TABLE public.upbit_execution_pilot_events IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM public.upbit_execution_pilot_events) THEN
                RAISE EXCEPTION 'refusing to drop recorded Upbit pilot evidence'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END;
        $$
    """)
    op.drop_table("upbit_execution_pilot_events", schema="public")
    op.execute("DROP FUNCTION public.reject_upbit_pilot_mutation()")
