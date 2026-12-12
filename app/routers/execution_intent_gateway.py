"""ROB-1461 — HTTP binding for the E1 intent gateway (fillwire ROB-1457).

This router is served only by the loopback process in
``app/execution_intent_gateway_server.py``. ``app.main`` does not include it, so
the public API cannot reach it.

The gate order is: route setting (404), machine token (403 or 401), then the
request. A session cookie cannot stand in for the token, because that process has
no session middleware. The confirm header is the per-action confirmation: it must
equal the body's idempotency key, and anything else makes E1 answer
``confirm_required``.

A child request cannot create an intent: a body with any field outside E1's child
request is refused, so a caller cannot name an account. The one way to create an
intent is ``POST /level-plans/{plan_id}/versions/{version}/intents`` (hk 8214), which
runs the level plan issuer over a stored plan version: the body names no account,
price or quantity, only the holding and, for a reduce row, the legs. The account is
the stored row's (hk 8352): a ``live`` row is issued for ``kis_live`` by the same
issuer, any other row for ``kis_mock``.
"""

from __future__ import annotations

import dataclasses
import hmac
import json
import logging
import os
from datetime import UTC, datetime
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.schemas.execution_intent import (
    UPBIT_LIVE_ACCOUNT,
    misshaped_submit_identity,
    parse_child_request,
)
from app.services.execution_intent_gateway.account_control import (
    PostgresAccountControlStore,
)
from app.services.execution_intent_gateway.alpaca_paper_forwarder import (
    AlpacaPaperEvidence,
    AlpacaPaperPath,
)
from app.services.execution_intent_gateway.binance_demo_forwarder import (
    BinanceDemoForwarder,
)
from app.services.execution_intent_gateway.binance_demo_gateway import (
    BinanceDemoGatewayPath,
)
from app.services.execution_intent_gateway.binance_demo_reads import (
    SqlBinanceDemoReads,
)
from app.services.execution_intent_gateway.binance_demo_store import BinanceDemoStore
from app.services.execution_intent_gateway.decisions import MOCK_ACCOUNTS, Refusal
from app.services.execution_intent_gateway.exposure import (
    build_kis_exposure,
    build_upbit_exposure,
)
from app.services.execution_intent_gateway.gateway import (
    GATEWAY_ENABLED_ENV,
    GatewayOutcome,
    IntentGateway,
)
from app.services.execution_intent_gateway.kis_live_forwarder import KisLiveForwarder
from app.services.execution_intent_gateway.kis_mock_forwarder import KisMockForwarder
from app.services.execution_intent_gateway.kis_us_day_shadow import KisUsDayShadowPath
from app.services.execution_intent_gateway.level_plan_funding import Funding
from app.services.execution_intent_gateway.level_plan_funding_io import (
    KisLiveCashReader,
    KisMockCashReader,
    KisMockReduceQuantityReader,
    SqlAccountLock,
    SqlFundingRecorder,
    TossLiveCashReader,
    UpbitCashReader,
    UpbitPositionReader,
)
from app.services.execution_intent_gateway.level_plan_issue_http import (
    AlpacaPaperIssueDeps,
    BinanceDemoIssueDeps,
    InvalidIssueRequest,
    IssueBody,
    IssueDeps,
    LiveIssueDeps,
    TossLiveIssueDeps,
    UpbitLiveIssueDeps,
    VersionNotFound,
    confirm_text,
    issue_version,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    ALPACA_PAPER_ACCOUNT,
    TOSS_LIVE_ACCOUNT,
    kis_live_account_ref,
    kis_mock_account_ref,
    toss_live_account_ref,
)
from app.services.execution_intent_gateway.level_plan_source import (
    SqlAlpacaPaperFacts,
    SqlLevelPlanSource,
    SqlLiveFacts,
    SqlTossFacts,
    SqlUpbitFacts,
)
from app.services.execution_intent_gateway.plan_binding import SqlPlanGuard
from app.services.execution_intent_gateway.query import (
    IntentFillsReader,
    LedgerEvidenceReader,
    SqlLedgerEvidenceReader,
    build_reconciliation,
    child_json,
    reconciliation_json,
)
from app.services.execution_intent_gateway.store import (
    GatewayReader,
    SqlAlchemyGatewayStore,
)
from app.services.execution_intent_gateway.toss_live_gateway_forwarder import (
    TossLiveGatewayForwarder,
)
from app.services.execution_intent_gateway.upbit_account_reads import (
    upbit_avg_buy_price,
    upbit_cooldown_active,
    upbit_plan_avg_buy_price,
)
from app.services.execution_intent_gateway.upbit_decisions import UPBIT_ACCOUNTS
from app.services.execution_intent_gateway.upbit_gateway import UpbitGatewayPath
from app.services.execution_intent_gateway.upbit_live_forwarder import (
    UpbitLiveForwarder,
    live_enabled,
)
from app.services.execution_intent_gateway.upbit_query import (
    build_upbit_reconciliation,
    filled_by_uuid,
    upbit_child_json,
    upbit_reconciliation_json,
)
from app.services.execution_intent_gateway.upbit_shadow_forwarder import (
    UpbitShadowForwarder,
)
from app.services.execution_intent_gateway.upbit_store import UpbitGatewayStore
from app.services.kis_mock_runner.control import PostgresKillSwitchStore
from app.services.strategy_sleeves.account_binding import configured_upbit_account_ref

