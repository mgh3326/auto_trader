"""hk 5617: pi 의 shiftgate 배포 산출물(services.yaml, 싱글턴 스크립트, deploy.sh, 런북) 정적·셸 검증.

pi 호스트·DB·브로커 접근 없이 돈다: docker/shiftgate/게이트는 전부 가짜이고, 설정 규칙은
shiftgate f8a11c6 의 internal/config/config.go validate 를 테스트 안에 옮겨 적었다(고정 커밋 기준).
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
PI = REPO / "deploy" / "shiftgate" / "pi"
SERVICES = PI / "services.yaml"
CUTOVER = PI / "services.cutover.yaml"
DEPLOY_SH = PI / "deploy.sh"
SWAP_SH = PI / "swap-singletons.sh"
HOST_LOCK = PI / "host-lock.sh"
RUNBOOK = REPO / "docs" / "runbooks" / "pi-shiftgate-deploy.md"
GATE = REPO / "scripts" / "deploy_ci_gate.py"
BASH = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").is_file() else "bash"

IMAGE = "ghcr.io/mgh3326/auto_trader"
DIGEST_HEX = "1" * 64
PINNED = f"{IMAGE}@sha256:{DIGEST_HEX}"

# shiftgate f8a11c6 config.go managedRunFlags (run_args 로 쓸 수 없는 플래그).
MANAGED_RUN_FLAGS = {
    "--name", "--label", "-l", "--network", "--net", "-p", "--publish", "-P", "--publish-all",
    "--env-file", "-e", "--env", "--rm", "-d", "--detach", "--restart", "-i", "-t",
    "--interactive", "--tty", "--privileged", "--pid", "--ipc", "--userns", "--uts", "--cap-add",
    "--security-opt", "--device", "--entrypoint", "--log-driver", "--log-opt",
}  # fmt: skip

# 현재 at-swap 정본 인자(brief 의 Key interfaces). 이 목록이 이 테스트의 독립된 기준이다.
AT_SWAP_ENV_FILES = ["/srv/at/secrets/.env.api", "/srv/at/secrets/.env.scheduler"]
AT_SWAP_API_COMMAND = [
    "/app/.venv/bin/uvicorn",
    "app.main:app",
    "--host",
    "127.0.0.1",
    "--port",
    "8000",
]
AT_SWAP_MCP_ENV = {
    "MCP_PROFILE": "default",
    "MCP_HOST": "100.90.137.33",
    "MCP_PORT": "8765",
    "MCP_TYPE": "streamable-http",
    "MCP_PATH": "/mcp",
    "MCP_USER_ID": "1",
    "AUTO_TRADER_COLOR": "pi",
    "MCP_HEARTBEAT_PATH": "/var/run/auto-trader/mcp-heartbeat/mcp-pi.json",
}
AT_SWAP_MCP_VOLUMES = [
    "-v", "/root/at-run/mcp-heartbeat:/var/run/auto-trader/mcp-heartbeat",
    "-v", "/etc/machine-id:/etc/machine-id:ro",
]  # fmt: skip
AT_SWAP_MCP_COMMAND = ["python", "-m", "app.mcp_server.main"]
# hk 5753: at-worker 는 pi 배포에서 빠졌다(TaskIQ worker 은퇴). 싱글턴은 upbit websocket 하나뿐이다.
AT_SWAP_SINGLETON_COMMANDS = {
    "at-upbit-ws": "/app/.venv/bin/python websocket_monitor.py --mode upbit",
}


def load(path: Path = SERVICES) -> dict:
    return yaml.safe_load(path.read_text())


def service(name: str, path: Path = SERVICES) -> dict:
    return next(s for s in load(path)["services"] if s["name"] == name)


def bind_host_port(bind: str) -> tuple[str, int]:
    host, _, port = bind.rpartition(":")
    return host, int(port)


# --- (a) services.yaml 이 shiftgate 규칙을 지킨다 -------------------------------------------


@pytest.mark.parametrize("path", [SERVICES, CUTOVER])
def test_services_follow_shiftgate_config_rules(path: Path) -> None:
    config = load(path)
    haproxy = config["haproxy"]
    allowed = set()
    for address in haproxy["allowed_binds"]:
        ip = ipaddress.ip_address(address)
        assert not ip.is_unspecified, "와일드카드는 allowed_binds 에 둘 수 없다"
        allowed.add(ip)
    assert allowed == {
        ipaddress.ip_address("127.0.0.1"),
        ipaddress.ip_address("100.90.137.33"),
    }
    assert not haproxy.get("allow_wildcard_bind", False)
    assert any("{config}" in part for part in haproxy["check"])
    assert all(haproxy[key].startswith("/") for key in ("config", "socket"))

    names, binds, colour_ports = set(), {}, {}
    for svc in config["services"]:
        assert re.fullmatch(r"[a-z][a-z0-9-]{0,40}", svc["name"])
        assert svc["name"] not in names
        names.add(svc["name"])
        assert svc["mode"] in ("http", "tcp")
        assert svc["binds"], "binds 가 비어 있다"
        for bind in svc["binds"]:
            host, port = bind_host_port(bind)
            ip = ipaddress.ip_address(
                host
            )  # 호스트는 IP 여야 한다(빈 호스트·* 는 와일드카드)
            assert not ip.is_unspecified
            assert ip in allowed, f"{bind} 가 allowed_binds 밖이다"
            assert bind not in binds
            binds[bind] = svc["name"]
        assert re.fullmatch(
            r"[a-z0-9]+([._-][a-z0-9]+)*(:[0-9]+)?(/[a-z0-9]+([._-][a-z0-9]+)*)*",
            svc["image"],
        )
        blue, green = svc["ports"]["blue"], svc["ports"]["green"]
        assert blue != green
        for port in (blue, green):
            assert 1 <= port <= 65535
            assert port not in colour_ports, f"색 포트 {port} 충돌"
            colour_ports[port] = svc["name"]
        assert svc["network"] == "host"
        assert "container_port" not in svc  # network: host 에서는 의미가 없다
        assert all(path.startswith("/") for path in svc["env_files"])
        assert "PORT" not in svc.get("env", {})
        for key in svc.get("env", {}):
            assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
        health = svc["health"]
        assert ("http" in health) != bool(health.get("tcp"))
        assert health["http"].startswith("/")
        assert yaml_duration(health["timeout"]) >= yaml_duration(health["interval"]) > 0
    # 루프백 바인드는 색 포트와 같으면 안 된다(shiftgate validate 의 마지막 검사).
    for bind, name in binds.items():
        host, port = bind_host_port(bind)
        if ipaddress.ip_address(host).is_loopback:
            assert port not in colour_ports, f"{name}: {bind} 가 색 포트와 충돌"


def yaml_duration(text: str) -> float:
    match = re.fullmatch(r"(\d+)(ms|s|m|h)", str(text))
    assert match, text
    return int(match[1]) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[match[2]]


@pytest.mark.parametrize("path", [SERVICES, CUTOVER])
def test_run_args_never_set_managed_flags(path: Path) -> None:
    for svc in load(path)["services"]:
        for arg in svc.get("run_args", []):
            flag = arg.split("=", 1)[0]
            assert flag not in MANAGED_RUN_FLAGS, (
                f"{svc['name']}: run_args 에 금지 플래그 {flag}"
            )
            if arg.startswith("-") and not arg.startswith("--") and len(arg) > 2:
                for letter in arg[1:]:
                    assert (
                        f"-{letter}" not in MANAGED_RUN_FLAGS or not letter.islower()
                    ), arg
                    if not letter.islower():
                        break


def test_no_secret_values_and_env_files_are_paths_only() -> None:
    text = SERVICES.read_text()
    config = load()
    for svc in config["services"]:
        for path in svc["env_files"]:
            assert path.startswith("/srv/at/secrets/.env."), path
        for key, value in svc.get("env", {}).items():
            assert not re.search(r"TOKEN|SECRET|PASSWORD|API_KEY", key), key
            assert not re.search(r"\b(sk-|ghp_|xox)", str(value))
    assert (
        "MCP_AUTH_TOKEN" not in text.replace("# ", "") or "MCP_AUTH_TOKEN=" not in text
    )
    assert "registry_auth_file" not in text and "pre_deploy" not in text


def test_no_follow_or_scheduler_in_deliverables() -> None:
    for path in (SERVICES, CUTOVER, DEPLOY_SH, SWAP_SH):
        body = path.read_text()
        assert (
            "shiftgate follow" not in body
            and "crontab" not in body
            and "systemctl enable" not in body
        )
    assert "registry_auth_file" not in SERVICES.read_text()  # follow 전용 키


def test_cutover_differs_only_in_the_two_binds() -> None:
    real, temporary = load(SERVICES), load(CUTOVER)
    assert real["services"][0]["binds"] == ["127.0.0.1:8000"]
    assert real["services"][1]["binds"] == ["100.90.137.33:8765"]
    assert temporary["services"][0]["binds"] == ["127.0.0.1:8100"]
    assert temporary["services"][1]["binds"] == ["100.90.137.33:8865"]
    for config in (real, temporary):
        for svc in config["services"]:
            svc.pop("binds")
    assert real == temporary


# --- (e)/2 현재 at-swap 인자와 같은 env·볼륨·명령 ----------------------------------------------


def test_env_files_and_network_match_at_swap_for_both_services() -> None:
    # 의도된 차이(hk 9342): at-mcp 만 Binance 실계좌 읽기 키 파일을 마지막에 더 읽는다.
    extra = {"at-api": [], "at-mcp": ["/srv/at/secrets/.env.binance-live"]}
    for name in ("at-api", "at-mcp"):
        svc = service(name)
        assert (
            svc["env_files"] == AT_SWAP_ENV_FILES + extra[name]
        )  # 순서 포함: 뒤가 이긴다
        assert svc["network"] == "host"
    assert load()["log"] == {
        "driver": "daemon"
    }  # at-swap 은 로그 드라이버를 지정하지 않는다


def test_at_api_command_matches_at_swap() -> None:
    svc = service("at-api")
    port = svc["ports"]["blue"]
    assert [a.replace("{port}", "8000") for a in svc["args"]] == AT_SWAP_API_COMMAND
    # 앱 호스트는 바인드 호스트와 같고, HAProxy 바인드 포트가 at-swap 의 포트다.
    assert svc["binds"] == ["127.0.0.1:8000"] and port != 8000
    assert "env" not in svc  # at-swap 의 at-api 는 -e 가 없다


def test_at_mcp_env_volumes_and_command_match_at_swap() -> None:
    svc = service("at-mcp")
    env = {k: str(v) for k, v in svc["env"].items()}
    bind_host, bind_port = bind_host_port(svc["binds"][0])
    # 의도된 차이 둘: 앱은 루프백 색 포트에서 뜨고, at-swap 이 직접 쓰던 tailnet 주소·포트는 HAProxy 바인드가 이어받는다.
    assert (
        env.pop("MCP_HOST") == "127.0.0.1" and AT_SWAP_MCP_ENV["MCP_HOST"] == bind_host
    )
    assert env.pop("MCP_PORT") == "{port}" and AT_SWAP_MCP_ENV["MCP_PORT"] == str(
        bind_port
    )
    # 의도된 차이(hk 9342): 읽기 전용 binance_live_get_account 게이트.
    assert env.pop("BINANCE_LIVE_ACCOUNT_READ_ENABLED") == "true"
    expected = {
        k: v for k, v in AT_SWAP_MCP_ENV.items() if k not in ("MCP_HOST", "MCP_PORT")
    }
    # 색 전개({color})는 at-swap 의 고정 이름 pi 와 같은 모양이어야 한다.
    assert {k: v.replace("{color}", "pi") for k, v in env.items()} == expected
    assert env["MCP_PROFILE"] == "default" and env["MCP_PROFILE"].strip()  # #1189
    assert svc["run_args"] == ["--init", *AT_SWAP_MCP_VOLUMES]
    assert svc["args"] == AT_SWAP_MCP_COMMAND
    ports = svc["ports"]
    assert bind_port not in (ports["blue"], ports["green"])


def test_mcp_streaming_timeouts_and_health_rationale() -> None:
    config = load()
    timeouts = config["haproxy"]["timeouts"]
    for key in ("client", "server", "tunnel"):
        assert yaml_duration(timeouts[key]) >= 3600, (
            f"MCP 스트림이 {key} 타임아웃에 끊긴다"
        )
    mcp = service("at-mcp")
    assert (
        mcp["health"]["http"] == "/health"
    )  # 인증 없는 GET. /mcp 는 토큰이 필요해 쓸 수 없다
    assert service("at-api")["health"]["http"] == "/healthz"
    assert (
        yaml_duration(mcp["drain_timeout"]) <= 600
    )  # 드레인은 서비스 잠금을 잡은 채 CLI 를 막는다
    text = SERVICES.read_text()
    assert "/health" in text and "스트림" in text  # 근거가 파일에 적혀 있다


# --- 싱글턴 스크립트(가짜 docker) -----------------------------------------------------------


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
      *Config.Image*) [[ -f "$S/i/$name" ]] || exit 1; cat "$S/i/$name" ;;
      *) echo "id-$name" ;;
    esac ;;
  stop) name="${@: -1}"; echo false > "$S/r/$name" ;;
  rename) mv "$S/c/$1" "$S/c/$2"; mv "$S/r/$1" "$S/r/$2"; [[ ! -f "$S/i/$1" ]] || mv "$S/i/$1" "$S/i/$2" ;;
  rm) name="${@: -1}"; rm -f "$S/c/$name" "$S/r/$name" "$S/i/$name" ;;
  start) echo true > "$S/r/$1" ;;
  run)
    name=""; prev=""; image=""
    for arg in "$@"; do
      [[ "$prev" == --name ]] && name="$arg"
      [[ "$arg" == ghcr.io/* ]] && image="$arg"
      prev="$arg"
    done
    [[ "$FAKE_RUN_FAIL" == "$name" ]] && exit 1
    echo "new $*" > "$S/c/$name"; echo true > "$S/r/$name"; echo "$image" > "$S/i/$name" ;;
  logs)
    name="${@: -1}"
    [[ "$FAKE_LOG_BAD" == "$name" ]] && exit 0
    if [[ "$FAKE_LOG_SUPERVISOR_ONLY" == "$name" ]]; then echo 'Starting 1 worker processes.'; exit 0; fi
    echo 'Listening started connected=True' ;;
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
    for sub in ("c", "r", "i"):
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
        "AT_SWAP_WAIT_ATTEMPTS": "2",
        "AT_SWAP_WAIT_SLEEP": "0",
    }
    return {"state": state, "bindir": bindir, "run": run, "env": env, "tmp": tmp_path}


def seed_old(
    host: dict, *names: str, image: str = f"{IMAGE}@sha256:{'9' * 64}"
) -> None:
    for name in names:
        (host["state"] / "c" / name).write_text(f"old {name}\n")
        (host["state"] / "r" / name).write_text("true\n")
        (host["state"] / "i" / name).write_text(image + "\n")


def docker_log(host: dict) -> list[str]:
    return (host["state"] / "log").read_text().splitlines()


def swap(host: dict, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SWAP_SH), *args],
        env={**host["env"], **extra},
        capture_output=True,
        text=True,
        check=False,
    )


def test_swap_runs_exactly_the_at_swap_arguments(host: dict) -> None:
    seed_old(host, "at-upbit-ws")
    result = swap(host, PINNED)
    assert result.returncode == 0, result.stderr
    runs = [line for line in docker_log(host) if line.startswith("run ")]
    for name, command in AT_SWAP_SINGLETON_COMMANDS.items():
        expected = (
            f"run -d --init --name {name} --restart unless-stopped --network host "
            f"--env-file {AT_SWAP_ENV_FILES[0]} --env-file {AT_SWAP_ENV_FILES[1]} "
            f"-e UPBIT_LIVE_AUTO_RECONCILE_ENABLED=true {PINNED} {command}"
        )
        assert expected in runs
    assert len(runs) == len(AT_SWAP_SINGLETON_COMMANDS) == 1
    # 옛 컨테이너는 정지(-t 60)한 뒤 <이름>-prev 로 보관된다.
    log = docker_log(host)
    for name in AT_SWAP_SINGLETON_COMMANDS:
        assert f"stop -t 60 {name}" in log
        assert f"rename {name} {name}-prev" in log
        assert log.index(f"stop -t 60 {name}") < log.index(f"rename {name} {name}-prev")
        assert (host["state"] / "c" / f"{name}-prev").read_text() == f"old {name}\n"
    # 이 스크립트는 deployed-digest 를 쓰지 않는다(deploy.sh 가 모두 확인한 뒤 한 번 쓴다).
    assert not (host["run"] / "deployed-digest").exists()


def test_swap_failure_restores_at_upbit_ws(host: dict) -> None:
    seed_old(host, "at-upbit-ws")
    result = swap(host, PINNED, FAKE_LOG_BAD="at-upbit-ws")
    assert result.returncode == 1
    for name in AT_SWAP_SINGLETON_COMMANDS:
        assert (host["state"] / "c" / name).read_text() == f"old {name}\n"
        assert (host["state"] / "r" / name).read_text().strip() == "true"
        assert not (host["state"] / "c" / f"{name}-prev").exists()
    assert list(host["run"].glob("swap-failure-at-upbit-ws-*.log"))  # 실패 로그 보존
    assert not (host["run"] / "deployed-digest").exists()


def test_swap_never_starts_stops_or_renames_at_worker(host: dict) -> None:
    """hk 5753 — the retired TaskIQ worker is outside every swap, success or failure."""
    seed_old(host, "at-worker", "at-upbit-ws")
    ok = swap(host, PINNED)
    assert ok.returncode == 0, ok.stderr
    failed = swap(host, f"{IMAGE}@sha256:{'2' * 64}", FAKE_RUN_FAIL="at-upbit-ws")
    assert failed.returncode == 1
    assert not any("at-worker" in line for line in docker_log(host)), docker_log(host)
    assert (host["state"] / "c" / "at-worker").read_text() == "old at-worker\n"


def test_swap_with_no_previous_container_just_starts_and_failure_leaves_nothing(
    host: dict,
) -> None:
    result = swap(host, PINNED)
    assert result.returncode == 0, result.stderr
    assert (host["state"] / "r" / "at-upbit-ws").read_text().strip() == "true"
    failed = swap(host, f"{IMAGE}@sha256:{'2' * 64}", FAKE_RUN_FAIL="at-upbit-ws")
    assert failed.returncode == 1


def test_swap_skips_a_singleton_already_running_the_image(host: dict) -> None:
    seed_old(host, "at-upbit-ws", image=PINNED)
    result = swap(host, PINNED)
    assert result.returncode == 0, result.stderr
    log = docker_log(host)
    # 이미 그 이미지: 정지·보관·새 run 없이 끝난다.
    assert not any(
        line.startswith(("stop", "rename at-upbit-ws", "rm -f at-upbit-ws"))
        and "at-upbit-ws" in line
        for line in log
    )
    assert not any(line.startswith("run ") for line in log)


def test_swap_refuses_backup_only_layout_without_starting_anything(host: dict) -> None:
    seed_old(host, "at-upbit-ws-prev", image=f"{IMAGE}@sha256:{'9' * 64}")
    (host["state"] / "r" / "at-upbit-ws-prev").write_text("false\n")
    result = swap(host, PINNED)
    assert result.returncode == 1
    assert "docker rename at-upbit-ws-prev at-upbit-ws" in result.stderr
    assert not any(line.startswith("run ") for line in docker_log(host))
    assert (host["state"] / "c" / "at-upbit-ws-prev").exists()


@pytest.mark.parametrize(
    "bad", ["main", f"{IMAGE}:main", "sha256:" + DIGEST_HEX, f"{IMAGE}@sha256:abc"]
)
def test_swap_refuses_anything_but_a_pinned_image_without_touching_docker(
    host: dict, bad: str
) -> None:
    result = swap(host, bad)
    assert result.returncode == 2
    assert docker_log(host) == []


def test_swap_takes_the_host_lock_and_honours_a_parent_lock(host: dict) -> None:
    lock = host["run"] / "shiftgate-deploy.lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n")  # 살아 있는 다른 소유자
    busy = swap(host, PINNED)
    assert busy.returncode == 75 and docker_log(host) == []
    inherited = swap(host, PINNED, AT_DEPLOY_LOCK_HELD=str(os.getpid()))
    assert inherited.returncode == 0, inherited.stderr
    assert (lock / "pid").exists()  # 부모의 잠금은 자식이 풀지 않는다
    forged = swap(host, PINNED, AT_DEPLOY_LOCK_HELD="1")
    assert forged.returncode == 75


# --- (c) deploy.sh -------------------------------------------------------------------------

DIGEST_A = "a" * 64
DIGEST_B = DIGEST_HEX
REF_A = f"{IMAGE}@sha256:{DIGEST_A}"
REF_B = PINNED

FAKE_GATE_OK = f"""\
import sys
open(sys.argv[0] + ".args", "w").write(" ".join(sys.argv[1:]))
print("{PINNED}")
"""
FAKE_GATE_REFUSE = """\
import sys
print("deploy gate: REFUSED (exit 78)", file=sys.stderr)
sys.exit(78)
"""
# 가짜 shiftgate: <FAKE_SG>/<svc>.active|.previous 에 digest(없으면 none)를 두고 f8a11c6 처럼 동작한다
# (deploy 는 같은 digest 라도 항상 이전 색을 지우고 active→previous 로 민다).
FAKE_SHIFTGATE = """#!/usr/bin/env bash
D="$FAKE_SG"
args=("$@"); [[ "$1" == --config ]] && args=("${@:3}")
sub="${args[0]}"
if [[ "$sub" == status && "${args[1]}" == --json ]]; then
  printf '['
  first=1
  for svc in at-api at-mcp; do
    [[ $first == 1 ]] || printf ','
    first=0
    a="$(cat "$D/$svc.active")"; p="$(cat "$D/$svc.previous")"
    pending=false; [[ -f "$D/$svc.pending" ]] && pending=true
    printf '{"name":"%s","state":{' "$svc"
    [[ "$a" == none ]] || printf '"active":{"color":"blue","digest":"%s"},' "$a"
    [[ "$p" == none ]] || printf '"previous":{"color":"green","digest":"%s"},"rollback_available":true,' "$p"
    [[ $pending == false ]] || printf '"pending":{"op_id":"x"},'
    printf '"generation":1}}'
  done
  printf ']\\n'
  exit 0
