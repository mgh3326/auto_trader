"""Grant read-only access to public, research, and review tables."""

# expand-contract: contract-step 8374
from alembic import op

revision = "20261204_hk8374_rr"
down_revision = "20261204_hk8274_final_fill"
branch_labels = None
depends_on = None

ROLE = "at_research_reader"
LOGIN_ROLE = "research_reader_login"
SCHEMAS = ("public", "research", "review")

RESEARCH_TABLES = (
    "backtest_pairs",
    "backtest_runs",
    "bithumb_market_observations",
    "bithumb_private_observations",
    "canonical_market_snapshots",
    "dbsec_mini_futures_day_quotes",
    "dbsec_mini_futures_night_events",
    "evaluation_configs",
    "evaluation_epochs",
    "evaluation_scorecards",
    "evaluation_verdicts",
    "kr_auction_minute_revisions",
    "kr_auction_observations",
    "kr_candle_promotion_conflicts",
    "kr_candle_promotion_watermark",
    "kr_candles_1m",
    "kr_candles_1m_toss",
    "kr_candles_5m",
    "kr_candles_5m_toss",
    "kr_candles_15m",
    "kr_candles_15m_toss",
    "kr_candles_30m",
    "kr_candles_30m_toss",
    "kr_candles_1h",
    "kr_candles_1h_toss",
    "kr_futures_candles_1m",
    "kr_rsi_5m",
    "kr_swing_entries",
    "kr_swing_outcomes",
    "kr_swing_sessions",
    "kr_swing_signals",
    "paper_cohort_decisions",
    "paper_cohort_run_claims",
    "paper_cohort_target_reservations",
    "paper_cohort_terminal_fences",
    "paper_cohort_venue_intents",
    "paper_run_order_links",
    "paper_validation_cohort_assignments",
    "paper_validation_cohorts",
    "paper_validation_postmortem_reviews",
    "paper_validation_state_transitions",
    "promotion_candidates",
    "strategy_experiments",
    "strategy_hypothesis_drafts",
    "strategy_learning_events",
    "sync_jobs",
    "toss_investor_ranking_rows",
    "toss_investor_ranking_snapshots",
    "toss_sector_members",
    "toss_sector_ranking_rows",
    "toss_sector_ranking_snapshots",
    "toss_sector_tree_versions",
    "toss_sectors",
    "tradingview_alert_duplicates",
    "tradingview_alerts",
    "upbit_shadow_candidates",
    "upbit_shadow_virtual_trades",
    "upbit_squeeze_shadow_bars",
    "upbit_squeeze_shadow_outcomes",
    "upbit_squeeze_shadow_source_checks",
    "us_candles_1m",
    "us_candles_5m",
    "us_candles_15m",
    "us_candles_30m",
    "us_candles_1h",
    "us_premarket_forward_labels",
    "us_premarket_forward_signals",
)
PUBLIC_TABLES = (
    "crypto_candles_1d",
    "crypto_candles_1d_revisions",
    "crypto_candles_1m",
    "crypto_instruments",
    "invest_momentum_event_runs",
    "invest_momentum_event_snapshots",
    "invest_screener_snapshots",
    "investor_flow_snapshots",
    "kr_candles_1d",
    "kr_candles_1d_revisions",
    "kr_candles_1m",
    "kr_symbol_universe",
    "krx_official_daily",
    "level_plan_batches",
    "level_plans",
    "market_event_ingestion_partitions",
    "market_event_revisions",
    "market_event_sources",
    "market_event_values",
    "market_events",
    "market_valuation_snapshots",
    "news_articles",
    "research_reports",
    "symbol_news_relevance",
    "symbol_sectors",
    "upbit_symbol_universe",
    "us_candles_1d",
    "us_candles_1d_revisions",
    "us_candles_1m",
    "us_symbol_universe",
)
REVIEW_TABLES = (
    "account_value_snapshots",
    "candidate_scoring_attempts",
    "candidate_scoring_holdings",
    "candidate_scoring_runs",
)
TABLES = (
    tuple(f"research.{table}" for table in RESEARCH_TABLES)
    + tuple(f"public.{table}" for table in PUBLIC_TABLES)
    + tuple(f"review.{table}" for table in REVIEW_TABLES)
)


