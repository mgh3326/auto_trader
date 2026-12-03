"""Demo mirror runner for the live-pair shadow (hk 7516).

Each terminal P4 live action becomes one demo IOC leg. The ledger row is the
durable claim: it is committed before the single POST, and an existing row is
never resent, only settled from Binance evidence. A P4 entry opens a root under
the shared ledger scope, which also refuses any foreign open root on the same
instrument (for example a TREND position). A P4 exit is a reduce-only child of
that root, sized to the demo position actually held.

Before any demo order the runner reads which symbols the TREND lane owns on the
shared demo account (hk 7643) and skips them with a closed reason; if that read
fails, every pair is blocked. A skipped or blocked action never claims or posts.
"""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.binance_demo_order_ledger import BinanceDemoOrderLedger
from app.services.brokers.binance.demo.errors import BinanceDemoOrderNotFound
from app.services.brokers.binance.demo.ledger.service import BinanceDemoLedgerService
from app.services.brokers.binance.futures_demo.execution_client import (
    BinanceFuturesDemoExecutionClient,
)
from app.services.brokers.binance.usdm_demo_live_pair.constants import (
    DEMO_HOST,
    MAX_BOOK_AGE_MS,
    PAIR_TAG,
    PRODUCT,
    ROOT_CAP,
    TERMINAL_STATUSES,
    assert_locked,
)
from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import P4Action
from app.services.brokers.binance.usdm_demo_live_pair.planning import (
    DemoBook,
    DemoLeg,
    PlanRefused,
    SymbolFilters,
    client_order_id,
    parse_filters,
    plan_mirror,
)
from app.services.brokers.binance.usdm_demo_live_pair.trend_lane import (
    BLOCK_TREND_UNREADABLE,
    TrendLane,
    TrendLaneReader,
    trend_skip_reason,
)

# Mirrors ledger repository RESERVATION_RESERVED. Not imported: the repository module
# may only be imported by the demo ledger service (AST guard in test_ledger_service).
RESERVATION_RESERVED = "reserved"
PAIR_WINDOW_MS = 2_000


class PairEvidenceUnavailable(ValueError):
    """Demo evidence cannot be proven yet; the leg stays claimed and query-only."""


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _ms() -> int:
    return time.time_ns() // 1_000_000


def _dec(value: object) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (ArithmeticError, ValueError):
        raise PairEvidenceUnavailable("unparseable demo evidence") from None
    if not parsed.is_finite():
        raise PairEvidenceUnavailable("non-finite demo evidence")
    return parsed


def _signed(side: str, qty: Decimal) -> Decimal:
    return qty if side == "BUY" else -qty


