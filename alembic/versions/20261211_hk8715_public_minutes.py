"""Cut over operational equity minutes to the existing public hypertables."""

# expand-contract: contract-step 8715

from alembic import op

revision = "20261211_hk8715_public_minutes"
down_revision = "20261211_hk8674_receipt_idx"
branch_labels = None
depends_on = None

MARKETS = (
    (
        "kr",
        "venue",
        "session_date_kst",
        "2026-11-17 07:40+00",
        "'KRX_REGULAR', 'KRX_AFTER', 'NXT_PRE', 'NXT_OVERLAP', 'NXT_POST', 'UNKNOWN'",
        "'KIWOOM', 'KIS', 'TOSS', 'UNKNOWN'",
    ),
    (
        "us",
        "exchange",
        "session_date",
        "2026-11-30 09:16+00",
        "'US_PRE', 'US_REGULAR', 'US_POST', 'US_DAY', 'UNKNOWN'",
        "'KIS', 'TOSS', 'YAHOO', 'UNKNOWN'",
    ),
)


def upgrade() -> None:
    for market, venue, day, gap, segments, sources in MARKETS:
        name = f"{market}_candles_1m"
        public = f"public.{name}"
        research = f"research.{name}"
        bridge = f"bridge_{name}_to_public"
        columns = (
            f"time, symbol, {venue}, open, high, low, close, volume, value, "
            f"{day}, session_segment, source, retrieved_at, batch_id"
        )
        conflict = f"ON CONFLICT (time, symbol, {venue}) DO NOTHING"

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
                END IF;

                CREATE FUNCTION research.{bridge}() RETURNS trigger
                LANGUAGE plpgsql SECURITY INVOKER SET search_path TO pg_catalog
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
                CREATE TRIGGER {bridge} AFTER INSERT ON {research}
                    FOR EACH ROW EXECUTE FUNCTION research.{bridge}();

                INSERT INTO {public} ({columns})
                SELECT time_utc, symbol, venue, open, high, low, close, volume, value,
                       {day}, session_segment, source, retrieved_at, batch_id
                FROM {research}
                WHERE time_utc >= GREATEST(
                    LEAST((SELECT max(time) FROM {public}), TIMESTAMPTZ '{gap}'),
                    CURRENT_TIMESTAMP - INTERVAL '90 days'
                )
                {conflict};
            END
            $cutover$;
        """)


def downgrade() -> None:
    for market, _venue, day, _gap, _segments, _sources in MARKETS:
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
                IF '{market}' = 'us' THEN
                    ALTER TABLE public.us_candles_1m DROP CONSTRAINT ck_us_candles_1m_exchange;
                    ALTER TABLE public.us_candles_1m ADD CONSTRAINT ck_us_candles_1m_exchange
                        CHECK (exchange IN ('NASD', 'NYSE', 'AMEX'));
                    DROP INDEX public.ix_us_candles_1m_symbol_time_desc;
                END IF;
                ALTER TABLE {public} ALTER COLUMN value SET NOT NULL;
                ALTER TABLE {public} DROP COLUMN {day}, DROP COLUMN session_segment,
                    DROP COLUMN source, DROP COLUMN retrieved_at, DROP COLUMN batch_id;
            END
            $cutover$;
        """)
