"""Session handover check (hk 8362): pure rules, fixtures, static boundary.

Synthetic fixtures only. The read path is one SELECT per query; the database
round trip is not run here (no local database), the SQL text is pinned instead.
"""

from __future__ import annotations

import ast
import json
import re
from collections import deque
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.kr_session_replay.book_tape import read_book_tape
from app.services.kr_session_replay.model import BookLevel, Quote
from app.services.kr_session_replay.segments import KST
from scripts import session_handover_check as check
from scripts.session_handover_check import Bar

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
DAY = date(2026, 12, 4)
BASE = datetime(2026, 12, 4, 14, 0, tzinfo=UTC)
D = Decimal


def minute_bar(
    minute: int,
    close: str,
    *,
    open_: str | None = None,
    venue: str = "TOSS_INTEGRATED",
    lag_seconds: int = 30,
    segment: str = "US_DAY",
) -> Bar:
    start = BASE + timedelta(minutes=minute)
    return Bar(
        time=start,
        venue=venue,
        open=D(open_ or close),
        close=D(close),
        retrieved_at=start + check.BAR + timedelta(seconds=lag_seconds),
        segment=segment,
        session_date=DAY,
    )


def tape_quote(hour: str, bid: str, ask: str, received: datetime) -> Quote:
    return Quote(
        received_at=received,
        venue="NTX",
        bids=(BookLevel(price=D(bid), quantity=D("10")),),
        asks=(BookLevel(price=D(ask), quantity=D("10")),),
        provider_time=hour,
    )


# ---------------------------------------------------------------------------
# gap, return, receipt lag
# ---------------------------------------------------------------------------
def test_gap_bp_is_measured_from_the_reference_close() -> None:
    assert check.gap_bp(D("100"), D("101")) == D("100.00")
    assert check.gap_bp(D("100"), D("99.5")) == D("-50.00")


def test_gap_bp_is_unknown_without_a_reference_or_a_price() -> None:
    assert check.gap_bp(None, D("101")) is None
    assert check.gap_bp(D("100"), None) is None
    assert check.gap_bp(D("0"), D("101")) is None


def test_window_return_uses_first_open_and_last_close() -> None:
    bars = [minute_bar(0, "101", open_="100"), minute_bar(1, "104")]
    assert check.window_return(bars) == D("0.040000")
    assert check.window_return([]) is None


def test_receipt_lag_is_our_receipt_minus_the_bar_end() -> None:
    row = check.us_handover_row(
        "QQQ",
        prev_post_last=minute_bar(-60, "100", venue="NASD", segment="US_POST"),
        day_first=minute_bar(0, "101", lag_seconds=45),
        active=True,
    )
    assert row["day_market"]["receipt_lag_seconds"] == 45
    assert row["day_market"]["observed_at"] == BASE


def test_tape_receipt_lag_is_received_minus_the_provider_clock() -> None:
    received = datetime(2026, 12, 4, 8, 0, 20, tzinfo=KST)
    obs = check.tape_observation([tape_quote("080000", "99", "101", received)], DAY)
    assert obs is not None
    assert obs.observed_at == datetime(2026, 12, 4, 8, 0, tzinfo=KST)
    row = check.nxt_row(
        "000660",
        prior_close=D("100"),
        prior_received=None,
        tape=obs,
        tape_missing_reason=None,
        ntx=None,
        eligible=True,
    )
    assert row["book_tape"]["receipt_lag_seconds"] == 20
    assert row["book_tape"]["gap_bp"] == D("0.00")


# ---------------------------------------------------------------------------
# section 1: NXT pre-market
# ---------------------------------------------------------------------------
def test_missing_first_quote_is_not_observed_not_a_zero_gap() -> None:
    row = check.nxt_row(
        "005930",
        prior_close=D("70000"),
        prior_received=None,
        tape=None,
        tape_missing_reason="no_quote_on_day",
        ntx=None,
        eligible=True,
    )
    assert row["book_tape"]["status"] == "not_observed"
    assert row["book_tape"]["reason"] == "no_quote_on_day"
    assert row["book_tape"]["gap_bp"] is None
    assert row["ntx_bar"]["status"] == "not_observed"
    assert row["routable"] is None
    assert row["routable_reason"] == "not_observed"