logger = logging.getLogger(__name__)

CONFIRM_HEADER: Final = "X-Execution-Intent-Confirm"
#: E1's largest child request is far below this. fillwire bounds its answer too.
_MAX_BODY_BYTES: Final = 4_096
_JSON_MEDIA_TYPE: Final = "application/json"


def require_route_enabled() -> None:
    """Route off looks like no route at all, before the token or any DB access."""
    if settings.EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED is not True:
        raise HTTPException(status_code=404)


def require_gateway_token(request: Request) -> None:
    expected = settings.EXECUTION_INTENT_GATEWAY_TOKEN
    header = settings.EXECUTION_INTENT_GATEWAY_TOKEN_HEADER.strip()
    if not expected or not header:
        raise HTTPException(status_code=403, detail="gateway_token_not_configured")
    supplied = request.headers.get(header, "")
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="invalid_gateway_token")


router = APIRouter(
    prefix="/execution-intents",
    tags=["execution-intent-gateway"],
    dependencies=[Depends(require_route_enabled), Depends(require_gateway_token)],
)


def get_upbit_store() -> UpbitGatewayStore:
    return UpbitGatewayStore(
        AsyncSessionLocal, plan_guard=SqlPlanGuard(AsyncSessionLocal)
    )


def get_upbit_path() -> UpbitGatewayPath:
    """hk 5441: the ``upbit_live`` account. Shadow by construction unless the
    intent is live **and** ``EXECUTION_INTENT_GATEWAY_UPBIT_LIVE_ENABLED`` is
    exactly ``true``; the forwarder checks that again before the order service.
    """
    store = get_upbit_store()
    kill_switch = PostgresAccountControlStore(UPBIT_LIVE_ACCOUNT, AsyncSessionLocal)
    return UpbitGatewayPath(
        store=store,
        kill_switch=kill_switch,
        shadow_forwarder=UpbitShadowForwarder(),
        live_forwarder=UpbitLiveForwarder(
            facts=store,
            kill_switch=kill_switch,
            environment=os.environ,
            clock=lambda: datetime.now(UTC),
            account_ref=configured_upbit_account_ref,
            session_factory=AsyncSessionLocal,
            plan_guard=SqlPlanGuard(AsyncSessionLocal),
        ),
        avg_price_reader=upbit_avg_buy_price,
        plan_avg_price_reader=upbit_plan_avg_buy_price,
        cooldown_reader=upbit_cooldown_active,
        account_ref=configured_upbit_account_ref,
    )


