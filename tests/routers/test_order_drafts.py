"""hk 8543 — order draft read routes: gates before DB, READ ONLY, grouping."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings, settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import order_drafts
from app.services.order_drafts import service, store
from app.services.order_drafts.vocabulary import OrderDraftRefused

pytestmark = pytest.mark.unit

BASE = "/trading/api/order-drafts"
EMAIL = "robin@example.com"
HEADERS = {"X-Order-Approval-Token": "board-secret", "X-Operator-Email": EMAIL}
#: Wednesday 2026-12-09 10:00 KST, inside the KRX regular session.
NOW = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "ORDER_DRAFTS_ENABLED", True)
    monkeypatch.setattr(settings, "ORDER_APPROVAL_BOARD_TOKEN", "board-secret")
    monkeypatch.setattr(settings, "ORDER_APPROVAL_OPERATOR_EMAILS", EMAIL)


class _Rows:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _Rows:
        return self

    def first(self) -> Any:
        if self._rows:
            return self._rows[0]
        return None

    def scalar_one_or_none(self) -> Any:
        row = self.first()
        return None if row is None else row["version"]

    def all(self) -> list[dict[str, Any]]:
        return self._rows


class _Savepoint:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc) -> bool:
        return False


class FakeDb:
    """Answers each stored-data read by the table its SQL names."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.params: list[tuple[str, dict[str, Any]]] = []
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.failing: set[str] = set()
        self.commits = 0

    def begin(self) -> _Savepoint:
        return _Savepoint()

    def begin_nested(self) -> _Savepoint:
        return _Savepoint()

    async def execute(self, statement: Any, params: Any = None) -> _Rows:
        sql = str(statement)
        self.statements.append(sql)
        if params is None:
            return _Rows([])
        self.params.append((sql, dict(params)))
        for marker in self.failing:
            if marker in sql:
                raise RuntimeError("read failed")
        for marker, rows in self.rows.items():
            if marker in sql:
                return _Rows(rows)
        return _Rows([])

    async def commit(self) -> None:
        self.commits += 1


class _World:
    def __init__(self) -> None:
        self.db = FakeDb()
        self.opened: list[str] = []
        self.list_calls: list[dict[str, Any]] = []
        self.get_calls: list[str] = []

    def app(self, *, full_app: bool) -> FastAPI:
        if full_app:
            from app.main import create_app

            app = create_app()
        else:
            app = FastAPI()
            app.include_router(order_drafts.router)
            app.add_middleware(AuthMiddleware)

        async def session():
            self.opened.append("db")
            yield self.db

        app.dependency_overrides[get_db] = session
        return app

    async def call(self, method: str, path: str, *, full_app: bool = False, **kwargs):
        cookies = kwargs.pop("cookies", None)
        async with AsyncClient(
            transport=ASGITransport(app=self.app(full_app=full_app)),
            base_url="https://test",
            cookies=cookies,
        ) as client:
            return await client.request(method, BASE + path, **kwargs)


def _draft(**overrides) -> store.StoredVersion:
    base = {
        "draft_key": "draft-0001",
        "version": 1,
        "kind": "buy",
        "account_mode": "kis_live",
        "market": "kr",
        "symbol": "005930",
        "session": "krx_regular",
        "side": "buy",
        "trigger": None,
        "limit_price": "70000",
        "quantity": "10",
        "max_notional": None,
        "currency": "KRW",
        "target_price": None,
        "stop_price": None,
        "reduce_basis": None,
        "quote_price": None,
        "quote_observed_at": None,
        "valid_until": "2026-12-14T09:00:00+00:00",
        "group_key": "samsung-1",
        "source": "dots",
        "source_ref": None,
        "note": None,
        "created_by": "dots",
        "created_at": "2026-12-07T09:00:00+00:00",
        "open": True,
        "events": (),
    }
    return store.StoredVersion(**{**base, **overrides})