fi
printf 'shiftgate %s\\n' "$*" >> "$FAKE_CALLS"
svc="${args[1]}"
if [[ "$svc" == "$FAKE_SG_FAIL" ]]; then exit "${FAKE_SG_RC:-1}"; fi
case "$sub" in
  deploy) digest="${args[3]}"; cp "$D/$svc.active" "$D/$svc.previous"; printf '%s\\n' "$digest" > "$D/$svc.active" ;;
  rollback) a="$(cat "$D/$svc.active")"; cp "$D/$svc.previous" "$D/$svc.active"; printf '%s\\n' "$a" > "$D/$svc.previous" ;;
  status) ;;
esac
exit 0
"""
FAKE_SWAP = """#!/usr/bin/env bash
printf 'swap %s\\n' "$*" >> "$FAKE_CALLS"
[[ "${FAKE_SWAP_RC:-0}" == 0 ]] || exit "$FAKE_SWAP_RC"
[[ -z "$FAKE_SWAP_NOOP" ]] || exit 0
for name in at-upbit-ws; do printf '%s\\n' "$1" > "$FAKE_SG/single.$name"; done
"""
# hk 7185: the trend pair is a separate script; its calls go to their own log so the singleton lists stay as they were.
FAKE_TREND = """#!/usr/bin/env bash
# The state reader is the real swap script; it reads the same fake docker as deploy.sh.
if [[ "$1" == --status ]]; then exec bash "$FAKE_REAL_SWAP" --status "$2"; fi
printf 'trend %s\\n' "$*" >> "$FAKE_TREND_CALLS"
[[ "${FAKE_TREND_RC:-0}" == 0 ]] || exit "$FAKE_TREND_RC"
[[ -z "${FAKE_TREND_NOOP:-}" ]] || exit 0
for name in at-trend-demo at-trend-watch; do
  [[ -f "$FAKE_SG/single.$name" ]] && printf '%s\\n' "$1" > "$FAKE_SG/single.$name"