def get_binance_demo_path() -> BinanceDemoGatewayPath:
    """hk 8793: the ``binance_spot_demo`` account (mock). A child is sent through
    hk 8701's send path, which fails closed on ``BINANCE_SPOT_DEMO_ENABLED``, the demo
    credentials and the host allowlist; there is no kill row and no live switch.
    """
    store = BinanceDemoStore(AsyncSessionLocal)
    return BinanceDemoGatewayPath(
        store=store,
        forwarder=BinanceDemoForwarder(
            facts_before_send=store.facts_before_send,
            hold_claim_ownership=store.hold_claim_ownership,
            hold_send_facts=store.hold_send_facts,
            environment=os.environ,
        ),
    )


def get_kis_us_day_shadow() -> KisUsDayShadowPath:
    return KisUsDayShadowPath(AsyncSessionLocal)


def get_alpaca_paper_path() -> AlpacaPaperPath:
    from app.services.mock_strategy.recorder import MockStrategyRecorder

    return AlpacaPaperPath(
        MockStrategyRecorder(AsyncSessionLocal),
        session_factory=AsyncSessionLocal,
        plan_source=SqlLevelPlanSource(AsyncSessionLocal),
    )


def get_intent_gateway() -> IntentGateway:
    """The served gateway, with the v3 plan guard at both of its places.

    A v3 child (a daily_plan row or a level plan version) is decided under the plan
    row lock: at reservation inside the store's transaction, and again just before
    the send inside the gateway. Without the guard every v3 submit or amend is
    refused ``plan_guard_unavailable`` (hk 8214).
    """
    guard = SqlPlanGuard(AsyncSessionLocal)
    store = SqlAlchemyGatewayStore(AsyncSessionLocal, plan_guard=guard)
    live_kill = PostgresAccountControlStore("kis_live_kr", AsyncSessionLocal)
    # hk 8463: the Toss live US account's own kill row (seeded GLOBAL_FREEZE).
    toss_kill = PostgresAccountControlStore("toss_live_us", AsyncSessionLocal)
    return IntentGateway(
        store=store,
        forwarders={
            "kis_mock": KisMockForwarder(journal=store),
            ALPACA_PAPER_ACCOUNT: get_alpaca_paper_path(),
            "kis_live": KisLiveForwarder(
                session_factory=AsyncSessionLocal,
                kill_switch=live_kill,
                journal=store,
                environment=os.environ,
            ),
            "toss_live": TossLiveGatewayForwarder(
                session_factory=AsyncSessionLocal,
                kill_switch=toss_kill,
                journal=store,
                environment=os.environ,
            ),
        },
        kill_switch=PostgresKillSwitchStore(),
        live_kill_switch=live_kill,
        toss_live_kill_switch=toss_kill,
        upbit=get_upbit_path(),
        binance_demo=get_binance_demo_path(),
        plan_guard=guard,
        kis_us_day_shadow=get_kis_us_day_shadow(),
    )


