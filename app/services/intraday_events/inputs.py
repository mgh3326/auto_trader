"""Stored-only inputs for the manual KR recorder."""

from collections.abc import Collection
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.disclosures.timing import StoredDisclosureRow, disclosure_timing
from app.services.intraday_events.detect import Bar
from app.services.intraday_events.model import KST, Event, fingerprint, identity
from app.services.kr_session_replay.model import QuoteTape
from app.services.kr_symbol_universe_service import list_active_kr_symbol_names
from app.services.market_events.normalizers import dart_base_report_name
from app.services.news_entity_matcher import match_kr_universe_symbols

_BARS = text("""
    SELECT b.symbol, b.venue, b.session_segment AS session, b.time_utc AS start,
           b.retrieved_at AS received_at, b.source, b.batch_id, b.open AS opening,
           b.close, b.volume, b.value AS turnover,
           r.revised_at, r.close AS revised_close, r.volume AS revised_volume,
           r.value AS revised_turnover
    FROM research.kr_candles_1m b
    LEFT JOIN research.kr_auction_minute_revisions r
      ON (b.time_utc, b.symbol, b.venue) = (r.time_utc, r.symbol, r.venue)
      AND r.revised_at <= :detected
    WHERE b.session_date_kst = :day AND b.time_utc < :end
      AND b.retrieved_at <= :detected AND b.symbol IN :symbols
""").bindparams(bindparam("symbols", expanding=True))

_CLOSES = text("""
    SELECT p.symbol, p.close_price, p.listed_shares AS prior_shares,
           c.listed_shares AS current_shares,
           p.first_received_at AS prior_received_at,
           greatest(p.first_received_at, c.first_received_at) AS verified_at
    FROM public.krx_official_daily p
    LEFT JOIN public.krx_official_daily c ON c.symbol = p.symbol
      AND c.session_date = :current_day AND c.first_received_at <= :detected
    WHERE p.session_date = :day AND p.first_received_at <= :detected
      AND p.close_price > 0
""")

_DISCLOSURES = text("""
    SELECT e.id, e.symbol, e.title, e.category, e.event_date, e.published_at,
           e.published_precision, e.published_date, e.published_offset, e.first_received_at, e.source,
           e.source_event_id, e.raw_payload_json, e.provider_created_at,
           e.provider_created_raw, e.revised_at, e.backfilled, e.updated_at, e.created_at, f.id AS revenue_id, f.revenue, f.source_collected_at AS revenue_collected_at
    FROM public.market_events e
    LEFT JOIN LATERAL (
        SELECT id, revenue, source_collected_at FROM public.financial_fundamentals_snapshots
        WHERE market = 'kr' AND symbol = e.symbol AND source = 'dart'
          AND period_type = 'annual' AND currency = 'KRW' AND revenue > 0
          AND EXTRACT(YEAR FROM period_end_date) = EXTRACT(YEAR FROM e.event_date) - 1
          AND filing_date <= e.event_date AND source_collected_at <= :detected
        ORDER BY period_end_date DESC, filing_date DESC, id DESC LIMIT 1
    ) f ON true
    WHERE e.market = 'kr' AND e.source IN ('dart', 'naver_disclosure')
      AND e.event_date BETWEEN :floor AND :day AND e.symbol IS NOT NULL
      AND e.created_at <= :detected
    ORDER BY e.event_date, e.source, e.id
""")

_DART_COVERAGE = text("""
    SELECT partition_date
    FROM public.market_event_ingestion_partitions
    WHERE market = 'kr' AND source = 'dart' AND category = 'disclosure'
      AND partition_date BETWEEN :floor AND :coverage_day
      AND status = 'succeeded' AND finished_at <= :detected
      AND started_at >= LEAST(
          CAST(:through AS timestamptz),
          (CAST(partition_date + 1 AS timestamp) AT TIME ZONE 'Asia/Seoul')
      )
""")


_DISCLOSURE_SNAPSHOT = text(f"""
    WITH filings AS ({_DISCLOSURES}), partitions AS ({_DART_COVERAGE})
    SELECT filings.*, proof.covered
    FROM (
        SELECT CAST(:through AS timestamptz) <= CAST(:detected AS timestamptz)
          AND COUNT(DISTINCT partition_date) = :partition_count AS covered
        FROM partitions
    ) proof
    LEFT JOIN filings ON true
    ORDER BY filings.event_date, filings.source, filings.id
""")


