# barlab PostgreSQL writer provisioning (hk 8967)

barlab (a public research repository that runs on the desktop) computes the
memory-heavy batch KR signals itself and writes the results to pi PostgreSQL.
It reads through `at_barlab_reader` / `barlab_reader_login` (see
`barlab-postgres-reader.md`) and writes through the NOLOGIN group
`at_barlab_writer` and the dedicated login `barlab_writer_login`. barlab uses
two DSNs — `AT_PI_READ_DSN` for the reader login and `AT_PI_WRITE_DSN` for the
writer login — and each login inherits exactly one group: the writer login must
be a member of `at_barlab_writer` only, never `at_barlab_reader`, and the
reader login stays a member of `at_barlab_reader` only. The password lives in
Infisical, never in this repository, a command line or a chat.

The writer can `SELECT` and `INSERT` only `public.kr_signal_definitions`,
`public.kr_signal_runs` and `public.kr_signal_events`, plus `USAGE, SELECT` on
their identity sequences. Revision `20261214_hk9031_barlab_rating` adds
`SELECT, INSERT` on `public.kr_market_temperature` and `public.technical_rating`
(neither table has a sequence). Revision `20261214_hk9036_barlab_swing` adds
`SELECT, INSERT` on `public.kr_swing_signals`, `public.kr_swing_outcomes`,
`public.kr_swing_entries` and `public.kr_swing_sessions`, plus `USAGE, SELECT`
on `public.kr_swing_signals_id_seq` and `public.kr_swing_outcomes_id_seq` (the
other two tables have no sequence). The tables' insert-only triggers still
reject UPDATE, DELETE and TRUNCATE for every role, so stored rows and
`first_captured_at` cannot be rewritten through this login.
`public.kr_signal_provisional` and every other table stay unwritable.

hk 9044 adds `SELECT, INSERT` on `public.daily_indicators`,
`public.kr_screener_runs`, `public.kr_screener_rows`, `public.kr_grade_runs`
and `public.kr_grade_rows`. These five tables have no identity or serial
columns, so no sequence grants are needed. `public.daily_indicators` already
has reader `SELECT`; the same revision gives `at_barlab_reader` `SELECT` on the
four KR screener and grade tables when both the group and `barlab_reader_login`
exist.

hk 9044에서는 `public.daily_indicators`, `public.kr_screener_runs`,
`public.kr_screener_rows`, `public.kr_grade_runs`, `public.kr_grade_rows`에
`SELECT, INSERT`만 추가합니다. 다섯 표에는 identity 또는 serial 열이 없어
시퀀스 권한은 필요하지 않습니다. `public.daily_indicators`는 reader 권한이
이미 있으므로 같은 revision은 `at_barlab_reader` 그룹과 `barlab_reader_login`이
모두 있을 때 KR screener 및 grade 네 표에만 `SELECT`를 추가합니다.

Connect for the administrator steps (PostgreSQL runs in the `at-pg` container
on pi, port 25432):

```sh
ssh pi
sudo docker exec -it -u postgres at-pg psql -p 25432 -d auto_trader
```

hk 9058 adds `public.invest_screener_snapshots`. This is the first barlab
writer `UPDATE` grant: the table is an upsert table by design with five-session
retention, unlike the append-only result tables. Writer `UPDATE` is limited to
`latest_close`, `prev_close`, `change_amount`, `change_rate`,
`consecutive_up_days`, `week_change_rate`, `closes_window`, `daily_volume`,
`daily_turnover`, `market_cap`, `market_cap_source`, `market_cap_snapshot_date`,
`support_price`, `support_kind`, `support_strength`, `dist_to_support_pct`,
`support_computed_at`, `source`, `computed_at` and `updated_at`. Writer also gets
`SELECT, INSERT` and `USAGE, SELECT` on `public.invest_screener_snapshots_id_seq`;
the reader gets `SELECT`. A `BEFORE INSERT OR UPDATE` trigger
(`trg_invest_screener_snapshots_future_date`) rejects `snapshot_date` after the
current Asia/Seoul date for every writer (SQLSTATE `23514`); downgrade drops the
trigger and function. Deletes and retention pruning remain in AT.

hk 9058은 `public.invest_screener_snapshots`를 추가합니다. 이 표는 최근 5개
세션을 유지하는 업서트 표이므로 barlab writer에 `UPDATE`를 부여하는 첫
사례이며 append-only 결과 표와 다릅니다. writer의 `UPDATE`는 다음 계산
결과 열에만 적용됩니다: `latest_close`, `prev_close`, `change_amount`,
`change_rate`, `consecutive_up_days`, `week_change_rate`, `closes_window`,
`daily_volume`, `daily_turnover`, `market_cap`, `market_cap_source`,
`market_cap_snapshot_date`, `support_price`, `support_kind`,
`support_strength`, `dist_to_support_pct`, `support_computed_at`, `source`,
`computed_at`, `updated_at`. writer는 표 `SELECT, INSERT`와 ID 시퀀스의
`USAGE, SELECT`를 가지며 reader에는 `SELECT`만 부여합니다. 삭제와 보관
정리는 AT가 계속 담당합니다. `BEFORE INSERT OR UPDATE` 트리거
(`trg_invest_screener_snapshots_future_date`)가 모든 writer의 현재 Asia/Seoul
날짜 이후 `snapshot_date`를 거부하며(SQLSTATE `23514`), downgrade는 트리거와
함수를 제거합니다.

