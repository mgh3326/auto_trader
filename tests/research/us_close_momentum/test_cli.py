from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from research.orb_replay.rules import ET
from research.us_close_momentum.cli import main

REPO_ROOT = Path(__file__).resolve().parents[3]
KEY_ID = "synthetic-key-id"
SECRET = "synthetic-secret"


def _bars(
    session_date: date, *, decision_open: str, exit_close: str
) -> list[dict[str, str]]:
    start = datetime(
        session_date.year, session_date.month, session_date.day, 15, 0, tzinfo=ET
    )
    rows = []
    for offset in range(60):
        moment = start + timedelta(minutes=offset)
        minute = moment.hour * 60 + moment.minute
        opened = Decimal(decision_open) if minute == 15 * 60 + 30 else Decimal("100")
        closed = Decimal(exit_close) if minute == 15 * 60 + 59 else opened
        rows.append(
            {
                "start": moment.isoformat(),
                "open": str(opened),
                "high": str(max(opened, closed) + Decimal("0.1")),
                "low": str(min(opened, closed) - Decimal("0.1")),
                "close": str(closed),
                "volume": "1",
            }
        )
    return rows


def test_fetch_command_uses_close_window_and_writes_corpus_header(
    tmp_path: Path,
) -> None:
    output = tmp_path / "bars.jsonl"
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        params = parse_qs(urlsplit(str(request.url)).query)
        assert params["start"] == ["2016-01-04T20:00:00Z"]
        assert params["end"] == ["2016-01-04T21:00:00Z"]
        assert params["symbols"] == ["SPY,QQQ"]
        return httpx.Response(200, json={"bars": {}, "next_page_token": None})

    result = main(
        [
            "fetch",
            "--start",
            "2016-01-04",
            "--end",
            "2016-01-04",
            "--out",
            str(output),
        ],
        environ={
            "ALPACA_DATA_API_KEY_ID": KEY_ID,
            "ALPACA_DATA_API_SECRET_KEY": SECRET,
        },
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        repo_root=REPO_ROOT,
        sleep=lambda _seconds: None,
    )

    assert result == 0
    assert len(requests) == 1
    records = [json.loads(line) for line in output.read_text().splitlines()]
    assert records[0]["schema"] == "us-close-momentum-bars/v1"
    assert records[0]["window_start_et"] == "15:00"
    assert records[0]["window_end_et_exclusive"] == "16:00"
    assert [record["symbol"] for record in records[1:]] == ["SPY", "QQQ"]


def test_run_command_scores_only_complete_synthetic_observations(
    tmp_path: Path,
) -> None:
    prior_day = date(2016, 1, 4)
    current_day = date(2016, 1, 5)
    corpus = tmp_path / "bars.jsonl"
    header = {
        "record_type": "manifest",
        "schema": "us-close-momentum-bars/v1",
        "symbols": ["SPY", "QQQ"],
        "window_start_et": "15:00",
        "window_end_et_exclusive": "16:00",
        "requested_start": prior_day.isoformat(),
        "requested_end": current_day.isoformat(),
        "feed": "sip",
        "adjustment": "raw",
    }
    records = [header]
    for symbol in ("SPY", "QQQ"):
        records.extend(
            [
                {
                    "symbol": symbol,
                    "session_date": prior_day.isoformat(),
                    "bars": _bars(prior_day, decision_open="100", exit_close="101"),
                },
                {
                    "symbol": symbol,
                    "session_date": current_day.isoformat(),
                    "bars": _bars(
                        current_day, decision_open="102", exit_close="103.02"
                    ),
                },
            ]
        )
    corpus.write_text("".join(json.dumps(row) + "\n" for row in records))
    report = tmp_path / "report.md"

    result = main(
        ["run", "--bars", str(corpus), "--out", str(report)],
        repo_root=REPO_ROOT,
    )

    assert result == 0
    text = report.read_text()
    assert "Experiment-Test-Look: no" in text
    machine = json.loads(report.with_suffix(".json").read_text())
    assert machine["paired_complete_spy_qqq_dates"] == 1
    for symbol in ("SPY", "QQQ"):
        summary = machine["summaries"][symbol]
        assert summary["A_price_only"]["0"]["entered_sessions"] == 1
        assert summary["B_price_plus_rebalance_condition"]["status"] == "not_evaluated"
        assert summary["C_matched_price_filter"]["status"] == "not_evaluated"


def test_run_refuses_a_corpus_declared_outside_the_exploration_window(
    tmp_path: Path,
) -> None:
    corpus = tmp_path / "sealed-bars.jsonl"
    corpus.write_text(
        json.dumps(
            {
                "record_type": "manifest",
                "schema": "us-close-momentum-bars/v1",
                "symbols": ["SPY", "QQQ"],
                "window_start_et": "15:00",
                "window_end_et_exclusive": "16:00",
                "requested_start": "2025-01-02",
                "requested_end": "2025-01-02",
                "feed": "sip",
                "adjustment": "raw",
            }
        )
        + "\n"
    )

    result = main(
        ["run", "--bars", str(corpus), "--out", str(tmp_path / "sealed.md")],
        repo_root=REPO_ROOT,
    )

    assert result == 2
    assert not (tmp_path / "sealed.md").exists()
