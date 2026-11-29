"""Pure tests for the NewsQuantified client, normalizer and ingestion (hk 7188)."""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.services import benzinga_http
from app.services.benzinga_news_quantified import ingestion, normalizer
from app.services.benzinga_news_quantified.client import (
    BenzingaNewsQuantifiedClient,
    build_params,
)
from app.services.market_events.repository import CollectionFailure

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "benzinga_news_quantified"
KEY = "secret-key-value"
OBSERVED = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)
LATER = OBSERVED + timedelta(hours=1)
EDT_DAY = date(2026, 10, 30)
EST_DAY = date(2026, 11, 6)


def load(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


DOC_ROW = load("newsquantified_doc_example.json")[0]
BOUNDARY_ROWS = load("session_boundary_rows.json")
EARLY_CLOSE_ROWS = load("early_close_rows.json")


def news_row(**changes) -> dict:
    row = deepcopy(BOUNDARY_ROWS[5])  # EST, Main, at the open
    row.update(changes)
    return row


def normalize(row: dict, *, zone_trusted: bool = True):
    return normalizer.normalize_news_row(
        row,
        first_received_at=OBSERVED,
        fetched_at=OBSERVED,
        zone_trusted=zone_trusted,
    )


def values_by_name(item) -> dict[str, dict]:
    return {value["metric_name"]: value for value in item.values}


# -- normalizer -------------------------------------------------------------


def test_documented_example_becomes_one_news_reaction_event():
    item = normalize(deepcopy(DOC_ROW))

    event = item.event
    assert event["source"] == "benzinga"
    assert event["category"] == "news_reaction"
    assert event["market"] == "us"
    assert event["symbol"] == "AAPL"
    assert event["source_event_id"] == "benzinga:news_reaction:36444586:AAPL"
    assert event["title"] == DOC_ROW["Headlines"]
    assert event["provider_created_raw"] == "2024-01-01 17:35:14.000"
    assert event["provider_created_at"] == datetime(2024, 1, 1, 17, 35, 14, tzinfo=UTC)
    assert event["provider_updated_at"] is None
    assert event["event_date"] == date(2024, 1, 1)
    assert event["first_received_at"] == OBSERVED
    assert event["source_url"] is None


def test_documented_example_keeps_provider_fields_and_labels_the_time_basis():
    payload = normalize(deepcopy(DOC_ROW)).event["raw_payload_json"]

    for key in (
        "RECt",
        "PUBt",
        "NewsSess",
        "Topics",
        "AnalystAction",
        "AnalystFirm",
        "EPSActual",
        "EPSAction",
        "ResourceID",
        "_id",
    ):
        assert payload[key] == DOC_ROW[key]
    annotation = payload["_auto_trader"]
    assert annotation["event_date_basis"] == "eastern_publish_instant"
    assert annotation["timezone_check"] == "passed"
    assert annotation["receive_time"] == {
        "raw": "2024-01-01 17:35:14.000",
        "utc": "2024-01-01T17:35:14+00:00",
        "reason": None,
        "basis": "UTC by observation (NewsSess vs XNYS session), not documented",
    }
    assert annotation["publish_time"] == annotation["receive_time"]


def test_repository_redaction_leaves_the_provider_payload_intact():
    from app.services.alpaca_paper_ledger_service import _redact_sensitive_keys

    payload = normalize(deepcopy(DOC_ROW)).event["raw_payload_json"]
    assert _redact_sensitive_keys(payload) == payload


def test_empty_reactions_are_null_with_a_reason_and_never_zero():
    values = values_by_name(normalize(deepcopy(DOC_ROW)))

    for name in (
        "reaction_30s",
        "reaction_1m",
        "reaction_5m",
        "reaction_10m",
        "reaction_30m",
        "reaction_60m",
        "reaction_90m",
        "reaction_120m",
    ):
        assert values[name]["actual"] is None
        assert values[name]["unit"] == "%"
        assert values[name]["value_details"] == {"actual": None, "reason": "empty"}


def test_numbers_are_exact_decimals_with_units():
    values = values_by_name(normalize(deepcopy(DOC_ROW)))

    expected = {
        "pre_vwap": ("189.751854093609", "USD/share"),
        "post_vwap": ("192.514439559335", "USD/share"),
        "main_vwap": ("185.886257541545", "USD/share"),
        "all_vwap": ("186.292874726423", "USD/share"),
        "eod_vwap": ("186.053962602001", "USD/share"),
        "prev_close": ("192.53", "USD/share"),
        "day_open": ("192.54", "USD/share"),
        "eod_close": ("185.4481", "USD/share"),
        "spy_close": ("472.4", "USD/share"),
        "volume_ratio": ("1.299799863547", "ratio"),
    }
    for name, (text, unit) in expected.items():
        assert values[name]["actual"] == Decimal(text)
        assert values[name]["value_details"] == {"actual": text}
        assert values[name]["unit"] == unit
    assert len(values) == len(normalizer.METRICS) == 18


@pytest.mark.parametrize(
    "raw,reason",
    [
        ("", "empty"),
        ("   ", "empty"),
        (None, "empty"),
        ("abc", "not_numeric"),
        ("1,5", "not_numeric"),
        ("NaN", "not_numeric"),
        ("Infinity", "not_numeric"),
        (True, "not_numeric"),
        ({"x": 1}, "not_numeric"),
        ("1e30", "out_of_range"),
        ("100000000000000000000", "out_of_range"),
        ("0." + "1" * 41, "out_of_range"),
    ],
)
def test_unreadable_value_is_null_with_a_closed_reason(raw, reason):
    values = values_by_name(normalize(news_row(**{"1_Minute%": raw})))

    assert values["reaction_1m"]["actual"] is None
    assert values["reaction_1m"]["value_details"] == {
        "actual": None,
        "reason": reason,
    }


def test_absent_field_and_real_zero_are_different():
    row = news_row(**{"1_Minute%": "0", "5_Minutes%": "-0.25"})
    del row["10_Minutes%"]
    values = values_by_name(normalize(row))

    assert values["reaction_1m"]["actual"] == Decimal("0")
    assert values["reaction_1m"]["value_details"] == {"actual": "0"}
    assert values["reaction_5m"]["actual"] == Decimal("-0.25")
    assert values["reaction_10m"]["actual"] is None
    assert values["reaction_10m"]["value_details"]["reason"] == "field_absent"


def test_event_date_is_the_eastern_date_of_the_publish_instant():
    item = normalize(news_row(PUBt="2026-11-07 00:30:00.000", Date="11/7/2026"))

    assert item.event["event_date"] == date(2026, 11, 6)
    annotation = item.event["raw_payload_json"]["_auto_trader"]
    assert annotation["event_date_basis"] == "eastern_publish_instant"


def test_untrusted_zone_keeps_raw_strings_and_null_instants():
    item = normalize(news_row(PUBt="2026-11-07 00:30:00.000"), zone_trusted=False)

    event = item.event
    assert event["provider_created_at"] is None
    assert event["provider_created_raw"] == "2026-11-07 00:30:00.000"
    assert event["event_date"] == date(2026, 11, 7)
    annotation = event["raw_payload_json"]["_auto_trader"]
    assert annotation["timezone_check"] == "failed"
    assert annotation["event_date_basis"] == "publish_raw_date"
    for key in ("publish_time", "receive_time"):
        assert annotation[key]["utc"] is None
        assert annotation[key]["reason"] == "timezone_check_failed"
        assert annotation[key]["basis"] is None
    assert event["raw_payload_json"]["RECt"] == BOUNDARY_ROWS[5]["RECt"]


def test_a_stated_offset_is_converted_without_the_observed_basis():
    for trusted in (True, False):
        parsed = normalizer.parse_provider_instant(
            "2026-11-06T10:00:00-05:00", zone_trusted=trusted
        )
        assert parsed.utc == datetime(2026, 11, 6, 15, 0, tzinfo=UTC)
        assert parsed.basis == "offset stated in the value"
        assert parsed.reason is None


@pytest.mark.parametrize(
    "raw,reason",
    [
        (None, "missing"),
        ("", "missing"),
        ("yesterday", "unparsable"),
        ("2026-11-06", "unparsable"),
        ("2026-13-06 10:00:00.000", "unparsable"),
        (1762423200, "unparsable"),
    ],
)
def test_unreadable_time_stays_null_with_a_closed_reason(raw, reason):
    parsed = normalizer.parse_provider_instant(raw, zone_trusted=True)

    assert parsed.utc is None
    assert parsed.reason == reason


def test_event_date_falls_back_to_the_provider_date_field():
    item = normalize(news_row(PUBt="", Date="1/9/2026"))
    assert item.event["event_date"] == date(2026, 1, 9)
    assert item.event["provider_created_at"] is None
    annotation = item.event["raw_payload_json"]["_auto_trader"]
    assert annotation["event_date_basis"] == "provider_date_field"
    assert annotation["publish_time"]["reason"] == "missing"


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"PUBt": "", "Date": ""}, "date_missing"),
        ({"PUBt": "bad", "Date": "13/40/2026"}, "date_missing"),
        ({"ResourceID": "", "_id": ""}, "article_id_missing"),
        ({"Symb": ""}, "symbol_missing"),
        ({"Symb": "12 34"}, "symbol_invalid"),
    ],
)
def test_unidentifiable_rows_are_rejected(changes, reason):
    with pytest.raises(normalizer.RowRejected) as excinfo:
        normalize(news_row(**changes))
    assert excinfo.value.reason == reason


