"""hk 8002 — the level-plans v2 contract file, its examples and the live route."""

from __future__ import annotations

from pathlib import Path

import jsonschema
import pytest
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from referencing import Registry, Resource

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers.level_plans import router
from app.schemas.level_plans_v2 import LevelPlanRowV2, LevelPlansResponseV2
from tests.services.level_plans import _fake_db as fake

pytestmark = pytest.mark.unit

CONTRACT = Path(__file__).resolve().parents[2] / "contracts/level-plans/v2"
URI = "urn:level-plans:v2"
PATH = "/trading/api/level-plans/v2"
HEADER = "X-Level-Plans-Token"
TOKEN = "level-plan-secret"


def _spec() -> dict:
    return yaml.safe_load((CONTRACT / "openapi.yaml").read_text())


def _validator(schema_name: str) -> jsonschema.Draft202012Validator:
    spec = _spec()
    registry = Registry().with_resource(
        URI,
        Resource.from_contents(
            {"$schema": "https://json-schema.org/draft/2020-12/schema", **spec}
        ),
    )
    return jsonschema.Draft202012Validator(
        {"$ref": f"{URI}#/components/schemas/{schema_name}"},
        registry=registry,
        format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER,
    )


def _example(name: str) -> dict:
    return yaml.safe_load((CONTRACT / "examples" / f"{name}.yaml").read_text())


@pytest.mark.parametrize(
    "name",
    [
        "active_kr",
        "long_horizon_reduce",
        "reduce_short_kr",
        "long_horizon_hold",
        "hold_weak_basis_kr",
    ],
)
def test_the_examples_validate_against_the_contract(name: str) -> None:
    body = _example(name)
    _validator("LevelPlansResponseV2").validate(body)
    # The server model accepts the same document, so file and code agree.
    LevelPlansResponseV2(**body)


def test_the_missing_batch_answer_is_in_the_contract() -> None:
    _validator("LevelPlansMissing").validate(
        {"success": False, "error": "no_batch", "market": "kr"}
    )


def test_a_row_outside_the_vocabulary_is_rejected() -> None:
    body = _example("active_kr")
    body["plans"][0]["session"] = "after_hours"
    with pytest.raises(jsonschema.ValidationError):
        _validator("LevelPlansResponseV2").validate(body)
    body = _example("active_kr")
    body["plans"][0]["surprise"] = 1
    with pytest.raises(jsonschema.ValidationError):
        _validator("LevelPlansResponseV2").validate(body)


def test_the_contract_carries_the_join_keys_and_the_code_model_matches() -> None:
    schemas = _spec()["components"]["schemas"]
    row = schemas["LevelPlanRowV2"]
    assert {"plan_id", "batch_id", "plan_version"} <= set(row["required"])
    assert "scoring_run_id" in row["properties"]
    assert set(row["properties"]) == set(LevelPlanRowV2.model_fields)
    response = schemas["LevelPlansResponseV2"]
    assert set(response["properties"]) == set(LevelPlansResponseV2.model_fields)
    assert {"batch_id"} <= set(response["required"])
    # required in the file == fields without a default in the model
    for name, model in (
        ("LevelPlanRowV2", LevelPlanRowV2),
        ("LevelPlansResponseV2", LevelPlansResponseV2),
    ):
        required = {n for n, f in model.model_fields.items() if f.is_required()}
        # ``success`` and ``schema_version`` have constant defaults the file requires.
        assert required <= set(schemas[name]["required"]), name
        assert set(schemas[name]["required"]) - required <= {
            "success",
            "schema_version",
            "params",
            "warnings",
        }, name
    for name in ("OrderPrice", "Trigger", "LongHorizon"):
        assert schemas[name]["additionalProperties"] is False


def test_the_v1_path_is_not_redefined_by_the_v2_contract() -> None:
    assert list(_spec()["paths"]) == [PATH]


# --- the route --------------------------------------------------------------


@pytest.fixture(autouse=True)
def armed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LEVEL_PLANS_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "LEVEL_PLANS_TOKEN", TOKEN, raising=False)
    monkeypatch.setattr(settings, "LEVEL_PLANS_TOKEN_HEADER", HEADER, raising=False)


async def _get(db, *, headers: dict[str, str], params: dict | None = None):
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(AuthMiddleware)
    app.dependency_overrides[get_db] = lambda: db
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        return await client.get(
            PATH, headers=headers, params=params or {"market": "kr"}
        )


def _stored_row():
    from decimal import Decimal

    return fake.row(
        **{
            **fake.V2_NULLS,
            "scoring_run_id": fake.RUN_ID,
            "session": "krx_regular",
            "venue": "KRX",
            "account_type": "mock",
            "side": "buy",
            "rule_version": "level-plan-v2-rule-1",
            "horizon": "short",
            "trigger_kind": "ask_at_or_below",
            "trigger_params": {
                "quote_field": "best_ask",
                "comparison": "lte",
                "price": "10000",
                "session": "krx_regular",
                "venue": "KRX",
                "max_quote_age_seconds": "5",
            },
            "price_method": "limit_at_plan",
            "price_lower": Decimal("10000.000000000000"),
            "price_upper": Decimal("10200.000000000000"),
        }
    )


@pytest.mark.asyncio
async def test_the_route_answers_in_the_contract_shape() -> None:
    db = fake.FakeDb([_stored_row(), fake.watch_row(**fake.V2_NULLS)])
    reply = await _get(db, headers={HEADER: TOKEN})
    assert reply.status_code == 200
    body = reply.json()
    _validator("LevelPlansResponseV2").validate(body)
    sources = [plan["v2_source"] for plan in body["plans"]]
    assert sources == ["stored", "derived"]
    assert body["batch_id"] == 4101
    assert body["scoring_run_id"] == fake.RUN_ID


@pytest.mark.asyncio
async def test_the_v2_route_has_the_same_gate_and_token_as_v1(monkeypatch) -> None:
    class _Untouched:
        executed = 0

        async def execute(self, *args, **kwargs):  # pragma: no cover
            self.executed += 1
            raise AssertionError("gate must answer before the database")

    db = _Untouched()
    monkeypatch.setattr(settings, "LEVEL_PLANS_ENABLED", False, raising=False)
    assert (await _get(db, headers={HEADER: TOKEN})).status_code == 404
    monkeypatch.setattr(settings, "LEVEL_PLANS_ENABLED", True, raising=False)
    assert (await _get(db, headers={})).status_code == 401
    assert (await _get(db, headers={HEADER: "nope"})).status_code == 401
    monkeypatch.setattr(settings, "LEVEL_PLANS_TOKEN", "", raising=False)
    assert (await _get(db, headers={HEADER: TOKEN})).status_code == 403
    assert db.executed == 0


@pytest.mark.asyncio
async def test_no_batch_is_reported_not_invented() -> None:
    class _Empty:
        async def execute(self, statement, params=None):
            return fake._Result(None)

    reply = await _get(_Empty(), headers={HEADER: TOKEN})
    assert reply.status_code == 200
    assert reply.json() == {"success": False, "error": "no_batch", "market": "kr"}
    _validator("LevelPlansMissing").validate(reply.json())
