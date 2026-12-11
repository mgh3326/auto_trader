from contextlib import asynccontextmanager
from datetime import date
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers.kr_on_demand import router
from app.services import kr_on_demand as service
from app.services.kr_screener.inputs import SessionInputs

DAY = date(2026, 11, 30)
PRESET = "low_per_high_roe"
CUTOFF = "2026-12-01T08:30:00+09:00"
PRESETS_PATH = "/trading/api/kr-screener/runs"
GRADES_PATH = "/trading/api/kr-screener/grades"
TEMPERATURE_PATH = "/trading/api/kr-market-temperature"
TECHNICAL_PATH = "/trading/api/technical-rating"
TOKEN = {"X-Candidate-Scoring-Read-Token": "synthetic-token"}


class Result(list):
    def mappings(self):
        return self


class Receipts:
    def __init__(self):
        self.rows = {}
        self.opened = 0
        self.locked = set()

    @asynccontextmanager
    async def session(self):
        self.opened += 1
        yield self

    @asynccontextmanager
    async def begin(self):
        yield

    async def commit(self):
        pass

    async def execute(self, statement, params=None):
        sql = str(statement).strip()
        if sql.startswith("SET TRANSACTION"):
            return
        if sql.startswith("SELECT DISTINCT ON (run_key)"):
            latest = {}
            for row in sorted(self.rows.values(), key=lambda row: row["attempt"]):
                if row["run_key"] in params["keys"]:
                    latest[row["run_key"]] = row
            return Result(latest.values())
        if sql.startswith("SELECT id AS run_id"):
            rows = [self.rows[id_] for id_ in params["ids"] if id_ in self.rows]
            if "SKIP LOCKED" in sql:
                return Result(
                    row
                    for row in rows
                    if row["result"] is None and row["run_id"] not in self.locked
                )
            return Result(rows)
        if sql.startswith("INSERT INTO"):
            for row in params:
                self.rows.setdefault(
                    row["id"],
                    {
                        "run_id": row["id"],
                        "run_key": row.get("key", row["id"]),
                        "attempt": row.get("attempt", 1),
                        "producer": row["producer"],
                        "definition_version": row["version"],
                        "session_date": row["day"],
                        "cutoff": row["cutoff"],
                        "result": None,
                    },
                )
            return
        if sql.startswith("UPDATE"):
            for row in params:
                self.rows[row["id"]]["result"] = row["result"]
            return
        raise AssertionError(sql)


@pytest_asyncio.fixture
async def http(monkeypatch):
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "synthetic-token")
    receipts = Receipts()
    monkeypatch.setattr(service.database, "AsyncSessionLocal", receipts.session)
    freshness = {"krx_official_completion": {"kospi": None, "kosdaq": None}}
    monkeypatch.setattr(
        service, "read_input_freshness", AsyncMock(return_value=freshness)
    )
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(router)

    async def session():
        async with receipts.session() as db:
            yield db

    app.dependency_overrides[get_db] = session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client, receipts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path", [PRESETS_PATH, GRADES_PATH, TEMPERATURE_PATH, TECHNICAL_PATH]
)
async def test_run_gate_token_and_explicit_flag(http, monkeypatch, path):
    client, receipts = http
    body = {"run": True, "date": DAY.isoformat()}
    assert (await client.post(path, json=body)).status_code == 403
    assert (
        await client.post(path, json=body, headers={next(iter(TOKEN)): "wrong"})
    ).status_code == 401
    monkeypatch.setattr(settings, "candidate_scoring_enabled", False)
    assert (await client.post(path, json=body, headers=TOKEN)).status_code == 404
    assert receipts.opened == 0
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    if path == PRESETS_PATH:
        body["preset"] = PRESET
    for flag in (False, "true", 1):
        assert (
            await client.post(path, json={**body, "run": flag}, headers=TOKEN)
        ).status_code == 422
    body.pop("run")
    assert (await client.post(path, json=body, headers=TOKEN)).status_code == 422
    assert not receipts.rows


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", [None, "official_market_cap_unavailable"])
async def test_screener_stores_once_polls_and_replays(http, monkeypatch, unavailable):
    client, receipts = http
    monkeypatch.setattr(service, "find_preset_summary", AsyncMock(return_value=None))

    async def inputs(db, day, cutoff, presets):
        return SessionInputs(day, cutoff, {}, {}, unavailable)

    monkeypatch.setattr(service, "load_inputs", AsyncMock(side_effect=inputs))
    stored_id = uuid4()
    writer = AsyncMock(return_value=stored_id)
    monkeypatch.setattr(service, "persist", writer)
    body = {"run": True, "preset": PRESET, "date": DAY.isoformat(), "cutoff": CUTOFF}
    first = await client.post(PRESETS_PATH, json=body, headers=TOKEN)
    assert first.status_code == 202, first.text
    pending = first.json()["runs"][0]
    assert pending["status"] == "pending"
    assert (await client.get(pending["poll_url"])).status_code == 403
    poll = await client.get(pending["poll_url"], headers=TOKEN)
    assert poll.status_code == 200
    stored = poll.json()
    assert stored["run_id"] == pending["run_id"]
    assert stored["stored_run_id"] == (None if unavailable else str(stored_id))
    assert stored["status"] == ("not_computable" if unavailable else "computed")
    if unavailable:
        assert stored["unavailable_reason"] == unavailable
        writer.assert_not_awaited()
    else:
        writer.assert_awaited_once()
    assert stored["input_freshness"]["krx_official_completion"]["kosdaq"] is None

    body["cutoff"] = "2026-11-30T23:30:00Z"
    replay = await client.post(PRESETS_PATH, json=body, headers=TOKEN)
    assert replay.status_code == 200
    assert replay.json()["runs"] == [stored]
    assert len(receipts.rows) == 1
    service.load_inputs.assert_awaited_once()


