# pi PostgreSQL daily backup and off-host replication

`at-pg-backup.timer` creates PostgreSQL custom-format dumps on the pi at 04:10
KST, then mirrors them to the MacBook server through tailnet. It is a backup
job, not a restore automation: all restores require the rehearsal procedure
below.

pi는 `PG_BACKUP_DIRECTORY`를 env 파일(`/root/at-secrets/.env.pg-backup`)에 설정하므로,
스크립트 기본값(`/var/backups/at-pg`) 변경은 기존 백업을 이동하지 않는다.

## Environment file

Create `/root/at-secrets/.env.pg-backup` on the pi with mode `0600`. Do not put
this file, a database URL, or any credential in the repository.

| Name | Required | Meaning |
| --- | --- | --- |
| `PGHOST` | yes | PostgreSQL host; pi uses `127.0.0.1`. |
| `PGPORT` | yes | PostgreSQL port; pi uses `25432`. |
| `PGUSER` | yes | Backup role name. |
| `PGPASSWORD` or `PGPASSFILE` | deployment-specific | Authentication material; never log its value. |
| `PG_BACKUP_DATABASES` | no | Space-separated database names; default `auto_trader handoffkeep`. Missing databases are warned and skipped. `prefect` is deliberately excluded. |
| `PG_BACKUP_DIRECTORY` | no | pi archive directory; default `/var/backups/at-pg`. |
| `PG_BACKUP_RETENTION_DAYS_LOCAL` | no | Local retention; default `7`. |
| `PG_BACKUP_REMOTE` | yes | Primary MacBook mirror, e.g. `mgh3326@100.73.173.44:/Users/mgh3326/backups/at-pg/`. |
| `PG_BACKUP_REMOTE_SECONDARY` | no | Optional OCI mirror; empty means skipped. |
| `PG_BACKUP_RETENTION_DAYS_REMOTE` | no | Each remote's retention; default `30`. |
| `PG_BACKUP_SSH_KEY` | yes | Dedicated tailnet SSH private-key path, readable only by root. |
| `PG_BACKUP_IMAGE` | no | Docker fallback client image; default `postgres:17`, and must match the server major. |
| `PG_BACKUP_EXCLUDE_TABLE_DATA` | no | Space-separated `schema.table` patterns whose **rows** are left out of the dump (`--exclude-table-data`); definitions stay. Empty keeps the dump whole. One line. Only an exact table or the chunks of one numbered hypertable (`_timescaledb_internal._hyper_<n>_*_chunk`) is accepted; anything wider stops the run. |
| `PG_BACKUP_HC_URL` | no | Healthchecks ping URL. Empty skips the `ExecStartPost` ping. |

The job uses host `pg_dump`/`pg_dumpall` when both exist. Otherwise it uses
`docker run --rm --network host "$PG_BACKUP_IMAGE"`; the report identifies
which client path ran. Dumps use `pg_dump -Fc`, while globals use
`pg_dumpall --globals-only --no-role-passwords`. The latter deliberately does
not export role passwords.

## Install and verify

On the pi, after a reviewed pull of the versioned files:

```bash
PG_BACKUP_DIRECTORY="${PG_BACKUP_DIRECTORY:-/var/backups/at-pg}"
install -d -m 0700 "$PG_BACKUP_DIRECTORY" /root/at-secrets
install -m 0700 deploy/shiftgate/pi/pg-backup.sh /root/at-run/pg-backup.sh
install -m 0644 deploy/shiftgate/pi/at-pg-backup.{service,timer} /etc/systemd/system/
install -m 0600 /dev/null /root/at-secrets/.env.pg-backup
# edit /root/at-secrets/.env.pg-backup without echoing credentials
systemctl daemon-reload
systemctl enable --now at-pg-backup.timer
systemctl list-timers at-pg-backup.timer
```

Before relying on the timer, run one controlled manual backup and inspect only
safe metadata:

```bash
PG_BACKUP_DIRECTORY="${PG_BACKUP_DIRECTORY:-/var/backups/at-pg}"
systemctl start at-pg-backup.service
systemctl status at-pg-backup.service --no-pager
find "$PG_BACKUP_DIRECTORY" -maxdepth 1 -type f -printf '%f %s bytes\n' | sort
sha256sum -c "$PG_BACKUP_DIRECTORY/backup-YYYYMMDD-HHMM.sha256"
```

The mirror is additive `rsync -a`, not `rsync --delete`: the MacBook's 30-day
window is intentionally longer than the pi's seven-day window. Remote retention
is independently enforced by an SSH `find -mtime` cleanup.
If the MacBook is offline (or either configured remote fails), pi dumps and
checksums remain intact, the final report says `status=remote_failed`, and the
job exits `3`. Investigate and rerun manually; do not delete a local archive
to make a failed remote look healthy.

## Capacity and retention

Measure present logical database sizes before choosing storage:

