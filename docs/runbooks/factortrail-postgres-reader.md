# Factortrail PostgreSQL reader provisioning (hk 7788)

The Factortrail board uses the NOLOGIN group `at_factortrail_reader` and the
dedicated login `factortrail_board_login`. Provision credentials outside this
repository. The login must have no other role memberships or database grants.

## Provision before the migration

An administrator provisions the group and login before running Alembic under
`at_migration_owner`. This role has `NOCREATEROLE`; if the group or dedicated
login is absent, the migration warns and skips all reader ACL changes. The
following is idempotent and refuses role-name collisions with unsafe
attributes:

```sql
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_factortrail_reader'
    ) THEN
        CREATE ROLE at_factortrail_reader NOLOGIN NOINHERIT NOSUPERUSER
            NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    ELSIF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'at_factortrail_reader'
          AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb OR rolcreaterole
               OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'at_factortrail_reader has unsafe role attributes';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'factortrail_board_login'
    ) THEN
        CREATE ROLE factortrail_board_login LOGIN INHERIT NOSUPERUSER NOCREATEDB
            NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    ELSIF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'factortrail_board_login'
          AND (NOT rolcanlogin OR NOT rolinherit OR rolsuper OR rolcreatedb
               OR rolcreaterole OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'factortrail_board_login has unsafe role attributes';
    END IF;
END $$;

GRANT CONNECT ON DATABASE auto_trader TO factortrail_board_login;
```

Do not grant the group to the login yet. Apply the `20261201_hk7788_ft_reader`
migration first so the group has its approved read grants before the login
inherits it.

If this revision already ran while the group or login was absent, provisioning
it later does not cause Alembic to replay the revision. Render the
parent-to-revision range and have an authorized object owner apply only the
generated grant DO block; keep the Alembic version record intact:

```sh
uv run alembic upgrade --sql 20261201_hk7786_scoring_holdings:20261201_hk7788_ft_reader > /tmp/factortrail-reader-grants.sql
```

Review the block before applying it. It grants schema USAGE on `public`,
`research`, and `review`, table SELECT on the explicit board inputs, and
column SELECT on `crypto_instruments.id`, `.venue`, and `.venue_symbol`.
It must not grant writes or sequence access.

## hk 9610 모의 증거 및 freshness 권한 복구

hk 7788이 역할 부재로 reader grants를 건너뛴 경우, 먼저 두 역할을 준비하고
hk 7788의 reader grant 블록을 재생해 `review` schema `USAGE`를 포함한 기본
권한을 복구한다. 다음으로 hk 9610 블록을 적용한다. 각 migration 범위를
따로 렌더링하고 권한이 있는 객체 소유자가 해당 reader ACL `DO` 블록만 적용한다.
Alembic version record는 그대로 둔다.

```sh
uv run alembic upgrade --sql 20261201_hk7786_scoring_holdings:20261201_hk7788_ft_reader > /tmp/hk7788-factortrail-reader-grants.sql
uv run alembic upgrade --sql 20261221_hk9590_reader_grants:20261221_hk9610_mock_grants > /tmp/hk9610-factortrail-reader-grants.sql
```

hk 9610은 `review.mock_strategy_orders`, `review.zone_ladder_mock_candidates`,
`public.krx_official_daily_market_completions`에만 table SELECT를 준다. hk 7788
복구가 필요한 경우 hk 9610보다 먼저 적용한다. hk 9610만 건너뛴 경우에는 두 번째
범위만 재생한다. 로그인 membership을 설정한 뒤 `factortrail_board_login`으로
접속해 `review` schema `USAGE`와 세 표의 SELECT를 확인한다.

```sql
SELECT has_schema_privilege(session_user, 'review', 'USAGE') AS can_use_review;
SELECT table_name,
       has_table_privilege(session_user, table_name, 'SELECT') AS can_select
FROM (VALUES
    ('review.mock_strategy_orders'),
    ('review.zone_ladder_mock_candidates'),
    ('public.krx_official_daily_market_completions')
) AS approved(table_name)
ORDER BY table_name;
```

보드 활성화 전 schema USAGE와 세 table SELECT가 모두 참인지 확인한다.

## Recover hk 8203 mover reader grants

The hk 8203 migration `20261202_hk8203_mover_grants` grants `SELECT` on six
mover and daily-close tables only when both `at_factortrail_reader` and
`factortrail_board_login` exist. If either was absent when it ran, provision
both roles, then render only that revision's range and have an authorized
object owner apply its grant DO block. Keep the Alembic version record intact:

```sh
uv run alembic upgrade --sql 20261202_hk8063_reduce_intent:20261202_hk8203_mover_grants > /tmp/factortrail-mover-grants.sql
```

Review the block before applying it. It grants table SELECT on
`public.invest_momentum_event_snapshots`, `public.invest_momentum_event_runs`,
`public.kr_candles_1d`, `public.krx_official_daily`, `public.us_candles_1d`,
and `public.symbol_sectors`. It grants no write, sequence, schema, or future-table
access. The schema USAGE it relies on comes from hk 7788 and is not repeated.
Do not replay the hk 7788 grant block to recover these tables.

## Recover hk 7826 Toss reader grants

The hk 7788 grant block has a closed table allowlist and intentionally does
not include Toss tables. The hk 7826 migration grants `SELECT` on its seven
Toss tables only when both `at_factortrail_reader` and
`factortrail_board_login` exist. If either role was absent when either
migration ran, provision both roles first, then recover grants in this order:

1. If hk 7788's reader grants were skipped, render
   `20261201_hk7786_scoring_holdings:20261201_hk7788_ft_reader` and apply only
   its original reader grant DO block. Its approved list remains unchanged.