## 1. Create the group and login

Do this before the migration. The migration creates no role: the production
runner `at_migration_owner` has `NOCREATEROLE`. The block is idempotent and
refuses a role-name collision with unsafe attributes:

```sql
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_barlab_writer'
    ) THEN
        CREATE ROLE at_barlab_writer NOLOGIN NOINHERIT NOSUPERUSER
            NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    ELSIF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'at_barlab_writer'
          AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb OR rolcreaterole
               OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'at_barlab_writer has unsafe role attributes';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'barlab_writer_login'
    ) THEN
        CREATE ROLE barlab_writer_login LOGIN INHERIT NOSUPERUSER NOCREATEDB
            NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    ELSIF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'barlab_writer_login'
          AND (NOT rolcanlogin OR NOT rolinherit OR rolsuper OR rolcreatedb
               OR rolcreaterole OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'barlab_writer_login has unsafe role attributes';
    END IF;
END $$;

GRANT CONNECT ON DATABASE auto_trader TO barlab_writer_login;
```

Set the password from Infisical at the psql prompt. `\password` hashes it on the
client, so the plaintext reaches neither the server log nor shell history:

```text
SHOW password_encryption;
\password barlab_writer_login
```

`SHOW` must return `scram-sha-256` before the password is set; an md5 verifier
fails against the `scram-sha-256` `pg_hba` line below.

Do not grant the group to the login yet.

## 2. Apply the migration

Apply `20261214_hk8967_barlab_writer` through the normal migration step.

If the revision already ran while the group was absent, it warned
`barlab writer grants skipped` and Alembic will not run it again. Render its
range and have an authorized object owner apply only the generated grant DO
block; keep the Alembic version record intact:

```sh
uv run alembic upgrade --sql 20261213_hk8716_research_public:20261214_hk8967_barlab_writer > /tmp/barlab-writer-grants.sql
```

The rating-table revision `20261214_hk9031_barlab_rating` follows the same
rule. If it ran while the group was absent, render and apply only its grant
block for `20261214_hk9005_barlab_pub:20261214_hk9031_barlab_rating`.
The KR swing revision `20261214_hk9036_barlab_swing` follows the same rule;
render its grant block for
`20261214_hk9031_barlab_rating:20261214_hk9036_barlab_swing`.
Revision `20261215_hk9044_barlab_grants` follows the same conditional role
checks for both writer and reader; render its grant block for
`20261214_hk9039_barlab_swingread:20261215_hk9044_barlab_grants`.

Review the block before applying it. It grants schema `USAGE` on `public`
(the `20261214_hk8967_barlab_writer` block only), `SELECT, INSERT` on the
approved tables (the three signal tables, the two rating tables, four KR swing
tables, `public.daily_indicators`, two KR screener tables and two KR grade
tables) and `USAGE, SELECT` on the five identity sequences, with no
update, delete, truncate, schema-wide or default privilege.

Revision `20261215_hk9058_barlab_snaps` follows the same conditional role
checks; render its grant block for
`20261215_hk9050_barlab_input:20261215_hk9058_barlab_snaps`.

## 3. Bind the login

After the grants exist:

```sql
GRANT at_barlab_writer TO barlab_writer_login
    WITH ADMIN FALSE, INHERIT TRUE, SET FALSE;
```

## 4. Allow the desktop address in pg_hba

Find the file with `SHOW hba_file;`. Add one line for this login only, with the
desktop's tailnet IPv4 address as a `/32`. Keep it above any broader line that
would match the same connection:

```text
host    auto_trader    barlab_writer_login    <desktop-tailnet-ipv4>/32    scram-sha-256
```

Then reload and confirm the file parsed. The second query must return no rows:

```sql
SELECT pg_reload_conf();
SELECT line_number, error FROM pg_catalog.pg_hba_file_rules WHERE error IS NOT NULL;
```

## 5. Verify before barlab uses it

As the administrator, `\dp` on each approved table (the three signal tables,
the two rating tables, four KR swing tables, `public.daily_indicators`, two KR
screener tables and two KR grade tables) must show `at_barlab_writer=ar/...` — `r` for SELECT, `a` for INSERT — and no
`w`, `d` or other letter for that group. `\du barlab_writer_login` must show no
special attribute.

Then connect from the desktop as `barlab_writer_login` (psql prompts for the
password):

```sh
psql "host=<pi-tailnet-address> port=25432 dbname=auto_trader user=barlab_writer_login"
```

