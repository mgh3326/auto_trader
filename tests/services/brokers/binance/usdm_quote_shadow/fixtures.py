"""Doc-shaped Binance public USD-M event/REST fixtures, not live captures.

Source URLs:
https://developers.binance.me/en/docs/products/derivatives-trading-usds-futures/websocket-market-streams/Important-WebSocket-Change-Notice
https://developers.binance.info/en/docs/products/derivatives-trading-usds-futures/websocket-market-streams
https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/market-data/rest-api
"""

BOOK_TICKER = """{"stream":"btcusdt@bookTicker","data":{"e":"bookTicker","u":400900217,"E":1730000000123,"T":1730000000122,"s":"BTCUSDT","b":"67000.01000000","B":"1.50000000","a":"67000.02000000","A":"0.75000000"}}"""
AGG_TRADE = """{"stream":"btcusdt@aggTrade","data":{"e":"aggTrade","E":1730000001123,"T":1730000001122,"s":"BTCUSDT","a":26129,"p":"67000.02000000","q":"0.00100000","f":27781,"l":27781,"m":true}}"""
REST_BOOK = {
    "symbol": "BTCUSDT",
    "bidPrice": "67000.00000000",
    "bidQty": "2.00000000",
    "askPrice": "67000.03000000",
    "askQty": "1.00000000",
    "time": 1730000002123,
}