@pytest.mark.parametrize("ticker", ["TSX:RY", "$BTC"])
def test_other_market_tickers_are_out_of_scope(ticker):
    assert normalize(news_row(Symb=ticker)) is None


def test_symbol_uses_the_db_spelling_and_identity_prefers_the_article():
    item = normalize(news_row(Symb="brk-b", ResourceID="999", _id="abc"))
    assert item.event["symbol"] == "BRK.B"
    assert item.event["source_event_id"] == "benzinga:news_reaction:999:BRK.B"

    fallback = normalize(news_row(ResourceID="", _id="abc"))
    assert fallback.event["source_event_id"] == "benzinga:news_reaction:abc:NVDA"


def test_one_article_gives_one_identity_per_symbol():
    first = normalize(news_row(Symb="NVDA", ResourceID="1"))
    second = normalize(news_row(Symb="AMD", ResourceID="1"))
    assert first.event["source_event_id"] != second.event["source_event_id"]


def test_long_strings_are_bounded_in_the_payload():
    item = normalize(news_row(Comments="x" * 5000, Headlines="h" * 5000))
    assert len(item.event["raw_payload_json"]["Comments"]) < 2100
    assert len(item.event["title"]) == 2000


def test_category_is_in_the_taxonomy():
    from app.services.market_events import taxonomy

    assert normalizer.CATEGORY in taxonomy.CATEGORIES
    assert normalizer.SOURCE in taxonomy.SOURCES