done
exit 0
"""
FAKE_DOCKER_DEPLOY = """#!/usr/bin/env bash
# hk 6437: 이미지 정리의 읽기 전용 조회(image ls/inspect)는 배포 동작이 아니므로 호출 기록에 넣지 않는다.
# docker ps 와 image rm 은 그대로 기록한다(실패 시 상태 출력 검사가 ps 를 본다).
if [[ "$1" == image && ( "$2" == ls || "$2" == inspect ) ]]; then exit 0; fi
if [[ "$1" == inspect ]]; then
  name="${@: -1}"
  [[ -f "$FAKE_SG/single.$name" ]] || exit 1
  case "$*" in
    *State.Running*) if [[ -f "$FAKE_SG/stopped.$name" ]]; then echo false; else echo true; fi ;;
    *State.Restarting*) if [[ -f "$FAKE_SG/restarting.$name" ]]; then echo true; else echo false; fi ;;
    *Config.Image*) cat "$FAKE_SG/single.$name" ;;
  esac
  exit 0
fi
printf 'docker %s\\n' "$*" >> "$FAKE_CALLS"
"""

FAKE_TIMEOUT = """#!/usr/bin/env bash
[[ "$1" == 300 ]] || exit 91
shift
exec "$@"
"""

FAKE_SSH = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_SSH_CALLS"
head -n 1 "$FAKE_MARKER" > "$FAKE_MARKER_AT_SSH"
exit "${FAKE_SSH_RC:-0}"
"""


@pytest.fixture
def deploy_env(tmp_path: Path) -> dict:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    executable(bindir / "docker", FAKE_DOCKER_DEPLOY)
    executable(bindir / "timeout", FAKE_TIMEOUT)
    executable(bindir / "ssh", FAKE_SSH)
    run = tmp_path / "run"
    run.mkdir()
    calls = tmp_path / "calls"
    calls.write_text("")
    ssh_calls = tmp_path / "ssh_calls"
    ssh_calls.write_text("")
    sg = tmp_path / "sg"
    sg.mkdir()
    gate = tmp_path / "gate.py"
    gate.write_text(FAKE_GATE_OK)
    shiftgate = executable(tmp_path / "shiftgate", FAKE_SHIFTGATE)
    swapper = executable(tmp_path / "swap.sh", FAKE_SWAP)
    trend = executable(tmp_path / "trend.sh", FAKE_TREND)
    trend_calls = tmp_path / "trend_calls"
    trend_calls.write_text("")
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "AT_RUN_DIR": str(run),
        "AT_DEPLOY_GATE_PYTHON": sys.executable,
        "AT_DEPLOY_GATE_SCRIPT": str(gate),
        "AT_SHIFTGATE_BIN": str(shiftgate),
        "AT_SHIFTGATE_CONFIG": "/etc/shiftgate/services.yaml",
        "AT_SWAP_SINGLETONS": str(swapper),
        "AT_SWAP_TREND_PAIR": str(trend),
        "FAKE_CALLS": str(calls),
        "FAKE_SSH_CALLS": str(ssh_calls),
        "FAKE_MARKER": str(run / "deployed-digest"),
        "FAKE_MARKER_AT_SSH": str(tmp_path / "marker-at-ssh"),
        "FAKE_TREND_CALLS": str(trend_calls),
        "FAKE_REAL_SWAP": str(PI / "swap-trend-pair.sh"),
        "FAKE_SG": str(sg),
    }
    fixture = {
        "env": env,
        "run": run,
        "calls": calls,
        "ssh_calls": ssh_calls,
        "trend_calls": trend_calls,
        "gate": gate,
        "tmp": tmp_path,
        "sg": sg,
    }
    set_fleet(fixture)  # 기본: 네 컴포넌트가 모두 A, 마커 A
    return fixture


