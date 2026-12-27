#!/usr/bin/env bash
# pi 싱글턴 컨테이너(at-upbit-ws) 교체 (hk 5617, hk 5753 에서 at-worker 제외).
#
# TaskIQ worker(at-worker)는 hk 5753 에 은퇴해 이 스크립트가 더 이상 다루지 않는다. 남은 싱글턴은 upbit websocket
# 하나다(hk 5758 전까지 범위 밖). shiftgate 는 HTTP 서비스(binds + health 필수)만 다루고, upbit websocket 은 한 번에
# 하나만 있어야 하는 싱글턴이라 shiftgate 범위 밖이다(shiftgate docs/design.md "gap"). 현재 at-swap 동작 그대로
# 이 스크립트가 같은 digest 로 교체한다:
#   옛 컨테이너 정지(-t 60) → <이름>-prev 로 보관 → 새 digest 로 docker run → 로그/상태 확인.
#   어느 하나라도 실패하면 이미 바꾼 것까지 역순으로 옛 컨테이너를 복원하고 exit 1.
# 이미 그 이미지로 실행 중인 싱글턴은 건드리지 않는다(재시도·재개가 멱등). 호스트 배포 잠금을 잡는다(host-lock.sh).
# deployed-digest 는 여기서 쓰지 않는다: shiftgate 두 서비스와 싱글턴이 모두 성공한 뒤 deploy.sh 가 한 번 쓴다.
# 이 스크립트는 타이머를 설치하지 않고 직접 부르지 않는다: deploy.sh 만 부른다(수동 실행이든 follow.sh 든).
set -Eeuo pipefail

readonly IMAGE_REPOSITORY="ghcr.io/mgh3326/auto_trader"
SCRIPT_DIRECTORY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_DIRECTORY="${AT_RUN_DIR:-/root/at-run}"
ENV_API="${AT_ENV_API:-/srv/at/secrets/.env.api}"
ENV_SCHEDULER="${AT_ENV_SCHEDULER:-/srv/at/secrets/.env.scheduler}"
WAIT_ATTEMPTS="${AT_SWAP_WAIT_ATTEMPTS:-60}"
WAIT_SLEEP_SECONDS="${AT_SWAP_WAIT_SLEEP:-2}"
STOP_TIMEOUT_SECONDS=60

usage() {
  cat >&2 <<'USAGE'
usage: swap-singletons.sh [--wait-attempts N] <ghcr.io/mgh3326/auto_trader@sha256:DIGEST>
  at-upbit-ws 를 주어진 불변 이미지로 교체한다. 실패하면 옛 컨테이너를 복원하고 exit 1.
  환경 변수: AT_RUN_DIR AT_ENV_API AT_ENV_SCHEDULER AT_SWAP_WAIT_ATTEMPTS AT_SWAP_WAIT_SLEEP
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

SINGLETONS=(at-upbit-ws)
log_pattern() {
  case "$1" in
    at-upbit-ws) printf 'connected=True' ;;
  esac
}
run_command() {
  case "$1" in
    at-upbit-ws) printf '%s\n' '/app/.venv/bin/python websocket_monitor.py --mode upbit' ;;
  esac
}

exists() { docker inspect --format '{{.Id}}' "$1" >/dev/null 2>&1; }

# SWAPPED: 이번 실행이 건드린 컨테이너(역순 복원용). HAD_OLD: 그중 옛 컨테이너를 <이름>-prev 로 보관한 것(공백 구분).
SWAPPED=()
HAD_OLD=" "

save_failure_logs() {
  local name="$1" file
  file="${RUN_DIRECTORY}/swap-failure-${name}-$(date -u +%Y%m%dT%H%M%SZ).log"
  ( umask 077; docker logs --timestamps --tail 60 "$name" >"$file" 2>&1 ) \
    && printf 'failure logs saved: %s\n' "$file" >&2 \
    || printf 'warning: could not save failure logs for %s\n' "$name" >&2
}

restore_one() {
  local name="$1"
  docker rm -f "$name" >/dev/null 2>&1 || true
  if [[ "$HAD_OLD" == *" ${name} "* ]]; then
    docker rename "${name}-prev" "$name" && docker start "$name" >/dev/null \
      || { printf 'RESTORE FAILED for %s: rename/start %s-prev by hand\n' "$name" "$name" >&2; return 1; }
    printf 'restored: %s\n' "$name" >&2
  fi
}

