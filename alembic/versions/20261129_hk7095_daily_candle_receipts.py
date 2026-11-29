"""hk 7095: daily candles keep a first receipt time and append-only value revisions.

Daily candles are upserted, so only the last write time survived. From now on:

* ``first_received_at`` (nullable) on ``public.{kr,us,crypto}_candles_1d`` is set
  at the first insert and never updated. Existing rows stay NULL: their first
  receipt is unknown, so the column is added without a default and the default is
  set afterwards (``SET DEFAULT`` does not touch stored rows). The default also
  stamps rows written by the insert-only collectors.
* One append-only revision table per market records every change of a stored bar:
  the previous and new values, ``prev_ingested_at`` (the stored row's write time
  before the change), ``observed_at`` (equal to the row's new ``ingested_at``)
  and the writer batch id. ``kind`` is ``change``, or ``confirmation`` for the one
  record that an unchanged value arrived after the bar had settled; a CHECK holds
  a confirmation to equal previous and new values. ``DailyCandlesRepository`` is
  the only writer.

One table per market, not one shared table: the identities differ (KR ``venue``,
US ``exchange``, crypto ``instrument_id``) and so do the values (US
``adj_close``; crypto ``quote_volume`` nullable and ``is_closed``). A shared table
would need nullable key columns and lose NOT NULL on the previous values.

Index, not partitions: the sync only inserts into these tables and never reads
them, and it inserts only for bars that changed, so its extra cost is the primary
key and one lookup index. The lookup index follows the one reader (one symbol, a
set of bar times). Partitioning would not make those inserts cheaper.

No foreign key to the candle tables (they are Timescale hypertables) or to
``crypto_instruments``. Downgrade refuses while any revision row or any first
receipt time exists, because dropping them cannot be undone.

Revision ID: 20261129_hk7095_daily_rcpt
Revises: 20261129_hk7195_alpaca_qty
Create Date: 2026-11-29
"""

# expand-contract: contract-step 7095

from collections.abc import Sequence

from alembic import op

revision: str = "20261129_hk7095_daily_rcpt"
down_revision: str | Sequence[str] | None = "20261129_hk7195_alpaca_qty"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CANDLE_TABLES = ("kr_candles_1d", "us_candles_1d", "crypto_candles_1d")
REVISION_TABLES = tuple(f"{table}_revisions" for table in CANDLE_TABLES)
TRIGGER_FUNCTION = "daily_candle_revisions_reject_mutation"

# Idempotent, and tolerant of a database stamped past the candle migrations.
# The test schema bootstrap reads COLUMN_DDL, TABLE_DDL and GUARD_DDL (one source).
COLUMN_DDL: tuple[str, ...] = tuple(
    statement
    for table in CANDLE_TABLES
    for statement in (
        f"ALTER TABLE IF EXISTS public.{table} "
        "ADD COLUMN IF NOT EXISTS first_received_at TIMESTAMPTZ",
        f"ALTER TABLE IF EXISTS public.{table} "
        "ALTER COLUMN first_received_at SET DEFAULT now()",
    )
)

