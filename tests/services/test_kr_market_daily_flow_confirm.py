"""hk 8034: confirmed T-1 investor revisions and provisional intraday rows.

All Naver inputs are recorded fixtures; no network and no database are used.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.kr_market_daily import collector as daily_collector
from app.services.kr_market_daily import revisions as revision_rules
from app.services.kr_market_daily.client import (
    InvestorFetchError,
    NaverMarketDailyClient,
    parse_investor_intraday_rows,
    parse_investor_rows,
)
from app.services.kr_market_daily.collector import (
    collect_investor_confirmation,
    collect_investor_intraday,
)
from app.services.kr_market_daily.reader import read_market_daily_context
from app.services.kr_market_daily.revisions import (
    CONFIRMED,
    TENTATIVE,
    KnownValue,
    basis_for,
    plan_revisions,
)
from app.services.kr_market_daily.store import (
    append_investor_revisions,
    insert_investor_intraday,
)

pytestmark = pytest.mark.unit
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kr_market_daily"
T = date(2026, 12, 1)
CHANGED = {"1000", "5000", "7100", "8000", "9000", "9001"}
KST_TZ = revision_rules.KST


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def tentative_rows() -> list[dict[str, Any]]:
    return parse_investor_rows(fixture("daily_tentative_krx_kospi.json"), T)


def confirmed_rows() -> list[dict[str, Any]]:
    return parse_investor_rows(fixture("daily_confirmed_krx_kospi.json"), T)


def known_from(rows: list[dict[str, Any]], *, seq: int = 0, confirmed: bool = False):
    return {
        row["investor_code"]: KnownValue(
            {k: row[k] for k in revision_rules.VALUE_FIELDS}, seq, confirmed
        )
        for row in rows
    }


# --- parsing -----------------------------------------------------------------


def test_intraday_fixture_parses_provider_time_as_kst_and_keeps_exact_decimals() -> (
    None
):
    rows = parse_investor_intraday_rows(fixture("trend_time_krx_kospi.json"))
    assert len(rows) == 4 * 12
    first = min(rows, key=lambda r: (r["provider_at"], r["investor_code"]))
    assert first["provider_time_raw"] == "124500"
    assert first["provider_at"] == datetime(2026, 12, 1, 12, 45, tzinfo=KST_TZ)
    assert first["provider_at"].utcoffset().total_seconds() == 9 * 3600
    assert first["trade_date"] == T
    by_code = {
        r["investor_code"]: r for r in rows if r["provider_time_raw"] == "124500"
    }
    assert by_code["1000"]["net_amount"] == Decimal("-571553000000")
    assert by_code["7000"]["net_amount"] == Decimal("0")  # a reported zero stays 0
    assert by_code["8000"]["investor_name"] == "개인"


def test_intraday_parser_does_not_depend_on_order_and_accepts_page_object() -> None:
    payload = fixture("trend_time_krx_kospi.json")
    reversed_rows = parse_investor_intraday_rows(list(reversed(payload)))
    page_rows = parse_investor_intraday_rows({"content": payload})
    key = lambda r: (r["provider_at"], r["investor_code"])  # noqa: E731
    assert sorted(reversed_rows, key=key) == sorted(page_rows, key=key)


def test_intraday_identical_repeat_is_dropped_but_conflicting_repeat_is_an_error() -> (
    None
):
    payload = fixture("trend_time_krx_kospi.json")
    assert len(parse_investor_intraday_rows(payload + [payload[0]])) == 48
    conflicting = copy.deepcopy(payload[0])
    conflicting["netAmounts"][0]["diffValue"] = "1"
    with pytest.raises(ValueError, match="different values"):
        parse_investor_intraday_rows(payload + [conflicting])


@pytest.mark.parametrize("raw_time", [None, "", "1245", "12450a", "246000", "126100"])
def test_intraday_parser_rejects_malformed_provider_time(raw_time: Any) -> None:
    row = copy.deepcopy(fixture("trend_time_krx_kospi.json")[0])
    row["time"] = raw_time
    with pytest.raises(ValueError, match="time"):
        parse_investor_intraday_rows([row])


def test_intraday_parser_rejects_repeated_group_and_wrong_shape() -> None:
    row = copy.deepcopy(fixture("trend_time_krx_kospi.json")[0])
    row["netAmounts"].append(copy.deepcopy(row["netAmounts"][0]))
    with pytest.raises(ValueError, match="repeats an investor group"):
        parse_investor_intraday_rows([row])
    with pytest.raises(ValueError, match="list or an object"):
        parse_investor_intraday_rows("nope")


def test_empty_intraday_series_is_an_empty_list_not_an_error() -> None:
    assert parse_investor_intraday_rows([]) == []


@pytest.mark.asyncio
async def test_intraday_fetch_uses_the_documented_unauthenticated_request() -> None:
    calls: list[tuple[str, dict[str, str]]] = []

    class Response:
        headers = {"content-type": "application/json"}

        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return fixture("trend_time_krx_kospi.json")

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def get(self, url: str, params: dict[str, str]) -> Response:
            calls.append((url, params))
            return Response()

    class Http:
        def AsyncClient(self, **kwargs: Any) -> Client:
            assert kwargs["follow_redirects"] is False
            assert "Authorization" not in kwargs["headers"]
            return Client()

    async def no_sleep(_: float) -> None:
        return None

    client = NaverMarketDailyClient(http=Http(), sleep=no_sleep)
    rows = await client.fetch_investor_intraday("NXT", "KOSDAQ")
    assert len(rows) == 48
    assert calls == [
        (
            "https://stock.naver.com/api/domestic/market/trend/time",
            {
                "tradeType": "NXT",
                "marketType": "KOSDAQ",
                "startIdx": "0",
                "pageSize": "100",
            },
        )
    ]
    with pytest.raises(InvestorFetchError, match="unsupported"):
        await client.fetch_investor_intraday("SOR", "KOSPI")


# --- basis and revision planning ---------------------------------------------


@pytest.mark.parametrize(
    ("trade_date", "received_kst", "expected"),
    [
        # 2026-12-01 (Tue) -> boundary 2026-12-02 10:00 KST
        (date(2026, 12, 1), datetime(2026, 12, 1, 18, 30, tzinfo=KST_TZ), TENTATIVE),
        (date(2026, 12, 1), datetime(2026, 12, 2, 9, 42, tzinfo=KST_TZ), TENTATIVE),
        (date(2026, 12, 1), datetime(2026, 12, 2, 9, 59, 59, tzinfo=KST_TZ), TENTATIVE),
        (date(2026, 12, 1), datetime(2026, 12, 2, 10, 0, tzinfo=KST_TZ), CONFIRMED),
        (date(2026, 12, 1), datetime(2026, 12, 2, 10, 5, tzinfo=KST_TZ), CONFIRMED),
        # Friday -> the boundary is Monday 10:00, not Saturday
        (date(2026, 11, 27), datetime(2026, 11, 28, 12, 0, tzinfo=KST_TZ), TENTATIVE),
        (date(2026, 11, 27), datetime(2026, 11, 30, 10, 5, tzinfo=KST_TZ), CONFIRMED),
    ],
)
def test_basis_is_confirmed_only_after_ten_of_the_next_session(
    trade_date: date, received_kst: datetime, expected: str
) -> None:
    assert basis_for(trade_date, received_kst.astimezone(UTC)) == expected


def test_basis_fails_closed_without_a_calendar_answer_or_a_timezone(
    monkeypatch,
) -> None:
    from app.services.market_events import session_calendar

    monkeypatch.setattr(session_calendar, "next_trading_session", lambda *_: None)
    late = datetime(2027, 1, 1, tzinfo=UTC)
    assert basis_for(T, late) == TENTATIVE
    with pytest.raises(ValueError, match="timezone"):
        basis_for(T, datetime(2026, 12, 2, 10, 5))


def test_tentative_recollect_appends_only_the_changed_groups_with_next_seq() -> None:
    planned = plan_revisions(
        known_from(tentative_rows()), confirmed_rows(), basis=TENTATIVE
    )
    assert {row["investor_code"] for row in planned} == CHANGED
    assert {row["revision_seq"] for row in planned} == {1}
    assert {row["basis"] for row in planned} == {TENTATIVE}
    by_code = {row["investor_code"]: row for row in planned}
    assert by_code["8000"]["net_amount"] == Decimal("-1392067000000")


def test_first_confirmed_recollect_records_every_group_even_when_equal() -> None:
    planned = plan_revisions(
        known_from(tentative_rows()), confirmed_rows(), basis=CONFIRMED
    )
    assert len(planned) == 12
    assert {row["basis"] for row in planned} == {CONFIRMED}
    equal = [row for row in planned if row["investor_code"] not in CHANGED]
    assert len(equal) == 6  # confirmation without a value change is still recorded


def test_confirmed_recollect_is_idempotent_and_appends_a_later_correction() -> None:
    after_first = known_from(confirmed_rows(), seq=1, confirmed=True)
    assert plan_revisions(after_first, confirmed_rows(), basis=CONFIRMED) == []
    corrected = copy.deepcopy(confirmed_rows())
    corrected[0]["net_amount"] += Decimal(1)
    planned = plan_revisions(after_first, corrected, basis=CONFIRMED)
    assert [(r["investor_code"], r["revision_seq"]) for r in planned] == [
        (corrected[0]["investor_code"], 2)
    ]


def test_a_confirmed_value_is_never_superseded_by_a_tentative_observation() -> None:
    known = known_from(confirmed_rows(), seq=1, confirmed=True)
    assert plan_revisions(known, tentative_rows(), basis=TENTATIVE) == []


def test_group_without_a_stored_value_gets_revision_one_and_bad_input_is_rejected() -> (
    None
):
    planned = plan_revisions({}, tentative_rows(), basis=TENTATIVE)
    assert len(planned) == 12 and {r["revision_seq"] for r in planned} == {1}
    with pytest.raises(ValueError, match="basis"):
        plan_revisions({}, tentative_rows(), basis="provisional")
    rows = tentative_rows()
    with pytest.raises(ValueError, match="repeats"):
        plan_revisions({}, rows + rows[:1], basis=TENTATIVE)


# --- store -------------------------------------------------------------------


class RecordingSession:
    """Answers the three reads of ``append_investor_revisions`` and records writes."""

    def __init__(self, base: list[Any], revisions: list[Any]) -> None:
        self.base = base
        self.revisions = revisions
        self.statements: list[str] = []
        self.params: list[Any] = []
        self.inserted: list[Any] = []
        self.flushed = 0

    async def execute(self, statement: Any, params: Any = None) -> Any:
        sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
        self.statements.append(sql)
        self.params.append(params)
        if "pg_advisory_xact_lock" in sql:
            return SimpleNamespace()
        if sql.lstrip().startswith("SELECT"):
            rows = (
                self.revisions
                if "kr_market_investor_net_revisions" in sql
                else self.base
            )
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))
        self.inserted.append(statement)
        return SimpleNamespace(rowcount=len(statement.compile().params) and 1)

    async def flush(self) -> None:
        self.flushed += 1


def base_rows_from(rows: list[dict[str, Any]], received: datetime) -> list[Any]:
    return [
        SimpleNamespace(market="KOSPI", trade_date=T, first_received_at=received, **r)
        for r in rows
    ]


@pytest.mark.asyncio
async def test_store_appends_revisions_under_an_advisory_lock_and_never_updates() -> (
    None
):
    received = datetime(2026, 12, 2, 1, 5, tzinfo=UTC)
    session = RecordingSession(
        base_rows_from(tentative_rows(), datetime(2026, 12, 1, 9, 30, tzinfo=UTC)), []
    )
    planned = await append_investor_revisions(
        session,
        market="KOSPI",
        trade_date=T,
        observed=[{**r, "source": "naver"} for r in confirmed_rows()],
        basis=TENTATIVE,
        first_received_at=received,
    )
    assert {row["investor_code"] for row in planned} == CHANGED
    assert "pg_advisory_xact_lock" in session.statements[0]
    assert session.params[0] == {"key": "kr_market_investor_revision:KOSPI:2026-12-01"}
    insert_sql = session.statements[-1]
    assert insert_sql.startswith("INSERT INTO kr_market_investor_net_revisions")
    assert "ON CONFLICT DO NOTHING" in insert_sql and "DO UPDATE" not in insert_sql
    assert all("UPDATE" not in s.split("(")[0] for s in session.statements)
    assert "kr_market_investor_net " not in insert_sql  # the base table is not written


@pytest.mark.asyncio
async def test_store_reads_existing_revisions_so_a_rerun_appends_nothing() -> None:
    received = datetime(2026, 12, 2, 1, 5, tzinfo=UTC)
    revisions = [
        SimpleNamespace(
            market="KOSPI",
            trade_date=T,
            revision_seq=1,
            basis=CONFIRMED,
            first_received_at=received,
            **row,
        )
        for row in confirmed_rows()
    ]
    session = RecordingSession(
        base_rows_from(tentative_rows(), datetime(2026, 12, 1, 9, 30, tzinfo=UTC)),
        revisions,
    )
    planned = await append_investor_revisions(
        session,
        market="KOSPI",
        trade_date=T,
        observed=[{**r, "source": "naver"} for r in confirmed_rows()],
        basis=CONFIRMED,
        first_received_at=received,
    )
    assert planned == []
    assert session.inserted == []


@pytest.mark.asyncio
async def test_intraday_insert_is_conflict_do_nothing_and_skips_empty_input() -> None:
    session = RecordingSession([], [])
    assert await insert_investor_intraday(session, []) == 0
    assert session.statements == []
    row = {
        **parse_investor_intraday_rows(fixture("trend_time_krx_kospi.json"))[0],
        "venue": "KRX",
        "market": "KOSPI",
        "source": "naver",
        "first_received_at": datetime(2026, 12, 1, 3, 46, tzinfo=UTC),
    }
    await insert_investor_intraday(session, [row])
    sql = session.statements[-1]
    assert sql.startswith("INSERT INTO kr_market_investor_intraday")
    assert "ON CONFLICT DO NOTHING" in sql and "DO UPDATE" not in sql


@pytest.mark.asyncio
async def test_intraday_insert_is_chunked_below_the_bind_parameter_limit() -> None:
    session = RecordingSession([], [])
    row = {
        **parse_investor_intraday_rows(fixture("trend_time_krx_kospi.json"))[0],
        "venue": "KRX",
        "market": "KOSPI",
        "source": "naver",
        "first_received_at": datetime(2026, 12, 1, 3, 46, tzinfo=UTC),
    }
    await insert_investor_intraday(session, [row] * 2500)
    assert len(session.inserted) == 3  # 1000 + 1000 + 500
    assert len(row) * 1000 < 32767


# --- collector ---------------------------------------------------------------


class FakeDaily:
    def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, date]] = []

    async def fetch_investors(self, market: str, bizdate: date) -> list[dict[str, Any]]:
        self.calls.append((market, bizdate))
        return self.rows[market]


def patch_append(monkeypatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake_append(session: Any, **kwargs: Any) -> list[dict[str, Any]]:
        calls.append(kwargs)
        return plan_revisions({}, kwargs["observed"], basis=kwargs["basis"])

    monkeypatch.setattr(daily_collector, "append_investor_revisions", fake_append)
    return calls


class Committable:
    commits = 0

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
async def test_confirmation_after_ten_marks_confirmed_and_recollects_previous_session(
    monkeypatch,
) -> None:
    calls = patch_append(monkeypatch)
    client = FakeDaily({"KOSPI": confirmed_rows(), "KOSDAQ": confirmed_rows()})
    session = Committable()
    result = await collect_investor_confirmation(
        today=date(2026, 12, 2),
        client=client,
        session=session,
        now=datetime(2026, 12, 2, 1, 5, tzinfo=UTC),  # 10:05 KST
    )
    assert client.calls == [("KOSPI", T), ("KOSDAQ", T)]
    assert result["status"] == "ok" and result["confirmed"] is True
    assert result["trade_date"] == "2026-12-01"
    assert {c["basis"] for c in calls} == {CONFIRMED}
    assert {c["trade_date"] for c in calls} == {T}
    assert session.commits == 1


@pytest.mark.asyncio
async def test_confirmation_before_the_boundary_is_tentative_and_not_confirmed(
    monkeypatch,
) -> None:
    patch_append(monkeypatch)
    client = FakeDaily({"KOSPI": confirmed_rows(), "KOSDAQ": confirmed_rows()})
    result = await collect_investor_confirmation(
        today=date(2026, 12, 2),
        client=client,
        session=Committable(),
        now=datetime(2026, 12, 2, 0, 42, tzinfo=UTC),  # 09:42 KST
    )
    assert result["confirmed"] is False
    assert {m["basis"] for m in result["markets"].values()} == {TENTATIVE}


@pytest.mark.asyncio
async def test_absent_daily_row_is_reported_not_treated_as_unchanged(
    monkeypatch,
) -> None:
    patch_append(monkeypatch)
    client = FakeDaily({"KOSPI": confirmed_rows(), "KOSDAQ": []})
    result = await collect_investor_confirmation(
        today=date(2026, 12, 2),
        client=client,
        session=Committable(),
        now=datetime(2026, 12, 2, 1, 5, tzinfo=UTC),
    )
    assert result["status"] == "daily_row_absent"
    assert result["confirmed"] is False
    assert result["markets"]["KOSDAQ"] == {"status": "daily_row_absent", "appended": []}


@pytest.mark.asyncio
async def test_confirmation_dry_run_reads_but_writes_nothing_and_holiday_is_a_noop(
    monkeypatch,
) -> None:
    calls = patch_append(monkeypatch)
    client = FakeDaily({"KOSPI": confirmed_rows(), "KOSDAQ": confirmed_rows()})
    result = await collect_investor_confirmation(
        today=date(2026, 12, 2),
        client=client,
        now=datetime(2026, 12, 2, 1, 5, tzinfo=UTC),
    )
    assert calls == [] and result["markets"]["KOSPI"]["appended"] is None
    saturday = await collect_investor_confirmation(
        today=date(2026, 12, 5), client=FakeDaily({}), session=Committable()
    )
    assert saturday["status"] == "not_a_session"
    explicit = await collect_investor_confirmation(
        today=date(2026, 12, 5),
        client=client,
        trade_date=T,
        now=datetime(2026, 12, 5, 1, 0, tzinfo=UTC),
    )
    assert explicit["trade_date"] == "2026-12-01" and explicit["confirmed"] is True


class FakeIntraday:
    def __init__(self, failing: set[tuple[str, str]] = frozenset()) -> None:
        self.failing = failing
        self.calls: list[tuple[str, str]] = []

    async def fetch_investor_intraday(
        self, venue: str, market: str
    ) -> list[dict[str, Any]]:
        self.calls.append((venue, market))
        if (venue, market) in self.failing:
            raise InvestorFetchError("intraday payload invalid: ValueError")
        return parse_investor_intraday_rows(fixture("trend_time_krx_kospi.json"))


@pytest.mark.asyncio
async def test_intraday_polls_all_four_series_and_stamps_each_receipt(
    monkeypatch,
) -> None:
    stored: list[list[dict[str, Any]]] = []

    async def fake_insert(session: Any, rows: list[dict[str, Any]]) -> int:
        stored.append(rows)
        return len(rows)

    monkeypatch.setattr(daily_collector, "insert_investor_intraday", fake_insert)
    client = FakeIntraday()
    session = Committable()
    received = datetime(2026, 12, 2, 1, 6, tzinfo=UTC)
    result = await collect_investor_intraday(
        today=date(2026, 12, 2), client=client, session=session, now=received
    )
    assert client.calls == [
        ("KRX", "KOSPI"),
        ("KRX", "KOSDAQ"),
        ("NXT", "KOSPI"),
        ("NXT", "KOSDAQ"),
    ]
    assert result["status"] == "ok" and result["errors"] == []
    assert set(result["series"]) == {
        "KRX_KOSPI",
        "KRX_KOSDAQ",
        "NXT_KOSPI",
        "NXT_KOSDAQ",
    }
    assert session.commits == 1
    assert {r["venue"] for rows in stored for r in rows} == {"KRX", "NXT"}
    assert all(r["first_received_at"] == received for rows in stored for r in rows)
    assert result["series"]["KRX_KOSPI"]["last_provider_at"] == datetime(
        2026, 12, 1, 15, 13, tzinfo=KST_TZ
    )


@pytest.mark.asyncio
async def test_intraday_failure_of_one_series_does_not_drop_the_others(
    monkeypatch,
) -> None:
    async def fake_insert(session: Any, rows: list[dict[str, Any]]) -> int:
        return len(rows)

    monkeypatch.setattr(daily_collector, "insert_investor_intraday", fake_insert)
    result = await collect_investor_intraday(
        today=date(2026, 12, 2),
        client=FakeIntraday({("NXT", "KOSPI")}),
        session=Committable(),
    )
    assert result["status"] == "partial"
    assert [e["series"] for e in result["errors"]] == ["NXT_KOSPI"]
    assert "NXT_KOSPI" not in result["series"] and len(result["series"]) == 3


@pytest.mark.asyncio
async def test_intraday_is_skipped_on_a_non_session_day_without_fetching() -> None:
    client = FakeIntraday()
    result = await collect_investor_intraday(today=date(2026, 12, 5), client=client)
    assert result["status"] == "not_a_session" and client.calls == []


# --- reader ------------------------------------------------------------------


class ReaderSession:
    def __init__(
        self,
        base: list[Any] = (),
        revisions: list[Any] = (),
        intraday: list[Any] = (),
    ) -> None:
        self.base, self.revisions, self.intraday = base, revisions, intraday

    async def execute(self, statement: Any) -> Any:
        sql = str(statement.compile())
        if "FROM kr_market_investor_net_revisions" in sql:
            rows = self.revisions
        elif "kr_market_investor_intraday" in sql:
            rows = self.intraday
        elif "FROM kr_market_investor_net" in sql:
            rows = self.base
        else:
            rows = []
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: list(rows), first=lambda: None)
        )


def revision_objects(rows, *, seq: int, basis: str, received: datetime):
    return [
        SimpleNamespace(
            market="KOSPI",
            trade_date=T,
            revision_seq=seq,
            basis=basis,
            first_received_at=received,
            **row,
        )
        for row in rows
    ]


@pytest.mark.asyncio
async def test_reader_prefers_the_confirmed_value_and_states_the_basis() -> None:
    base = base_rows_from(tentative_rows(), datetime(2026, 12, 1, 9, 30, tzinfo=UTC))
    confirmed = revision_objects(
        confirmed_rows(),
        seq=1,
        basis=CONFIRMED,
        received=datetime(2026, 12, 2, 1, 5, tzinfo=UTC),
    )
    context = await read_market_daily_context(ReaderSession(base, confirmed), T)
    block = context["investor_groups"]
    rows = {r["investor_code"]: r for r in block["value"]["KOSPI"]}
    assert rows["8000"]["net_amount"] == "-1392067000000"
    assert {r["basis"] for r in rows.values()} == {CONFIRMED}
    assert rows["8000"]["revision_seq"] == 1
    assert rows["8000"]["first_received_at"].startswith("2026-12-02T01:05")
    assert block["basis"] == {"KOSPI": CONFIRMED, "KOSDAQ": None}
    assert block["reason"] == "investor_market_missing"


@pytest.mark.asyncio
async def test_reader_without_revisions_reports_the_first_value_as_tentative() -> None:
    base = base_rows_from(tentative_rows(), datetime(2026, 12, 1, 9, 30, tzinfo=UTC))
    context = await read_market_daily_context(ReaderSession(base), T)
    rows = {r["investor_code"]: r for r in context["investor_groups"]["value"]["KOSPI"]}
    assert rows["8000"]["net_amount"] == "-1381277000000"
    assert rows["8000"]["basis"] == TENTATIVE and rows["8000"]["revision_seq"] == 0
    assert context["investor_groups"]["basis"]["KOSPI"] == TENTATIVE


@pytest.mark.asyncio
async def test_reader_market_is_confirmed_only_when_every_group_is() -> None:
    base = base_rows_from(tentative_rows(), datetime(2026, 12, 1, 9, 30, tzinfo=UTC))
    only_changed = revision_objects(
        [r for r in confirmed_rows() if r["investor_code"] in CHANGED],
        seq=1,
        basis=CONFIRMED,
        received=datetime(2026, 12, 2, 1, 5, tzinfo=UTC),
    )
    context = await read_market_daily_context(ReaderSession(base, only_changed), T)
    rows = {r["investor_code"]: r for r in context["investor_groups"]["value"]["KOSPI"]}
    assert rows["8000"]["basis"] == CONFIRMED and rows["2000"]["basis"] == TENTATIVE
    assert context["investor_groups"]["basis"]["KOSPI"] == TENTATIVE


@pytest.mark.asyncio
async def test_reader_exposes_intraday_as_a_separate_provisional_block() -> None:
    parsed = parse_investor_intraday_rows(fixture("trend_time_krx_kospi.json"))
    latest = [
        SimpleNamespace(
            venue="KRX",
            market="KOSPI",
            first_received_at=datetime(2026, 12, 1, 6, 14, tzinfo=UTC),
            **{k: v for k, v in row.items() if k != "trade_date"},
        )
        for row in parsed
        if row["provider_time_raw"] == "151300"
    ]
    context = await read_market_daily_context(ReaderSession(intraday=latest), T)
    intraday = context["investor_intraday"]
    snapshot = intraday["value"]["KRX_KOSPI"]
    assert snapshot["basis"] == "provisional" and len(snapshot["groups"]) == 12
    assert snapshot["provider_at"] == "2026-12-01T15:13:00+09:00"
    assert intraday["value"]["NXT_KOSDAQ"] is None
    assert intraday["reason"] == "intraday_series_missing"
    # The daily block is not filled from provisional rows.
    assert context["investor_groups"]["reason"] == "investor_groups_missing"


@pytest.mark.asyncio
async def test_reader_intraday_empty_has_a_closed_reason() -> None:
    context = await read_market_daily_context(ReaderSession(), T)
    assert context["investor_intraday"]["reason"] == "intraday_missing"
    assert context["investor_groups"]["basis"] == {"KOSPI": None, "KOSDAQ": None}