@pytest.mark.parametrize(
    ("setting", "headers", "status"),
    [
        (("ORDER_DRAFTS_ENABLED", False), HEADERS, 404),
        (("ORDER_APPROVAL_BOARD_TOKEN", ""), HEADERS, 403),
        (("ORDER_APPROVAL_OPERATOR_EMAILS", " , "), HEADERS, 403),
        (("STRATEGY_APPROVAL_TOKEN", "board-secret"), HEADERS, 403),
        (None, {"X-Operator-Email": EMAIL}, 401),
        (None, {**HEADERS, "X-Order-Approval-Token": "wrong"}, 401),
        (None, {"X-Order-Approval-Token": "board-secret"}, 403),
        (None, {**HEADERS, "X-Operator-Email": "intruder@example.com"}, 403),
        (
            None,
            [
                ("X-Order-Approval-Token", "board-secret"),
                ("X-Operator-Email", EMAIL),
                ("X-Operator-Email", EMAIL),
            ],
            403,
        ),
    ],
)
@pytest.mark.parametrize(
    ("method", "path"), [("GET", ""), ("GET", "/draft-0001"), ("POST", "")]
)
@pytest.mark.asyncio
async def test_draft_gates_refuse_before_db(
    configured, monkeypatch, method, path, setting, headers, status
):
    if setting is not None:
        monkeypatch.setattr(settings, *setting)
    world = _World()

    response = await world.call(method, path, headers=headers)

    assert response.status_code == status
    assert world.opened == []
    assert world.db.statements == []


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.asyncio
async def test_session_cookie_does_not_substitute(configured, method):
    world = _World()
    response = await world.call(
        method, "", headers={"X-Operator-Email": EMAIL}, cookies={"session": "any"}
    )
    assert response.status_code == 401 and world.opened == []


@pytest.mark.parametrize("value", ["TRUE", "1", "yes", "on", " true"])
def test_drafts_gate_opens_only_on_exact_true(value):
    assert Settings._exact_true_ingest_gate(value) is False
    field = Settings.model_fields["ORDER_DRAFTS_ENABLED"]
    assert field.default is False
    validators = Settings.__pydantic_decorators__.field_validators
    covered = validators["_exact_true_ingest_gate"].info.fields
    assert "ORDER_DRAFTS_ENABLED" in covered


