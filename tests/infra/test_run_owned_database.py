"""Unit contracts for fail-closed pytest database ownership."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

from tests import _run_owned_database as owned_db
from tests import conftest as conftest_module

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROBE = _REPO_ROOT / "tests" / "infra" / "db_skip_probe.py"
_CLOSED_PORT_URL = "postgresql+asyncpg://postgres:postgres@127.0.0.1:1/test_db"
# Variables a child probe must never inherit from this process: the test
# server selection, the CI switch, and any run-owned database state.
_CHILD_STRIPPED_ENV = frozenset(
    {
        owned_db.TEST_DATABASE_URL_ENV,
        "CI",
        "PYTEST_XDIST_WORKER",
        "PYTEST_ADDOPTS",
        "DATABASE_URL",
        owned_db.DATABASE_NAME_ENV,
        owned_db.BASE_DATABASE_URL_ENV,
        owned_db.RUN_UID_ENV,
        owned_db.OWNER_TOKEN_ENV,
        owned_db.SHARED_DATABASE_ENV,
        "AUTO_TRADER_DB_PROBE_FORBID_CONNECT",
    }
)


def _run_probe(
    *,
    variable: str | None = None,
    ci: str | None = None,
    shared: bool = False,
    forbid_connect: bool = False,
    extra_args: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    """Run the probe file as a child pytest process with a chosen environment."""

    env = {k: v for k, v in os.environ.items() if k not in _CHILD_STRIPPED_ENV}
    # "Unset" is passed as a blank value. The rule treats blank as unset, and
    # conftest's env-file loader uses setdefault, so a developer's .env.test
    # cannot switch the child back on.
    env[owned_db.TEST_DATABASE_URL_ENV] = "" if variable is None else variable
    if ci is not None:
        env["CI"] = ci
    if shared:
        env[owned_db.SHARED_DATABASE_ENV] = "1"
    if forbid_connect:
        env["AUTO_TRADER_DB_PROBE_FORBID_CONNECT"] = "1"
    command = [
        sys.executable,
        "-m",
        "pytest",
        str(_PROBE),
        "-q",
        "-rs",
        "-p",
        "no:cacheprovider",
        *extra_args,
    ]
    return subprocess.run(
        command,
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )


_SUMMARY_PATTERN = re.compile(r"\d+ (passed|failed|error|skipped)")


def _summary_line(output: str) -> str:
    lines = [line for line in output.splitlines() if _SUMMARY_PATTERN.search(line)]
    return lines[-1] if lines else ""


@pytest.mark.parametrize(
    ("value", "named"),
    [(None, False), ("", False), ("   ", False), (_CLOSED_PORT_URL, True)],
)
def test_test_database_url_is_named_only_when_set_and_not_blank(
    monkeypatch: pytest.MonkeyPatch,
    value: str | None,
    named: bool,
) -> None:
    _clear_database_env(monkeypatch)
    if value is not None:
        monkeypatch.setenv(owned_db.TEST_DATABASE_URL_ENV, value)

    assert owned_db.is_test_database_url_named() is named


def test_default_address_refuses_instead_of_naming_a_host() -> None:
    url = make_url(owned_db.DEFAULT_TEST_DATABASE_URL)

    assert url.host == "127.0.0.1"
    assert url.port == 1
    assert url.database == "test_db"


def test_blank_variable_configures_the_refusing_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_database_env(monkeypatch)
    monkeypatch.setenv(owned_db.TEST_DATABASE_URL_ENV, "  ")

    owned_db.configure_test_database_environment()

    assert owned_db.os.environ[owned_db.DATABASE_NAME_ENV].startswith("test_db_pytest_")
    assert "127.0.0.1:1/" in owned_db.os.environ["DATABASE_URL"]


def test_unset_variable_skips_db_test_and_never_connects() -> None:
    """Row 1: unset, CI not 'true' -> DB test skipped, unit test runs, no connect."""

    result = _run_probe(variable=None, ci=None, forbid_connect=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed, 1 skipped" in result.stdout
    skipped = [
        line for line in result.stdout.splitlines() if line.startswith("SKIPPED")
    ]
    assert skipped and "AUTO_TRADER_TEST_DATABASE_URL" in skipped[0]
    assert "asyncpg.connect was attempted" not in result.stdout


def test_unset_variable_under_ci_fails_with_the_variable_name_not_a_skip() -> None:
    """Row 2: unset, CI='true' -> error naming the variable, no DB test skipped."""

    result = _run_probe(variable=None, ci="true")

    assert result.returncode != 0
    assert "AUTO_TRADER_TEST_DATABASE_URL is unset or blank" in result.stdout
    assert "SKIPPED" not in result.stdout
    assert "error" in _summary_line(result.stdout)


def test_unset_variable_under_ci_without_db_tests_still_runs_the_unit_test() -> None:
    """A CI selection with no DB test does not touch the server at all."""

    result = _run_probe(
        variable=None, ci="true", extra_args=("-k", "test_unit_probe_runs")
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert "AUTO_TRADER_TEST_DATABASE_URL" not in result.stdout


@pytest.mark.parametrize("ci", [None, "true"])
def test_named_closed_port_keeps_db_test_erroring_not_skipped(ci: str | None) -> None:
    """Row 3: set, not blank -> the DB test errors as today, whatever CI says."""

    result = _run_probe(variable=_CLOSED_PORT_URL, ci=ci)

    assert result.returncode != 0
    assert "Connect call failed" in result.stdout
    assert "SKIPPED" not in result.stdout
    # The session-scoped bootstrap error is shared, so every test in the
    # selection reports it: the DB test is not the only error.
    assert "2 errors" in result.stdout


def test_collect_only_never_connects_or_errors_under_ci_unset_variable() -> None:
    result = _run_probe(variable=None, ci="true", extra_args=("--collect-only",))

    assert result.returncode == 0, result.stdout + result.stderr


def test_shared_mode_follows_the_same_table() -> None:
    result = _run_probe(variable=None, ci=None, shared=True, forbid_connect=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed, 1 skipped" in result.stdout


def _clear_database_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        owned_db.DATABASE_NAME_ENV,
        owned_db.BASE_DATABASE_URL_ENV,
        owned_db.RUN_UID_ENV,
        owned_db.OWNER_TOKEN_ENV,
        owned_db.SHARED_DATABASE_ENV,
        owned_db.TEST_DATABASE_URL_ENV,
        "DATABASE_URL",
        "PYTEST_XDIST_WORKER",
    ):
        monkeypatch.delenv(name, raising=False)


def test_serial_configuration_uses_fresh_owned_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_database_env(monkeypatch)

    owned_db.configure_test_database_environment()

    database_name = owned_db.os.environ[owned_db.DATABASE_NAME_ENV]
    assert re.fullmatch(r"test_db_pytest_[0-9a-f]{12}_main", database_name)
    assert owned_db.os.environ["DATABASE_URL"].endswith(f"/{database_name}")
    assert owned_db.uses_run_owned_database() is True


def test_xdist_worker_reuses_run_identity_but_gets_worker_suffix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_database_env(monkeypatch)
    monkeypatch.setenv(owned_db.RUN_UID_ENV, "a1b2c3d4e5f6")
    monkeypatch.setenv(owned_db.OWNER_TOKEN_ENV, "7" * 32)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw3")

    owned_db.configure_test_database_environment()

    assert (
        owned_db.os.environ[owned_db.DATABASE_NAME_ENV]
        == "test_db_pytest_a1b2c3d4e5f6_gw3"
    )


def test_shared_database_requires_exact_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_database_env(monkeypatch)
    monkeypatch.setenv(owned_db.SHARED_DATABASE_ENV, "1")

    owned_db.configure_test_database_environment()

    assert owned_db.DATABASE_NAME_ENV not in owned_db.os.environ
    assert owned_db.os.environ["DATABASE_URL"].endswith("/test_db")
    assert owned_db.uses_shared_test_database() is True
    assert (
        owned_db.validate_run_owned_database_url(
            owned_db.os.environ["DATABASE_URL"]
        ).database
        == "test_db"
    )
    with pytest.raises(RuntimeError, match="unsafe or unowned"):
        owned_db.validate_run_owned_database_url(
            "postgresql+asyncpg://postgres:postgres@localhost:5432/production"
        )

    _clear_database_env(monkeypatch)
    monkeypatch.setenv(
        owned_db.TEST_DATABASE_URL_ENV,
        "postgresql+asyncpg://postgres:postgres@localhost:5432/auto_trader",
    )
    with pytest.raises(RuntimeError, match="dedicated test_db"):
        owned_db.configure_test_database_environment()


def test_shared_database_rejects_same_name_on_a_different_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_database_env(monkeypatch)
    monkeypatch.setenv(owned_db.SHARED_DATABASE_ENV, "1")
    monkeypatch.setenv(
        owned_db.TEST_DATABASE_URL_ENV,
        "postgresql+asyncpg://test_user:test_pass@test-db.example:5432/test_db",
    )

    owned_db.configure_test_database_environment()

    with pytest.raises(RuntimeError, match="unowned PostgreSQL server"):
        owned_db.validate_run_owned_database_url(
            "postgresql+asyncpg://test_user:test_pass@other-db.example:5432/test_db"
        )


@pytest.mark.parametrize("value", ["true", "yes", "2", "-1"])
def test_shared_database_rejects_ambiguous_opt_in(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    _clear_database_env(monkeypatch)
    monkeypatch.setenv(owned_db.SHARED_DATABASE_ENV, value)

    with pytest.raises(RuntimeError, match="must be exactly 0 or 1"):
        owned_db.configure_test_database_environment()


def test_drop_name_must_belong_to_current_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_database_env(monkeypatch)
    monkeypatch.setenv(owned_db.RUN_UID_ENV, "a1b2c3d4e5f6")

    with pytest.raises(RuntimeError, match="different run"):
        owned_db.validate_owned_database_name("test_db_pytest_000000000000_main")
    with pytest.raises(RuntimeError, match="unsafe or unowned"):
        owned_db.validate_owned_database_name("production")


def test_database_url_guard_accepts_the_current_run_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_database_env(monkeypatch)
    monkeypatch.setenv(owned_db.RUN_UID_ENV, "a1b2c3d4e5f6")
    monkeypatch.setenv(owned_db.OWNER_TOKEN_ENV, "7" * 32)
    owned_db.configure_test_database_environment()

    url = owned_db.validate_run_owned_database_url(owned_db.os.environ["DATABASE_URL"])
    assert url.database == owned_db.os.environ[owned_db.DATABASE_NAME_ENV]


@pytest.mark.parametrize(
    "database_url",
    [
        "postgresql+asyncpg://prod_user:secret@prod-db.example/production",
        "postgresql+asyncpg://prod_user:secret@prod-db.example/test_db_pytest_a1b2c3d4e5f6_main",
        "postgresql+asyncpg://postgres:postgres@localhost:5432/production",
    ],
)
def test_database_url_guard_rejects_production_like_urls(
    monkeypatch: pytest.MonkeyPatch,
    database_url: str,
) -> None:
    _clear_database_env(monkeypatch)
    monkeypatch.setenv(owned_db.RUN_UID_ENV, "a1b2c3d4e5f6")
    monkeypatch.setenv(owned_db.OWNER_TOKEN_ENV, "7" * 32)
    owned_db.configure_test_database_environment()

    with pytest.raises(RuntimeError):
        owned_db.validate_run_owned_database_url(database_url)


def test_blank_variable_is_not_replaced_by_an_env_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A blank child stays unset when an env file names the variable.

    The file is a temporary one that names the closed default address; no real
    ``.env.test`` is read. conftest's loader only fills unset keys, so the blank
    value a child passes for "unset" wins over any file.
    """

    _clear_database_env(monkeypatch)
    monkeypatch.setenv(owned_db.TEST_DATABASE_URL_ENV, "")
    env_file = tmp_path / "env.test"
    env_file.write_text(
        f"{owned_db.TEST_DATABASE_URL_ENV}={_CLOSED_PORT_URL}\n", encoding="utf-8"
    )

    conftest_module._load_env_file(env_file)

    assert owned_db.os.environ[owned_db.TEST_DATABASE_URL_ENV] == ""
    assert owned_db.is_test_database_url_named() is False


