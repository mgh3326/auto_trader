"""Move the Upbit squeeze protocol to manifest v4: activation by 2026-12-01, end 2027-02-01.

Revision ID: 20261129_hk7303_squeeze_v4
Revises: 20261129_hk7266_squeeze_timing
Create Date: 2026-11-29

Manifest v3 required activation by 2026-11-29T00:00:00Z and ended the window at
2027-01-24T00:00:00Z. That activation cutoff passed with no receipt, so v4 moves
the activation cutoff to 2026-12-01T00:00:00Z and the exclusive window end to
2027-02-01T00:00:00Z. The earliest start 2026-11-29T00:00:00Z is unchanged.

Only the SQL literals of the three research functions and the window end of the
two window CHECK constraints change. The admissions CHECK is rebuilt from the
full v3 predicate, so its bar-timing clauses (received inside the 15-minute slot
after the bar closed) are kept on upgrade and restored on downgrade. Rows are
never rewritten. Downgrade is refused when a row exists after the v3 window end,
because the v3 CHECKs would reject it.
"""

# expand-contract: contract-step 7303

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261129_hk7303_squeeze_v4"
down_revision: str | Sequence[str] | None = "20261129_hk7266_squeeze_timing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACTIVATION = "research.upbit_squeeze_shadow_activation"
CLOSURE = "research.upbit_squeeze_shadow_closure"
ADMISSIONS = "research.upbit_squeeze_shadow_admissions"

EARLIEST_START = "2026-11-29 00:00:00+00"
V3_ACTIVATION_CUTOFF = "2026-11-29 00:00:00+00"
V3_WINDOW_END = "2027-01-24 00:00:00+00"
V4_ACTIVATION_CUTOFF = "2026-12-01 00:00:00+00"
V4_WINDOW_END = "2027-02-01 00:00:00+00"


def _functions(activation_cutoff: str, window_end: str) -> None:
    op.execute(f"""
        CREATE OR REPLACE FUNCTION research.activate_upbit_squeeze() RETURNS boolean
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
            WITH stamp AS MATERIALIZED (SELECT clock_timestamp() AS receipt),
            inserted AS (
                INSERT INTO {ACTIVATION} (activated_at)
                SELECT receipt FROM stamp WHERE receipt <= TIMESTAMPTZ '{activation_cutoff}'
                ON CONFLICT (singleton) DO NOTHING RETURNING singleton
            )
            SELECT EXISTS (SELECT 1 FROM inserted) OR EXISTS (SELECT 1 FROM {ACTIVATION})
        $$
    """)
    op.execute(f"""
        CREATE OR REPLACE FUNCTION research.close_upbit_squeeze() RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(7266, 0);
            INSERT INTO {CLOSURE} (closed_at, status)
            SELECT receipt, CASE WHEN EXISTS (
                SELECT 1 FROM {ACTIVATION}
                WHERE TIMESTAMPTZ '{window_end}' - GREATEST(
                    activated_at, TIMESTAMPTZ '{EARLIEST_START}'
                ) >= interval '56 days'
            ) AND (SELECT count(*) FROM {ADMISSIONS} WHERE market = 'KRW-BTC' AND is_release) >= 30
            THEN 'SEALED' ELSE 'INSUFFICIENT_SAMPLE' END
            FROM (SELECT clock_timestamp() AS receipt) AS stamp
            WHERE receipt >= TIMESTAMPTZ '{window_end}'
            ON CONFLICT (singleton) DO NOTHING;
        END
        $$
    """)
    op.execute(f"""
        CREATE OR REPLACE FUNCTION research.admit_upbit_squeeze(markets text[]) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(7266, 0);
            WITH receipt AS MATERIALIZED (SELECT clock_timestamp() AS received_at)
            INSERT INTO {ADMISSIONS} (
                market, bar_open_at, received_at, label_start_at, is_release
            )
            SELECT b.market, b.bar_open_at, received_at,
                   date_trunc('minute', received_at, 'UTC')
                   + CASE WHEN received_at = date_trunc('minute', received_at, 'UTC')
                          THEN interval '0 minutes' ELSE interval '1 minute' END,
                   b.state = 'OFF' AND EXISTS (
                       SELECT 1 FROM {ADMISSIONS} AS previous
                       JOIN research.upbit_squeeze_shadow_bars AS winner USING (market, bar_open_at)
                       WHERE previous.market = b.market AND previous.bar_open_at = b.bar_open_at - interval '15 minutes'
                         AND winner.state = 'ON'
                   )
            FROM receipt
            CROSS JOIN {ACTIVATION} AS activation
            JOIN research.upbit_squeeze_shadow_bars AS b ON b.market = ANY($1)
            WHERE b.timing_version = 2 AND b.state IN ('ON', 'OFF')
              AND b.bar_close_at <= received_at AND received_at < b.bar_close_at + interval '15 minutes'
              AND received_at >= GREATEST(TIMESTAMPTZ '{EARLIEST_START}', activation.activated_at)
              AND received_at < TIMESTAMPTZ '{window_end}'
            ON CONFLICT (market, bar_open_at) DO NOTHING
            ;
        END
        $$
    """)


