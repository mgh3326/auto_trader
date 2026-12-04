"""Unit tests for the P4 evaluation watch (hk 8361). No database, no network."""

from __future__ import annotations

import ast
import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

import scripts.p4_evaluation_watch as watch
from scripts.p4_evaluation_watch import (
    AlertChannel,
    IncompleteRow,
    ReadResult,
    is_four_hour_close,
    last_complete_slot,
    main,
    slot_is_missed,
    slots_to_evaluate,
)

pytestmark = pytest.mark.unit

GATE = {watch.GATE_ENV: "true"}


def at(hour: int, minute: int, second: int = 0) -> dt.datetime:
    return dt.datetime(2026, 12, 4, hour, minute, second, tzinfo=dt.UTC)


class FakeChannel:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.sent: list[dict[str, Any]] = []

    async def send(self, embed: dict[str, Any]) -> bool:
        self.sent.append(embed)
        return self.ok


def fake_reader(
    *,
    times: tuple[dt.datetime, ...] = (),
    incomplete: tuple[IncompleteRow, ...] = (),
    fail: bool = False,
):
    async def reader(**_: Any) -> ReadResult:
        if fail:
            raise OSError("journal unavailable")
        return ReadResult(evidence_times=times, incomplete=incomplete)

    return reader


def run(
    tmp_path: Path,
    now: dt.datetime,
    *,
    channel: Any,
    reader: Any,
    environ: dict[str, str] | None = None,
) -> int:
    return main(
        ["--state-file", str(tmp_path / "state.json")],
        environ=GATE if environ is None else environ,
        now=now,
        channel=channel,
        reader=reader,
    )


def kinds(channel: FakeChannel) -> list[str]:
    return [embed["fields"][0]["value"] for embed in channel.sent]


def test_p4_evaluation_watch_slot_math() -> None:
    assert last_complete_slot(at(12, 13)) == at(12, 0)
    assert last_complete_slot(at(12, 12, 59)) == at(11, 45)
    assert last_complete_slot(at(12, 27)) == at(12, 0)
    assert last_complete_slot(at(12, 28)) == at(12, 15)
    assert is_four_hour_close(at(4, 0))
    assert not is_four_hour_close(at(4, 15))
    assert not is_four_hour_close(at(3, 0))
    assert slots_to_evaluate(None, at(4, 0)) == [at(4, 0)]
    assert slots_to_evaluate(at(4, 0).isoformat(), at(4, 0)) == []
    assert slots_to_evaluate(at(3, 45).isoformat(), at(4, 15)) == [at(4, 0), at(4, 15)]
    assert slot_is_missed(at(4, 0), ()) is True
    assert slot_is_missed(at(4, 0), (at(4, 9, 59),)) is False
    assert slot_is_missed(at(4, 0), (at(4, 10),)) is True


def test_p4_evaluation_watch_missed_four_hour_slot_alerts_once(tmp_path: Path) -> None:
    channel = FakeChannel()
    reader = fake_reader()

    assert run(tmp_path, at(4, 13), channel=channel, reader=reader) == 0
    assert kinds(channel) == ["missed_4h_close"]
    assert channel.sent[0]["fields"][1]["value"] == "2026-12-04 04:00"

    assert run(tmp_path, at(4, 20), channel=channel, reader=reader) == 0
    assert kinds(channel) == ["missed_4h_close"]


def test_p4_evaluation_watch_present_assessment_does_not_alert(tmp_path: Path) -> None:
    channel = FakeChannel()
    reader = fake_reader(times=(at(4, 2),))

    assert run(tmp_path, at(4, 13), channel=channel, reader=reader) == 0
    assert channel.sent == []


def test_p4_evaluation_watch_non_four_hour_miss_is_counted_then_reported_hourly(
    tmp_path: Path,
) -> None:
    channel = FakeChannel()
    reader = fake_reader()

    run(tmp_path, at(5, 13), channel=channel, reader=reader)
    assert kinds(channel) == ["missed_summary"]
    assert channel.sent[0]["fields"][1]["value"] == "1"

    run(tmp_path, at(5, 28), channel=channel, reader=reader)
    assert kinds(channel) == ["missed_summary"]

    run(tmp_path, at(6, 13), channel=channel, reader=reader)
    assert kinds(channel) == ["missed_summary", "missed_summary"]
    assert channel.sent[1]["fields"][1]["value"] == "4"
    assert "missed_4h_close" not in kinds(channel)


