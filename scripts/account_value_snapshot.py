#!/usr/bin/env python3
"""수동 계좌 스냅샷 및 외부 현금 흐름 기록. 기본 동작은 미리보기다."""

import argparse
import asyncio
import json
import sys
from datetime import date
from decimal import Decimal
from uuid import UUID

from app.services.account_value.completeness import (
    record_confirmation,
    record_revocation,
)
from app.services.account_value.flows import ExternalFlow, record_flow
from app.services.account_value.identity import valid_account
from app.services.account_value.readers import (
    CompleteBrokerReader,
    resolve_account_key,
)
from app.services.account_value.snapshot import capture

BROKER_ACCOUNTS = ("kis", "toss", "upbit")


class AccountInputError(ValueError):
    pass


async def confirmation_account(value: str) -> str:
    """Map a broker name to the snapshot writer's internal key; pass keys through."""
    if value in BROKER_ACCOUNTS:
        key = await resolve_account_key(value)
        if key is None:
            raise AccountInputError(
                f"ACCOUNT: {value} 계좌 식별자를 확인할 수 없습니다"
            )
        return key
    if valid_account(value) and not value.endswith(":identity_unknown"):
        return value
    raise AccountInputError("ACCOUNT: kis, toss, upbit 또는 내부 계좌 키여야 합니다")


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--account", choices=("kis", "upbit", "toss", "binance-usdm"))
    result.add_argument(
        "--scoring-market",
        choices=("kr", "us", "crypto", "binance"),
        help="Capture one market for candidate scoring.",
    )
    result.add_argument(
        "--flow", nargs=4, metavar=("ACCOUNT", "CURRENCY", "AMOUNT", "DATE")
    )
    result.add_argument(
        "--confirm-flows",
        nargs=5,
        metavar=("ACCOUNT", "START", "END", "CONFIRMED_BY", "REASON"),
    )
    result.add_argument(
        "--revoke-confirmation",
        nargs=3,
        metavar=("ID", "REVOKED_BY", "REASON"),
        help="흐름 완전성 확인을 추가 전용으로 철회합니다",
    )
    result.add_argument("--flow-id", type=UUID, help="재시도에 재사용할 흐름 UUID")
    result.add_argument(
        "--commit", action="store_true", help="미리보기가 아닌 실제 기록"
    )
    return result


def session_factory():
    from app.core.db import AsyncSessionLocal

    return AsyncSessionLocal()


async def run(args):
    if (
        getattr(args, "account", None) == "binance-usdm"
        and getattr(args, "scoring_market", None) != "binance"
    ):
        raise AccountInputError(
            "--account binance-usdm requires --scoring-market binance"
        )
    async with session_factory() as session:
        if getattr(args, "scoring_market", None):
            if not args.account or any(
                getattr(args, field, None)
                for field in ("flow", "flow_id", "confirm_flows", "revoke_confirmation")
            ):
                raise ValueError("--scoring-market requires only --account")
            from app.services.candidate_scoring.holdings_capture import capture_holdings

            summary = await capture_holdings(
                session, args.account, args.scoring_market, commit=args.commit
            )
            print(
                json.dumps({"mode": "commit" if args.commit else "preview", **summary})
            )
            return
        if getattr(args, "revoke_confirmation", None):
            confirmation_id, revoked_by, reason = args.revoke_confirmation
            if (
                args.flow
                or args.account
                or getattr(args, "confirm_flows", None)
                or args.flow_id
            ):
                raise ValueError("하나의 작업만 지정해야 합니다")
            status = await record_revocation(
                session,
                int(confirmation_id),
                revoked_by,
                reason,
                commit=args.commit,
            )
            print(
                json.dumps(
                    {
                        "mode": "commit" if args.commit else "preview",
                        "confirmation_id": int(confirmation_id),
                        "write_status": status,
                    },
                    ensure_ascii=False,
                )
            )
            return
        if getattr(args, "confirm_flows", None):
            account, start, end, confirmed_by, reason = args.confirm_flows
            if args.flow or args.account:
                raise ValueError("하나의 작업만 지정해야 합니다")
            start_date = date.fromisoformat(start)
            end_date = date.fromisoformat(end)
            account = await confirmation_account(account)
            status = await record_confirmation(
                session,
                account,
                start_date,
                end_date,
                confirmed_by,
                reason,
                commit=args.commit,
            )
            print(
                json.dumps(
                    {
                        "mode": "commit" if args.commit else "preview",
                        "account": account.rsplit(":", 1)[0] + ":***",
                        "start": start,
                        "end": end,
                        "write_status": status,
                    },
                    ensure_ascii=False,
                )
            )
            return
        if args.flow:
            account, currency, amount, day = args.flow
            market = "account"
            if args.flow_id is None:
                raise ValueError("--flow-id가 필요합니다")
            flow = ExternalFlow(
                account,
                market,
                currency,
                Decimal(amount),
                date.fromisoformat(day),
                args.flow_id,
            )
            status = await record_flow(session, flow, commit=args.commit)
            print(
                json.dumps(
                    {
                        "mode": "commit" if args.commit else "preview",
                        "flow": [
                            args.flow[0].rsplit(":", 1)[0] + ":***",
                            *args.flow[1:],
                        ],
                        "flow_id": str(args.flow_id),
                        "write_status": status,
                    },
                    ensure_ascii=False,
                )
            )
            return
        if not args.account:
            raise ValueError("--account가 필요합니다")
        rows = await capture(
            CompleteBrokerReader(session, args.account),
            session,
            commit=args.commit,
        )
        print(
            json.dumps(
                {"mode": "commit" if args.commit else "preview", "snapshots": rows},
                default=str,
                ensure_ascii=False,
            )
        )


def main():
    args = parser().parse_args()
    try:
        asyncio.run(run(args))
    except AccountInputError as exc:
        print(f"실패: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as exc:
        print(f"실패: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