```bash
PG_BACKUP_DIRECTORY="${PG_BACKUP_DIRECTORY:-/var/backups/at-pg}"
psql -h 127.0.0.1 -p 25432 -U "$PGUSER" -d postgres \
  -c "SELECT datname, pg_size_pretty(pg_database_size(datname)) FROM pg_database ORDER BY pg_database_size(datname) DESC;"
du -sh "$PG_BACKUP_DIRECTORY"
```

Observed planning sizes are `auto_trader` about 961 MB plus a small
`handoffkeep`; `prefect` is about 4 GB and remains excluded by default. A rough
upper bound before custom-format compression is daily logical size × 7 on the pi
and × 30 on the MacBook. If `prefect` is explicitly added, budget its roughly
4 GB/day contribution before enabling it. Recheck actual dump sizes after the
first week rather than treating database size as a compression estimate.

## Restore rehearsal (OCI staging only)

Do not restore into pi production. Copy a selected dump and its checksum to
an isolated OCI staging host, validate the checksum, restore into an empty
staging database, then compare row counts to a read-only source query.

```bash
# On the staging host, after copying the selected dump and checksum sidecar:
sha256sum -c backup-YYYYMMDD-HHMM.sha256
createdb auto_trader_restore_rehearsal
pg_restore --exit-on-error --clean --if-exists \
  -d auto_trader_restore_rehearsal auto_trader-YYYYMMDD-HHMM.dump

# On the pi source and OCI staging respectively; save both outputs with the drill.
# `scripts/sql/pg_restore_row_counts.sql` 파일을 pi와 OCI staging 양쪽에서 사용할 수 있게 하고,
# 파일이 있는 저장소 checkout 경로에서 아래 명령을 실행한다.
# 전체 테이블을 읽으므로 원본 쿼리는 한가한 시간에 실행한다.
# 실행 전 첫 실행문이 `SET default_transaction_read_only = on;`인지 확인하고,
# 생성 쿼리의 `ORDER BY` 다음에 문장 종료자 없이 `\gexec`가 오는지 확인한다.
psql -X -At -v ON_ERROR_STOP=1 -h 127.0.0.1 -p 25432 -U "$PGUSER" -d auto_trader \
  -f scripts/sql/pg_restore_row_counts.sql > source-row-counts.txt
psql -X -At -v ON_ERROR_STOP=1 -d auto_trader_restore_rehearsal \
  -f scripts/sql/pg_restore_row_counts.sql > restore-row-counts.txt
```

각 파일에는 행 수 줄이 하나 이상 있어야 한다. 한쪽 파일에만 있는 테이블이 있으면
리허설은 실패다. `PG_BACKUP_EXCLUDE_TABLE_DATA`에 설정한 각 테이블은 복구본에서 0행이어야
하며, 그렇지 않으면 실패다. 덤프 이후에도 원본에는 쓰기가 계속되므로 원본 행 수가 더
많을 수 있다. 원본에 행이 있는 비제외 테이블의 복구 행 수가 0이면 실패다. 계속 증가하는
테이블에서 복구 행 수가 원본보다 많아도 실패다. 청크가 제외된 hypertable은 부모 테이블의
행 수가 복구본에서 0으로 나타난다. 그 밖의 차이는 덤프 시각과 함께 기록하고, 덤프 이후
실제로 기록된 행에 대한 근거로 차이를 모두 대사할 수 있어야 한다. 근거가 없거나 차이를
대사할 수 없으면 실패다. 덤프 시각, 체크섬 결과, 복구 출력, 행 수 차이와 대사 근거를
보관한다. 리허설 증거를 보관한 뒤에만 staging 데이터베이스를 제거한다.

## Client selection

`PG_BACKUP_CLIENT=auto|host|docker` (default `auto`): `docker` pins the containerised `postgres:17` client even when a host `pg_dump` exists — the pi sets `docker` so the client major always matches `PG_BACKUP_IMAGE`.

## Rows left out of the daily dump (hk 11003)

Tables that no longer change are archived once and their rows are left out of
the daily dump. Decision: `dr-10954-1` (646 A). Archive
`at-retired-tables-20261226` (desktop and Drive, `README.md` and checksums
inside); a restore was tested on 2026-12-26.

| Table | Pattern |
|---|---|
| `public.fnguide_{reports,snapshots,values}` | the table name, one pattern each |
| `research.kr_candles_1m_retired_8723` | `_timescaledb_internal._hyper_15_*_chunk` |
| `research.us_candles_1m_retired_8723` | `_timescaledb_internal._hyper_25_*_chunk` |

A hypertable keeps its rows in chunks, so the pattern names the chunks. Read the
hypertable number from `_timescaledb_catalog.hypertable` before adding one.

After a full restore these tables exist but are empty. Load them from the
archive if they are needed. The pi sets the list in
`/srv/at/pg-backup-exclude.env`, which `at-pg-backup.service` loads when it
exists. Empty the value there to make the dump whole
again.