_NEWS = """
    SELECT a.id, a.url, a.title, a.summary, a.published_at, a.revised_at,
           a.published_precision, a.first_received_at, r.symbol, r.source,
           r.relation_type, r.relation_evidence, r.created_at,
           CAST(NULL AS uuid) AS event_id, CAST(NULL AS text) AS evidence_ref
    FROM public.news_articles a
    JOIN public.news_article_related_symbols r ON r.article_id = a.id
    WHERE r.market = 'kr'
      AND r.relation_type = 'direct' AND r.relation_evidence IS NOT NULL
      AND r.symbol IN :symbols
      AND (a.published_at AT TIME ZONE 'Asia/Seoul')::date BETWEEN :floor AND :day
      AND (a.first_received_at IS NULL OR a.first_received_at <= :detected)
""".strip()


_NEWS_SNAPSHOT = text(f"""
    {_NEWS}
    UNION ALL
    SELECT DISTINCT a.id, a.url, a.title, a.summary, a.published_at, a.revised_at,
           a.published_precision, a.first_received_at, e.symbol,
           CAST(NULL AS text) AS source, CAST(NULL AS text) AS relation_type,
           CAST(NULL AS jsonb) AS relation_evidence, CAST(NULL AS timestamp) AS created_at,
           e.event_id, v.evidence_ref
    FROM review.intraday_events e
    JOIN review.intraday_event_revisions v ON v.event_id = e.event_id
    JOIN public.news_articles a
      ON CAST(a.id AS text) = v.payload->'evidence'->'source_ids'->>0
    WHERE e.scope = :scope AND e.event_date = :price_day AND e.kind = 'price'
      AND v.operation = 'evidence_linked' AND v.payload->>'kind' = 'news'
      AND a.revised_at <= :detected
    ORDER BY id, symbol, source, created_at
""").bindparams(bindparam("symbols", expanding=True))


def news_relation(row) -> bool:
    evidence = row["relation_evidence"]
    return (
        evidence.get("judgment_state") != "pending"
        and evidence.get("kind") == "title_or_summary_name_match"
    )


def news_verification(
    row,
    detected: datetime,
    matched_symbols: Collection[str],
) -> tuple[bool, datetime | None]:
    if not news_relation(row) or row["symbol"] not in matched_symbols:
        return False, None
    evidence = row["relation_evidence"]
    revised = row["revised_at"]
    if revised is not None and revised > detected:
        return False, None
    raw_clock = evidence.get("verified_at")
    if not isinstance(raw_clock, str):
        # Both legacy writers used the same source and different naive zones.
        return True, None
    try:
        verified = datetime.fromisoformat(raw_clock)
    except ValueError:
        return True, None
    if verified.utcoffset() is None:
        return True, None
    if verified > detected:
        return False, None
    return True, max(verified, revised) if revised is not None else verified


async def read_bars(db: AsyncSession, **params) -> list[Bar]:
    rows = (await db.execute(_BARS, params)).mappings()
    bars = []
    for row in rows:
        values = dict(row)
        correction = {
            name: values.pop(name)
            for name in (
                "revised_at",
                "revised_close",
                "revised_volume",
                "revised_turnover",
            )
        }
        values["correction"] = (
            correction if correction["revised_at"] is not None else None
        )
        batch = values.pop("batch_id") or ""
        historical = "backfill" in batch.lower() or batch.startswith("promote-")
        values["source_id"] = f"{row['source']}:{batch}:{row['start'].isoformat()}"
        values["backfilled"] = historical or not batch
        bars.append(Bar(**values))
    return bars


def verified_previous_closes(rows) -> dict[str, Decimal]:
    return {
        row["symbol"]: row["close_price"]
        for row in rows
        if row["prior_shares"] is not None
        and row["prior_shares"] > 0
        and row["prior_shares"] == row["current_shares"]
    }


async def read_closes(
    db: AsyncSession,
    day: date,
    current_day: date,
    detected: datetime,
) -> tuple[dict[str, tuple[Decimal, datetime]], dict[str, tuple[Decimal, datetime]]]:
    rows = (
        (
            await db.execute(
                _CLOSES,
                {
                    "day": day,
                    "current_day": current_day,
                    "detected": detected,
                },
            )
        )
        .mappings()
        .all()
    )
    verified = verified_previous_closes(rows)
    return {
        row["symbol"]: (verified[row["symbol"]], row["verified_at"])
        for row in rows
        if row["symbol"] in verified
    }, {row["symbol"]: (row["close_price"], row["prior_received_at"]) for row in rows}


def classify(title: str, category: str) -> str | None:
    report = dart_base_report_name(title)
    if "공급계약" in report or "판매계약" in report:
        return "order_win"
    if "거래정지" in report and "해제" not in report:
        return "trading_halt"
    if any(
        term in report for term in ("유상증자", "전환사채발행", "신주인수권부사채발행")
    ):
        return "capital_raise"
    if "전망" in report or "가이던스" in report:
        return "guidance"
    if category == "earnings" or any(
        term in report for term in ("영업실적", "잠정실적")
    ):
        return "earnings"
    return None