# -- the per-page timezone check -------------------------------------------


def test_boundary_fixture_passes_on_both_eastern_offsets():
    check = normalizer.check_page_timezone(BOUNDARY_ROWS)

    assert check.trusted
    assert check.main_rows == {"EDT": 2, "EST": 2}
    assert check.outside_session == {}
    dates = [normalize(deepcopy(row)).event["event_date"] for row in BOUNDARY_ROWS]
    assert dates == [EDT_DAY] * 4 + [EST_DAY] * 5


@pytest.mark.parametrize(
    "stamp,regime",
    [
        ("2026-10-30 13:29:59.999", "EDT"),
        ("2026-10-30 20:00:00.001", "EDT"),
        ("2026-11-06 14:29:59.999", "EST"),
        ("2026-11-06 21:00:00.001", "EST"),
        # An Eastern wall time mislabelled as UTC lands before the open.
        ("2026-11-06 10:00:00.000", "EST"),
        # The early-close day still ends at 16:00 ET for ``Main``.
        ("2026-11-27 21:00:00.001", "EST"),
        # No ``Main`` item is expected on a Saturday or on Thanksgiving.
        ("2026-11-07 15:00:00.000", "EST"),
        ("2026-11-26 15:00:00.000", "EST"),
    ],
)
def test_one_main_row_outside_the_session_distrusts_the_page(stamp, regime):
    rows = [*BOUNDARY_ROWS, news_row(PUBt=stamp, RECt=stamp, NewsSess="Main")]

    check = normalizer.check_page_timezone(rows)

    assert not check.trusted
    assert check.outside_session == {regime: 1}
    assert check.first_outside == stamp


def test_main_rows_after_an_early_close_still_pass():
    from app.services.market_events.session_calendar import regular_session_bounds

    # The exchange really closes at 13:00 ET (18:00 UTC) that day.
    assert regular_session_bounds("us", date(2026, 11, 27))[1].hour == 18

    check = normalizer.check_page_timezone(EARLY_CLOSE_ROWS)

    assert check.trusted
    assert check.main_rows == {"EST": 5}
    for row in EARLY_CLOSE_ROWS:
        item = normalize(deepcopy(row), zone_trusted=check.trusted)
        assert item.event["provider_created_at"] is not None
        assert item.event["event_date"] == date(2026, 11, 27)


def test_main_row_is_matched_case_insensitively():
    check = normalizer.check_page_timezone([news_row(NewsSess="MAIN")])
    assert check.main_rows == {"EST": 1}


def test_a_full_holiday_page_of_other_sessions_keeps_its_instants():
    rows = [
        news_row(PUBt=f"2026-11-26 {clock}", NewsSess=session)
        for clock, session in (
            ("09:00:00.000", "Pre"),
            ("15:00:00.000", "Pre"),
            ("22:00:00.000", "After-Hours"),
        )
    ]

    check = normalizer.check_page_timezone(rows)

    assert check.trusted
    assert check.main_rows == {}


@pytest.mark.parametrize("status", ["closed", "unknown"])
def test_a_main_row_needs_a_confirmed_trading_day(status):
    check = normalizer.check_page_timezone(
        [news_row()], session_status=lambda market, day: status
    )
    assert not check.trusted


def test_rows_that_do_not_rest_on_the_utc_reading_are_not_checked():
    saturday = "2026-11-07 03:00:00.000"
    rows = [
        news_row(PUBt=saturday, NewsSess="Pre"),
        news_row(PUBt=saturday, NewsSess=""),
        news_row(PUBt=saturday, NewsSess="Main", Symb="TSX:RY"),
        news_row(PUBt=saturday, NewsSess="Main", Symb=""),
        news_row(PUBt="", NewsSess="Main"),
        news_row(PUBt="2026-11-07T03:00:00Z", NewsSess="Main"),
    ]
    check = normalizer.check_page_timezone(rows)
    assert check.trusted
    assert check.main_rows == {}


# -- client -----------------------------------------------------------------


class _FakeResponse:
    def __init__(
        self, payload, *, status_code: int = 200, content_type: str = "application/json"
    ):
        self.status_code = status_code
        self.headers = {"content-type": content_type}
        self._payload = payload

    def json(self):
        return self._payload


class _FakeHTTP:
    def __init__(self, responses):
        self._responses = list(responses)
        self.requests: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, url, params=None, headers=None):
        self.requests.append(
            {"url": url, "params": dict(params or {}), "headers": dict(headers or {})}
        )
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _client(responses, **kwargs):
    http = _FakeHTTP(responses)
    client = BenzingaNewsQuantifiedClient(
        api_key=KEY, client_factory=lambda timeout_s: http, **kwargs
    )
    return client, http


async def _fetch(client, **kwargs):
    return await client.fetch_pages(from_date=EDT_DAY, to_date=EST_DAY, **kwargs)


def test_params_use_the_documented_names():
    assert build_params(page=0, from_date=EDT_DAY, to_date=EST_DAY) == {
        "page": 0,
        "pagesize": 1000,
        "date_from": "2026-10-30",
        "date_to": "2026-11-06",
    }
    filtered = build_params(
        page=3, from_date=EDT_DAY, to_date=EDT_DAY, symbols=("NVDA", "BRK.B")
    )
    assert filtered["symbols"] == "NVDA,BRK.B"