@pytest.mark.asyncio
async def test_in_progress_receipt_is_shared(http, monkeypatch):
    client, receipts = http
    produce = AsyncMock()
    monkeypatch.setattr(service, "_produce", produce)
    run = service.Run(service.TEMPERATURE, DAY, None)
    receipts.locked.add(run.id)
    body = {"run": True, "date": DAY.isoformat()}
    first = await client.post(TEMPERATURE_PATH, json=body, headers=TOKEN)
    retry = await client.post(TEMPERATURE_PATH, json=body, headers=TOKEN)
    assert first.status_code == retry.status_code == 202
    assert first.json() == retry.json()
    poll = await client.get(first.json()["runs"][0]["poll_url"], headers=TOKEN)
    assert poll.status_code == 202
    produce.assert_not_awaited()


@pytest.mark.asyncio
async def test_all_presets_reuses_a_completed_single_preset(http, monkeypatch):
    client, receipts = http
    monkeypatch.setattr(service, "find_preset_summary", AsyncMock(return_value=None))

    async def inputs(db, day, cutoff, presets):
        return SessionInputs(day, cutoff, {}, {})

    monkeypatch.setattr(service, "load_inputs", inputs)
    persist = AsyncMock(side_effect=lambda *args, **kwargs: uuid4())
    monkeypatch.setattr(service, "persist", persist)
    body = {"run": True, "date": DAY.isoformat(), "cutoff": CUTOFF}
    single = await client.post(
        PRESETS_PATH, json={**body, "preset": PRESET}, headers=TOKEN
    )
    response = await client.post(
        PRESETS_PATH, json={**body, "preset": "all"}, headers=TOKEN
    )
    assert single.status_code == response.status_code == 202
    runs = response.json()["runs"]
    assert {run["producer"] for run in runs} == service.PRESETS.keys()
    previously_completed = next(run for run in runs if run["producer"] == PRESET)
    assert previously_completed["run_id"] == single.json()["runs"][0]["run_id"]
    assert previously_completed["status"] == "computed"
    assert len(receipts.rows) == persist.await_count == len(service.PRESETS)
    replay = await client.post(
        PRESETS_PATH, json={**body, "preset": "all"}, headers=TOKEN
    )
    assert replay.status_code == 200
    assert persist.await_count == len(service.PRESETS)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,producer",
    [
        (GRADES_PATH, service.GRADES),
        (TEMPERATURE_PATH, service.TEMPERATURE),
        (TECHNICAL_PATH, service.TECHNICAL_RATING),
    ],
)
async def test_settled_producers_publish_and_replay(http, monkeypatch, path, producer):
    from app.services.kr_screener.grades import compute_grades

    client, _ = http
    body = {"run": True, "date": DAY.isoformat()}
    if producer == service.GRADES:
        body["cutoff"] = CUTOFF
        monkeypatch.setattr(service, "find_grade_summary", AsyncMock(return_value=None))

        async def inputs(db, day, cutoff, presets, *, grades):
            assert grades
            universe = {"000001": {"sector": "업종"}}
            return SessionInputs(
                day, cutoff, universe, {}, grades=tuple(compute_grades(universe))
            )

        monkeypatch.setattr(service, "load_inputs", inputs)
        write = AsyncMock(return_value=uuid4())
        monkeypatch.setattr(service, "persist_grades", write)
    elif producer == service.TEMPERATURE:
        monkeypatch.setattr(
            service.temperature, "read_snapshots", AsyncMock(return_value=[])
        )
        build = AsyncMock(
            return_value={"definition_version": service.temperature.DEFINITION_VERSION}
        )
        monkeypatch.setattr(service.temperature, "build_snapshot", build)
        write = AsyncMock(return_value=True)
        monkeypatch.setattr(service.temperature, "insert_snapshot", write)
    else:
        counts = {"row_count": 1}
        monkeypatch.setattr(
            service.ratings,
            "read_kr_summary",
            AsyncMock(side_effect=lambda *args: counts.copy()),
        )
        build = AsyncMock(return_value=[{"symbol": "000001"}, {"symbol": "000002"}])
        monkeypatch.setattr(service.ratings, "build_session", build)

        async def insert_missing(db, snapshots):
            assert snapshots[-1]["symbol"] == "000002"
            counts["row_count"] = 2

        write = AsyncMock(side_effect=insert_missing)
        monkeypatch.setattr(service.ratings, "insert_session", write)

    first = await client.post(path, json=body, headers=TOKEN)
    replay = await client.post(path, json=body, headers=TOKEN)
    assert first.status_code == 202
    assert replay.status_code == 200
    stored = replay.json()["runs"][0]
    assert stored["run_id"] == first.json()["runs"][0]["run_id"]
    assert stored["producer"] == producer
    assert stored["status"] == "computed"
    write.assert_awaited_once()
    if producer == service.TECHNICAL_RATING:
        assert stored["row_count"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [TEMPERATURE_PATH, TECHNICAL_PATH])
