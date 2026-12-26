from urllib.parse import quote

from app.core.config import settings
from app.core.market import market_key


def normalize_position_market_type(market_type: str | None) -> str | None:
    """Normalize a market string to 'kr', 'us', or 'crypto' for portfolio links."""
    if not market_type:
        return None
    # "btc" (Upbit BTC-quoted market) is accepted only for position links.
    if market_type.strip().lower() == "btc":
        return "crypto"
    return market_key(market_type)


def build_position_detail_url(
    symbol: str | None, market_type: str | None
) -> str | None:
    """Build a URL to the symbol detail page in the /invest web UI.

    Example: https://mgh3326.duckdns.org/invest/stocks/kr/005930
    (구 /portfolio/positions/... 는 410 Gone — ROB-558에서 교체)
    """
    normalized_symbol = str(symbol or "").strip()
    normalized_market = normalize_position_market_type(market_type)

    if not normalized_symbol or normalized_market is None:
        return None

    encoded_symbol = quote(normalized_symbol, safe="-._~")
    return f"{settings.public_base_url.rstrip('/')}/invest/stocks/{normalized_market}/{encoded_symbol}"