def test_missing_prior_close_leaves_the_gap_unknown() -> None:
    ntx = Bar(
        time=datetime(2026, 12, 4, 8, 0, tzinfo=KST).astimezone(UTC),
        venue="NTX",
        open=D("101"),
        close=D("101"),
        retrieved_at=datetime(2026, 12, 4, 8, 1, 10, tzinfo=KST).astimezone(UTC),
    )
    row = check.nxt_row(
        "000660",
        prior_close=None,
        prior_received=None,
        tape=None,
        tape_missing_reason="no_book_tape_dir",
        ntx=ntx,
        eligible=True,
    )
    assert row["ntx_bar"]["status"] == "not_observed"
    assert row["ntx_bar"]["reason"] == "reference_missing"
    assert row["ntx_bar"]["receipt_lag_seconds"] == 10


def test_nxt_gap_and_routability_from_a_stored_ntx_bar() -> None:
    ntx = Bar(
        time=datetime(2026, 12, 4, 8, 20, tzinfo=KST).astimezone(UTC),
        venue="NTX",
        open=D("100.5"),
        close=D("100.5"),
        retrieved_at=datetime(2026, 12, 4, 8, 21, 5, tzinfo=KST).astimezone(UTC),
    )
    row = check.nxt_row(
        "000660",
        prior_close=D("100"),
        prior_received=None,
        tape=None,
        tape_missing_reason="no_book_tape_dir",
        ntx=ntx,
        eligible=True,
    )
    assert row["ntx_bar"]["status"] == "observed"
    assert row["ntx_bar"]["gap_bp"] == D("50.00")
    assert row["routable"] is True
    assert row["routable_reason"] == "nxt_pre_window_eligible"


def test_tape_one_sided_book_has_no_mid_price() -> None:
    received = datetime(2026, 12, 4, 8, 5, tzinfo=KST)
    quote = Quote(
        received_at=received,
        venue="NTX",
        bids=(BookLevel(price=D("99"), quantity=D("1")),),
        asks=(),
        provider_time="080500",
    )
    obs = check.tape_observation([quote], DAY)
    assert obs is not None
    assert obs.price is None
    assert obs.reason == "one_sided_book"


@pytest.mark.parametrize(
    ("eligible", "first", "expected"),
    [
        (None, datetime(2026, 12, 4, 8, 10, tzinfo=KST), (None, "eligibility_unknown")),
        (False, datetime(2026, 12, 4, 8, 10, tzinfo=KST), (False, "not_nxt_eligible")),
        (True, None, (None, "not_observed")),
        (
            True,
            datetime(2026, 12, 4, 9, 10, tzinfo=KST),
            (False, "outside_nxt_pre_window"),
        ),
        (
            True,
            datetime(2026, 12, 4, 8, 10, tzinfo=KST),
            (True, "nxt_pre_window_eligible"),
        ),
    ],
)
def test_nxt_routability_table(eligible, first, expected) -> None:
    assert check.nxt_routable(eligible, first) == expected


# ---------------------------------------------------------------------------
# section 2: US day market
# ---------------------------------------------------------------------------
def test_us_day_gap_is_measured_from_the_previous_after_hours_close() -> None:
    post = minute_bar(-60, "100", venue="NASD", segment="US_POST")
    first_day = minute_bar(0, "101", open_="101")
    row = check.us_handover_row(
        "NVDA", prev_post_last=post, day_first=first_day, active=True
    )
    assert row["prior_after_hours"]["gap_bp"] is None
    assert row["day_market"]["gap_bp"] == D("100.00")
    assert row["routable"] is True


def test_us_day_market_without_a_bar_is_not_observed() -> None:
    row = check.us_handover_row(
        "COIN", prev_post_last=None, day_first=None, active=True
    )
    assert row["day_market"]["status"] == "not_observed"
    assert row["day_market"]["reason"] == "no_day_market_bar"
    assert row["prior_after_hours"]["reason"] == "no_after_hours_bar"
    assert row["routable"] is None


def test_day_market_routability_table() -> None:
    bar = minute_bar(0, "101")
    assert check.day_market_routable(True, None) == (None, "not_observed")
    assert check.day_market_routable(None, bar) == (None, "universe_unknown")
    assert check.day_market_routable(False, bar) == (False, "not_active")
    assert check.day_market_routable(True, bar) == (
        True,
        "day_market_bar_stored_and_active",
    )


def test_one_bar_per_minute_prefers_the_listed_venue() -> None:
    toss = minute_bar(0, "101", venue="TOSS_INTEGRATED")
    kis = minute_bar(0, "150", venue="KIS_DAY")
    chosen = check.dedupe_by_minute([kis, toss], check.DAY_MARKET_VENUES)
    assert chosen == [toss]


