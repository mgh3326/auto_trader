"""Private durable evidence for outcomes established before a journal write."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from pathlib import Path
from typing import Any

DEFINITIVE_ORDER_REJECTIONS = frozenset({-1021, -1022, -4016, -4024})
REASONS = frozenset(
    {
        "journal_lease_lost_before_post",
        "send_gate_closed",
        "order_shape_invalid",
        "unexpected_request",
        "entry_reference_stale",
        "entry_expired",
        "connect_timeout_before_request",
        "connect_error_before_request",
        "binance_503_failed",
        "binance_503_overload",
        *(f"binance_{code}" for code in DEFINITIVE_ORDER_REJECTIONS),
    }
)


def claim_digest(claim: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(claim, sort_keys=True).encode()).hexdigest()


class Receipts:
    def __init__(self, path: Path, fingerprint: str) -> None:
        info = path.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise RuntimeError("pilot_receipt_directory_not_private")
        self.path = path
        self.fingerprint = fingerprint

    def file(self, key: str) -> Path:
        if not re.fullmatch(r"p4-[a-f0-9]{30}", key):
            raise RuntimeError("invalid_receipt_claim")
        return self.path / f"{self.fingerprint}-{key}.json"

    def sync_directory(self) -> None:
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def save(self, claim: dict[str, Any], reason: str) -> None:
        if reason not in REASONS:
            raise RuntimeError("invalid_refusal_reason")
        key = claim["key"]
        target = self.file(key)
        payload = {
            "account": self.fingerprint,
            "key": key,
            "claim_digest": claim_digest(claim),
            "reason": reason,
        }
        scratch = self.path / f".{uuid.uuid4().hex}.tmp"
        fd = os.open(
            scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        try:
            with os.fdopen(fd, "w") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(payload, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(scratch, target)
            except FileExistsError:
                if self.read(key) != payload:
                    raise RuntimeError("conflicting_refusal_receipt") from None
            self.sync_directory()
        finally:
            scratch.unlink()

    def read(self, key: str) -> dict[str, Any]:
        fd = os.open(self.file(key), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_size > 4096
            ):
                raise RuntimeError("invalid_refusal_receipt")
            payload = json.load(stream)
        if (
            not isinstance(payload, dict)
            or payload.get("account") != self.fingerprint
            or payload.get("key") != key
            or payload.get("reason") not in REASONS
        ):
            raise RuntimeError("invalid_refusal_receipt")
        return payload

    def keys(self) -> list[str]:
        return sorted(
            path.stem.removeprefix(f"{self.fingerprint}-")
            for path in self.path.glob(f"{self.fingerprint}-p4-*.json")
        )

    def retire(self, key: str) -> None:
        self.file(key).unlink()
        self.sync_directory()