async def test_transient_collection_can_retry_with_old_receipt_preserved(
    http, monkeypatch, path
):
    client, _ = http
    if path == TEMPERATURE_PATH:
        monkeypatch.setattr(
            service.temperature, "read_snapshots", AsyncMock(return_value=[])
        )
        monkeypatch.setattr(
            service.temperature,
            "build_snapshot",
            AsyncMock(side_effect=[None, {"composite": 50}]),
        )
        write = AsyncMock(return_value=True)
        monkeypatch.setattr(service.temperature, "insert_snapshot", write)
    else:
        summary = {"row_count": 0}
        monkeypatch.setattr(
            service.ratings,
            "read_kr_summary",
            AsyncMock(side_effect=lambda *args: summary.copy()),
        )
        monkeypatch.setattr(
            service.ratings,
            "build_session",
            AsyncMock(side_effect=[[], [{"symbol": "000001"}]]),
        )

        async def persist(*args):
            summary["row_count"] = 1

        write = AsyncMock(side_effect=persist)
        monkeypatch.setattr(service.ratings, "insert_session", write)

    body = {"run": True, "date": DAY.isoformat()}
    first = (await client.post(path, json=body, headers=TOKEN)).json()["runs"][0]
    previous = (await client.get(first["poll_url"], headers=TOKEN)).json()
    assert previous["status"] == "not_computable"

    second = await client.post(path, json=body, headers=TOKEN)
    assert second.status_code == 202
    current = second.json()["runs"][0]
    assert current["run_id"] != first["run_id"]
    assert (await client.get(first["poll_url"], headers=TOKEN)).json() == previous
    replay = await client.post(path, json=body, headers=TOKEN)
    assert replay.status_code == 200
    assert replay.json()["runs"][0]["status"] == "computed"
    assert replay.json()["runs"][0]["run_id"] == current["run_id"]
    write.assert_awaited_once()


@pytest.mark.asyncio
async def test_all_preset_and_single_preset_publish_same_input_basis(http, monkeypatch):
    client, _ = http
    monkeypatch.setattr(service, "find_preset_summary", AsyncMock(return_value=None))

    async def inputs(db, day, cutoff, presets):
        basis = {"kr_symbol_universe": "universe-known"}
        if any(preset.id != "toss_2" for preset in presets):
            basis["market_valuation_snapshots"] = "valuation-known"
        return SessionInputs(day, cutoff, {}, basis)

    monkeypatch.setattr(service, "load_inputs", inputs)
    write = AsyncMock(side_effect=lambda *args, **kwargs: uuid4())
    monkeypatch.setattr(service, "persist", write)
    for selection, cutoff in (("toss_2", CUTOFF), ("all", "2026-12-01T08:35:00+09:00")):
        result = await client.post(
            PRESETS_PATH,
            json={
                "run": True,
                "date": DAY.isoformat(),
                "cutoff": cutoff,
                "preset": selection,
            },
            headers=TOKEN,
        )
        receipt = next(
            row for row in result.json()["runs"] if row["producer"] == "toss_2"
        )
        stored = (await client.get(receipt["poll_url"], headers=TOKEN)).json()
        assert stored["input_basis"] == {"kr_symbol_universe": "universe-known"}
    published = [
        call.args[1].basis
        for call in write.await_args_list
        if call.args[2].preset.id == "toss_2"
    ]
    assert published == [{"kr_symbol_universe": "universe-known"}] * 2
