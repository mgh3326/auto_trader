#!/usr/bin/env bash
# pi 의 Binance trend 데모 러너 쌍(at-trend-demo, at-trend-watch) 교체 (hk 7185).
#
# deploy.sh 만 부른다(직접 부르지 않는다). 이 쌍은 shiftgate 나 at-upbit-ws 배포 경로에 들어 있지 않아서
# 호스트에서 이미지가 표류했다(2026-11-29 에 11-15 이미지가 돌고 있었다). 이 스크립트가 쌍을 같은 불변 digest 로 맞춘다.
#
# 실행 명세(run spec)는 이 파일에만 있다. 호스트에 손으로 만든 인자·env 파일·플래그를 따르지 않는다.
# 스크립트는 env 값을 출력하지 않는다.
#
# 원칙: 이 스크립트는 멈춰 있는 쌍을 되살리지 않는다. 쌍이 정지되어 있으면(운영자의 의도적 정지, 사고 대응, 퇴역)
# 아무것도 시작하지 않고 건너뛴다. 주문을 보내는 러너를 배포가 깨우면 안 된다.
#
# 교체 순서(hk 7185 Acceptance 1):
#   0. 옛 컨테이너의 로그를 보관할 수 있는지 확인하고(교체 중 로그가 사라지지 않도록) -prev 잔재가 없는지 본다.
#   1. 감시자 정지      — 러너가 사라졌다고 heartbeat_missed 를 내지 않도록 감시자를 먼저 끈다.
#   2. 러너 정지        — SIGINT 로 끈다. 러너는 SIGINT 를 운영자 정지로 취급하고, SIGTERM 은 비정상 정지 알림을 낸다.
#   3. 두 옛 컨테이너를 <이름>-prev 로 보관.
#   4. 새 러너 시작 → 첫 틱 대기. 첫 틱에 알림 이벤트나 데이터 조회 실패가 있으면 실패한다.
#   5. 새 감시자 시작 → verdict 가 ok 인 첫 heartbeat 대기.
#   6. 둘 다 준비되면 옛 컨테이너의 로그를 보관한 뒤에만 -prev 를 제거한다.
# 실패하면 새로 띄운 것을 정지한 뒤 지우고, 옛 쌍을 러너 → 감시자 순서로 복원한다(정지 순서의 역순).
# 신호를 받아도 같은 복원을 한다.
#
# 쌍이 호스트에 없으면(레인 은퇴 등) 건너뛰고 건너뛴 사실을 출력한다(exit 0). 하나만 있으면 exit 1 로 실패한다.
#
# 준비 신호(무엇을 기다리는지와 이유):
#   러너 — stdout 의 틱 결과 JSON 한 줄(`"decision_ts"`). 이 줄은 run_tick 이 반환한 뒤에만 찍힌다. 실패한 틱 전체는
#     `{"event": "blocked"}` 이고 decision_ts 가 없다. 그래서 decision_ts 줄이 있어도 알림 어휘의 이벤트나 데이터 조회 실패가
#     있으면 건강하지 않다고 본다(UNHEALTHY_TICK_PATTERN; 테스트가 러너의 control.classify_event 어휘와 맞춘다).
#     이미지의 HEALTHCHECK 는 localhost:8000/healthz 를 찌르지만 러너는 HTTP 를 열지 않으므로 Docker health 는 쓰지 않는다.
#   감시자 — stdout 의 heartbeat 기록 중 `"verdict": "ok"` 한 줄. unreadable·absent·missed 는 준비가 아니다.
set -Eeuo pipefail

readonly IMAGE_REPOSITORY="ghcr.io/mgh3326/auto_trader"
readonly RUNNER="at-trend-demo"
readonly WATCHER="at-trend-watch"
SCRIPT_DIRECTORY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_DIRECTORY="${AT_RUN_DIR:-/root/at-run}"
ENV_API="${AT_ENV_API:-/srv/at/secrets/.env.api}"
ENV_SCHEDULER="${AT_ENV_SCHEDULER:-/srv/at/secrets/.env.scheduler}"
WAIT_ATTEMPTS="${AT_TREND_WAIT_ATTEMPTS:-120}"
WAIT_SLEEP_SECONDS="${AT_TREND_WAIT_SLEEP:-2}"
STOP_TIMEOUT_SECONDS=60