@pytest.mark.asyncio
async def test_pages_are_read_until_an_empty_page():
    client, http = _client(
        [
            _FakeResponse([DOC_ROW, DOC_ROW]),
            # Shorter than pagesize is not the end of the read.
            _FakeResponse([DOC_ROW]),
            _FakeResponse([]),
        ]
    )

    pages = await _fetch(client)

    assert [len(page) for page in pages] == [2, 1]
    assert [request["params"]["page"] for request in http.requests] == [0, 1, 2]
    request = http.requests[0]
    assert request["url"] == "https://api.benzinga.com/api/v2/newsquantified"
    assert request["params"]["token"] == KEY
    assert "symbols" not in request["params"]
    assert "authorization" not in {k.lower() for k in request["headers"]}


@pytest.mark.asyncio
async def test_documented_no_data_404_ends_the_read():
    no_data = _FakeResponse(
        {"ok": False, "errors": [{"code": "no_data_found", "id": "x", "value": ""}]},
        status_code=404,
    )
    client, _ = _client([_FakeResponse([DOC_ROW]), no_data])

    assert [len(page) for page in await _fetch(client)] == [1]


@pytest.mark.asyncio
async def test_page_cap_with_a_non_empty_page_is_a_failure():
    client, _ = _client(
        [_FakeResponse([DOC_ROW]), _FakeResponse([DOC_ROW])], max_pages=2
    )

    with pytest.raises(benzinga_http.BenzingaPaginationCapExceeded) as excinfo:
        await _fetch(client)
    assert KEY not in str(excinfo.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"ok": False, "errors": [{"code": "auth_failed"}]},
        {"errors": []},
        {"data": []},
        ["Bad Request"],
        [DOC_ROW, None],
        "[]",
        None,
    ],
)
async def test_any_other_200_shape_fails_the_read(payload):
    client, _ = _client([_FakeResponse(payload), _FakeResponse([])])

    with pytest.raises(benzinga_http.BenzingaContractError):
        await _fetch(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        _FakeResponse(["Access denied"], status_code=401),
        _FakeResponse([], status_code=500),
        _FakeResponse({"ok": False, "errors": []}, status_code=404),
        _FakeResponse([], content_type="text/html"),
        httpx.ConnectError(f"boom token={KEY}"),
        httpx.ReadTimeout(f"slow token={KEY}"),
    ],
)
async def test_failures_never_carry_the_key(response):
    client, _ = _client([response])

    with pytest.raises(Exception) as excinfo:
        await _fetch(client)

    error = excinfo.value
    assert KEY not in str(error)
    assert KEY not in repr(error)
    assert error.__cause__ is None
    assert error.__context__ is None


@pytest.mark.asyncio
async def test_a_provider_echo_of_the_key_is_scrubbed_from_rows():
    echo = {
        **DOC_ROW,
        "Comments": f"see https://example.test/a?token={KEY}&x=1 and {KEY}",
        "nested": [{KEY: KEY}],
    }
    client, _ = _client([_FakeResponse([echo]), _FakeResponse([])])

    pages = await _fetch(client)

    assert KEY not in json.dumps(pages)
    assert KEY not in json.dumps(normalize(pages[0][0]).event, default=str)


@pytest.mark.asyncio
async def test_request_logging_does_not_print_the_key(caplog):
    from app.core.logging_config import configure_dependency_log_levels

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=[])

    previous = logging.getLogger("httpx").level
    configure_dependency_log_levels()
    try:
        client = BenzingaNewsQuantifiedClient(
            api_key=KEY,
            client_factory=lambda timeout_s: httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ),
        )
        with caplog.at_level(logging.DEBUG):
            await _fetch(client)
    finally:
        logging.getLogger("httpx").setLevel(previous)

    assert KEY in seen[0]  # the key does travel in the query string
    assert KEY not in caplog.text


# -- ingestion --------------------------------------------------------------


class FakeRepo:
    def __init__(self) -> None:
        self.partitions: dict[date, SimpleNamespace] = {}
        self.revisions: dict[str, list[SimpleNamespace]] = {}
        self.upserts: list[dict] = []
        self.locks: list[str] = []
        self.fail_upsert = False

    async def lock_revision_identity(self, **identity):
        self.locks.append(identity["source_event_id"])

    async def get_or_create_partition(
        self, *, source, category, market, partition_date
    ):
        assert (source, category, market) == ("benzinga", "news_reaction", "us")
        return self.partitions.setdefault(
            partition_date,
            SimpleNamespace(status="pending", event_count=0, error=None),
        )

    async def find_partition(self, *, source, category, market, partition_date):
        assert (source, category, market) == ("benzinga", "news_reaction", "us")
        return self.partitions.get(partition_date)

    async def delete_partition(self, partition):
        (day,) = [d for d, row in self.partitions.items() if row is partition]
        del self.partitions[day]

    async def mark_partition_succeeded(self, partition, *, event_count):
        partition.status = "succeeded"
        partition.event_count = event_count
        partition.error = None

    async def mark_partition_failed(self, partition, *, error=None, failure_code=None):
        assert (error is None) != (failure_code is None)
        partition.status = "failed"
        partition.error = error or failure_code.value

    async def latest_revision(self, *, source_event_id, **_identity):
        rows = self.revisions.get(source_event_id, [])
        return rows[-1] if rows else None

    async def append_revision(
        self,
        *,
        source_event_id,
        content_hash,
        observed_at,
        provider_created_at=None,
        raw_payload_json=None,
        **_identity,
    ):
        rows = self.revisions.setdefault(source_event_id, [])
        rows.append(
            SimpleNamespace(
                content_hash=content_hash,
                observed_at=observed_at,
                provider_created_at=provider_created_at,
                raw_payload_json=raw_payload_json,
            )
        )
        return True

    async def upsert_event_with_values(self, event, values, *, replace_values=False):
        if self.fail_upsert:
            raise RuntimeError("db down")
        self.upserts.append(
            {"event": event, "values": values, "replace_values": replace_values}
        )

    def revision_count(self) -> int:
        return sum(len(rows) for rows in self.revisions.values())


