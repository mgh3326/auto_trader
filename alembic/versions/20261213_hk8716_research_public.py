"""Move operationally read research tables to public (hk 8716).

The live system and the board read these tables, so they belong to ``public``;
``research`` keeps backtest and experiment data. ``ALTER TABLE ... SET SCHEMA``
keeps data, indexes, constraints, triggers, owned sequences, grants and the
TimescaleDB hypertable. Each moved table leaves a same-name view in ``research``
so that readers and writers that still use the old name keep working.

The view is automatically updatable and ``security_invoker``: INSERT ... ON
CONFLICT ... RETURNING and INSERT ... SELECT run against the base table with the
caller's own privileges, so the writer role keeps exactly the grants it had.
"""

# expand-contract: contract-step 8716

from alembic import op

revision = "20261213_hk8716_research_public"
down_revision = "20261213_hk8847_ft_market_grants"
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
        op.execute(
            f"CREATE VIEW research.{name} WITH (security_invoker = true) "
            f"AS SELECT * FROM public.{name}"
        )
        op.execute(_copy_acl(name))


def downgrade() -> None:
    names = ", ".join(f"'{name}'" for name, _ in TABLES)
    # Only a compat view over the moved table may be dropped.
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
                      AND c.relkind = 'v'
                ) THEN
                    RAISE EXCEPTION USING MESSAGE = 'research.' || tbl || ' is not the compatibility view';
                END IF;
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
    for name, _kind in reversed(TABLES):
        op.execute(f"DROP VIEW research.{name}")
    for name, _kind in reversed(TABLES):
        op.execute(f"ALTER TABLE public.{name} SET SCHEMA research")
