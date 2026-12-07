"""hk 7906 — candidate-scoring Dagu copies mirror the registered schedules.

The repository keeps unregistered copies only: each copy runs the holdings
capture, the scoring build and then the level-plan build from that run, as a
chain of sequential steps. The follower copy runs a single long-lived process.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
DAG_DIR = ROOT / "deploy" / "dagu" / "at-candidate-scoring"

FOLLOWER = "at-candidate-scoring-follower.yaml"

CASES = {
    "at-candidate-scoring-kr.yaml": {
        "schedules": [
            "CRON_TZ=Asia/Seoul 52 7 * * 1-5",
            "CRON_TZ=Asia/Seoul 33 9 * * 1-5",
            "CRON_TZ=Asia/Seoul 33 11 * * 1-5",
            "CRON_TZ=Asia/Seoul 33 14 * * 1-5",
            "CRON_TZ=Asia/Seoul 47 15 * * 1-5",
            "CRON_TZ=Asia/Seoul 33 19 * * 1-5",
        ],
        "market": "kr",
        # The capture CLI names the snapshot market, the scoring CLI the rank.
        "capture_market": "kr",
        "captures": ["kis", "toss"],
        "plans": "kr,kr_nxt",
    },
    "at-candidate-scoring-us.yaml": {
        "schedules": [
            "CRON_TZ=America/New_York 13 7 * * 1-5",
            "CRON_TZ=America/New_York 43 9 * * 1-5",
            "CRON_TZ=America/New_York 43 12 * * 1-5",
            "CRON_TZ=America/New_York 43 15 * * 1-5",
        ],
        "market": "us",
        "capture_market": "us",
        "captures": ["kis", "toss"],
        "plans": "us",
    },
    "at-candidate-scoring-crypto.yaml": {
        "schedules": ["CRON_TZ=UTC 17 */2 * * *"],
        "market": "upbit",
        # Upbit holdings are captured under the crypto scoring market.
        "capture_market": "crypto",
        "captures": ["upbit"],
        "plans": "upbit",
    },
}


def _doc(name: str) -> Any:
    return yaml.safe_load((DAG_DIR / name).read_text())


@pytest.mark.parametrize("name", CASES, ids=lambda item: item)
def test_the_copy_mirrors_the_registered_schedule(name: str) -> None:
    doc = _doc(name)
    case = CASES[name]
    assert doc["schedule"] == case["schedules"]
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    # Steps stay a chain: Dagu's default sequential type, never a graph.
    assert doc.get("type", "chain") == "chain"


@pytest.mark.parametrize("name", CASES, ids=lambda item: item)
def test_holdings_then_scoring_then_level_plans(name: str) -> None:
    doc = _doc(name)
    case = CASES[name]
    steps = doc["steps"]
    names = [step["name"] for step in steps]
    assert names == [
        *[f"capture-{account}" for account in case["captures"]],
        "score",
        "build-level-plans",
    ]

    for step, account in zip(steps, case["captures"], strict=False):
        command = step["command"]
        assert "scripts.account_value_snapshot" in command
        assert (
            f"--account {account} --scoring-market {case['capture_market']} --commit"
            in command
        )

    score = steps[-2]["command"]
    assert "scripts.candidate_scoring build" in score
    assert f"--market {case['market']}" in score

    plans = steps[-1]["command"]
    assert "scripts.build_level_plans" in plans
    assert "--commit" in plans
    assert "--from-scoring-run latest" in plans
    assert f"--markets {case['plans']}" in plans


@pytest.mark.parametrize("name", [*CASES, FOLLOWER])
def test_the_commands_are_explicit(name: str) -> None:
    """No shell variables: Dagu expands ``$`` before the shell sees it."""
    for step in _doc(name)["steps"]:
        command = step["command"]
        assert "${" not in command
        assert "$market" not in command
        assert "for market" not in command
        assert '"$(cat /root/at-run/deployed-digest)"' in command
        assert "--env-file /root/at-secrets/.env.api" in command
        assert "--rm --init" in command


@pytest.mark.parametrize("name", [*CASES, FOLLOWER])
def test_nothing_registers_the_copies(name: str) -> None:
    stem = name.removesuffix(".yaml")
    for path in (ROOT / "deploy").rglob("*"):
        if not path.is_file() or DAG_DIR in path.parents:
            continue
        if path.suffix not in {".sh", ".py", ".yaml", ".yml"}:
            continue
        if stem in path.read_text(errors="ignore"):
            raise AssertionError(f"{path} registers or references {stem}")


@pytest.mark.parametrize("name", CASES, ids=lambda item: item)
def test_every_capture_command_is_what_its_cli_accepts(name: str) -> None:
    """The capture flags must parse: ``--scoring-market upbit`` is refused."""
    from scripts.account_value_snapshot import parser as capture_parser

    case = CASES[name]
    capture_steps = _doc(name)["steps"][: len(case["captures"])]
    for step, account in zip(capture_steps, case["captures"], strict=True):
        match = re.search(
            r"--account (\S+) --scoring-market (\S+) --commit", step["command"]
        )
        assert match is not None, step["command"]
        args = capture_parser().parse_args(
            ["--account", match.group(1), "--scoring-market", match.group(2)]
        )
        assert args.account == account
        assert args.scoring_market == case["capture_market"]


def test_a_binance_usdm_capture_reads_the_p4_env_file() -> None:
    """The P4 USD-M keys live in ``.env.binance-live``, after ``.env.api``."""
    checked = 0
    for path in sorted(DAG_DIR.glob("*.yaml")):
        doc = yaml.safe_load(path.read_text())
        for step in doc.get("steps") or []:
            command = step.get("command", "")
            if "scripts.account_value_snapshot --account binance-usdm" not in command:
                continue
            checked += 1
            assert (
                "--env-file /root/at-secrets/.env.api --env-file "
                "/root/at-secrets/.env.binance-live" in command
            ), path.name
    assert checked, "no binance-usdm capture copy to check"


def test_follower_runs_until_the_next_premarket() -> None:
    doc = _doc(FOLLOWER)
    assert doc["schedule"] == ["CRON_TZ=Asia/Seoul 40 7 * * *"]
    assert doc["max_active_runs"] == 1
    assert doc["worker_selector"] == {"host": "pi"}
    (step,) = doc["steps"]
    assert step["command"].endswith(
        "/app/.venv/bin/python -m scripts.candidate_scoring_follower kr us upbit"
    )
    assert "/etc/machine-id:/etc/machine-id:ro" in step["command"]


def test_follower_deadline_and_cleanup_target_the_container() -> None:
    doc = _doc(FOLLOWER)
    (step,) = doc["steps"]
    command = step["command"]
    container = "at-candidate-scoring-follower-$DAG_RUN_ID"
    assert f"--name {container} " in command
    deadline = 24 * 3600 - 10 * 60
    assert f"timeout --preserve-status --kill-after=30s {deadline}s " in command
    assert step["timeout_sec"] == deadline + 120
    cleanup = doc["handler_on"]["exit"]["run"]
    assert f"name=^/{container}$" in cleanup
    assert 'docker rm -f "$container_id"' in cleanup