class FakeClient:
    """Pages per call; the last script entry repeats."""

    def __init__(self, *scripts) -> None:
        self.scripts = list(scripts)
        self.calls: list[tuple] = []

    async def fetch_pages(self, *, from_date, to_date, symbols=()):
        self.calls.append((from_date, to_date, tuple(symbols)))
        script = self.scripts.pop(0) if len(self.scripts) > 1 else self.scripts[0]
        if isinstance(script, Exception):
            raise script
        return deepcopy(script)


async def _ingest(
    repo, pages, *, window=(EDT_DAY, EST_DAY), symbols=(), at=OBSERVED, db=None
):
    return await ingestion.ingest_news_reaction_window(
        db,
        *window,
        client=FakeClient(pages),
        symbols=symbols,
        repo=repo,
        fetched_at=at,
    )


@pytest.mark.asyncio
async def test_first_ingest_writes_events_revisions_and_partitions():
    repo = FakeRepo()

    result = await _ingest(repo, [BOUNDARY_ROWS])

    assert result.status == "succeeded"
    assert (result.rows_fetched, result.written, result.unchanged) == (9, 9, 0)
    assert result.pages == 1
    assert result.pages_timezone_untrusted == 0
    assert result.main_rows == {"EDT": 2, "EST": 2}
    assert result.oldest_event_date == EDT_DAY
    assert repo.revision_count() == 9
    assert all(upsert["replace_values"] for upsert in repo.upserts)
    assert repo.partitions[EDT_DAY].status == "succeeded"
    assert repo.partitions[EDT_DAY].event_count == 4
    assert repo.partitions[EST_DAY].event_count == 5
    # A day inside the window without a row gets no partition: it is not
    # complete, and a pending row would read as stuck forever.
    assert sorted(repo.partitions) == [EDT_DAY, EST_DAY]
    assert set(repo.locks) == {ingestion.WRITER_LOCK_KEY}


@pytest.mark.asyncio
async def test_identical_reread_writes_no_event_and_no_revision():
    repo = FakeRepo()
    await _ingest(repo, [BOUNDARY_ROWS])
    upserts = len(repo.upserts)

    again = await _ingest(repo, [BOUNDARY_ROWS], at=LATER)

    assert (again.written, again.unchanged) == (0, 9)
    assert len(repo.upserts) == upserts
    assert repo.revision_count() == 9


@pytest.mark.asyncio
async def test_filled_reactions_append_one_revision_and_replace_values():
    repo = FakeRepo()
    row = news_row()
    row["1_Minute%"] = ""
    await _ingest(repo, [[row]])
    filled = {**row, "1_Minute%": "0.4210000000000001"}

    result = await _ingest(repo, [[filled]], at=LATER)

    assert (result.written, result.unchanged) == (1, 0)
    (revisions,) = repo.revisions.values()
    assert [r.observed_at for r in revisions] == [OBSERVED, LATER]
    latest = repo.upserts[-1]
    value = next(v for v in latest["values"] if v["metric_name"] == "reaction_1m")
    assert value["actual"] == Decimal("0.4210000000000001")
    assert value["value_details"] == {
        "actual": "0.4210000000000001",
        "first_observed_at": LATER.isoformat(),
    }
    assert latest["replace_values"] is True


def _details(upsert: dict, metric: str) -> dict:
    return next(
        value["value_details"]
        for value in upsert["values"]
        if value["metric_name"] == metric
    )


@pytest.mark.asyncio
async def test_a_reaction_filled_later_is_dated_by_the_later_read():
    repo = FakeRepo()
    first = news_row(**{"1_Minute%": "0.5", "5_Minutes%": ""})
    await _ingest(repo, [[first]], at=OBSERVED)
    assert "first_observed_at" not in _details(repo.upserts[0], "reaction_5m")

    await _ingest(repo, [[{**first, "5_Minutes%": "0.9"}]], at=LATER)

    (revisions,) = repo.revisions.values()
    assert [r.observed_at for r in revisions] == [OBSERVED, LATER]
    latest = repo.upserts[-1]
    # The late value carries the later read, not the article's first receipt.
    assert _details(latest, "reaction_5m")["first_observed_at"] == LATER.isoformat()
    # The value seen on the first read keeps its own time.
    assert _details(latest, "reaction_1m")["first_observed_at"] == OBSERVED.isoformat()
    stamps = revisions[-1].raw_payload_json["_auto_trader"]["value_first_observed_at"]
    assert stamps["reaction_1m"] == OBSERVED.isoformat()
    assert stamps["reaction_5m"] == LATER.isoformat()
    assert "reaction_10m" not in stamps
    before = revisions[0].raw_payload_json["_auto_trader"]["value_first_observed_at"]
    assert "reaction_5m" not in before


@pytest.mark.asyncio
async def test_a_changed_or_returning_value_is_dated_again():
    repo = FakeRepo()
    reads = ["0.5", "0.7", "", "0.7"]
    times = [OBSERVED + timedelta(hours=hour) for hour in range(len(reads))]
    for text, at in zip(reads, times, strict=True):
        await _ingest(repo, [[news_row(**{"1_Minute%": text})]], at=at)

    seen = [
        _details(upsert, "reaction_1m").get("first_observed_at")
        for upsert in repo.upserts
    ]
    assert seen == [
        times[0].isoformat(),
        times[1].isoformat(),
        None,
        times[3].isoformat(),
    ]