def set_fleet(
    fixture: dict,
    *,
    api: tuple[str, str] = (DIGEST_A, "none"),
    mcp: tuple[str, str] = (DIGEST_A, "none"),
    singletons: str = REF_A,
    marker: str | None = REF_A,
    previous_marker: str | None = None,
) -> None:
    for name, (active, previous) in (("at-api", api), ("at-mcp", mcp)):
        (fixture["sg"] / f"{name}.active").write_text(
            f"sha256:{active}\n" if active != "none" else "none\n"
        )
        (fixture["sg"] / f"{name}.previous").write_text(
            f"sha256:{previous}\n" if previous != "none" else "none\n"
        )
    for name in ("at-upbit-ws",):
        (fixture["sg"] / f"single.{name}").write_text(singletons + "\n")
    for path, value in (
        ("deployed-digest", marker),
        ("deployed-digest.previous", previous_marker),
    ):
        target = fixture["run"] / path
        target.unlink(missing_ok=True)
        if value:
            target.write_text(value + "\n")


def deploy(env: dict, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [BASH, str(DEPLOY_SH), *args],
        env={**env["env"], **extra},
        capture_output=True,
        text=True,
        check=False,
    )


def recorded(env: dict) -> list[str]:
    return env["calls"].read_text().splitlines()


def marker(env: dict, name: str = "deployed-digest") -> str | None:
    path = env["run"] / name
    return path.read_text().strip() if path.exists() else None


def fleet_digests(env: dict) -> dict[str, str]:
    out = {}
    for name in ("at-api", "at-mcp"):
        out[name] = (env["sg"] / f"{name}.active").read_text().strip()
        out[name + ".previous"] = (env["sg"] / f"{name}.previous").read_text().strip()
    for name in ("at-upbit-ws",):
        out[name] = (env["sg"] / f"single.{name}").read_text().strip()
    return out


def test_gate_refusal_touches_nothing(deploy_env: dict) -> None:
    deploy_env["gate"].write_text(FAKE_GATE_REFUSE)
    before = fleet_digests(deploy_env)
    result = deploy(deploy_env, "main")
    assert result.returncode == 78
    assert "no container was touched" in result.stderr
    assert recorded(deploy_env) == []  # shiftgate·swap·docker 어느 것도 호출되지 않았다
    assert fleet_digests(deploy_env) == before
    assert (
        marker(deploy_env) == REF_A
        and marker(deploy_env, "deployed-digest.previous") is None
    )
    assert not (deploy_env["run"] / "shiftgate-deploy.lock").exists()


# hk 6091: follow.sh hands over the digest it just verified so a tick asks GitHub once.
FAKE_GATE_HANDOFF = f"""\
import sys
args = sys.argv[1:]
open(sys.argv[0] + ".calls", "a").write(" ".join(args) + "\\n")
if "--resolve-only" in args:
    print("{PINNED}\\t" + "a" * 40)
    sys.exit(0)
print("deploy gate: REFUSED: the full gate must not run for a handed-over digest", file=sys.stderr)
sys.exit(78)
"""


def test_a_handed_over_digest_skips_the_github_half_but_still_resolves_the_tag(
    deploy_env: dict,
) -> None:
    deploy_env["gate"].write_text(FAKE_GATE_HANDOFF)
    result = deploy(deploy_env, "sha-aaaaaaa", AT_FOLLOW_VERIFIED_DIGEST=PINNED)
    assert result.returncode == 0, result.stderr
    gate_calls = (
        (deploy_env["gate"].with_name("gate.py.calls")).read_text().splitlines()
    )
    assert gate_calls == [
        f"--image {IMAGE}:sha-aaaaaaa --resolve-only"
    ]  # registry only
    assert marker(deploy_env) == REF_B  # PINNED == REF_B: it deployed that digest


def test_a_handed_over_digest_that_the_tag_does_not_resolve_to_runs_the_full_gate(
    deploy_env: dict,
) -> None:
    deploy_env["gate"].write_text(FAKE_GATE_HANDOFF)
    other = f"{IMAGE}@sha256:{'2' * 64}"
    result = deploy(deploy_env, "sha-aaaaaaa", AT_FOLLOW_VERIFIED_DIGEST=other)
    assert result.returncode == 78 and "no container was touched" in result.stderr
    assert recorded(deploy_env) == []
    gate_calls = (
        (deploy_env["gate"].with_name("gate.py.calls")).read_text().splitlines()
    )
    assert (
        gate_calls[-1] == f"--image {IMAGE}:sha-aaaaaaa"
    )  # fell through to the full gate


def test_without_a_valid_handoff_a_manual_run_always_runs_the_full_gate(
    deploy_env: dict,
) -> None:
    # without the variable (a manual run) the full gate always runs
    deploy_env["gate"].write_text(FAKE_GATE_HANDOFF)
    result = deploy(deploy_env, "sha-aaaaaaa")
    assert result.returncode == 78 and recorded(deploy_env) == []
    # a malformed handoff value is ignored, not trusted
    result = deploy(
        deploy_env, "sha-aaaaaaa", AT_FOLLOW_VERIFIED_DIGEST="sha256:" + "1" * 64
    )
    assert result.returncode == 78 and recorded(deploy_env) == []


def test_gate_python_too_old_refuses_before_any_container(deploy_env: dict) -> None:
    old = executable(deploy_env["tmp"] / "oldpy", "#!/bin/sh\nexit 1\n")
    result = deploy(deploy_env, "main", AT_DEPLOY_GATE_PYTHON=str(old))
    assert result.returncode == 78
    assert recorded(deploy_env) == []


def test_missing_gate_script_refuses(deploy_env: dict) -> None:
    result = deploy(
        deploy_env, "main", AT_DEPLOY_GATE_SCRIPT=str(deploy_env["tmp"] / "nope.py")
    )
    assert result.returncode == 78
    assert recorded(deploy_env) == []


def test_success_order_and_single_digest_write(deploy_env: dict) -> None:
    result = deploy(deploy_env, "main")
    assert result.returncode == 0, result.stderr
    cfg = "--config /etc/shiftgate/services.yaml"
    assert recorded(deploy_env) == [
        f"shiftgate {cfg} deploy at-api --digest sha256:{DIGEST_B}",
        f"shiftgate {cfg} deploy at-mcp --digest sha256:{DIGEST_B}",
        f"swap {REF_B}",
    ]
    assert marker(deploy_env) == REF_B
    assert marker(deploy_env, "deployed-digest.previous") == REF_A
    assert (
        deploy_env["gate"].with_name("gate.py.args")
    ).read_text() == f"--image {IMAGE}:main"
    assert not (
        deploy_env["run"] / "shiftgate-deploy.lock"
    ).exists()  # 잠금은 끝나면 풀린다


def test_desktop_sync_is_disabled_without_a_host(deploy_env: dict) -> None:
    result = deploy(deploy_env, "main")
    assert result.returncode == 0, result.stderr
    assert deploy_env["ssh_calls"].read_text() == ""
    assert not (deploy_env["run"] / "desktop-sync-status.json").exists()


def test_desktop_sync_runs_after_forward_marker_and_records_success(
    deploy_env: dict,
) -> None:
    result = deploy(deploy_env, "main", AT_DESKTOP_SSH_HOST="desktop.example")
    assert result.returncode == 0, result.stderr
    assert (
        deploy_env["ssh_calls"]
        .read_text()
        .startswith(f"desktop.example docker pull -q '{REF_B}' && ")
    )
    assert (deploy_env["tmp"] / "marker-at-ssh").read_text().strip() == REF_B
    status = json.loads((deploy_env["run"] / "desktop-sync-status.json").read_text())
    assert status["digest"] == REF_B and status["status"] == "ok"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", status["time"])


def test_desktop_sync_failure_does_not_fail_forward_deploy(
    deploy_env: dict,
) -> None:
    result = deploy(
        deploy_env,
        "main",
        AT_DESKTOP_SSH_HOST="desktop.example",
        FAKE_SSH_RC="23",
    )
    assert result.returncode == 0, result.stderr
    assert "desktop: SSH failed (exit 23)" in result.stderr
    assert marker(deploy_env) == REF_B
    status = json.loads((deploy_env["run"] / "desktop-sync-status.json").read_text())
    assert status["digest"] == REF_B and status["status"] == "failed"


