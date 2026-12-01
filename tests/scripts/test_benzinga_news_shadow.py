"""hk 6395: benzinga_news_shadow CLI tests (no network, no DB)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

import scripts.benzinga_news_shadow as cli
from app.services import benzinga_news as bz
from app.services import finnhub_news as fn
from app.services import saveticker_news_shadow as st

REPO_ROOT = Path(__file__).resolve().parents[2]
SAVETICKER_FIXTURES = REPO_ROOT / "tests/fixtures/news-shadow/saveticker"


def _enable(monkeypatch: pytest.MonkeyPatch, key: str = "TEST-KEY") -> None:
    monkeypatch.setenv(bz.SHADOW_ENABLED_ENV, "true")
    monkeypatch.setenv(bz.API_KEY_ENV, key)


class _TickClock:
    """Deterministic clock: each now() is one second later."""

    def __init__(self) -> None:
        self.calls = 0

    def now(self, tz=None):  # noqa: ANN001, ANN202
        self.calls += 1
        return datetime(2025, 11, 25, 14, 0, self.calls, tzinfo=UTC)


def test_gate_off_exits_without_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    monkeypatch.delenv(bz.SHADOW_ENABLED_ENV, raising=False)
    monkeypatch.delenv(bz.API_KEY_ENV, raising=False)

    async def _boom(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("network call made while gated off")

    monkeypatch.setattr(bz, "fetch_benzinga_news", _boom)
    code = cli.main(
        [
            "poll",
            "--skip-kis",
            "--symbols",
            "NVDA",
            "--out-dir",
            str(tmp_path),
            "--poll-id",
            "p-gate",
        ]
    )
    assert code == 2
    assert list(tmp_path.iterdir()) == []


def test_out_dir_inside_repo_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _enable(monkeypatch)

    async def _boom(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("network call made for refused out-dir")

    monkeypatch.setattr(bz, "fetch_benzinga_news", _boom)
    code = cli.main(
        [
            "poll",
            "--skip-kis",
            "--symbols",
            "NVDA",
            "--out-dir",
            "docs",
            "--poll-id",
            "p-refuse",
        ]
    )
    assert code == 2
    assert "outside the repo" in capsys.readouterr().err


def test_poll_id_traversal_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    _enable(monkeypatch)

    async def _boom(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("network call made for refused poll-id")

    monkeypatch.setattr(bz, "fetch_benzinga_news", _boom)
    for bad in ("../evil", "/abs/path", "a/b"):
        code = cli.main(
            [
                "poll",
                "--skip-kis",
                "--symbols",
                "NVDA",
                "--out-dir",
                str(tmp_path),
                "--poll-id",
                bad,
            ]
        )
        assert code == 2
        assert "[A-Za-z0-9._-]+" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def _benzinga_item(title: str, url: str) -> dict:
    return {
        "id": 1,
        "title": title,
        "url": url,
        "created": "Tue, 25 Nov 2025 09:30:00 -0400",
        "updated": "Tue, 25 Nov 2025 09:30:00 -0400",
        "stocks": ["NVDA"],
        "channels": ["News"],
    }


def test_poll_writes_append_only_jsonl(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    _enable(monkeypatch)

    async def _fake_fetch(ticker, **kwargs):
        return [
            bz.normalize_record(
                _benzinga_item(f"{ticker} story", f"https://x.com/{ticker.lower()}"),
                poll_id=kwargs["poll_id"],
                first_received_at=kwargs["now"],
            )
        ]

    monkeypatch.setattr(bz, "fetch_benzinga_news", _fake_fetch)
    out_dir = tmp_path / "shadow"
    argv = [
        "poll",
        "--skip-kis",
        "--symbols",
        "NVDA",
        "--out-dir",
        str(out_dir),
        "--poll-id",
        "p1",
        "--skip-finnhub",
    ]
    assert cli.main(argv) == 0
    assert cli.main(argv) == 0  # second run appends
    rows = [
        json.loads(line)
        for line in (out_dir / "p1.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    articles = [r for r in rows if r.get("record_type") == "article"]
    statuses = [r for r in rows if r.get("record_type") == "poll_status"]
    frames = [
        r for r in rows if r.get("record_type") in ("poll_header", "poll_completion")
    ]
    # Two runs x two request params per symbol.
    assert len(articles) == 4
    assert articles[0]["created_utc"] == "2025-11-25T13:30:00+00:00"
    assert articles[0]["poll_id"] == "p1"
    assert articles[0]["query_symbol"] == "NVDA"
    assert [a["query_param"] for a in articles] == [
        "primaryTickers",
        "tickers",
        "primaryTickers",
        "tickers",
    ]
    assert all(s["status"] == "ok" and s["source"] == "benzinga" for s in statuses)
    assert sorted(s["query_param"] for s in statuses) == [
        "primaryTickers",
        "primaryTickers",
        "tickers",
        "tickers",
    ]
    assert len(statuses) == 4
    assert [f["record_type"] for f in frames] == [
        "poll_header",
        "poll_completion",
        "poll_header",
        "poll_completion",
    ]
    assert frames[0]["symbols"] == ["NVDA"]
    assert frames[1]["symbols_completed"] == ["NVDA"]
    # hk 7092: each invocation carries its own attempt id; a reused --poll-id
    # cannot borrow a previous run's completion record.
    assert frames[0]["attempt_id"] == frames[1]["attempt_id"]
    assert frames[2]["attempt_id"] == frames[3]["attempt_id"]
    assert frames[0]["attempt_id"] != frames[2]["attempt_id"]
    assert "TEST-KEY" not in (out_dir / "p1.jsonl").read_text(encoding="utf-8")


def test_poll_stamps_each_source_after_its_own_response(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    """One shared `now` per symbol would freeze latency at exactly 0.0."""
    _enable(monkeypatch)
    monkeypatch.setattr(cli, "datetime", _TickClock())

    async def _fake_fetch(ticker, **kwargs):
        return [
            bz.normalize_record(
                _benzinga_item("B story", "https://x.com/b"),
                poll_id=kwargs["poll_id"],
                first_received_at=kwargs["now"],
            )
        ]

    async def _fake_finnhub(symbol, market, limit):
        return {
            "news": [
                {
                    "title": "F story",
                    "url": "https://f.io/1",
                    "source": "Finnhub",
                    "datetime": "2025-11-25T14:00:00",
                    "summary": "s",
                }
            ]
        }

    monkeypatch.setattr(bz, "fetch_benzinga_news", _fake_fetch)
    import app.services.finnhub_news as finnhub_news

    monkeypatch.setattr(finnhub_news, "fetch_news_finnhub", _fake_finnhub)
    code = cli.main(
        [
            "poll",
            "--skip-kis",
            "--symbols",
            "NVDA",
            "--out-dir",
            str(tmp_path),
            "--poll-id",
            "p-stamp",
        ]
    )
    assert code == 0
    rows = [
        json.loads(line)
        for line in (tmp_path / "p-stamp.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    articles = {r["source"]: r for r in rows if r.get("record_type") == "article"}
    assert set(articles) == {"benzinga", "finnhub"}
    ben_seen = articles["benzinga"]["first_received_at"]
    fin_seen = articles["finnhub"]["first_received_at"]
    assert ben_seen != fin_seen
    assert ben_seen < fin_seen  # Benzinga is polled first in the pass


def test_poll_explicit_zero_counts(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    """A symbol with no coverage is recorded as an explicit zero (the
    tickers=NVDA anomaly), not as silence."""

    _enable(monkeypatch)

    async def _empty(ticker, **kwargs):
        return []

    monkeypatch.setattr(bz, "fetch_benzinga_news", _empty)
    code = cli.main(
        [
            "poll",
            "--skip-kis",
            "--symbols",
            "NVDA",
            "--out-dir",
            str(tmp_path),
            "--poll-id",
            "p-zero",
            "--skip-finnhub",
        ]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["counts"] == {
        "NVDA": {"benzinga": 0, "benzinga_tickers": 0, "finnhub": 0}
    }


def test_poll_error_writes_status_and_exits_nonzero(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    """A total Benzinga outage must not look like a clean collection —
    even when Finnhub still returns rows."""
    _enable(monkeypatch)

    async def _boom(ticker, **kwargs):
        raise bz.BenzingaNewsHTTPError("benzinga news HTTP 401", status_code=401)

    async def _fake_finnhub(symbol, market, limit):
        return {
            "news": [
                {
                    "title": "F story",
                    "url": "https://f.io/1",
                    "source": "Finnhub",
                    "datetime": "2025-11-25T14:00:00",
                    "summary": "s",
                }
            ]
        }

    monkeypatch.setattr(bz, "fetch_benzinga_news", _boom)
    import app.services.finnhub_news as finnhub_news

    monkeypatch.setattr(finnhub_news, "fetch_news_finnhub", _fake_finnhub)
    code = cli.main(
        [
            "poll",
            "--skip-kis",
            "--symbols",
            "NVDA",
            "--out-dir",
            str(tmp_path),
            "--poll-id",
            "p-err",
        ]
    )
    assert code == 1
    rows = [
        json.loads(line)
        for line in (tmp_path / "p-err.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    by_source = {}
    for row in rows:
        by_source.setdefault((row.get("record_type"), row.get("source")), []).append(
            row
        )
    assert by_source[("poll_status", "benzinga")][0]["status"] == "error"
    assert by_source[("poll_status", "benzinga")][0]["count"] == 0
    assert by_source[("article", "finnhub")][0]["title"] == "F story"


def test_poll_filters_finnhub_to_requested_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    """--date-from/--date-to narrow the Finnhub side too, not just Benzinga."""
    _enable(monkeypatch)

    async def _empty(ticker, **kwargs):
        return []

    async def _fake_finnhub(symbol, market, limit):
        return {
            "news": [
                {
                    "title": "in window",
                    "url": "https://f.io/in",
                    "source": "Finnhub",
                    "datetime": "2025-11-25T14:00:00",
                    "summary": "s",
                },
                {
                    "title": "too old",
                    "url": "https://f.io/old",
                    "source": "Finnhub",
                    "datetime": "2025-11-20T14:00:00",
                    "summary": "s",
                },
            ]
        }

    monkeypatch.setattr(bz, "fetch_benzinga_news", _empty)
    import app.services.finnhub_news as finnhub_news

    monkeypatch.setattr(finnhub_news, "fetch_news_finnhub", _fake_finnhub)
    code = cli.main(
        [
            "poll",
            "--skip-kis",
            "--symbols",
            "NVDA",
            "--out-dir",
            str(tmp_path),
            "--poll-id",
            "p-win",
            "--date-from",
            "2025-11-25",
            "--date-to",
            "2025-11-25",
        ]
    )
    assert code == 0
    rows = [
        json.loads(line)
        for line in (tmp_path / "p-win.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    articles = [r for r in rows if r.get("record_type") == "article"]
    assert [a["title"] for a in articles] == ["in window"]


def _write(path, rows) -> None:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_summary_reports_overlap_unique_latency(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    _enable(monkeypatch)
    rows = [
        {
            "record_type": "article",
            "source": "benzinga",
            "provider_id": "1",
            "url": "https://x.com/a?x=1",
            "title": "Shared",
            "query_symbol": "NVDA",
            "poll_id": "p9",
            "first_received_at": "2025-11-25T14:00:20+00:00",
        },
        {
            "record_type": "article",
            "source": "benzinga",
            "provider_id": "2",
            "url": "https://x.com/b-only",
            "title": "B only",
            "query_symbol": "NVDA",
            "poll_id": "p9",
            "first_received_at": "2025-11-25T14:00:20+00:00",
        },
        {
            "record_type": "article",
            "source": "finnhub",
            "provider_id": "https://x.com/a",
            "url": "https://x.com/a",
            "title": "Shared",
            "query_symbol": "NVDA",
            "poll_id": "p9",
            "first_received_at": "2025-11-25T14:00:00+00:00",
        },
    ]
    path = tmp_path / "p9.jsonl"
    _write(path, rows)
    assert cli.main(["summary", "--input", str(path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["inputs"] == [str(path)]
    assert summary["overlap_articles"] == 1
    assert summary["benzinga_unique"] == 1
    assert summary["finnhub_unique"] == 0
    assert summary["latency_seconds"]["min"] == 20.0


def test_summary_reads_several_files_and_reports_unreliable_cells(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    _enable(monkeypatch)
    good = [
        {
            "record_type": "article",
            "source": "benzinga",
            "provider_id": "1",
            "url": "https://x.com/a",
            "title": "Shared",
            "query_symbol": "NVDA",
            "poll_id": "p1",
            "first_received_at": "2025-11-25T14:00:10+00:00",
        },
        {
            "record_type": "article",
            "source": "finnhub",
            "provider_id": "https://x.com/a",
            "url": "https://x.com/a",
            "title": "Shared",
            "query_symbol": "NVDA",
            "poll_id": "p1",
            "first_received_at": "2025-11-25T14:00:00+00:00",
        },
    ]
    bad = [
        {
            "record_type": "article",
            "source": "finnhub",
            "provider_id": "https://y.com/lonely",
            "url": "https://y.com/lonely",
            "title": "Lonely",
            "query_symbol": "AMD",
            "poll_id": "p1",
            "first_received_at": "2025-11-25T14:00:00+00:00",
        },
        {
            "record_type": "poll_status",
            "source": "benzinga",
            "query_symbol": "AMD",
            "poll_id": "p1",
            "status": "error",
            "count": 0,
            "error_class": "BenzingaNewsHTTPError",
            "first_received_at": "2025-11-25T14:00:00+00:00",
        },
    ]
    _write(tmp_path / "a.jsonl", good)
    _write(tmp_path / "b.jsonl", bad)
    assert (
        cli.main(
            ["summary", "--input", str(tmp_path / "a.jsonl"), str(tmp_path / "b.jsonl")]
        )
        == 0
    )
    summary = json.loads(capsys.readouterr().out)
    assert summary["overlap_articles"] == 1
    # The failed AMD cell is reported, not counted as Finnhub-only coverage.
    assert summary["unreliable_symbol_polls"] == [{"poll_id": "p1", "symbol": "AMD"}]
    assert summary["finnhub_unique"] == 0
    assert summary["excluded_unreliable_articles"] == {"benzinga": 0, "finnhub": 1}
    # A directory input reads every *.jsonl inside it.
    assert cli.main(["summary", "--input", str(tmp_path)]) == 0
    again = json.loads(capsys.readouterr().out)
    assert again["inputs"] == [str(tmp_path / "a.jsonl"), str(tmp_path / "b.jsonl")]
    assert again["overlap_articles"] == 1


def test_poll_queries_both_params_and_records_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    """Acceptance 1: primaryTickers + tickers are queried and recorded separately."""
    _enable(monkeypatch)
    seen_params: list[str] = []

    async def _fake_fetch(ticker, **kwargs):
        param = kwargs["ticker_param"]
        seen_params.append(param)
        return [
            bz.normalize_record(
                _benzinga_item(f"{ticker} {param}", f"https://x.com/{ticker}-{param}"),
                poll_id=kwargs["poll_id"],
                first_received_at=kwargs["now"],
            )
        ]

    monkeypatch.setattr(bz, "fetch_benzinga_news", _fake_fetch)
    code = cli.main(
        [
            "poll",
            "--skip-kis",
            "--symbols",
            "NVDA",
            "--out-dir",
            str(tmp_path),
            "--poll-id",
            "p-params",
            "--skip-finnhub",
        ]
    )
    assert code == 0
    assert seen_params == ["primaryTickers", "tickers"]
    report = json.loads(capsys.readouterr().out)
    assert report["counts"] == {
        "NVDA": {"benzinga": 1, "benzinga_tickers": 1, "finnhub": 0}
    }
    rows = [
        json.loads(line)
        for line in (tmp_path / "p-params.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    articles = [r for r in rows if r.get("record_type") == "article"]
    statuses = [r for r in rows if r.get("record_type") == "poll_status"]
    assert sorted({a["query_param"] for a in articles}) == [
        "primaryTickers",
        "tickers",
    ]
    assert {a["title"] for a in articles} == {
        "NVDA primaryTickers",
        "NVDA tickers",
    }
    assert sorted(s["query_param"] for s in statuses) == [
        "primaryTickers",
        "tickers",
    ]


def test_summary_reports_killed_poll_as_unreliable(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    """Acceptance 2: a poll with a header but no completion record is unreliable."""
    _enable(monkeypatch)
    _write(
        tmp_path / "killed.jsonl",
        [
            {
                "record_type": "poll_header",
                "poll_id": "p-killed",
                "symbols": ["NVDA"],
                "started_at": "2025-11-25T14:00:00+00:00",
            },
        ],
    )
    assert cli.main(["summary", "--input", str(tmp_path / "killed.jsonl")]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["incomplete_polls"] == [
        {
            "poll_id": "p-killed",
            "reason": "no_completion_record",
            "symbols": ["NVDA"],
        }
    ]
    assert summary["unreliable_symbol_polls"] == [
        {"poll_id": "p-killed", "symbol": "NVDA"}
    ]


def test_saveticker_real_capture_normalizes_engagement_and_symbols() -> None:
    payload = json.loads((SAVETICKER_FIXTURES / "real-capture-search.json").read_text())
    rows, malformed = st.normalize_envelope(payload)
    assert malformed == 0
    assert rows
    item = rows[0]
    assert item["provider_id"] == "news_279884"
    assert item["source"] == "saveticker"
    assert item["created_raw"].endswith("Z")
    assert item["created_utc"].endswith("+00:00")
    assert item["source_created_raw"] == "2026-11-26T01:10:16.782298+00:00"
    assert item["source_created_utc"] == "2026-11-26T01:10:16.782298+00:00"
    assert item["symbols"] == ["DIS"]
    assert any(row["labels"] == ["시황/분석"] for row in rows)
    assert item["view_count"] == 23
    assert item["comment_count"] == 0
    assert item["like_count"] == 0
    assert item["vote_count"] == 0
    assert item["raw_item"]["translations"]
    tag_only = st.normalize_item(
        {
            "id": "tag-only-us",
            "title": "US 티커 태그 기사",
            "created_at": "2026-11-26T00:00:00Z",
            "tag_names": ["$NVDA", "속보"],
            "tickers": [],
        }
    )
    assert tag_only is not None
    assert tag_only["symbols"] == ["NVDA"]


def test_saveticker_kr_etf_tickers_remain_unmatched() -> None:
    payload = json.loads((SAVETICKER_FIXTURES / "real-capture-top.json").read_text())
    rows, malformed = st.normalize_envelope({"news_list": payload["items"]})
    assert malformed == 5
    assert all(".KR" not in symbol for row in rows for symbol in row["symbols"])
    label_only = st.normalize_item(
        {
            "id": "kr-label-only",
            "title": "국내 시장 기사",
            "created_at": "2026-11-26T00:00:00Z",
            "tag_names": ["시황/분석"],
            "tickers": [],
        }
    )
    assert label_only is not None
    assert label_only["symbols"] == []
    article, _attention = cli._saveticker_article_rows(
        [label_only],
        poll_id="p-kr-unmatched",
        observed_at=datetime(2026, 11, 26, tzinfo=UTC),
        polled_symbols=["NVDA"],
        query_param="search",
    )
    assert article[0]["symbol"] is None


def test_saveticker_malformed_items_are_counted_and_dropped() -> None:
    valid = {
        "id": "n1",
        "title": "제목",
        "created_at": "2026-11-26T00:00:00Z",
        "unknown_provider_field": {"kept": True},
    }
    rows, malformed = st.normalize_envelope({"news_list": [valid, {"id": "bad"}, None]})
    assert malformed == 2
    assert rows[0]["raw_item"]["unknown_provider_field"] == {"kept": True}
    malformed_rows, malformed_count = st.normalize_envelope(
        {"news_list": [{**valid, "view_count": "10"}]}
    )
    assert malformed_rows == []
    assert malformed_count == 1


@pytest.mark.asyncio
async def test_saveticker_client_uses_user_agent_and_refuses_redirects() -> None:
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(302, headers={"Location": "/redirected"})

    http_client = httpx.AsyncClient(
        base_url=st.BASE_URL, transport=httpx.MockTransport(handler)
    )
    client = st.SaveTickerClient(client=http_client, min_interval_s=0)
    with pytest.raises(st.SaveTickerError, match="HTTPStatusError"):
        async with client:
            await client.news_page(1, 5)
    assert len(requests) == 1
    assert requests[0].headers["user-agent"] == st.USER_AGENT
    await http_client.aclose()


@pytest.mark.asyncio
async def test_saveticker_client_uses_search_and_view_count_sort_parameters() -> None:
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"news_list": [], "total_count": 0, "page": 1, "page_size": 50},
        )

    http_client = httpx.AsyncClient(
        base_url=st.BASE_URL, transport=httpx.MockTransport(handler)
    )
    async with st.SaveTickerClient(client=http_client, min_interval_s=0) as client:
        await client.search_page("NVDA", 1, 5)
        await client.news_page(1, 50, sort="view_count_desc")
    assert requests[0].url.path == "/api/search"
    assert dict(requests[0].url.params) == {
        "search": "NVDA",
        "page": "1",
        "page_size": "5",
    }
    assert requests[1].url.path == "/api/news"
    assert dict(requests[1].url.params) == {
        "page": "1",
        "page_size": "50",
        "sort": "view_count_desc",
    }
    await http_client.aclose()


@pytest.mark.asyncio
async def test_saveticker_search_caps_page_size_but_news_keeps_it() -> None:
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"news_list": [], "total_count": 0, "page": 1, "page_size": 20},
        )

    http_client = httpx.AsyncClient(
        base_url=st.BASE_URL, transport=httpx.MockTransport(handler)
    )
    async with st.SaveTickerClient(client=http_client, min_interval_s=0) as client:
        await client.search_page("NVDA", 1, 50)
        await client.news_page(1, 50)
    assert requests[0].url.path == "/api/search"
    assert requests[0].url.params["page_size"] == "20"
    assert requests[1].url.path == "/api/news"
    assert requests[1].url.params["page_size"] == "50"
    assert st.effective_search_page_size(50) == 20
    assert st.effective_search_page_size(5) == 5
    await http_client.aclose()


@pytest.mark.asyncio
async def test_saveticker_http_error_message_carries_status_only() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            headers={"content-type": "application/json"},
            json={"detail": [{"msg": "secret body text", "loc": ["query"]}]},
        )

    http_client = httpx.AsyncClient(
        base_url=st.BASE_URL, transport=httpx.MockTransport(handler)
    )
    client = st.SaveTickerClient(client=http_client, min_interval_s=0)
    with pytest.raises(st.SaveTickerError) as excinfo:
        async with client:
            await client.search_page("NVDA", 1, 20)
    assert str(excinfo.value) == "HTTPStatusError:422"
    assert "secret body text" not in str(excinfo.value)
    await http_client.aclose()


def test_saveticker_attention_row_is_once_per_provider_item() -> None:
    item = st.normalize_item(
        {
            "id": "news-1",
            "title": "한글 제목",
            "created_at": "2026-11-26T00:00:00Z",
            "tickers": [{"symbol": "NVDA"}, {"symbol": "0256C0.KR"}],
            "content_labels": [{"name": "속보"}],
            "view_count": 9,
            "comment_count": 2,
            "like_stats": {"like_count": 3},
            "vote_stats": {"total_count": 4},
        }
    )
    observed = datetime(2026, 11, 26, 1, tzinfo=UTC)
    articles, attention = cli._saveticker_article_rows(
        [item],
        poll_id="p-attn",
        observed_at=observed,
        polled_symbols=["NVDA", "0256C0.KR"],
        query_param="news",
    )
    assert len(articles) == 1
    assert len(attention) == 1
    assert attention[0]["observed_at"] == observed.isoformat()
    assert attention[0]["tickers"] == ["NVDA"]
    assert attention[0]["view_count"] == 9
    assert attention[0]["comment_count"] == 2
    assert attention[0]["like_count"] == 3
    assert attention[0]["vote_count"] == 4


@pytest.mark.asyncio
async def test_saveticker_old_boundary_still_writes_attention_and_scans_top_stories(
    monkeypatch, tmp_path
) -> None:
    old = {"id": "old-id", "title": "기존 기사", "created_at": "2026-11-26T00:00:00Z"}
    new_top = {
        "id": "new-top",
        "title": "새 톱스토리",
        "created_at": "2026-11-26T00:01:00Z",
    }
    (tmp_path / cli.SAVETICKER_SEEN_STATE).write_text(
        json.dumps({"ids": ["old-id"]}), encoding="utf-8"
    )
    requests = []

    class _CaptureClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def news_page(self, page, page_size, *, sort="created_at_desc"):
            requests.append(("news", page, page_size, sort))
            if sort == "view_count_desc":
                return {
                    "news_list": [old, new_top],
                    "total_count": 2,
                    "page": 1,
                    "page_size": 50,
                }
            return {
                "news_list": [new_top] if page == 1 else [old],
                "total_count": 2,
                "page": page,
                "page_size": page_size,
                "window": None,
                "next_window": None,
                "has_older": False,
            }

        async def search_page(self, search, page, page_size):
            requests.append(("search", search, page))
            return {
                "news_list": [],
                "total_count": 0,
                "page": page,
                "page_size": page_size,
            }

        async def top_stories(self):
            requests.append(("top", None))
            return {"news_list": [old, new_top]}

    monkeypatch.setattr(st, "SaveTickerClient", _CaptureClient)
    rows, attention, errors, state_ids = await cli._saveticker_poll(
        poll_id="p-growth",
        out_dir=tmp_path,
        polled_symbols=["NVDA"],
        pages=3,
        page_size=1,
    )
    assert requests == [
        ("news", 1, 1, "created_at_desc"),
        ("news", 2, 1, "created_at_desc"),
        ("search", "NVDA", 1),
        ("top", None),
        ("news", 1, 50, "view_count_desc"),
    ]
    assert errors == []
    assert not [
        row
        for row in rows
        if row.get("record_type") == "article" and row["provider_id"] == "old-id"
    ]
    assert {row["provider_id"] for row in attention} == {"old-id", "new-top"}
    assert all(row["is_top_story"] for row in attention)
    new_top_article = next(
        row
        for row in rows
        if row.get("record_type") == "article" and row["provider_id"] == "new-top"
    )
    assert new_top_article["is_top_story"] is True
    assert any(
        row.get("record_type") == "article" and row["provider_id"] == "new-top"
        for row in rows
    )
    assert set(state_ids) == {"old-id", "new-top"}


def test_saveticker_seen_state_is_bounded_and_fails_closed_on_corruption(
    tmp_path,
) -> None:
    ids = [f"news-{index}" for index in range(cli.SAVETICKER_SEEN_STATE_LIMIT + 3)]
    cli._save_saveticker_seen_ids(tmp_path, ids)
    loaded = cli._load_saveticker_seen_ids(tmp_path)
    assert len(loaded) == cli.SAVETICKER_SEEN_STATE_LIMIT
    assert loaded[0] == "news-3"
    (tmp_path / cli.SAVETICKER_SEEN_STATE).write_bytes(b"\xffbroken")
    with pytest.raises(st.SaveTickerError, match="SeenStateInvalid"):
        cli._load_saveticker_seen_ids(tmp_path)


@pytest.mark.asyncio
async def test_saveticker_all_malformed_items_are_a_source_error(
    monkeypatch, tmp_path
) -> None:
    class _MalformedClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def news_page(self, *_args, **_kwargs):
            return {
                "news_list": [{"id": "missing-title"}],
                "total_count": 1,
                "page": 1,
                "page_size": 10,
            }

        async def search_page(self, *_args):
            return {"news_list": [], "total_count": 0, "page": 1, "page_size": 10}

        async def top_stories(self):
            return {"news_list": []}

    monkeypatch.setattr(st, "SaveTickerClient", _MalformedClient)
    rows, _attention, errors, _state = await cli._saveticker_poll(
        poll_id="p-malformed",
        out_dir=tmp_path,
        polled_symbols=["NVDA"],
        pages=1,
        page_size=10,
    )
    news_status = next(
        row
        for row in rows
        if row.get("record_type") == "poll_status" and row.get("query_param") == "news"
    )
    assert news_status["status"] == "error"
    assert news_status["malformed_count"] == 1
    assert "saveticker [news]: MalformedRows" in errors


def test_saveticker_failure_is_recorded_and_does_not_stop_other_sources(
    monkeypatch, tmp_path, capsys
) -> None:
    _enable(monkeypatch)
    calls = []
    finnhub_calls = []
    kis_calls = []

    async def _benzinga(*args, **kwargs):
        calls.append(kwargs["ticker_param"])
        return []

    async def _finnhub(*args, **kwargs):
        finnhub_calls.append(args[0])
        return {"news": []}

    class _KIS:
        async def news_titles_overseas_brknews(self):
            kis_calls.append("brknews")
            return []

        async def news_titles_overseas(self, symbol):
            kis_calls.append(symbol)
            return []

        async def close(self):
            return None

    class _SaveTickerFailure:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def news_page(self, *_args, **_kwargs):
            raise st.SaveTickerError("HTTPStatusError")

        async def search_page(self, *_args):
            raise st.SaveTickerError("HTTPStatusError")

        async def top_stories(self):
            return {"news_list": []}

    monkeypatch.setattr(bz, "fetch_benzinga_news", _benzinga)
    monkeypatch.setattr(fn, "fetch_news_finnhub", _finnhub)
    monkeypatch.setattr(cli, "_open_kis_reader", lambda: _KIS())
    monkeypatch.setattr(st, "SaveTickerClient", _SaveTickerFailure)
    code = cli.main(
        [
            "poll",
            "--symbols",
            "NVDA",
            "--out-dir",
            str(tmp_path),
            "--poll-id",
            "p-save-failure",
            "--saveticker",
        ]
    )
    assert code == 1
    assert calls == ["primaryTickers", "tickers"]
    assert finnhub_calls == ["NVDA"]
    assert kis_calls == ["brknews", "NVDA"]
    lines = [
        json.loads(line)
        for line in (tmp_path / "p-save-failure.jsonl").read_text().splitlines()
    ]
    save_status = [
        row
        for row in lines
        if row.get("record_type") == "poll_status" and row.get("source") == "saveticker"
    ]
    assert any(
        row["status"] == "error"
        and row["query_param"] == "news"
        and row["error_class"] == "HTTPStatusError"
        for row in save_status
    )
    assert {row.get("source") for row in lines} >= {
        "benzinga",
        "finnhub",
        "kis",
        "saveticker",
    }
    assert "saveticker [news]: HTTPStatusError" in capsys.readouterr().err


def test_saveticker_only_cli_needs_no_benzinga_finnhub_or_kis(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv(bz.SHADOW_ENABLED_ENV, "true")
    monkeypatch.delenv(bz.API_KEY_ENV, raising=False)

    class _EmptySaveTicker:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def news_page(self, *_args, **_kwargs):
            return {"news_list": [], "total_count": 0, "page": 1, "page_size": 50}

        async def search_page(self, *_args):
            return {"news_list": [], "total_count": 0, "page": 1, "page_size": 50}

        async def top_stories(self):
            return {"news_list": []}

    async def _unexpected_benzinga(*_args, **_kwargs):
        raise AssertionError("Benzinga called in Save+-only mode")

    monkeypatch.setattr(st, "SaveTickerClient", _EmptySaveTicker)
    monkeypatch.setattr(bz, "fetch_benzinga_news", _unexpected_benzinga)
    assert (
        cli.main(
            [
                "poll",
                "--symbols",
                "NVDA",
                "--out-dir",
                str(tmp_path),
                "--poll-id",
                "p-saveticker-only",
                "--saveticker",
                "--skip-benzinga",
                "--skip-finnhub",
                "--skip-kis",
            ]
        )
        == 0
    )


def test_saveticker_cli_writes_each_attention_row_once(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(bz.SHADOW_ENABLED_ENV, "true")

    item = {
        "id": "attention-once",
        "title": "관심 기사",
        "created_at": "2026-11-26T00:00:00Z",
        "tickers": [{"symbol": "NVDA"}],
    }

    class _OneItemSaveTicker:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def news_page(self, page, page_size, *, sort="created_at_desc"):
            ranked = {**item, "view_count": 77} if sort == "view_count_desc" else item
            return {
                "news_list": [ranked],
                "total_count": 1,
                "page": page,
                "page_size": page_size,
            }

        async def search_page(self, *_args):
            return {"news_list": [], "total_count": 0, "page": 1, "page_size": 50}

        async def top_stories(self):
            return {"news_list": []}

    monkeypatch.setattr(st, "SaveTickerClient", _OneItemSaveTicker)
    assert (
        cli.main(
            [
                "poll",
                "--symbols",
                "NVDA",
                "--out-dir",
                str(tmp_path),
                "--poll-id",
                "p-attention-once",
                "--saveticker",
                "--skip-benzinga",
                "--skip-finnhub",
                "--skip-kis",
            ]
        )
        == 0
    )
    lines = [
        json.loads(line)
        for line in (tmp_path / "p-attention-once.jsonl").read_text().splitlines()
    ]
    attention = [row for row in lines if row.get("record_type") == "attention"]
    assert [row["provider_id"] for row in attention] == ["attention-once"]
    assert attention[0]["view_count"] == 77
    assert attention[0]["observed_at"]


def test_saveticker_summary_appears_in_coverage_first_seen_and_overlap(
    monkeypatch, tmp_path, capsys
) -> None:
    _enable(monkeypatch)
    path = tmp_path / "shadow.jsonl"
    save = {
        "record_type": "article",
        "source": "saveticker",
        "provider_id": "save-1",
        "poll_id": "p-save",
        "query_symbol": "NVDA",
        "symbols": ["NVDA"],
        "title": "엔비디아 실적 전망",
        "created_utc": "2026-11-26T00:01:00+00:00",
        "source_created_utc": "2026-11-26T00:00:30+00:00",
        "first_received_at": "2026-11-26T00:02:00+00:00",
    }
    benzinga = {
        "record_type": "article",
        "source": "benzinga",
        "provider_id": "bz-1",
        "poll_id": "p-save",
        "query_symbol": "NVDA",
        "stocks": ["NVDA"],
        "title": "Nvidia earnings outlook",
        "created_utc": "2026-11-26T00:10:45+00:00",
        "first_received_at": "2026-11-26T00:01:00+00:00",
    }
    save_repeat = {
        **save,
        "poll_id": "p-later",
        "query_symbol": None,
        "first_received_at": "2026-11-26T00:03:00+00:00",
    }
    benzinga_repeat = {
        **benzinga,
        "poll_id": "p-later",
        "first_received_at": "2026-11-26T00:04:00+00:00",
    }
    rows = [
        save,
        save_repeat,
        benzinga,
        benzinga_repeat,
        {
            "record_type": "attention",
            "source": "saveticker",
            "provider_id": "save-1",
            "poll_id": "p-save",
            "observed_at": "2026-11-26T00:02:00+00:00",
        },
        {
            "record_type": "poll_status",
            "source": "saveticker",
            "provider_id": None,
            "poll_id": "p-save",
            "query_param": "news",
            "status": "ok",
            "count": 1,
        },
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    unmatched_save = {
        **save,
        "provider_id": "save-kr-label-only",
        "symbols": [],
        "query_symbol": None,
        "symbol": None,
        "poll_id": "p-save-kr",
    }
    path.write_text(
        "".join(
            json.dumps(row) + "\n" for row in [*rows[:4], unmatched_save, *rows[4:]]
        )
    )
    assert cli.main(["summary", "--input", str(path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    save_summary = summary["saveticker"]
    assert save_summary["coverage"]["article_count_by_source"]["saveticker"] == 2
    assert save_summary["coverage"]["attention_rows"] == 1
    assert {row["source"] for row in save_summary["first_seen_ordering"]} == {
        "saveticker",
        "benzinga",
    }
    assert len(save_summary["first_seen_ordering"]) == 2
    assert save_summary["coverage"]["unmatched_symbol_articles"] == 1
    assert "한국 기사" in save_summary["coverage"]["ticker_matching_note"]
    save_first_seen = next(
        row
        for row in save_summary["first_seen_ordering"]
        if row["source"] == "saveticker"
    )
    assert save_first_seen["event_time"] == "2026-11-26T00:00:30+00:00"
    assert save_first_seen["publish_time"] == "2026-11-26T00:01:00+00:00"
    assert save_first_seen["observed_at"] == "2026-11-26T00:02:00+00:00"
    assert (
        save_summary["headline_overlap"]["cross_source_pairs_by_source"]["benzinga"]
        == 0
    )


@pytest.mark.asyncio
async def test_saveticker_search_failure_is_isolated_per_symbol(
    monkeypatch, tmp_path
) -> None:
    """hk 6705: one symbol's search error records its own status and others run."""
    searched: list[str] = []
    ok_item = {
        "id": "bbb-1",
        "title": "비 기사",
        "created_at": "2026-11-26T00:00:00Z",
        "tickers": [{"symbol": "BBB"}],
    }

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def news_page(self, *_args, **_kwargs):
            return {"news_list": [], "total_count": 0, "page": 1, "page_size": 10}

        async def search_page(self, search, page, page_size):
            searched.append(search)
            if search == "AAA":
                raise RuntimeError("upstream exploded")
            return {
                "news_list": [ok_item],
                "total_count": 1,
                "page": page,
                "page_size": page_size,
            }

        async def top_stories(self):
            return {"news_list": []}

    monkeypatch.setattr(st, "SaveTickerClient", _Client)
    rows, _attention, errors, _state = await cli._saveticker_poll(
        poll_id="p-isolate",
        out_dir=tmp_path,
        polled_symbols=["AAA", "BBB"],
        pages=1,
        page_size=10,
    )
    assert searched == ["AAA", "BBB"]
    search_statuses = {
        row["query_symbol"]: row
        for row in rows
        if row.get("record_type") == "poll_status"
        and row.get("query_param") == "search"
    }
    assert search_statuses["AAA"]["status"] == "error"
    assert search_statuses["AAA"]["error_class"] == "RuntimeError"
    assert search_statuses["BBB"]["status"] == "ok"
    assert search_statuses["BBB"]["count"] == 1
    assert "saveticker [search:AAA]: RuntimeError" in errors
    assert any(
        row.get("record_type") == "article" and row["provider_id"] == "bbb-1"
        for row in rows
    )


