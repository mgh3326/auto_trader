"""Stage 2 send gate: ``NHPLUG_MOCK_ENABLED`` exactly ``"true"``.

The five operator premise confirmations (key, time, db, host, vendor) were
retired by hk:doc decision/2026-12-02/at-nh-mock-gates-simplified. Nothing in
the environment other than ``NHPLUG_MOCK_ENABLED`` decides readiness; the
remaining Stage 2 rules (host/path pin, acct_type=03 check, limit-only,
claim/fence, uncertain retention) are enforced elsewhere and are unchanged.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


class Stage2Disabled(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class Stage2Readiness:
    @classmethod
    def from_env(cls) -> Stage2Readiness:
        return cls()

    def assert_ready(self) -> None:
        if type(self) is not Stage2Readiness:
            raise Stage2Disabled("invalid_readiness")
        if os.getenv("NHPLUG_MOCK_ENABLED") != "true":
            raise Stage2Disabled("mock_gate_disabled")
