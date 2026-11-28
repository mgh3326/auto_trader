#!/usr/bin/env bash
# pi 의 Binance trend 데모 러너 쌍(at-trend-demo, at-trend-watch) 교체 (hk 7185).
#
# deploy.sh 만 부른다(직접 부르지 않는다). 이 쌍은 shiftgate 나 at-upbit-ws 배포 경로에 들어 있지 않아서
# 호스트에서 이미지가 표류했다(2026-11-29 에 11-15 이미지가 돌고 있었다). 이 스크립트가 쌍을 같은 불변 digest 로 맞춘다.
#
# 실행 명세(run spec)는 이 파일에만 있다. 호스트에 손으로 만든 인자·env 파일·플래그를 따르지 않는다.
# 스크립트는 env 값을 출력하지 않는다.
#
# 교체 순서(hk 7185 Acceptance 1):
#   1. 감시자 정지      — 러너가 사라졌다고 heartbeat_missed 를 내지 않도록 감시자를 먼저 끈다.
#   2. 러너 정지.
#   3. 두 옛 컨테이너를 <이름>-prev 로 보관.
#   4. 새 러너 시작 → 첫 틱 대기.
#   5. 새 감시자 시작 → 첫 heartbeat 대기.
#   6. 둘 다 준비되면 -prev 를 제거한다.
# 실패하면 새로 띄운 것을 지우고, 옛 쌍을 러너 → 감시자 순서로 복원한 뒤 exit 1 한다(정지 순서의 역순).
#
# 쌍이 호스트에 없으면(레인 은퇴 등) 건너뛰고 건너뛴 사실을 출력한다(exit 0). 둘 중 하나만 있으면 exit 1 로 실패한다.
#
# 준비 신호(무엇을 기다리는지와 이유):
#   러너 — stdout 의 틱 결과 JSON 한 줄(`"decision_ts"`). 이 줄은 run_tick 이 반환한 뒤에만 찍힌다. 실패한 틱은
#     `{"event": "blocked"}` 이고 decision_ts 가 없어 준비로 치지 않는다. 이미지의 HEALTHCHECK 는 localhost:8000/healthz 를
#     찌르지만 러너는 HTTP 를 열지 않으므로 Docker health 는 이 컨테이너에서 healthy 가 될 수 없다. 그래서 health 를 쓰지 않는다.
#   감시자 — stdout 의 heartbeat 기록 한 줄(`"verdict"`). poll 한 번이 끝났다는 뜻이다.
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