def test_completed_rollback_syncs_the_new_marker_to_desktop(deploy_env: dict) -> None:
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    result = deploy(deploy_env, "--rollback", AT_DESKTOP_SSH_HOST="desktop.example")
    assert result.returncode == 0, result.stderr
    assert marker(deploy_env) == REF_A
    assert (deploy_env["tmp"] / "marker-at-ssh").read_text().strip() == REF_A
    status = json.loads((deploy_env["run"] / "desktop-sync-status.json").read_text())
    assert status["digest"] == REF_A and status["status"] == "ok"


def test_failed_pi_install_never_runs_desktop_sync(deploy_env: dict) -> None:
    result = deploy(
        deploy_env,
        "main",
        AT_DESKTOP_SSH_HOST="desktop.example",
        FAKE_SG_FAIL="at-api",
    )
    assert result.returncode == 1
    assert deploy_env["ssh_calls"].read_text() == ""
    assert not (deploy_env["run"] / "desktop-sync-status.json").exists()


def test_allow_unverified_reaches_the_gate_only(deploy_env: dict) -> None:
    result = deploy(deploy_env, "--allow-unverified", "CI 장애 hk 1", "main")
    assert result.returncode == 0, result.stderr
    args = (deploy_env["gate"].with_name("gate.py.args")).read_text()
    assert args == f"--image {IMAGE}:main --allow-unverified CI 장애 hk 1"


@pytest.mark.parametrize("failing", ["at-api", "at-mcp"])
def test_shiftgate_failure_stops_before_later_stages_and_keeps_digest(
    deploy_env: dict, failing: str
) -> None:
    result = deploy(deploy_env, "main", FAKE_SG_FAIL=failing)
    assert result.returncode == 1
    calls = recorded(deploy_env)
    assert not any(call.startswith("swap ") for call in calls)
    if failing == "at-api":
        assert not any("deploy at-mcp" in call for call in calls)
    assert any(call.startswith("docker ps") for call in calls)  # 실패 시 상태 출력
    assert (
        marker(deploy_env) == REF_A
        and marker(deploy_env, "deployed-digest.previous") is None
    )
    assert "resume" in result.stderr


def test_recovery_exit_code_is_propagated_with_a_hint(deploy_env: dict) -> None:
    result = deploy(deploy_env, "main", FAKE_SG_FAIL="at-api", FAKE_SG_RC="3")
    assert result.returncode == 3
    assert "recover" in result.stderr


def test_singleton_failure_keeps_marker_and_retry_resumes_without_consuming_the_rollback_target(
    deploy_env: dict,
) -> None:
    failed = deploy(deploy_env, "main", FAKE_SWAP_RC="1")
    assert failed.returncode == 1
    assert (
        marker(deploy_env) == REF_A
        and marker(deploy_env, "deployed-digest.previous") is None
    )
    after_failure = fleet_digests(deploy_env)
    assert (
        after_failure["at-api"] == f"sha256:{DIGEST_B}"
        and after_failure["at-api.previous"] == f"sha256:{DIGEST_A}"
    )
    deploy_env["calls"].write_text("")
    retry = deploy(deploy_env, "main")
    assert retry.returncode == 0, retry.stderr
    # 이미 B 인 두 서비스에는 shiftgate deploy 를 다시 부르지 않는다: 보관된 A 색이 살아 있다.
    assert recorded(deploy_env) == [f"swap {REF_B}"]
    state = fleet_digests(deploy_env)
    assert (
        state["at-api.previous"] == f"sha256:{DIGEST_A}"
        and state["at-mcp.previous"] == f"sha256:{DIGEST_A}"
    )
    assert (
        marker(deploy_env) == REF_B
        and marker(deploy_env, "deployed-digest.previous") == REF_A
    )


def test_same_digest_retry_after_mid_stage_failure_only_runs_unfinished_stages(
    deploy_env: dict,
) -> None:
    set_fleet(
        deploy_env, api=(DIGEST_B, DIGEST_A), mcp=(DIGEST_A, "none")
    )  # api 는 끝났고 mcp 가 pull 에서 실패했던 상태
    result = deploy(deploy_env, "main")
    assert result.returncode == 0, result.stderr
    assert [c.split(" ")[4] for c in recorded(deploy_env) if " deploy " in c] == [
        "at-mcp"
    ]
    assert fleet_digests(deploy_env)["at-api.previous"] == f"sha256:{DIGEST_A}"


def test_fully_deployed_release_is_a_no_op_and_keeps_previous(deploy_env: dict) -> None:
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    result = deploy(deploy_env, "main")
    assert result.returncode == 0, result.stderr
    assert recorded(deploy_env) == []
    assert (
        marker(deploy_env) == REF_B
        and marker(deploy_env, "deployed-digest.previous") == REF_A
    )


def test_pending_shiftgate_operation_refuses_before_touching_it(
    deploy_env: dict,
) -> None:
    (deploy_env["sg"] / "at-api.pending").write_text("x")
    result = deploy(deploy_env, "main")
    assert result.returncode == 3
    assert not any(" deploy " in c for c in recorded(deploy_env))


def test_a_second_deployment_cannot_interleave(deploy_env: dict) -> None:
    lock = deploy_env["run"] / "shiftgate-deploy.lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n")  # 살아 있는 소유자
    before = fleet_digests(deploy_env)
    for args in (["main"], ["--rollback"]):
        result = deploy(deploy_env, *args)
        assert result.returncode == 75, result.stderr
    assert recorded(deploy_env) == [] and fleet_digests(deploy_env) == before
    assert (lock / "pid").read_text().strip() == str(
        os.getpid()
    )  # 남의 잠금을 풀지 않는다


def test_a_dead_owners_lock_is_reclaimed(deploy_env: dict) -> None:
    lock = deploy_env["run"] / "shiftgate-deploy.lock"
    lock.mkdir()
    dead = subprocess.Popen(["true"])
    dead.wait()
    (lock / "pid").write_text(f"{dead.pid}\n")
    assert deploy(deploy_env, "main").returncode == 0


def test_marker_publication_failure_exits_nonzero_and_keeps_the_active_marker(
    deploy_env: dict,
) -> None:
    (deploy_env["run"] / "deployed-digest.previous").mkdir()  # 백업 발행이 실패한다
    result = deploy(deploy_env, "main")
    assert result.returncode != 0
    assert "deploy OK" not in result.stdout
    assert marker(deploy_env) == REF_A
    assert not list(
        deploy_env["run"].glob(".deployed-digest.*")
    )  # 임시 파일을 남기지 않는다


@pytest.mark.skipif(os.geteuid() == 0, reason="root 는 읽기 전용 디렉터리에도 쓴다")
def test_marker_publication_failure_after_staging_leaves_marker_untouched(
    deploy_env: dict,
) -> None:
    run = deploy_env["run"]
    run.chmod(0o500)  # 임시 파일 생성부터 실패: mktemp 가 막힌다
    try:
        result = deploy(deploy_env, "main")
    finally:
        run.chmod(0o700)
    assert result.returncode != 0 and "deploy OK" not in result.stdout
    assert marker(deploy_env) == REF_A


def test_rollback_after_partial_forward_failure_touches_only_the_diverged_components(
    deploy_env: dict,
) -> None:
    # A→B: api 는 승격됐고 mcp 는 pull 에서 실패, 싱글턴은 실행되지 않았다. 마커는 A 그대로다.
    set_fleet(deploy_env, api=(DIGEST_B, DIGEST_A), mcp=(DIGEST_A, "none"))
    result = deploy(deploy_env, "--rollback")
    assert result.returncode == 0, result.stderr
    calls = recorded(deploy_env)
    assert [c for c in calls if c.startswith("shiftgate")] == [
        "shiftgate --config /etc/shiftgate/services.yaml rollback at-api"
    ]
    assert fleet_digests(deploy_env)["at-api"] == f"sha256:{DIGEST_A}"
    assert fleet_digests(deploy_env)["at-mcp"] == f"sha256:{DIGEST_A}"
    assert calls[-1] == f"swap {REF_A}"  # 이미 A 인 싱글턴은 swap 스크립트가 건너뛴다
    assert (
        marker(deploy_env) == REF_A
        and marker(deploy_env, "deployed-digest.previous") is None
    )


def test_rollback_of_a_complete_release_swaps_the_marker_after_verifying(
    deploy_env: dict,
) -> None:
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    result = deploy(deploy_env, "--rollback")
    assert result.returncode == 0, result.stderr
    assert recorded(deploy_env) == [
        "shiftgate --config /etc/shiftgate/services.yaml rollback at-api",
        "shiftgate --config /etc/shiftgate/services.yaml rollback at-mcp",
        f"swap {REF_A}",
    ]
    assert (
        marker(deploy_env) == REF_A
        and marker(deploy_env, "deployed-digest.previous") == REF_B
    )


def test_rollback_failure_leaves_the_marker_alone(deploy_env: dict) -> None:
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    result = deploy(deploy_env, "--rollback", FAKE_SWAP_RC="1")
    assert result.returncode == 1
    assert (
        marker(deploy_env) == REF_B
        and marker(deploy_env, "deployed-digest.previous") == REF_A
    )


