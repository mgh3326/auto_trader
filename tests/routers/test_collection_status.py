"""The collection-status HTTP contract, using isolated storage doubles."""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.main import app
from app.routers import collection_status as route
from app.services import collection_status as status
from app.services.collection_usage import kind_last_hit_key, minute_request_stats_key

pytestmark = pytest.mark.unit
PATH = "/trading/api/collection-status"
TOKEN = "test-status-token"
HEADER = "X-Collection-Status-Token"
NOW = datetime(2026, 12, 4, 1, tzinfo=UTC)


def test_collection_status_token_is_filtered_from_public_access_log():
    config = Path("Caddyfile").read_text()
    access_log = config.split("# Access logs for this site", 1)[1]
    filters = access_log.split("format filter {", 1)[1].split("}", 1)[0]
    assert "wrap json" in filters
    assert re.search(rf"request>headers>{HEADER} delete", filters)


def test_collection_registry_matches_inventory():
    doc = Path("docs/research/collection-usage-inventory-2026-12-04.md")
    expected = {}
    for line in doc.read_text().splitlines():
        match = re.match(r"\| `([^`]+\.yaml)` 설치:L(\d+)", line)
        if match is None:
            continue
        job, installed_line = match.groups()
        _, cron, outputs, _, verdict, _ = line.strip("| ").split(" | ")
        expected[job] = (
            int(installed_line),
            re.findall(r"`([^`]+)`", cron),
            outputs,
            "RETIRE-candidate" if verdict == "RETIRE" else verdict,
        )

    collectors = status.load_registry().collectors
    assert len(collectors) == 111
    assert len(expected) == 108
    assert {
        c.job: (c.inventory_line, c.cadence, c.outputs, c.verdict)
        for c in collectors
        if c.inventory_line is not None
    } == expected
    for collector in collectors:
        assert set(collector.usage_keys) <= {c.kind for c in collector.consumers}
        assert len(set(collector.tables)) == len(collector.tables)
        assert collector.output_location.tables == [
            table.name for table in collector.tables
        ]
    assert {
        c.job.removesuffix(".yaml") for c in collectors if c.relocation == "desktop"
    } == {
        "at-rsi-5m",
        "at-upbit-intraday-shadow",
        "at-upbit-squeeze-shadow",
        "at-upbit-exec-candidates",
        "at-naver-disclosures",
        "at-kr-news-timing",
        "at-crypto-notices",
        "at-kr-swing-record",
        "at-kr-swing-label",
    }
    retired = [c for c in collectors if c.relocation == "retired"]
    assert len(retired) == 28
    assert all(c.run_host == "oci" for c in retired)
    assert {c.job for c in retired if c.inventory_line is None} == {
        "at-ats-toss-check.yaml",
        "at-tv-screener-kr-0915.yaml",
        "at-us-pre-screener-1835.yaml",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "token", "supplied", "code"),
    [
        (False, TOKEN, TOKEN, 404),
        (True, "", TOKEN, 403),
        (True, TOKEN, "", 401),
        (True, TOKEN, "wrong", 401),
    ],
)
async def test_collection_status_machine_gate(
    monkeypatch, enabled, token, supplied, code
):
    monkeypatch.setattr(settings, "COLLECTION_STATUS_ENABLED", enabled)
    monkeypatch.setattr(settings, "COLLECTION_STATUS_TOKEN", token)
    projection = AsyncMock()
    monkeypatch.setattr(route, "collection_status", projection)
    async with AsyncClient(
        transport=ASGITransport(app=app, root_path="/public"), base_url="https://test"
    ) as client:
        response = await client.get(
            "/public" + PATH,
            headers={HEADER: supplied, "Cookie": "session=browser-session"},
        )
    assert response.status_code == code
    projection.assert_not_awaited()