def get_level_plan_issue_deps(
    gateway: Annotated[IntentGateway, Depends(get_intent_gateway)],
) -> IssueDeps:
    """The issuer's stores, the account's cash and lock, and the gateway's cancel.

    A plan row whose ``account_type`` is ``live`` is issued for the account its
    market names: ``us`` for ``toss_live`` (hk 8354), otherwise ``kis_live`` (hk
    8352), each with that account's own cash, lock identity and reference and its
    own registry/settlement facts; every other row takes the ``kis_mock`` path as
    before.
    """
    store = SqlAlchemyGatewayStore(AsyncSessionLocal)

    async def cancel(child: Any) -> GatewayOutcome:
        # The issuer asks for the cancel of an order of its own that is still
        # working; the request is its own, so the confirmation is too.
        return await gateway.handle(child, confirm=True)

    alpaca = get_alpaca_paper_path()
    return IssueDeps(
        source=SqlLevelPlanSource(AsyncSessionLocal),
        evidence=AlpacaPaperEvidence(
            alpaca, SqlLedgerEvidenceReader(AsyncSessionLocal), refresh=True
        ),
        writer=store,
        funding=Funding(
            cash=KisMockCashReader(),
            lock=SqlAccountLock(),
            recorder=SqlFundingRecorder(AsyncSessionLocal),
        ),
        cancel=cancel,
        account_ref=kis_mock_account_ref,
        reduce_quantities=KisMockReduceQuantityReader(AsyncSessionLocal),
        live=LiveIssueDeps(
            funding=Funding(
                cash=KisLiveCashReader(),
                lock=SqlAccountLock(),
                recorder=SqlFundingRecorder(AsyncSessionLocal),
                account="kis_live",
            ),
            account_ref=kis_live_account_ref,
            facts=SqlLiveFacts(AsyncSessionLocal),
        ),
        # hk 8354: live US regular plans are issued for ``toss_live``, with the Toss
        # account's own USD cash, lock identity and reference and its own facts.
        toss=TossLiveIssueDeps(
            funding=Funding(
                cash=TossLiveCashReader(),
                lock=SqlAccountLock(),
                recorder=SqlFundingRecorder(AsyncSessionLocal),
                account=TOSS_LIVE_ACCOUNT,
            ),
            account_ref=toss_live_account_ref,
            facts=SqlTossFacts(AsyncSessionLocal),
        ),
        alpaca=AlpacaPaperIssueDeps(
            funding=Funding(
                cash=alpaca,
                lock=SqlAccountLock(),
                recorder=SqlFundingRecorder(AsyncSessionLocal),
                account=ALPACA_PAPER_ACCOUNT,
            ),
            account_ref=alpaca.account_ref,
            facts=SqlAlpacaPaperFacts(AsyncSessionLocal),
            reduce_quantities=alpaca.reduce_quantities,
        ),
        upbit=UpbitLiveIssueDeps(
            funding=Funding(
                cash=UpbitCashReader(),
                lock=SqlAccountLock(),
                recorder=SqlFundingRecorder(AsyncSessionLocal),
                account=UPBIT_LIVE_ACCOUNT,
            ),
            account_ref=configured_upbit_account_ref,
            facts=SqlUpbitFacts(AsyncSessionLocal),
            reduce_quantities=UpbitPositionReader(),
            enabled=lambda: live_enabled(os.environ),
        ),
        binance_demo=BinanceDemoIssueDeps(
            source=SqlLevelPlanSource(AsyncSessionLocal),
            reads=SqlBinanceDemoReads(AsyncSessionLocal),
            writer=BinanceDemoStore(AsyncSessionLocal),
            lock=SqlAccountLock(),
        ),
    )


def get_gateway_reader() -> GatewayReader:
    return SqlAlchemyGatewayStore(AsyncSessionLocal)


def get_evidence_reader() -> LedgerEvidenceReader:
    return AlpacaPaperEvidence(
        get_alpaca_paper_path(), SqlLedgerEvidenceReader(AsyncSessionLocal)
    )


def get_fills_reader() -> IntentFillsReader:
    return AlpacaPaperEvidence(
        get_alpaca_paper_path(), SqlLedgerEvidenceReader(AsyncSessionLocal)
    )


async def _read_bounded_json(request: Request) -> Any:
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if media_type != _JSON_MEDIA_TYPE:
        raise HTTPException(status_code=415, detail="json_required")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > _MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="body_too_large")
    try:
        return json.loads(bytes(body))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_child_request") from exc