def test_rollback_without_a_recorded_previous_release_refuses(deploy_env: dict) -> None:
    result = deploy(deploy_env, "--rollback")  # 전부 마커(A)와 같고 previous 가 없다
    assert result.returncode == 78
    assert recorded(deploy_env) == []


def test_rollback_converges_via_deploy_when_the_retained_color_is_not_the_target(
    deploy_env: dict,
) -> None:
    set_fleet(deploy_env, api=(DIGEST_B, "c" * 64), mcp=(DIGEST_A, "none"))
    assert deploy(deploy_env, "--rollback").returncode == 0
    assert (
        f"shiftgate --config /etc/shiftgate/services.yaml deploy at-api --digest sha256:{DIGEST_A}"
        in recorded(deploy_env)
    )


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["sha256:" + DIGEST_HEX],
        [f"{IMAGE}@sha256:{DIGEST_HEX}"],
        ["main", "extra"],
        ["--nope", "main"],
        ["--allow-unverified"],
        ["--rollback", "main"],
        ["--rollback", "--allow-unverified", "x"],
    ],
)
def test_usage_errors_touch_nothing(deploy_env: dict, args: list[str]) -> None:
    result = deploy(deploy_env, *args)
    assert result.returncode == 2
    assert recorded(deploy_env) == []


def seed_trend(
    fixture: dict, ref: str, names=("at-trend-demo", "at-trend-watch")
) -> None:
    for name in names:
        (fixture["sg"] / f"single.{name}").write_text(ref + "\n")


def trend_recorded(env: dict) -> list[str]:
    return env["trend_calls"].read_text().splitlines()


def test_a_stopped_trend_pair_is_not_managed_by_the_deploy(deploy_env: dict) -> None:
    """Operator-stopped pair: the deploy neither starts it nor counts it as drifted."""
    set_fleet(
        deploy_env,
        api=(DIGEST_B, "none"),
        mcp=(DIGEST_B, "none"),
        singletons=REF_B,
        marker=REF_B,
    )
    seed_trend(deploy_env, REF_A)
    for name in ("at-trend-demo", "at-trend-watch"):
        (deploy_env["sg"] / f"stopped.{name}").write_text("")
    result = deploy(deploy_env, "main")
    assert result.returncode == 0, result.stderr
    assert "already deployed" in result.stdout
    assert trend_recorded(deploy_env) == []


def test_trend_pair_converges_after_the_singletons_on_a_forward_deploy(
    deploy_env: dict,
) -> None:
    seed_trend(deploy_env, REF_A)
    result = deploy(deploy_env, "main")
    assert result.returncode == 0, result.stderr
    assert trend_recorded(deploy_env) == [f"trend {REF_B}"]
    assert all(
        (deploy_env["sg"] / f"single.{name}").read_text().strip() == REF_B
        for name in ("at-trend-demo", "at-trend-watch")
    )
    assert marker(deploy_env) == REF_B


def test_a_failed_trend_swap_stops_before_the_marker_and_names_the_stage(
    deploy_env: dict,
) -> None:
    seed_trend(deploy_env, REF_A)
    result = deploy(deploy_env, "main", FAKE_TREND_RC="1")
    assert result.returncode == 1
    assert "swap-trend-pair" in result.stderr
    assert marker(deploy_env) == REF_A
    assert trend_recorded(deploy_env) == [f"trend {REF_B}"]


def test_a_drifted_trend_pair_is_not_mistaken_for_a_deployed_release(
    deploy_env: dict,
) -> None:
    set_fleet(
        deploy_env,
        api=(DIGEST_B, "none"),
        mcp=(DIGEST_B, "none"),
        singletons=REF_B,
        marker=REF_B,
    )
    seed_trend(deploy_env, REF_A)  # 옛 이미지로 표류한 쌍
    result = deploy(deploy_env, "main")
    assert result.returncode == 0, result.stderr
    assert "already deployed" not in result.stdout
    assert trend_recorded(deploy_env) == [f"trend {REF_B}"]
    assert marker(deploy_env) == REF_B


def test_a_trend_pair_with_only_one_container_is_never_verified_at_target(
    deploy_env: dict,
) -> None:
    set_fleet(
        deploy_env,
        api=(DIGEST_B, "none"),
        mcp=(DIGEST_B, "none"),
        singletons=REF_B,
        marker=REF_B,
    )
    seed_trend(deploy_env, REF_A, names=("at-trend-demo",))
    result = deploy(deploy_env, "main", FAKE_TREND_NOOP="1")
    assert result.returncode == 1
    assert "verify target" in result.stderr
    assert marker(deploy_env) == REF_B


def test_rollback_also_converges_the_trend_pair_to_the_previous_release(
    deploy_env: dict,
) -> None:
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    seed_trend(deploy_env, REF_B)
    result = deploy(deploy_env, "--rollback")
    assert result.returncode == 0, result.stderr
    assert trend_recorded(deploy_env) == [f"trend {REF_A}"]
    assert marker(deploy_env) == REF_A


def pending_rollback(env: dict) -> str | None:
    path = env["run"] / "rollback-pending"
    return path.read_text().strip() if path.exists() else None


def test_a_trend_failure_after_the_core_rolled_back_keeps_the_markers_and_the_pending_target(
    deploy_env: dict,
) -> None:
    """Operator decision A: markers move only after core and trend both converge; the target is recorded first."""
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    seed_trend(deploy_env, REF_B)
    result = deploy(deploy_env, "--rollback", FAKE_TREND_RC="1")
    assert result.returncode == 1
    assert "swap-trend-pair" in result.stderr
    assert (
        fleet_digests(deploy_env)["at-api"] == f"sha256:{DIGEST_A}"
    )  # the core did roll back
    assert marker(deploy_env) == REF_B
    assert marker(deploy_env, "deployed-digest.previous") == REF_A
    assert pending_rollback(deploy_env) == REF_A


def test_a_retried_rollback_resumes_the_pending_target_and_clears_it(
    deploy_env: dict,
) -> None:
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    seed_trend(deploy_env, REF_B)
    assert deploy(deploy_env, "--rollback", FAKE_TREND_RC="1").returncode == 1
    result = deploy(deploy_env, "--rollback")
    assert result.returncode == 0, result.stderr
    assert marker(deploy_env) == REF_A
    assert marker(deploy_env, "deployed-digest.previous") == REF_B
    assert pending_rollback(deploy_env) is None
    assert trend_recorded(deploy_env) == [f"trend {REF_A}", f"trend {REF_A}"]
    assert fleet_digests(deploy_env)["at-api"] == f"sha256:{DIGEST_A}"


def test_a_forward_deploy_refuses_while_a_rollback_is_pending(deploy_env: dict) -> None:
    (deploy_env["run"] / "rollback-pending").write_text(REF_A + "\n")
    before = fleet_digests(deploy_env)
    result = deploy(deploy_env, "main")
    assert result.returncode == 75
    assert "rollback is pending" in result.stderr
    assert (
        "--without-trend" in result.stderr
        and "--abandon-pending-rollback" in result.stderr
    )
    assert recorded(deploy_env) == []
    assert fleet_digests(deploy_env) == before
    assert marker(deploy_env) == REF_A


def test_an_abandoned_pending_rollback_records_its_target_and_unblocks_the_forward_deploy(
    deploy_env: dict,
) -> None:
    """The exit path for a blocked rollback: the core is at the target, the trend step cannot pass."""
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    seed_trend(deploy_env, REF_B)
    assert deploy(deploy_env, "--rollback", FAKE_TREND_RC="1").returncode == 1
    result = deploy(
        deploy_env, "--abandon-pending-rollback", "target predates the truth gate"
    )
    assert result.returncode == 0, result.stderr
    assert marker(deploy_env) == REF_A
    assert marker(deploy_env, "deployed-digest.previous") is None
    assert pending_rollback(deploy_env) is None
    # The forward deploy is no longer refused.
    forward = deploy(deploy_env, "main")
    assert forward.returncode == 0, forward.stderr
    assert marker(deploy_env) == REF_B


def test_abandon_refuses_while_the_core_is_not_at_the_pending_target(
    deploy_env: dict,
) -> None:
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    (deploy_env["run"] / "rollback-pending").write_text(REF_A + "\n")
    result = deploy(deploy_env, "--abandon-pending-rollback", "reason")
    assert result.returncode == 78
    assert "not at the pending target" in result.stderr
    assert pending_rollback(deploy_env) == REF_A
    assert marker(deploy_env) == REF_B


def test_abandon_without_a_pending_rollback_refuses(deploy_env: dict) -> None:
    result = deploy(deploy_env, "--abandon-pending-rollback", "reason")
    assert result.returncode == 78
    assert "no pending rollback" in result.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["--abandon-pending-rollback"],
        [
            "--abandon-pending-rollback",
            "  ",
        ],
        ["--abandon-pending-rollback", "r", "main"],
    ],
)
def test_abandon_usage_errors_touch_nothing(deploy_env: dict, args: list[str]) -> None:
    result = deploy(deploy_env, *args)
    assert result.returncode == 2
    assert recorded(deploy_env) == []