@pytest.mark.asyncio
async def test_saveticker_observed_seen_id_refreshes_recency(
    monkeypatch, tmp_path
) -> None:
    """hk 6705: re-observing a known ID keeps it inside the bounded seen state."""
    monkeypatch.setattr(cli, "SAVETICKER_SEEN_STATE_LIMIT", 3)
    (tmp_path / cli.SAVETICKER_SEEN_STATE).write_text(
        json.dumps({"ids": ["keep", "idle-1", "idle-2"]}), encoding="utf-8"
    )
    keep = {"id": "keep", "title": "계속 관측", "created_at": "2026-11-26T00:00:00Z"}
    fresh = {"id": "fresh", "title": "새 기사", "created_at": "2026-11-26T00:01:00Z"}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def news_page(self, page, page_size, *, sort="created_at_desc"):
            if sort == "view_count_desc":
                return {"news_list": [], "total_count": 0, "page": 1, "page_size": 50}
            return {
                "news_list": [keep, fresh],
                "total_count": 2,
                "page": page,
                "page_size": page_size,
            }

        async def search_page(self, search, page, page_size):
            return {
                "news_list": [],
                "total_count": 0,
                "page": page,
                "page_size": page_size,
            }

        async def top_stories(self):
            return {"news_list": []}

    monkeypatch.setattr(st, "SaveTickerClient", _Client)
    _rows, _attention, _errors, state_ids = await cli._saveticker_poll(
        poll_id="p-recency",
        out_dir=tmp_path,
        polled_symbols=[],
        pages=1,
        page_size=10,
    )
    cli._save_saveticker_seen_ids(tmp_path, state_ids)
    assert cli._load_saveticker_seen_ids(tmp_path) == ["idle-2", "keep", "fresh"]


