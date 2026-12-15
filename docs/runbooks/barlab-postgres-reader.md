# barlab PostgreSQL reader provisioning (hk 8897)

barlab (a public research repository that runs on the desktop) reads the stored
market data from pi PostgreSQL over the tailnet. It never writes pi. It uses the
NOLOGIN group `at_barlab_reader` and the dedicated login `barlab_reader_login`.
The password lives in Infisical, never in this repository, a command line or a
chat. The login must have no other role memberships or database grants.

`review.candidate_scoring_runs.payload` and `public.level_plans.inputs` expose
account reference digests, held quantities and cash fields to this login. This is
accepted: they hold no account number or credential. barlab's public reports and
commits must not include account references, held quantities or cash fields, and
barlab's hygiene check blocks them.

Connect for the administrator steps (PostgreSQL runs in the `at-pg` container on
pi, port 25432):

```sh
ssh pi
sudo docker exec -it -u postgres at-pg psql -p 25432 -d auto_trader
```

## 1. Create the group and login

Do this before the migration. The migration creates no role: the production
runner `at_migration_owner` has `NOCREATEROLE`. The block is idempotent and
refuses a role-name collision with unsafe attributes:

```sql
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_barlab_reader'
    ) THEN
        CREATE ROLE at_barlab_reader NOLOGIN NOINHERIT NOSUPERUSER
            NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    ELSIF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'at_barlab_reader'
          AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb OR rolcreaterole
               OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'at_barlab_reader has unsafe role attributes';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'barlab_reader_login'
    ) THEN
        CREATE ROLE barlab_reader_login LOGIN INHERIT NOSUPERUSER NOCREATEDB
            NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    ELSIF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'barlab_reader_login'
          AND (NOT rolcanlogin OR NOT rolinherit OR rolsuper OR rolcreatedb
               OR rolcreaterole OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'barlab_reader_login has unsafe role attributes';
    END IF;
END $$;

GRANT CONNECT ON DATABASE auto_trader TO barlab_reader_login;
```

Set the password from Infisical at the psql prompt. `\password` hashes it on the
client, so the plaintext reaches neither the server log nor shell history:

```text
SHOW password_encryption;
\password barlab_reader_login
```

`SHOW` must return `scram-sha-256` before the password is set; an md5 verifier
fails against the `scram-sha-256` `pg_hba` line below.

Do not grant the group to the login yet.

## 2. Apply the migration

Apply `20261213_hk8897_barlab_reader`, `20261214_hk9005_barlab_pub`,
`20261214_hk9039_barlab_swingread`, `20261215_hk9044_barlab_grants` and
`20261215_hk9050_barlab_input` through the normal migration step.

일반 마이그레이션 절차로 `20261213_hk8897_barlab_reader`,
`20261214_hk9005_barlab_pub`, `20261214_hk9039_barlab_swingread`,
`20261215_hk9044_barlab_grants`, `20261215_hk9050_barlab_input`을 적용한다.

If the revision already ran while the group or login was absent, it warned
`barlab reader grants skipped` and Alembic will not run it again. Render its
range and have an authorized object owner apply only the generated grant DO
block; keep the Alembic version record intact:

```sh
uv run alembic upgrade --sql 20261213_hk8874_minute_src:20261213_hk8897_barlab_reader > /tmp/barlab-reader-grants.sql
```

Review the block before applying it. It grants schema `USAGE` on `public`,
`research` and `review` and `SELECT` on the 41 relations approved by hk 8897 (39
tables and the two minute evidence views), with no write, sequence or future-table
grant.

`20261214_hk9005_barlab_pub` adds `SELECT` on seven public relations and no
schema `USAGE`: the Toss investor and sector ranking tables (`public`, moved by
hk 8716) and the KR signal tables `public.kr_signal_definitions`,
`public.kr_signal_runs` and `public.kr_signal_events`. The research views of the
ranking tables are security-invoker, so a reader of those views needs these base
grants too. If that revision was also skipped, render and apply its block the
same way:

```sh
uv run alembic upgrade --sql 20261214_hk8998_cov_grant:20261214_hk9005_barlab_pub > /tmp/barlab-public-grants.sql
```

`20261214_hk9039_barlab_swingread` adds `SELECT` on the four KR swing tables
`public.kr_swing_signals`, `public.kr_swing_outcomes`, `public.kr_swing_entries`
and `public.kr_swing_sessions`, which barlab reads for `--compare` and label
(hk 8971). If that revision was also skipped, render and apply its block the
same way:

```sh
uv run alembic upgrade --sql 20261214_hk9036_barlab_swing:20261214_hk9039_barlab_swingread > /tmp/barlab-swing-grants.sql
```