def _table_grants(*, grant: bool) -> str:
    statements = []
    for table in TABLES:
        if grant:
            statements.append(f"""
                IF pg_catalog.to_regclass('{table}') IS NULL THEN
                    RAISE WARNING 'Research reader table skipped: {table} is absent';
                ELSIF EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_roles owner ON owner.oid = c.relowner
                    WHERE c.oid = pg_catalog.to_regclass('{table}')
                      AND owner.rolname = 'nhplug_security_owner'
                ) THEN
                    RAISE WARNING 'Research reader table skipped: {table} is security-owned';
                ELSIF pg_catalog.has_table_privilege(
                    current_user, '{table}', 'SELECT WITH GRANT OPTION'
                ) THEN
                    GRANT SELECT ON TABLE {table} TO {ROLE};
                ELSE
                    RAISE WARNING 'Research reader table skipped: no grant option on {table}';
                END IF;
            """)
        else:
            statements.append(f"""
                IF pg_catalog.to_regclass('{table}') IS NOT NULL
                   AND pg_catalog.has_table_privilege(
                       current_user, '{table}', 'SELECT WITH GRANT OPTION'
                   ) THEN
                    REVOKE SELECT ON TABLE {table} FROM {ROLE};
                ELSIF pg_catalog.to_regclass('{table}') IS NOT NULL THEN
                    RAISE WARNING 'Research reader ACL not revoked: no grant option on {table}';
                END IF;
            """)
    return "\n".join(statements)


def _schema_grants(*, grant: bool) -> str:
    statements = []
    for schema in SCHEMAS:
        if grant:
            statements.append(f"""
                IF pg_catalog.to_regnamespace('{schema}') IS NULL THEN
                    RAISE WARNING 'Research reader schema skipped: {schema} is absent';
                ELSIF pg_catalog.has_schema_privilege(
                    current_user, '{schema}', 'USAGE WITH GRANT OPTION'
                ) THEN
                    GRANT USAGE ON SCHEMA {schema} TO {ROLE};
                ELSE
                    RAISE WARNING 'Research reader schema skipped: no grant option on {schema}';
                END IF;
            """)
        else:
            statements.append(f"""
                IF pg_catalog.to_regnamespace('{schema}') IS NOT NULL
                   AND pg_catalog.has_schema_privilege(
                       current_user, '{schema}', 'USAGE WITH GRANT OPTION'
                   ) THEN
                    REVOKE USAGE ON SCHEMA {schema} FROM {ROLE};
                ELSIF pg_catalog.to_regnamespace('{schema}') IS NOT NULL THEN
                    RAISE WARNING 'Research reader schema ACL not revoked: no grant option on {schema}';
                END IF;
            """)
    return "\n".join(statements)


def _effective_login_holders(*, exclude_reader_login: bool) -> str:
    reader_login_filter = (
        f"AND login.rolname <> '{LOGIN_ROLE}'" if exclude_reader_login else ""
    )
    return f"""
        EXISTS (
            SELECT 1
            FROM pg_catalog.pg_roles login
            JOIN pg_catalog.pg_roles reader ON reader.rolname = '{ROLE}'
            WHERE login.rolcanlogin
              AND NOT login.rolsuper
              {reader_login_filter}
              AND (
                  pg_catalog.pg_has_role(login.oid, reader.oid, 'USAGE')
                  OR pg_catalog.pg_has_role(login.oid, reader.oid, 'SET')
              )
        )
    """


