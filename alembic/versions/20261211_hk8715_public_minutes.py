"""Cut over operational equity minutes to the existing public hypertables."""

# expand-contract: contract-step 8715

from alembic import op

revision = "20261211_hk8715_public_minutes"
down_revision = "20261212_hk8795_alpaca_intent"
branch_labels = None
depends_on = None

MARKETS = (
    (
        "kr",
        "venue",
        "session_date_kst",
        "'KRX_REGULAR', 'KRX_AFTER', 'NXT_PRE', 'NXT_OVERLAP', 'NXT_POST', 'UNKNOWN'",
        "'KIWOOM', 'KIS', 'TOSS', 'UNKNOWN'",
    ),
    (
        "us",
        "exchange",
        "session_date",
        "'US_PRE', 'US_REGULAR', 'US_POST', 'US_DAY', 'UNKNOWN'",
        "'KIS', 'TOSS', 'YAHOO', 'UNKNOWN'",
    ),
)


def upgrade() -> None:
    for market, venue, day, segments, sources in MARKETS:
        name = f"{market}_candles_1m"
        public = f"public.{name}"
        research = f"research.{name}"
        bridge = f"bridge_{name}_to_public"
        columns = (
            f"time, symbol, {venue}, open, high, low, close, volume, value, "
            f"{day}, session_segment, source, retrieved_at, batch_id"
        )
        evidence = f"public.{name}_evidence"
        guard = f"guard_{name}_update"
        prices = ("open", "high", "low", "close", "volume", "value")
        projection = ", ".join(
            f"CASE WHEN receipt_ohlcv IS NULL THEN {column} "
            f"ELSE (receipt_ohlcv ->> {i})::numeric END AS {column}"
            for i, column in enumerate(prices)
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

        # Creating the trigger and copying the gap share a transaction. Block the
        # old writer first so a commit cannot slip between copy and trigger install.
        op.execute(f"""
            DO $cutover$
            BEGIN
                IF to_regclass('{public}') IS NULL THEN
                    IF current_user = 'at_migration_owner' THEN
                        RAISE EXCEPTION 'Missing operational hypertable {public}';
                    END IF;
                    RETURN;
                END IF;

                LOCK TABLE {research} IN SHARE ROW EXCLUSIVE MODE;
                ALTER TABLE {public} ADD COLUMN {day} date;
                ALTER TABLE {public} ADD COLUMN session_segment text;
                ALTER TABLE {public} ADD COLUMN source text;
                ALTER TABLE {public} ADD COLUMN retrieved_at timestamptz;
                ALTER TABLE {public} ADD COLUMN batch_id text;
                ALTER TABLE {public} ADD COLUMN receipt_ohlcv jsonb;
                CREATE VIEW {evidence} AS
                    SELECT time, symbol, {venue}, {projection},
                           {day}, session_segment, source, retrieved_at, batch_id
                    FROM {public};

                CREATE FUNCTION public.{guard}() RETURNS trigger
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
                CREATE TRIGGER {guard} BEFORE INSERT OR UPDATE ON {public}
                    FOR EACH ROW EXECUTE FUNCTION public.{guard}();
                ALTER TABLE {public} ALTER COLUMN value DROP NOT NULL;
                ALTER TABLE {public} ADD CHECK (session_segment IN ({segments}));
                ALTER TABLE {public} ADD CHECK (source IN ({sources}));
                IF '{market}' = 'us' THEN
                    ALTER TABLE public.us_candles_1m DROP CONSTRAINT ck_us_candles_1m_exchange;
                    ALTER TABLE public.us_candles_1m ADD CONSTRAINT ck_us_candles_1m_exchange
                        CHECK (exchange IN ('NASD', 'NYSE', 'AMEX', 'TOSS_INTEGRATED', 'KIS_DAY'));
                    CREATE INDEX ix_us_candles_1m_symbol_time_desc
                        ON public.us_candles_1m (symbol, time DESC);
                END IF;

                CREATE INDEX ix_{name}_session_symbol ON {public} ({day}, symbol);
                CREATE INDEX ix_{name}_source_batch ON {public} (source, batch_id);
                CREATE INDEX ix_{name}_retrieved_at ON {public} (retrieved_at);
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                    GRANT SELECT, INSERT ON {public} TO at_app;
                    GRANT SELECT ON {evidence} TO at_app;
                    GRANT UPDATE ({day}, session_segment, source, retrieved_at, batch_id, receipt_ohlcv)
                        ON {public} TO at_app;
                END IF;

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

                INSERT INTO {public} ({columns})
                SELECT time_utc, symbol, venue, open, high, low, close, volume, value,
                       {day}, session_segment, source, retrieved_at, batch_id
                FROM {research}
                WHERE time_utc >= CURRENT_TIMESTAMP - INTERVAL '90 days'
                {conflict};
            END
            $cutover$;
        """)


def downgrade() -> None:
    for market, _venue, day, _segments, _sources in MARKETS:
        name = f"{market}_candles_1m"
        public = f"public.{name}"
        research = f"research.{name}"
        bridge = f"bridge_{name}_to_public"
        op.execute(f"""
            DO $cutover$
            BEGIN
                IF to_regclass('{public}') IS NULL THEN
                    RETURN;
                END IF;

                LOCK TABLE {research} IN SHARE ROW EXCLUSIVE MODE;
                LOCK TABLE {public} IN ACCESS EXCLUSIVE MODE;
                IF EXISTS (
                    SELECT 1 FROM {public}
                    WHERE {day} IS NOT NULL OR session_segment IS NOT NULL OR source IS NOT NULL
                        OR retrieved_at IS NOT NULL OR batch_id IS NOT NULL OR value IS NULL
                ) THEN
                    RAISE EXCEPTION 'Cannot discard operational receipts from {public}';
                END IF;

                DROP TRIGGER {bridge} ON {research};
                DROP FUNCTION research.{bridge}();
                DROP VIEW public.{name}_evidence;
                DROP TRIGGER guard_{name}_update ON {public};
                DROP FUNCTION public.guard_{name}_update();
                IF '{market}' = 'us' THEN
                    ALTER TABLE public.us_candles_1m DROP CONSTRAINT ck_us_candles_1m_exchange;
                    ALTER TABLE public.us_candles_1m ADD CONSTRAINT ck_us_candles_1m_exchange
                        CHECK (exchange IN ('NASD', 'NYSE', 'AMEX'));
                    DROP INDEX public.ix_us_candles_1m_symbol_time_desc;
                END IF;
                ALTER TABLE {public} ALTER COLUMN value SET NOT NULL;
                ALTER TABLE {public} DROP COLUMN {day}, DROP COLUMN session_segment,
                    DROP COLUMN source, DROP COLUMN retrieved_at, DROP COLUMN batch_id,
                    DROP COLUMN receipt_ohlcv;
            END
            $cutover$;
        """)