# ---------------------------------------------------------------------------
# section 3: crypto transmission, aligned 5-minute buckets
# ---------------------------------------------------------------------------
def _series(
    prices: list[str], *, bars_per_bucket: int = 5, skip: set[int] = frozenset()
):
    out = []
    for bucket, price in enumerate(prices):
        if bucket in skip:
            continue
        for minute in range(bars_per_bucket):
            out.append(minute_bar(bucket * 5 + minute, price))
    return out


def _crypto(prices: list[str], skip: set[int] = frozenset()) -> list[Bar]:
    out = []
    for bucket, price in enumerate(prices):
        if bucket in skip:
            continue
        for minute in range(5):
            out.append(
                Bar(
                    time=BASE + timedelta(minutes=bucket * 5 + minute),
                    venue="upbit",
                    open=D(price),
                    close=D(price),
                )
            )
    return out


PRICES_US = ["100", "101", "99", "103", "102", "105", "104", "106", "108", "107"]
PRICES_CRYPTO = [str(D(p) * 2) for p in PRICES_US]


def test_correlation_is_one_for_proportional_series() -> None:
    us = _series(PRICES_US)
    crypto = _crypto(PRICES_CRYPTO)
    pairs = check.aligned_return_pairs(us, crypto)
    assert len(pairs) == 9
    assert check.pearson(pairs) == 1.0


def test_correlation_uses_only_buckets_present_on_both_sides() -> None:
    us = _series(PRICES_US)
    crypto = _crypto(PRICES_CRYPTO, skip={5})
    pairs = check.aligned_return_pairs(us, crypto)
    # buckets 5 and 6 each lose their return (bucket 5 is missing, so bucket 6
    # has no previous bucket on the crypto side): 9 - 2 = 7 pairs remain.
    assert len(pairs) == 7
    assert check.pearson(pairs) == 1.0


def test_correlation_needs_at_least_three_pairs() -> None:
    assert check.pearson([(0.1, 0.2), (0.2, 0.4)]) is None
    assert check.pearson([(0.1, 0.2), (0.2, 0.4), (0.3, 0.6)]) == 1.0
    assert check.pearson([(0.1, 0.2), (0.1, 0.4), (0.1, 0.6)]) is None


def test_window_coverage_rejects_a_late_start() -> None:
    bars = [minute_bar(10, "100"), minute_bar(11, "100")]
    assert not check.covers_window(bars, BASE, BASE + timedelta(minutes=12))
    early = [minute_bar(0, "100"), minute_bar(1, "100")]
    assert check.covers_window(early, BASE, BASE + timedelta(minutes=2))


def test_transmission_row_reports_both_legs_and_a_missing_leg() -> None:
    us = [minute_bar(m, p) for m, p in enumerate(["100", "101", "102", "103", "104"])]
    crypto = {
        "KRW-BTC": _crypto(PRICES_CRYPTO),
        "BTCUSDT": [],
    }
    row = check.transmission_row("QQQ", "us_day_market", us, crypto, True)
    assert row["status"] == "observed"
    assert row["us_return"] == check.window_return(us)
    upbit = row["legs"]["KRW-BTC"]
    # One US bucket only: no consecutive pair, so no correlation; the crypto
    # window is complete and flat (200 open, 200 close).
    assert upbit["reason"] is None
    assert upbit["return"] == D("0.000000")
    assert upbit["n_pairs"] == 0
    assert upbit["correlation"] is None
    assert row["legs"]["BTCUSDT"]["reason"] == "crypto_leg_absent"
    assert row["legs"]["BTCUSDT"]["return"] is None


def test_transmission_row_without_us_bars_is_not_observed() -> None:
    row = check.transmission_row("NVDA", "us_pre_market", [], {}, True)
    assert row["status"] == "not_observed"
    assert row["reason"] == "no_us_bars"


def test_incomplete_crypto_window_gives_no_return_but_keeps_the_pairs() -> None:
    us = _series(PRICES_US)
    crypto_bars = _crypto(PRICES_CRYPTO)[10:]  # starts 10 minutes late
    row = check.transmission_row(
        "MSTR", "us_day_market", us, {"KRW-BTC": crypto_bars}, True
    )
    leg = row["legs"]["KRW-BTC"]
    assert leg["reason"] == "crypto_window_incomplete"
    assert leg["return"] is None
    assert leg["n_pairs"] > 0


