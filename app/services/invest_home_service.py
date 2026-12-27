"""ROB-123 — read-only InvestHomeService.

이 모듈은 KIS / Upbit / manual(toss) holdings 를 read-only 로 합성한다.
mutation 경로(submit/cancel/modify/place_order/watch/order-intent/scheduler/worker)
모듈 import / 호출 금지. DB write/backfill/update/delete 금지.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

import sentry_sdk

from app.core.symbol import to_upbit_symbol
from app.schemas.invest_home import (
    Account,
    AccountKindLiteral,
    GroupedHolding,
    GroupedSourceBreakdown,
    Holding,
    HomeSummary,
    InvestHomeHiddenCounts,
    InvestHomeResponse,
    InvestHomeResponseMeta,
    InvestHomeWarning,
)

logger = logging.getLogger(__name__)

HOME_INCLUDED_SOURCES: frozenset[str] = frozenset(
    {"kis", "upbit", "toss_manual", "toss_api"}
)

_PAPER: frozenset[str] = frozenset(
    {"kis_mock", "kiwoom_mock", "alpaca_paper", "db_simulated"}
)
_MANUAL: frozenset[str] = frozenset(
    {"toss_manual", "pension_manual", "isa_manual", "kis_manual", "upbit_manual"}
)


class PortfolioSnapshotUnavailableError(RuntimeError):
    """Calendar held-key data is unavailable without a safe live fallback."""

    error_code = "portfolio_snapshot_unavailable"

    def __init__(
        self,
        reason: str,
        *,
        manual_pairs: list[tuple[str, str]] | None = None,
    ) -> None:
        self.reason = reason
        self.manual_pairs = manual_pairs or []
        super().__init__(f"{self.error_code}:{reason}")


def classify_account_kind(source: str) -> AccountKindLiteral:
    if source in _PAPER:
        return "paper"
    if source in _MANUAL:
        return "manual"
    return "live"  # kis, upbit


def _normalize_symbol(s: str) -> str:
    return s.strip().upper()


def _group_id(h: Holding) -> str:
    return f"{h.market}:{h.assetType}:{h.currency}:{_normalize_symbol(h.symbol)}"


def _is_tradeable_holding(h: Holding) -> bool:
    return h.sourceOfTruth and h.isTradeable and not h.manualOnly


def _sellable_quantity(h: Holding) -> float | None:
    if h.accountKind == "manual" or h.manualOnly:
        return 0.0
    if h.sellableQuantity is not None:
        return max(h.sellableQuantity, 0.0)
    # Unknown sellability must remain unknown. Home may display cache-aware raw
    # broker evidence, but order tools still perform their own fresh broker
    # preflight. In particular, None must not become a synthetic zero.
    return None


def _reference_quantity(h: Holding) -> float:
    if h.referenceQuantity is not None:
        return max(h.referenceQuantity, 0.0)
    if h.manualOnly or not _is_tradeable_holding(h):
        return max(h.quantity, 0.0)
    return 0.0


def _protection_state(items: Iterable[Holding]) -> str:
    """Return the most conservative state represented by a grouped row."""

    states = {holding.protectionState for holding in items}
    for state in ("shortfall", "unverified", "encroached", "covered"):
        if state in states:
            return state
    return "unprotected"


def _group_broker_sellable_quantity(items: Iterable[Holding]) -> float | None:
    """Sum raw evidence only when every tradeable source supplied it."""

    live_items = [item for item in items if _is_tradeable_holding(item)]
    if not live_items:
        return 0.0
    values = [item.brokerSellableQuantity for item in live_items]
    if any(value is None for value in values):
        return None
    return sum(value for value in values if value is not None)


def _group_tactical_sellable_quantity(items: Iterable[Holding]) -> float | None:
    """Sum tactical display headroom only when every live source has it."""

    live_items = [item for item in items if _is_tradeable_holding(item)]
    if not live_items:
        return 0.0
    values = [item.tacticalSellableQuantity for item in live_items]
    if any(value is None for value in values):
        return None
    return sum(value for value in values if value is not None)


def _group_sellable_observed(items: Iterable[Holding]) -> bool:
    live_items = [item for item in items if _is_tradeable_holding(item)]
    return bool(live_items) and all(item.sellableObserved for item in live_items)


def _filter_manual_holdings_for_toss_api(
    manual_holdings: Iterable[Holding],
    toss_api_holdings: Iterable[Holding],
) -> list[Holding]:
    toss_api_keys = {
        _group_id(holding)
        for holding in toss_api_holdings
        if holding.source == "toss_api"
    }
    if not toss_api_keys:
        return list(manual_holdings)
    return [
        holding
        for holding in manual_holdings
        if not (holding.source == "toss_manual" and _group_id(holding) in toss_api_keys)
    ]


def build_grouped_holdings(holdings: Iterable[Holding]) -> list[GroupedHolding]:
    buckets: dict[str, list[Holding]] = {}
    for h in holdings:
        buckets.setdefault(_group_id(h), []).append(h)

    out: list[GroupedHolding] = []
    for gid, items in buckets.items():
        first = items[0]
        total_qty = sum(h.quantity for h in items)
        tradeable_qty = sum(h.quantity for h in items if _is_tradeable_holding(h))
        sellable_parts = [_sellable_quantity(h) for h in items]
        sellable_qty: float | None = (
            None
            if any(part is None for part in sellable_parts)
            else sum(part for part in sellable_parts if part is not None)
        )
        pending_sell_qty = sum(
            h.pendingSellQuantity for h in items if _is_tradeable_holding(h)
        )
        broker_sellable_qty = _group_broker_sellable_quantity(items)
        tactical_sellable_qty = _group_tactical_sellable_quantity(items)
        sellable_observed = _group_sellable_observed(items)
        protected_qty = sum(h.protectedQuantity for h in items)
        protection_state = _protection_state(items)
        reference_qty = sum(_reference_quantity(h) for h in items)
        cost_vals = [h.costBasis for h in items]
        avg_cost: float | None = None
        cost_basis: float | None = None
        if all(v is not None for v in cost_vals) and total_qty > 0:
            cost_basis = sum(v for v in cost_vals if v is not None)
            avg_cost = cost_basis / total_qty

        known_native_values = [
            h.valueNative for h in items if h.valueNative is not None and h.quantity > 0
        ]
        known_native_quantities = [
            h.quantity for h in items if h.valueNative is not None and h.quantity > 0
        ]
        inferred_native_unit: float | None = None
        if known_native_values and sum(known_native_quantities) > 0:
            inferred_native_unit = sum(known_native_values) / sum(
                known_native_quantities
            )

        native_parts: list[float] = []
        for h in items:
            if h.valueNative is not None:
                native_parts.append(h.valueNative)
            elif inferred_native_unit is not None:
                native_parts.append(h.quantity * inferred_native_unit)
        value_native: float | None = (
            sum(native_parts) if len(native_parts) == len(items) else None
        )

        fx_rate: float | None = None
        fx_candidates = [
            h.valueKrw / h.valueNative
            for h in items
            if h.currency == "USD"
            and h.valueKrw is not None
            and h.valueNative is not None
            and h.valueNative > 0
        ]
        if fx_candidates:
            fx_rate = sum(fx_candidates) / len(fx_candidates)

        krw_parts: list[float] = []
        for h in items:
            if h.valueKrw is not None:
                krw_parts.append(h.valueKrw)
            elif h.currency == "KRW" and inferred_native_unit is not None:
                krw_parts.append(h.quantity * inferred_native_unit)
            elif h.currency == "USD" and inferred_native_unit is not None and fx_rate:
                krw_parts.append(h.quantity * inferred_native_unit * fx_rate)
        value_krw: float | None = (
            sum(krw_parts) if len(krw_parts) == len(items) else None
        )

        pnl_vals = [h.pnlKrw for h in items]
        pnl_krw: float | None = (
            sum(v for v in pnl_vals if v is not None)
            if all(v is not None for v in pnl_vals)
            else None
        )
        if pnl_krw is None and cost_basis is not None and value_krw is not None:
            if first.currency == "KRW":
                pnl_krw = value_krw - cost_basis
            elif first.currency == "USD" and fx_rate:
                pnl_krw = value_krw - cost_basis * fx_rate

        pnl_native_vals = [h.pnlNative for h in items]
        pnl_native: float | None = (
            sum(value for value in pnl_native_vals if value is not None)
            if all(value is not None for value in pnl_native_vals)
            else None
        )

        pnl_rate: float | None = None
        if cost_basis is not None and cost_basis > 0 and value_native is not None:
            pnl_rate = (value_native - cost_basis) / cost_basis

        price_states = {h.priceState for h in items}
        if "live" in price_states:
            price_state = "live"
        elif "stale" in price_states:
            price_state = "stale"
        else:
            price_state = "missing"

        out.append(
            GroupedHolding(
                groupId=gid,
                symbol=_normalize_symbol(first.symbol),
                market=first.market,
                assetType=first.assetType,
                assetCategory=first.assetCategory,
                displayName=first.displayName,
                currency=first.currency,
                totalQuantity=total_qty,
                tradeableQuantity=tradeable_qty,
                sellableQuantity=sellable_qty,
                sellableObserved=sellable_observed,
                brokerSellableQuantity=broker_sellable_qty,
                protectedQuantity=protected_qty,
                tacticalSellableQuantity=tactical_sellable_qty,
                protectionState=protection_state,
                pendingSellQuantity=pending_sell_qty,
                referenceQuantity=reference_qty,
                averageCost=avg_cost,
                costBasis=cost_basis,
                valueNative=value_native,
                valueKrw=value_krw,
                pnlKrw=pnl_krw,
                pnlNative=pnl_native,
                pnlRate=pnl_rate,
                priceState=price_state,
                includedSources=sorted({h.source for h in items}),
                sourceBreakdown=[
                    GroupedSourceBreakdown(
                        holdingId=h.holdingId,
                        accountId=h.accountId,
                        source=h.source,
                        accountKind=h.accountKind,
                        quantity=h.quantity,
                        averageCost=h.averageCost,
                        costBasis=h.costBasis,
                        valueNative=h.valueNative,
                        valueKrw=h.valueKrw,
                        pnlKrw=h.pnlKrw,
                        pnlNative=h.pnlNative,
                        pnlRate=h.pnlRate,
                        sourceOfTruth=h.sourceOfTruth,
                        isTradeable=h.isTradeable,
                        manualOnly=h.manualOnly,
                        sellableQuantity=_sellable_quantity(h),
                        sellableObserved=h.sellableObserved,
                        brokerSellableQuantity=h.brokerSellableQuantity,
                        protectedQuantity=h.protectedQuantity,
                        tacticalSellableQuantity=h.tacticalSellableQuantity,
                        protectionState=h.protectionState,
                        pendingSellQuantity=h.pendingSellQuantity,
                        referenceQuantity=_reference_quantity(h),
                    )
                    for h in items
                ],
            )
        )
    return out


def build_home_summary(accounts: Iterable[Account]) -> HomeSummary:
    included = [a for a in accounts if a.includedInHome]
    excluded = [a for a in accounts if not a.includedInHome]
    total = sum(a.valueKrw for a in included)
    cost_vals = [a.costBasisKrw for a in included]
    cost_basis: float | None = (
        sum(v for v in cost_vals if v is not None)
        if cost_vals and all(v is not None for v in cost_vals)
        else None
    )
    pnl_krw: float | None = None
    pnl_rate: float | None = None
    if cost_basis is not None and cost_basis > 0:
        pnl_krw = total - cost_basis
        pnl_rate = pnl_krw / cost_basis
    return HomeSummary(
        includedSources=sorted({a.source for a in included}),
        excludedSources=sorted({a.source for a in excluded}),
        totalValueKrw=total,
        costBasisKrw=cost_basis,
        pnlKrw=pnl_krw,
        pnlRate=pnl_rate,
    )


def _holding_cost_basis_krw(h: Holding) -> float | None:
    """Return cost basis converted to KRW when reliable conversion is available."""

    if h.costBasis is None:
        return None
    if h.currency == "KRW":
        return h.costBasis
    if h.currency == "USD":
        if h.valueKrw is not None and h.valueNative is not None and h.valueNative > 0:
            return h.costBasis * (h.valueKrw / h.valueNative)
        if h.valueKrw is not None and h.pnlKrw is not None:
            return h.valueKrw - h.pnlKrw
    return None


def build_account_from_holdings(
    *,
    account_id: str,
    display_name: str,
    source: str,
    holdings: Iterable[Holding],
) -> Account:
    """Build a manual Account from a fixed set of holdings.

    Only holdings with a reliable current KRW value are included in value/cost/PnL
    math. Unpriced manual holdings stay visible in the holdings list with warnings,
    but they must not fabricate losses by contributing cost basis without value.
    ``valueKrw`` intentionally sums to ``0.0`` (not fabricated) when nothing in
    ``holdings`` has a known value — the account identity (id/name/source) is
    still preserved regardless of pricing (ROB-1310 SHOULD-1).
    """

    holdings = list(holdings)
    valued_holdings = [h for h in holdings if h.valueKrw is not None]
    value_krw = sum(h.valueKrw for h in valued_holdings if h.valueKrw is not None)

    converted_costs = [_holding_cost_basis_krw(h) for h in valued_holdings]
    cost_basis_krw: float | None = None
    pnl_krw: float | None = None
    pnl_rate: float | None = None
    if valued_holdings and all(v is not None for v in converted_costs):
        cost_basis_krw = sum(v for v in converted_costs if v is not None)
        pnl_krw = value_krw - cost_basis_krw
        if cost_basis_krw > 0:
            pnl_rate = pnl_krw / cost_basis_krw

    return Account(
        accountId=account_id,
        displayName=display_name,
        source=source,  # type: ignore[arg-type]
        accountKind="manual",
        includedInHome=True,
        valueKrw=value_krw,
        costBasisKrw=cost_basis_krw,
        pnlKrw=pnl_krw,
        pnlRate=pnl_rate,
        cashBalances=Account.model_fields["cashBalances"].default_factory(),
        buyingPower=Account.model_fields["buyingPower"].default_factory(),
    )


def build_manual_account_from_holdings(holdings: Iterable[Holding]) -> Account | None:
    """Build the synthetic Toss/manual account without poisoning home PnL."""

    toss_holdings = [h for h in holdings if h.source == "toss_manual"]
    if not toss_holdings:
        return None
    return build_account_from_holdings(
        account_id="toss_manual_account",
        display_name="Toss 수동",
        source="toss_manual",
        holdings=toss_holdings,
    )


def recompute_manual_accounts_for_published_holdings(
    accounts: Iterable[Account],
    holdings: Iterable[Holding],
) -> list[Account]:
    """Recompute manual Account totals from the exact holdings list being published.

    ROB-1310 BLOCKER-1: ``_filter_manual_holdings_for_toss_api`` drops
    ``toss_manual`` holdings that duplicate a ``toss_api`` holding from the
    *published* holdings list, but the reader-supplied ``Account.valueKrw``
    was computed before that filter ran. Recomputing per account from the
    already-filtered holdings keeps ``homeSummary``/account totals equal to
    the sum of the holdings actually returned — a duplicate filtered out of
    one account's holdings is also removed from that account's value, instead
    of silently double-counting it.
    """

    holdings_by_account: dict[str, list[Holding]] = {}
    for holding in holdings:
        holdings_by_account.setdefault(holding.accountId, []).append(holding)

    out: list[Account] = []
    for account in accounts:
        account_holdings = holdings_by_account.get(account.accountId, [])
        if not account_holdings:
            # Every holding this account had was filtered out (e.g. fully
            # duplicated by toss_api); do not publish a stale/empty account.
            continue
        out.append(
            build_account_from_holdings(
                account_id=account.accountId,
                display_name=account.displayName,
                source=account.source,
                holdings=account_holdings,
            )
        )
    return out


@dataclass(frozen=True)
class _SourceFetchResult:
    accounts: list[Account]
    holdings: list[Holding]
    warning: InvestHomeWarning | None = None
    hidden_holdings: list[Holding] = field(default_factory=list)
    hidden_counts: InvestHomeHiddenCounts = field(
        default_factory=InvestHomeHiddenCounts
    )
    # ROB-1310 R8: a reader that aggregates several account sources (the
    # manual reader, post-W2) may need to attribute one failure per source
    # instead of collapsing them onto whichever source happens to be first.
    # ``warning`` stays the primary/compat slot; the rest live here.
    extra_warnings: list[InvestHomeWarning] = field(default_factory=list)
    failed_markets: frozenset[str] = frozenset()

    @property
    def all_warnings(self) -> list[InvestHomeWarning]:
        """Every warning this source emits, primary first."""

        emitted = [self.warning] if self.warning is not None else []
        emitted.extend(self.extra_warnings)
        return emitted


@dataclass(frozen=True)
class _AccountPanelView:
    """Slim view used by /account-panel.

    Skips the flat ``holdings`` response field and ``hidden_holdings`` /
    ``hidden_counts`` tracking that the panel UI does not consume.
    ``groupedHoldings`` is still assembled from the collected holdings.
    """

    homeSummary: HomeSummary
    accounts: list[Account]
    groupedHoldings: list[GroupedHolding]
    warnings: list[InvestHomeWarning]


async def _fetch_reader_result(
    fetcher: Callable[..., Awaitable[_SourceFetchResult]],
    *,
    span_name: str,
    source: str,
    user_id: int,
    include_paper: bool,
    paper_sources: frozenset[str] | None,
) -> _SourceFetchResult:
    with sentry_sdk.start_span(op="invest.home.reader", name=span_name) as span:
        span.set_tag("source", source)
        span.set_tag("include_paper", include_paper)
        if paper_sources is not None:
            span.set_tag("paper_sources", ",".join(sorted(paper_sources)))
        try:
            return await fetcher(user_id=user_id)
        except Exception as exc:
            logger.warning(
                "[invest_home] %s fetch failed: %s",
                source,
                exc,
                exc_info=True,
            )
            return _SourceFetchResult(
                accounts=[],
                holdings=[],
                warning=InvestHomeWarning(
                    source=source,
                    message=str(exc) or type(exc).__name__,
                ),
            )


class InvestHomeService:
    """Read-only 합성 서비스. mutation 경로 호출 금지."""

    def __init__(
        self,
        *,
        kis_reader,
        upbit_reader,
        manual_reader,
        toss_api_reader=None,
        paper_readers: Sequence[object] | None = None,
        snapshot_cache=None,
    ) -> None:
        self._kis = kis_reader
        self._upbit = upbit_reader
        self._manual = manual_reader
        self._toss_api = toss_api_reader
        self._paper_readers: Sequence[object] = paper_readers or []
        self._snapshot_cache = snapshot_cache

    @staticmethod
    def _snapshot_cache_usable(snapshot_cache) -> bool:
        return snapshot_cache is not None and bool(
            getattr(snapshot_cache, "usable", True)
        )

    @staticmethod
    def _protection_identity(
        holding: Holding,
    ) -> tuple[str, str, str] | None:
        """Map a live display row to the same key dialect as its ledger."""

        # A live Toss account can be readable while its order-mutation gate is
        # off. Protection is still display evidence in that state, so do not
        # conflate the mutation gate with whether this is a live broker row.
        if holding.accountKind != "live" or holding.manualOnly:
            return None
        if holding.source == "kis" and holding.market in {"KR", "US"}:
            return "kis_live", holding.market.lower(), holding.symbol
        if holding.source == "toss_api" and holding.market in {"KR", "US"}:
            return "toss_live", holding.market.lower(), holding.symbol
        if holding.source == "upbit" and holding.market == "CRYPTO":
            return "upbit_live", "crypto", to_upbit_symbol(holding.symbol)
        return None

    async def _apply_protection_projection(
        self,
        holdings: Iterable[Holding],
    ) -> None:
        """Attach read-only protection state without rewriting broker totals.

        The broker readers emit raw sellable evidence.  This composition seam
        is the only place invest-home turns it into the mode-dependent tactical
        display quantity, so source DTOs remain usable by fresh order paths.
        """

        from app.services.protected_quantity_service import (
            ProtectedQuantityValidationError,
            ProtectionStateUnavailable,
            apply_position_protection,
            clear_protection_batch_caches,
            normalize_protection_key,
            prefetch_protection_heads,
        )

        async def project(holding: Holding, identity: tuple[str, str, str]) -> None:
            scope, market, symbol = identity
            raw_sellable = holding.brokerSellableQuantity
            if raw_sellable is None and holding.sellableObserved:
                # Cached pre-#728 rows have no separate broker field.  Retain
                # their existing display value in off/shadow rather than
                # fabricating a different one; sellableObserved still makes an
                # active protection state unverified and blocks L2 sends.
                raw_sellable = holding.sellableQuantity
            try:
                output: dict[str, Any] = await apply_position_protection(
                    {
                        "quantity": holding.quantity,
                        # Keep the existing display field intact in off and
                        # shadow.  broker_sellable_quantity separately carries
                        # only evidence we know came from the broker.
                        "sellable_quantity": holding.sellableQuantity,
                        "broker_sellable_quantity": raw_sellable,
                        "sellable_observed": holding.sellableObserved,
                    },
                    account_scope=scope,
                    market=market,
                    symbol=symbol,
                )
            except (
                ProtectedQuantityValidationError,
                ProtectionStateUnavailable,
            ):
                # Read surfaces preserve the broker value during an unavailable
                # policy projection. The live G guards repeat the lookup under
                # fail-closed rules before every send.
                holding.brokerSellableQuantity = raw_sellable
                holding.protectionState = "unverified"
                return
            holding.brokerSellableQuantity = output.get(
                "broker_sellable_quantity", raw_sellable
            )
            holding.protectedQuantity = float(output.get("protected_quantity", 0.0))
            holding.tacticalSellableQuantity = output.get("tactical_sellable_quantity")
            holding.protectionState = output.get("protection_state", "unverified")
            if "sellable_quantity" in output:
                holding.sellableQuantity = output["sellable_quantity"]

        targets = [
            (holding, identity)
            for holding in holdings
            if (identity := self._protection_identity(holding)) is not None
        ]
        keys = []
        for _, (scope, market, symbol) in targets:
            try:
                keys.append(
                    normalize_protection_key(
                        account_scope=scope, market=market, symbol=symbol
                    )
                )
            except ProtectedQuantityValidationError:
                # Leave invalid identities to the existing unverified projection.
                continue

        try:
            # Populate the read-side cache before gather copies the context.
            await prefetch_protection_heads(keys)
            await asyncio.gather(
                *(project(holding, identity) for holding, identity in targets)
            )
        finally:
            clear_protection_batch_caches()

    async def _get_home_from_snapshot(
        self,
        *,
        user_id: int,
        include_paper: bool,
        paper_sources: frozenset[str] | None,
    ) -> InvestHomeResponse:
        from app.services.portfolio_snapshot import (
            deserialize_portfolio_snapshot,
            portfolio_snapshot_scope,
            serialize_portfolio_snapshot,
        )

        scope = portfolio_snapshot_scope(
            user_id=user_id,
            include_paper=include_paper,
            paper_sources=paper_sources,
        )

        async def fetch_payload() -> dict[str, object]:
            return serialize_portfolio_snapshot(
                await self._get_home_uncached(
                    user_id=user_id,
                    include_paper=include_paper,
                    paper_sources=paper_sources,
                )
            )

        for _attempt in range(2):
            try:
                payload = await self._snapshot_cache.get_or_fetch(scope, fetch_payload)
            except TimeoutError:
                # BLOCKER-2: a bounded wait for a healthy-but-slow owner is
                # correct (see _owner_wait_budget_seconds), but the hard bound
                # itself must never surface as a raw unhandled TimeoutError to
                # /invest home or MCP holdings callers. Translate it into the
                # same typed, sanitized availability contract the calendar
                # 503 path already uses.
                raise PortfolioSnapshotUnavailableError(
                    "owner_wait_exhausted"
                ) from None
            try:
                return deserialize_portfolio_snapshot(payload)
            except Exception:
                # CAS invalidation is followed by another shared acquisition;
                # a late corrupt observer must never delete a newer valid
                # replacement or perform an uncoupled direct composition.
                await self._snapshot_cache.delete(
                    scope,
                    expected_payload=payload,
                )
        raise PortfolioSnapshotUnavailableError("snapshot_payload_invalid") from None

    async def get_held_pairs(
        self,
        *,
        user_id: int,
        include_paper: bool = False,
        paper_sources: frozenset[str] | None = None,
    ) -> list[tuple[str, str]]:
        """Read only held-symbol keys for calendar/signal relation ranking.

        This deliberately avoids constructing the full home projection. The
        held-key projection must come from the shared snapshot or the direct
        manual DB key reader. A cold/invalid/unavailable live snapshot raises a
        typed error instead of running full broker readers or returning a
        misleading manual-only subset.
        """
        from app.services.portfolio_snapshot import (
            HELD_KEY_MARKETS,
            held_key_symbol,
            held_pairs_from_portfolio_snapshot,
            portfolio_snapshot_scope,
        )

        cache_usable = self._snapshot_cache_usable(self._snapshot_cache)
        scope = portfolio_snapshot_scope(
            user_id=user_id,
            include_paper=include_paper,
            paper_sources=paper_sources,
        )
        payload = await self._snapshot_cache.get(scope) if cache_usable else None
        if payload is not None:
            try:
                return held_pairs_from_portfolio_snapshot(payload)
            except Exception:
                await self._snapshot_cache.delete(
                    scope,
                    expected_payload=payload,
                )

        manual_reader = self._manual
        manual_pairs: list[tuple[str, str]] = []
        if hasattr(manual_reader, "fetch_held_pairs"):
            try:
                raw_pairs = await manual_reader.fetch_held_pairs(user_id=user_id)
            except Exception as exc:
                logger.warning(
                    "Manual held-key projection failed (%s)", type(exc).__name__
                )
                raise PortfolioSnapshotUnavailableError(
                    "held_key_projection_unavailable"
                ) from None
            # ROB-1310: the manual fallback must speak the same held-key
            # dialect as the snapshot projection, not strip()/upper().
            manual_pairs = [
                (str(market).lower(), held_key_symbol(market, symbol))
                for market, symbol in raw_pairs
                if str(market).lower() in HELD_KEY_MARKETS
                and held_key_symbol(market, symbol)
            ]

        reason = (
            "snapshot_cache_unusable"
            if not cache_usable
            else "held_key_projection_missing_or_invalid"
        )
        raise PortfolioSnapshotUnavailableError(
            reason,
            manual_pairs=sorted(set(manual_pairs)),
        )

    async def get_symbol_holding(
        self,
        *,
        user_id: int,
        market: str,
        symbol: str,
        include_paper: bool = False,
        paper_sources: frozenset[str] | None = None,
    ) -> GroupedHolding | None:
        """ROB-1314 — project one symbol's holding from the shared snapshot.

        Read-path only seam for stock detail: instead of running every reader
        through the account panel, answer the single (market, symbol) question
        from the ROB-1310 composed snapshot. When no shared snapshot surface
        exists the composition runs once (previous behavior) so a holding badge
        is never fabricated nor silently dropped; a hung/invalid snapshot
        surfaces as the typed availability error and callers mark the response
        accordingly. Sellable quantities stay excluded from this projection —
        order preflight keeps its fresh broker authority.
        """
        from app.services.portfolio_snapshot import HELD_KEY_MARKETS, held_key_symbol

        normalized_market = str(market).lower()
        if normalized_market not in HELD_KEY_MARKETS:
            return None
        wanted_key = held_key_symbol(normalized_market, symbol)

        if self._snapshot_cache_usable(self._snapshot_cache):
            home = await self._get_home_from_snapshot(
                user_id=user_id,
                include_paper=include_paper,
                paper_sources=paper_sources,
            )
        else:
            home = await self._get_home_uncached(
                user_id=user_id,
                include_paper=include_paper,
                paper_sources=paper_sources,
            )

        for group in home.groupedHoldings:
            if str(group.market).lower() != normalized_market:
                continue
            if held_key_symbol(normalized_market, str(group.symbol)) == wanted_key:
                return group
        return None

    async def get_home(
        self,
        *,
        user_id: int,
        include_paper: bool = False,
        paper_sources: frozenset[str] | None = None,
    ) -> InvestHomeResponse:
        if self._snapshot_cache_usable(self._snapshot_cache):
            return await self._get_home_from_snapshot(
                user_id=user_id,
                include_paper=include_paper,
                paper_sources=paper_sources,
            )
        return await self._get_home_uncached(
            user_id=user_id,
            include_paper=include_paper,
            paper_sources=paper_sources,
        )

    async def _get_home_uncached(
        self,
        *,
        user_id: int,
        include_paper: bool = False,
        paper_sources: frozenset[str] | None = None,
    ) -> InvestHomeResponse:
        warnings: list[InvestHomeWarning] = []
        accounts: list[Account] = []
        holdings: list[Holding] = []
        hidden_holdings: list[Holding] = []
        hidden_counts = InvestHomeHiddenCounts()

        live_sources = ["kis", "upbit"]
        live_tasks = [
            _fetch_reader_result(
                self._kis.fetch,
                span_name="invest.home.kis",
                source="kis",
                user_id=user_id,
                include_paper=include_paper,
                paper_sources=paper_sources,
            ),
            _fetch_reader_result(
                self._upbit.fetch,
                span_name="invest.home.upbit",
                source="upbit",
                user_id=user_id,
                include_paper=include_paper,
                paper_sources=paper_sources,
            ),
        ]
        if self._toss_api is not None:
            live_sources.append("toss_api")
            live_tasks.append(
                _fetch_reader_result(
                    self._toss_api.fetch,
                    span_name="invest.home.toss_api",
                    source="toss_api",
                    user_id=user_id,
                    include_paper=include_paper,
                    paper_sources=paper_sources,
                )
            )

        live_results = await asyncio.gather(*live_tasks)
        toss_api_holdings: list[Holding] = []

        for source, result in zip(live_sources, live_results, strict=True):
            warnings.extend(result.all_warnings)

            if source == "toss_api":
                if result.holdings or result.accounts:
                    accounts.extend(result.accounts)
                    holdings.extend(result.holdings)
                    toss_api_holdings = list(result.holdings)
                continue

            accounts.extend(result.accounts)
            holdings.extend(result.holdings)
            hidden_holdings.extend(result.hidden_holdings)
            hidden_counts.upbitInactive += result.hidden_counts.upbitInactive
            hidden_counts.upbitDust += result.hidden_counts.upbitDust

        manual_result = await _fetch_reader_result(
            self._manual.fetch,
            span_name="invest.home.manual",
            source="toss_manual",
            user_id=user_id,
            include_paper=include_paper,
            paper_sources=paper_sources,
        )
        manual_holdings = _filter_manual_holdings_for_toss_api(
            manual_result.holdings, toss_api_holdings
        )
        manual_accounts = recompute_manual_accounts_for_published_holdings(
            manual_result.accounts, manual_holdings
        )
        accounts.extend(manual_accounts)
        holdings.extend(manual_holdings)
        warnings.extend(manual_result.all_warnings)
        if not manual_result.accounts:
            toss_account = build_manual_account_from_holdings(manual_holdings)
            if toss_account is not None:
                accounts.append(toss_account)

        if include_paper:
            for reader in self._paper_readers:
                reader_source: str = getattr(reader, "source", None) or "kis_mock"
                if paper_sources is not None and reader_source not in paper_sources:
                    continue
                with sentry_sdk.start_span(
                    op="invest.home.reader",
                    name=f"invest.home.{reader_source}",
                ) as span:
                    span.set_tag("source", reader_source)
                    span.set_tag("include_paper", True)
                    if paper_sources is not None:
                        span.set_tag("paper_sources", ",".join(sorted(paper_sources)))
                    try:
                        result = await reader.fetch(user_id=user_id)  # type: ignore[union-attr]
                        accounts.extend(result.accounts)
                        holdings.extend(result.holdings)
                        warnings.extend(result.all_warnings)
                    except Exception as exc:
                        src_name = type(reader).__name__
                        logger.warning(
                            "[invest_home] paper reader %s failed: %s",
                            src_name,
                            exc,
                            exc_info=True,
                        )
                        if reader_source in _PAPER:
                            warnings.append(
                                InvestHomeWarning(
                                    source=reader_source, message=type(exc).__name__
                                )  # type: ignore[arg-type]
                            )

        await self._apply_protection_projection([*holdings, *hidden_holdings])

        return InvestHomeResponse(
            homeSummary=build_home_summary(accounts),
            accounts=accounts,
            holdings=holdings,
            groupedHoldings=build_grouped_holdings(holdings),
            meta=InvestHomeResponseMeta(
                warnings=warnings,
                hiddenCounts=hidden_counts,
                hiddenHoldings=hidden_holdings,
            ),
        )

    async def build_account_panel_view(
        self,
        *,
        user_id: int,
        include_paper: bool = False,
        paper_sources: frozenset[str] | None = None,
    ) -> _AccountPanelView:
        """Slim path for /account-panel — skips the flat holdings response field
        and hidden_holdings/hidden_counts tracking.

        Runs the same reader fetches as get_home() (live/manual + optionally paper).
        groupedHoldings is still assembled from the collected holdings; only the
        flat ``holdings`` response field and Upbit hidden-counts tracking are
        omitted since the panel UI does not use them.
        """
        if self._snapshot_cache_usable(self._snapshot_cache):
            home = await self.get_home(
                user_id=user_id,
                include_paper=include_paper,
                paper_sources=paper_sources,
            )
            return _AccountPanelView(
                homeSummary=home.homeSummary,
                accounts=home.accounts,
                groupedHoldings=home.groupedHoldings,
                warnings=home.meta.warnings,
            )

        with sentry_sdk.start_span(
            op="invest.account_panel", name="invest.account_panel.build"
        ) as outer:
            outer.set_tag("include_paper", include_paper)
            if paper_sources is not None:
                outer.set_tag("paper_sources", ",".join(sorted(paper_sources)))

            warnings: list[InvestHomeWarning] = []
            accounts: list[Account] = []
            holdings: list[Holding] = []

            live_sources = ["kis", "upbit"]
            live_tasks = [
                _fetch_reader_result(
                    self._kis.fetch,
                    span_name="invest.home.kis",
                    source="kis",
                    user_id=user_id,
                    include_paper=include_paper,
                    paper_sources=paper_sources,
                ),
                _fetch_reader_result(
                    self._upbit.fetch,
                    span_name="invest.home.upbit",
                    source="upbit",
                    user_id=user_id,
                    include_paper=include_paper,
                    paper_sources=paper_sources,
                ),
            ]
            if self._toss_api is not None:
                live_sources.append("toss_api")
                live_tasks.append(
                    _fetch_reader_result(
                        self._toss_api.fetch,
                        span_name="invest.home.toss_api",
                        source="toss_api",
                        user_id=user_id,
                        include_paper=include_paper,
                        paper_sources=paper_sources,
                    )
                )

            live_results = await asyncio.gather(*live_tasks)
            toss_api_holdings: list[Holding] = []

            for source, result in zip(live_sources, live_results, strict=True):
                warnings.extend(result.all_warnings)

                if source == "toss_api":
                    if result.holdings or result.accounts:
                        accounts.extend(result.accounts)
                        holdings.extend(result.holdings)
                        toss_api_holdings = list(result.holdings)
                    continue

                accounts.extend(result.accounts)
                holdings.extend(result.holdings)

            manual_result = await _fetch_reader_result(
                self._manual.fetch,
                span_name="invest.home.manual",
                source="toss_manual",
                user_id=user_id,
                include_paper=include_paper,
                paper_sources=paper_sources,
            )
            manual_holdings = _filter_manual_holdings_for_toss_api(
                manual_result.holdings, toss_api_holdings
            )
            manual_accounts = recompute_manual_accounts_for_published_holdings(
                manual_result.accounts, manual_holdings
            )
            accounts.extend(manual_accounts)
            holdings.extend(manual_holdings)
            warnings.extend(manual_result.all_warnings)
            if not manual_result.accounts:
                toss_account = build_manual_account_from_holdings(manual_holdings)
                if toss_account is not None:
                    accounts.append(toss_account)

            if include_paper:
                for reader in self._paper_readers:
                    reader_source: str = getattr(reader, "source", None) or "kis_mock"
                    if paper_sources is not None and reader_source not in paper_sources:
                        continue
                    with sentry_sdk.start_span(
                        op="invest.home.reader",
                        name=f"invest.home.{reader_source}",
                    ) as span:
                        span.set_tag("source", reader_source)
                        span.set_tag("include_paper", True)
                        if paper_sources is not None:
                            span.set_tag(
                                "paper_sources", ",".join(sorted(paper_sources))
                            )
                        try:
                            result = await reader.fetch(user_id=user_id)  # type: ignore[union-attr]
                            accounts.extend(result.accounts)
                            holdings.extend(result.holdings)
                            warnings.extend(result.all_warnings)
                        except Exception as exc:
                            src_name = type(reader).__name__
                            logger.warning(
                                "[invest_home] paper reader %s failed: %s",
                                src_name,
                                exc,
                                exc_info=True,
                            )
                            if reader_source in _PAPER:
                                warnings.append(
                                    InvestHomeWarning(
                                        source=reader_source, message=type(exc).__name__
                                    )  # type: ignore[arg-type]
                                )

            await self._apply_protection_projection(holdings)

            return _AccountPanelView(
                homeSummary=build_home_summary(accounts),
                accounts=accounts,
                groupedHoldings=build_grouped_holdings(holdings),
                warnings=warnings,
            )