def test_p4_evaluation_watch_incomplete_exit_row_alerts_once(tmp_path: Path) -> None:
    channel = FakeChannel()
    row = IncompleteRow(
        event_key="assessment:abc:SOLUSDT",
        created_at=at(4, 5),
        symbol="SOLUSDT",
    )
    reader = fake_reader(times=(at(4, 2),), incomplete=(row,))

    assert run(tmp_path, at(4, 13), channel=channel, reader=reader) == 0
    assert kinds(channel) == ["exit_assessment_incomplete"]
    assert run(tmp_path, at(4, 20), channel=channel, reader=reader) == 0
    assert kinds(channel) == ["exit_assessment_incomplete"]


@pytest.mark.parametrize("value", [None, "", "TRUE", "1", "yes"])
def test_p4_evaluation_watch_gate_off_sends_nothing_and_reads_nothing(
    tmp_path: Path, value: str | None
) -> None:
    channel = FakeChannel()
    calls: list[int] = []

    async def reader(**_: Any) -> ReadResult:
        calls.append(1)
        return ReadResult(evidence_times=(), incomplete=())

    env = {} if value is None else {watch.GATE_ENV: value}
    assert run(tmp_path, at(4, 13), channel=channel, reader=reader, environ=env) == 0
    assert channel.sent == []
    assert calls == []
    assert not (tmp_path / "state.json").exists()


def test_p4_evaluation_watch_webhook_failure_keeps_exit_zero_and_retries(
    tmp_path: Path,
) -> None:
    channel = FakeChannel(ok=False)
    reader = fake_reader()

    assert run(tmp_path, at(4, 13), channel=channel, reader=reader) == 0
    state = json.loads((tmp_path / "state.json").read_text())
    assert [item["kind"] for item in state["outbox"]] == ["missed_4h_close"]

    channel.ok = True
    assert run(tmp_path, at(4, 20), channel=channel, reader=reader) == 0
    assert len(channel.sent) == 2
    assert kinds(channel) == ["missed_4h_close", "missed_4h_close"]
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["outbox"] == []


def test_p4_evaluation_watch_raising_channel_keeps_exit_zero(tmp_path: Path) -> None:
    class Broken:
        async def send(self, embed: dict[str, Any]) -> bool:
            raise RuntimeError("boom")

    assert run(tmp_path, at(4, 13), channel=Broken(), reader=fake_reader()) == 0


def test_p4_evaluation_watch_db_failure_exits_one_and_alerts_unreadable_once(
    tmp_path: Path,
) -> None:
    channel = FakeChannel()

    assert run(tmp_path, at(4, 13), channel=channel, reader=fake_reader(fail=True)) == 1
    assert kinds(channel) == ["unreadable"]
    assert channel.sent[0]["fields"][1]["value"] == "OSError"

    assert run(tmp_path, at(4, 28), channel=channel, reader=fake_reader(fail=True)) == 1
    assert kinds(channel) == ["unreadable"]

    assert run(tmp_path, at(4, 43), channel=channel, reader=fake_reader()) == 0
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["unreadable_since"] is None


def test_p4_evaluation_watch_corrupt_state_starts_fresh(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "state.json").write_text("not json", encoding="utf-8")
    channel = FakeChannel()

    assert run(tmp_path, at(4, 13), channel=channel, reader=fake_reader()) == 0
    assert '"state": "state_reset"' in capsys.readouterr().out
    assert kinds(channel) == ["missed_4h_close"]


def test_p4_evaluation_watch_channel_without_webhook_is_false() -> None:
    import asyncio

    async def go() -> bool:
        return await AlertChannel(None).send({"title": "x", "fields": [], "color": 1})

    assert asyncio.run(go()) is False


def test_p4_evaluation_watch_channel_exception_is_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    async def boom(**_: Any) -> bool:
        raise RuntimeError("network")

    monkeypatch.setattr(watch, "send_discord_embed_single", boom)

    async def go() -> bool:
        return await AlertChannel("https://example.invalid/hook").send(
            {"title": "x", "fields": [], "color": 1}
        )

    assert asyncio.run(go()) is False