@pytest.mark.asyncio
async def test_collection_status_partial_response(monkeypatch):
    monkeypatch.setattr(settings, "COLLECTION_STATUS_ENABLED", True)
    monkeypatch.setattr(settings, "COLLECTION_STATUS_TOKEN", TOKEN)
    monkeypatch.setattr(route, "datetime", SimpleNamespace(now=lambda _: NOW))
    observed = NOW - timedelta(seconds=30)

    async def get(key):
        if key == kind_last_hit_key("strategy", "kr_candles_1m"):
            return observed.isoformat()
        if key == minute_request_stats_key("kr", NOW.date().isoformat()):
            return json.dumps(
                {"count": 10, "filled": 8, "failed": 1, "latency": {5000: 5, 10000: 3}}
            )
        if key == minute_request_stats_key("us", NOW.date().isoformat()):
            raise TimeoutError
        return None

    monkeypatch.setattr(status, "collection_usage_get", get)

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def execute(self, query, params=None):
            sql = str(query)
            assert sql.lstrip().startswith("SELECT")
            if params is None:
                assert "statement_timeout" in sql
                return None
            if "research.kr_auction_observations" in sql:
                raise TimeoutError
            if "research.kr_candles_1m" in sql:
                latest = observed
            elif "research.us_candles_1m" in sql:
                latest = NOW - timedelta(days=2)
            else:
                latest = None
            return SimpleNamespace(
                one=lambda: SimpleNamespace(
                    latest=latest,
                    rows_1d=int(latest == observed),
                    rows_7d=int(latest is not None),
                )
            )

    monkeypatch.setattr(status, "AsyncSessionLocal", Session)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        response = await client.get(PATH, headers={HEADER: TOKEN})

    assert response.status_code == 200
    collectors = {c["job"]: c for c in response.json()["collectors"]}
    kr = collectors["at-session-minutes-kr.yaml"]
    us = collectors["at-session-minutes-us.yaml"]
    warnings = collectors["at-batch1-toss-warnings.yaml"]
    rsi = collectors["at-rsi-5m.yaml"]
    assert kr["verdict"] == "KEEP"
    assert (
        kr["run_count"] is None and kr["run_count_reason"] == "scheduler_not_observed"
    )
    assert kr["last_use"]["board"]["state"] == "unverified"
    assert kr["last_use"]["strategy"] == {
        "state": "observed",
        "last_used_at": "2026-12-04T00:59:30Z",
        "reason": None,
    }
    assert any(c["kind"] == "board" and c["evidence_path"] for c in kr["consumers"])
    assert kr["tables"][0]["freshness"] == "fresh"
    assert kr["tables"][0]["rows_1d"] == kr["tables"][0]["rows_7d"] == 1
    assert kr["tables"][1]["reason"] == "table_read_unavailable"
    assert us["tables"][0]["freshness"] == "late"
    assert rsi["tables"][0]["freshness"] == "missing"
    assert warnings["tables"][0]["reason"] == "receipt_clock_unavailable"
    assert kr["on_demand"] == {
        "window": "utc_day",
        "date": "2026-12-04",
        "count": 10,
        "filled": 8,
        "failed": 1,
        "p50_latency_ms": 5000,
        "p95_latency_ms": 10000,
        "reason": None,
    }
    assert us["on_demand"]["reason"] == "request_stats_unavailable"
    assert rsi["run_host"] == rsi["relocation"] == "desktop"
    assert rsi["canonical"] == "db" and rsi["db_reflected"] == "yes"
    assert rsi["output_location"]["tables"] == ["research.kr_rsi_5m"]
    assert rsi["read_verified"] == "strategy"
    assert us["daily_write_volume"] == {"value": 0, "unit": "rows/day", "reason": None}
    assert kr["daily_write_volume"]["reason"] == "table_volume_unverified"
    assert warnings["relocation"] == "retired"
    assert warnings["read_verified"] == "unverified"
    file_job = collectors["data-plane-kr.yaml"]
    assert file_job["canonical"] == "file" and file_job["db_reflected"] == "no"
    assert file_job["output_location"]["files"]
    assert file_job["daily_write_volume"] == {
        "value": None,
        "unit": "bytes/day",
        "reason": "file_volume_unverified",
    }
    assert file_job["retention"] == {"days": None, "reason": "retention_unverified"}