@pytest.mark.asyncio
async def test_saveticker_view_count_new_articles_are_counted(
    monkeypatch, tmp_path
) -> None:
    """hk 6705: articles found only via view_count_desc appear in its poll_status count."""
    viewed = {
        "id": "viral-1",
        "title": "조회수 기사",
        "created_at": "2026-11-26T00:00:00Z",
    }

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def news_page(self, page, page_size, *, sort="created_at_desc"):
            if sort == "view_count_desc":
                return {
                    "news_list": [viewed],
                    "total_count": 1,
                    "page": 1,
                    "page_size": 50,
                }
            return {
                "news_list": [],
                "total_count": 0,
                "page": page,
                "page_size": page_size,
            }

        async def search_page(self, search, page, page_size):
            return {
                "news_list": [],
                "total_count": 0,
                "page": page,
                "page_size": page_size,
            }

        async def top_stories(self):
            return {"news_list": []}

    monkeypatch.setattr(st, "SaveTickerClient", _Client)
    rows, _attention, _errors, _state = await cli._saveticker_poll(
        poll_id="p-viewcount",
        out_dir=tmp_path,
        polled_symbols=[],
        pages=1,
        page_size=10,
    )
    status = next(
        row
        for row in rows
        if row.get("record_type") == "poll_status"
        and row.get("query_param") == "view_count_desc"
    )
    assert status["status"] == "ok"
    assert status["count"] == 1


