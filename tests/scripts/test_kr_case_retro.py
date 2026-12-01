"""hk 7995: the KR case retro script is read-only and renders what it reads."""

from __future__ import annotations

import ast
import asyncio
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from scripts import kr_case_retro as retro

SCRIPT = Path(retro.__file__)
REPORT = (
    Path(__file__).resolve().parents[2] / "docs/research/kr-case-retro-2026-12-01.md"
)
DAY = date(2026, 12, 1)


class FakeConnection:
    """Records every statement; every query answers with no rows."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, statement, params=None):  # noqa: ANN001
        self.statements.append(str(statement))
        return []


def test_every_query_is_a_plain_select() -> None:
    retro.assert_read_only_sql(retro.QUERIES)
    assert retro.QUERIES  # the guard ran over something


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO t VALUES (1)",
        "SELECT 1; DELETE FROM t",
        "WITH x AS (SELECT 1) UPDATE t SET a = 1",
        "SELECT 1 FROM t FOR UPDATE; DROP TABLE t",
    ],
)
def test_the_guard_rejects_anything_that_could_write(sql: str) -> None:
    with pytest.raises(ValueError):
        retro.assert_read_only_sql({"bad": sql})


def test_collect_runs_only_selects_after_the_read_only_transaction() -> None:
    conn = FakeConnection()

    async def go() -> None:
        await retro.read_only_transaction(conn)
        await retro.collect(conn, ("105560",), DAY)

    asyncio.run(go())
    first, second, *queries = conn.statements
    assert "REPEATABLE READ READ ONLY" in first
    assert "statement_timeout" in second
    assert queries
    for sql in queries:
        assert sql.lstrip().split(None, 1)[0].lower() in {"select", "with"}, sql
        assert not retro._WRITE_WORDS.search(sql), sql


def test_the_module_imports_no_order_or_broker_surface() -> None:
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)
    forbidden = (
        "app.services.brokers",
        "app.services.order",
        "app.mcp_server",
        "app.services.execution",
        "app.services.mandate",
        "app.services.level_plans.store",
    )
    assert not [name for name in imported if name.startswith(forbidden)]
    source = SCRIPT.read_text(encoding="utf-8")
    for token in (".commit(", ".add(", "session.begin", "insert(", "delete("):
        assert token not in source


def _data() -> dict:
    cutoff = datetime(2026, 12, 1, 4, 26, tzinfo=UTC)
    return {
        "events": [
            {
                "symbol": "034020",
                "source": "naver_disclosure",
                "category": "disclosure",
                "title": "단일판매ㆍ공급계약체결",
                "event_date": date(2026, 11, 30),
                "published_precision": None,
                "known_at": datetime(2026, 11, 30, 7, 20, tzinfo=UTC),
                "receipt_unproven": False,
            }
        ],
        "picks": [],
        "movers": [],
        "first_batch": [],
        "runs": [
            {
                "symbol": "034020",
                "board": "buy",
                "rank": None,
                "stored_at": cutoff,
                "cutoff_at": cutoff,
                "readiness": "0.135",
                "used": 7,
                "not_used": "news_direction",
                "pending_news": "42",
                "unavailable": "below_minimum_readiness",
                "exclusion": None,
            }
        ],
        "pilot": {"034020": []},
        "batches": [],
        "daily": [],
        "plan_batches": [],
        "plans": [],
        "holdings": {"034020": []},
        "runs_total": [],
        "collection_runs": [],
        "hint_coverage": [],
    }


def test_the_timeline_is_ordered_by_when_it_became_knowable() -> None:
    data = _data()
    rows = retro.timeline_rows(data, "034020")
    assert [row[0] for row in rows] == ["11-30 16:20:00", "12-01 13:26:00"]
    assert rows[0][1] == "market_events/naver_disclosure"


def test_missing_values_are_printed_as_unknown_or_none_never_zero() -> None:
    data = _data()
    text = retro.render_markdown(data, None, ("034020",), DAY)
    assert "none" in text  # empty tables print one explicit none row
    assert "unknown (missing source: Dagu run history" in text
    assert "replay: unknown (not run)" in text
    run = retro.run_rows(data, "034020")[0]
    assert (
        run[2] == "none" and run[3] == "0.135" and run[7] == "below_minimum_readiness"
    )


def test_a_run_without_factor_detail_is_unknown_not_zero() -> None:
    data = _data()
    data["runs"][0].update(used=0, not_used="", readiness=None)
    run = retro.run_rows(data, "034020")[0]
    assert run[3] == "unknown"
    assert "unknown" in run[4] and run[5] == "unknown"


def test_the_replay_summary_never_invents_a_fill() -> None:
    replay = {
        "symbols": [
            {
                "symbol": "034020",
                "plan": {
                    "would_be_order": {"side": "buy", "limit_price": "43350"},
                    "entry": {
                        "status": "undeterminable",
                        "reason": "book_tape_not_read",
                        "evidence": {"bar_start": None},
                    },
                    "outcome": "undeterminable",
                    "outcome_reason": "book_tape_not_read",
                },
                "session": {
                    "nxt_after": {
                        "low": "48200.0",
                        "high": "49400.0",
                        "close": "49200.0",
                    },
                    "krx_regular_close": {
                        "close": "48400.0",
                        "basis": "unrevised_auction_bar",
                    },
                },
            }
        ]
    }
    text = "\n".join(retro.replay_lines(replay, "034020"))
    assert "undeterminable" in text and "no bar reached it" in text
    assert "filled" not in text


def test_the_committed_report_embeds_tables_with_the_script_headers() -> None:
    body = REPORT.read_text(encoding="utf-8")
    expected = {
        "timeline": retro.TIMELINE_HEADERS,
        "runs": retro.RUN_HEADERS,
        "coverage": retro.COVERAGE_HEADERS,
        "daily": retro.DAILY_HEADERS,
    }
    for symbol in retro.DEFAULT_SYMBOLS:
        for kind, headers in expected.items():
            marker = f"<!-- generated:{kind} {symbol} -->"
            assert marker in body, marker
            after = body.split(marker, 1)[1].lstrip("\n").splitlines()[0]
            assert after == "| " + " | ".join(headers) + " |", (marker, after)
    # three case sections, each with the four required parts
    for heading in ("Decision", "Outcome", "Next improvement"):
        assert body.count(f"**{heading}") >= 3, heading


def test_main_refuses_to_overwrite_and_needs_a_database_url(
    tmp_path, monkeypatch
) -> None:
    existing = tmp_path / "out.md"
    existing.write_text("keep", encoding="utf-8")
    assert retro.main(["--out", str(existing)]) == 2
    assert existing.read_text(encoding="utf-8") == "keep"
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert retro.main([]) == 2


def test_parse_args_rejects_a_bad_symbol() -> None:
    with pytest.raises(SystemExit):
        retro.parse_args(["--symbols", "ab12"])
    args = retro.parse_args(["--symbols", "105560,105560"])
    assert args.symbols == ("105560",)
