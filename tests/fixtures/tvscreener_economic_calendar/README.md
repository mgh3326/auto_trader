# tvscreener economic calendar fixture (hk 7202)

`economic_calendar_2026-11-26_27.json` is twelve rows of the real output of
`tvscreener.get_economic_calendar("2026-11-26", "2026-11-27", countries=[KR, US, CN, JP, EU])`
(tvscreener 0.8.2, the version pinned in `uv.lock`), captured anonymously on 2026-11-29 from the
library's public endpoint (`economic-calendar.tradingview.com/events`, see `calendars.py`). The full
response had 52 rows. The twelve rows were chosen to cover each country group and the edge cases the
collector handles: a real `0.0` actual, an absent forecast, an absent ticker, low and medium importance, and a `w/o` period label.

The column names and the DataFrame conversions (UTC datetimes, float64 values with NaN for absent
ones, text ids) follow the library's own code; `tests/services/market_events/test_economic_calendar.py`
rebuilds the frame from this file the same way. The file holds public macro data only, no account or
personal information.
