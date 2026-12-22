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
#   2. 러너 정지        — docker stop -t 60 (SIGTERM, 60초 뒤 SIGKILL). 러너는 SIGTERM 을 비정상 정지로 보고 stopped 알림을 낸다.
#      운영자 결정으로 받아들인 결과다(runbook 규칙 5).
#   3. 두 옛 컨테이너를 <이름>-prev 로 보관.
#   4. 계정 truth gate(일회용 컨테이너, 읽기 전용) — 종료 코드 0 만 PASS. 아니면 새 러너를 띄우지 않고 옛 쌍을 되돌린다.
#   5. 새 러너 시작 → 첫 틱 대기. 첫 틱에 알림 이벤트나 데이터 조회 실패가 있으면 실패한다.
#   6. 새 감시자 시작 → verdict 가 ok 인 첫 heartbeat 대기.
#   7. 둘 다 준비되면 옛 컨테이너의 로그를 보관한 뒤에만 -prev 를 제거한다.
# 실패하면 새로 띄운 것을 정지한 뒤 지우고, 옛 쌍을 러너 → 감시자 순서로 복원한다(정지 순서의 역순).
# 신호를 받아도 같은 복원을 한다. 자동 재시작 정책은 없다(운영자 결정 항목 1).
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
readonly TRUTH_GATE="at-trend-truth-gate"
# 러너와 truth gate 가 같이 쓰는 데모 플래그. 운영자 항목 2 에 따라 두 실행이 같은 값을 쓴다.
readonly -a TREND_RUNNER_ENV=(-e BINANCE_TREND_DEMO_ENABLED=true -e BINANCE_TREND_ALERT_ENABLED=true -e BINANCE_FUTURES_DEMO_ENABLED=true)
SCRIPT_DIRECTORY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_DIRECTORY="${AT_RUN_DIR:-/root/at-run}"
# 계획된 교체 표식(hk 9524). 러너가 SIGTERM 을 받았을 때 '계획된 정지'인지 판단하는 근거다.
# 표식은 러너 컨테이너에 읽기 전용으로 마운트된 디렉터리에 있다. 러너 자신의 nonce(실행 때 붙인 라벨·환경)와
# 표식의 runner_nonce 가 같을 때만 계획된 정지다. 그래서 다른 컨테이너의 표식은 맞지 않는다.
readonly SWAP_NONCE_LABEL="at.trend.swap_nonce"
SWAP_DIRECTORY="${RUN_DIRECTORY}/trend-swap"
MARKER_FILE="${SWAP_DIRECTORY}/planned-stop.json"
RUNNER_NONCE=""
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
STATUS_ONLY=false
while (($#)); do
  case "$1" in
    --status) STATUS_ONLY=true; shift ;;
    --wait-attempts) [[ $# -ge 2 && "$2" =~ ^[0-9]+$ ]] || { usage; exit 2; }; WAIT_ATTEMPTS="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    -*) usage; exit 2 ;;
    *) [[ -z "$IMAGE" ]] || { usage; exit 2; }; IMAGE="$1"; shift ;;
  esac
done
[[ "$IMAGE" =~ ^${IMAGE_REPOSITORY}@sha256:[0-9a-f]{64}$ ]] || { usage; printf 'image must be %s@sha256:<64hex>\n' "$IMAGE_REPOSITORY" >&2; exit 2; }

# --- 실행 명세: 여기서만 정한다 -------------------------------------------------------------------

# 자동 재시작 정책은 없다(운영자 결정 decision/2026-11-29/at-deploy-grant-and-7185 항목 1): 호스트가 재부팅되면
# 쌍은 다음 배포나 수동 시작 전까지 내려가 있다.
runner_run() {
  docker run -d --init --name "$RUNNER" --network host \
    --user appuser --workdir /app \
    --label "${SWAP_NONCE_LABEL}=${RUNNER_NONCE}" \
    -e "AT_TREND_SWAP_NONCE=${RUNNER_NONCE}" \
    -v "${SWAP_DIRECTORY}:/run/at-trend-swap:ro" \
    --env-file "$ENV_API" --env-file "$ENV_SCHEDULER" \
    "${TREND_RUNNER_ENV[@]}" \
    "$IMAGE" python -m scripts.binance_trend_demo --loop --confirm-demo >/dev/null
}

watcher_run() {
  docker run -d --init --name "$WATCHER" --network host \
    --user appuser --workdir /app \
    --env-file "$ENV_API" --env-file "$ENV_SCHEDULER" \
    -e BINANCE_TREND_ALERT_ENABLED=true \
    "$IMAGE" python -m scripts.binance_trend_heartbeat_watch --loop --miss-minutes 10 --poll-seconds 60 >/dev/null
}

# 계정 truth gate(읽기 전용, 운영자 항목 2): 새 이미지에서 일회용 컨테이너로 같은 env 파일과 러너 플래그를 쓴다.
# 종료 코드 0 만 PASS 다. 그 밖(2 = FAIL, 시작 실패, 크래시)은 모두 실패로 보고 새 러너를 띄우지 않는다.
truth_gate_run() {
  docker run --rm --init --name "$TRUTH_GATE" --network host \
    --user appuser --workdir /app \
    --env-file "$ENV_API" --env-file "$ENV_SCHEDULER" \
    "${TREND_RUNNER_ENV[@]}" \
    "$IMAGE" python -m scripts.binance_trend_truth_gate --confirm-demo
}

# --- 상태 조회·대기·정지 ---------------------------------------------------------------------------

exists() { docker inspect --format '{{.Id}}' "$1" >/dev/null 2>&1; }

new_nonce() { od -An -N16 -tx1 /dev/urandom | tr -d ' \n'; }

# 계획된 교체 표식: 정지 직전에 옛 러너의 nonce 라벨을 읽어 파일로 쓴다(hk 9524).
# 라벨이 없으면(이 변경 전에 뜬 컨테이너) 표식을 쓰지 않는다. 그 정지는 예전처럼 알림이 난다.
planned_stop_marker_write() {
  local nonce tmp
  nonce="$(docker inspect --format '{{index .Config.Labels "at.trend.swap_nonce"}}' "$RUNNER" 2>/dev/null || true)"
  [[ "$nonce" =~ ^[0-9a-f]{32}$ ]] || return 1
  tmp="$(umask 077; mktemp "${SWAP_DIRECTORY}/.planned-stop.XXXXXX")" || return 1
  if printf '{"runner_nonce": "%s", "container": "%s", "written_at": %s}\n' \
      "$nonce" "$RUNNER" "$(date -u +%s)" >"$tmp" && chmod 0644 "$tmp" && mv -f -- "$tmp" "$MARKER_FILE"; then
    return 0
  fi
  rm -f -- "$tmp"
  return 1
}

# 표식은 교체가 끝나거나 실패할 때, 그리고 다음 교체가 시작할 때 지운다(stale 표식은 TTL 밖이라 무효다).
planned_stop_marker_clear() { rm -f -- "$MARKER_FILE" 2>/dev/null || true; }

is_running() {
  [[ "$(docker inspect --format '{{.State.Running}}' "$1" 2>/dev/null || true)" == true ]] \
    && [[ "$(docker inspect --format '{{.State.Restarting}}' "$1" 2>/dev/null || true)" != true ]]
}

# 쌍 상태 판독기(단일 출처): 닫힌 토큰 하나를 stdout 에 낸다. deploy.sh 도 이것을 쓴다.
#   absent        둘 다 없음
#   leftover      <이름>-prev 잔재가 있다(교체가 끝나지 않았다)
#   mixed         하나만 있거나, 하나만 실행 중이거나, 재시작 루프 중인 것이 있다
#   stopped       둘 다 있고 둘 다 멈춰 있다
#   at_target     둘 다 실행 중이고 둘 다 목표 이미지다
#   off_target    둘 다 실행 중인데 목표가 아닌 이미지가 있다
trend_status() {
  local ref="$1" name present=0 running=0 at=0 restarting=0 image
  for name in "$RUNNER" "$WATCHER"; do
    if exists "${name}-prev"; then printf 'leftover\n'; return 0; fi
  done
  for name in "$RUNNER" "$WATCHER"; do
    if exists "$name"; then present=$((present + 1)); fi
    if [[ "$(docker inspect --format '{{.State.Restarting}}' "$name" 2>/dev/null || true)" == true ]]; then
      restarting=$((restarting + 1))
    fi
    if is_running "$name"; then
      running=$((running + 1))
      image="$(docker inspect --format '{{.Config.Image}}' "$name" 2>/dev/null || true)"
      if [[ "$image" == "$ref" ]]; then at=$((at + 1)); fi
    fi
  done
  if ((present == 0)); then printf 'absent\n'; return 0; fi
  if ((present == 1 || restarting > 0 || running == 1)); then printf 'mixed\n'; return 0; fi
  if ((running == 0)); then printf 'stopped\n'; return 0; fi
  if ((at == 2)); then printf 'at_target\n'; else printf 'off_target\n'; fi
}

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

# 러너 정지: docker stop -t 60 (운영자 항목 4). docker stop 은 SIGTERM 을 보내고 60초 뒤에만 SIGKILL 한다.
# 60초는 진행 중인 틱(바 조회·주문 대사)을 끝내고 프로세스가 나갈 시간이다. 프로세스가 나가면 세션 advisory
# 잠금(auto_trader:binance_trend_runner)이 풀린다. 러너는 SIGTERM 을 비정상 정지로 보고 stopped 알림을 낸다
# (runbook 규칙 5). 이 알림은 운영자 결정으로 받아들인다. 명령이 실패하면 호출자가 옛 컨테이너를 지우지 않는다.
stop_runner() {
  local name="$1"
  is_running "$name" || return 0
  docker stop -t "$STOP_TIMEOUT_SECONDS" "$name" >/dev/null || return 1
  ! is_running "$name"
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

# 복원은 bookkeeping 이 아니라 살아 있는 상태에서 결정한다. rename 이 성공하고 기록 전에 신호가 와도 <이름>-prev 가 보이므로
# 되돌린다. 새로 띄운 것을 지우기 전에는 반드시 정지를 확인하고, 정지하지 못하면 이름을 점유한 채 그대로 두고 실패한다.
restore_one() {
  local name="$1" prev="${1}-prev"
  if [[ "$STARTED" == *" ${name} "* ]]; then
    # 새 것을 지우기 전에 멈춘다. 틱 중간에 SIGKILL 이 떨어지면 주문 의도가 sending 으로 남을 수 있다.
    if [[ "$name" == "$RUNNER" ]]; then
      stop_runner "$name" || {
        printf 'NEW RUNNER STILL RUNNING: %s could not be stopped, so it was not removed and the old runner was not restored; it may keep placing demo orders. Stop %s by hand now.\n' "$name" "$name" >&2
        return 1
      }
    else
      stop_watcher || {
        printf 'NEW WATCHER STILL RUNNING: %s could not be stopped; stop it by hand.\n' "$name" >&2
        return 1
      }
    fi
    docker rm -f "$name" >/dev/null 2>&1 || true
  fi
  if exists "$prev"; then
    if exists "$name"; then
      printf 'RESTORE BLOCKED: %s exists next to %s-prev; resolve it by hand\n' "$name" "$name" >&2
      return 1
    fi
    docker rename "$prev" "$name" && docker start "$name" >/dev/null \
      || { printf 'RESTORE FAILED for %s: rename/start %s-prev by hand\n' "$name" "$name" >&2; return 1; }
    printf 'restored: %s\n' "$name" >&2
  elif [[ "$STOPPED" == *" ${name} "* ]] && exists "$name"; then
    docker start "$name" >/dev/null \
      || { printf 'RESTORE FAILED for %s: start by hand\n' "$name" >&2; return 1; }
    printf 'restarted: %s\n' "$name" >&2
  fi
}

# 정지 순서의 역순: 감시자를 먼저 껐으므로 러너가 먼저 돌아와야 한다. 러너를 되돌리지 못했으면 감시자는 멈춘 채 둔다
# (감시자가 정체를 모르는 러너를 감시하게 두지 않는다).
restore_pair() {
  if ! restore_one "$RUNNER"; then
    # 새 감시자가 떠 있으면 멈추지 않는다: 러너를 감시하는 유일한 탐지기다. 실제 상태를 말한다.
    local watcher_state="stopped"
    if is_running "$WATCHER"; then watcher_state="running"; fi
    printf 'the runner could not be restored; check %s by hand before anything else. The new watcher %s is %s and the old one is %s-prev.\n' \
      "$RUNNER" "$WATCHER" "$watcher_state" "$WATCHER" >&2
    return 1
  fi
  restore_one "$WATCHER"
}

fail() {
  trap - INT TERM HUP
  planned_stop_marker_clear
  printf 'trend pair swap FAILED at %s; restoring the previous pair\n' "$1" >&2
  if ! restore_pair; then
    printf 'trend pair restore incomplete; check both containers by hand\n' >&2
    exit 1
  fi
  exit 1
}

on_signal() {
  trap - INT TERM HUP
  planned_stop_marker_clear
  printf 'trend pair swap interrupted by a signal; restoring the previous pair\n' >&2
  restore_pair || printf 'trend pair restore incomplete; check both containers by hand\n' >&2
  exit 1
}

if [[ "$STATUS_ONLY" == true ]]; then
  # 읽기 전용: 잠금을 잡지 않고 컨테이너를 건드리지 않는다.
  trend_status "$IMAGE"
  exit 0
fi

# shellcheck source=host-lock.sh
source "${SCRIPT_DIRECTORY}/host-lock.sh"
acquire_host_lock || exit "$?"
trap on_signal INT TERM HUP
# 이전 교체의 표식이 남아 있어도 이번 교체가 이어받지 않는다(hk 9524 reset). 표식 디렉터리는 정지 전에 있어야 한다.
mkdir -p -- "$SWAP_DIRECTORY" || { printf 'cannot create %s\n' "$SWAP_DIRECTORY" >&2; exit 1; }
# 0755 명시: 수동 배포의 umask 077 이 디렉터리를 0700 으로 만들면 러너(appuser)가 마운트 안을 읽지 못한다.
chmod 0755 "$SWAP_DIRECTORY" || { printf 'cannot chmod %s\n' "$SWAP_DIRECTORY" >&2; exit 1; }
planned_stop_marker_clear

# 0. 상태 판독 한 번으로 분기한다. 판단은 토큰으로만 한다.
state="$(trend_status "$IMAGE")"
case "$state" in
  leftover)
    printf 'interrupted or unfinished trend swap: %s-prev or %s-prev exists. Keep its logs (docker logs --timestamps <name>-prev > file), then either remove it (docker rm -f <name>-prev) or restore it (docker rename <name>-prev <name> && docker start <name>) by hand, then rerun\n' \
      "$RUNNER" "$WATCHER" >&2
    exit 1 ;;
  absent)
    printf 'trend pair absent on this host (neither %s nor %s exists); skipped\n' "$RUNNER" "$WATCHER"
    exit 0 ;;
  mixed)
    printf 'trend pair is mixed (%s and %s are not both present and running); refusing. Resolve it by hand.\n' "$RUNNER" "$WATCHER" >&2
    exit 1 ;;
  stopped)
    printf 'trend pair stopped on this host (both containers are down); not started and not swapped\n'
    exit 0 ;;
  at_target)
    printf 'trend pair already at image, skipped: %s\n' "$IMAGE"
    exit 0 ;;
