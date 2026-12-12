"""Retire the research equity minute bridge and preserve its input history."""

# expand-contract: contract-step 8723

from alembic import op

revision = "20261214_hk8723_retire_bridge"
down_revision = "20261214_hk8865_ft_minute_grants"
branch_labels = None
depends_on = None

MARKETS = (("kr", "venue", "session_date_kst"), ("us", "exchange", "session_date"))
BUCKETS = ("5m", "15m", "30m", "1h")
RETIRED_SUFFIX = "_retired_8723"

# Count child inserts as well as parent inserts. TimescaleDB routes writes
# into chunks, whose statistics can advance while the hypertable's stay flat.
_INSERT_COUNTS = """
    WITH RECURSIVE relations(market, oid) AS (
        SELECT market, oid FROM (VALUES
            ('kr', kr_table::oid),
            ('us', us_table::oid)
        ) AS parents(market, oid) WHERE oid IS NOT NULL
        UNION
        SELECT rel.market, child.inhrelid
        FROM relations rel JOIN pg_catalog.pg_inherits child ON child.inhparent = rel.oid
    )
    SELECT coalesce(sum(stats.n_tup_ins) FILTER (WHERE rel.market = 'kr'), 0),
           coalesce(sum(stats.n_tup_ins) FILTER (WHERE rel.market = 'us'), 0)
    INTO {kr}, {us}
    FROM relations rel
    LEFT JOIN pg_catalog.pg_stat_user_tables stats ON stats.relid = rel.oid;
"""


def _observe_and_lock() -> None:
    before = _INSERT_COUNTS.format(kr="kr_before", us="us_before")
    after = _INSERT_COUNTS.format(kr="kr_after", us="us_after")
    locks = "\n".join(
        f"""
            IF {market}_table IS NOT NULL THEN
                LOCK TABLE research.{market}_candles_1m IN ACCESS EXCLUSIVE MODE;
            END IF;
        """
        for market, _, _ in MARKETS
    )
    receipts = "\n".join(
        f"""
            IF {market}_table IS NOT NULL THEN
                IF EXISTS (SELECT 1 FROM research.{market}_candles_1m
                           WHERE retrieved_at > now() - INTERVAL '30 minutes') THEN
                    RAISE EXCEPTION 'Research minute receipt in the last 30 minutes: {market}';
                END IF;
            END IF;
        """
        for market, _, _ in MARKETS
    )
    op.execute(f"""
        DO $observe$
        DECLARE
            kr_table regclass := to_regclass('research.kr_candles_1m');
            us_table regclass := to_regclass('research.us_candles_1m');
            kr_before numeric;
            us_before numeric;
            kr_after numeric;
            us_after numeric;
        BEGIN
            -- Some migration-chain fixtures start from ORM metadata.
            IF kr_table IS NULL AND us_table IS NULL THEN
                RETURN;
            END IF;
            IF current_setting('track_counts') <> 'on' THEN
                RAISE EXCEPTION 'Cannot observe research minute INSERT counters with track_counts off';
            END IF;

            PERFORM pg_catalog.pg_stat_clear_snapshot();
            {before}
            PERFORM pg_catalog.pg_sleep(120);
            {locks}
            PERFORM pg_catalog.pg_stat_clear_snapshot();
            {after}
            IF kr_after > kr_before OR us_after > us_before THEN
                RAISE EXCEPTION 'Research minute INSERT counter increased during observation';
            END IF;

            {receipts}
        EXCEPTION WHEN lock_not_available THEN
            RAISE EXCEPTION 'Timed out locking research minute tables for hk 8723'
                USING ERRCODE = '55P03';
        END
        $observe$;
    """)


def _rename_caggs_sql(market: str, *, restore: bool) -> str:
    statements = []
    for bucket in BUCKETS:
        name = f"{market}_candles_{bucket}"
        retired = name + RETIRED_SUFFIX
        source, target = (retired, name) if restore else (name, retired)
        statements.append(
            f"ALTER MATERIALIZED VIEW IF EXISTS research.{source} RENAME TO {target};"
        )
    return "\n".join(statements)


