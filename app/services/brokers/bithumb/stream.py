"""Observe Bithumb private WebSocket v2 events with bounded reconnect backoff."""

import asyncio
import json
import logging
import os
import stat
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO
from urllib.parse import urlsplit
from uuid import uuid4

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from .client import PRIVATE_WS_URL, BithumbError, Credentials, decode_payload
from .observations import Observation, milliseconds

logger = logging.getLogger(__name__)
# The library's wire-level debug logs include the Authorization header.
_wire_logger = logging.Logger("bithumb.websocket.wire")
_wire_logger.addHandler(logging.NullHandler())
_wire_logger.propagate = False


class _NoRedirectConnect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


@contextmanager
def raw_output(path: Path | None) -> Iterator[TextIO | None]:
    if path is None:
        yield None
        return
    path = path.expanduser().resolve()
    if any((parent / ".git").exists() for parent in path.parents):
        raise BithumbError("raw JSONL must be outside a Git worktree")
    fd = os.open(
        path,
        os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    with os.fdopen(fd, "a", encoding="utf-8", buffering=1) as output:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_nlink != 1:
            raise BithumbError(
                "raw JSONL requires a private regular file with one link"
            )
        yield output


def _connect_private(credentials: Credentials) -> _NoRedirectConnect:
    url = urlsplit(PRIVATE_WS_URL)
    if (
        url.scheme != "wss"
        or url.netloc != "ws-api.bithumb.com"
        or url.path != "/websocket/v2/private"
        or url.query
        or url.fragment
    ):
        raise BithumbError("invalid Bithumb WebSocket destination")
    return _NoRedirectConnect(
        PRIVATE_WS_URL,
        additional_headers=credentials.headers(),
        proxy=None,
        logger=_wire_logger,
    )


async def private_observations(
    credentials: Credentials,
    raw: TextIO | None = None,
) -> AsyncIterator[Observation]:
    delay = 1
    while True:
        try:
            async with _connect_private(credentials) as socket:
                await socket.send(
                    json.dumps(
                        [
                            {"ticket": str(uuid4())},
                            {"type": "myOrder"},
                            {"type": "myAsset"},
                            {"format": "DEFAULT"},
                        ]
                    )
                )
                async for frame in socket:
                    received = datetime.now(UTC)
                    try:
                        data = decode_payload(frame)
                        if not isinstance(data, dict) or "error" in data:
                            raise BithumbError("Bithumb private subscription rejected")
                        kind = data.get("type")
                        if kind == "myOrder":
                            row = Observation(
                                "myOrder",
                                data["code"],
                                milliseconds(data["timestamp"]),
                                received,
                                data,
                            )
                        elif kind == "myAsset":
                            row = Observation(
                                "myAsset",
                                None,
                                milliseconds(data["asset_timestamp"]),
                                received,
                                data,
                            )
                        else:
                            continue
                    except (KeyError, OverflowError, ValueError):
                        raise BithumbError(
                            "Bithumb private event was malformed"
                        ) from None
                    if raw is not None:
                        wire = (
                            frame.decode("utf-8") if isinstance(frame, bytes) else frame
                        )
                        try:
                            raw.write(
                                json.dumps(
                                    {
                                        "first_received_at": received.isoformat(),
                                        "frame": wire,
                                    }
                                )
                                + "\n"
                            )
                        except OSError:
                            raise BithumbError(
                                "Bithumb raw JSONL write failed"
                            ) from None
                    delay = 1
                    yield row
        except InvalidStatus as error:
            if error.response.status_code not in (429, 500, 502, 503, 504):
                raise BithumbError(
                    f"Bithumb private handshake returned HTTP {error.response.status_code}"
                ) from None
        except InvalidHandshake:
            raise BithumbError("Bithumb private handshake failed") from None
        except (ConnectionClosed, OSError, TimeoutError):
            pass
        logger.warning(
            "Bithumb private stream disconnected; reconnecting in %d seconds", delay
        )
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60)