class PairRunner:
    def __init__(
        self,
        client: BinanceFuturesDemoExecutionClient,
        session: AsyncSession,
        *,
        trend_lane: TrendLaneReader,
    ) -> None:
        assert_locked()
        self.client = client
        self.session = session
        self.trend_lane = trend_lane
        self.ledger = BinanceDemoLedgerService(session)

    async def read_trend_lane(self) -> tuple[TrendLane | None, str | None]:
        """The TREND lane snapshot, or ``(None, error class)`` when unreadable."""
        try:
            lane = await self.trend_lane()
        except Exception as exc:  # noqa: BLE001 - any failure fails closed
            return None, type(exc).__name__
        if not isinstance(lane, TrendLane):
            return None, "TrendLaneUnreadable"
        return lane, None

    # ------------------------------------------------------------------
    # Ledger identity and evidence
    # ------------------------------------------------------------------
    async def row_for(self, action: P4Action) -> BinanceDemoOrderLedger | None:
        row = await self.ledger.get_by_client_order_id(
            client_order_id(action.claim_key)
        )
        if row is None:
            return None
        metadata = row.extra_metadata or {}
        if (
            metadata.get("source") != PAIR_TAG
            or metadata.get("pair_of") != action.claim_key
            or metadata.get("credential_fingerprint")
            != self.client.credential_fingerprint
            or row.product != PRODUCT
            or row.venue_host != DEMO_HOST
        ):
            raise PairEvidenceUnavailable("pair claim identity mismatch")
        return row

    async def expected_net(self, symbol: str, actions: Sequence[P4Action]) -> Decimal:
        """Signed demo position the pair ledger accounts for on one symbol.

        A leg with no settled IOC evidence makes the position unprovable, so the
        caller refuses instead of guessing a size.
        """
        net = Decimal(0)
        for action in actions:
            if action.symbol != symbol:
                continue
            row = await self.row_for(action)
            if row is None:
                continue
            ioc = (row.extra_metadata or {}).get("ioc")
            if ioc is None:
                # Query-only recovery: settle from Binance evidence, never resend.
                # A non-terminal or missing order still blocks the position.
                ioc = await self.settle(row, symbol)
            net += _signed(row.side, _dec(ioc["executed_qty"]))
        return net

    async def prove_account(self, symbol: str, expected: Decimal) -> None:
        state = await self.client.get_preparation_state(symbol=symbol)
        if state.leverage != 1 or state.margin_type != "isolated":
            raise PairEvidenceUnavailable("demo account must be isolated 1x")
        if state.position_amt != expected:
            raise PairEvidenceUnavailable("foreign or unexplained demo position")
        if await self.client.has_roundtrip_open_orders(symbol=symbol):
            raise PairEvidenceUnavailable("open order on the symbol")

    async def _book(self, symbol: str) -> DemoBook:
        body = await self.client.get_roundtrip_market_data(symbol=symbol)
        if not isinstance(body, dict) or type(body.get("time")) is not int:
            raise PairEvidenceUnavailable("demo book unavailable")
        return DemoBook(
            bid=_dec(body["bidPrice"]),
            ask=_dec(body["askPrice"]),
            time_ms=body["time"],
        )

    async def _filters(self, symbol: str) -> SymbolFilters:
        info = await self.client.get_symbol_info(symbol=symbol)
        if info.get("status") != "TRADING" or info.get("quoteAsset") != "USDT":
            raise PairEvidenceUnavailable("demo symbol not tradable in USDT")
        try:
            return parse_filters(info)
        except PlanRefused as exc:
            raise PairEvidenceUnavailable(
                f"demo filters invalid: {exc.reason}"
            ) from None

    def _metadata(self, action: P4Action, leg: DemoLeg) -> dict[str, Any]:
        return {
            "source": PAIR_TAG,
            "pair_of": action.claim_key,
            "credential_fingerprint": self.client.credential_fingerprint,
            "p4_signal_id": action.signal_id,
            "p4_side": action.side,
            "p4_is_exit": action.is_exit,
            "decision_quote": str(leg.reference),
        }

    # ------------------------------------------------------------------
    # Settlement from Binance evidence
    # ------------------------------------------------------------------
    async def settle(
        self, row: BinanceDemoOrderLedger, symbol: str, leg: DemoLeg | None = None
    ) -> dict[str, Any]:
        """Settle a claimed IOC from ``get_order``; idempotent once recorded."""
        known = (row.extra_metadata or {}).get("ioc")
        if known is not None:
            return known
        if row.lifecycle_state != "planned":
            raise PairEvidenceUnavailable("unexpected state for unsettled pair leg")
        try:
            order = await self.client.get_order(
                symbol=symbol, client_order_id=row.client_order_id
            )
        except BinanceDemoOrderNotFound:
            raise PairEvidenceUnavailable(
                "order not found; claim stays query-only"
            ) from None
        except httpx.HTTPError:
            raise PairEvidenceUnavailable(
                "order lookup failed; claim stays query-only"
            ) from None
        try:
            body = order.raw_response_redacted
            reducing = row.parent_client_order_id is not None
            filled = _dec(body["executedQty"])
            avg = _dec(body["avgPrice"])
            if (
                order.status not in TERMINAL_STATUSES
                or body.get("clientOrderId") != row.client_order_id
                or body.get("symbol") != symbol
                or not order.broker_order_id.isdigit()
                or order.side != row.side
                or order.order_type != "LIMIT"
                or body.get("timeInForce") != "IOC"
                or body.get("reduceOnly") is not reducing
                or body.get("positionSide") != "BOTH"
                or _dec(body["origQty"]) != row.qty
                or _dec(body["price"]) != row.price
                or not 0 <= filled <= row.qty
                or (order.status == "FILLED") != (filled == row.qty)
                or (filled > 0 and avg <= 0)
                or (filled == 0 and avg != 0)
            ):
                raise PairEvidenceUnavailable("terminal IOC evidence unavailable")
        except (KeyError, TypeError, AttributeError):
            raise PairEvidenceUnavailable(
                "terminal IOC evidence malformed; claim stays query-only"
            ) from None
        if leg is not None and (leg.side != row.side or leg.qty != row.qty):
            raise PairEvidenceUnavailable("claim disagrees with the planned leg")
        facts = {
            "broker_order_id": order.broker_order_id,
            "status": order.status,
            "executed_qty": str(filled),
            "avg_price": str(avg),
            "order_time": body["time"],
            "update_time": body["updateTime"],
        }
        await self._advance_to_settled(row, facts, filled)
        return facts

    async def _advance_to_settled(
        self, row: BinanceDemoOrderLedger, facts: dict[str, Any], filled: Decimal
    ) -> None:
        cid = row.client_order_id
        at = _now()
        await self.ledger.record_previewed(client_order_id=cid, now=at)
        await self.ledger.record_validated(client_order_id=cid, now=at)
        await self.ledger.record_submitted(
            client_order_id=cid, broker_order_id=facts["broker_order_id"], now=at
        )
        if filled:
            await self.ledger.record_filled(
                client_order_id=cid,
                now=at,
                extra_metadata_merge={
                    "ioc": facts,
                    "filled_qty": str(filled),
                    "filled_avg_price": facts["avg_price"],
                },
            )
        else:
            await self.ledger.record_cancelled(
                client_order_id=cid, now=at, extra_metadata_merge={"ioc": facts}
            )
        await self.session.commit()

    async def trade_evidence(
        self, symbol: str, facts: Mapping[str, Any], side: str
    ) -> dict[str, Any]:
        """Per-leg fee and realized PnL from the account's own trades."""
        executed = _dec(facts["executed_qty"])
        if executed == 0:
            return {
                "status": "complete",
                "fee": "0",
                "realized_pnl": "0",
                "fee_asset": "USDT",
            }
        try:
            trades = await self.client.get_roundtrip_trades(
                symbol=symbol, order_id=facts["broker_order_id"]
            )
        except (ValueError, KeyError, TypeError):
            return {"status": "unknown", "reason": "trades_unavailable"}
        qty = sum((_dec(t["qty"]) for t in trades), Decimal(0))
        identity_ok = all(
            str(t["orderId"]) == facts["broker_order_id"]
            and t["side"] == side
            and t["positionSide"] == "BOTH"
            for t in trades
        )
        if qty != executed or not identity_ok:
            return {"status": "unknown", "reason": "trades_do_not_cover_fill"}
        assets = {t["commissionAsset"] for t in trades}
        if assets != {"USDT"}:
            return {"status": "unknown", "reason": "fee_asset_not_usdt"}
        return {
            "status": "complete",
            "fee": str(sum((_dec(t["commission"]) for t in trades), Decimal(0))),
            "realized_pnl": str(
                sum((_dec(t["realizedPnl"]) for t in trades), Decimal(0))
            ),
            "fee_asset": "USDT",
        }

    async def _record_reconciled(
        self, row: BinanceDemoOrderLedger, evidence: dict[str, Any]
    ) -> None:
        at = _now()
        if row.lifecycle_state == "filled":
            await self.ledger.record_closed(client_order_id=row.client_order_id, now=at)
        await self.ledger.record_reconciled(
            client_order_id=row.client_order_id,
            now=at,
            extra_metadata_merge={"demo_evidence": evidence},
        )
        await self.session.commit()

    async def _funding(self, symbol: str, start_ms: int, end_ms: int) -> dict[str, Any]:
        if not start_ms <= end_ms:
            return {"status": "unknown", "reason": "invalid_window"}
        try:
            rows = await self.client.get_roundtrip_income(
                symbol=symbol,
                start_ms=start_ms,
                end_ms=end_ms,
                income_type="FUNDING_FEE",
            )
        except (ValueError, KeyError, TypeError):
            return {"status": "unknown", "reason": "funding_unavailable"}
        total = sum((_dec(r["income"]) for r in rows), Decimal(0))
        return {"status": "complete", "funding": str(total), "rows": len(rows)}

    # ------------------------------------------------------------------
    # One P4 action
    # ------------------------------------------------------------------
    async def plan_for(
        self, action: P4Action, actions: Sequence[P4Action]
    ) -> tuple[DemoLeg, DemoBook, SymbolFilters, Decimal]:
        expected = await self.expected_net(action.symbol, actions)
        await self.prove_account(action.symbol, expected)
        filters = await self._filters(action.symbol)
        book = await self._book(action.symbol)
        try:
            leg = plan_mirror(
                action,
                book=book,
                filters=filters,
                now_ms=_ms(),
                demo_position=expected,
            )
        except PlanRefused as refused:
            raise _Refused(refused.reason) from None
        return leg, book, filters, expected

    async def mirror(
        self,
        action: P4Action,
        actions: Sequence[P4Action],
        *,
        plan_only: bool = False,
        skip_reason: str | None = None,
    ) -> dict[str, Any]:
        """Mirror one P4 action; the single POST happens only after the claim commits.

        An existing claim is only settled from Binance evidence (query only), even
        on a TREND symbol. A new claim on a TREND symbol is skipped before any
        demo read or order.
        """
        cid = client_order_id(action.claim_key)
        existing = await self.row_for(action)
        if existing is not None:
            if plan_only:
                return {"claim_key": action.claim_key, "outcome": "already_claimed"}
            return await self._resume(existing, action, actions)
        if skip_reason is not None:
            return {
                "claim_key": action.claim_key,
                "symbol": action.symbol,
                "outcome": "skipped",
                "reason": skip_reason,
            }
        try:
            leg, book, _, _ = await self.plan_for(action, actions)
        except _Refused as refused:
            return {
                "claim_key": action.claim_key,
                "outcome": "refused",
                "reason": refused.reason,
            }
        if plan_only:
            return {
                "claim_key": action.claim_key,
                "outcome": "planned",
                "symbol": leg.symbol,
                "side": leg.side,
                "qty": str(leg.qty),
                "price": str(leg.price),
                "reduce_only": leg.reduce_only,
                "reference": str(leg.reference),
            }
        row = await self._claim(action, leg)
        if row is None:
            return {
                "claim_key": action.claim_key,
                "outcome": "refused",
                # An exit without a claimable demo parent, or an entry the
                # shared ledger refused (cap or a foreign open root).
                "reason": "no_demo_parent_root"
                if leg.reduce_only
                else "root_slot_refused",
            }
        if _ms() - book.time_ms > MAX_BOOK_AGE_MS:
            # The POST has not happened, so the claim can be closed as not sent.
            await self._close_not_sent(row, "book_stale_before_post")
            return {
                "claim_key": action.claim_key,
                "outcome": "refused",
                "reason": "book_stale_before_post",
            }
        try:
            await self.client.submit_order(
                symbol=leg.symbol,
                side=leg.side,
                order_type="LIMIT",
                qty=leg.qty,
                price=leg.price,
                time_in_force="IOC",
                client_order_id=cid,
                reduce_only=leg.reduce_only,
                position_side="BOTH",
                confirm=True,
            )
        except Exception:  # noqa: BLE001 - outcome is proven by get_order below
            pass
        return await self._resume(row, action, actions)

    async def _claim(
        self, action: P4Action, leg: DemoLeg
    ) -> BinanceDemoOrderLedger | None:
        instrument_id = await self.ledger.resolve_or_create_instrument(
            venue="binance",
            product=PRODUCT,
            venue_symbol=leg.symbol,
            base_asset=leg.symbol[:-4],
            quote_asset="USDT",
        )
        await self.session.commit()
        if not leg.reduce_only:
            reserved = await self.ledger.reserve_root_planned(
                instrument_id=instrument_id,
                product=PRODUCT,
                venue_host=DEMO_HOST,
                client_order_id=leg.client_order_id,
                side=leg.side,
                order_type="LIMIT",
                qty=leg.qty,
                price=leg.price,
                notional_usdt=leg.qty * leg.price,
                extra_metadata=self._metadata(action, leg),
                idempotency_metadata={"source": PAIR_TAG, "pair_of": action.claim_key},
                global_open_root_cap=ROOT_CAP,
                now=_now(),
            )
            await self.session.commit()
            if reserved.status != RESERVATION_RESERVED or reserved.row is None:
                return None
            return reserved.row
        parent_cid = client_order_id(action.entry_key) if action.entry_key else None
        parent = (
            await self.ledger.get_by_client_order_id(parent_cid) if parent_cid else None
        )
        if parent is None or parent.lifecycle_state in {"reconciled", "cancelled"}:
            return None
        row = await self.ledger.record_planned(
            instrument_id=parent.instrument_id,
            product=PRODUCT,
            venue_host=DEMO_HOST,
            client_order_id=leg.client_order_id,
            parent_client_order_id=parent.client_order_id,
            side=leg.side,
            order_type="LIMIT",
            qty=leg.qty,
            price=leg.price,
            notional_usdt=leg.qty * leg.price,
            extra_metadata=self._metadata(action, leg),
            now=_now(),
        )
        await self.session.commit()
        return row

    async def _close_not_sent(self, row: BinanceDemoOrderLedger, reason: str) -> None:
        facts = {
            "broker_order_id": None,
            "status": "NOT_SENT",
            "executed_qty": "0",
            "avg_price": "0",
            "reason": reason,
        }
        at = _now()
        await self.ledger.record_cancelled(
            client_order_id=row.client_order_id,
            now=at,
            extra_metadata_merge={"ioc": facts},
        )
        await self.ledger.record_reconciled(
            client_order_id=row.client_order_id,
            now=at,
            extra_metadata_merge={
                "demo_evidence": {
                    "status": "complete",
                    "fee": "0",
                    "realized_pnl": "0",
                    "fee_asset": "USDT",
                }
            },
        )
        await self.session.commit()

    async def _resume(
        self,
        row: BinanceDemoOrderLedger,
        action: P4Action,
        actions: Sequence[P4Action],
    ) -> dict[str, Any]:
        symbol = action.symbol
        if row.lifecycle_state == "reconciled":
            return {"claim_key": action.claim_key, "outcome": "already_mirrored"}
        try:
            facts = await self.settle(row, symbol)
        except PairEvidenceUnavailable as exc:
            return {
                "claim_key": action.claim_key,
                "outcome": "unresolved",
                "reason": str(exc),
            }
        filled = _dec(facts["executed_qty"])
        side = row.side
        if row.parent_client_order_id is None and filled > 0:
            # Entry root: stays open (blocking) until the account is flat again.
            net = await self.expected_net(symbol, actions)
            if net != 0:
                return {"claim_key": action.claim_key, "outcome": "entry_open"}
            return await self._reconcile_flat_root(row, symbol, actions, facts)
        evidence = await self.trade_evidence(symbol, facts, side)
        if row.parent_client_order_id is None:
            await self._record_reconciled(row, evidence)
            return {"claim_key": action.claim_key, "outcome": "entry_unfilled"}
        await self._record_reconciled(row, evidence)
        if await self.expected_net(symbol, actions) == 0:
            parent = await self.ledger.get_by_client_order_id(
                row.parent_client_order_id
            )
            if parent is not None and parent.lifecycle_state != "reconciled":
                parent_facts = (parent.extra_metadata or {}).get("ioc") or {}
                return await self._reconcile_flat_root(
                    parent, symbol, actions, parent_facts
                )
        return {
            "claim_key": action.claim_key,
            "outcome": "exit_filled",
            "qty": str(filled),
        }

    async def _reconcile_flat_root(
        self,
        root: BinanceDemoOrderLedger,
        symbol: str,
        actions: Sequence[P4Action],
        facts: Mapping[str, Any],
    ) -> dict[str, Any]:
        evidence = await self.trade_evidence(symbol, facts, root.side)
        # The funding window runs from the root's broker order time to the last
        # settled exit on this symbol, all read from demo evidence rows.
        end_times = [int(facts["update_time"])]
        # P4 exits name their entry by the P4 claim key; the demo root stores that
        # key as pair_of, while its client_order_id is the hashed demo id.
        root_claim_key = (root.extra_metadata or {}).get("pair_of")
        for action in actions:
            if action.symbol != symbol or action.entry_key != root_claim_key:
                continue
            child = await self.row_for(action)
            if child is None:
                # Never claimed (refused or blocked): no demo leg, nothing to fund.
                continue
            child_ioc = (child.extra_metadata or {}).get("ioc")
            if child_ioc is None:
                raise PairEvidenceUnavailable(
                    "claimed exit leg unsettled before funding window"
                )
            if _dec(child_ioc["executed_qty"]) == 0:
                # Zero fill (including a NOT_SENT close): no position, no funding.
                continue
            end_times.append(int(child_ioc["update_time"]))
        start = int(facts["order_time"])
        funding = await self._funding(symbol, start, max(end_times))
        await self._record_reconciled(root, {**evidence, "funding": funding})
        return {
            "claim_key": (root.extra_metadata or {}).get("pair_of"),
            "outcome": "reconciled",
            "evidence": evidence,
            "funding": funding,
        }

    async def run(
        self,
        actions: Sequence[P4Action],
        *,
        plan_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Mirror every action oldest first; one blocked symbol halts its later legs.

        The TREND lane is read once before any demo order. When it cannot be read,
        every action is blocked and nothing is claimed, settled or posted.
        """
        lane, error = await self.read_trend_lane()
        if lane is None:
            return [
                {
                    "claim_key": action.claim_key,
                    "symbol": action.symbol,
                    "outcome": "blocked",
                    "reason": BLOCK_TREND_UNREADABLE,
                    "error_class": error,
                }
                for action in actions
            ]
        blocked: set[str] = set()
        results: list[dict[str, Any]] = []
        for action in actions:
            if action.symbol in blocked:
                results.append(
                    {"claim_key": action.claim_key, "outcome": "blocked_by_prior_leg"}
                )
                continue
            try:
                results.append(
                    await self.mirror(
                        action,
                        actions,
                        plan_only=plan_only,
                        skip_reason=trend_skip_reason(action, lane, actions),
                    )
                )
            except (
                PairEvidenceUnavailable,
                BinanceDemoOrderNotFound,
                httpx.HTTPError,
            ) as exc:
                blocked.add(action.symbol)
                reason = (
                    str(exc)
                    if isinstance(exc, PairEvidenceUnavailable)
                    else type(exc).__name__
                )
                results.append(
                    {
                        "claim_key": action.claim_key,
                        "outcome": "unresolved",
                        "reason": reason,
                    }
                )
        return results


class _Refused(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