def _writer_acl_sql(research: str, *, restore: bool) -> str:
    verb, direction = ("GRANT", "TO") if restore else ("REVOKE", "FROM")
    return f"""
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_marketdata_writer') THEN
            {verb} INSERT ON TABLE {research} {direction} at_marketdata_writer;
        END IF;
    """


def _guard_sql(market: str, venue: str, day: str, *, restore: bool) -> str:
    name = f"{market}_candles_1m"
    guard = f"guard_{name}_update"
    research = f"research.{name}"
    # Keep the direct writer fence. Only the old rollback's owner exception
    # consults research; reinstate that exception on downgrade.
    rollback_exception = (
        f"""
            -- The rollback owner can synchronize genuine evidence without changing the chart bar.
            IF NEW.retrieved_at <= OLD.retrieved_at
               AND OLD.batch_id NOT ILIKE '%backfill%'
               AND OLD.batch_id NOT ILIKE 'promote-%'
               AND NEW.batch_id NOT ILIKE '%backfill%'
               AND NEW.batch_id NOT ILIKE 'promote-%'
               AND current_user = (
                   SELECT pg_get_userbyid(proowner)
                   FROM pg_proc
                   WHERE oid = 'public.{guard}()'::regprocedure
               )
               AND EXISTS (
                   SELECT 1 FROM {research} r
                   WHERE (r.time_utc, r.symbol, r.venue) = (NEW.time, NEW.symbol, NEW.{venue})
                     AND (r.{day}, r.session_segment, r.source, r.retrieved_at, r.batch_id)
                         IS NOT DISTINCT FROM
                         (NEW.{day}, NEW.session_segment, NEW.source, NEW.retrieved_at, NEW.batch_id)
                     AND NEW.receipt_ohlcv = jsonb_build_array(
                         r.open, r.high, r.low, r.close, r.volume, r.value
                     )
               ) THEN
                RETURN NEW;
            END IF;
        """.rstrip()
        if restore
        else ""
    )
    return f"""
    CREATE OR REPLACE FUNCTION public.{guard}() RETURNS trigger
    LANGUAGE plpgsql SET search_path TO pg_catalog
    AS $guard$
    BEGIN
        IF TG_OP = 'INSERT' THEN
            -- The old image can fill a closed cache key without creating receipt evidence.
            IF NEW.batch_id IS NULL AND (
                NEW.time + INTERVAL '1 minute' > statement_timestamp()
                OR NEW.retrieved_at IS NOT NULL
                OR NEW.receipt_ohlcv IS NOT NULL
            ) THEN
                RETURN NULL;
            END IF;
            RETURN NEW;
        END IF;

        IF NEW.retrieved_at IS NOT NULL AND NEW.batch_id IS NOT NULL
           AND NEW.receipt_ohlcv IS NOT NULL
           AND (NEW.time, NEW.symbol, NEW.{venue}, NEW.open, NEW.high,
                NEW.low, NEW.close, NEW.volume, NEW.value)
               IS NOT DISTINCT FROM
               (OLD.time, OLD.symbol, OLD.{venue}, OLD.open, OLD.high,
                OLD.low, OLD.close, OLD.volume, OLD.value) THEN
{rollback_exception}

            IF NOT (OLD.batch_id IS NULL OR (
               (OLD.batch_id ILIKE '%backfill%' OR OLD.batch_id ILIKE 'promote-%')
               AND NEW.batch_id NOT ILIKE '%backfill%'
               AND NEW.batch_id NOT ILIKE 'promote-%'
            )) THEN
                RETURN NULL;
            END IF;

            -- Reconcile an unproven recent chart bar when live evidence arrives.
            -- The pre-cutover historical prefix keeps its original values.
            IF OLD.time >= TIMESTAMPTZ '2026-11-17 00:00+00'
               AND NEW.batch_id NOT ILIKE '%backfill%'
               AND NEW.batch_id NOT ILIKE 'promote-%' THEN
                NEW.open := (NEW.receipt_ohlcv ->> 0)::numeric;
                NEW.high := (NEW.receipt_ohlcv ->> 1)::numeric;
                NEW.low := (NEW.receipt_ohlcv ->> 2)::numeric;
                NEW.close := (NEW.receipt_ohlcv ->> 3)::numeric;
                NEW.volume := (NEW.receipt_ohlcv ->> 4)::numeric;
                NEW.value := (NEW.receipt_ohlcv ->> 5)::numeric;
            END IF;
            RETURN NEW;
        END IF;
        RETURN NULL;
    END;
    $guard$;
    """