def test_poll_status_records_truncation_with_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """hk 7919: a capped page is recorded as truncated with its row count."""
    _enable(monkeypatch)

    async def _fake_all(ticker, **kwargs):
        record = bz.normalize_record(
            _benzinga_item(f"{ticker} story", f"https://x.com/{ticker.lower()}"),
            poll_id=kwargs["poll_id"],
            first_received_at=kwargs["now"],
        )
        return bz.BenzingaNewsPage(
            records=[record], truncated=True, pages_fetched=4
        )

    monkeypatch.setattr(bz, "fetch_benzinga_news_all", _fake_all)
    out_dir = tmp_path / "shadow"
    argv = [
        "poll",
        "--skip-kis",
        "--symbols",
        "NVDA",
        "--out-dir",
        str(out_dir),
        "--poll-id",
        "p-trunc",
        "--skip-finnhub",
    ]
    assert cli.main(argv) == 0
    rows = [
        json.loads(line)
        for line in (out_dir / "p-trunc.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    statuses = [
        r
        for r in rows
        if r.get("record_type") == "poll_status" and r.get("source") == "benzinga"
    ]
    assert len(statuses) == 2  # primaryTickers + tickers
    assert all(s["status"] == "ok" for s in statuses)
    assert all(s["truncated"] is True for s in statuses)
    assert all(s["pages_fetched"] == 4 for s in statuses)
    assert all(s["count"] == 1 for s in statuses)