`20261215_hk9044_barlab_grants` adds `SELECT` on the four KR screener and grade
result tables. If it was skipped because the reader roles were absent, render and
apply its block the same way:

```sh
uv run alembic upgrade --sql 20261214_hk9039_barlab_swingread:20261215_hk9044_barlab_grants > /tmp/barlab-results-grants.sql
```

`20261215_hk9050_barlab_input` adds `SELECT` on five KR screener input tables:
`public.market_valuation_snapshots`, `public.financial_fundamentals_snapshots`,
`public.financial_statement_confirmations`, `public.collection_observations` and
`public.financial_statement_values`. If it was skipped because the reader roles
were absent, render and apply its block the same way:

```sh
uv run alembic upgrade --sql 20261215_hk9044_barlab_grants:20261215_hk9050_barlab_input > /tmp/barlab-screener-input-grants.sql
```

In total the reader holds `SELECT` on 61 approved relations (59 tables and the
two minute evidence views).

`20261215_hk9044_barlab_grants`는 KR screener 및 grade 결과 네 표에 `SELECT`를
추가한다. reader 역할이 없어 이 마이그레이션을 건너뛴 경우 다음처럼 SQL을
렌더링하고 블록을 적용한다.

```sh
uv run alembic upgrade --sql 20261214_hk9039_barlab_swingread:20261215_hk9044_barlab_grants > /tmp/barlab-results-grants.sql
```

`20261215_hk9050_barlab_input`은 KR screener 입력 다섯 표
`public.market_valuation_snapshots`, `public.financial_fundamentals_snapshots`,
`public.financial_statement_confirmations`, `public.collection_observations`,
`public.financial_statement_values`에 `SELECT`를 추가한다. reader 역할이 없어
건너뛴 경우 다음처럼 SQL을 렌더링하고 블록을 적용한다.

```sh
uv run alembic upgrade --sql 20261215_hk9044_barlab_grants:20261215_hk9050_barlab_input > /tmp/barlab-screener-input-grants.sql
```

이후 reader 권한은 모두 61개 관계(표 59개와 분봉 evidence view 2개)에
`SELECT`를 가진다.

## 3. Bind the login

After the grants exist:

```sql
GRANT at_barlab_reader TO barlab_reader_login
    WITH ADMIN FALSE, INHERIT TRUE, SET FALSE;
```

## 4. Allow the desktop address in pg_hba

Find the file with `SHOW hba_file;`. Add one line for this login only, with the
desktop's tailnet IPv4 address as a `/32`. Keep it above any broader line that
would match the same connection:

```text
host    auto_trader    barlab_reader_login    <desktop-tailnet-ipv4>/32    scram-sha-256
```

Then reload and confirm the file parsed. The second query must return no rows:

```sql
SELECT pg_reload_conf();
SELECT line_number, error FROM pg_catalog.pg_hba_file_rules WHERE error IS NOT NULL;
```

## 5. Verify before barlab uses it

As the administrator, `\dp public.kr_candles_1d` (and any other listed table)
must show `at_barlab_reader=r/...` and no other letter for that group.
`\du barlab_reader_login` must show no special attribute.

Then connect from the desktop as `barlab_reader_login` (psql prompts for the
password):

```sh
psql "host=<pi-tailnet-address> port=25432 dbname=auto_trader user=barlab_reader_login"
```

A write must be refused. Both statements match no row, so they change nothing
even if a grant is wrong, and both must fail with `permission denied`:

```sql
UPDATE public.symbol_sectors SET name_kr = name_kr WHERE false;
DELETE FROM review.candidate_scoring_runs WHERE false;
```

Check membership. It must return only `at_barlab_reader` with
`admin_option=false`, `inherit_option=true` and `set_option=false`:

```sql
SELECT parent.rolname AS granted_role, m.admin_option, m.inherit_option, m.set_option
FROM pg_catalog.pg_auth_members m
JOIN pg_catalog.pg_roles parent ON parent.oid = m.roleid
JOIN pg_catalog.pg_roles member ON member.oid = m.member
WHERE member.rolname = session_user;
```

The queries below leave out the PostgreSQL and TimescaleDB system schemas,
because `PUBLIC` holds grants there (for example `UPDATE` on `pg_settings`).
The first compares what the login can read with the approved list. It must
return no rows. The one accepted exception is a relation that `PUBLIC` can
already read (for example an extension view); record it before going on:

```sql
WITH approved(name) AS (
    VALUES
        ('public.kr_candles_1d'),
        ('public.us_candles_1d'),
        ('public.crypto_candles_1d'),
        ('public.kr_candles_1d_revisions'),
        ('public.us_candles_1d_revisions'),
        ('public.crypto_candles_1d_revisions'),
        ('public.krx_official_daily'),
        ('public.krx_official_daily_market_completions'),
        ('public.kr_candles_1m'),
        ('public.us_candles_1m'),
        ('public.kr_candles_1m_evidence'),
        ('public.us_candles_1m_evidence'),
        ('public.crypto_candles_1m'),
        ('public.crypto_instruments'),
        ('public.kr_symbol_universe'),
        ('public.us_symbol_universe'),
        ('public.upbit_symbol_universe'),
        ('public.symbol_sectors'),
        ('public.market_events'),
        ('public.market_event_values'),
        ('public.market_event_revisions'),
        ('public.kr_market_investor_net'),
        ('public.kr_market_investor_net_revisions'),
        ('public.kr_market_investor_intraday'),
        ('public.investor_flow_snapshots'),
        ('public.kr_short_selling_daily'),
        ('public.kr_securities_lending_daily'),
        ('public.kr_credit_trades_daily'),
        ('public.kr_program_trading_observations'),
        ('public.invest_momentum_event_snapshots'),
        ('public.daily_indicators'),
        ('public.kr_market_temperature'),
        ('public.technical_rating'),
        ('review.candidate_scoring_runs'),
        ('public.level_plan_batches'),
        ('public.level_plans'),
        ('research.kr_rsi_5m'),
        ('research.toss_investor_ranking_snapshots'),
        ('research.toss_investor_ranking_rows'),
        ('research.toss_sector_ranking_snapshots'),
        ('research.toss_sector_ranking_rows'),
        ('public.toss_investor_ranking_snapshots'),
        ('public.toss_investor_ranking_rows'),
        ('public.toss_sector_ranking_snapshots'),
        ('public.toss_sector_ranking_rows'),
        ('public.kr_signal_definitions'),
        ('public.kr_signal_runs'),
        ('public.kr_signal_events'),
        ('public.kr_swing_signals'),
        ('public.kr_swing_outcomes'),
        ('public.kr_swing_entries'),
        ('public.kr_swing_sessions'),
        ('public.kr_screener_runs'),
        ('public.kr_screener_rows'),
        ('public.kr_grade_runs'),
        ('public.kr_grade_rows'),
        ('public.market_valuation_snapshots'),
        ('public.financial_fundamentals_snapshots'),
        ('public.financial_statement_confirmations'),
        ('public.collection_observations'),
        ('public.financial_statement_values')
),
readable AS (
    SELECT n.nspname || '.' || c.relname AS name
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
      AND n.nspname !~ '^(pg_|information_schema$|_?timescaledb_)'
      AND (has_table_privilege(session_user, c.oid, 'SELECT')
           OR has_any_column_privilege(session_user, c.oid, 'SELECT'))
)
SELECT COALESCE(a.name, r.name) AS relation,
       CASE WHEN r.name IS NULL THEN 'approved but not readable'
            ELSE 'readable but not approved' END AS problem
FROM approved a
FULL JOIN readable r ON r.name = a.name
WHERE a.name IS NULL OR r.name IS NULL
ORDER BY 1;
```

The next three find write, sequence and schema-create privileges. Each must
return no rows:

```sql
SELECT n.nspname AS schema_name, c.relname AS relation_name
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND n.nspname !~ '^(pg_|information_schema$|_?timescaledb_)'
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

SELECT n.nspname AS schema_name, c.relname AS sequence_name
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'S'
  AND n.nspname !~ '^(pg_|information_schema$|_?timescaledb_)'
  AND (has_sequence_privilege(session_user, c.oid, 'SELECT')
       OR has_sequence_privilege(session_user, c.oid, 'USAGE')
       OR has_sequence_privilege(session_user, c.oid, 'UPDATE'));

SELECT n.nspname AS schema_with_create
FROM pg_catalog.pg_namespace n
WHERE n.nspname !~ '^pg_temp'
  AND has_schema_privilege(session_user, n.oid, 'CREATE');
```

If any membership or privilege is unexpected, do not give barlab the password;
remove the excess grant through its owning migration or database administrator
and repeat the verification.

## Adding a table

Add it in a new additive migration with an explicit table list, and update this
runbook. Do not grant on a whole schema and do not set default privileges.

## Removal

Remove the `pg_hba` line and reload, then revoke the membership:

```sql
REVOKE at_barlab_reader FROM barlab_reader_login;
REVOKE CONNECT ON DATABASE auto_trader FROM barlab_reader_login;
```
