from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

FIXTURES = Path(__file__).parents[2] / "fixtures" / "naver_research" / "2026-11-26"


def _captured_item(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "nid": record["nid"],
        "title": record["title"],
        "content": record["summary"],
        "brokerName": record["broker"],
        "brokerCode": record["broker_code"],
        "writeDate": record["write_date"],
        "itemCode": record["item_code"],
        "itemName": record["item_name"],
        "goalPrice": record["goal_price"],
        "opinionText": record["opinion"],
        "opinionType": record["opinion_type"],
    }


@pytest.mark.unit
def test_each_category_capture_maps_to_copyright_safe_report_metadata():
    from app.schemas.research_reports import ResearchReportPayloadV1
    from app.services.research_reports.naver_client import CATEGORIES
    from app.services.research_reports.naver_collector import map_report

    for category in CATEGORIES:
        captured = json.loads(
            (FIXTURES / f"{category}-0.json").read_text(encoding="utf-8")
        )
        record = captured["at_records"][0]
        item = _captured_item(record)
        detail = {"nid": item["nid"], "attachUrl": None, "attachName": None}
        report = ResearchReportPayloadV1.model_validate(
            map_report(category, item, detail)
        )
        assert report.source_report_id == item["nid"]
        assert report.category == category
        assert report.published_at_text == item["writeDate"]
        assert report.published_at is None  # a calendar date does not imply a time
        assert len(report.summary_text or "") <= 1000
        assert len(report.detail.excerpt or "") <= 500
        assert report.attribution.full_text_exported is False
        assert report.attribution.pdf_body_exported is False
        assert not hasattr(report, "pdf_body")

    company = json.loads((FIXTURES / "company-0.json").read_text(encoding="utf-8"))
    priced = next(row for row in company["at_records"] if row["goal_price"])
    mapped = ResearchReportPayloadV1.model_validate(
        map_report("company", _captured_item(priced), {"nid": priced["nid"]})
    )
    assert mapped.symbol_candidates[0].goal_price == "12345"


@pytest.mark.unit
def test_company_detail_capture_html_and_pdf_are_only_short_text_and_reference():
    from app.schemas.research_reports import ResearchReportPayloadV1
    from app.services.research_reports.naver_collector import map_report

    saved = json.loads(
        (FIXTURES / "detail-company-98500.json").read_text(encoding="utf-8")
    )
    detail = saved["researchContent"]
    item = {
        "nid": detail["nid"],
        "title": detail["title"],
        "content": detail["content"] + " " + "<p>추가 문장</p>" * 400,
        "brokerName": detail["brokerName"],
        "brokerCode": detail["brokerCode"],
        "writeDate": detail["writeDate"],
        "itemCode": "142210",
        "itemName": "유니트론텍",
        "goalPrice": detail.get("goalPrice"),
        "opinionText": detail.get("opinionText"),
        "opinionType": detail.get("opinionType"),
    }
    detail["attachUrl"] = "https://example.invalid/synthetic/report.pdf"
    detail["attachName"] = "synthetic.pdf"
    report = ResearchReportPayloadV1.model_validate(map_report("company", item, detail))
    assert "<p>" not in (report.summary_text or "")
    assert len(report.summary_text or "") == 1000
    assert len(report.detail.excerpt or "") == 500
    assert report.pdf.url == detail["attachUrl"]
    assert report.pdf.filename == "synthetic.pdf"


@pytest.mark.unit
def test_detail_parser_unwraps_the_saved_company_response():
    from app.services.research_reports.naver_client import parse_detail_response

    captured = json.loads(
        (FIXTURES / "detail-company-98500.json").read_text(encoding="utf-8")
    )
    parsed = parse_detail_response(captured, expected_nid="7249001")
    assert parsed["nid"] == "7249001"
    assert parsed["attachUrl"] == captured["researchContent"]["attachUrl"]