@pytest.mark.asyncio
async def test_a_timezone_upgrade_keeps_the_value_times():
    bad = news_row(
        PUBt="2026-11-06 10:00:00.000", NewsSess="Main", ResourceID="redacted-bad"
    )
    row = news_row(**{"1_Minute%": "0.5"})
    repo = FakeRepo()
    await _ingest(repo, [[row, bad]], at=OBSERVED)
    await _ingest(repo, [[row]], at=LATER)

    latest = repo.upserts[-1]
    assert latest["event"]["provider_created_at"] is not None
    assert _details(latest, "reaction_1m")["first_observed_at"] == OBSERVED.isoformat()


@pytest.mark.asyncio
async def test_an_older_observation_does_not_overwrite_a_newer_one():
    repo = FakeRepo()
    await _ingest(repo, [[news_row(**{"1_Minute%": "2"})]], at=LATER)

    result = await _ingest(repo, [[news_row(**{"1_Minute%": "1"})]], at=OBSERVED)

    assert (result.written, result.stale_skipped) == (0, 1)
    assert repo.revision_count() == 1
    assert len(repo.upserts) == 1


@pytest.mark.asyncio
async def test_failed_check_nulls_instants_and_is_reported(caplog):
    repo = FakeRepo()
    bad = news_row(
        PUBt="2026-11-06 10:00:00.000", NewsSess="Main", ResourceID="redacted-bad"
    )

    with caplog.at_level(logging.WARNING):
        result = await _ingest(repo, [[bad, news_row()], [BOUNDARY_ROWS[0]]])

    assert result.status == "succeeded"
    assert result.pages == 2
    assert result.pages_timezone_untrusted == 1
    assert result.main_rows_outside_session == {"EST": 1}
    assert result.first_outside_session == "2026-11-06 10:00:00.000"
    assert "timezone check failed" in caplog.text
    by_id = {u["event"]["source_event_id"]: u["event"] for u in repo.upserts}
    # Every row of the failing page, not only the offending one.
    assert (
        by_id["benzinga:news_reaction:redacted-bad:NVDA"]["provider_created_at"] is None
    )
    assert (
        by_id["benzinga:news_reaction:redacted-article-06:NVDA"]["provider_created_at"]
        is None
    )
    # The other page keeps its instants.
    assert by_id["benzinga:news_reaction:redacted-article-01:NVDA"][
        "provider_created_at"
    ] == datetime(2026, 10, 30, 13, 29, 59, 999000, tzinfo=UTC)


@pytest.mark.asyncio
async def test_a_passing_reread_upgrades_and_a_failing_one_never_downgrades():
    bad = news_row(
        PUBt="2026-11-06 10:00:00.000", NewsSess="Main", ResourceID="redacted-bad"
    )
    repo = FakeRepo()
    await _ingest(repo, [[news_row(), bad]])
    key = "benzinga:news_reaction:redacted-article-06:NVDA"
    assert repo.revisions[key][-1].provider_created_at is None

    upgraded = await _ingest(repo, [[news_row()]], at=LATER)
    assert upgraded.written == 1
    assert repo.revisions[key][-1].provider_created_at is not None

    after = await _ingest(repo, [[news_row(), bad]], at=LATER + timedelta(hours=1))
    assert after.written == 0
    assert after.unchanged == 2
    assert len(repo.revisions[key]) == 2


@pytest.mark.asyncio
async def test_duplicates_resolve_the_same_way_in_any_order():
    old = news_row(created=1, **{"1_Minute%": "1"})
    new = news_row(created=2, **{"1_Minute%": "2"})
    for pages in ([[old], [new]], [[new], [old]], [[new, old, new]]):
        repo = FakeRepo()
        result = await _ingest(repo, pages)

        assert result.written == 1
        assert result.duplicate_conflicts >= 1
        value = next(
            v for v in repo.upserts[0]["values"] if v["metric_name"] == "reaction_1m"
        )
        assert value["actual"] == Decimal("2")


@pytest.mark.asyncio
async def test_a_duplicate_from_a_passing_page_wins():
    bad = news_row(
        PUBt="2026-11-06 10:00:00.000", NewsSess="Main", ResourceID="redacted-bad"
    )
    for pages in ([[news_row(), bad], [news_row()]], [[news_row()], [news_row(), bad]]):
        repo = FakeRepo()
        result = await _ingest(repo, pages)

        by_id = {u["event"]["source_event_id"]: u["event"] for u in repo.upserts}
        event = by_id["benzinga:news_reaction:redacted-article-06:NVDA"]
        assert event["provider_created_at"] is not None
        assert result.duplicates == 1
        assert result.duplicate_conflicts == 0


@pytest.mark.asyncio
async def test_rejected_and_foreign_rows_are_counted():
    repo = FakeRepo()
    rows = [news_row(), news_row(Symb=""), news_row(Symb="TSX:RY")]

    result = await _ingest(repo, [rows])

    assert result.status == "succeeded"
    assert result.rejected == {"symbol_missing": 1}
    assert result.out_of_scope == 1
    assert result.written == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [{"Symb": ""}, {"Symb": "TSX:RY"}])
