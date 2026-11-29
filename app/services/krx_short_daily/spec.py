"""Request shape, field map and time parsing for the KRX short-selling screen (hk 7302).

The request reproduces the no-login screen request the operator's extraction used
(screen MDCSTAT301, block MDCSTAT30101_OUT). Nothing here logs in, solves a form
challenge, or bypasses an anti-bot control. ``KOSDAQ`` uses the ``KSQ`` market id,
which is the KRX code for KOSDAQ but is not yet confirmed by a captured response;
the first dry-run must show KOSDAQ rows before a ``--commit`` is trusted.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Final

SOURCE: Final = "krx_short_daily"
ALLOWED_HOST: Final = "data.krx.co.kr"
DATA_URL: Final = f"https://{ALLOWED_HOST}/comm/bldAttendant/getJsonData.cmd"
REFERER_URL: Final = (
    f"https://{ALLOWED_HOST}/comm/srt/srtLoader/index.cmd?screenId=MDCSTAT301"
)
BLD: Final = "dbms/MDC_OUT/STAT/srt/MDCSTAT30101_OUT"
MARKETS: Final = ("kospi", "kosdaq")
MARKET_IDS: Final[dict[str, str]] = {"kospi": "STK", "kosdaq": "KSQ"}  # KSQ unverified
SECUGRP_IDS: Final = ("STMFRTSCIFDRFS", "SRSW", "BC")
INQ_COND: Final = "STMFRTSCIFDRSSRSWBC"
USER_AGENT: Final = "Mozilla/5.0"
KST: Final = timezone(timedelta(hours=9))

# provider field -> stored column (the OutBlock_1 keys the screen returns)
NUMERIC_FIELDS: Final[dict[str, str]] = {
    "CVSRTSELL_TRDVOL": "cvsrtsell_trdvol",
    "UPTICKRULE_APPL_TRDVOL": "uptick_appl_trdvol",
    "UPTICKRULE_EXCPT_TRDVOL": "uptick_excpt_trdvol",
    "ACC_TRDVOL": "acc_trdvol",
    "TRDVOL_WT": "trdvol_wt",
    "CVSRTSELL_TRDVAL": "cvsrtsell_trdval",
    "UPTICKRULE_APPL_TRDVAL": "uptick_appl_trdval",
    "UPTICKRULE_EXCPT_TRDVAL": "uptick_excpt_trdval",
    "ACC_TRDVAL": "acc_trdval",
    "TRDVAL_WT": "trdval_wt",
}
# KRX 6-character short code: digits and upper-case ASCII letters, matching the DB CHECK.
SHORT_CODE = re.compile(r"[0-9A-Z]{6}")
PROVIDER_TIME = re.compile(
    r"(\d{4})\.(\d{2})\.(\d{2}) (AM|PM) (\d{1,2}):(\d{2}):(\d{2})"
)


def form_fields(market: str, session_date: date) -> list[tuple[str, str]]:
    """Return the screen's POST form for one market and one session date."""
    if market not in MARKET_IDS:
        raise ValueError("market must be kospi or kosdaq")
    day = session_date.strftime("%Y%m%d")
    return [
        ("bld", BLD),
        ("locale", "ko_KR"),
        ("searchType", "1"),
        ("mktId", MARKET_IDS[market]),
        *[("secugrpId", group) for group in SECUGRP_IDS],
        ("inqCond", INQ_COND),
        ("trdDd", day),
        ("tboxisuCd_finder_srtisu1", ""),
        ("isuCd", ""),
        ("isuCd2", ""),
        ("codeNmisuCd_finder_srtisu1", ""),
        ("param1isuCd_finder_srtisu1", ""),
        ("strtDd", day[:6] + "01"),
        ("endDd", day),
        ("share", "1"),
        ("money", "1"),
        ("csvxls_isNo", "false"),
    ]


def parse_provider_time(raw: object) -> tuple[datetime | None, str | None]:
    """Parse ``CURRENT_DATETIME`` (e.g. ``2026.11.26 PM 11:08:16``) as KST.

    Returns ``(aware datetime, None)`` or ``(None, closed_reason)``. The 12-hour clock
    maps 12 AM to 00 and 12 PM to 12; an unexpected shape is never guessed at.
    """
    if not isinstance(raw, str):
        return None, "missing"
    match = PROVIDER_TIME.fullmatch(raw.strip())
    if match is None:
        return None, "unparsable"
    year, month, day, meridiem, hour, minute, second = match.groups()
    if not 1 <= int(hour) <= 12:
        return None, "unparsable"
    hour24 = int(hour) % 12 + (12 if meridiem == "PM" else 0)
    try:
        value = datetime(
            int(year),
            int(month),
            int(day),
            hour24,
            int(minute),
            int(second),
            tzinfo=KST,
        )
    except ValueError:
        return None, "unparsable"
    return value, None