esac

# 0b. nonce 는 어떤 컨테이너도 멈추기 전에 만들고 검증한다. 여기서 실패하면 쌍은 그대로다(hk 9524 review).
RUNNER_NONCE="$(new_nonce)" || { printf 'cannot make a swap nonce; nothing was stopped\n' >&2; exit 1; }
[[ "$RUNNER_NONCE" =~ ^[0-9a-f]{32}$ ]] || { printf 'swap nonce is malformed; nothing was stopped\n' >&2; exit 1; }
# 1. 감시자 정지
STOPPED+="$WATCHER "
stop_watcher || fail "stop $WATCHER"
# 2. 러너 정지 (SIGTERM). 정지 직전에 계획된 교체 표식을 쓴다. 쓰지 못하면 그 정지는 알림이 난다.
STOPPED+="$RUNNER "
if planned_stop_marker_write; then
  printf 'planned swap marker written for %s\n' "$RUNNER" >&2
else
  printf 'warning: no planned swap marker for %s (its stop will alert)\n' "$RUNNER" >&2
fi
stop_runner "$RUNNER" || fail "stop $RUNNER"
# 3. 두 옛 컨테이너 보관 (-prev 잔재는 위에서 이미 막았다)
docker rename "$RUNNER" "${RUNNER}-prev" || fail "rename $RUNNER"
RENAMED+="$RUNNER "
docker rename "$WATCHER" "${WATCHER}-prev" || fail "rename $WATCHER"
RENAMED+="$WATCHER "
# 4. truth gate 가 PASS 해야만 새 러너를 띄운다. FAIL 이면 옛 쌍을 되돌린다.
gate_out="$(umask 077; mktemp "${RUN_DIRECTORY}/truth-gate-XXXXXX.json")" || fail "truth gate output file"
if truth_gate_run >"$gate_out" 2>&1; then
  printf 'truth gate PASS (%s)\n' "$gate_out"
