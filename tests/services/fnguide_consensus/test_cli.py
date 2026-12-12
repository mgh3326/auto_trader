"""hk 6508: CLI wiring with a mock transport over saved fixtures (no network, no DB)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager

import httpx
import pytest

import scripts.collect_fnguide_consensus as cli
from app.services.fnguide_consensus.client import FnguideClient
from tests.services.fnguide_consensus._helpers import load_fixture

pytestmark = pytest.mark.unit

_FIXTURES = {
    ("724900", "Consensus"): "724900_consensus.html",
    ("724900", "Invest"): "724900_invest.html",
    ("724901", "Consensus"): "724901_consensus.html",
    ("724902", "Consensus"): "724902_consensus.html",
}


def _handler(request: httpx.Request) -> httpx.Response:
    page = request.url.path.rsplit("/", 1)[-1]
    code = request.url.params.get("cmp_cd", "")
    name = _FIXTURES.get((code, page))
    if name is None:
        return httpx.Response(404)
    return httpx.Response(200, text=load_fixture(name))


@pytest.fixture
def mock_transport(monkeypatch):
    def factory(**kwargs):
        kwargs.pop("interval", None)
        return FnguideClient(
            transport=httpx.MockTransport(_handler),
            min_interval=0.0,
            concurrency=kwargs.get("concurrency", 2),
            retries=kwargs.get("retries", 0),
            timeout=kwargs.get("timeout", 5.0),
        )

    monkeypatch.setattr(cli, "FnguideClient", factory)


def _run(capsys, argv):
    code = cli.main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


def test_dry_run_with_explicit_symbols_writes_nothing_and_reports(
    capsys, mock_transport
) -> None:
    code, report = _run(capsys, ["--symbols", "724900,724901", "--pages", "Consensus"])

    assert code == 0
    assert report["mode"] == "dry-run"
    assert report["universe"] == "explicit"
    assert report["written"] == []
    assert report["totals"]["parsed_pages"] == 2
    assert report["failures"] == []


def test_isolated_page_failure_is_attention_not_failure(capsys, mock_transport) -> None:
    code, report = _run(capsys, ["--symbols", "724902", "--pages", "Consensus,Invest"])

    assert code == 3
    assert report["failures"] == [
        {"symbol": "724902", "page": "Invest", "kind": "http_4xx", "http_status": 404}
    ]
    parsed = {(p["symbol"], p["page"]): p for p in report["parsed"]}
    assert parsed[("724902", "Consensus")]["reason"] == "all_consensus_values_null"


def test_nothing_parsed_is_a_failure(capsys, mock_transport) -> None:
    code, report = _run(capsys, ["--symbols", "724902", "--pages", "Invest"])

    assert code == 1
    assert report["totals"]["parsed_pages"] == 0


def test_sustained_transport_failure_reports_abort_and_exits_one(
    capsys, monkeypatch
) -> None:
    requests = 0

    def fail_transport(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        raise httpx.ConnectError("connection reset", request=request)

    def factory(**kwargs):
        return FnguideClient(
            transport=httpx.MockTransport(fail_transport),
            min_interval=0.0,
            concurrency=kwargs.get("concurrency", 2),
            retries=0,
            timeout=kwargs.get("timeout", 5.0),
        )

    monkeypatch.setattr(cli, "FnguideClient", factory)
    symbols = ",".join(f"{number:06d}" for number in range(1, 21))
    code, report = _run(
        capsys,
        ["--symbols", symbols, "--pages", "Consensus", "--page-timeout", "1"],
    )

    assert code == 1
    assert report["aborted"] == "consecutive_transport_failures"
    assert 5 <= report["totals"]["failed_pages"] <= 6
    assert requests <= 6


def test_bad_symbol_is_a_usage_error(capsys) -> None:
    assert cli.main(["--symbols", "12345"]) == 2


def test_unknown_page_is_a_usage_error(capsys) -> None:
    assert cli.main(["--symbols", "724900", "--pages", "Nope"]) == 2


def test_concurrency_above_two_is_a_usage_error(capsys) -> None:
    assert cli.main(["--symbols", "724900", "--concurrency", "3"]) == 2


def test_dry_run_and_commit_are_mutually_exclusive(capsys) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--symbols", "724900", "--dry-run", "--commit"])


def test_commit_report_counts_existing_daily_keys_separately(
    capsys, mock_transport, monkeypatch
) -> None:
    outcomes = {
        ("724900", "Consensus"): False,
        ("724900", "Invest"): False,
        ("724901", "Consensus"): True,
    }

    @asynccontextmanager
    async def page_sink(enabled, written, _write_errors):
        assert enabled

        async def write(parsed):
            written.append(
                {
                    "symbol": parsed.symbol,
                    "page": parsed.page,
                    "inserted": outcomes[(parsed.symbol, parsed.page)],
                    "statement_rows_written": 3,
                    "statements_unchanged": 1,
                }
            )

        yield write

    monkeypatch.setattr(cli, "_page_sink", page_sink)
    _, report = _run(
        capsys,
        [
            "--commit",
            "--symbols",
            "724900,724901",
            "--pages",
            "Consensus,Invest",
        ],
    )

    assert report["totals"]["existing_daily_skipped_pages"] == 2
    assert report["totals"]["existing_daily_skipped_symbols"] == 1
    assert report["totals"]["statement_rows_written"] == 9
    assert report["totals"]["statements_unchanged"] == 3
