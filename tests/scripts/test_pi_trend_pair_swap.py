"""hk 7185: swap-trend-pair.sh — at-trend-demo 와 at-trend-watch 쌍 교체를 가짜 docker 로 검증한다.

pi 호스트·docker·DB·브로커 접근 없이 돈다. 가짜 docker 는 컨테이너 상태를 파일로 들고, 호출 순서를 기록한다.
실행 명세(인자·env 파일·플래그)는 스크립트 안에만 있으므로 여기서 정확한 `docker run` 줄을 고정한다.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PI = REPO / "deploy" / "shiftgate" / "pi"
SWAP_TREND = PI / "swap-trend-pair.sh"
DEPLOY_SH = PI / "deploy.sh"
RUNBOOK = REPO / "docs" / "runbooks" / "pi-shiftgate-deploy.md"

IMAGE = "ghcr.io/mgh3326/auto_trader"
OLD = f"{IMAGE}@sha256:{'9' * 64}"
PINNED = f"{IMAGE}@sha256:{'1' * 64}"
RUNNER = "at-trend-demo"
WATCHER = "at-trend-watch"

# 준비 신호 라인: 러너는 완료된 틱의 JSON(decision_ts 포함), 감시자는 verdict ok 인 heartbeat 기록.
READY_RUNNER = '{"decision_ts": 1764374400000, "decisions": [], "events": []}'
READY_WATCHER = '{"runner_seen": true, "verdict": "ok"}'
BLOCKED_RUNNER = '{"event": "blocked", "error_class": "RuntimeError"}'

# 교체 표식(hk 9524): 러너는 실행마다 새 nonce 를 라벨과 환경에 붙이고, 표식 디렉터리를 읽기 전용으로 마운트한다.
# calls() 가 nonce 와 마운트 경로를 자리표시자로 바꾸므로 아래 줄은 고정 문자열이다.
NONCE = "NONCE"
RUNNER_RUN = (
    f"run -d --init --name {RUNNER} --network host "
    "--user appuser --workdir /app "
    f"--label at.trend.swap_nonce={NONCE} -e AT_TREND_SWAP_NONCE={NONCE} "
    "-v SWAPDIR:/run/at-trend-swap:ro "
    "--env-file /srv/at/secrets/.env.api --env-file /srv/at/secrets/.env.scheduler "
    "-e BINANCE_TREND_DEMO_ENABLED=true -e BINANCE_TREND_ALERT_ENABLED=true "
    "-e BINANCE_FUTURES_DEMO_ENABLED=true "
    f"{PINNED} python -m scripts.binance_trend_demo --loop --confirm-demo"
)
WATCHER_RUN = (
    f"run -d --init --name {WATCHER} --network host "
    "--user appuser --workdir /app "
    "--env-file /srv/at/secrets/.env.api --env-file /srv/at/secrets/.env.scheduler "
    "-e BINANCE_TREND_ALERT_ENABLED=true "
    f"{PINNED} python -m scripts.binance_trend_heartbeat_watch --loop --miss-minutes 10 "
    "--poll-seconds 60"
)
RUNNER_STOP = f"stop -t 60 {RUNNER}"
TRUTH_GATE_RUN = (
    "run --rm --init --name at-trend-truth-gate --network host "
    "--user appuser --workdir /app "
    "--env-file /srv/at/secrets/.env.api --env-file /srv/at/secrets/.env.scheduler "
    "-e BINANCE_TREND_DEMO_ENABLED=true -e BINANCE_TREND_ALERT_ENABLED=true "
    "-e BINANCE_FUTURES_DEMO_ENABLED=true "
    f"{PINNED} python -m scripts.binance_trend_truth_gate --confirm-demo"
)

FAKE_DOCKER = r"""#!/usr/bin/env bash
S="$FAKE_STATE"
printf '%s\n' "$*" >> "$S/log"
cmd="$1"; shift
case "$cmd" in
  inspect)
    name="${@: -1}"
    [[ -f "$S/c/$name" ]] || exit 1
    case "$*" in
      *State.Running*) cat "$S/r/$name" ;;
      *State.Restarting*) if [[ -f "$S/x/$name" ]]; then echo true; else echo false; fi ;;
      *Config.Image*) cat "$S/i/$name" ;;
      *Config.Labels*) cat "$S/n/$name" 2>/dev/null || true ;;
      *) echo "id-$name" ;;
    esac ;;
  stop)
    name="${@: -1}"
    # 첫 정지(옛 러너)의 순간 표식을 남긴다: 테스트가 "정지 직전에 표식이 있었다"를 확인한다.
    # 복원 중 새 러너를 다시 정지하는 두 번째 호출은 기록하지 않는다.
    if [[ "$name" == at-trend-demo && -n "${FAKE_MARKER:-}" && ! -e "$S/first-stop-done" ]]; then
      touch "$S/first-stop-done"
      if [[ -f "$FAKE_MARKER" ]]; then cp -f "$FAKE_MARKER" "$S/seen-marker"; fi
    fi
    [[ "${FAKE_STOP_FAIL:-}" != "$name" ]] || exit 1
    if [[ "${FAKE_NEW_STOP_FAIL:-}" == "$name" && "$(cat "$S/c/$name" 2>/dev/null)" == "new $name" ]]; then exit 1; fi
    echo false > "$S/r/$name" ;;
  kill)
    name="${@: -1}"
    [[ "${FAKE_STOP_FAIL:-}" != "$name" ]] || exit 1
    echo false > "$S/r/$name" ;;
  rename)
    [[ -f "$S/c/$1" ]] || exit 1
    mv "$S/c/$1" "$S/c/$2"; mv "$S/r/$1" "$S/r/$2"; mv "$S/i/$1" "$S/i/$2"; mv "$S/l/$1" "$S/l/$2"
    if [[ -f "$S/n/$1" ]]; then mv "$S/n/$1" "$S/n/$2"; fi ;;
  rm)
    for name in "$@"; do
      [[ "$name" == -* ]] && continue
      rm -f "$S/c/$name" "$S/r/$name" "$S/i/$name" "$S/l/$name" "$S/n/$name"
    done ;;
  start)
    name="${@: -1}"
    [[ -f "$S/c/$name" ]] || exit 1
    echo true > "$S/r/$name" ;;
  logs)
    name="${@: -1}"
    [[ "${FAKE_LOGS_FAIL:-}" != "$name" ]] || exit 1
    cat "$S/l/$name" 2>/dev/null ;;
  run)
    name=""; prev=""; image=""; label=""
    for arg in "$@"; do
      [[ "$prev" == --name ]] && name="$arg"
      [[ "$prev" == --label ]] && label="$arg"
      [[ "$arg" == ghcr.io/* ]] && image="$arg"
      prev="$arg"
    done
    [[ "${FAKE_RUN_FAIL:-}" != "$name" ]] || exit 1
    if [[ "$name" == at-trend-truth-gate ]]; then exit "${FAKE_GATE_RC:-0}"; fi
    echo "new $name" > "$S/c/$name"
    echo true > "$S/r/$name"
    echo "$image" > "$S/i/$name"
    mkdir -p "$S/n"
    if [[ "$label" == at.trend.swap_nonce=* ]]; then echo "${label#at.trend.swap_nonce=}" > "$S/n/$name"; else rm -f "$S/n/$name"; fi
    case "$name" in
      at-trend-demo) printf '%s\n' "$FAKE_RUNNER_LOG" > "$S/l/$name" ;;
      at-trend-watch) printf '%s\n' "$FAKE_WATCHER_LOG" > "$S/l/$name" ;;
    esac ;;
  ps) ;;
  *) exit 42 ;;
esac
"""


def executable(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def host(tmp_path: Path) -> dict:
    state = tmp_path / "state"
    for sub in ("c", "r", "i", "l"):
        (state / sub).mkdir(parents=True)
    (state / "log").write_text("")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    executable(bindir / "docker", FAKE_DOCKER)
    run = tmp_path / "run"
    run.mkdir()
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "FAKE_STATE": str(state),
        "AT_RUN_DIR": str(run),
        "AT_TREND_WAIT_ATTEMPTS": "2",
        "AT_TREND_WAIT_SLEEP": "0",
        "FAKE_RUNNER_LOG": READY_RUNNER,
        "FAKE_WATCHER_LOG": READY_WATCHER,
        "FAKE_MARKER": str(run / "trend-swap" / "planned-stop.json"),
    }
    return {"state": state, "run": run, "env": env, "tmp": tmp_path}


def seed(
    host: dict,
    name: str,
    image: str,
    *,
    running: bool = True,
    log: str = "",
    nonce: str | None = None,
) -> None:
    state = host["state"]
    (state / "c" / name).write_text(f"old {name}\n")
    (state / "r" / name).write_text("true\n" if running else "false\n")
    (state / "i" / name).write_text(image + "\n")
    (state / "l" / name).write_text(log + "\n")
    if nonce is not None:
        (state / "n").mkdir(exist_ok=True)
        (state / "n" / name).write_text(nonce + "\n")


def calls(host: dict) -> list[str]:
    text = (host["state"] / "log").read_text()
    text = re.sub(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", NONCE, text)
    text = re.sub(
        r"-v \S+:/run/at-trend-swap:ro", "-v SWAPDIR:/run/at-trend-swap:ro", text
    )
    return text.splitlines()


def exists(host: dict, name: str) -> bool:
    return (host["state"] / "c" / name).exists()


def running(host: dict, name: str) -> bool:
    path = host["state"] / "r" / name
    return path.exists() and path.read_text().strip() == "true"


def image_of(host: dict, name: str) -> str:
    return (host["state"] / "i" / name).read_text().strip()


def swap(host: dict, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SWAP_TREND), *args],
        env={**host["env"], **extra},
        capture_output=True,
        text=True,
        check=False,
    )


def index_of(log: list[str], line: str) -> int:
    matches = [i for i, value in enumerate(log) if value == line]
    assert matches, (line, log)
    return matches[0]


def last_index_of(log: list[str], line: str) -> int:
    matches = [i for i, value in enumerate(log) if value == line]
    assert matches, (line, log)
    return matches[-1]


def mutating(log: list[str]) -> list[str]:
    return [
        line
        for line in log
        if line.startswith(("stop", "kill", "rename", "run", "start", "rm"))
    ]


# --- 쌍이 없을 때·하나만 있을 때·멈춰 있을 때 ------------------------------------------------------


@pytest.mark.parametrize(
    ("setup", "token"),
    [
        ("none", "absent"),
        ("prev", "leftover"),
        ("mixed", "mixed"),
        ("one", "mixed"),
        ("restarting", "mixed"),
        ("stopped", "stopped"),
        ("at_target", "at_target"),
        ("off_target", "off_target"),
    ],
)
def test_status_prints_one_closed_token_and_touches_nothing(
    host: dict, setup: str, token: str
) -> None:
    if setup == "prev":
        seed(host, f"{RUNNER}-prev", OLD, running=False)
    if setup == "mixed":
        seed(host, RUNNER, PINNED, running=True)
        seed(host, WATCHER, PINNED, running=False)
    if setup == "one":
        seed(host, RUNNER, PINNED, running=True)
    if setup == "restarting":
        seed(host, RUNNER, PINNED, running=True)
        seed(host, WATCHER, PINNED, running=True)
        (host["state"] / "x" / WATCHER).parent.mkdir(exist_ok=True)
        (host["state"] / "x" / WATCHER).write_text("")
    if setup == "stopped":
        seed(host, RUNNER, PINNED, running=False)
        seed(host, WATCHER, PINNED, running=False)
    if setup == "at_target":
        seed(host, RUNNER, PINNED)
        seed(host, WATCHER, PINNED)
    if setup == "off_target":
        seed(host, RUNNER, OLD)
        seed(host, WATCHER, OLD)
    result = swap(host, "--status", PINNED)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == token
    assert mutating(calls(host)) == []


def test_absent_pair_is_skipped_without_error_and_logged(host: dict) -> None:
    result = swap(host, PINNED)
    assert result.returncode == 0, result.stderr
    assert "absent" in result.stdout and "skipped" in result.stdout
    assert mutating(calls(host)) == []


def test_only_one_container_present_fails_loudly_and_changes_nothing(
    host: dict,
) -> None:
    seed(host, RUNNER, OLD)
    result = swap(host, PINNED)
    assert result.returncode == 1
    assert "mixed" in result.stderr
    assert mutating(calls(host)) == []
    assert exists(host, RUNNER) and image_of(host, RUNNER) == OLD


def test_watcher_only_present_also_fails_loudly(host: dict) -> None:
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED)
    assert result.returncode == 1
    assert mutating(calls(host)) == []


def test_a_stopped_pair_is_never_started_or_swapped(host: dict) -> None:
    """Operator-stopped or retired-but-kept containers must stay off: the deploy never starts an order sender."""
    seed(host, RUNNER, OLD, running=False)
    seed(host, WATCHER, OLD, running=False)
    result = swap(host, PINNED)
    assert result.returncode == 0, result.stderr
    assert "stopped" in result.stdout and "not started" in result.stdout
    assert mutating(calls(host)) == []
    assert not running(host, RUNNER) and not running(host, WATCHER)


def test_a_mixed_pair_is_refused_and_never_started_or_swapped(host: dict) -> None:
    """One running and one stopped is a state for the operator: neither skipped silently nor restarted."""
    seed(host, RUNNER, OLD, running=True)
    seed(host, WATCHER, OLD, running=False)
    result = swap(host, PINNED)
    assert result.returncode == 1
    assert "mixed" in result.stderr
    assert mutating(calls(host)) == []
    assert not running(host, WATCHER)


def test_leftover_prev_refuses_before_touching_anything(host: dict) -> None:
    """A -prev left by an interrupted or unfinished swap may hold the only copy of its logs."""
    seed(host, RUNNER, PINNED)
    seed(host, WATCHER, PINNED)
    seed(host, f"{RUNNER}-prev", OLD, running=False)
    result = swap(host, PINNED)
    assert result.returncode == 1
    assert "interrupted or unfinished" in result.stderr
    assert "docker rename" in result.stderr and "docker logs" in result.stderr
    assert mutating(calls(host)) == []
    assert exists(host, f"{RUNNER}-prev")


# --- 정상 교체: 순서와 실행 명세 -----------------------------------------------------------------


def test_forward_swap_runs_the_acceptance_order_with_the_exact_run_spec(
    host: dict,
) -> None:
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED)
    assert result.returncode == 0, result.stderr
    log = calls(host)
    # 1 감시자 정지 → 2 러너 정지(docker stop -t 60) → 3 두 옛 컨테이너 보관
    assert index_of(log, f"stop -t 60 {WATCHER}") < index_of(log, RUNNER_STOP)
    assert index_of(log, RUNNER_STOP) < index_of(log, f"rename {RUNNER} {RUNNER}-prev")
    assert index_of(log, f"rename {RUNNER} {RUNNER}-prev") < index_of(
        log, f"rename {WATCHER} {WATCHER}-prev"
    )
    # 4 truth gate → 5 새 러너 → 6 새 감시자 → 7 옛 것 제거
    assert index_of(log, f"rename {WATCHER} {WATCHER}-prev") < index_of(
        log, TRUTH_GATE_RUN
    )
    assert index_of(log, TRUTH_GATE_RUN) < index_of(log, RUNNER_RUN)
    assert index_of(log, RUNNER_RUN) < index_of(log, WATCHER_RUN)
    assert index_of(log, WATCHER_RUN) < last_index_of(
        log, f"rm -f {RUNNER}-prev {WATCHER}-prev"
    )
    # 자동 재시작 정책이 없다(운영자 결정 항목 1).
    assert not any("--restart" in line for line in log)
    assert image_of(host, RUNNER) == PINNED and image_of(host, WATCHER) == PINNED
    assert running(host, RUNNER) and running(host, WATCHER)
    assert not exists(host, f"{RUNNER}-prev") and not exists(host, f"{WATCHER}-prev")
    assert "trend pair swapped" in result.stdout


def test_old_container_logs_are_kept_before_the_old_containers_are_removed(
    host: dict,
) -> None:
    seed(host, RUNNER, OLD, log="old runner tick history")
    seed(host, WATCHER, OLD, log="old watcher heartbeats")
    result = swap(host, PINNED)
    assert result.returncode == 0, result.stderr
    kept = sorted(host["run"].glob("trend-old-at-trend-demo-prev-*.log"))
    assert kept, list(host["run"].iterdir())
    assert "old runner tick history" in kept[0].read_text()
    assert oct(kept[0].stat().st_mode & 0o777) == "0o600"


def test_old_logs_that_cannot_be_saved_keep_the_old_containers(host: dict) -> None:
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED, FAKE_LOGS_FAIL=f"{RUNNER}-prev")
    assert result.returncode == 1
    assert "old containers were kept" in result.stderr
    assert exists(host, f"{RUNNER}-prev") and exists(host, f"{WATCHER}-prev")
    assert running(host, RUNNER) and image_of(host, RUNNER) == PINNED


def test_runner_is_started_only_after_its_first_tick_is_visible(host: dict) -> None:
    """The watcher is not started before the runner's tick line exists."""
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED, FAKE_RUNNER_LOG=BLOCKED_RUNNER)
    assert result.returncode == 1
    assert WATCHER_RUN not in calls(host)


# --- 첫 틱·첫 heartbeat 가 건강하지 않으면 실패한다 ---------------------------------------------


@pytest.mark.parametrize(
    "tick",
    [
        '{"decision_ts": 1, "events": [{"detail": null, "event": "exposure_mismatch"}]}',
        '{"decision_ts": 1, "events": [{"detail": "x", "event": "exit_position_uncertain"}]}',
        '{"decision_ts": 1, "events": [{"detail": null, "event": "partial_entry_stop_breached"}]}',
        '{"decision_ts": 1, "decisions": [{"detail": "x", "reason": "data_fetch_failed", "symbol": "BTCUSDT"}]}',
        '{"decision_ts": 1, "events": [{"detail": "conflict_week_limit_reached", "event": "entry_refused"}]}',
    ],
)
def test_a_first_tick_with_an_alert_event_or_failed_fetch_restores_the_old_pair(
    host: dict, tick: str
) -> None:
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED, FAKE_RUNNER_LOG=tick)
    assert result.returncode == 1
    assert "alert event or a failed data fetch" in result.stderr
    assert WATCHER_RUN not in calls(host)
    assert image_of(host, RUNNER) == OLD and running(host, RUNNER)
    assert image_of(host, WATCHER) == OLD and running(host, WATCHER)


def test_a_watcher_that_is_not_verdict_ok_is_never_accepted(host: dict) -> None:
    """unreadable / absent / missed are not the ready state: the old pair comes back."""
    for verdict in ("unreadable", "absent", "missed"):
        seed(host, RUNNER, OLD)
        seed(host, WATCHER, OLD)
        bad = f'{{"runner_seen": false, "verdict": "{verdict}"}}'
        result = swap(host, PINNED, FAKE_WATCHER_LOG=bad)
        assert result.returncode == 1, verdict
        assert image_of(host, WATCHER) == OLD and running(host, WATCHER), verdict
        assert image_of(host, RUNNER) == OLD and running(host, RUNNER), verdict
        for name in (RUNNER, WATCHER):
            (host["state"] / "c" / f"{name}-prev").unlink(missing_ok=True)


# --- 복원 -------------------------------------------------------------------------------------


def test_runner_never_ticks_restores_old_pair_in_reverse_order(host: dict) -> None:
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED, FAKE_RUNNER_LOG=BLOCKED_RUNNER)
    assert result.returncode == 1
    log = calls(host)
    assert RUNNER_RUN in log
    assert WATCHER_RUN not in log  # 새 감시자는 띄우지 않았다
    # 복원 순서: 새 러너를 정지한 뒤 제거하고 옛 러너를 되돌린 다음에 감시자를 되돌린다.
    assert index_of(log, f"rm -f {RUNNER}") < index_of(
        log, f"rename {WATCHER}-prev {WATCHER}"
    )
    assert image_of(host, RUNNER) == OLD and running(host, RUNNER)
    assert image_of(host, WATCHER) == OLD and running(host, WATCHER)
    assert not exists(host, f"{RUNNER}-prev") and not exists(host, f"{WATCHER}-prev")
    assert list(host["run"].glob(f"swap-failure-{RUNNER}-*.log"))  # 실패 로그 보존


def test_the_new_runner_is_stopped_with_docker_stop_before_it_is_removed(
    host: dict,
) -> None:
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    swap(host, PINNED, FAKE_RUNNER_LOG=BLOCKED_RUNNER)
    log = calls(host)
    assert log.count(RUNNER_STOP) == 2  # 옛 러너 정지 + 실패한 새 러너 정지
    assert index_of(log, f"rm -f {RUNNER}") > index_of(log, RUNNER_RUN)


def test_a_new_runner_that_cannot_be_stopped_is_not_removed_and_the_watcher_stays_down(
    host: dict,
) -> None:
    """Restore never removes a runner it could not stop, never renames the old one into its name, and leaves the watcher stopped."""
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    result = swap(
        host, PINNED, FAKE_RUNNER_LOG=BLOCKED_RUNNER, FAKE_NEW_STOP_FAIL=RUNNER
    )
    assert result.returncode == 1
    assert "NEW RUNNER STILL RUNNING" in result.stderr
    log = calls(host)
    assert f"rm -f {RUNNER}" not in log  # the new runner was not removed
    assert WATCHER_RUN not in log and f"start -- {WATCHER}" not in log
    assert (
        exists(host, RUNNER)
        and (host["state"] / "c" / RUNNER).read_text().strip() == f"new {RUNNER}"
    )
    assert exists(
        host, f"{RUNNER}-prev"
    )  # the old runner was not renamed back into the taken name
    assert not running(
        host, WATCHER
    )  # the watcher stays down, not monitoring an unverified runner


def test_the_trap_is_disarmed_before_the_old_containers_are_removed() -> None:
    """Static: once both new containers are healthy the commit point disarms the signal restore."""
    text = SWAP_TREND.read_text()
    disarm = text.index('trap - INT TERM HUP\nSTARTED=" "')
    assert disarm < text.index('docker rm -f "${RUNNER}-prev"')
    assert disarm < text.index('save_old_logs "${RUNNER}-prev"')


def test_restore_decides_from_live_state_not_only_from_bookkeeping() -> None:
    """Static: a -prev that exists is renamed back even if the bookkeeping never recorded the rename."""
    text = SWAP_TREND.read_text()
    restore = text[text.index("restore_one() {") : text.index("restore_pair() {")]
    assert 'exists "$prev"' in restore


def test_a_restore_that_cannot_restore_the_runner_reports_the_watchers_real_state(
    host: dict,
) -> None:
    """The new watcher started before the failure: the restore stops it instead of leaving it monitoring an unverified runner."""
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    result = swap(
        host, PINNED, FAKE_WATCHER_LOG=BLOCKED_RUNNER, FAKE_NEW_STOP_FAIL=RUNNER
    )
    assert result.returncode == 1
    assert "The new watcher" in result.stderr and "is running" in result.stderr
    assert running(
        host, WATCHER
    )  # the live watcher is the only detector on the runner; it is not stopped


@pytest.mark.parametrize("gate_rc", [1, 2])
def test_gate_fail_keeps_the_old_pair_and_never_starts_the_new_runner(
    host: dict, gate_rc: int
) -> None:
    """Operator decision: a truth gate that is not PASS (exit 0) restores the old pair; nothing new starts."""
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED, FAKE_GATE_RC=str(gate_rc))
    assert result.returncode == 1
    assert "truth gate" in result.stderr
    log = calls(host)
    assert TRUTH_GATE_RUN in log
    assert RUNNER_RUN not in log and WATCHER_RUN not in log
    assert image_of(host, RUNNER) == OLD and running(host, RUNNER)
    assert image_of(host, WATCHER) == OLD and running(host, WATCHER)
    assert not exists(host, f"{RUNNER}-prev") and not exists(host, f"{WATCHER}-prev")


def test_gate_pass_lets_the_swap_continue(host: dict) -> None:
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED, FAKE_GATE_RC="0")
    assert result.returncode == 0, result.stderr
    assert "truth gate PASS" in result.stdout
    assert image_of(host, RUNNER) == PINNED


def test_watcher_never_heartbeats_restores_both_and_removes_new_watcher(
    host: dict,
) -> None:
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED, FAKE_WATCHER_LOG=BLOCKED_RUNNER)
    assert result.returncode == 1
    assert image_of(host, RUNNER) == OLD and running(host, RUNNER)
    assert image_of(host, WATCHER) == OLD and running(host, WATCHER)
    assert not exists(host, f"{WATCHER}-prev") and not exists(host, f"{RUNNER}-prev")


def test_new_runner_failing_to_start_restores_the_old_pair(host: dict) -> None:
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED, FAKE_RUN_FAIL=RUNNER)
    assert result.returncode == 1
    assert image_of(host, RUNNER) == OLD and running(host, RUNNER)
    assert image_of(host, WATCHER) == OLD and running(host, WATCHER)


def test_stop_failure_before_any_rename_restarts_what_was_stopped(host: dict) -> None:
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED, FAKE_STOP_FAIL=RUNNER)
    assert result.returncode == 1
    assert not any(
        line.startswith("rename") for line in calls(host)
    )  # 보관 전에 멈췄다
    assert image_of(host, RUNNER) == OLD and running(host, RUNNER)
    assert running(host, WATCHER)  # 먼저 정지했던 감시자는 되돌아왔다


# --- 이미 맞는 이미지·호스트 잠금·인자 -----------------------------------------------------------


def test_pair_already_at_the_image_is_skipped(host: dict) -> None:
    seed(host, RUNNER, PINNED)
    seed(host, WATCHER, PINNED)
    result = swap(host, PINNED)
    assert result.returncode == 0, result.stderr
    assert "already at image" in result.stdout
    assert mutating(calls(host)) == []


def test_a_partly_current_pair_is_swapped_as_a_whole(host: dict) -> None:
    seed(host, RUNNER, PINNED)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED)
    assert result.returncode == 0, result.stderr
    assert image_of(host, WATCHER) == PINNED


@pytest.mark.parametrize(
    "bad", ["main", f"{IMAGE}:main", "sha256:" + "1" * 64, f"{IMAGE}@sha256:abc"]
)
def test_anything_but_a_pinned_image_is_refused_without_touching_docker(
    host: dict, bad: str
) -> None:
    seed(host, RUNNER, OLD)
    result = swap(host, bad)
    assert result.returncode == 2
    assert calls(host) == []


def test_host_lock_held_by_another_deploy_stops_before_docker(host: dict) -> None:
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    lock = host["run"] / "shiftgate-deploy.lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n")  # 살아 있는 다른 소유자
    result = swap(host, PINNED)
    assert result.returncode == 75
    assert calls(host) == []


def test_script_output_never_echoes_the_run_spec_env_values(host: dict) -> None:
    seed(host, RUNNER, OLD)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED, FAKE_RUNNER_LOG=BLOCKED_RUNNER)
    text = result.stdout + result.stderr
    for value in (
        "BINANCE_TREND_DEMO_ENABLED",
        "BINANCE_FUTURES_DEMO_ENABLED",
        "--confirm-demo",
    ):
        assert value not in text


# --- 정적 계약 --------------------------------------------------------------------------------


def test_script_is_valid_bash_and_executable() -> None:
    assert os.access(SWAP_TREND, os.X_OK)
    subprocess.run(["bash", "-n", str(SWAP_TREND)], check=True)


def test_script_never_touches_machine_id_or_host_pid_or_the_worker() -> None:
    """The trend pair are singleton containers too: the same bans as swap-singletons.sh apply."""
    text = SWAP_TREND.read_text()
    assert "machine-id" not in text
    assert "--pid" not in text
    assert "at-worker" not in text


def test_script_has_no_restart_policy_and_stops_the_runner_with_docker_stop() -> None:
    text = SWAP_TREND.read_text()
    assert "--restart" not in text
    assert "docker kill" not in text
    assert 'docker stop -t "$STOP_TIMEOUT_SECONDS" "$name"' in text


def test_unhealthy_tick_vocabulary_matches_the_runner_alert_vocabulary() -> None:
    """The first-tick check must name every event the runner alerts on (control.classify_event)."""
    from app.services.brokers.binance.trend import control

    text = SWAP_TREND.read_text()
    match = re.search(r"UNHEALTHY_TICK_PATTERN='\"event\": \"\(([^)]*)\)\"", text)
    assert match, "pattern not found"
    names = set(match.group(1).split("|")) - {"[a-z_]*_uncertain"}
    expected = set(control._ALERT_EVENTS) | set(control._ABORTED_EVENTS)
    assert expected <= names, expected - names
    assert "[a-z_]*_uncertain" in match.group(1)  # *_uncertain 은 접미사 규칙


def test_script_is_the_only_place_that_names_the_trend_run_spec() -> None:
    code = [
        line
        for line in DEPLOY_SH.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    names = [line for line in code if "at-trend-demo" in line]
    assert names == ["readonly TREND_CONTAINERS=(at-trend-demo at-trend-watch)"], names
    assert not any("binance_trend" in line for line in code)


def test_deploy_wires_the_pair_into_converge_and_the_convergence_check() -> None:
    text = DEPLOY_SH.read_text()
    assert "readonly TREND_CONTAINERS=(at-trend-demo at-trend-watch)" in text
    assert '"$SWAP_TREND_PAIR" "$ref" || fail_stage "swap-trend-pair" "$?"' in text
    assert 'trend_pair_at "$ref" || rc=1' in text


def test_rollback_chooses_its_branch_on_core_components_only() -> None:
    text = DEPLOY_SH.read_text()
    assert 'if core_at "$marker" 2>/dev/null; then' in text
    assert 'all_at "$marker"' not in text


def test_runbook_names_the_pair_and_installs_the_script() -> None:
    text = RUNBOOK.read_text()
    assert "swap-trend-pair.sh" in text
    assert "at-trend-demo" in text and "at-trend-watch" in text
    script_installs = [
        line
        for line in text.splitlines()
        if line.startswith("install -m") and "swap-singletons.sh" in line
    ]
    assert len(script_installs) == 2, script_installs  # 두 설치 절차 모두
    assert all(
        "deploy/shiftgate/pi/swap-trend-pair.sh" in line for line in script_installs
    )


# --- 계획된 교체 표식 (hk 9524) ----------------------------------------------------------------
# 러너는 SIGTERM 을 받았을 때 표식이 자기 nonce 를 이름으로 담고 있으면 계획된 정지로 보고 알림을 내지 않는다.
# 표식은 정지 직전에 쓰고, 성공·실패·다음 교체 시작 때 지운다. 표식이 없으면 예전처럼 알림이 난다.

OLD_NONCE = "0123456789abcdef0123456789abcdef"
STALE_NONCE = "fedcba9876543210fedcba9876543210"


def marker_path(host: dict) -> Path:
    return host["run"] / "trend-swap" / "planned-stop.json"


def seen_marker(host: dict) -> str | None:
    """The marker as it was when the runner was stopped, or None if it was absent then."""
    path = host["state"] / "seen-marker"
    return path.read_text() if path.exists() else None


def test_planned_marker_names_the_old_runner_and_exists_when_it_is_stopped(
    host: dict,
) -> None:
    seed(host, RUNNER, OLD, nonce=OLD_NONCE)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED)
    assert result.returncode == 0, result.stderr
    import json

    seen = json.loads(seen_marker(host) or "null")
    assert seen is not None, "the marker must exist before the runner is stopped"
    assert seen["runner_nonce"] == OLD_NONCE
    assert seen["container"] == RUNNER
    assert isinstance(seen["written_at"], int)
    assert "planned swap marker written" in result.stderr


def test_the_new_runner_gets_a_fresh_nonce_that_matches_its_label_and_env(
    host: dict,
) -> None:
    seed(host, RUNNER, OLD, nonce=OLD_NONCE)
    seed(host, WATCHER, OLD)
    assert swap(host, PINNED).returncode == 0
    new_nonce = (host["state"] / "n" / RUNNER).read_text().strip()
    assert re.fullmatch(r"[0-9a-f]{32}", new_nonce)
    assert new_nonce != OLD_NONCE
    assert f"at.trend.swap_nonce={new_nonce}" not in calls(host)  # calls() masks it
    assert seen_marker(host) is not None and OLD_NONCE in seen_marker(host)


def test_marker_is_removed_after_a_successful_swap(host: dict) -> None:
    seed(host, RUNNER, OLD, nonce=OLD_NONCE)
    seed(host, WATCHER, OLD)
    assert swap(host, PINNED).returncode == 0
    assert not marker_path(host).exists()


def test_marker_is_removed_after_a_failed_swap(host: dict) -> None:
    seed(host, RUNNER, OLD, nonce=OLD_NONCE)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED, FAKE_RUNNER_LOG=BLOCKED_RUNNER)
    assert result.returncode == 1
    assert seen_marker(host) is not None  # it was there when the runner was stopped
    assert not marker_path(host).exists()


def test_marker_is_removed_when_the_truth_gate_fails(host: dict) -> None:
    seed(host, RUNNER, OLD, nonce=OLD_NONCE)
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED, FAKE_GATE_RC="2")
    assert result.returncode == 1
    assert not marker_path(host).exists()


def test_a_stale_marker_from_an_earlier_swap_is_reset_by_the_next_swap(
    host: dict,
) -> None:
    import json

    stale = marker_path(host)
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text(
        json.dumps({"runner_nonce": STALE_NONCE, "container": RUNNER, "written_at": 1})
    )
    seed(host, RUNNER, OLD, nonce=OLD_NONCE)
    seed(host, WATCHER, OLD)
    assert swap(host, PINNED).returncode == 0
    seen = json.loads(seen_marker(host) or "null")
    assert (
        seen is not None and seen["runner_nonce"] == OLD_NONCE
    )  # rewritten, not the stale one
    assert not marker_path(host).exists()


def test_an_old_runner_without_the_label_gets_no_marker_and_still_alerts(
    host: dict,
) -> None:
    seed(host, RUNNER, OLD)  # started before the label existed
    seed(host, WATCHER, OLD)
    result = swap(host, PINNED)
    assert result.returncode == 0, result.stderr
    assert seen_marker(host) is None
    assert "no planned swap marker" in result.stderr
    assert not marker_path(host).exists()


def test_the_nonce_is_made_before_any_container_is_stopped(host: dict) -> None:
    """A nonce failure must leave the old pair running, not stopped and renamed (hk 9524 review)."""
    seed(host, RUNNER, OLD, nonce=OLD_NONCE)
    seed(host, WATCHER, OLD)
    shim = host["tmp"] / "bin" / "od"
    shim.write_text("#!/usr/bin/env bash\nexit 1\n")
    shim.chmod(0o755)
    result = swap(host, PINNED)
    assert result.returncode != 0
    assert mutating(calls(host)) == []
    assert running(host, RUNNER) and running(host, WATCHER)
    assert not exists(host, f"{RUNNER}-prev") and not exists(host, f"{WATCHER}-prev")


def test_the_marker_directory_is_world_traversable_even_if_it_was_made_strict(
    host: dict,
) -> None:
    """A strict umask on a manual deploy must not leave the runner unable to read the mount."""
    directory = host["run"] / "trend-swap"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    seed(host, RUNNER, OLD, nonce=OLD_NONCE)
    seed(host, WATCHER, OLD)
    assert swap(host, PINNED).returncode == 0
    mode = directory.stat().st_mode & 0o777
    assert mode & 0o055 == 0o055, oct(mode)