@pytest.mark.unit
def test_naver_client_reads_saved_by_items_capture_with_strict_shape():
    from app.services.research_reports.naver_client import parse_by_items_response

    captured = json.loads((FIXTURES / "by-items.json").read_text(encoding="utf-8"))
    result = parse_by_items_response(captured, item_codes=("724900",))
    assert len(result["724900"]) == len(captured["724900"])
    assert all(row["nid"].isdecimal() for row in result["724900"])


class _FakeRepository:
    def __init__(
        self,
        known: set[str] | None = None,
        *,
        known_by_category: dict[str, set[str]] | None = None,
    ):
        self.known = known or set()
        self.known_by_category = known_by_category

    async def known_source_ids(
        self, *, source: str, category: str | None = None
    ) -> set[str]:
        assert source == "naver_research"
        if self.known_by_category is not None:
            if category is None:
                return set().union(*self.known_by_category.values())
            return set(self.known_by_category.get(category, set()))
        return set(self.known)


class _FakeClient:
    def __init__(
        self,
        fail: set[str] | None = None,
        *,
        fail_detail: set[tuple[str, str]] | None = None,
    ):
        self.fail = fail or set()
        self.fail_detail = fail_detail or set()
        self.list_calls: list[tuple[str, int]] = []
        self.detail_calls: list[tuple[str, str]] = []

    async def aclose(self):
        return None

    async def list_reports(self, category: str, *, size: int, index: int):
        self.list_calls.append((category, index))
        if category in self.fail:
            raise RuntimeError("fixture category failure")
        if index == 0:
            return {
                "hasNext": True,
                "index": 0,
                "items": [
                    {
                        "nid": "200",
                        "title": "new",
                        "content": "<p>짧은 요약</p>",
                        "brokerName": "증권사",
                        "brokerCode": "01",
                        "writeDate": "2026-11-26",
                        "itemCode": None,
                        "itemName": None,
                        "goalPrice": None,
                        "opinionText": None,
                        "opinionType": None,
                    },
                    {
                        "nid": "100",
                        "title": "old",
                        "content": "",
                        "brokerName": "증권사",
                        "brokerCode": "01",
                        "writeDate": "2026-11-25",
                        "itemCode": None,
                        "itemName": None,
                        "goalPrice": None,
                        "opinionText": None,
                        "opinionType": None,
                    },
                ],
            }
        return {"hasNext": False, "index": index, "items": []}

    async def detail(self, category: str, nid: str):
        self.detail_calls.append((category, nid))
        if (category, nid) in self.fail_detail:
            raise RuntimeError("fixture detail failure")
        return {"nid": nid, "attachUrl": None, "attachName": None}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collector_stops_at_known_nid_without_fetching_or_returning_it():
    from app.services.research_reports.naver_collector import collect_naver_reports

    client = _FakeClient()
    result = await collect_naver_reports(
        client, _FakeRepository({"100"}), categories=("company",), size=2
    )
    assert [row["source_report_id"] for row in result.reports] == ["200"]
    assert client.list_calls == [("company", 0)]
    assert client.detail_calls == [("company", "200")]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collector_uses_page_numbers_and_collects_three_pages():
    from app.services.research_reports.naver_collector import collect_naver_reports

    class ThreePageClient(_FakeClient):
        async def list_reports(self, category: str, *, size: int, index: int):
            self.list_calls.append((category, index))
            return {
                "hasNext": index < 2,
                "index": index,
                "items": [
                    {
                        "nid": str(300 - index * 2 - offset),
                        "title": str(300 - index * 2 - offset),
                        "content": "",
                        "brokerName": None,
                        "brokerCode": None,
                        "writeDate": None,
                        "itemCode": None,
                        "itemName": None,
                        "goalPrice": None,
                        "opinionText": None,
                        "opinionType": None,
                    }
                    for offset in range(2)
                ],
            }

    client = ThreePageClient()
    result = await collect_naver_reports(
        client, _FakeRepository(), categories=("company",), size=2
    )

    assert client.list_calls == [("company", 0), ("company", 1), ("company", 2)]
    assert [row["source_report_id"] for row in result.reports] == [
        "300",
        "299",
        "298",
        "297",
        "296",
        "295",
    ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collector_accepts_alphanumeric_code_and_skips_only_invalid_item():
    from app.services.research_reports.naver_collector import collect_naver_reports

    class ItemCodeClient(_FakeClient):
        async def list_reports(self, category: str, *, size: int, index: int):
            self.list_calls.append((category, index))
            items = []
            for nid, item_code in (("200", "0156T0"), ("199", "0156t0"), ("198", None)):
                items.append(
                    {
                        "nid": nid,
                        "title": nid,
                        "content": "",
                        "brokerName": None,
                        "brokerCode": None,
                        "writeDate": None,
                        "itemCode": item_code,
                        "itemName": None,
                        "goalPrice": None,
                        "opinionText": None,
                        "opinionType": None,
                    }
                )
            return {"hasNext": False, "index": index, "items": items}

    client = ItemCodeClient()
    result = await collect_naver_reports(
        client, _FakeRepository(), categories=("company",), size=3
    )

    assert [row["source_report_id"] for row in result.reports] == ["200", "198"]
    assert result.reports[0]["symbol_candidates"][0]["symbol"] == "0156T0"
    assert result.category_errors == {"company:199": "invalid_item_code"}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_rescan_reads_fixed_pages_skips_known_details_and_is_not_truncated():
    from app.services.research_reports.naver_collector import collect_naver_reports

    class RescanClient(_FakeClient):
        async def list_reports(self, category: str, *, size: int, index: int):
            self.list_calls.append((category, index))
            nid = str(200 - index)
            items = [
                {
                    "nid": nid,
                    "title": nid,
                    "content": "",
                    "brokerName": None,
                    "brokerCode": None,
                    "writeDate": None,
                    "itemCode": None,
                    "itemName": None,
                    "goalPrice": None,
                    "opinionText": None,
                    "opinionType": None,
                }
            ]
            if index == 0:
                items.append({**items[0], "nid": "199", "title": "199"})
            return {"hasNext": index < 2, "index": index, "items": items}

    client = RescanClient()
    result = await collect_naver_reports(
        client,
        _FakeRepository({"200"}),
        categories=("company",),
        size=2,
        rescan_pages=3,
    )

    assert client.list_calls == [("company", 0), ("company", 1), ("company", 2)]
    assert client.detail_calls == [
        ("company", "199"),
        ("company", "198"),
    ]
    assert [row["source_report_id"] for row in result.reports] == ["199", "198"]
    assert result.category_truncated == {"company": False}


@pytest.mark.unit
@pytest.mark.parametrize("value", ["0", "51", "nope"])
def test_cli_rescan_pages_invalid_value_is_argparse_error(value):
    from scripts.ingest_naver_research import parse_args

    with pytest.raises(SystemExit) as exc_info:
        parse_args(["--dry-run", "--rescan-pages", value])
    assert exc_info.value.code == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collector_scopes_known_ids_and_deduplication_to_category():
    from app.services.research_reports.naver_collector import collect_naver_reports

    client = _FakeClient()
    repository = _FakeRepository(
        known_by_category={"industry": {"200"}, "company": set()}
    )
    result = await collect_naver_reports(
        client, repository, categories=("industry", "company"), size=2
    )
    assert [row["category"] for row in result.reports] == ["company", "company"]
    assert [row["source_report_id"] for row in result.reports] == ["200", "100"]
    assert result.reports[0]["dedup_key"] == "naver_research:company:200"
    assert result.reports[1]["dedup_key"] == "naver_research:company:100"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collector_skips_nid_repeated_by_offset_page_shift():
    from app.services.research_reports.naver_collector import collect_naver_reports

    class ShiftingClient(_FakeClient):
        async def list_reports(self, category: str, *, size: int, index: int):
            self.list_calls.append((category, index))
            rows = {
                0: ["200", "100"],
                1: ["100", "90"],
            }[index]
            return {
                "hasNext": index == 0,
                "index": index,
                "items": [
                    {
                        "nid": nid,
                        "title": nid,
                        "content": "",
                        "brokerName": None,
                        "brokerCode": None,
                        "writeDate": None,
                        "itemCode": None,
                        "itemName": None,
                        "goalPrice": None,
                        "opinionText": None,
                        "opinionType": None,
                    }
                    for nid in rows
                ],
            }

    client = ShiftingClient()
    result = await collect_naver_reports(
        client, _FakeRepository(), categories=("company",), size=2
    )
    assert [row["source_report_id"] for row in result.reports] == [
        "200",
        "100",
        "90",
    ]
    assert client.detail_calls == [
        ("company", "200"),
        ("company", "100"),
        ("company", "90"),
    ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collector_reports_page_cap_as_truncated_and_logs_warning(
    monkeypatch, caplog
):
    import app.services.research_reports.naver_collector as collector

    class ContinuingClient(_FakeClient):
        async def list_reports(self, category: str, *, size: int, index: int):
            self.list_calls.append((category, index))
            if index:
                return {"hasNext": False, "index": index, "items": []}
            return {
                "hasNext": True,
                "index": index,
                "items": [
                    {
                        "nid": str(200 - index),
                        "title": "report",
                        "content": "",
                        "brokerName": None,
                        "brokerCode": None,
                        "writeDate": None,
                        "itemCode": None,
                        "itemName": None,
                        "goalPrice": None,
                        "opinionText": None,
                        "opinionType": None,
                    }
                ],
            }

    monkeypatch.setattr(collector, "MAX_PAGES_PER_CATEGORY", 1)
    result = await collector.collect_naver_reports(
        ContinuingClient(), _FakeRepository(), categories=("company",), size=1
    )
    assert result.category_truncated == {"company": True}
    assert "reason=page_cap" in caplog.text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collector_discards_partial_category_when_later_detail_fails():
    from app.services.research_reports.naver_collector import collect_naver_reports

    client = _FakeClient(fail_detail={("company", "100")})
    result = await collect_naver_reports(
        client, _FakeRepository(), categories=("company",), size=2
    )
    assert result.category_errors == {"company": "fixture detail failure"}
    assert result.reports == []
    assert result.category_counts == {"company": 0}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collector_reports_failed_category_and_keeps_other_category_rows():
    from app.services.research_reports.naver_collector import collect_naver_reports

    client = _FakeClient(fail={"industry"})
    result = await collect_naver_reports(
        client, _FakeRepository({"100"}), categories=("industry", "company"), size=2
    )
    assert "industry" in result.category_errors
    assert [row["source_report_id"] for row in result.reports] == ["200"]
    assert result.category_counts == {"industry": 0, "company": 1}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_partial_category_failure_still_sends_successful_rows_to_ingestion(
    monkeypatch,
):
    import app.services.research_reports.naver_collector as collector

    observed: dict[str, Any] = {}

    class Repository(_FakeRepository):
        def __init__(self, db):
            super().__init__({"100"})

    async def fake_ingest(db, request):
        observed["categories"] = {row.category for row in request.reports}
        observed["errors"] = request.research_report_ingestion_run.errors
        return object()

    monkeypatch.setattr(collector, "ResearchReportsRepository", Repository)
    monkeypatch.setattr(collector, "ingest_research_reports_v1", fake_ingest)
    result, response = await collector.run_naver_research_ingestion(
        object(),
        _FakeClient(fail={"industry"}),
        categories=("industry", "company"),
        size=2,
    )
    assert response is not None
    assert result.category_errors == {"industry": "fixture category failure"}
    assert observed["categories"] == {"company"}
    assert observed["errors"] == result.category_errors


@pytest.mark.unit
@pytest.mark.asyncio
async def test_http_client_sends_user_agent_refuses_redirects_and_paces_requests():
    from app.services.research_reports.naver_client import (
        USER_AGENT,
        NaverResearchClient,
        NaverResearchError,
    )

    now = [0.0]
    sleeps: list[float] = []
    seen_headers: list[str | None] = []
    statuses = [200, 302]

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("user-agent"))
        status = statuses.pop(0)
        if status == 302:
            return httpx.Response(status, headers={"location": "https://example.test/"})
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "hasNext": False,
                "totalCount": "0",
                "items": [],
                "size": "20",
                "index": "0",
            },
        )

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    client = NaverResearchClient(http, sleep=sleep, monotonic=lambda: now[0])
    assert (await client.list_reports("company"))["items"] == []
    with pytest.raises(NaverResearchError, match="redirect_refused"):
        await client.list_reports("company")
    assert seen_headers == [USER_AGENT, USER_AGENT]
    assert sleeps == [0.5]
    await http.aclose()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cli_dry_run_collects_metadata_without_opening_database(
    monkeypatch, capsys
):
    import app.services.research_reports.naver_collector as collector
    import scripts.ingest_naver_research as cli

    client = _FakeClient()
    observed_rescan_pages: list[int | None] = []

    class Client:
        def __new__(cls):
            return client

    async def no_database_collection(got_client, repository, *, rescan_pages=None):
        assert got_client is client
        assert isinstance(repository, cli._EmptyRepository)
        observed_rescan_pages.append(rescan_pages)
        from app.services.research_reports.naver_collector import CollectionResult

        return CollectionResult(
            reports=[], category_errors={}, category_counts={"company": 0}
        )

    monkeypatch.setattr(cli, "NaverResearchClient", Client)
    monkeypatch.setattr(collector, "collect_naver_reports", no_database_collection)
    assert await cli.main_async(["--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    assert await cli.main_async(["--dry-run", "--rescan-pages", "3"]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    assert observed_rescan_pages == [None, 3]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cli_returns_one_when_a_single_item_mapping_error_is_recorded(
    monkeypatch, capsys
):
    import app.services.research_reports.naver_collector as collector
    import scripts.ingest_naver_research as cli
    from app.services.research_reports.naver_collector import CollectionResult

    class Client:
        async def aclose(self):
            return None

    async def item_error(got_client, repository, *, rescan_pages=None):
        return CollectionResult(
            reports=[],
            category_errors={"company:199": "invalid_item_code"},
            category_counts={"company": 0},
            category_truncated={"company": False},
        )

    monkeypatch.setattr(cli, "NaverResearchClient", Client)
    monkeypatch.setattr(collector, "collect_naver_reports", item_error)
    assert await cli.main_async(["--dry-run"]) == 1
    assert json.loads(capsys.readouterr().out)["category_errors"] == {
        "company:199": "invalid_item_code"
    }


@pytest.mark.unit
def test_decimal_conversion_preserves_source_precision_and_absence_reason():
    from app.services.research_reports.naver_collector import _decimal_text

    value, reason = _decimal_text("123450.6700")
    assert Decimal(value) == Decimal("123450.6700")
    assert value == "123450.6700"
    assert reason is None
    assert _decimal_text(None) == (None, "not_provided")


FLAT_FIXTURES = Path(__file__).parents[2] / "fixtures" / "naver_research" / "2026-11-27"
FLAT_DETAIL_FILES = {
    "company": "98510",
    "industry": "47246",
    "market": "38309",
    "invest": "40964",
    "economy": "14065",
}
FLAT_DETAIL_NIDS = dict.fromkeys(FLAT_DETAIL_FILES, "7249001")


def _flat_detail(category: str) -> dict[str, Any]:
    return json.loads(
        (
            FLAT_FIXTURES / f"detail-{category}-{FLAT_DETAIL_FILES[category]}.json"
        ).read_text(encoding="utf-8")
    )


def _flat_list_item(category: str) -> dict[str, Any]:
    from app.services.research_reports.naver_client import parse_list_response

    page = json.loads(
        (FLAT_FIXTURES / f"list-{category}-0.json").read_text(encoding="utf-8")
    )
    return parse_list_response(page, requested_index=0)["items"][0]


@pytest.mark.unit
def test_flat_company_detail_maps_target_price_opinion_pdf_url_and_name():
    from app.schemas.research_reports import ResearchReportPayloadV1
    from app.services.research_reports.naver_client import parse_detail_response
    from app.services.research_reports.naver_collector import map_report

    raw = _flat_detail("company")
    detail = parse_detail_response(raw, expected_nid="7249001")
    assert detail["attachUrl"] == raw["attachUrl"]
    report = ResearchReportPayloadV1.model_validate(
        map_report("company", _flat_list_item("company"), detail)
    )
    symbol = report.symbol_candidates[0]
    assert symbol.symbol == "724900"
    assert symbol.goal_price == "12345"
    assert symbol.goal_price_reason is None
    assert symbol.opinion == "가상 의견입니다."
    assert symbol.opinion_type == "buy"
    assert report.detail.title == "가상 의견입니다."
    assert report.pdf.url == raw["attachUrl"]
    assert report.pdf.filename == raw["attachName"]


@pytest.mark.unit
@pytest.mark.parametrize("category", ["industry", "market", "invest", "economy"])
def test_flat_details_without_target_or_opinion_keep_those_fields_null(category):
    from app.schemas.research_reports import ResearchReportPayloadV1
    from app.services.research_reports.naver_client import parse_detail_response
    from app.services.research_reports.naver_collector import map_report

    raw = _flat_detail(category)
    assert "goalPrice" not in raw and "opinionText" not in raw
    detail = parse_detail_response(raw, expected_nid=FLAT_DETAIL_NIDS[category])
    assert detail.get("goalPrice") is None
    report = ResearchReportPayloadV1.model_validate(
        map_report(category, _flat_list_item(category), detail)
    )
    assert report.detail.title is None
    assert report.detail.subtitle == "goal_price_reason=not_provided"
    assert all(row.goal_price is None for row in report.symbol_candidates)
    assert report.pdf.url == raw["attachUrl"]


@pytest.mark.unit
def test_detail_parser_still_rejects_nid_mismatch_non_object_and_unknown_shapes():
    from app.services.research_reports.naver_client import (
        NaverResearchError,
        parse_detail_response,
    )

    raw = _flat_detail("company")
    with pytest.raises(NaverResearchError, match="detail_nid_mismatch"):
        parse_detail_response(raw, expected_nid="1")
    with pytest.raises(NaverResearchError, match="invalid_detail_response"):
        parse_detail_response([raw], expected_nid="7249001")
    with pytest.raises(NaverResearchError, match="invalid_detail_response"):
        parse_detail_response(
            {"researchContent": "not-an-object"}, expected_nid="7249001"
        )
    with pytest.raises(NaverResearchError, match="invalid_detail_response"):
        parse_detail_response({"title": "no nid anywhere"}, expected_nid="7249001")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recorded_flat_fixtures_map_all_five_categories_through_the_client():
    import httpx

    from app.schemas.research_reports import ResearchReportPayloadV1
    from app.services.research_reports.naver_client import (
        BASE_URL,
        CATEGORIES,
        NaverResearchClient,
    )
    from app.services.research_reports.naver_collector import collect_naver_reports

    def handler(request: httpx.Request) -> httpx.Response:
        tail = request.url.path.split("/researches/v2/", 1)[1]
        category, _, nid = tail.partition("/")
        if nid:
            assert nid == FLAT_DETAIL_NIDS[category]
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json=_flat_detail(category),
            )
        if request.url.params.get("index") == "0":
            page = json.loads(
                (FLAT_FIXTURES / f"list-{category}-0.json").read_text(encoding="utf-8")
            )
        else:
            page = {
                "hasNext": False,
                "items": [],
                "index": 1,
                "size": "20",
                "totalCount": "0",
            }
        return httpx.Response(
            200, headers={"content-type": "application/json"}, json=page
        )

    now = [0.0]

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = NaverResearchClient(http, sleep=sleep, monotonic=lambda: now[0])
    result = await collect_naver_reports(
        client, _FakeRepository(), categories=CATEGORIES, size=20
    )
    await http.aclose()
    assert BASE_URL.endswith("/researches/v2")
    assert result.category_errors == {}
    assert result.category_counts == dict.fromkeys(CATEGORIES, 1)
    assert {row["category"] for row in result.reports} == set(CATEGORIES)
    for row in result.reports:
        ResearchReportPayloadV1.model_validate(row)
