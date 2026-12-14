"""Move operationally read research tables to public (hk 8716).

The live system and the board read these tables, so they belong to ``public``;
``research`` keeps backtest and experiment data. ``ALTER TABLE ... SET SCHEMA``
keeps data, indexes, constraints, triggers, owned sequences, grants and the
TimescaleDB hypertable. Each moved table leaves a same-name view in ``research``
so that readers and writers that still use the old name keep working.

The view is automatically updatable and ``security_invoker``: INSERT ... ON
CONFLICT ... RETURNING and INSERT ... SELECT run against the base table with the
caller's own privileges, so the writer role keeps exactly the grants it had.

``research.tradingview_alerts`` is the one exception: the previous application
image inserts through ``ON CONFLICT ON CONSTRAINT uq_tradingview_alerts_signal_id``
and a view cannot carry a named constraint, so its compat object is a real table
with that constraint plus a BEFORE INSERT trigger that forwards each unseen
``signal_id`` into ``public.tradingview_alerts``. Every stored row is already in
public, so dropping the compat table on removal loses nothing.
"""

# expand-contract: contract-step 8716

from alembic import op

revision = "20261213_hk8716_research_public"
down_revision = "20261214_hk8926_spot_pilot"
branch_labels = None
depends_on = None

# Order does not matter for the move; foreign keys follow the table OID.
# writer = Fillwire inserts into the old name (remove the view after its writer
# switches); reader = Factortrail reads the old name (remove after its read
# switches); app = only this application used the old name (remove once the
# previous application image is no longer a rollback target).
TABLES = (
    ("toss_investor_ranking_snapshots", "writer"),
    ("toss_investor_ranking_rows", "writer"),
    ("toss_sector_tree_versions", "writer"),
    ("toss_sectors", "writer"),
    ("toss_sector_members", "writer"),
    ("toss_sector_ranking_snapshots", "writer"),
    ("toss_sector_ranking_rows", "writer"),
    ("kr_auction_observations", "writer"),
    ("kr_auction_minute_revisions", "writer"),
    ("kr_futures_candles_1m", "writer"),
    ("kr_signal_definitions", "reader"),
    ("kr_signal_runs", "reader"),
    ("kr_signal_events", "reader"),
    ("kr_signal_provisional", "reader"),
    ("kr_swing_signals", "reader"),
    ("kr_swing_outcomes", "reader"),
    ("kr_swing_entries", "app"),
    ("kr_swing_sessions", "app"),
    ("tradingview_alerts", "app"),
    ("tradingview_alert_duplicates", "app"),
    ("us_premarket_forward_signals", "app"),
    ("us_premarket_forward_labels", "app"),
)

# Compat objects that must be a real table, not a view: the previous image's
# ``INSERT INTO research.tradingview_alerts ... ON CONFLICT ON CONSTRAINT
# uq_tradingview_alerts_signal_id`` needs the constraint to exist on the target.
BRIDGED = {"tradingview_alerts"}


def _names_pattern() -> str:
    return "|".join(name for name, _ in TABLES)


def _copy_acl(table: str) -> str:
    # The view gets exactly the relation and column privileges the table has, for
    # the same roles. A role absent from this database has no ACL entry, so the
    # copy is conditional by construction (hard rule 18). No percent signs, so the
    # offline render is the text that runs.
    return f"""
        DO $acl$
        DECLARE
            item record;
            target_role text;
        BEGIN
            FOR item IN
                SELECT a.grantee, a.privilege_type, a.is_grantable
                FROM pg_catalog.pg_class c
                CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) a
                WHERE c.oid = 'public.{table}'::regclass
                  AND a.grantee <> c.relowner
                  AND a.privilege_type IN ('SELECT', 'INSERT', 'UPDATE', 'DELETE')
            LOOP
                target_role := CASE item.grantee WHEN 0 THEN 'PUBLIC'
                    ELSE pg_catalog.quote_ident(pg_catalog.pg_get_userbyid(item.grantee)) END;
                EXECUTE 'GRANT ' || item.privilege_type || ' ON TABLE research.{table} TO '
                    || target_role
                    || CASE WHEN item.is_grantable THEN ' WITH GRANT OPTION' ELSE '' END;
            END LOOP;
            FOR item IN
                SELECT a.attname, x.grantee, x.privilege_type, x.is_grantable
                FROM pg_catalog.pg_attribute a
                CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) x
                WHERE a.attrelid = 'public.{table}'::regclass
                  AND a.attnum > 0 AND NOT a.attisdropped AND a.attacl IS NOT NULL
                  AND x.privilege_type IN ('SELECT', 'INSERT', 'UPDATE')
            LOOP
                target_role := CASE item.grantee WHEN 0 THEN 'PUBLIC'
                    ELSE pg_catalog.quote_ident(pg_catalog.pg_get_userbyid(item.grantee)) END;
                EXECUTE 'GRANT ' || item.privilege_type || ' ('
                    || pg_catalog.quote_ident(item.attname)
                    || ') ON TABLE research.{table} TO ' || target_role
                    || CASE WHEN item.is_grantable THEN ' WITH GRANT OPTION' ELSE '' END;
            END LOOP;
        END
        $acl$
    """