2. Render
   `20261201_hk7868_hold_drop:20261201_hk7826_toss_flow` and apply only the
   hk 7826 reader grant DO blocks for these seven tables:
   `research.toss_investor_ranking_snapshots`,
   `research.toss_investor_ranking_rows`,
   `research.toss_sector_tree_versions`, `research.toss_sectors`,
   `research.toss_sector_members`,
   `research.toss_sector_ranking_snapshots`, and
   `research.toss_sector_ranking_rows`.

Do not replay the hk 7788 grant block after applying hk 7826. Its historical
closed allowlist is intentionally not expanded; the hk 7826 blocks are the
approved recovery path for the added tables. Keep Alembic's version record
intact and verify the effective login permissions using the checks below.

## Bind and verify the login before activation

After the grants exist, an administrator binds the dedicated login with
inherit-only membership, and the login retains its explicit database CONNECT:

```sql
GRANT at_factortrail_reader TO factortrail_board_login
    WITH ADMIN FALSE, INHERIT TRUE, SET FALSE;
```

Before enabling the board, verify by connecting as `factortrail_board_login`:

```sql
SELECT session_user, current_user,
       has_database_privilege(session_user, current_database(), 'CONNECT') AS can_connect;

SELECT parent.rolname AS granted_role, m.admin_option, m.inherit_option, m.set_option
FROM pg_catalog.pg_auth_members m
JOIN pg_catalog.pg_roles parent ON parent.oid = m.roleid
JOIN pg_catalog.pg_roles member ON member.oid = m.member
WHERE member.rolname = session_user;

WITH approved(table_name) AS (
    VALUES
        ('review.candidate_scoring_runs'),
        ('research.kr_candles_1m'),
        ('research.us_candles_1m'),
        ('public.crypto_candles_1m'),
        ('public.market_events'),
        ('public.market_event_values'),
        ('public.kr_symbol_universe'),
        ('public.us_symbol_universe'),
        ('public.upbit_symbol_universe')
)
SELECT table_name,
       has_table_privilege(session_user, table_name, 'SELECT') AS can_select,
       has_table_privilege(session_user, table_name, 'INSERT') AS can_insert,
       has_table_privilege(session_user, table_name, 'UPDATE') AS can_update,
       has_table_privilege(session_user, table_name, 'DELETE') AS can_delete,
       has_table_privilege(session_user, table_name, 'TRUNCATE') AS can_truncate,
       has_table_privilege(session_user, table_name, 'REFERENCES') AS can_reference,
       has_table_privilege(session_user, table_name, 'TRIGGER') AS can_trigger
FROM approved
ORDER BY table_name;

SELECT
    has_column_privilege(session_user, 'public.crypto_instruments', 'id', 'SELECT')
        AS can_read_instrument_id,
    has_column_privilege(session_user, 'public.crypto_instruments', 'venue', 'SELECT')
        AS can_read_instrument_venue,
    has_column_privilege(session_user, 'public.crypto_instruments', 'venue_symbol', 'SELECT')
        AS can_read_instrument_symbol;

SELECT n.nspname AS schema_name, c.relname AS table_name
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND (
      has_table_privilege(session_user, c.oid, 'INSERT')
      OR has_any_column_privilege(session_user, c.oid, 'INSERT')
      OR has_table_privilege(session_user, c.oid, 'UPDATE')
      OR has_any_column_privilege(session_user, c.oid, 'UPDATE')
      OR has_table_privilege(session_user, c.oid, 'DELETE')
      OR has_table_privilege(session_user, c.oid, 'TRUNCATE')
      OR has_table_privilege(session_user, c.oid, 'REFERENCES')
      OR has_any_column_privilege(session_user, c.oid, 'REFERENCES')
      OR has_table_privilege(session_user, c.oid, 'TRIGGER')
  );

SELECT n.nspname AS schema_name, c.relname AS table_name
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND (n.nspname || '.' || c.relname) NOT IN (
      'review.candidate_scoring_runs',
      'research.kr_candles_1m',
      'research.us_candles_1m',
      'public.crypto_candles_1m',
      'public.market_events',
      'public.market_event_values',
      'public.kr_symbol_universe',
      'public.us_symbol_universe',
      'public.upbit_symbol_universe',
      'public.crypto_instruments'
  )
  AND (has_table_privilege(session_user, c.oid, 'SELECT')
       OR has_any_column_privilege(session_user, c.oid, 'SELECT'));

SELECT a.attname AS extra_crypto_identity_column
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
WHERE n.nspname = 'public' AND c.relname = 'crypto_instruments'
  AND a.attnum > 0 AND NOT a.attisdropped
  AND a.attname NOT IN ('id', 'venue', 'venue_symbol')
  AND has_column_privilege(session_user, c.oid, a.attnum, 'SELECT');

SELECT n.nspname AS schema_with_create
FROM pg_catalog.pg_namespace n
WHERE has_schema_privilege(session_user, n.oid, 'CREATE');

SELECT n.nspname AS schema_name, c.relname AS sequence_name
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'S'
  AND (has_sequence_privilege(session_user, c.oid, 'SELECT')
       OR has_sequence_privilege(session_user, c.oid, 'USAGE')
       OR has_sequence_privilege(session_user, c.oid, 'UPDATE'));
```

The membership query must return only `at_factortrail_reader` with
`admin_option=false`, `inherit_option=true`, and `set_option=false`. The
approved tables must all show `can_select=true` and all write columns false;
the crypto identity columns must all be readable. The table-write, unlisted
table SELECT, extra crypto column, schema CREATE, and sequence queries must
return zero rows. If any membership or privilege is unexpected, do not enable
the board; remove the excess grant through its owning migration or database
administrator and repeat verification.