# 첫 틱이 이 중 하나를 담으면 건강하지 않다. 러너의 알림 어휘(binance_trend control.classify_event)와 같은 이름이다.
# 테스트가 소스의 _ALERT_EVENTS·_ABORTED_EVENTS 와 이 목록을 대조한다.
readonly UNHEALTHY_TICK_PATTERN='"event": "(blocked|entry_aborted|exit_aborted|entry_conflict_blocked|entry_conflict_rejected|entry_ledger_incomplete|exit_ledger_incomplete|exposure_mismatch|partial_entry_cancel_unconfirmed|partial_entry_exposure_open|partial_entry_stop_breached|reconciled_ledger_incomplete|[a-z_]*_uncertain)"|"reason": "data_fetch_failed"|conflict_week_limit_reached'

usage() {
  cat >&2 <<'USAGE'
usage: swap-trend-pair.sh [--wait-attempts N] <ghcr.io/mgh3326/auto_trader@sha256:DIGEST>
  at-trend-demo 와 at-trend-watch 를 주어진 불변 이미지로 교체한다. 실패하면 옛 쌍을 복원하고 exit 1.
  쌍이 없으면 건너뛰고 exit 0. 하나만 있거나 -prev 잔재가 있으면 exit 1. 쌍이 정지되어 있으면 건드리지 않고 exit 0.
  환경 변수: AT_RUN_DIR AT_ENV_API AT_ENV_SCHEDULER AT_TREND_WAIT_ATTEMPTS AT_TREND_WAIT_SLEEP
USAGE
}