async def test_a_window_with_rows_but_nothing_usable_fails(row):
    repo = FakeRepo()

    result = await _ingest(repo, [[news_row(**row)]], window=(EST_DAY, EST_DAY))

    assert result.status == "failed"
    assert repo.partitions[EST_DAY].status == "failed"
    assert repo.partitions[EST_DAY].error == "unparseable"
    assert repo.upserts == []


@pytest.mark.asyncio
async def test_an_empty_window_records_nothing():
    repo = FakeRepo()

    result = await _ingest(repo, [])

    assert result.status == "succeeded"
    assert result.rows_fetched == 0
    assert repo.partitions == {}
    assert repo.revision_count() == 0


@pytest.mark.asyncio
async def test_symbol_filtered_read_writes_no_partition_and_downgrades_none():
    repo = FakeRepo()
    window = (EST_DAY, EST_DAY)

    await _ingest(repo, [[news_row()]], window=window, symbols=("NVDA",))
    assert repo.partitions == {}
    assert repo.revision_count() == 1

    await _ingest(repo, [BOUNDARY_ROWS[4:]], window=window)
    assert repo.partitions[EST_DAY].status == "succeeded"

    await _ingest(repo, [[news_row()]], window=window, symbols=("NVDA",), at=LATER)
    assert repo.partitions[EST_DAY].status == "succeeded"
    assert repo.partitions[EST_DAY].event_count == 5


@pytest.mark.asyncio
async def test_a_failed_filtered_read_leaves_a_complete_day_alone():
    repo = FakeRepo()
    window = (EST_DAY, EST_DAY)
    await _ingest(repo, [BOUNDARY_ROWS[4:]], window=window)

    result = await _ingest(
        repo,
        benzinga_http.BenzingaHTTPError("x", status_code=503),
        window=window,
        symbols=("NVDA",),
    )

    assert result.status == "failed"
    assert repo.partitions[EST_DAY].status == "succeeded"


@pytest.mark.asyncio
async def test_rows_outside_the_window_are_stored_and_reported():
    repo = FakeRepo()

    result = await _ingest(repo, [BOUNDARY_ROWS], window=(EST_DAY, EST_DAY))

    assert result.written == 9
    assert result.outside_window == 4
    assert list(repo.partitions) == [EST_DAY]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,code",
    [
        (
            benzinga_http.BenzingaTransportError("benzinga timeout ReadTimeout (p)"),
            CollectionFailure.TIMEOUT,
        ),
        (
            benzinga_http.BenzingaTransportError("benzinga transport error X (p)"),
            CollectionFailure.TRANSPORT,
        ),
        (
            benzinga_http.BenzingaHTTPError("x", status_code=429),
            CollectionFailure.QUOTA,
        ),
        (
            benzinga_http.BenzingaHTTPError("x", status_code=503),
            CollectionFailure.HTTP_5XX,
        ),
        (
            benzinga_http.BenzingaHTTPError("x", status_code=403),
            CollectionFailure.HTTP_4XX,
        ),
        (
            benzinga_http.BenzingaHTTPError("x", status_code=200),
            CollectionFailure.BAD_RESPONSE,
        ),
        (
            benzinga_http.BenzingaPaginationCapExceeded("cap"),
            CollectionFailure.BAD_RESPONSE,
        ),
    ],
)
async def test_a_failed_read_is_never_an_empty_window(error, code):
    repo = FakeRepo()

    result = await _ingest(repo, error)

    assert result.status == "failed"
    assert result.error.startswith(code.value)
    assert {p.status for p in repo.partitions.values()} == {"failed"}
    assert {p.error for p in repo.partitions.values()} == {code.value}
    assert len(repo.partitions) == 8


@pytest.mark.asyncio
async def test_an_unforeseen_error_is_recorded_and_raised():
    repo = FakeRepo()

    with pytest.raises(KeyError):
        await _ingest(repo, KeyError("boom"), window=(EST_DAY, EST_DAY))

    assert repo.partitions[EST_DAY].status == "failed"
    assert repo.partitions[EST_DAY].error == "unexpected: KeyError"


class FakeSession:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


@pytest.mark.asyncio
async def test_rows_are_committed_in_chunks(monkeypatch):
    monkeypatch.setattr(ingestion, "WRITE_CHUNK_ROWS", 4)
    repo, db = FakeRepo(), FakeSession()

    await _ingest(repo, [BOUNDARY_ROWS], db=db)

    assert db.commits == 3 + 1  # three chunks, then the partitions
    assert len(repo.locks) == 4  # the writer lock is taken in each transaction


@pytest.mark.asyncio
async def test_a_write_failure_rolls_back_and_fails_the_window():
    repo, db = FakeRepo(), FakeSession()
    repo.fail_upsert = True

    result = await _ingest(repo, [[news_row()]], window=(EST_DAY, EST_DAY), db=db)

    assert result.status == "failed"
    assert result.error == "storage_error: RuntimeError"
    assert result.written == 0
    assert db.rollbacks == 1
    assert repo.partitions[EST_DAY].status == "failed"


# -- windows and backfill ---------------------------------------------------


def test_daily_windows_cover_the_range():
    assert ingestion.daily_windows(date(2026, 11, 5), date(2026, 11, 6)) == [
        (date(2026, 11, 5), date(2026, 11, 5)),
        (date(2026, 11, 6), date(2026, 11, 6)),
    ]
    with pytest.raises(ValueError):
        ingestion.daily_windows(date(2026, 11, 6), date(2026, 11, 5))