def test_the_runbook_documents_the_abandon_exit_path() -> None:
    text = RUNBOOK.read_text()
    assert "--abandon-pending-rollback" in text
    assert "rollback-pending" in text


def test_after_an_abandon_a_plain_rollback_refuses_and_never_moves_the_core_back(
    deploy_env: dict,
) -> None:
    """The abandoned release must not become the rollback target: a plain --rollback refuses with no core move."""
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    seed_trend(deploy_env, REF_B)
    assert deploy(deploy_env, "--rollback", FAKE_TREND_RC="1").returncode == 1
    assert deploy(deploy_env, "--abandon-pending-rollback", "reason").returncode == 0
    before = fleet_digests(deploy_env)
    calls_before = recorded(deploy_env)
    result = deploy(deploy_env, "--rollback")
    assert result.returncode == 78, result.stderr
    assert "no earlier complete release is recorded" in result.stderr
    assert recorded(deploy_env) == calls_before
    assert fleet_digests(deploy_env) == before
    assert marker(deploy_env) == REF_A


def stop_trend(fixture: dict, *names: str) -> None:
    for name in names:
        (fixture["sg"] / f"stopped.{name}").write_text("")


def test_a_mixed_trend_pair_fails_the_forward_stage_and_keeps_the_marker(
    deploy_env: dict,
) -> None:
    """One running and one stopped passes no verification: the marker does not move."""
    seed_trend(deploy_env, REF_A)
    stop_trend(deploy_env, "at-trend-watch")
    result = deploy(deploy_env, "main")
    assert result.returncode == 1, result.stderr
    assert "mixed" in result.stderr
    assert marker(deploy_env) == REF_A


def test_a_stopped_trend_pair_at_the_old_release_blocks_a_rollback(
    deploy_env: dict,
) -> None:
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    seed_trend(deploy_env, REF_B)
    stop_trend(deploy_env, "at-trend-demo", "at-trend-watch")
    result = deploy(deploy_env, "--rollback")
    assert result.returncode == 1, result.stderr
    assert "deploy.sh --rollback --without-trend" in result.stderr
    assert pending_rollback(deploy_env) == REF_A
    assert marker(deploy_env) == REF_B
    assert marker(deploy_env, "deployed-digest.previous") == REF_A
    assert (
        trend_recorded(deploy_env) == []
    )  # the stopped pair was never swapped or started


def test_without_trend_finishes_a_pending_rollback_and_leaves_the_pair_alone(
    deploy_env: dict,
) -> None:
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    seed_trend(deploy_env, REF_B)
    stop_trend(deploy_env, "at-trend-demo", "at-trend-watch")
    assert deploy(deploy_env, "--rollback").returncode == 1
    result = deploy(deploy_env, "--rollback", "--without-trend")
    assert result.returncode == 0, result.stderr
    assert "leaving the trend pair as it is" in result.stderr
    assert marker(deploy_env) == REF_A
    assert marker(deploy_env, "deployed-digest.previous") == REF_B
    assert pending_rollback(deploy_env) is None
    assert trend_recorded(deploy_env) == []  # no trend container was touched
    left = (deploy_env["run"] / "rollback-trend-left").read_text().splitlines()
    assert (
        len(left) == 1
        and left[0].split("\t")[1] == REF_A
        and left[0].split("\t")[2] == "stopped"
    )


def test_without_trend_refuses_without_a_pending_rollback_or_with_the_core_off_target(
    deploy_env: dict,
) -> None:
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    result = deploy(deploy_env, "--rollback", "--without-trend")
    assert result.returncode == 78
    assert "there is none" in result.stderr
    (deploy_env["run"] / "rollback-pending").write_text(REF_A + "\n")
    set_fleet(
        deploy_env,
        api=(DIGEST_B, DIGEST_A),
        mcp=(DIGEST_B, DIGEST_A),
        singletons=REF_B,
        marker=REF_B,
        previous_marker=REF_A,
    )
    result = deploy(deploy_env, "--rollback", "--without-trend")
    assert result.returncode == 78
    assert "not at the pending target" in result.stderr
    assert pending_rollback(deploy_env) == REF_A


def test_a_retried_components_differ_rollback_does_not_roll_back_twice(
    deploy_env: dict,
) -> None:
    """Components differ from the marker, the trend pair is stopped: the retry keeps the core on the marker."""
    set_fleet(
        deploy_env,
        api=(DIGEST_A, "none"),
        mcp=(DIGEST_A, "none"),
        singletons=REF_A,
        marker=REF_B,
        previous_marker=REF_A,
    )
    seed_trend(deploy_env, REF_B)
    stop_trend(deploy_env, "at-trend-demo", "at-trend-watch")
    assert deploy(deploy_env, "--rollback").returncode == 1
    retry = deploy(deploy_env, "--rollback")
    assert retry.returncode == 1, retry.stderr
    assert marker(deploy_env) == REF_B
    assert marker(deploy_env, "deployed-digest.previous") == REF_A
    assert pending_rollback(deploy_env) == REF_B
    assert (
        fleet_digests(deploy_env)["at-api"] == f"sha256:{DIGEST_B}"
    )  # not rolled back to A


@pytest.mark.parametrize(
    ("setup", "token", "forward", "rollback"),
    [
        ("absent", "absent", "ok", "ok"),
        ("stopped", "stopped", "warn", "fail"),
        ("mixed", "mixed", "fail", "fail"),
        ("at_target", "at_target", "ok", "ok"),
        ("off_target", "off_target", "fail", "fail"),
    ],
)
def test_status_reports_a_closed_token_and_the_mode_table(
    deploy_env: dict, setup: str, token: str, forward: str, rollback: str
) -> None:
    if setup == "stopped":
        seed_trend(deploy_env, REF_A)
        stop_trend(deploy_env, "at-trend-demo", "at-trend-watch")
    if setup == "mixed":
        seed_trend(deploy_env, REF_A)
        stop_trend(deploy_env, "at-trend-watch")
    if setup == "at_target":
        seed_trend(deploy_env, REF_A)
    if setup == "off_target":
        seed_trend(deploy_env, REF_B)
    result = deploy(deploy_env, "--status")
    assert result.returncode == 0, result.stderr
    assert f"trend pair: {token}" in result.stdout
    assert f"  forward: {forward}" in result.stdout
    assert f"  rollback: {rollback}" in result.stdout
    assert recorded(deploy_env) == []  # read-only: no core or trend change


def test_without_trend_is_only_accepted_with_rollback(deploy_env: dict) -> None:
    result = deploy(deploy_env, "--without-trend", "main")
    assert result.returncode == 2
    assert recorded(deploy_env) == []


def test_scripts_are_valid_bash_and_executable() -> None:
    for script in (DEPLOY_SH, SWAP_SH, HOST_LOCK):
        assert script.stat().st_mode & stat.S_IXUSR
        assert subprocess.run(["bash", "-n", str(script)], check=False).returncode == 0
        assert script.read_text().startswith("#!/usr/bin/env bash\n")


def test_container_launches_use_docker_init() -> None:
    paths = [*PI.glob("*.sh"), *PI.glob("*.service")]
    paths += [
        path
        for path in (REPO / "deploy" / "dagu").rglob("*")
        if path.suffix in {".sh", ".yaml", ".yml"}
    ]
    # These strings report a failed launch. They do not launch containers.
    diagnostics = {
        "printf 'docker run failed for",
        'fail "docker run $RUNNER"',
        'fail "docker run $WATCHER"',
    }
    # No container launches in these deployment files are exempt.
    allowlist: set[str] = set()
    missing = []
    docker_run = re.compile(r"\bdocker\s+(?:container\s+)?(?:run|create)\b")
    # Keep --init before options that take a value and before the image.
    init_option = re.compile(r"(?:\s+-[\w-]+)*\s+--init(?=\s|$)")
    for path in sorted(paths):
        source = path.read_text().replace("\\\n", " ")
        for number, line in enumerate(source.splitlines(), 1):
            if line.lstrip().startswith("#") or any(
                text in line for text in diagnostics
            ):
                continue
            for match in docker_run.finditer(line):
                location = f"{path.relative_to(REPO)}:{number}"
                if location not in allowlist and not init_option.match(
                    line[match.end() :]
                ):
                    missing.append(location)

    assert not missing, f"Docker launches missing --init: {', '.join(missing)}"


@pytest.mark.parametrize("path", [SERVICES, CUTOVER])
def test_shiftgate_creates_both_colors_with_docker_init(path: Path) -> None:
    for svc in load(path)["services"]:
        assert "--init" in svc.get("run_args", []), svc["name"]


# --- (d)/(e) 런북: 명령 플래그가 스크립트와 일치한다 ----------------------------------------------

# shiftgate f8a11c6 cmd/shiftgate/main.go usage: 서브커맨드와 허용 플래그.
SHIFTGATE_SUBCOMMANDS: dict[str, set[str]] = {
    "deploy": {"--digest"},
    "rollback": set(),
    "recover": set(),
    "status": {"--json"},
    "check": {"--ping-url-env"},  # --heal 은 이 런북에서 쓰지 않는다(아래 테스트)
    "render": {"--no-reload", "--dry-run"},  # --allow-wildcard-bind 는 쓰지 않는다
    "prune": set(),
}