def _unexpected_reader_acl() -> str:
    table_values = ", ".join(
        f"('{table.split('.', 1)[0]}', '{table.split('.', 1)[1]}')" for table in TABLES
    )
    reader_oid = f"(SELECT oid FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}')"
    return f"""
        EXISTS (
            SELECT 1 FROM (
                SELECT acl.grantee
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) acl
                WHERE acl.grantee = {reader_oid}
                  AND NOT (
                      c.relkind IN ('r', 'p', 'v', 'm', 'f')
                      AND (n.nspname, c.relname) IN (VALUES {table_values})
                      AND acl.privilege_type = 'SELECT'
                      AND NOT acl.is_grantable
                  )
                UNION ALL
                SELECT acl.grantee
                FROM pg_catalog.pg_attribute a
                CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) acl
                WHERE acl.grantee = {reader_oid}
                UNION ALL
                SELECT acl.grantee
                FROM pg_catalog.pg_namespace n
                CROSS JOIN LATERAL pg_catalog.aclexplode(n.nspacl) acl
                WHERE acl.grantee = {reader_oid}
                  AND NOT (
                      n.nspname IN ('public', 'research', 'review')
                      AND acl.privilege_type = 'USAGE'
                      AND NOT acl.is_grantable
                  )
                UNION ALL
                SELECT acl.grantee
                FROM pg_catalog.pg_proc p
                CROSS JOIN LATERAL pg_catalog.aclexplode(p.proacl) acl
                WHERE acl.grantee = {reader_oid}
                UNION ALL
                SELECT acl.grantee
                FROM pg_catalog.pg_default_acl d
                CROSS JOIN LATERAL pg_catalog.aclexplode(d.defaclacl) acl
                WHERE acl.grantee = {reader_oid}
                UNION ALL
                SELECT acl.grantee
                FROM pg_catalog.pg_database d
                CROSS JOIN LATERAL pg_catalog.aclexplode(d.datacl) acl
                WHERE acl.grantee = {reader_oid}
                UNION ALL
                SELECT acl.grantee
                FROM pg_catalog.pg_type t
                CROSS JOIN LATERAL pg_catalog.aclexplode(t.typacl) acl
                WHERE acl.grantee = {reader_oid}
                UNION ALL
                SELECT acl.grantee
                FROM pg_catalog.pg_language l
                CROSS JOIN LATERAL pg_catalog.aclexplode(l.lanacl) acl
                WHERE acl.grantee = {reader_oid}
                UNION ALL
                SELECT acl.grantee
                FROM pg_catalog.pg_largeobject_metadata l
                CROSS JOIN LATERAL pg_catalog.aclexplode(l.lomacl) acl
                WHERE acl.grantee = {reader_oid}
                UNION ALL
                SELECT acl.grantee
                FROM pg_catalog.pg_foreign_data_wrapper f
                CROSS JOIN LATERAL pg_catalog.aclexplode(f.fdwacl) acl
                WHERE acl.grantee = {reader_oid}
                UNION ALL
                SELECT acl.grantee
                FROM pg_catalog.pg_foreign_server s
                CROSS JOIN LATERAL pg_catalog.aclexplode(s.srvacl) acl
                WHERE acl.grantee = {reader_oid}
                UNION ALL
                SELECT acl.grantee
                FROM pg_catalog.pg_tablespace t
                CROSS JOIN LATERAL pg_catalog.aclexplode(t.spcacl) acl
                WHERE acl.grantee = {reader_oid}
                UNION ALL
                SELECT acl.grantee
                FROM pg_catalog.pg_parameter_acl p
                CROSS JOIN LATERAL pg_catalog.aclexplode(p.paracl) acl
                WHERE acl.grantee = {reader_oid}
            ) existing_acl
        )
    """