usage() {
  cat >&2 <<'USAGE'
usage: swap-trend-pair.sh [--wait-attempts N] <ghcr.io/mgh3326/auto_trader@sha256:DIGEST>
  at-trend-demo 와 at-trend-watch 를 주어진 불변 이미지로 교체한다. 실패하면 옛 쌍을 복원하고 exit 1.
  쌍이 없으면 건너뛰고 exit 0. 하나만 있으면 exit 1.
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

# --- 상태 조회·대기 -------------------------------------------------------------------------------

exists() { docker inspect --format '{{.Id}}' "$1" >/dev/null 2>&1; }

at_image() {
  [[ "$(docker inspect --format '{{.Config.Image}}' "$1" 2>/dev/null)" == "$IMAGE" ]] \
    && [[ "$(docker inspect --format '{{.State.Running}}' "$1" 2>/dev/null)" == true ]]
}

# 컨테이너가 살아 있는 동안 로그에 pattern 이 나타날 때까지 기다린다. 죽었으면 즉시 실패한다.
wait_for_line() {
  local name="$1" pattern="$2" attempt state out
  for ((attempt=1; attempt<=WAIT_ATTEMPTS; attempt++)); do
    state="$(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null || printf false)"
    [[ "$state" == true ]] || { printf '%s is not running\n' "$name" >&2; return 1; }
    out="$(docker logs --tail 200 "$name" 2>&1 || true)"
    if grep -Eq "$pattern" <<<"$out"; then return 0; fi
    sleep "$WAIT_SLEEP_SECONDS"
  done
  printf '%s did not log its ready line within %s attempts\n' "$name" "$WAIT_ATTEMPTS" >&2
  return 1
}

save_failure_logs() {
  local name="$1" file
  file="${RUN_DIRECTORY}/swap-failure-${name}-$(date -u +%Y%m%dT%H%M%SZ).log"
  ( umask 077; docker logs --timestamps --tail 60 "$name" >"$file" 2>&1 ) \
    && printf 'failure logs saved: %s\n' "$file" >&2 \
    || printf 'warning: could not save failure logs for %s\n' "$name" >&2
}

# --- 복원 상태 -------------------------------------------------------------------------------------
# STOPPED: 정지를 시도한 이름(정지 순서). RENAMED: <이름>-prev 로 보관한 이름. STARTED: 이번 실행이 새로 띄운 이름.
STOPPED=" "
RENAMED=" "
STARTED=" "

restore_one() {
  local name="$1"
  if [[ "$STARTED" == *" ${name} "* ]]; then docker rm -f "$name" >/dev/null 2>&1 || true; fi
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

# shellcheck source=host-lock.sh
source "${SCRIPT_DIRECTORY}/host-lock.sh"
acquire_host_lock || exit "$?"

if ! exists "$RUNNER" && ! exists "$WATCHER"; then
  if exists "${RUNNER}-prev" || exists "${WATCHER}-prev"; then
    printf 'interrupted trend swap: current containers missing but -prev exists. Recover first: docker rename %s-prev %s && docker start %s; docker rename %s-prev %s && docker start %s\n' \
      "$RUNNER" "$RUNNER" "$RUNNER" "$WATCHER" "$WATCHER" "$WATCHER" >&2
    exit 1
  fi
  printf 'trend pair absent on this host (neither %s nor %s exists); skipped\n' "$RUNNER" "$WATCHER"
  exit 0
fi
if ! exists "$RUNNER" || ! exists "$WATCHER"; then
  printf 'trend pair incomplete: %s present=%s, %s present=%s; refusing to swap a half pair\n' \
    "$RUNNER" "$(exists "$RUNNER" && echo yes || echo no)" "$WATCHER" "$(exists "$WATCHER" && echo yes || echo no)" >&2
  exit 1
fi
if at_image "$RUNNER" && at_image "$WATCHER"; then
  printf 'trend pair already at image, skipped: %s\n' "$IMAGE"
  exit 0
fi

# 1. 감시자 정지
STOPPED+="$WATCHER "
docker stop -t "$STOP_TIMEOUT_SECONDS" "$WATCHER" >/dev/null || fail "stop $WATCHER"
# 2. 러너 정지
STOPPED+="$RUNNER "
docker stop -t "$STOP_TIMEOUT_SECONDS" "$RUNNER" >/dev/null || fail "stop $RUNNER"
# 3. 보관 자리는 한 세대만 둔다: 이전 세대의 -prev 는 교체가 시작될 때 버린다.
docker rm -f "${RUNNER}-prev" "${WATCHER}-prev" >/dev/null 2>&1 || true
docker rename "$RUNNER" "${RUNNER}-prev" || fail "rename $RUNNER"
RENAMED+="$RUNNER "
docker rename "$WATCHER" "${WATCHER}-prev" || fail "rename $WATCHER"
RENAMED+="$WATCHER "
# 4. 새 러너와 첫 틱
STARTED+="$RUNNER "
runner_run || fail "docker run $RUNNER"
wait_for_line "$RUNNER" '"decision_ts"' || { save_failure_logs "$RUNNER"; fail "first tick of $RUNNER"; }
printf 'runner first tick OK: %s -> %s\n' "$RUNNER" "$IMAGE"
# 5. 새 감시자와 첫 heartbeat
STARTED+="$WATCHER "
watcher_run || fail "docker run $WATCHER"
wait_for_line "$WATCHER" '"verdict"' || { save_failure_logs "$WATCHER"; fail "first heartbeat of $WATCHER"; }
# 6. 둘 다 준비된 뒤에만 옛 컨테이너를 지운다.
docker rm -f "${RUNNER}-prev" "${WATCHER}-prev" >/dev/null 2>&1 \
  || printf 'warning: could not remove %s-prev or %s-prev; the new pair is healthy\n' "$RUNNER" "$WATCHER" >&2
printf 'trend pair swapped: %s and %s -> %s\n' "$RUNNER" "$WATCHER" "$IMAGE"