restore_all() {
  local i rc=0
  for ((i=${#SWAPPED[@]}-1; i>=0; i--)); do restore_one "${SWAPPED[i]}" || rc=1; done
  return "$rc"
}

wait_ready() {
  local name="$1" pattern attempt state
  pattern="$(log_pattern "$name")"
  for ((attempt=1; attempt<=WAIT_ATTEMPTS; attempt++)); do
    state="$(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null || printf false)"
    [[ "$state" == true ]] || { printf '%s is not running\n' "$name" >&2; return 1; }
    if docker logs --tail 100 "$name" 2>&1 | grep -Eq "$pattern"; then return 0; fi
    sleep "$WAIT_SLEEP_SECONDS"
  done
  printf '%s did not log ready within %s attempts\n' "$name" "$WAIT_ATTEMPTS" >&2
  return 1
}

# Upbit 주문 종료 때 그 주문만 부기하는 스위치는 이 컨테이너에만 준다(공유 env 파일은 바꾸지 않는다).
# 근거: decision/2026-12-27/at-upbit-fill-booking-on-event. 끄려면 이 값을 false 로 바꾸고 다시 교체한다.
extra_env() {
  case "$1" in
    at-upbit-ws) printf '%s\n' '-e UPBIT_LIVE_AUTO_RECONCILE_ENABLED=true' ;;
  esac
}

start_new() {
  local name="$1"
  local -a cmd extra
  read -r -a cmd <<<"$(run_command "$name")"
  read -r -a extra <<<"$(extra_env "$name")"
  docker run -d --init --name "$name" --restart unless-stopped --network host \
    --env-file "$ENV_API" --env-file "$ENV_SCHEDULER" \
    "${extra[@]}" "$IMAGE" "${cmd[@]}" >/dev/null
}

already_at_image() {
  local name="$1"
  [[ "$(docker inspect --format '{{.Config.Image}}' "$name" 2>/dev/null)" == "$IMAGE" ]] \
    && [[ "$(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null)" == true ]]
}

swap_one() {
  local name="$1"
  if already_at_image "$name"; then
    printf 'already at image, skipped: %s\n' "$name"
    return 0
  fi
  if ! exists "$name" && exists "${name}-prev"; then
    # 이전 실행이 옛 컨테이너를 보관한 직후 끊겼다: 이 상태에서 새로 띄우다 실패하면 복원할 대상을 잃는다.
    printf 'interrupted swap: %s is missing but %s-prev exists. Recover first: docker rename %s-prev %s && docker start %s\n' "$name" "$name" "$name" "$name" "$name" >&2
    return 1
  fi
  if exists "$name"; then
    # 보관 자리는 한 세대만 둔다: 직전 세대는 이번 교체가 시작될 때 버린다.
    docker rm -f "${name}-prev" >/dev/null 2>&1 || true
    docker stop -t "$STOP_TIMEOUT_SECONDS" "$name" >/dev/null || { printf 'could not stop %s\n' "$name" >&2; docker start "$name" >/dev/null 2>&1 || true; return 1; }
    docker rename "$name" "${name}-prev" || { docker start "$name" >/dev/null 2>&1 || true; return 1; }
    HAD_OLD="${HAD_OLD}${name} "
  fi
  SWAPPED+=("$name")
  start_new "$name" || { printf 'docker run failed for %s\n' "$name" >&2; return 1; }
  wait_ready "$name" || { save_failure_logs "$name"; return 1; }
  printf 'swapped: %s -> %s\n' "$name" "$IMAGE"
}

# shellcheck source=host-lock.sh
source "${SCRIPT_DIRECTORY}/host-lock.sh"
acquire_host_lock || exit "$?"

for name in "${SINGLETONS[@]}"; do
  if ! swap_one "$name"; then
    printf 'singleton swap FAILED at %s; restoring previous containers\n' "$name" >&2
    restore_all || exit 1
    exit 1
  fi
done
printf 'singletons OK: %s\n' "${SINGLETONS[*]}"
