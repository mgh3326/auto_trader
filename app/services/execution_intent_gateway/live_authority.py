"""Read the current operator-approved strategy while holding its registry lock."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

KIS_LIVE_ENABLED_ENV = "EXECUTION_INTENT_GATEWAY_KIS_LIVE_ENABLED"
#: hk 8354: the Toss live US switch. The forwarder (hk 8243) reads the same name,
#: and so does the store, so an intent is never held while no path can send it.
TOSS_LIVE_US_ENABLED_ENV = "EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_ENABLED"
#: hk 8463: the Toss US extended sessions a live E1 submit may also be sent in, as
#: a comma list of ``pre`` and ``post``. Unset or empty is the regular session only.
#: Any other token (``day`` included) makes the whole value invalid, which is also
#: the regular session only: a typo never opens a session.
TOSS_LIVE_US_SESSIONS_ENV = "EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_SESSIONS"
TOSS_LIVE_US_EXTENDED_SESSIONS: frozenset[str] = frozenset({"pre", "post"})
#: hk 8288: the NXT switch, required in addition to the KIS live one.
KIS_LIVE_NXT_ENABLED_ENV = "EXECUTION_INTENT_GATEWAY_KIS_LIVE_NXT_ENABLED"
#: hk 8459: the P2 pilot's own switch, the second one every NXT send needs. The
#: same name as ``kis_live_p2_dispatch.GATE``; a test keeps the two equal.
P2_NXT_ENABLED_ENV = "KIS_LIVE_P2_NXT_ENABLED"
#: hk 8288: the reasons an NXT child is proven unsent (the claim never happened).
KIS_LIVE_NXT_NOT_SENT_REASONS = (
    "kis_live_nxt_disabled",
    "pilot_killed",
    "pilot_order_pending",
    "pilot_daily_order_limit",
    "pilot_daily_loss_limit",
    "pilot_global_kill",
    "pilot_account_binding",
    "pilot_position_open",
    "pilot_envelope_refused",
    "pilot_order_terms_refused",
    "pilot_sell_entry_mismatch",
)
LIVE_NOT_SENT_REASONS = frozenset(
    {
        "account_mismatch",
        "authorization_expired",
        "broker_rejected",
        "kis_live_disabled",
        "toss_live_us_disabled",
        "lower_guard_refused",
        "session_closed",
        "stage_one_cap_exceeded",
        "strategy_not_live",
        "strategy_unavailable",
        "submissions_killed",
        "venue_unavailable",
        *KIS_LIVE_NXT_NOT_SENT_REASONS,
    }
)


def kis_live_enabled(environment: Mapping[str, str]) -> bool:
    """The account switch is off unless its value is exactly ``true``."""
    return environment.get(KIS_LIVE_ENABLED_ENV) == "true"


def kis_live_nxt_enabled(environment: Mapping[str, str]) -> bool:
    """The NXT switch is off unless its value is exactly ``true`` (hk 8288)."""
    return environment.get(KIS_LIVE_NXT_ENABLED_ENV) == "true"


def kis_live_nxt_sendable(environment: Mapping[str, str]) -> bool:
    """Both default-off NXT send switches are exactly ``true`` (hk 8459).

    The E1 NXT forwarder refuses every send otherwise, so an NXT intent is neither
    issued nor stored without them: nothing is held while no path can send it.
    """
    return kis_live_nxt_enabled(environment) and (
        environment.get(P2_NXT_ENABLED_ENV) == "true"
    )


def toss_live_us_enabled(environment: Mapping[str, str]) -> bool:
    """The Toss live US switch: exactly ``true``, off otherwise (hk 8354)."""
    return environment.get(TOSS_LIVE_US_ENABLED_ENV) == "true"


def toss_live_us_extended_sessions(environment: Mapping[str, str]) -> frozenset[str]:
    """The Toss US extended sessions opened for live E1 sends (hk 8463).

    Empty unless :data:`TOSS_LIVE_US_SESSIONS_ENV` lists only ``pre``/``post``.
    """
    raw = environment.get(TOSS_LIVE_US_SESSIONS_ENV)
    if not raw:
        return frozenset()
    tokens = [token.strip() for token in raw.split(",")]
    if any(token not in TOSS_LIVE_US_EXTENDED_SESSIONS for token in tokens):
        return frozenset()
    return frozenset(tokens)


async def arm_transaction_timeouts(
    session: AsyncSession,
    *,
    statement_limit_ms: int,
    idle_limit_ms: int,
    minimum_idle_ms: int,
) -> bool:
    """Set transaction-local limits without extending any existing limit."""
    settings = (
        await session.execute(
            text(
                "SELECT CAST(s.setting AS bigint), CAST(i.setting AS bigint), "
                "CAST(COALESCE(t.setting, '0') AS bigint) "
                "FROM pg_settings AS s CROSS JOIN pg_settings AS i "
                "LEFT JOIN pg_settings AS t ON t.name = 'transaction_timeout' "
                "WHERE s.name = 'statement_timeout' "
                "AND i.name = 'idle_in_transaction_session_timeout'"
            ),
            {},
        )
    ).first()
    if settings is None:
        return False
    statement_ms, idle_ms, transaction_ms = settings
    if (
        type(statement_ms) is not int
        or type(idle_ms) is not int
        or type(transaction_ms) is not int
        or statement_ms < 0
        or idle_ms < 0
        or transaction_ms < 0
        or (idle_ms and idle_ms <= minimum_idle_ms)
        or (transaction_ms and transaction_ms <= minimum_idle_ms)
    ):
        return False
    statement_ms = min(statement_ms or statement_limit_ms, statement_limit_ms)
    idle_ms = min(idle_ms or idle_limit_ms, idle_limit_ms)
    if idle_ms <= minimum_idle_ms:
        return False
    await session.execute(
        text(
            "SELECT set_config('statement_timeout', :statement, true), "
            "set_config('idle_in_transaction_session_timeout', :idle, true)"
        ),
        {"statement": f"{statement_ms}ms", "idle": f"{idle_ms}ms"},
    )
    return True


@dataclass(frozen=True, slots=True)
class StrategyStage:
    strategy_id: str
    stage: str
    markets: Collection[str]


def strategy_is_live(row: StrategyStage | None, *, strategy: str, market: str) -> bool:
    """An exact identity, live stage and matching market are all required."""
    return (
        row is not None
        and row.strategy_id == strategy
        and row.stage == "live"
        and market in row.markets
    )


class StrategyReader(Protocol):
    async def current(self, strategy: str) -> StrategyStage | None: ...


async def check_alpaca_paper_strategy(reader: StrategyReader, strategy: str) -> bool:
    row = await reader.current(strategy)
    return (
        row is not None
        and row.strategy_id == strategy
        and row.stage == "mock_running"
        and "us" in row.markets
    )


class SqlStrategyReader:
    """One READ COMMITTED transaction, held by its caller through its boundary.

    Registry promotions and pauses take the same transaction-scoped advisory
    lock. A fresh reader is used for each issue, reservation and pre-send check.
    """

    def __init__(self, session: AsyncSession, *, prove_send_lock: bool = False) -> None:
        self._session = session
        self._prove_send_lock = prove_send_lock
        self._lock_pid: int | None = None

    async def current(self, strategy: str) -> StrategyStage | None:
        self._lock_pid = None
        isolation = await self._session.scalar(text("SHOW transaction_isolation"))
        if isolation != "read committed":
            return None
        lock = await self._session.execute(
            text(
                "SELECT pg_advisory_xact_lock(hashtextextended(:key, 7454))"
                + (", pg_backend_pid()" if self._prove_send_lock else "")
            ),
            {"key": f"strategy:{strategy}"},
        )
        if self._prove_send_lock:
            lock_row = lock.first()
            if lock_row is None or type(lock_row[1]) is not int or lock_row[1] <= 0:
                return None
            self._lock_pid = lock_row[1]
        row = (
            await self._session.execute(
                text(
                    "SELECT strategy_id, stage, markets "
                    "FROM public.strategy_registry_current "
                    "WHERE strategy_id = :strategy"
                ),
                {"strategy": strategy},
            )
        ).first()
        if row is None:
            return None
        return StrategyStage(strategy_id=row[0], stage=row[1], markets=row[2])

    async def send_lock_still_owned(
        self,
        strategy: str,
        *,
        plan_symbol: str | None = None,
        plan_market: str = "kr",
    ) -> bool:
        """Check the original backend still holds the send's advisory locks."""
        if self._lock_pid is None:
            return False
        wanted = "hashtextextended(:key, 7454) AS value"
        plan_proof = ""
        params = {"key": f"strategy:{strategy}"}
        if plan_symbol is not None:
            wanted += ", hashtextextended(:plan_key, 7464) AS plan_value"
            plan_proof = (
                ", EXISTS (SELECT 1 FROM pg_locks AS l, wanted AS w "
                "WHERE l.locktype = 'advisory' AND l.pid = pg_backend_pid() "
                "AND l.mode = 'ExclusiveLock' AND l.granted AND l.objsubid = 1 "
                "AND CAST(l.classid AS bigint) = "
                "((w.plan_value >> 32) & CAST(4294967295 AS bigint)) "
                "AND CAST(l.objid AS bigint) = "
                "(w.plan_value & CAST(4294967295 AS bigint)))"
            )
            params["plan_key"] = f"level-plan:{plan_market}:{plan_symbol}"
        row = (
            await self._session.execute(
                text(
                    f"WITH wanted AS (SELECT {wanted}) "
                    "SELECT pg_backend_pid(), EXISTS ("
                    "SELECT 1 FROM pg_locks AS l, wanted AS w "
                    "WHERE l.locktype = 'advisory' AND l.pid = pg_backend_pid() "
                    "AND l.mode = 'ExclusiveLock' AND l.granted AND l.objsubid = 1 "
                    "AND CAST(l.classid AS bigint) = "
                    "((w.value >> 32) & CAST(4294967295 AS bigint)) "
                    "AND CAST(l.objid AS bigint) = "
                    "(w.value & CAST(4294967295 AS bigint)))" + plan_proof
                ),
                params,
            )
        ).first()
        return bool(
            row is not None
            and row[0] == self._lock_pid
            and row[1] is True
            and (plan_symbol is None or row[2] is True)
        )


#: The markets a live intent may be issued for, and whose stage this check reads.
#: ``kr`` is the KIS live path (hk 8274, 8219); ``us`` the Toss live path (hk 8354).
LIVE_MARKETS: frozenset[str] = frozenset({"kr", "us", "upbit"})


async def check_live_strategy(
    reader: StrategyReader, *, strategy: str, market: str
) -> bool:
    """Read afresh; a missing or mismatched row is never approval."""
    if not strategy or market not in LIVE_MARKETS:
        return False
    return strategy_is_live(
        await reader.current(strategy), strategy=strategy, market=market
    )
