"""hk 8087: the kis_mock balance read goes through the account client."""

import pytest

from app.services import kis_mock_level_plan_holdings as holdings


class _Account:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def fetch_my_stocks_with_completion(self, **kwargs):
        self.calls.append(kwargs)
        return {"rows": [], "complete": True}


class _Client:
    """Like KISClient: no fetch_my_stocks_with_completion on the client itself."""

    last: "_Client | None" = None

    def __init__(self, is_mock: bool = False) -> None:
        self.is_mock = is_mock
        self._account = _Account()
        self.closed = False
        _Client.last = self

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_balance_read_uses_the_account_client(monkeypatch) -> None:
    import app.services.brokers.kis.client as kis_client

    monkeypatch.setattr(kis_client, "KISClient", _Client)
    result = await holdings._kis_mock_balance()
    assert result == {"rows": [], "complete": True}
    assert _Client.last is not None and _Client.last.is_mock is True
    assert _Client.last.closed
    assert _Client.last._account.calls == [{"is_mock": True}]
    assert not hasattr(_Client.last, "fetch_my_stocks_with_completion")


def test_real_kis_client_does_not_expose_the_completion_read() -> None:
    from app.services.brokers.kis.account import AccountClient
    from app.services.brokers.kis.client import KISClient

    assert not hasattr(KISClient, "fetch_my_stocks_with_completion")
    assert hasattr(AccountClient, "fetch_my_stocks_with_completion")
