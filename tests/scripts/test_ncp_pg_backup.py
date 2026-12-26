"""Behavioral contracts for the pi PostgreSQL backup operator script."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKUP = REPO_ROOT / "deploy" / "shiftgate" / "pi" / "pg-backup.sh"


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(0o755)


def _stub_bin(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    _write_executable(
        bin_dir / "pg_dump",
        """#!/usr/bin/env bash
set -Euo pipefail
database="${!#}"
if [[ "$database" == "${MISSING_DATABASE:-}" ]]; then
  printf 'pg_dump: error: database "%s" does not exist\\n' "$database" >&2
  exit 1
fi
output=""
if [[ -n "${PG_DUMP_LOG:-}" ]]; then printf '%s\\n' "$*" >>"$PG_DUMP_LOG"; fi
while (($#)); do
  if [[ "$1" == --file ]]; then output="$2"; shift 2; continue; fi
  shift
done
printf 'dump:%s\\n' "$database" >"$output"
""",
    )
    _write_executable(
        bin_dir / "pg_dumpall",
        """#!/usr/bin/env bash
set -Euo pipefail
printf '%s\\n' '-- globals --'
""",
    )
    _write_executable(
        bin_dir / "rsync",
        """#!/usr/bin/env bash
set -Euo pipefail
[[ "${RSYNC_FAIL:-0}" != 1 ]] || exit 23
source="${@: -2:1}"
mkdir -p "$REMOTE_MIRROR"
cp -a "${source}/." "$REMOTE_MIRROR/"
""",
    )
    _write_executable(
        bin_dir / "ssh",
        """#!/usr/bin/env bash
set -Euo pipefail
[[ "${SSH_FAIL:-0}" != 1 ]] || exit 24
bash -c "${!#}"
""",
    )
    return bin_dir


def _run(tmp_path: Path, **overrides: str) -> subprocess.CompletedProcess[str]:
    backup_dir = tmp_path / "ncp-backups"
    remote_dir = tmp_path / "mac-backups"
    key = tmp_path / "id_pg_backup"
    key.write_text("test key\n")
    key.chmod(0o600)
    env = {
        **os.environ,
        "PATH": f"{_stub_bin(tmp_path)}:{os.environ['PATH']}",
        "PGHOST": "127.0.0.1",
        "PGPORT": "25432",
        "PGUSER": "backup_operator",
        "PGPASSWORD": "test-only-secret",
        "PG_BACKUP_DATABASES": "auto_trader handoffkeep",
        "PG_BACKUP_DIRECTORY": str(backup_dir),
        "PG_BACKUP_REMOTE": f"mgh3326@100.73.173.44:{remote_dir}/",
        "PG_BACKUP_SSH_KEY": str(key),
        "PG_BACKUP_RETENTION_DAYS_LOCAL": "7",
        "PG_BACKUP_RETENTION_DAYS_REMOTE": "30",
        "REMOTE_MIRROR": str(remote_dir),
        **overrides,
    }
    return subprocess.run(
        [str(BACKUP)], check=False, capture_output=True, text=True, env=env
    )


def test_multiple_databases_skip_missing_cleanup_and_mirror(tmp_path: Path) -> None:
    backup_dir = tmp_path / "ncp-backups"
    remote_dir = tmp_path / "mac-backups"
    backup_dir.mkdir()
    expired = backup_dir / "expired.dump"
    expired.write_text("old")
    expired.touch(exist_ok=True)
    # A 10-day-old file must be deleted by the 7-day local retention policy.
    os.utime(expired, (1, 1))
    remote_dir.mkdir()
    remote_expired = remote_dir / "expired-on-mac.dump"
    remote_expired.write_text("old")
    os.utime(remote_expired, (1, 1))

    proc = _run(tmp_path, MISSING_DATABASE="handoffkeep")

    assert proc.returncode == 0, proc.stderr
    assert "database=auto_trader dumped" in proc.stderr
    assert "database=handoffkeep missing; skipped" in proc.stderr
    assert "status=success client=host-pg_dump databases=2" in proc.stderr
    assert not expired.exists(), "retention-removal mutant must turn this red"
    local_names = sorted(path.name for path in backup_dir.iterdir())
    assert len([name for name in local_names if name.endswith(".dump")]) == 1
    assert any(
        name.startswith("globals-") and name.endswith(".sql") for name in local_names
    )
    checksum = next(backup_dir.glob("backup-*.sha256"))
    assert "auto_trader-" in checksum.read_text()
    assert "globals-" in checksum.read_text()
    assert (
        sorted(path.name for path in (tmp_path / "mac-backups").iterdir())
        == local_names
    )
    assert not remote_expired.exists(), "remote find-retention cleanup must run"


def test_remote_failure_keeps_local_dump_and_exits_three(tmp_path: Path) -> None:
    proc = _run(tmp_path, RSYNC_FAIL="1")

    assert proc.returncode == 3, proc.stderr
    assert "status=remote_failed" in proc.stderr
    assert "test-only-secret" not in proc.stderr
    assert list((tmp_path / "ncp-backups").glob("*.dump"))
    assert list((tmp_path / "ncp-backups").glob("*.sha256")), (
        "remote-failure-success mutant must turn this red"
    )


def test_missing_required_environment_fails_closed(tmp_path: Path) -> None:
    proc = _run(tmp_path, PG_BACKUP_REMOTE="")

    assert proc.returncode != 0
    assert "missing required environment variable: PG_BACKUP_REMOTE" in proc.stderr
    assert not (tmp_path / "ncp-backups").exists()


def test_systemd_contract_uses_secret_env_daily_kst_and_optional_healthcheck() -> None:
    service = (
        REPO_ROOT / "deploy" / "shiftgate" / "pi" / "at-pg-backup.service"
    ).read_text()
    timer = (
        REPO_ROOT / "deploy" / "shiftgate" / "pi" / "at-pg-backup.timer"
    ).read_text()
    script = BACKUP.read_text()

    assert "EnvironmentFile=/root/at-secrets/.env.pg-backup" in service
    assert "ExecStart=/root/at-run/pg-backup.sh" in service
    assert "PG_BACKUP_HC_URL" in service
    assert "OnCalendar=*-*-* 04:10:00 Asia/Seoul" in timer
    assert "rsync -a -e" in script
    assert "rsync -a --delete" not in script


def test_docker_fallback_bind_mounts_the_backup_directory(tmp_path: Path) -> None:
    """Without host pg_dump the script runs the client in a container; the
    ``--file`` target lives in the host backup directory, so that directory
    must be bind-mounted at the same path (first run failed otherwise)."""
    stub_bin = _stub_bin(tmp_path)
    # A second PATH directory with docker/rsync/ssh stubs; PG_BACKUP_CLIENT=docker
    # pins the containerised client even where a host pg_dump exists (CI).
    docker_bin = tmp_path / "bin-docker"
    docker_bin.mkdir()
    for name in ("rsync", "ssh"):
        (docker_bin / name).write_bytes((stub_bin / name).read_bytes())
        (docker_bin / name).chmod(0o755)
    _write_executable(
        docker_bin / "sha256sum",
        "#!/usr/bin/env bash\nprintf 'deadbeef  %s\\n' \"$1\"\n",
    )
    docker_log = tmp_path / "docker.log"
    _write_executable(
        docker_bin / "docker",
        """#!/usr/bin/env bash
set -Euo pipefail
printf 'DOCKER %s\\n' "$*" >>"$DOCKER_LOG"
output=""
while (($#)); do
  if [[ "$1" == --file ]]; then output="$2"; shift 2; continue; fi
  shift
done
if [[ -n "$output" ]]; then printf 'dump\\n' >"$output"; else printf -- '-- globals --\\n'; fi
""",
    )
    proc = _run(
        tmp_path,
        DOCKER_LOG=str(docker_log),
        PG_BACKUP_IMAGE="postgres:17",
        PATH=f"{docker_bin}:{os.environ['PATH']}",
        PG_BACKUP_CLIENT="docker",
    )

    assert proc.returncode == 0, proc.stderr
    backup_dir = tmp_path / "ncp-backups"
    lines = [line for line in docker_log.read_text().splitlines() if "pg_dump " in line]
    assert lines, docker_log.read_text()
    assert all(f"-v {backup_dir}:{backup_dir}" in line for line in lines), lines[0]


def test_excluded_tables_keep_definitions_and_drop_only_rows(tmp_path: Path) -> None:
    log = tmp_path / "pg_dump.log"
    proc = _run(
        tmp_path,
        PG_DUMP_LOG=str(log),
        PG_BACKUP_EXCLUDE_TABLE_DATA=(
            "public.fnguide_values _timescaledb_internal._hyper_15_*_chunk"
        ),
    )

    assert proc.returncode == 0, proc.stderr
    calls = log.read_text().splitlines()
    assert len(calls) == 2
    for call in calls:
        assert "--exclude-table-data=public.fnguide_values " in call
        assert (
            "--exclude-table-data=_timescaledb_internal._hyper_15_*_chunk --file"
            in call
        )
        assert "--exclude-table=" not in call


def test_dump_stays_whole_without_an_exclude_list(tmp_path: Path) -> None:
    log = tmp_path / "pg_dump.log"
    proc = _run(tmp_path, PG_DUMP_LOG=str(log), PG_BACKUP_EXCLUDE_TABLE_DATA="")

    assert proc.returncode == 0, proc.stderr
    assert "--exclude" not in log.read_text()
    assert "excluded_table_data=none" in proc.stderr


@pytest.mark.parametrize(
    "pattern",
    [
        "*",
        "public.*",
        "public.k*",
        "_timescaledb_internal._*",
        "_timescaledb_internal._hyper_*_chunk",
        "_timescaledb_internal._hyper_*_*_chunk",
        "fnguide_values",
        "a.b;c",
        "public.fnguide_values\npublic.*",
    ],
)
def test_broad_or_malformed_exclude_pattern_stops_before_dumping(
    tmp_path: Path, pattern: str
) -> None:
    log = tmp_path / "pg_dump.log"
    proc = _run(tmp_path, PG_DUMP_LOG=str(log), PG_BACKUP_EXCLUDE_TABLE_DATA=pattern)

    assert proc.returncode == 1
    assert "invalid PG_BACKUP_EXCLUDE_TABLE_DATA pattern" in proc.stderr
    assert not log.exists()


def test_service_loads_the_exclude_list_after_the_secrets_file() -> None:
    unit = (BACKUP.parent / "at-pg-backup.service").read_text().splitlines()
    files = [line for line in unit if line.startswith("EnvironmentFile=")]
    assert files[-1] == "EnvironmentFile=-/srv/at/pg-backup-exclude.env"