IMAGE=""
while (($#)); do
  case "$1" in
    --wait-attempts) [[ $# -ge 2 && "$2" =~ ^[0-9]+$ ]] || { usage; exit 2; }; WAIT_ATTEMPTS="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    -*) usage; exit 2 ;;
    *) [[ -z "$IMAGE" ]] || { usage; exit 2; }; IMAGE="$1"; shift ;;
  esac
done
[[ "$IMAGE" =~ ^${IMAGE_REPOSITORY}@sha256:[0-9a-f]{64}$ ]] || { usage; printf 'image must be %s@sha256:<64hex>\n' "$IMAGE_REPOSITORY" >&2; exit 2; }

# --- 실행 명세: 여기서만 정한다 -------------------------------------------------------------------

runner_run() {
  docker run -d --name "$RUNNER" --restart unless-stopped --network host \
    --user appuser --workdir /app \
    --env-file "$ENV_API" --env-file "$ENV_SCHEDULER" \
    -e BINANCE_TREND_DEMO_ENABLED=true -e BINANCE_TREND_ALERT_ENABLED=true -e BINANCE_FUTURES_DEMO_ENABLED=true \
    "$IMAGE" python -m scripts.binance_trend_demo --loop --confirm-demo >/dev/null
}

watcher_run() {
  docker run -d --name "$WATCHER" --restart unless-stopped --network host \
    --user appuser --workdir /app \
    --env-file "$ENV_API" --env-file "$ENV_SCHEDULER" \
    -e BINANCE_TREND_ALERT_ENABLED=true \
    "$IMAGE" python -m scripts.binance_trend_heartbeat_watch --loop --miss-minutes 10 --poll-seconds 60 >/dev/null
}

# --- 상태 조회·대기·정지 ---------------------------------------------------------------------------

exists() { docker inspect --format '{{.Id}}' "$1" >/dev/null 2>&1; }

is_running() { [[ "$(docker inspect --format '{{.State.Running}}' "$1" 2>/dev/null || true)" == true ]]; }

at_image() {
  [[ "$(docker inspect --format '{{.Config.Image}}' "$1" 2>/dev/null)" == "$IMAGE" ]] && is_running "$1"
}

# 로그에서 pattern 과 맞는 첫 줄을 낸다. 컨테이너가 살아 있는 동안만 기다리고, 죽었으면 즉시 실패한다.
wait_for_line() {
  local name="$1" pattern="$2" attempt out line
  for ((attempt=1; attempt<=WAIT_ATTEMPTS; attempt++)); do
    is_running "$name" || { printf '%s is not running\n' "$name" >&2; return 1; }
    out="$(docker logs --tail 200 "$name" 2>&1 || true)"
    line="$(grep -E -m1 -- "$pattern" <<<"$out" || true)"
    if [[ -n "$line" ]]; then printf '%s\n' "$line"; return 0; fi
    sleep "$WAIT_SLEEP_SECONDS"
  done
  printf '%s did not log its ready line within %s attempts\n' "$name" "$WAIT_ATTEMPTS" >&2
  return 1
}

# 러너 정지: SIGINT 는 러너가 운영자 정지로 취급한다. docker stop(SIGTERM)은 비정상 정지 알림을 낸다.
stop_runner() {
  local name="$1" waited=0
  is_running "$name" || return 0
  docker kill --signal INT "$name" >/dev/null || return 1
  until ! is_running "$name"; do
    if ((waited >= STOP_TIMEOUT_SECONDS)); then
      printf '%s did not exit within %s seconds after SIGINT\n' "$name" "$STOP_TIMEOUT_SECONDS" >&2
      return 1
    fi
    sleep 1
    waited=$((waited + 1))
  done
}

stop_watcher() {
  is_running "$WATCHER" || return 0
  docker stop -t "$STOP_TIMEOUT_SECONDS" "$WATCHER" >/dev/null
}

save_failure_logs() {
  local name="$1" file
  file="${RUN_DIRECTORY}/swap-failure-${name}-$(date -u +%Y%m%dT%H%M%SZ).log"
  ( umask 077; docker logs --timestamps --tail 60 "$name" >"$file" 2>&1 ) \
    && printf 'failure logs saved: %s\n' "$file" >&2 \
    || printf 'warning: could not save failure logs for %s\n' "$name" >&2
}

# 옛 컨테이너의 전체 로그는 틱 기록의 유일한 원본이다. 보관에 실패하면 호출자는 옛 컨테이너를 지우지 않는다.
save_old_logs() {
  local name="$1" file
  file="${RUN_DIRECTORY}/trend-old-${name}-$(date -u +%Y%m%dT%H%M%SZ).log"
  ( umask 077; docker logs --timestamps "$name" >"$file" 2>&1 ) || return 1
  printf 'old container logs kept: %s\n' "$file" >&2
}

# --- 복원 상태 -------------------------------------------------------------------------------------
# STOPPED: 정지를 시도한 이름(정지 순서). RENAMED: <이름>-prev 로 보관한 이름. STARTED: 이번 실행이 새로 띄운 이름.
STOPPED=" "
RENAMED=" "
STARTED=" "

restore_one() {
  local name="$1"
  if [[ "$STARTED" == *" ${name} "* ]]; then
    # 새 것을 지우기 전에 멈춘다. 틱 중간에 SIGKILL 이 떨어지면 주문 의도가 sending 으로 남을 수 있다.
    if [[ "$name" == "$RUNNER" ]]; then
      stop_runner "$name" || { printf 'could not stop the new %s; leaving it running for the operator\n' "$name" >&2; return 1; }
    else
      stop_watcher || { printf 'could not stop the new %s; leaving it running for the operator\n' "$name" >&2; return 1; }
    fi
    docker rm -f "$name" >/dev/null 2>&1 || true
  fi
  if [[ "$RENAMED" == *" ${name} "* ]]; then
    docker rename "${name}-prev" "$name" && docker start "$name" >/dev/null \
      || { printf 'RESTORE FAILED for %s: rename/start %s-prev by hand\n' "$name" "$name" >&2; return 1; }
    printf 'restored: %s\n' "$name" >&2
  elif [[ "$STOPPED" == *" ${name} "* ]]; then
    docker start "$name" >/dev/null \
      || { printf 'RESTORE FAILED for %s: start by hand\n' "$name" >&2; return 1; }
    printf 'restarted: %s\n' "$name" >&2
  fi
}

# 정지 순서의 역순: 감시자를 먼저 껐으므로 러너가 먼저 돌아와야 한다.
restore_pair() {
  local rc=0
  restore_one "$RUNNER" || rc=1
  restore_one "$WATCHER" || rc=1
  return "$rc"
}

fail() {
  printf 'trend pair swap FAILED at %s; restoring the previous pair\n' "$1" >&2
  if ! restore_pair; then
    printf 'trend pair restore incomplete; check both containers by hand\n' >&2
    exit 1
  fi
  exit 1
}

on_signal() {
  printf 'trend pair swap interrupted by a signal; restoring the previous pair\n' >&2
  restore_pair || printf 'trend pair restore incomplete; check both containers by hand\n' >&2
  exit 1
}

# shellcheck source=host-lock.sh
source "${SCRIPT_DIRECTORY}/host-lock.sh"
acquire_host_lock || exit "$?"
trap on_signal INT TERM HUP

# 0. -prev 잔재는 이전 교체가 끝나지 않았다는 뜻이다. 그 로그가 아직 보관되지 않았을 수 있으므로 손대지 않는다.
if exists "${RUNNER}-prev" || exists "${WATCHER}-prev"; then
  printf 'interrupted or unfinished trend swap: %s-prev or %s-prev exists. Keep its logs (docker logs --timestamps <name>-prev > file), then either remove it (docker rm -f <name>-prev) or restore it (docker rename <name>-prev <name> && docker start <name>) by hand, then rerun\n' \
    "$RUNNER" "$WATCHER" >&2
  exit 1
fi
if ! exists "$RUNNER" && ! exists "$WATCHER"; then
  printf 'trend pair absent on this host (neither %s nor %s exists); skipped\n' "$RUNNER" "$WATCHER"
  exit 0
fi
if ! exists "$RUNNER" || ! exists "$WATCHER"; then
  printf 'trend pair incomplete: %s present=%s, %s present=%s; refusing to swap a half pair\n' \
    "$RUNNER" "$(exists "$RUNNER" && echo yes || echo no)" "$WATCHER" "$(exists "$WATCHER" && echo yes || echo no)" >&2
  exit 1
fi
if ! is_running "$RUNNER" || ! is_running "$WATCHER"; then
  printf 'trend pair not running (%s running=%s, %s running=%s); not started and not swapped\n' \
    "$RUNNER" "$(is_running "$RUNNER" && echo yes || echo no)" "$WATCHER" "$(is_running "$WATCHER" && echo yes || echo no)"
  exit 0
fi
if at_image "$RUNNER" && at_image "$WATCHER"; then
  printf 'trend pair already at image, skipped: %s\n' "$IMAGE"
  exit 0
fi

# 1. 감시자 정지
STOPPED+="$WATCHER "
stop_watcher || fail "stop $WATCHER"
# 2. 러너 정지 (SIGINT)
STOPPED+="$RUNNER "
stop_runner "$RUNNER" || fail "stop $RUNNER"
# 3. 두 옛 컨테이너 보관 (-prev 잔재는 위에서 이미 막았다)
docker rename "$RUNNER" "${RUNNER}-prev" || fail "rename $RUNNER"
RENAMED+="$RUNNER "
docker rename "$WATCHER" "${WATCHER}-prev" || fail "rename $WATCHER"
RENAMED+="$WATCHER "
# 4. 새 러너와 첫 틱
STARTED+="$RUNNER "
runner_run || fail "docker run $RUNNER"
tick="$(wait_for_line "$RUNNER" '"decision_ts"')" || { save_failure_logs "$RUNNER"; fail "first tick of $RUNNER"; }
if grep -Eq -- "$UNHEALTHY_TICK_PATTERN" <<<"$tick"; then
  save_failure_logs "$RUNNER"
  fail "first tick of $RUNNER reported an alert event or a failed data fetch"
fi
printf 'runner first tick OK: %s -> %s\n' "$RUNNER" "$IMAGE"
# 5. 새 감시자와 verdict ok 인 첫 heartbeat
STARTED+="$WATCHER "
watcher_run || fail "docker run $WATCHER"
wait_for_line "$WATCHER" '"verdict": "ok"' >/dev/null || { save_failure_logs "$WATCHER"; fail "first heartbeat of $WATCHER"; }
# 6. 둘 다 준비된 뒤에만 옛 컨테이너의 로그를 보관하고 지운다. 보관에 실패하면 옛 컨테이너를 남기고 실패로 끝낸다.
if ! save_old_logs "${RUNNER}-prev" || ! save_old_logs "${WATCHER}-prev"; then
  printf 'the new pair is healthy and running, but the old containers were kept because their logs could not be saved; save and remove %s-prev and %s-prev by hand\n' \
    "$RUNNER" "$WATCHER" >&2
  exit 1
fi
docker rm -f "${RUNNER}-prev" "${WATCHER}-prev" >/dev/null 2>&1 \
  || printf 'warning: could not remove %s-prev or %s-prev; the next swap refuses until they are removed\n' "$RUNNER" "$WATCHER" >&2
printf 'trend pair swapped: %s and %s -> %s\n' "$RUNNER" "$WATCHER" "$IMAGE"
