"""hk 6508: streaming collection — each page persists as it completes; one bad page never aborts."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from app.services.fnguide_consensus import collector
from app.services.fnguide_consensus.client import FetchError, FetchResult
from app.services.fnguide_consensus.collector import collect_pages
from tests.services.fnguide_consensus._helpers import OBSERVED, load_fixture

pytestmark = pytest.mark.unit

FIXTURE = {
    ("724900", "Consensus"): "724900_consensus.html",
    ("724901", "Consensus"): "724901_consensus.html",
}


class FakeClient:
    """Duck-typed stand-in for FnguideClient.fetch_page."""

    def __init__(self, behaviour: dict[tuple[str, str], object]) -> None:
        self._behaviour = behaviour
        self.calls = 0
        self._semaphore = asyncio.Semaphore(2)

    async def fetch_page(self, page: str, code: str) -> FetchResult:
        async with self._semaphore:
            self.calls += 1
            await asyncio.sleep(0)
            outcome = self._behaviour.get((code, page))
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome is None:
                outcome = load_fixture(FIXTURE[(code, page)])
            return FetchResult(
                url=f"https://wcomp.fnguide.com/{page}?cmp_cd={code}",
                text=outcome,
                fetched_at=datetime(2026, 11, 25, 7, 0, tzinfo=UTC),
            )


@pytest.mark.asyncio
async def test_each_parsed_page_is_handed_to_the_sink_and_not_retained() -> None:
    received: list[str] = []

    async def sink(parsed) -> None:
        received.append(f"{parsed.symbol}:{parsed.page}")

    result = await collect_pages(
        FakeClient({}), ["724900", "724901"], ("Consensus",), OBSERVED, on_parsed=sink
    )

    assert sorted(received) == ["724900:Consensus", "724901:Consensus"]
    assert len(result.summaries) == 2
    assert result.failures == []


@pytest.mark.asyncio
async def test_unexpected_exception_is_a_closed_failure_and_other_pages_continue() -> (
    None
):
    client = FakeClient({("724901", "Consensus"): RuntimeError("boom with a body")})
    result = await collect_pages(client, ["724900", "724901"], ("Consensus",), OBSERVED)

    assert [s["symbol"] for s in result.summaries] == ["724900"]
    assert len(result.failures) == 1
    failure = result.failures[0]
    assert failure.kind == "unexpected"
    assert "boom" not in failure.kind


@pytest.mark.asyncio
async def test_fetch_error_kind_and_status_are_kept() -> None:
    client = FakeClient({("724901", "Consensus"): FetchError("http_4xx", 404)})
    result = await collect_pages(client, ["724901"], ("Consensus",), OBSERVED)

    assert result.summaries == []
    assert result.failures[0].kind == "http_4xx"
    assert result.failures[0].http_status == 404


@pytest.mark.asyncio
async def test_consecutive_transport_failures_abort_with_partial_result() -> None:
    symbols = [f"{number:06d}" for number in range(1, 21)]
    client = FakeClient(
        {(symbol, "Consensus"): FetchError("transport") for symbol in symbols}
    )

    result = await collect_pages(
        client, symbols, ("Consensus",), OBSERVED, max_in_flight=1
    )

    assert result.aborted == "consecutive_network_failures"
    assert len(result.failures) == 5
    assert client.calls < len(symbols)


@pytest.mark.asyncio
async def test_transport_and_timeout_failures_share_the_outage_streak() -> None:
    symbols = [f"{number:06d}" for number in range(1, 6)]
    kinds = ["transport", "timeout", "transport", "timeout", "timeout"]
    client = FakeClient(
        {
            (symbol, "Consensus"): FetchError(kind)
            for symbol, kind in zip(symbols, kinds, strict=False)
        }
    )

    result = await collect_pages(
        client, symbols, ("Consensus",), OBSERVED, max_in_flight=1
    )

    assert result.aborted == "consecutive_network_failures"
    assert [failure.kind for failure in result.failures] == kinds
    assert client.calls == 5


@pytest.mark.asyncio
async def test_streak_uses_page_completion_order_not_launch_order(monkeypatch) -> None:
    original_wait = asyncio.wait

    async def wait_for_all(tasks, *, return_when):
        return await original_wait(tasks, return_when=asyncio.ALL_COMPLETED)

    monkeypatch.setattr(collector.asyncio, "wait", wait_for_all)
    release_slow_failure = asyncio.Event()
    success_seen = asyncio.Event()

    class OutOfOrderClient:
        async def fetch_page(self, page: str, code: str) -> FetchResult:
            if code in {"000001", "000002", "000003", "000004"}:
                raise FetchError("transport")
            if code == "724901":
                await release_slow_failure.wait()
                raise FetchError("transport")
            if code == "724900":
                release_slow_failure.set()
                return FetchResult(
                    url=f"https://wcomp.fnguide.com/{page}?cmp_cd={code}",
                    text=load_fixture("724900_consensus.html"),
                    fetched_at=datetime(2026, 11, 25, 7, 0, tzinfo=UTC),
                )
            raise FetchError("http_4xx", 404)

    async def sink(parsed) -> None:
        if parsed.symbol == "724900":
            success_seen.set()

    result = await collect_pages(
        OutOfOrderClient(),
        ["000001", "000002", "000003", "000004", "724901", "724900", "000005"],
        ("Consensus",),
        OBSERVED,
        on_parsed=sink,
    )
    await asyncio.wait_for(success_seen.wait(), timeout=1)

    assert result.aborted is None
    assert result.failures[0].kind == "transport"
    assert any(failure.kind == "http_4xx" for failure in result.failures)


@pytest.mark.asyncio
async def test_page_timeout_becomes_a_closed_timeout_failure() -> None:
    class HangingClient:
        async def fetch_page(self, page: str, code: str) -> FetchResult:
            await asyncio.Event().wait()

    result = await collect_pages(
        HangingClient(), ["724900"], ("Consensus",), OBSERVED, page_timeout=0.01
    )

    assert result.summaries == []
    assert [(failure.kind, failure.error_class) for failure in result.failures] == [
        ("timeout", "TimeoutError")
    ]


@pytest.mark.asyncio
async def test_a_sink_failure_stops_the_run_only_through_the_caller() -> None:
    async def sink(parsed) -> None:
        raise ValueError("write failed")

    with pytest.raises(ValueError):
        await collect_pages(
            FakeClient({}), ["724900"], ("Consensus",), OBSERVED, on_parsed=sink
        )


@pytest.mark.asyncio
async def test_sink_abort_cancels_remaining_fetches_and_keeps_the_partial_result() -> (
    None
):
    from app.services.fnguide_consensus.collector import SinkAborted

    calls = 0

    async def sink(parsed) -> None:
        nonlocal calls
        calls += 1
        raise SinkAborted("consecutive_write_failures")

    with pytest.raises(SinkAborted) as excinfo:
        await collect_pages(
            FakeClient({}),
            ["724900", "724901"],
            ("Consensus",),
            OBSERVED,
            on_parsed=sink,
        )
    assert excinfo.value.reason == "consecutive_write_failures"
    assert excinfo.value.partial is not None
    assert calls == 1