else
  printf 'truth gate did not PASS (exit %s); the new runner was not started (%s)\n' "$?" "$gate_out" >&2
  fail "truth gate"
fi
# 5. 새 러너와 첫 틱
STARTED+="$RUNNER "
runner_run || fail "docker run $RUNNER"
tick="$(wait_for_line "$RUNNER" '"decision_ts"')" || { save_failure_logs "$RUNNER"; fail "first tick of $RUNNER"; }
if grep -Eq -- "$UNHEALTHY_TICK_PATTERN" <<<"$tick"; then
  save_failure_logs "$RUNNER"
  fail "first tick of $RUNNER reported an alert event or a failed data fetch"
fi
printf 'runner first tick OK: %s -> %s\n' "$RUNNER" "$IMAGE"
# 6. 새 감시자와 verdict ok 인 첫 heartbeat
STARTED+="$WATCHER "
watcher_run || fail "docker run $WATCHER"
wait_for_line "$WATCHER" '"verdict": "ok"' >/dev/null || { save_failure_logs "$WATCHER"; fail "first heartbeat of $WATCHER"; }
# 여기가 커밋 지점이다: 둘 다 준비되었다. 이후에는 신호로 복원하지 않는다(새 쌍을 지우면 안 된다).
trap - INT TERM HUP
STARTED=" "
RENAMED=" "
# 표식은 새 쌍이 준비된 뒤 지운다. 옛 컨테이너의 로그 보관이 실패해도 표식은 남기지 않는다.
planned_stop_marker_clear
# 7. 둘 다 준비된 뒤에만 옛 컨테이너의 로그를 보관하고 지운다. 보관에 실패하면 옛 컨테이너를 남기고 실패로 끝낸다.
if ! save_old_logs "${RUNNER}-prev" || ! save_old_logs "${WATCHER}-prev"; then
  printf 'the new pair is healthy and running, but the old containers were kept because their logs could not be saved; save and remove %s-prev and %s-prev by hand\n' \
    "$RUNNER" "$WATCHER" >&2
  exit 1
fi
docker rm -f "${RUNNER}-prev" "${WATCHER}-prev" >/dev/null 2>&1 \
  || printf 'warning: could not remove %s-prev or %s-prev; the next swap refuses until they are removed\n' "$RUNNER" "$WATCHER" >&2
printf 'trend pair swapped: %s and %s -> %s\n' "$RUNNER" "$WATCHER" "$IMAGE"