def test_absent_variable_is_named_by_an_env_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Control for the test above: with no value set, the same file names it."""

    _clear_database_env(monkeypatch)
    # The loader writes os.environ directly, which monkeypatch does not undo
    # for a name it never recorded. Recording the name first makes the teardown
    # remove the value the loader sets, so later tests see it unset again.
    monkeypatch.setenv(owned_db.TEST_DATABASE_URL_ENV, "")
    monkeypatch.delenv(owned_db.TEST_DATABASE_URL_ENV)
    env_file = tmp_path / "env.test"
    env_file.write_text(
        f"{owned_db.TEST_DATABASE_URL_ENV}={_CLOSED_PORT_URL}\n", encoding="utf-8"
    )

    conftest_module._load_env_file(env_file)

    assert owned_db.is_test_database_url_named() is True


def test_every_bootstrap_dependent_conftest_fixture_is_a_database_fixture() -> None:
    """A conftest fixture that needs the schema barrier must be a DB fixture.

    Such a fixture pulls ``_bootstrap_test_schema`` in. If its name is missing
    from ``_DATABASE_FIXTURE_NAMES``, collection does not mark the tests that
    use it as DB items, so with the variable unset they connect to the refusing
    default address and error instead of skipping with a reason.
    """

    tree = ast.parse(Path(conftest_module.__file__).read_text(encoding="utf-8"))
    dependent: set[str] = set()
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        decorators = [ast.unparse(decorator) for decorator in node.decorator_list]
        if not any("fixture" in decorator for decorator in decorators):
            continue
        arguments = {arg.arg for arg in (*node.args.args, *node.args.kwonlyargs)}
        if "_bootstrap_test_schema" in arguments and node.name != (
            "_bootstrap_test_schema"
        ):
            dependent.add(node.name)

    assert dependent, "the scan found no bootstrap-dependent fixtures"
    missing = sorted(dependent - conftest_module._DATABASE_FIXTURE_NAMES)
    assert not missing, (
        "fixtures that depend on _bootstrap_test_schema must be listed in "
        f"tests/conftest.py _DATABASE_FIXTURE_NAMES: {missing}"
    )