def test_p4_evaluation_watch_static_select_only_and_no_broker_imports() -> None:
    source_path = Path(watch.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"))

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    forbidden = (
        "broker",
        "order",
        "ledger",
        "approval",
        "proposal",
        "trading",
        "app.services",
    )
    assert not [name for name in imported if any(word in name for word in forbidden)]

    sql = [watch.EVIDENCE_SQL.text, watch.INCOMPLETE_SQL.text]
    for statement in sql:
        assert statement.lstrip().upper().startswith("SELECT")
        for word in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "ALTER", "DROP"):
            assert word not in statement.upper()
    assert "READ ONLY" in source_path.read_text(encoding="utf-8")


def test_p4_evaluation_watch_missing_database_url_is_unreadable(tmp_path: Path) -> None:
    channel = FakeChannel()

    code = main(
        ["--state-file", str(tmp_path / "state.json")],
        environ={watch.GATE_ENV: "true"},
        now=at(4, 13),
        channel=channel,
    )

    assert code == 1
    assert kinds(channel) == ["unreadable"]
    assert channel.sent[0]["fields"][1]["value"] == "RuntimeError"


def test_p4_evaluation_watch_exit_send_run_with_claim_row_is_not_a_miss(
    tmp_path: Path,
) -> None:
    # A run that sends an exit returns before the income snapshot, but it journals
    # a claim first. That run processed the slot, so no 4h-close alert.
    assert "'claim'" in watch.EVIDENCE_SQL.text
    assert "'kill'" not in watch.EVIDENCE_SQL.text
    channel = FakeChannel()
    reader = fake_reader(times=(at(4, 3),))

    assert run(tmp_path, at(4, 13), channel=channel, reader=reader) == 0
    assert "missed_4h_close" not in kinds(channel)


def test_p4_evaluation_watch_backlog_is_worked_oldest_first_without_skipping(
    tmp_path: Path,
) -> None:
    # Progress stopped at Dec 3 00:00 UTC; the watch resumes at Dec 4 04:13 UTC.
    # More than MAX_SLOTS_PER_RUN slots are pending. The oldest must be processed
    # first, so the Dec 3 04:00 close is alerted and progress stops at the last
    # slot actually processed.
    state = {
        "checked_through": at(0, 0).replace(day=3).isoformat(),
        "last_check_at": None,
    }
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    channel = FakeChannel()

    assert run(tmp_path, at(4, 13), channel=channel, reader=fake_reader()) == 0
    saved = json.loads((tmp_path / "state.json").read_text())
    processed_last = dt.datetime.fromisoformat(saved["checked_through"])
    assert processed_last < at(4, 0)
    assert (
        processed_last
        == dt.datetime(2026, 12, 3, 0, 15, tzinfo=dt.UTC)
        + (watch.MAX_SLOTS_PER_RUN - 1) * watch.SLOT
    )
    slots_alerted = [embed["fields"][1]["value"] for embed in channel.sent]
    assert "2026-12-03 04:00" in slots_alerted


def test_p4_evaluation_watch_incomplete_row_during_failed_first_read_is_alerted(
    tmp_path: Path,
) -> None:
    # The first read fails at 04:13. The row is written at 04:20. Recovery at
    # 05:13 must still find it: the boundary fixed by the first attempt holds.
    row = IncompleteRow(
        event_key="assessment:late:SOLUSDT", created_at=at(4, 20), symbol="SOLUSDT"
    )

    async def reader(
        *, assess_start: Any, assess_end: Any, incomplete_since: dt.datetime
    ) -> ReadResult:
        rows = tuple(r for r in (row,) if r.created_at >= incomplete_since)
        return ReadResult(evidence_times=(at(5, 2),), incomplete=rows)

    failing = fake_reader(fail=True)
    channel = FakeChannel()
    assert run(tmp_path, at(4, 13), channel=channel, reader=failing) == 1
    assert run(tmp_path, at(5, 13), channel=channel, reader=reader) == 0
    assert "exit_assessment_incomplete" in kinds(channel)