def upgrade() -> None:
    names = ", ".join(f"'{name}'" for name, _ in TABLES)
    # Refuse a half-moved or unexpected layout before touching anything.
    op.execute(f"""
        DO $check$
        DECLARE
            tbl text;
        BEGIN
            FOREACH tbl IN ARRAY ARRAY[{names}] LOOP
                IF NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'research' AND c.relname = tbl
                      AND c.relkind IN ('r', 'p')
                ) THEN
                    RAISE EXCEPTION USING MESSAGE = 'research.' || tbl || ' is not a table';
                END IF;
                IF to_regclass('public.' || pg_catalog.quote_ident(tbl)) IS NOT NULL THEN
                    RAISE EXCEPTION USING MESSAGE = 'public.' || tbl || ' already exists';
                END IF;
            END LOOP;
            -- A function body that names research.<table> would stop working.
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_proc p
                WHERE p.prosrc ~ 'research\\.({_names_pattern()})\\y'
            ) THEN
                RAISE EXCEPTION 'A function body still references a moved research table';
            END IF;
        END
        $check$
    """)
    for name, _kind in TABLES:
        op.execute(f"ALTER TABLE research.{name} SET SCHEMA public")
    for name, _kind in TABLES:
        if name in BRIDGED:
            continue
        op.execute(
            f"CREATE VIEW research.{name} WITH (security_invoker = true) "
            f"AS SELECT * FROM public.{name}"
        )
        op.execute(_copy_acl(name))
    for name in sorted(BRIDGED):
        # A real table keeps the old image's ON CONFLICT ON CONSTRAINT insert
        # shape working; the trigger forwards unseen signal_ids into public.
        op.execute(
            f"CREATE TABLE research.{name} (LIKE public.{name} INCLUDING DEFAULTS)"
        )
        op.execute(
            f"ALTER TABLE research.{name} "
            "ADD CONSTRAINT uq_tradingview_alerts_signal_id UNIQUE (signal_id)"
        )
        op.execute(f"""
            CREATE FUNCTION research.bridge_{name}_to_public()
            RETURNS trigger LANGUAGE plpgsql AS $bridge$
            DECLARE forwarded text;
            BEGIN
                INSERT INTO public.{name}
                    (signal_id, strategy, strategy_version, symbol, timeframe,
                     bar_close, side, price, alert_fired_at, received_at)
                VALUES (NEW.signal_id, NEW.strategy, NEW.strategy_version,
                        NEW.symbol, NEW.timeframe, NEW.bar_close, NEW.side,
                        NEW.price, NEW.alert_fired_at, NEW.received_at)
                ON CONFLICT (signal_id) DO NOTHING
                RETURNING signal_id INTO forwarded;
                IF forwarded IS NULL THEN
                    RETURN NULL;
                END IF;
                RETURN NEW;
            END
            $bridge$
        """)
        op.execute(
            f"CREATE TRIGGER bridge_{name}_to_public BEFORE INSERT "
            f"ON research.{name} FOR EACH ROW "
            f"EXECUTE FUNCTION research.bridge_{name}_to_public()"
        )
        op.execute(
            f"CREATE TRIGGER trg_{name}_insert_only BEFORE UPDATE OR DELETE "
            f"ON research.{name} FOR EACH ROW "
            "EXECUTE FUNCTION public.tradingview_alerts_reject_mutation()"
        )
        op.execute(
            f"CREATE TRIGGER trg_{name}_no_truncate BEFORE TRUNCATE "
            f"ON research.{name} FOR EACH STATEMENT "
            "EXECUTE FUNCTION public.tradingview_alerts_reject_mutation()"
        )
        op.execute(_copy_acl(name))


def downgrade() -> None:
    view_names = ", ".join(f"'{name}'" for name, _ in TABLES if name not in BRIDGED)
    all_names = ", ".join(f"'{name}'" for name, _ in TABLES)
    # Only a compat view over the moved table may be dropped; the bridged
    # compat table is dropped by name below — every row it holds is already in
    # public (the bridge inserted it before the row was stored).
    op.execute(f"""
        DO $check$
        DECLARE
            tbl text;
        BEGIN
            FOREACH tbl IN ARRAY ARRAY[{view_names}] LOOP
                IF NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'research' AND c.relname = tbl
                      AND c.relkind = 'v'
                ) THEN
                    RAISE EXCEPTION USING MESSAGE = 'research.' || tbl || ' is not the compatibility view';
                END IF;
            END LOOP;
            FOREACH tbl IN ARRAY ARRAY[{all_names}] LOOP
                IF NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = tbl
                      AND c.relkind IN ('r', 'p')
                ) THEN
                    RAISE EXCEPTION USING MESSAGE = 'public.' || tbl || ' is not a table';
                END IF;
            END LOOP;
        END
        $check$
    """)
    for name in sorted(BRIDGED):
        op.execute(f"DROP TABLE research.{name}")
        op.execute(f"DROP FUNCTION research.bridge_{name}_to_public()")
    for name, _kind in reversed(TABLES):
        if name in BRIDGED:
            continue
        op.execute(f"DROP VIEW research.{name}")
    for name, _kind in reversed(TABLES):
        op.execute(f"ALTER TABLE public.{name} SET SCHEMA research")