def _bridge_sql(market: str, venue: str, day: str) -> str:
    name = f"{market}_candles_1m"
    research = f"research.{name}"
    public = f"public.{name}"
    bridge = f"bridge_{name}_to_public"
    columns = (
        f"time, symbol, {venue}, open, high, low, close, volume, value, "
        f"{day}, session_segment, source, retrieved_at, batch_id"
    )
    conflict = f"""
            ON CONFLICT (time, symbol, {venue}) DO UPDATE SET
                {day} = EXCLUDED.{day}, session_segment = EXCLUDED.session_segment,
                source = EXCLUDED.source, retrieved_at = EXCLUDED.retrieved_at,
                batch_id = EXCLUDED.batch_id,
                receipt_ohlcv = jsonb_build_array(
                    EXCLUDED.open, EXCLUDED.high, EXCLUDED.low,
                    EXCLUDED.close, EXCLUDED.volume, EXCLUDED.value
                )
            WHERE {name}.batch_id IS NULL
               OR (({name}.batch_id ILIKE '%backfill%' OR {name}.batch_id ILIKE 'promote-%')
                   AND EXCLUDED.batch_id NOT ILIKE '%backfill%'
                   AND EXCLUDED.batch_id NOT ILIKE 'promote-%')
    """
    return f"""
    CREATE FUNCTION research.{bridge}() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path TO pg_catalog
    AS $bridge$
    BEGIN
        INSERT INTO {public} ({columns})
        VALUES (
            NEW.time_utc, NEW.symbol, NEW.venue, NEW.open, NEW.high,
            NEW.low, NEW.close, NEW.volume, NEW.value, NEW.{day},
            NEW.session_segment, NEW.source, NEW.retrieved_at, NEW.batch_id
        )
        {conflict};
        RETURN NEW;
    END;
    $bridge$;
    REVOKE ALL ON FUNCTION research.{bridge}() FROM PUBLIC;
    CREATE TRIGGER {bridge} AFTER INSERT ON {research}
        FOR EACH ROW EXECUTE FUNCTION research.{bridge}();
    """


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _observe_and_lock()
    for market, venue, day in MARKETS:
        name = f"{market}_candles_1m"
        research = f"research.{name}"
        bridge = f"bridge_{name}_to_public"
        op.execute(f"""
            DO $retire$
            BEGIN
                IF to_regclass('{research}') IS NOT NULL THEN
                    {_writer_acl_sql(research, restore=False)}
                    IF to_regclass('public.{name}') IS NOT NULL THEN
                        {_guard_sql(market, venue, day, restore=False)}
                        DROP TRIGGER {bridge} ON {research};
                        DROP FUNCTION research.{bridge}();
                    END IF;
                    ALTER TABLE {research} RENAME TO {name}{RETIRED_SUFFIX};
                    {_rename_caggs_sql(market, restore=False)}
                END IF;
            END
            $retire$;
        """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for market, venue, day in MARKETS:
        name = f"{market}_candles_1m"
        research = f"research.{name}"
        op.execute(f"""
            DO $restore$
            BEGIN
                IF to_regclass('{research}{RETIRED_SUFFIX}') IS NOT NULL THEN
                    ALTER TABLE {research}{RETIRED_SUFFIX} RENAME TO {name};
                    {_rename_caggs_sql(market, restore=True)}
                    IF to_regclass('public.{name}') IS NOT NULL THEN
                        {_guard_sql(market, venue, day, restore=True)}
                        {_bridge_sql(market, venue, day)}
                    END IF;
                    {_writer_acl_sql(research, restore=True)}
                END IF;
            END
            $restore$;
        """)