def _contract_amount(raw: dict) -> Decimal | None:
    for key in ("contract_amount_krw", "cntrct_amount", "계약금액"):
        value = raw.get(key)
        if value is None or isinstance(value, (bool, dict, list)):
            continue
        try:
            amount = Decimal(str(value).replace(",", ""))
        except InvalidOperation:
            continue
        if amount.is_finite() and amount > 0:
            return amount
    return None


def disclosure_events(rows, scope: str, detected: datetime) -> list[Event]:
    groups: dict[tuple[str, str], list] = {}
    for row in rows:
        raw = row["raw_payload_json"] or {}
        receipt = raw.get("dart_rcept_no") or (
            row["source_event_id"] if row["source"] == "dart" else None
        )
        ref = (
            f"dart:{receipt}"
            if receipt
            else f"{row['source']}:{row['source_event_id'] or row['id']}"
        )
        groups.setdefault((row["symbol"], ref), []).append(row)
    result = []
    for (symbol, ref), group in groups.items():
        group.sort(key=lambda row: (row["source"] != "dart", str(row["id"])))
        known = [
            row
            for row in group
            if (
                row["first_received_at"] is None or row["first_received_at"] <= detected
            )
            and (row.get("revised_at") is None or row["revised_at"] <= detected)
            and (
                row.get("revised_at") is not None
                or row.get("updated_at") is None
                or row["updated_at"] <= detected
            )
        ]
        if not known:
            # The source upserts in place and cannot reconstruct the old payload.
            row = group[0]
            result.append(
                Event(
                    identity("disclosure-v1", scope, "kr", symbol, ref),
                    symbol,
                    None,
                    None,
                    "disclosure",
                    None,
                    row["event_date"],
                    "date",
                    None,
                    detected,
                    "direct",
                    {
                        "category": None,
                        "time_unconfirmed": True,
                        "disclosure_version_unproven": True,
                    },
                    "disclosure_history_gap",
                )
            )
            continue
        group = known
        official = group[0]
        title = official["title"] or ""
        category = classify(title, official["category"])
        timing = disclosure_timing(
            official["event_date"].isoformat(),
            [
                StoredDisclosureRow(
                    source=row["source"],
                    published_at=row["published_at"],
                    published_date=row.get("published_date"),
                    published_offset=row.get("published_offset"),
                    published_precision=row["published_precision"],
                    provider_created_at=row.get("provider_created_at"),
                    provider_created_raw=row.get("provider_created_raw"),
                    receipt_text=(row["raw_payload_json"] or {}).get("rcept_dt"),
                )
                for row in group
            ],
        )
        precision = timing["published_precision"]
        moment = (
            datetime.fromisoformat(timing["published_at"])
            if precision in {"minute", "second"}
            else None
        )
        received = min(
            (
                row["first_received_at"]
                for row in group
                if row["first_received_at"] and not row["backfilled"]
            ),
            default=None,
        )
        # A generic upsert advances updated_at even for identical input.
        # It can make the version uncertain, but cannot prove a late revision.
        version_unproven = any(
            row.get("revised_at") is None
            and row.get("updated_at") is not None
            and (row.get("created_at") is None or row["updated_at"] > row["created_at"])
            for row in group
        )
        revision_clocks = [row["revised_at"] for row in group if row.get("revised_at")]
        official_receipt = (
            official["first_received_at"] if not official["backfilled"] else None
        )
        if official_receipt is not None:
            revision_clocks.append(official_receipt)
        verified_at = max(revision_clocks, default=None)
        raw = official["raw_payload_json"] or {}
        amount = _contract_amount(raw) if category == "order_win" else None
        revenue = official["revenue"] if category == "order_win" else None
        ratio = amount * 100 / revenue if amount is not None and revenue else None
        result.append(
            Event(
                identity("disclosure-v1", scope, "kr", symbol, ref),
                symbol,
                None,
                None,
                "disclosure",
                moment,
                official["event_date"],
                precision,
                received,
                detected,
                "direct",
                {
                    "source_ids": [
                        {
                            "source": row["source"],
                            "source_event_id": row["source_event_id"],
                            "market_event_id": row["id"],
                            "first_received_at": row["first_received_at"],
                        }
                        for row in group
                    ],
                    "title": title,
                    "category": category,
                    "time_unconfirmed": moment is None,
                    "filing_kind": "amended"
                    if (
                        title.lstrip().startswith(
                            ("[기재정정]", "[첨부정정]", "[변경등록]")
                        )
                        or raw.get("original_rcept_no")
                    )
                    else "new",
                    "contract_amount_krw": amount,
                    "annual_revenue_krw": revenue,
                    "contract_pct_annual_revenue": ratio,
                    "annual_revenue_source_id": official["revenue_id"]
                    if revenue
                    else None,
                    "annual_revenue_collected_at": official.get("revenue_collected_at")
                    if revenue
                    else None,
                    "verified_at": verified_at,
                    "material_revised_at": official.get("revised_at"),
                    "disclosure_version_unproven": version_unproven,
                    "publication_source": timing["published_at_source"],
                },
            )
        )
    return result