@pytest.mark.asyncio
async def test_list_is_read_only_and_groups_by_group_key(configured, monkeypatch):
    world = _World()

    async def list_drafts(db, **kwargs):
        world.list_calls.append(kwargs)
        return [
            store.DraftGroup(
                group_key="samsung-1",
                drafts=(_draft(), _draft(draft_key="draft-0002", kind="add_on")),
            )
        ]

    monkeypatch.setattr(order_drafts.service, "list_drafts", list_drafts)

    response = await world.call(
        "GET",
        "?open=true&market=kr&account_mode=kis_live&group_key=samsung-1",
        headers=HEADERS,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert [group["group_key"] for group in body["groups"]] == ["samsung-1"]
    assert [d["draft_key"] for d in body["groups"][0]["drafts"]] == [
        "draft-0001",
        "draft-0002",
    ]
    assert body["groups"][0]["drafts"][0]["limit_price"] == "70000"
    moments = [call.pop("now") for call in world.list_calls]
    assert moments[0] == moments[1]
    assert world.list_calls == [
        {
            "open_only": True,
            "market": "kr",
            "account_mode": "kis_live",
            "group_key": "samsung-1",
        },
        # The cash view covers every open draft, whatever the list filters.
        {"open_only": True},
    ]
    assert response.headers["Cache-Control"] == "no-store"
    assert world.db.statements[0] == (
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    )
    assert world.db.statements[1].startswith("SET LOCAL statement_timeout")
    assert world.db.commits == 0


@pytest.mark.asyncio
async def test_list_defaults_to_open_only(configured, monkeypatch):
    world = _World()

    async def list_drafts(db, **kwargs):
        world.list_calls.append(kwargs)
        return []

    monkeypatch.setattr(order_drafts.service, "list_drafts", list_drafts)

    response = await world.call("GET", "", headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == {"success": True, "groups": [], "cash": []}
    world.list_calls[0].pop("now")
    assert world.list_calls[0] == {
        "open_only": True,
        "market": None,
        "account_mode": None,
        "group_key": None,
    }


@pytest.mark.asyncio
async def test_a_refused_filter_is_409(configured, monkeypatch):
    world = _World()

    async def list_drafts(db, **kwargs):
        raise OrderDraftRefused("invalid_market", field="market")

    monkeypatch.setattr(order_drafts.service, "list_drafts", list_drafts)

    response = await world.call("GET", "?market=jp", headers=HEADERS)

    assert response.status_code == 409
    assert response.json()["detail"] == {"error": "invalid_market", "field": "market"}


@pytest.mark.asyncio
async def test_get_returns_every_version(configured, monkeypatch):
    world = _World()

    async def get_draft(db, draft_key):
        world.get_calls.append(draft_key)
        return [_draft(), _draft(version=2)]

    monkeypatch.setattr(order_drafts.service, "get_draft", get_draft)

    response = await world.call("GET", "/draft-0001", headers=HEADERS)

    assert response.status_code == 200
    body = response.json()
    assert body["draft_key"] == "draft-0001"
    assert [version["version"] for version in body["versions"]] == [1, 2]
    assert world.get_calls == ["draft-0001"]


@pytest.mark.asyncio
async def test_get_of_a_missing_draft_is_404(configured, monkeypatch):
    world = _World()

    async def get_draft(db, draft_key):
        return None

    monkeypatch.setattr(order_drafts.service, "get_draft", get_draft)

    response = await world.call("GET", "/missing", headers=HEADERS)

    assert response.status_code == 404
    assert response.json()["detail"] == {"error": "draft_not_found"}


def test_draft_routes_are_registered_on_the_app():
    from app.main import create_app

    paths = {
        (route.path, method)
        for route in create_app().routes
        for method in getattr(route, "methods", ()) or ()
    }
    assert (BASE, "GET") in paths
    assert (BASE, "POST") in paths
    assert (BASE + "/{draft_key}", "GET") in paths


# --- status, cash and touch on the list (hk 8577) -------------------------


async def _list_one(
    monkeypatch, world: _World, *drafts: store.StoredVersion
) -> dict[str, Any]:
    group = store.DraftGroup(group_key="samsung-1", drafts=drafts)
    open_drafts = tuple(draft for draft in drafts if draft.open)

    async def list_drafts(db, **kwargs):
        if "market" not in kwargs:
            return [store.DraftGroup("samsung-1", open_drafts)] if open_drafts else []
        return [group]

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(order_drafts.service, "list_drafts", list_drafts)
    monkeypatch.setattr(order_drafts, "datetime", _Clock)
    response = await world.call("GET", "", headers=HEADERS)
    assert response.status_code == 200
    return response.json()


def _stored_rows() -> dict[str, list[dict[str, Any]]]:
    minute = timedelta(minutes=1)
    return {
        # The newest closed bar; the touch read below matches first.
        "b.low) <=": [
            {
                "bar_start": NOW - 30 * minute,
                "low": Decimal("69900"),
                "high": Decimal("70100"),
            }
        ],
        "public.kr_candles_1m": [
            {
                "bar_start": NOW - 2 * minute,
                "close": Decimal("69950"),
                "venue": "KRX",
                "received_at": NOW - minute,
            }
        ],
        "review.account_value_snapshots": [
            {
                "account": "kis:kis_live:" + "a" * 64,
                "observed_at": NOW - timedelta(hours=2),
                "cash": {"KRW": "1000000"},
                "reasons": [],
            }
        ],
    }


@pytest.mark.asyncio
async def test_list_carries_status_cash_and_touch(configured, monkeypatch):
    world = _World()
    world.db.rows = _stored_rows()

    body = await _list_one(
        monkeypatch,
        world,
        _draft(created_at=(NOW - timedelta(hours=1)).isoformat()),
    )

    draft = body["groups"][0]["drafts"][0]
    assert {
        key: draft[key]
        for key in (
            "status",
            "status_reason",
            "price",
            "price_observed_at",
            "price_source",
            "distance_bp",
            "touched_not_bought",
            "touched_at",
            "touched_reason",
        )
    } == {
        "status": "today_possible",
        "status_reason": "price_within_limit",
        "price": "69950",
        "price_observed_at": (NOW - timedelta(minutes=1)).isoformat(),
        "price_source": "public.kr_candles_1m:KRX",
        "distance_bp": None,
        "touched_not_bought": True,
        "touched_at": (NOW - timedelta(minutes=30)).isoformat(),
        "touched_reason": None,
    }
    assert body["cash"] == [
        {
            "account_mode": "kis_live",
            "currency": "KRW",
            "cash": "1000000",
            "cash_reason": None,
            "cash_observed_at": (NOW - timedelta(hours=2)).isoformat(),
            "open_buy_notional": "700000",
            "open_buy_notional_reason": None,
            "cash_after_all": "300000",
        }
    ]
    # Stored reads only, inside the READ ONLY transaction, never committed.
    assert world.db.statements[0].endswith("READ ONLY")
    assert world.db.commits == 0
    assert not any(
        word in sql.upper()
        for sql, _ in world.db.params
        for word in ("INSERT ", "UPDATE ", "DELETE ")
    )
    touch = [params for sql, params in world.db.params if "b.low) <=" in sql]
    assert touch == [
        {
            "symbol": "005930",
            "segment": "KRX_REGULAR",
            "start": NOW - timedelta(hours=1),
            "last": NOW - timedelta(minutes=1),
            "level": Decimal("70000"),
        }
    ]


@pytest.mark.asyncio
async def test_a_chosen_version_is_not_touched_not_bought(configured, monkeypatch):
    world = _World()
    world.db.rows = _stored_rows()
    chosen = store.StoredEvent("chosen", "operator:robin", None, NOW.isoformat())

    body = await _list_one(
        monkeypatch,
        world,
        _draft(created_at=(NOW - timedelta(hours=1)).isoformat(), events=(chosen,)),
    )

    draft = body["groups"][0]["drafts"][0]
    assert (draft["touched_not_bought"], draft["touched_at"]) == (False, None)
    assert draft["touched_reason"] is None


@pytest.mark.asyncio
async def test_a_closed_version_has_no_status_but_keeps_its_touch(
    configured, monkeypatch
):
    world = _World()
    world.db.rows = _stored_rows()
    skipped = store.StoredEvent(
        "skipped",
        "operator:robin",
        "too far",
        (NOW - timedelta(minutes=10)).isoformat(),
    )

    body = await _list_one(
        monkeypatch,
        world,
        _draft(
            created_at=(NOW - timedelta(hours=1)).isoformat(),
            open=False,
            events=(skipped,),
        ),
    )

    draft = body["groups"][0]["drafts"][0]
    assert draft["status"] is None and draft["status_reason"] is None
    assert draft["touched_not_bought"] is True
    assert body["cash"] == []
    [touch] = [params for sql, params in world.db.params if "b.low) <=" in sql]
    # The lifetime ends at the skip.
    assert touch["last"] == NOW - timedelta(minutes=11)


@pytest.mark.asyncio
async def test_a_failed_read_is_unknown_never_false_or_zero(configured, monkeypatch):
    world = _World()
    world.db.failing = {"public.kr_candles_1m", "review.account_value_snapshots"}

    body = await _list_one(
        monkeypatch,
        world,
        _draft(created_at=(NOW - timedelta(hours=1)).isoformat()),
    )

    draft = body["groups"][0]["drafts"][0]
    assert (draft["status"], draft["status_reason"]) == ("data_missing", "no_price")
    assert (draft["touched_not_bought"], draft["touched_at"]) == (None, None)
    assert draft["touched_reason"] == "coverage_gap"
    [cash] = body["cash"]
    assert (cash["cash"], cash["cash_reason"]) == (None, "cash_unknown")


# --- touched_not_bought needs proof (hk 8579) ------------------------------

#: The coverage read: every stored minute, whatever its price.
COVERAGE = "SELECT DISTINCT b.time"
#: 09:00-09:59 KST, every closed minute of the draft's lifetime so far.
HOUR = tuple(NOW - timedelta(minutes=left) for left in range(60, 0, -1))


@pytest.mark.parametrize(
    ("stored", "overrides", "touched", "reason"),
    [
        pytest.param(HOUR, {}, False, None, id="proven"),
        pytest.param((), {}, None, "no_stored_bars", id="no-bars"),
        pytest.param(HOUR[:30] + HOUR[31:], {}, None, "coverage_gap", id="gap-inside"),
        pytest.param(HOUR[:-1], {}, None, "coverage_gap", id="gap-before-now"),
        pytest.param(
            (), {"session": "nxt_after"}, None, "session_not_started", id="before-open"
        ),
        pytest.param(HOUR, {"limit_price": None}, False, None, id="no-limit-proven"),
        pytest.param(
            (), {"limit_price": None}, None, "no_stored_bars", id="no-limit-no-bars"
        ),
    ],
)
@pytest.mark.asyncio
async def test_an_untouched_draft_is_false_only_when_the_minutes_prove_it(
    configured, monkeypatch, stored, overrides, touched, reason
):
    world = _World()
    world.db.rows = {COVERAGE: [{"bar_start": start} for start in stored]}

    body = await _list_one(
        monkeypatch,
        world,
        _draft(created_at=(NOW - timedelta(hours=1)).isoformat(), **overrides),
    )

    draft = body["groups"][0]["drafts"][0]
    assert (
        draft["touched_not_bought"],
        draft["touched_at"],
        draft["touched_reason"],
    ) == (touched, None, reason)


@pytest.mark.asyncio
async def test_the_coverage_read_has_no_price_condition(configured, monkeypatch):
    world = _World()

    await _list_one(
        monkeypatch,
        world,
        _draft(created_at=(NOW - timedelta(hours=1)).isoformat()),
    )

    [(sql, params)] = [
        (sql, params) for sql, params in world.db.params if COVERAGE in sql
    ]
    assert "b.session_segment = :segment" in sql and "b.venue = 'KRX'" in sql
    assert "NOT ILIKE '%backfill%'" in sql and "NOT ILIKE 'promote-%'" in sql
    assert ":level" not in sql and "b.volume" not in sql
    assert params == {
        "symbol": "005930",
        "segment": "KRX_REGULAR",
        "start": NOW - timedelta(hours=1),
        "last": NOW - timedelta(minutes=1),
    }


@pytest.mark.asyncio
async def test_a_failed_coverage_read_is_unknown(configured, monkeypatch):
    world = _World()
    world.db.failing = {COVERAGE}

    body = await _list_one(
        monkeypatch,
        world,
        _draft(created_at=(NOW - timedelta(hours=1)).isoformat()),
    )

    draft = body["groups"][0]["drafts"][0]
    assert (draft["touched_not_bought"], draft["touched_reason"]) == (
        None,
        "coverage_gap",
    )


def _ticket(**overrides: Any) -> dict[str, Any]:
    return {
        "draft_key": "op:chart-0001",
        "kind": "reduce",
        "market": "kr",
        "account_mode": "kis_live",
        "session": "krx_regular",
        "symbol": "005930",
        "limit_price": "70000",
        "stop_price": "68500",
        "quantity": 2,
        "valid_until": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        **overrides,
    }


class _EventRow(dict):
    @property
    def version(self) -> int:
        return self["version"]


class DraftWriteDb(FakeDb):
    """Model just the draft rows while recording the real service's SQL."""

    def __init__(self) -> None:
        super().__init__()
        self.drafts: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []

    async def execute(self, statement: Any, params: Any = None) -> _Rows:
        await super().execute(statement, params)
        sql = str(statement).strip()
        if sql.startswith("INSERT INTO review.order_drafts "):
            row = {**params, "created_at": NOW}
            for field in ("limit_price", "target_price", "stop_price", "quantity"):
                if row[field] is not None:
                    scale = 18 if field == "quantity" else 12
                    row[field] = row[field].quantize(Decimal(1).scaleb(-scale))
            self.drafts.append(row)
        if sql.startswith("INSERT INTO review.order_draft_events "):
            self.events.append(_EventRow(**params, created_at=NOW))
        if sql.startswith("SELECT * FROM review.order_drafts"):
            rows = [r for r in self.drafts if r["draft_key"] == params["draft_key"]]
            if "version" in params:
                rows = [r for r in rows if r["version"] == params["version"]]
            return _Rows(list(reversed(rows)))
        if sql.startswith("SELECT max(version)"):
            return _Rows(self.drafts[-1:])
        if sql.startswith("SELECT draft_key, version, kind, actor, reason, created_at"):
            return _Rows(
                [e for e in self.events if e["draft_key"] == params["draft_key"]]
            )
        return _Rows([])


@pytest.mark.asyncio
async def test_post_saves_replays_and_supersedes_without_order_writes(configured):
    world = _World()
    db = DraftWriteDb()
    world.db = db
    ticket = _ticket()
    first = await world.call("POST", "", full_app=True, headers=HEADERS, json=ticket)
    assert first.status_code == 200
    body = first.json()
    assert body["success"] is True and body["replayed"] is False
    for field, expected in {
        "source": "operator",
        "created_by": f"board:{EMAIL}",
        "side": "sell",
        "currency": "KRW",
        "reduce_basis": "operator_ticket",
        "version": 1,
        "open": True,
    }.items():
        assert body["draft"][field] == expected
    assert Decimal(body["draft"]["stop_price"]) == Decimal("68500")
    assert first.headers["Cache-Control"] == "no-store"

    for replay_body in (ticket, {**ticket, "limit_price": "70000.00"}):
        repeat = await world.call("POST", "", headers=HEADERS, json=replay_body)
        assert repeat.status_code == 200
        assert repeat.json() == {**body, "replayed": True}
        assert len(db.drafts) == 1 and db.events == []

    changed = await world.call(
        "POST",
        "",
        headers=HEADERS,
        json={**ticket, "limit_price": "70100", "expected_version": 1},
    )
    assert changed.status_code == 200
    assert changed.json()["replayed"] is False
    assert changed.json()["draft"]["version"] == 2
    assert [row["version"] for row in db.drafts] == [1, 2]
    assert [(event["version"], event["kind"]) for event in db.events] == [
        (1, "superseded")
    ]
    assert [
        sql.strip().split()[2]
        for sql in db.statements
        if sql.strip().startswith(("INSERT ", "UPDATE ", "DELETE "))
    ] == ["review.order_drafts", "review.order_drafts", "review.order_draft_events"]


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"expected_version": -1}, "invalid_expected_version"),
        ({"expected_version": True}, "invalid_expected_version"),
        ({"expected_version": 1.0}, "invalid_expected_version"),
        ({"expected_version": "1"}, "invalid_expected_version"),
        ({"expected_version": None}, "invalid_expected_version"),
        ({"market": "us"}, "market_not_supported"),
        ({"account_mode": "upbit_live"}, "account_not_supported"),
        ({"limit_price": "70001"}, "invalid_number"),
        ({"limit_price": 70000}, "invalid_number"),
        ({"limit_price": "70000.000000000001"}, "invalid_number"),
        ({"quantity": 1.5}, "invalid_number"),
        ({"quantity": True}, "invalid_number"),
        ({"quantity": 0}, "non_positive_size"),
        ({"valid_until": NOW.isoformat()}, "valid_until_past"),
        ({"valid_until": "2040-01-01T09:00:00"}, "invalid_valid_until"),
        ({"session": "nxt_after"}, "session_market_mismatch"),
        ({"draft_key": "op:too"}, "invalid_draft_key"),
        ({"symbol": "AAPL"}, "invalid_symbol"),
        ({"note": "nul\x00"}, "invalid_note"),
        ({"source": "operator"}, "extra_forbidden"),
        ({"unknown": "value"}, "extra_forbidden"),
    ],
)
@pytest.mark.asyncio
async def test_post_invalid_tickets_are_refused_before_any_sql(
    configured, overrides, code
):
    world = _World()
    response = await world.call("POST", "", headers=HEADERS, json=_ticket(**overrides))
    assert response.status_code == 422
    assert response.json()["detail"]["error"] == code
    assert world.db.statements == []
    if "expected_version" in overrides:
        assert response.json()["detail"]["field"] == "expected_version"


