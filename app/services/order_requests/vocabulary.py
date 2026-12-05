"""hk 8471 — closed vocabulary of board order requests (pure).

An order request turns one stored level plan row into one order: a board-channel
proposal for a live account (pending operator approval, no broker call) or one
send through an existing mock path for a mock account. Every account, market and
refusal is a member of the tables below; nothing else is accepted.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from app.services.level_plans.vocabulary import CRYPTO_MARKETS

AccountType = Literal["live", "mock"]


@dataclass(frozen=True, slots=True)
class AccountSpec:
    account_type: AccountType
    #: level-plan market -> order-proposal market (``equity_kr``/``equity_us``/
    #: ``crypto``). A market absent here is not allowed for this account.
    markets: dict[str, str]
    #: Sides this account takes from a plan.
    sides: frozenset[str] = frozenset({"buy", "sell"})


_KR_US: Final = {"kr": "equity_kr", "kr_nxt": "equity_kr", "us": "equity_us"}

#: ``us_day`` and the demo-only crypto market have no account: the proposal
#: approval window does not cover the US day market, and demo plans are never
#: live.
ACCOUNTS: Final[dict[str, AccountSpec]] = {
    "kis_live": AccountSpec("live", dict(_KR_US)),
    "toss_live": AccountSpec("live", dict(_KR_US)),
    "upbit": AccountSpec("live", {"upbit": "crypto"}),
    "kis_mock": AccountSpec("mock", {"kr": "equity_kr"}),
    "kiwoom_mock": AccountSpec("mock", {"kr": "equity_kr"}),
    "kiwoom_mock_us": AccountSpec("mock", {"us": "equity_us"}),
    # Buy only: the paper account is netted and shared with other strategies, so
    # a board sell could close their shares or open a short.
    "alpaca_paper": AccountSpec("mock", {"us": "equity_us"}, frozenset({"buy"})),
}

_COST_MARKET: Final[dict[str, str]] = {
    "kr": "kr",
    "kr_nxt": "kr",
    "us": "us",
    "us_day": "us",
    **dict.fromkeys(CRYPTO_MARKETS, "crypto"),
}


def cost_market(market: str) -> str:
    """Key of the policy round-trip cost table for a level plan market."""
    return _COST_MARKET[market]


#: Refusal codes. All of them are decided before any write.
REFUSAL_CODES: Final[frozenset[str]] = frozenset(
    {
        "plan_not_found",
        "plan_not_executable",
        "plan_not_active",
        "plan_expired",
        "plan_superseded",
        "plan_order_incomplete",
        "account_not_allowed_for_market",
        "plan_side_not_supported",
        "plan_mock_only",
        "board_channel_disabled",
        "order_proposals_disabled",
        "proposal_refused",
        "mock_account_disabled",
        "mock_preflight_refused",
        "mock_account_busy",
        "request_id_conflict",
    }
)

#: What the operator can do about a ``plan_mock_only`` refusal (ESC 755137):
#: live eligibility is decided by the operator watchlist (level-plan contract,
#: per-symbol budget included) and applies from the next plan build. A US
#: regular plan also needs its plan strategy ``live`` in the registry.
REMEDY_WATCHLIST: Final = "watchlist_add_enables_live_next_plan"
REMEDY_US_REGISTRY: Final = "us_plan_strategy_must_be_live_in_registry"


def mock_only_remedies(market: str) -> tuple[str, ...]:
    if market == "us":
        return (REMEDY_WATCHLIST, REMEDY_US_REGISTRY)
    return (REMEDY_WATCHLIST,)


def accounts_for_market(market: str) -> list[tuple[str, AccountType]]:
    """Accounts a plan of ``market`` may be requested for."""
    return [
        (name, spec.account_type)
        for name, spec in ACCOUNTS.items()
        if market in spec.markets
    ]


class OrderRequestRefused(Exception):
    """A closed refusal decided before any write."""

    def __init__(
        self,
        code: str,
        *,
        reason: str | None = None,
        remedies: tuple[str, ...] = (),
    ) -> None:
        if code not in REFUSAL_CODES:
            raise ValueError(f"unknown refusal code {code!r}")
        self.code = code
        self.reason = reason
        self.remedies = remedies
        super().__init__(code if reason is None else f"{code}: {reason}")

    def to_detail(self) -> dict:
        detail: dict = {"error": self.code}
        if self.reason is not None:
            detail["reason"] = self.reason
        if self.remedies:
            detail["remedies"] = list(self.remedies)
        return detail
