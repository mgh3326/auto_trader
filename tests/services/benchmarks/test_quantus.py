from datetime import date

import httpx
import pytest

from app.services.benchmarks.quantus import fetch_signals

DAY = date(2026, 12, 11)
META = {
    "schema": 6,
    "signal_spec_version": 1,
    "close_dates": {"KR": "2026-12-11"},
    "generated_at": "2026-12-11 07:27",
}
BOARD = b"""[
    {"code":"A000650","country":"KR","market":"KOSPI",
     "high52":{"stage":"none","pct":-0.622800,"days":249},
     "vol":{"stage":"none","ratio":0.52,"near_high":false},"rs":88}
]"""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("day", "board_code", "board", "modified", "failure"),
    [
        (DAY, 200, BOARD, 14, None),
        (DAY, 200, b'[{"market":"KOSPI"}]', 14, "invalid_upstream_schema"),
        (DAY, 200, BOARD, 15, "publication_mismatch"),
        (DAY, 429, BOARD, 14, "rate_limited"),
        (date(2026, 12, 10), 200, BOARD, 14, "session_mismatch"),
    ],
)
async def test_quantus_signals_validate_session_and_schema(
    day, board_code, board, modified, failure
):
    requests = []

    def fixture(request):
        requests.append(request)
        if request.url.path.endswith("meta.json"):
            return httpx.Response(
                200,
                json=META,
                headers={"Last-Modified": "Fri, 11 Dec 2026 07:48:13 GMT"},
            )
        assert request.url.params["v"] == "202612110727"
        return httpx.Response(
            board_code,
            content=board,
            headers={"Last-Modified": f"Fri, 11 Dec 2026 07:48:{modified} GMT"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(fixture)) as client:
        capture = await fetch_signals(client, "high52", day)
    assert capture.failure_reason == failure
    assert len(requests) == (1 if failure == "session_mismatch" else 2)
    if failure is None:
        assert capture.status == "partial"
        assert capture.truncated
        (row,) = capture.rows
        assert (row.symbol, row.rank) == ("000650", None)
        assert row.values["pct"] == {"value": "-0.622800", "unit": "fraction"}
    else:
        assert capture.status == (
            "session_mismatch" if failure == "session_mismatch" else "failed"
        )
        assert capture.rows == ()