async def read_evidence(
    db: AsyncSession, scope: str, symbols: set[str], *, through: datetime, **params
) -> tuple[list[Event], bool, list]:
    coverage_day = (through.astimezone(KST) - timedelta(microseconds=1)).date()
    snapshot = (
        (
            await db.execute(
                _DISCLOSURE_SNAPSHOT,
                params
                | {
                    "through": through,
                    "coverage_day": coverage_day,
                    "partition_count": (coverage_day - params["floor"]).days + 1,
                },
            )
        )
        .mappings()
        .all()
    )
    result = disclosure_events(
        (row for row in snapshot if row["id"] is not None), scope, params["detected"]
    )
    news = (
        (
            await db.execute(
                _NEWS_SNAPSHOT, params | {"symbols": sorted(symbols), "scope": scope}
            )
        )
        .mappings()
        .all()
    )
    universe = await list_active_kr_symbol_names(db)
    result.extend(
        news_events(
            (row for row in news if row["event_id"] is None),
            scope,
            params["detected"],
            universe,
        )
    )
    return (
        result,
        snapshot[0]["covered"],
        [row for row in news if row["event_id"] is not None],
    )


def news_events(rows, scope: str, detected: datetime, universe) -> list[Event]:
    result = []
    selected = {}
    matches_by_article = {}
    spans_by_article: dict[object, dict[str, tuple[int, int]]] = {}
    universe = tuple(sorted(universe))
    for row in rows:
        if not news_relation(row):
            continue
        article = row["id"]
        if article not in matches_by_article:
            spans_by_article[article] = {}
            matches_by_article[article] = {
                match.symbol: match
                for match in match_kr_universe_symbols(
                    f"{row['title'] or ''}\n{row['summary'] or ''}",
                    universe,
                    spans=spans_by_article[article],
                )
            }
        matches = matches_by_article[article]
        accepted, verified = news_verification(row, detected, matches.keys())
        revised = row["revised_at"]
        retract = (
            row["symbol"] not in matches and revised is not None and revised <= detected
        )
        if not accepted and not retract:
            continue
        key = article, row["symbol"]
        if key not in selected or (selected[key][1] is None and verified is not None):
            selected[key] = row, verified, retract
    for row, verified, retract in selected.values():
        published = row["published_at"]
        if published is None and not retract:
            continue
        event_day = (published or row["revised_at"]).astimezone(KST).date()
        matched_text = f"{row['title'] or ''}\n{row['summary'] or ''}"
        text_digest = fingerprint(matched_text)
        match = matches_by_article[row["id"]].get(row["symbol"])
        version = fingerprint(
            (
                row["id"],
                row["revised_at"],
                text_digest,
                published,
                row["published_precision"],
                row["first_received_at"],
                row["relation_type"],
                row["relation_evidence"],
                row["symbol"],
                match.matched_term if match else None,
                spans_by_article[row["id"]].get(row["symbol"]),
            )
        )

        result.append(
            Event(
                identity("news-v1", scope, "kr", row["symbol"], row["url"]),
                row["symbol"],
                None,
                None,
                "news",
                row["published_at"],
                event_day,
                row["published_precision"] or "unknown",
                row["first_received_at"],
                detected,
                row["relation_type"],
                {
                    "source_ids": [row["id"]],
                    "url": row["url"],
                    "title": row["title"],
                    "verified_at": verified,
                    "content_revised_at": row["revised_at"],
                    "relation_evidence": row["relation_evidence"],
                    "matcher_version": "kr-full-name-v1",
                    "name_dictionary": [list(pair) for pair in universe],
                    "matched_text_digest": text_digest,
                    "article_match_version": version,
                    **({"matched_text": matched_text} if retract else {}),
                },
                "news_relation_retracted" if retract else None,
            )
        )
    return result


def with_book(event: Event, tape: QuoteTape | None, seconds: int) -> Event:
    moment = event.first_received_at
    if event.venue != "NXT" or not tape or not moment or tape.status != "available":
        return event
    if tape.covered_until is None or moment > tape.covered_until:
        return event
    quote = max(
        (q for q in tape.quotes if q.received_at <= moment),
        key=lambda q: q.received_at,
        default=None,
    )
    if quote is None:
        return event
    age = moment - quote.received_at
    broken = any(quote.received_at <= clock <= moment for clock in tape.resyncs)
    if broken:
        return event
    state = "stale" if age > timedelta(seconds=seconds) else "fresh"
    return replace(
        event,
        payload=event.payload
        | {
            "book_freshness": state,
            "book_received_at": quote.received_at,
            "book_age_seconds": age.total_seconds(),
        },
    )
