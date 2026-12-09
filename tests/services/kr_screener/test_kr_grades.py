from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from app.services.kr_screener.catalog import PRESETS
from app.services.kr_screener.evaluation import evaluate
from app.services.kr_screener.grades import COMPONENTS, compute_grades, letter
from app.services.kr_screener.inputs import SessionInputs
from scripts import kr_screener


def test_grades_use_sector_midrank_and_feed_each_grade_preset():
    universe = {}
    for sector, prefix in (("large", "1"), ("small", "2")):
        for index in range(1, 7 if prefix == "1" else 4):
            score = Decimal(min(index, 5))
            universe[f"{prefix}{index:05d}"] = {
                "sector": sector,
                "market_cap": Decimal(index),
                **{
                    metric: score if higher else 10 - score
                    for group in COMPONENTS.values()
                    for _, metric, higher in group
                },
            }
    universe["100001"]["per"] = Decimal("NaN")
    universe["100002"].pop("sector")
    rows = {row.symbol: row for row in compute_grades(universe)}
    assert rows["100001"].missing_inputs["value_grade"] == ("per_ttm",)
    assert rows["100002"].reasons["growth_grade"] == "missing_sector"
    assert rows["200001"].reasons["quality_grade"] == "small_sector"
    assert rows["200001"].points == {}
    for symbol in ("100005", "100006"):
        assert set(rows[symbol].points.values()) == {Decimal("87.5")}
        assert set(rows[symbol].letters.values()) == {"A"}
    for row in rows.values():
        universe[row.symbol].update(row.points)
    for name, preset in PRESETS.items():
        if name.startswith("grade_"):
            run = evaluate(preset, universe)
            assert run.status == "computed"
            assert [row.symbol for row in run.ranked[:2]] == ["100006", "100005"]


def test_missing_input_and_insufficient_input_peers_are_distinct():
    universe = {
        str(i): {"sector": "s", "per": Decimal(i + 1), "pbr": Decimal(i + 1)}
        for i in range(5)
    }
    universe["0"].pop("pbr")
    rows = {row.symbol: row for row in compute_grades(universe)}
    assert rows["0"].reasons["value_grade"] == "missing_inputs"
    assert rows["1"].reasons["value_grade"] == "insufficient_input_peers"
    assert rows["1"].reasons["composite_grade"] == "missing_grades"
    assert letter(Decimal("89.9999")) == "A"
    assert letter(Decimal("90")) == "A+"


@pytest.mark.asyncio
async def test_grades_cli_defaults_to_read_only_and_passes_cutoff(monkeypatch):
    from app.core import db

    session = date(2026, 12, 8)
    cutoff = datetime(2026, 12, 9, tzinfo=UTC)
    observed = []

    class Database:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def execute(self, statement):
            observed.append(str(statement))

    async def load(database, day, at, presets, *, grades):
        assert day == session and at == cutoff and presets == () and grades
        return SessionInputs(
            day, at, {}, {}, grades=tuple(compute_grades({"000001": {}}))
        )

    monkeypatch.setattr(db, "AsyncSessionLocal", Database)
    monkeypatch.setattr(kr_screener, "load_inputs", load)
    _, args = kr_screener._parse(["grades", "--date", session.isoformat()])
    result = await kr_screener._run_grades(session, cutoff, write=args.commit)
    assert result["mode"] == "dry_run"
    assert result["rows"][0]["reasons"]["value_grade"] == "missing_sector"
    assert observed == ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"]