async def _misshaped_upbit_submit(
    request: Request, gateway: IntentGateway, payload: Any
) -> JSONResponse | None:
    """Design 5438 §3.3: common fields, then the intent, then the account's shape.

    A submit with the kis_mock field set is validated against kis_mock limits,
    so one meant for an ``upbit_live`` intent can be rejected before its account
    is known. The executor holds on any non-200, so that request gets the
    definite refusal the contract names instead.
    """
    identity = misshaped_submit_identity(payload)
    if identity is None:
        return None
    confirm = hmac.compare_digest(
        request.headers.get(CONFIRM_HEADER, "").encode(),
        identity.idempotency_key.encode(),
    )
    try:
        outcome = await gateway.refuse_misshaped_upbit_child(
            identity.intent_id,
            idempotency_key=identity.idempotency_key,
            confirm=confirm,
        )
    except Exception as exc:  # noqa: BLE001 - fillwire treats any non-200 as unknown
        logger.error("intent gateway handle raised: error_class=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="gateway_unavailable") from exc
    return None if outcome is None else JSONResponse(dataclasses.asdict(outcome))


@router.post("/children")
async def post_child(
    request: Request,
    gateway: Annotated[IntentGateway, Depends(get_intent_gateway)],
) -> JSONResponse:
    """One child request, answered with E1's outcome. See the fillwire binding."""
    payload = await _read_bounded_json(request)
    try:
        child = parse_child_request(payload)
    except ValidationError as exc:
        refused = await _misshaped_upbit_submit(request, gateway, payload)
        if refused is not None:
            return refused
        # The validation error can echo the body, so it never reaches the answer.
        raise HTTPException(status_code=422, detail="invalid_child_request") from exc
    confirm = hmac.compare_digest(
        request.headers.get(CONFIRM_HEADER, "").encode(),
        child.idempotency_key.encode(),
    )
    try:
        outcome = await gateway.handle(child, confirm=confirm)
    except Exception as exc:  # noqa: BLE001 - fillwire treats any non-200 as unknown
        logger.error("intent gateway handle raised: error_class=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="gateway_unavailable") from exc
    if outcome.reason == Refusal.AMEND_UNSUPPORTED_FOR_ACCOUNT.value:
        # Design 5438 §3.3: an upbit_live order is replaced by a cancel and a new
        # submit under a new key. The request is not valid for the account.
        raise HTTPException(status_code=422, detail=outcome.reason)
    return JSONResponse(dataclasses.asdict(outcome))


@router.post("/level-plans/{plan_id}/versions/{version}/intents")
async def post_level_plan_intents(
    plan_id: int,
    version: int,
    request: Request,
    deps: Annotated[IssueDeps, Depends(get_level_plan_issue_deps)],
) -> JSONResponse:
    """Issue the v3 intents of one level plan version (hk 8214).

    Gates, in order and before any read: the E1 setting, then the per-call
    confirmation (``lp:<plan_id>:<version>`` in the confirm header). The route
    setting and the token are the router's own. A refusal of the issuer is an
    answer (HTTP 200, ``status: refused`` with its closed code); only a missing
    plan or version, a bad body or an unavailable store is not.
    """
    if os.environ.get(GATEWAY_ENABLED_ENV) != "true":
        raise HTTPException(status_code=403, detail="gateway_disabled")
    supplied = request.headers.get(CONFIRM_HEADER, "")
    if not hmac.compare_digest(
        supplied.encode(), confirm_text(plan_id, version).encode()
    ):
        raise HTTPException(status_code=403, detail="confirm_required")
    payload = await _read_bounded_json(request)
    try:
        body = IssueBody.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="invalid_issue_request") from exc
    try:
        answer = await issue_version(deps, plan_id=plan_id, version=version, body=body)
    except VersionNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.code) from exc
    except InvalidIssueRequest as exc:
        raise HTTPException(status_code=422, detail=exc.code) from exc
    except Exception as exc:  # noqa: BLE001 - nothing is guessed about what was stored
        logger.error("level plan issuance raised: error_class=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="gateway_unavailable") from exc
    return JSONResponse(answer)


@router.get("/shadow/kis-us-day/children/{idempotency_key}")
async def get_kis_us_day_child(
    idempotency_key: str,
    path: Annotated[KisUsDayShadowPath, Depends(get_kis_us_day_shadow)],
) -> JSONResponse:
    try:
        outcome = await path.read(idempotency_key)
    except Exception as exc:
        logger.error("shadow child query failed: error_class=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="query_unavailable") from exc
    if outcome is None:
        raise HTTPException(status_code=404, detail="child_not_found")
    return JSONResponse(dataclasses.asdict(outcome))


@router.get("/children/{idempotency_key}")
async def get_child(
    idempotency_key: str,
    reader: Annotated[GatewayReader, Depends(get_gateway_reader)],
) -> JSONResponse:
    """One recorded child by its key, with its journaled broker result."""
    try:
        found = await reader.read_child(idempotency_key)
    except Exception as exc:  # noqa: BLE001 - never a guess at the recorded state
        logger.error("intent query raised: error_class=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="query_unavailable") from exc
    if found is None:
        raise HTTPException(status_code=404, detail="child_not_found")
    intent_id, child = found
    row = (
        child_json(child) if child.quantity_decimal is None else upbit_child_json(child)
    )
    return JSONResponse({"intent_id": str(intent_id), **row, "result": child.result})


@router.get("/intents")
async def list_intents(
    store: Annotated[UpbitGatewayStore, Depends(get_upbit_store)],
    account: Annotated[str, Query()],
    open: Annotated[bool, Query()] = True,  # noqa: A002 - the wire name (design R12)
) -> JSONResponse:
    """Unexpired intents of one account, for the executor's poll (design §5 R12).

    Read only: it cannot create or change an intent. Only ``upbit_live`` is
    listed, and only with ``open=true``; the fields carry no account number and
    no mandate terms.
    """
    if account not in UPBIT_ACCOUNTS or open is not True:
        raise HTTPException(status_code=422, detail="unsupported_intent_listing")
    try:
        intents = await store.list_open_intents(account, now=datetime.now(UTC))
    except Exception as exc:  # noqa: BLE001 - never an empty list for a failed read
        logger.error("intent list query raised: error_class=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="query_unavailable") from exc
    return JSONResponse({"account": account, "intents": intents})


@router.get("/intents/{intent_id}")
async def get_intent(
    intent_id: UUID,
    reader: Annotated[GatewayReader, Depends(get_gateway_reader)],
    evidence_reader: Annotated[LedgerEvidenceReader, Depends(get_evidence_reader)],
    fills_reader: Annotated[IntentFillsReader, Depends(get_fills_reader)],
    upbit_store: Annotated[UpbitGatewayStore, Depends(get_upbit_store)],
) -> JSONResponse:
    """The intent's recorded children and what E2's ``Query`` needs to reconcile."""
    try:
        journal = await reader.read_intent_journal(intent_id)
        if journal is None:
            raise HTTPException(status_code=404, detail="intent_not_found")
        if journal.intent.account in UPBIT_ACCOUNTS:
            from app.services.execution_intent_gateway.decisions import upbit_cap_detail

            fills = await fills_reader.read_fills(journal.intent, journal.children)
            upbit_orders = await upbit_store.read_intent_orders(journal.intent)
            upbit = build_upbit_reconciliation(
                journal.children, upbit_orders, filled_by_uuid(fills)
            )
            detail = upbit_cap_detail(journal.intent)
            return JSONResponse(
                {
                    **upbit_reconciliation_json(intent_id, journal.children, upbit),
                    **({"detail": detail} if detail is not None else {}),
                    "exposure": build_upbit_exposure(
                        journal.intent,
                        journal.children,
                        upbit_orders,
                        filled_by_uuid(fills),
                    ),
                }
            )
        if journal.intent.account not in MOCK_ACCOUNTS:
            raise HTTPException(status_code=404, detail="intent_not_found")
        evidence = await evidence_reader.read(journal.intent, journal.children)
        reconciliation = build_reconciliation(journal.children, evidence)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - never a guess at the recorded state
        logger.error("intent query raised: error_class=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="query_unavailable") from exc
    return JSONResponse(
        {
            **reconciliation_json(intent_id, journal.children, reconciliation),
            "exposure": build_kis_exposure(journal.intent, journal.children, evidence),
        }
    )


@router.get("/intents/{intent_id}/fills")
async def get_intent_fills(
    intent_id: UUID,
    reader: Annotated[GatewayReader, Depends(get_gateway_reader)],
    fills_reader: Annotated[IntentFillsReader, Depends(get_fills_reader)],
) -> JSONResponse:
    """Committed fills scoped exclusively to the intent's journaled orders."""
    try:
        journal = await reader.read_intent_journal(intent_id)
        if journal is None or journal.intent.account not in (
            MOCK_ACCOUNTS | UPBIT_ACCOUNTS
        ):
            raise HTTPException(status_code=404, detail="intent_not_found")
        orders = await fills_reader.read_fills(journal.intent, journal.children)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - never substitute an empty fill set
        logger.error("intent fills query raised: error_class=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="query_unavailable") from exc
    return JSONResponse({"intent_id": str(intent_id), "orders": orders})