# ---------------------------------------------------------------------------
# book tape fixture: reading a real file through the reader
# ---------------------------------------------------------------------------
def _book_line(symbol: str, hour: str, bid: str, ask: str, received: str) -> str:
    fields = ["0"] * 65
    fields[0], fields[1], fields[2] = symbol, hour, "0"
    fields[3] = ask  # ASKP1
    fields[13] = bid  # BIDP1
    fields[23] = "10"  # ASKP_RSQN1
    fields[33] = "10"  # BIDP_RSQN1
    raw = "0|H0NXASP0|001|" + "^".join(fields)
    return json.dumps(
        {
            "kind": "book",
            "received_at": received,
            "market": "kr",
            "venue": "NXT",
            "tr": "H0NXASP0",
            "symbol": symbol,
            "provider_time": {"hour": hour},
            "raw": raw,
        }
    )


def test_first_nxt_quote_is_read_from_the_book_tape(tmp_path: Path) -> None:
    folder = tmp_path / "2026-12-03"  # 08:30 KST of 2026-12-04 is 23:30 UTC
    folder.mkdir()
    lines = [
        _book_line("000660", "083000", "1000", "1010", "2026-12-03T23:30:05+00:00"),
        _book_line("000660", "083500", "1002", "1012", "2026-12-03T23:35:05+00:00"),
    ]
    (folder / "kr.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    tapes = read_book_tape(tmp_path, DAY, ["000660"])
    tape = tapes["000660"]
    assert tape.status == "available"
    obs = check.tape_observation(tape.quotes, DAY)
    assert obs is not None
    assert obs.observed_at == datetime(2026, 12, 4, 8, 30, tzinfo=KST)
    assert obs.price == D("1005")
    assert obs.received_at == datetime(2026, 12, 3, 23, 30, 5, tzinfo=UTC)


def test_a_symbol_without_a_tape_is_not_observed(tmp_path: Path) -> None:
    tapes = read_book_tape(tmp_path, DAY, ["000660"])
    obs = check.tape_observation(tapes["000660"].quotes, DAY)
    assert obs is None
    assert tapes["000660"].status == "none"


# ---------------------------------------------------------------------------
# CLI and wiring
# ---------------------------------------------------------------------------
def test_the_default_symbols_match_the_p2_list() -> None:
    """P2_NXT_SYMBOLS is copied from the P2 list; this pins the two together.

    The list's one definition lives in the P2 limits module (hk 8457).
    """
    tree = ast.parse(
        (REPO / "app/services/kis_live_p2_limits.py").read_text(encoding="utf-8")
    )
    values = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "P2_SYMBOLS" for t in node.targets
        ):
            values = tuple(ast.literal_eval(node.value))
    assert values == check.P2_NXT_SYMBOLS