def runbook_commands() -> list[str]:
    text = RUNBOOK.read_text()
    commands = []
    for block in re.findall(r"```bash\n(.*?)```", text, flags=re.S):
        for line in block.splitlines():
            if line.strip():
                commands.append(line.strip())
    return commands


def script_flags(script: Path) -> set[str]:
    usage = subprocess.run(
        ["bash", str(script), "--help"], capture_output=True, text=True, check=False
    )
    assert usage.returncode == 0
    return set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", usage.stderr))


def gate_flags() -> set[str]:
    result = subprocess.run(
        [sys.executable, str(GATE), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    return set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", result.stdout)) - {"--help"}


def test_runbook_has_the_required_sections() -> None:
    text = RUNBOOK.read_text()
    for needle in (
        "## 1. 1회성 호스트 준비",
        "## 3. 컷오버 순서",
        "다운타임",
        "### 3.3 컷오버 롤백",
        "## 4. 일상 배포",
        "## 5. 롤백",
        "## 6. 확인 명령",
    ):
        assert needle in text, needle
    for needle in (
        "haproxy -v",
        "go build",
        "docker buildx imagetools inspect",
        "shiftgate render --dry-run",
        "/root/at-run/shiftgate-pi/deploy.sh --rollback",
        "shiftgate status",
        "shiftgate check",
    ):
        assert needle in runbook_commands() or any(
            needle in c for c in runbook_commands()
        ), needle


def test_runbook_shiftgate_commands_use_only_real_subcommands_and_flags() -> None:
    seen = set()
    for command in runbook_commands():
        tokens = shlex.split(command)
        if not tokens or tokens[0] != "shiftgate":
            continue
        rest = tokens[1:]
        if rest[:1] == ["--config"]:
            rest = rest[2:]
        assert rest, command
        sub, *args = rest
        assert sub in SHIFTGATE_SUBCOMMANDS, f"없는 서브커맨드: {command}"
        seen.add(sub)
        flags = {a for a in args if a.startswith("--")}
        assert flags <= SHIFTGATE_SUBCOMMANDS[sub], (
            f"허용되지 않은 플래그 {flags - SHIFTGATE_SUBCOMMANDS[sub]}: {command}"
        )
        if sub == "deploy":
            # 컷오버 1단계 전용: 검증된 셸 변수만 쓴다(꺾쇠 자리표시자는 셸 문법 오류다).
            assert re.fullmatch(
                r"deploy at-(api|mcp) --digest \$DIGEST", " ".join(rest)
            ), command
        if sub == "recover":
            assert args in (["at-api"], ["at-mcp"]), command
    # 롤백은 호스트 잠금을 잡는 deploy.sh --rollback 으로만 한다: 날 shiftgate rollback 은 런북에 없다.
    assert "rollback" not in seen
    assert {"deploy", "recover", "status", "check", "render"} <= seen


def test_runbook_adapter_commands_match_script_usage() -> None:
    deploy_flags, swap_flags, gate = (
        script_flags(DEPLOY_SH),
        script_flags(SWAP_SH),
        gate_flags(),
    )
    assert deploy_flags == {
        "--allow-unverified",
        "--rollback",
        "--abandon-pending-rollback",
        "--without-trend",
        "--status",
    }
    assert swap_flags == {"--wait-attempts"}
    assert {
        "--image",
        "--allow-unverified",
    } <= gate  # deploy.sh 가 게이트에 넘기는 플래그가 실제 argparse 에 있다
    used = set()
    for command in runbook_commands():
        tokens = shlex.split(command)
        if not tokens:
            continue
        if tokens[0].endswith("/deploy.sh"):
            assert tokens[0] == "/root/at-run/shiftgate-pi/deploy.sh"
            flags = {t for t in tokens[1:] if t.startswith("--")}
            assert flags <= deploy_flags, command
            assert (
                tokens[-1] in ("main", "--rollback")
                or "--abandon-pending-rollback" in tokens
            ), "deploy.sh 의 인자는 digest 가 아니라 태그(또는 --rollback)다"
            used.add("rollback" if "--rollback" in tokens else "deploy")
            if "--rollback" in tokens:
                assert tokens == [tokens[0], "--rollback"], command
        assert not tokens[0].endswith("/swap-singletons.sh"), (
            "싱글턴 교체는 deploy.sh 만 부른다(호스트 잠금·재개 규칙)"
        )
    assert used == {"deploy", "rollback"}


def test_runbook_install_sources_exist_and_are_installed_where_the_scripts_look() -> (
    None
):
    installs = [
        shlex.split(c) for c in runbook_commands() if c.startswith("install -m")
    ]
    sources = {
        src for tokens in installs for src in tokens[3:-1] if not src.startswith("/")
    }  # 레포 상대 경로만
    for source in sources:
        assert (REPO / source).is_file(), source
    # 두 스크립트가 source 하므로 host-lock.sh 도 같이 설치한다.
    assert "deploy/shiftgate/pi/host-lock.sh" in sources
    # deploy.sh 는 deploy_ci_gate.py 를 옆에서 찾으므로 같은 디렉터리에 설치된다.
    host_dir = [t for t in installs if t[-1] == "/root/at-run/shiftgate-pi/"]
    assert host_dir and {
        "scripts/deploy_ci_gate.py",
        "deploy/shiftgate/pi/deploy.sh",
    } <= set(host_dir[0])
    assert any(
        t[-1] == "/etc/shiftgate/services.yaml"
        and "deploy/shiftgate/pi/services.cutover.yaml" in t
        for t in installs
    )
    assert any(
        t[-1] == "/etc/shiftgate/services.yaml"
        and "deploy/shiftgate/pi/services.yaml" in t
        for t in installs
    )


def test_runbook_never_schedules_follow_or_heals_and_never_reads_secrets() -> None:
    commands = "\n".join(runbook_commands())
    assert "shiftgate follow" not in commands and "--heal" not in commands
    assert "--allow-wildcard-bind" not in commands
    assert not re.search(
        r"cat\s+\S*\.env|\.env\.api\b.*\bcat|source\s+\S*\.env", commands
    )
    text = RUNBOOK.read_text()
    assert "f8a11c6" in text and "[live check]" in text
    assert "cloudflared" in text and "관찰 창" in text


def test_runbook_cutover_ports_and_paths_match_services_yaml() -> None:
    text = RUNBOOK.read_text()
    api, mcp = service("at-api"), service("at-mcp")
    assert (
        api["binds"] == ["127.0.0.1:8000"] and "http://127.0.0.1:8000/healthz" in text
    )
    assert (
        mcp["binds"] == ["100.90.137.33:8765"]
        and "http://100.90.137.33:8765/health" in text
    )
    cutover_api, cutover_mcp = service("at-api", CUTOVER), service("at-mcp", CUTOVER)
    assert "http://127.0.0.1:8100/healthz" in text and cutover_api["binds"] == [
        "127.0.0.1:8100"
    ]
    assert "http://100.90.137.33:8865/health" in text and cutover_mcp["binds"] == [
        "100.90.137.33:8865"
    ]
    for port in (18000, 28000, 18765, 28765, 8100, 8865):
        assert str(port) in text
    assert os.path.basename(str(GATE)) == "deploy_ci_gate.py"


def test_runbook_bash_blocks_are_valid_shell() -> None:
    text = RUNBOOK.read_text()
    blocks = re.findall(r"```bash\n(.*?)```", text, flags=re.S)
    assert blocks
    for block in blocks:
        result = subprocess.run(
            ["bash", "-n"], input=block, capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, f"{result.stderr}\n{block}"
    # 꺾쇠 자리표시자(<digest>, <64hex> …)는 셸에서 리다이렉션이라 실행 블록에 둘 수 없다.
    assert not re.search(r"<[a-z0-9]+>", "\n".join(blocks))


def test_runbook_keeps_legacy_containers_until_both_rollback_targets_exist() -> None:
    text = RUNBOOK.read_text()
    section = text[text.index("### 3.4") : text.index("## 4.")]
    assert "docker rm at-api at-mcp" in section
    assert "컨테이너를 지우기 전 조건" in section
    assert "PREVIOUS" in section and "다른 digest" in section


def test_marker_is_written_only_after_all_components_are_verified_at_the_target(
    deploy_env: dict,
) -> None:
    # 싱글턴 교체가 성공을 보고했지만 실제로는 옛 이미지가 남아 있다.
    result = deploy(deploy_env, "main", FAKE_SWAP_NOOP="1")
    assert result.returncode != 0
    assert "not at target: at-upbit-ws" in result.stderr
    assert (
        marker(deploy_env) == REF_A
        and marker(deploy_env, "deployed-digest.previous") is None
    )


def _code_lines(path: Path) -> list[str]:
    return [
        line
        for line in path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_no_pi_deploy_code_starts_or_swaps_at_worker() -> None:
    """hk 5753 — the TaskIQ worker is retired; the pi deploy never names it in code.

    Comments may still describe history; executable lines may not.
    """
    for path in (DEPLOY_SH, SWAP_SH, PI / "swap-trend-pair.sh"):
        offenders = [line for line in _code_lines(path) if "at-worker" in line]
        assert offenders == [], (path.name, offenders)