def test_backfill_windows_are_weeks_newest_first():
    windows = ingestion.backfill_windows(date(2026, 11, 29), 17)

    assert windows == [
        (date(2026, 11, 23), date(2026, 11, 29)),
        (date(2026, 11, 16), date(2026, 11, 22)),
        (date(2026, 11, 13), date(2026, 11, 15)),
    ]
    assert ingestion.backfill_windows(date(2026, 11, 29), 1) == [
        (date(2026, 11, 29), date(2026, 11, 29))
    ]
    with pytest.raises(ValueError):
        ingestion.backfill_windows(date(2026, 11, 29), 0)


async def _backfill(client, repo, days=70, symbols=()):
    return await ingestion.backfill_news_reaction(
        None,
        EST_DAY,
        days,
        client=client,
        symbols=symbols,
        repo=repo,
        clock=lambda: OBSERVED,
    )


@pytest.mark.asyncio
async def test_backfill_stops_at_the_first_empty_older_window():
    client = FakeClient([BOUNDARY_ROWS[4:]], [BOUNDARY_ROWS[:4]], [], [[news_row()]])
    repo = FakeRepo()

    result = await _backfill(client, repo)

    assert result.stopped_reason == "empty_window"
    assert len(client.calls) == 3
    assert result.oldest_date_with_data == EDT_DAY
    assert result.oldest_date_queried == date(2026, 10, 17)
    # The empty week may be past the plan's history: nothing is recorded for it.
    assert date(2026, 10, 17) not in repo.partitions
    assert sum(w.main_rows.get("EDT", 0) for w in result.windows) == 2


@pytest.mark.asyncio
async def test_filtered_backfill_walks_past_a_quiet_week():
    # Newest week has rows, the middle one is quiet, an older one has rows.
    client = FakeClient([BOUNDARY_ROWS[4:]], [], [BOUNDARY_ROWS[:4]], [])

    result = await _backfill(client, FakeRepo(), days=28, symbols=("NVDA", "AAPL"))

    assert result.stopped_reason == "days_exhausted"
    assert len(client.calls) == 4
    assert result.oldest_date_with_data == EDT_DAY
    assert result.oldest_date_queried == date(2026, 10, 10)


@pytest.mark.asyncio
async def test_backfill_walks_past_an_empty_newest_window():
    client = FakeClient([], [BOUNDARY_ROWS], [])

    result = await _backfill(client, FakeRepo())

    assert result.stopped_reason == "empty_window"
    assert len(client.calls) == 3


@pytest.mark.asyncio
async def test_backfill_stops_at_a_failed_window():
    client = FakeClient(
        [BOUNDARY_ROWS], benzinga_http.BenzingaHTTPError("x", status_code=403)
    )

    result = await _backfill(client, FakeRepo())

    assert result.stopped_reason == "failed"
    assert len(client.calls) == 2
    assert result.windows[-1].status == "failed"


@pytest.mark.asyncio
async def test_backfill_reports_when_the_requested_days_run_out():
    client = FakeClient([BOUNDARY_ROWS])

    result = await _backfill(client, FakeRepo(), days=10)

    assert result.stopped_reason == "days_exhausted"
    assert len(client.calls) == 2
    assert result.oldest_date_queried == date(2026, 10, 28)


# -- partition supersession (hk 7194) ---------------------------------------


def _provider_down():
    return benzinga_http.BenzingaHTTPError("x", status_code=503)


@pytest.mark.asyncio
async def test_a_failed_day_is_superseded_by_a_later_full_read_with_rows():
    repo = FakeRepo()
    window = (EST_DAY, EST_DAY)
    await _ingest(repo, _provider_down(), window=window)
    assert repo.partitions[EST_DAY].status == "failed"

    await _ingest(repo, [BOUNDARY_ROWS[4:]], window=window)

    assert repo.partitions[EST_DAY].status == "succeeded"
    assert repo.partitions[EST_DAY].event_count == 5


@pytest.mark.asyncio
async def test_a_failed_day_is_removed_by_a_later_full_read_with_no_rows_for_it():
    repo = FakeRepo()
    window = (EST_DAY, EST_DAY)
    await _ingest(repo, _provider_down(), window=window)

    result = await _ingest(repo, [], window=window)

    assert result.status == "succeeded"
    # No failed row, and no pending row either: a zero-row day is never complete.
    assert EST_DAY not in repo.partitions


@pytest.mark.asyncio
async def test_a_full_read_with_no_rows_leaves_a_succeeded_day_alone():
    repo = FakeRepo()
    window = (EST_DAY, EST_DAY)
    await _ingest(repo, [BOUNDARY_ROWS[4:]], window=window)

    await _ingest(repo, [], window=window)

    assert repo.partitions[EST_DAY].status == "succeeded"
    assert repo.partitions[EST_DAY].event_count == 5


@pytest.mark.asyncio
async def test_a_filtered_failure_writes_no_partition_state():
    repo = FakeRepo()

    result = await _ingest(
        repo, _provider_down(), window=(EST_DAY, EST_DAY), symbols=("NVDA",)
    )

    assert result.status == "failed"
    assert repo.partitions == {}


@pytest.mark.asyncio
async def test_a_filtered_read_never_settles_a_failed_day():
    repo = FakeRepo()
    window = (EST_DAY, EST_DAY)
    await _ingest(repo, _provider_down(), window=window)

    filtered_success = await _ingest(
        repo, [[news_row()]], window=window, symbols=("NVDA",)
    )
    filtered_empty = await _ingest(repo, [], window=window, symbols=("NVDA",))

    assert filtered_success.status == "succeeded"
    assert filtered_empty.status == "succeeded"
    assert repo.partitions[EST_DAY].status == "failed"