TABLE_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS public.kr_candles_1d_revisions (
        id BIGSERIAL PRIMARY KEY,
        time TIMESTAMPTZ NOT NULL,
        symbol TEXT NOT NULL,
        venue TEXT NOT NULL,
        prev_open NUMERIC NOT NULL,
        prev_high NUMERIC NOT NULL,
        prev_low NUMERIC NOT NULL,
        prev_close NUMERIC NOT NULL,
        prev_volume NUMERIC NOT NULL,
        prev_value NUMERIC NOT NULL,
        prev_source TEXT NOT NULL,
        prev_ingested_at TIMESTAMPTZ NOT NULL,
        new_open NUMERIC NOT NULL,
        new_high NUMERIC NOT NULL,
        new_low NUMERIC NOT NULL,
        new_close NUMERIC NOT NULL,
        new_volume NUMERIC NOT NULL,
        new_value NUMERIC NOT NULL,
        new_source TEXT NOT NULL,
        observed_at TIMESTAMPTZ NOT NULL,
        batch_id TEXT NOT NULL CHECK (btrim(batch_id) <> ''),
        kind TEXT NOT NULL CHECK (kind IN ('change', 'confirmation')),
        CONSTRAINT ck_kr_candles_1d_revisions_confirmation CHECK (
            kind <> 'confirmation' OR (
            prev_open, prev_high, prev_low, prev_close, prev_volume,
            prev_value, prev_source
            ) IS NOT DISTINCT FROM (
            new_open, new_high, new_low, new_close, new_volume,
            new_value, new_source
            )
        )
    )""",
    """CREATE TABLE IF NOT EXISTS public.us_candles_1d_revisions (
        id BIGSERIAL PRIMARY KEY,
        time TIMESTAMPTZ NOT NULL,
        symbol TEXT NOT NULL,
        exchange TEXT NOT NULL,
        prev_open NUMERIC NOT NULL,
        prev_high NUMERIC NOT NULL,
        prev_low NUMERIC NOT NULL,
        prev_close NUMERIC NOT NULL,
        prev_adj_close NUMERIC,
        prev_volume NUMERIC NOT NULL,
        prev_value NUMERIC NOT NULL,
        prev_source TEXT NOT NULL,
        prev_ingested_at TIMESTAMPTZ NOT NULL,
        new_open NUMERIC NOT NULL,
        new_high NUMERIC NOT NULL,
        new_low NUMERIC NOT NULL,
        new_close NUMERIC NOT NULL,
        new_adj_close NUMERIC,
        new_volume NUMERIC NOT NULL,
        new_value NUMERIC NOT NULL,
        new_source TEXT NOT NULL,
        observed_at TIMESTAMPTZ NOT NULL,
        batch_id TEXT NOT NULL CHECK (btrim(batch_id) <> ''),
        kind TEXT NOT NULL CHECK (kind IN ('change', 'confirmation')),
        CONSTRAINT ck_us_candles_1d_revisions_confirmation CHECK (
            kind <> 'confirmation' OR (
            prev_open, prev_high, prev_low, prev_close, prev_adj_close,
            prev_volume, prev_value, prev_source
            ) IS NOT DISTINCT FROM (
            new_open, new_high, new_low, new_close, new_adj_close,
            new_volume, new_value, new_source
            )
        )
    )""",
    """CREATE TABLE IF NOT EXISTS public.crypto_candles_1d_revisions (
        id BIGSERIAL PRIMARY KEY,
        instrument_id BIGINT NOT NULL,
        time TIMESTAMPTZ NOT NULL,
        prev_open NUMERIC NOT NULL,
        prev_high NUMERIC NOT NULL,
        prev_low NUMERIC NOT NULL,
        prev_close NUMERIC NOT NULL,
        prev_base_volume NUMERIC NOT NULL,
        prev_quote_volume NUMERIC,
        prev_is_closed BOOLEAN NOT NULL,
        prev_source TEXT NOT NULL,
        prev_ingested_at TIMESTAMPTZ NOT NULL,
        new_open NUMERIC NOT NULL,
        new_high NUMERIC NOT NULL,
        new_low NUMERIC NOT NULL,
        new_close NUMERIC NOT NULL,
        new_base_volume NUMERIC NOT NULL,
        new_quote_volume NUMERIC,
        new_is_closed BOOLEAN NOT NULL,
        new_source TEXT NOT NULL,
        observed_at TIMESTAMPTZ NOT NULL,
        batch_id TEXT NOT NULL CHECK (btrim(batch_id) <> ''),
        kind TEXT NOT NULL CHECK (kind IN ('change', 'confirmation')),
        CONSTRAINT ck_crypto_candles_1d_revisions_confirmation CHECK (
            kind <> 'confirmation' OR (
            prev_open, prev_high, prev_low, prev_close, prev_base_volume,
            prev_quote_volume, prev_is_closed, prev_source
            ) IS NOT DISTINCT FROM (
            new_open, new_high, new_low, new_close, new_base_volume,
            new_quote_volume, new_is_closed, new_source
            )
        )
    )""",
    "CREATE INDEX IF NOT EXISTS ix_kr_candles_1d_revisions_bar "
    "ON public.kr_candles_1d_revisions (symbol, time, venue, id)",
    "CREATE INDEX IF NOT EXISTS ix_us_candles_1d_revisions_bar "
    "ON public.us_candles_1d_revisions (symbol, time, exchange, id)",
    "CREATE INDEX IF NOT EXISTS ix_crypto_candles_1d_revisions_bar "
    "ON public.crypto_candles_1d_revisions (instrument_id, time, id)",
)

GUARD_DDL: tuple[str, ...] = (
    f"""CREATE OR REPLACE FUNCTION public.{TRIGGER_FUNCTION}()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '% is append-only', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END
    $$""",
    *(
        statement
        for table in REVISION_TABLES
        for statement in (
            f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON public.{table}",
            f"CREATE TRIGGER trg_{table}_append_only BEFORE UPDATE OR DELETE "
            f"ON public.{table} FOR EACH ROW "
            f"EXECUTE FUNCTION public.{TRIGGER_FUNCTION}()",
            f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON public.{table}",
            f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE "
            f"ON public.{table} FOR EACH STATEMENT "
            f"EXECUTE FUNCTION public.{TRIGGER_FUNCTION}()",
        )
    ),
)

# Stage-4 role may not exist in development or CI databases.
GRANT_DDL: tuple[str, ...] = tuple(
    f"""DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
    GRANT SELECT, INSERT ON public.{table} TO at_app;
    GRANT USAGE, SELECT ON SEQUENCE public.{table}_id_seq TO at_app;
    END IF; END $$"""
    for table in REVISION_TABLES
)


def upgrade() -> None:
    # expand-contract: contract-step 7095
    for statement in COLUMN_DDL:
        op.execute(statement)
    # expand-contract: contract-step 7095
    for statement in TABLE_DDL:
        op.execute(statement)
    # expand-contract: contract-step 7095
    for statement in GUARD_DDL:
        op.execute(statement)
    # expand-contract: contract-step 7095
    for statement in GRANT_DDL:
        op.execute(statement)


def downgrade() -> None:
    # Refuse before dropping anything: revisions and first receipts are evidence
    # that cannot be rebuilt. A missing table or column holds none (nested IF:
    # plpgsql plans a whole condition at once).
    for table in REVISION_TABLES:
        # expand-contract: contract-step 7095
        op.execute(
            f"""DO $$ BEGIN
            IF to_regclass('public.{table}') IS NOT NULL THEN
                LOCK TABLE public.{table} IN ACCESS EXCLUSIVE MODE;
                IF EXISTS (SELECT 1 FROM public.{table}) THEN
                    RAISE EXCEPTION 'refusing to downgrade: {table} contains revisions';
                END IF;
            END IF;
            END $$"""
        )
    for table in CANDLE_TABLES:
        # expand-contract: contract-step 7095
        op.execute(
            f"""DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = '{table}'
                  AND column_name = 'first_received_at'
            ) THEN
                LOCK TABLE public.{table} IN ACCESS EXCLUSIVE MODE;
                IF EXISTS (
                    SELECT 1 FROM public.{table} WHERE first_received_at IS NOT NULL
                ) THEN
                    RAISE EXCEPTION
                        'refusing to downgrade: {table} contains first receipt times';
                END IF;
            END IF;
            END $$"""
        )
    for table in REVISION_TABLES:
        # expand-contract: contract-step 7095
        op.execute(f"DROP TABLE IF EXISTS public.{table}")
    # expand-contract: contract-step 7095
    op.execute(f"DROP FUNCTION IF EXISTS public.{TRIGGER_FUNCTION}()")
    for table in CANDLE_TABLES:
        # expand-contract: contract-step 7095
        op.execute(
            f"ALTER TABLE IF EXISTS public.{table} "
            "DROP COLUMN IF EXISTS first_received_at"
        )