@pytest.mark.asyncio
async def test_post_checks_versions_after_replay_and_rejects_late_retries(configured):
    world = _World()
    world.db = db = DraftWriteDb()
    ticket = _ticket()

    async def post(**changes):
        return await world.call("POST", "", headers=HEADERS, json={**ticket, **changes})

    missing = await post(expected_version=1)
    assert missing.status_code == 409
    assert missing.json()["detail"]["error"] == "draft_not_found"
    assert db.drafts == db.events == []
    first = await post(expected_version=0)
    assert first.json()["draft"]["version"] == 1
    assert "expected_version" not in first.json()["draft"]
    changed = await post(expected_version=1, quantity=3)
    assert changed.json()["draft"]["version"] == 2
    for expected in (0, 1, 2, 3):
        replay = await post(expected_version=expected, quantity=3)
        assert replay.status_code == 200
        assert replay.json() == {**changed.json(), "replayed": True}
    for expected in (0, 1, 3):
        late = await post(expected_version=expected)
        assert late.status_code == 409
        assert late.json()["detail"]["error"] == "draft_version_changed"
    assert len(db.drafts) == 2
    assert [(e["version"], e["kind"]) for e in db.events] == [(1, "superseded")]


@pytest.mark.asyncio
async def test_post_can_take_over_a_legacy_operator_key(configured):
    world = _World()
    world.db = db = DraftWriteDb()
    ticket = _ticket()
    # Model an op: key written by dots before the prefix was reserved.
    seed = await world.call("POST", "", headers=HEADERS, json=ticket)
    assert seed.status_code == 200
    db.drafts[0].update(source="dots", created_by="dots")

    response = await world.call(
        "POST", "", headers=HEADERS, json={**ticket, "expected_version": 1}
    )
    assert response.status_code == 200
    assert [(row["version"], row["source"]) for row in db.drafts] == [
        (1, "dots"),
        (2, "operator"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("close", ["withdraw", "skip", "expire"])
async def test_post_cannot_reopen_a_closed_ticket(configured, close):
    world = _World()
    world.db = db = DraftWriteDb()
    ticket = _ticket()
    first = await world.call("POST", "", headers=HEADERS, json=ticket)
    assert first.status_code == 200
    key = ticket["draft_key"]
    if close == "withdraw":
        await service.withdraw_draft(db, key, actor="dots")
    elif close == "skip":
        await service.skip_draft(db, key, version=1, actor="dots", reason="later")
    else:
        db.drafts[0]["valid_until"] = datetime.now(UTC) - timedelta(seconds=1)
    before = (list(db.drafts), list(db.events))
    for expected, error in [(0, "draft_version_changed"), (1, "draft_not_open")]:
        response = await world.call(
            "POST", "", headers=HEADERS, json={**ticket, "expected_version": expected}
        )
        assert response.status_code == 409
        assert response.json()["detail"]["error"] == error
        assert (db.drafts, db.events) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
async def test_post_expires_while_waiting_for_the_key(
    configured, monkeypatch, existing
):
    world = _World()
    world.db = db = DraftWriteDb()
    ticket = _ticket(valid_until=(NOW + timedelta(seconds=1)).isoformat())

    class Clock(datetime):
        current = NOW

        @classmethod
        def now(cls, tz):
            return cls.current

    monkeypatch.setattr(order_drafts, "datetime", Clock)
    if existing:
        first = await world.call("POST", "", headers=HEADERS, json=ticket)
        assert first.status_code == 200
    before = (list(db.drafts), list(db.events))
    lock = service.lock_draft_key

    async def wait_for_key(db, key):
        await lock(db, key)
        Clock.current += timedelta(seconds=1)

    monkeypatch.setattr(service, "lock_draft_key", wait_for_key)
    response = await world.call("POST", "", headers=HEADERS, json=ticket)
    assert response.status_code == 422
    assert response.json()["detail"] == {
        "error": "valid_until_past",
        "field": "valid_until",
    }
    assert (db.drafts, db.events) == before
