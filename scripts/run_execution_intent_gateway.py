"""ROB-1461 — run the intent gateway route on loopback, in the foreground.

An operator starts this by hand for a mock run and stops it afterwards. No
scheduler, unit or restart policy starts it. See
docs/runbooks/execution-intent-gateway.md.
"""

from __future__ import annotations

import argparse
import ipaddress
import socket
import sys
from pathlib import Path
from types import FrameType

import uvicorn

DEFAULT_PORT = 8782
REPO_ROOT = Path(__file__).resolve().parents[1]


class GatewayServer(uvicorn.Server):
    """Revoke live mutations when Uvicorn first starts shutting down."""

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        from app.services.brokers.kis.live_tasks import begin_live_shutdown

        begin_live_shutdown()
        super().handle_exit(sig, frame)

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        from app.services.brokers.kis.live_tasks import begin_live_shutdown

        begin_live_shutdown()
        await super().shutdown(sockets=sockets)


def is_loopback(host: str) -> bool:
    """Numeric addresses only. A name such as ``localhost`` can resolve anywhere."""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="A numeric loopback address. Anything else exits 2.",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    return parser


def main(argv: list[str] | None = None) -> int:
    from app.monitoring.execution_metrics import configure_execution_metrics_logging

    configure_execution_metrics_logging()
    args = build_parser().parse_args(argv)
    if not is_loopback(args.host):
        print(f"refused: {args.host} is not a loopback address", file=sys.stderr)
        return 2

    # Run as a script, sys.path holds scripts/ and not the repository root.
    sys.path.insert(0, str(REPO_ROOT))
    server = GatewayServer(
        uvicorn.Config(
            "app.execution_intent_gateway_server:create_app",
            factory=True,
            host=args.host,
            port=args.port,
            workers=1,
            access_log=False,
        )
    )
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