def _drop_window_checks(window_end: str) -> None:
    """Drop the two auto-named CHECKs that pin the window end; refuse unless both are found."""
    op.execute(f"""
        DO $$
        DECLARE
            found integer := 0;
            c record;
        BEGIN
            PERFORM set_config('TimeZone', 'UTC', true);
            FOR c IN
                SELECT conrelid::regclass::text AS relation, conname
                FROM pg_constraint
                WHERE contype = 'c'
                  AND conrelid IN ('{CLOSURE}'::regclass, '{ADMISSIONS}'::regclass)
                  AND pg_get_constraintdef(oid) LIKE '%{window_end}%'
            LOOP
                EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', c.relation, c.conname);
                found := found + 1;
            END LOOP;
            IF found <> 2 THEN
                RAISE EXCEPTION 'expected 2 Upbit squeeze window checks, found %', found
                    USING ERRCODE = 'check_violation';
            END IF;
        END
        $$
    """)


def _admissions_predicate(window_end: str) -> str:
    """The full v3 admissions row predicate, with only the window end swapped.

    The v3 table CHECK is one combined predicate: the two bar-timing clauses
    (received within the 15-minute slot after the bar closed) and the window
    bounds. The bar-timing clauses must survive every swap.
    """
    return (
        "received_at >= bar_open_at + interval '15 minutes' "
        "AND received_at < bar_open_at + interval '30 minutes' "
        f"AND received_at >= TIMESTAMPTZ '{EARLIEST_START}' "
        f"AND received_at < TIMESTAMPTZ '{window_end}'"
    )


def _add_window_checks(window_end: str) -> None:
    op.execute(
        f"ALTER TABLE {CLOSURE} ADD CONSTRAINT ck_upbit_squeeze_shadow_closure_window "
        f"CHECK (closed_at >= TIMESTAMPTZ '{window_end}')"
    )
    op.execute(
        f"ALTER TABLE {ADMISSIONS} ADD CONSTRAINT ck_upbit_squeeze_shadow_admissions_window "
        f"CHECK ({_admissions_predicate(window_end)})"
    )


def upgrade() -> None:
    _drop_window_checks(V3_WINDOW_END)
    _add_window_checks(V4_WINDOW_END)
    _functions(V4_ACTIVATION_CUTOFF, V4_WINDOW_END)


def downgrade() -> None:
    op.execute(f"LOCK TABLE {CLOSURE}, {ADMISSIONS} IN ACCESS EXCLUSIVE MODE")
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {ADMISSIONS} WHERE received_at >= TIMESTAMPTZ '{V3_WINDOW_END}')
               OR EXISTS (SELECT 1 FROM {CLOSURE} WHERE closed_at >= TIMESTAMPTZ '{V3_WINDOW_END}') THEN
                RAISE EXCEPTION 'cannot restore the 2027-01-24 Upbit squeeze window: rows exist after it'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END
        $$
    """)
    op.execute(
        f"ALTER TABLE {CLOSURE} DROP CONSTRAINT ck_upbit_squeeze_shadow_closure_window"
    )
    op.execute(
        f"ALTER TABLE {ADMISSIONS} DROP CONSTRAINT ck_upbit_squeeze_shadow_admissions_window"
    )
    _add_window_checks(V3_WINDOW_END)
    _functions(V3_ACTIVATION_CUTOFF, V3_WINDOW_END)