def _acl(*, grant: bool) -> None:
    if grant:
        role_bootstrap = f"""
            IF NOT EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                IF EXISTS (
                    SELECT 1 FROM pg_catalog.pg_roles
                    WHERE rolname = current_user AND (rolsuper OR rolcreaterole)
                ) THEN
                    CREATE ROLE {ROLE} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB
                        NOCREATEROLE NOREPLICATION NOBYPASSRLS;
                ELSE
                    RAISE WARNING 'Research reader grants skipped: cannot create {ROLE}';
                    RETURN;
                END IF;
            END IF;
        """
        final_sql = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles
                WHERE rolname = '{ROLE}'
                  AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
                       OR rolcreaterole OR rolreplication OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION '{ROLE} must be a NOLOGIN NOINHERIT unprivileged group';
            END IF;
            IF EXISTS (
                SELECT 1
                FROM pg_catalog.pg_shdepend dependency
                WHERE dependency.refclassid = 'pg_catalog.pg_authid'::regclass
                  AND dependency.refobjid = (
                      SELECT oid FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
                  )
                  AND dependency.deptype = 'o'
            ) THEN
                RAISE EXCEPTION '{ROLE} must not own database objects';
            END IF;
            IF {_unexpected_reader_acl()} THEN
                RAISE EXCEPTION '{ROLE} has pre-existing ACLs outside the approved read-only set';
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_auth_members m
                JOIN pg_catalog.pg_roles granted ON granted.oid = m.roleid
                WHERE m.member = (
                    SELECT oid FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
                )
            ) THEN
                RAISE EXCEPTION '{ROLE} must not inherit another role';
            END IF;
            IF {_effective_login_holders(exclude_reader_login=True)} THEN
                RAISE EXCEPTION 'Unexpected login role already holds {ROLE} privileges';
            END IF;
            IF EXISTS (
                SELECT 1
                FROM pg_catalog.pg_auth_members membership
                JOIN pg_catalog.pg_roles login ON login.oid = membership.roleid
                WHERE login.rolname = '{LOGIN_ROLE}'
                  AND (membership.inherit_option OR membership.set_option)
            ) THEN
                RAISE EXCEPTION 'Another role already holds {LOGIN_ROLE} privileges';
            END IF;
            IF EXISTS (
                SELECT 1
                FROM pg_catalog.pg_roles login
                JOIN pg_catalog.pg_roles parent ON parent.oid <> login.oid
                JOIN pg_catalog.pg_roles reader ON reader.rolname = '{ROLE}'
                WHERE login.rolname = '{LOGIN_ROLE}'
                  AND login.rolcanlogin
                  AND NOT login.rolsuper
                  AND parent.oid <> reader.oid
                  AND (
                      pg_catalog.pg_has_role(login.oid, parent.oid, 'USAGE')
                      OR pg_catalog.pg_has_role(login.oid, parent.oid, 'SET')
                  )
            ) THEN
                RAISE EXCEPTION '{LOGIN_ROLE} must not inherit or SET any role outside {ROLE}';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{LOGIN_ROLE}'
            ) THEN
                RAISE WARNING 'Research reader grants skipped: {LOGIN_ROLE} is absent';
                RETURN;
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles
                WHERE rolname = '{LOGIN_ROLE}'
                  AND (NOT rolcanlogin OR NOT rolinherit OR rolsuper OR rolcreatedb
                       OR rolcreaterole OR rolreplication OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION '{LOGIN_ROLE} has unsafe role attributes';
            END IF;
            {_schema_grants(grant=True)}
            {_table_grants(grant=True)}
        """
    else:
        role_bootstrap = ""
        final_sql = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                IF {_effective_login_holders(exclude_reader_login=False)} THEN
                    RAISE EXCEPTION 'Cannot downgrade {ROLE}: a login role holds reader privileges';
                END IF;

                {_table_grants(grant=False)}
                {_schema_grants(grant=False)}
                IF EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_roles actor
                    JOIN pg_catalog.pg_roles reader ON reader.rolname = '{ROLE}'
                    WHERE actor.rolname = current_user
                      AND actor.rolsuper
                      AND NOT EXISTS (
                          SELECT 1 FROM pg_catalog.pg_auth_members membership
                          WHERE membership.roleid = reader.oid
                      )
                ) OR EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_roles actor
                    JOIN pg_catalog.pg_roles reader ON reader.rolname = '{ROLE}'
                    JOIN pg_catalog.pg_auth_members membership
                      ON membership.roleid = reader.oid AND membership.member = actor.oid
                    WHERE actor.rolname = current_user
                      AND actor.rolcreaterole
                      AND membership.admin_option
                      AND NOT EXISTS (
                          SELECT 1 FROM pg_catalog.pg_auth_members other_membership
                          WHERE other_membership.roleid = reader.oid
                      )
                ) THEN
                    BEGIN
                        DROP ROLE {ROLE};
                    EXCEPTION
                        WHEN insufficient_privilege OR dependent_objects_still_exist THEN
                            RAISE WARNING 'Research reader ACLs revoked; DBA must drop {ROLE}';
                    END;
                ELSE
                    RAISE WARNING 'Research reader ACLs revoked; DBA must drop {ROLE}';
                END IF;
            END IF;
        """

    op.execute(f"""
        DO $$
        BEGIN
            {role_bootstrap}
            {final_sql}
        END $$;
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