UPDATE and DELETE must be refused even though INSERT is allowed. Both
statements match no row, so they change nothing even if a grant is wrong, and
both must fail with `permission denied`:

```sql
UPDATE public.kr_signal_runs SET counts = counts WHERE false;
DELETE FROM public.kr_signal_events WHERE false;
```

Check membership. It must return only `at_barlab_writer` with
`admin_option=false`, `inherit_option=true` and `set_option=false`:

```sql
SELECT parent.rolname AS granted_role, m.admin_option, m.inherit_option, m.set_option
FROM pg_catalog.pg_auth_members m
JOIN pg_catalog.pg_roles parent ON parent.oid = m.roleid
JOIN pg_catalog.pg_roles member ON member.oid = m.member
WHERE member.rolname = session_user;
```

The queries below leave out the PostgreSQL and TimescaleDB system schemas,
because `PUBLIC` holds grants there. The first compares what the login can
write with the approved list. It must return no rows. The one accepted
exception is a relation that `PUBLIC` can already write (record it before
going on):

```sql
WITH approved(name) AS (
    VALUES
        ('public.kr_signal_definitions'),
        ('public.kr_signal_runs'),
        ('public.kr_signal_events'),
        ('public.kr_market_temperature'),
        ('public.technical_rating'),
        ('public.kr_swing_signals'),
        ('public.kr_swing_outcomes'),
        ('public.kr_swing_entries'),
        ('public.kr_swing_sessions')
),
insertable AS (
    SELECT n.nspname || '.' || c.relname AS name
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
      AND n.nspname !~ '^(pg_|information_schema$|_?timescaledb_)'
      AND (has_table_privilege(session_user, c.oid, 'INSERT')
           OR has_any_column_privilege(session_user, c.oid, 'INSERT'))
)
SELECT COALESCE(a.name, i.name) AS relation,
       CASE WHEN i.name IS NULL THEN 'approved but not insertable'
            ELSE 'insertable but not approved' END AS problem
FROM approved a
FULL JOIN insertable i ON i.name = a.name
WHERE a.name IS NULL OR i.name IS NULL
ORDER BY 1;
```

The SELECT scope must stay inside the same nine tables (plus anything
`PUBLIC` can already read — record any such exception):

```sql
WITH approved(name) AS (
    VALUES
        ('public.kr_signal_definitions'),
        ('public.kr_signal_runs'),
        ('public.kr_signal_events'),
        ('public.kr_market_temperature'),
        ('public.technical_rating'),
        ('public.kr_swing_signals'),
        ('public.kr_swing_outcomes'),
        ('public.kr_swing_entries'),
        ('public.kr_swing_sessions')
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

The next queries find update/delete/truncate/reference/trigger privileges,
sequence privileges outside the five approved identity sequences
(`public.kr_signal_definitions_id_seq`, `public.kr_signal_runs_id_seq`,
`public.kr_signal_events_id_seq`, `public.kr_swing_signals_id_seq`,
`public.kr_swing_outcomes_id_seq`), and schema-create privileges. The first
must return no rows; the sequence audit must return exactly those five
sequences with `can_use=true`, `can_read=true` and `can_update=false`; the
schema check must return no rows:

```sql
SELECT n.nspname AS schema_name, c.relname AS relation_name
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND n.nspname !~ '^(pg_|information_schema$|_?timescaledb_)'
  AND (
      has_table_privilege(session_user, c.oid, 'UPDATE')
      OR has_any_column_privilege(session_user, c.oid, 'UPDATE')
      OR has_table_privilege(session_user, c.oid, 'DELETE')
      OR has_table_privilege(session_user, c.oid, 'TRUNCATE')
      OR has_table_privilege(session_user, c.oid, 'REFERENCES')
      OR has_any_column_privilege(session_user, c.oid, 'REFERENCES')
      OR has_table_privilege(session_user, c.oid, 'TRIGGER')
  );

SELECT n.nspname || '.' || c.relname AS sequence_name,
       has_sequence_privilege(session_user, c.oid, 'USAGE') AS can_use,
       has_sequence_privilege(session_user, c.oid, 'SELECT') AS can_read,
       has_sequence_privilege(session_user, c.oid, 'UPDATE') AS can_update
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'S'
  AND n.nspname !~ '^(pg_|information_schema$|_?timescaledb_)'
  AND (has_sequence_privilege(session_user, c.oid, 'USAGE')
       OR has_sequence_privilege(session_user, c.oid, 'SELECT')
       OR has_sequence_privilege(session_user, c.oid, 'UPDATE'))
ORDER BY 1;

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

Remove the `pg_hba` line and reload, run this revision's downgrade first (it
revokes the table, sequence and schema grants), then revoke the membership.
The migration never drops the group — the production runner cannot — so a
database administrator drops it after the membership and CONNECT are gone and
no dependent privileges remain:

```sql
REVOKE at_barlab_writer FROM barlab_writer_login;
REVOKE CONNECT ON DATABASE auto_trader FROM barlab_writer_login;
DROP ROLE at_barlab_writer;
```