def test_cli_refuses_without_a_database_url(monkeypatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert check.main(["--date", "2026-12-04"]) == 2


def test_cli_refuses_to_overwrite_an_output(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://x@y/z")
    prefix = tmp_path / "out"
    (tmp_path / "out.md").write_text("keep", encoding="utf-8")
    assert check.main(["--date", "2026-12-04", "--out", str(prefix)]) == 2
    assert (tmp_path / "out.md").read_text(encoding="utf-8") == "keep"


def test_rendering_has_three_sections_and_string_decimals() -> None:
    result = {
        "date": "2026-12-04",
        "prior_kr_session": "2026-12-03",
        "prior_us_session": "2026-12-03",
        "book_tape_dir": None,
        "sections": {
            "nxt_pre": {"title": "t1", "rows": []},
            "us_day_market": {"title": "t2", "rows": []},
            "crypto_transmission": {"title": "t3", "rows": []},
        },
        "notes": ["n"],
    }
    markdown = check.render_markdown(result)
    assert markdown.count("## ") == 3
    payload = json.loads(check.render_json({**result, "price": D("1.5")}))
    assert payload["price"] == "1.5"


def test_queries_are_single_selects_on_the_closed_table_list() -> None:
    write_words = re.compile(
        r"\b(insert|update|delete|merge|truncate|alter|create|drop|grant)\b|for\s+update",
        re.IGNORECASE,
    )
    assert set(check.QUERIES) == {
        "krx_prior_close",
        "kr_universe",
        "ntx_bars",
        "us_bars",
        "us_universe",
        "crypto_bars",
    }
    for name, sql in check.QUERIES.items():
        head = sql.lstrip().split(None, 1)[0].lower()
        assert head in {"select", "with"}, name
        assert ";" not in sql, name
        assert not write_words.search(sql), name


FORBIDDEN_PREFIXES = (
    "app.services.brokers",
    "app.services.order",
    "app.services.execution",
    "app.services.approval",
    "app.services.mandate",
    "app.services.strategy_sleeves",
    "app.services.kis",
    "app.services.kiwoom",
    "app.services.toss",
    "app.services.nhplug",
    "app.services.upbit_krw_strategy",
    "app.services.kr_symbol_funnel",
    "app.mcp_server.tooling.order",
    "app.mcp_server.tooling.orders",
    "app.routers",
    "app.tasks",
    "app.flows",
)
LEAF_PACKAGES = frozenset({"app", "app.models", "app.services", "app.mcp_server"})


def _module_file(name: str) -> Path | None:
    parts = name.split(".")
    for candidate in (
        REPO.joinpath(*parts).with_suffix(".py"),
        REPO.joinpath(*parts, "__init__.py"),
    ):
        if candidate.is_file():
            return candidate
    return None


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return {name for name in found if name.split(".")[0] in {"app", "scripts"}}


def test_import_closure_reaches_no_order_or_broker_surface() -> None:
    seen: set[str] = set()
    queue = deque(["scripts.session_handover_check"])
    while queue:
        name = queue.popleft()
        if name in seen:
            continue
        seen.add(name)
        if name in LEAF_PACKAGES:
            continue
        path = _module_file(name)
        if path is not None:
            queue.extend(_imports(path) - seen)
    bad = sorted(
        name
        for name in seen
        if any(name == p or name.startswith(p + ".") for p in FORBIDDEN_PREFIXES)
    )
    assert not bad, f"the handover check reaches a forbidden module: {bad}"


def test_the_script_never_commits_flushes_or_adds() -> None:
    forbidden = re.compile(r"\.(commit|flush|add|add_all|merge|delete)\(")
    source = (REPO / "scripts/session_handover_check.py").read_text(encoding="utf-8")
    assert not forbidden.search(source)


def test_a_pearson_of_constant_returns_is_unknown() -> None:
    pairs = [(0.0, 0.1), (0.0, 0.2), (0.0, 0.3)]
    assert check.pearson(pairs) is None


def test_the_crypto_legs_are_the_spot_btc_pair() -> None:
    assert check.CRYPTO_LEGS == (("upbit", "KRW-BTC"), ("binance", "BTCUSDT"))
    assert check.US_SYMBOLS == ("QQQ", "NVDA", "MSTR", "COIN")
    assert timedelta(minutes=5) == check.BUCKET
    assert check.NXT_PRE_START.hour == 8 and check.NXT_PRE_END.minute == 50


def test_rendering_populated_rows_keeps_each_section_and_its_symbols() -> None:
    ntx = Bar(
        time=datetime(2026, 12, 4, 8, 20, tzinfo=KST).astimezone(UTC),
        venue="NTX",
        open=D("100.5"),
        close=D("100.5"),
        retrieved_at=datetime(2026, 12, 4, 8, 21, 5, tzinfo=KST).astimezone(UTC),
    )
    nxt = check.nxt_row(
        "000660",
        prior_close=D("100"),
        prior_received=None,
        tape=None,
        tape_missing_reason="no_book_tape_dir",
        ntx=ntx,
        eligible=True,
    )
    us = check.us_handover_row(
        "QQQ",
        prev_post_last=minute_bar(-60, "100", venue="NASD", segment="US_POST"),
        day_first=minute_bar(0, "101"),
        active=True,
    )
    legs = check.transmission_row(
        "QQQ",
        "us_day_market",
        _series(PRICES_US)[:10],
        {"KRW-BTC": _crypto(PRICES_CRYPTO)},
        True,
    )
    result = {
        "date": "2026-12-04",
        "prior_kr_session": "2026-12-03",
        "prior_us_session": "2026-12-03",
        "book_tape_dir": None,
        "sections": {
            "nxt_pre": {"title": "NXT", "rows": [nxt]},
            "us_day_market": {"title": "US", "rows": [us]},
            "crypto_transmission": {"title": "CRYPTO", "rows": [legs]},
        },
        "notes": ["observation only"],
    }
    markdown = check.render_markdown(result)
    assert markdown.count("## ") == 3
    assert "000660" in markdown and "QQQ" in markdown
    assert "not_observed" in markdown
    payload = json.loads(check.render_json(result))
    assert payload["sections"]["nxt_pre"]["rows"][0]["ntx_bar"]["gap_bp"] == "50.00"
