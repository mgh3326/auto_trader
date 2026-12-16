from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

PINE_PATH = (
    Path(__file__).resolve().parents[3]
    / "research"
    / "tradingview"
    / "pine"
    / "practice_overlay.pine"
)
README_PATH = (
    Path(__file__).resolve().parents[3] / "research" / "tradingview" / "README.md"
)


def _source() -> str:
    return PINE_PATH.read_text(encoding="utf-8")


def _compact(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_practice_overlay_declares_indicator_and_nonrepainting_security() -> None:
    text = _source()
    assert text.splitlines()[0] == "//@version=6"
    assert re.search(r"^indicator\(", text, flags=re.MULTILINE)
    assert not re.search(r"^strategy\(", text, flags=re.MULTILINE)
    assert "lookahead_on" not in text
    assert text.count("request.security(") == 2
    assert text.count("calcHtfTrend()[1]") == 2
    assert text.count("lookahead=barmerge.lookahead_off") == 2
    assert "varip" not in text
    compact = _compact(text)
    assert "lastSwingHigh > prevSwingHigh" in compact
    assert "lastSwingLow > prevSwingLow" in compact
    assert "lastSwingHigh < prevSwingHigh" in compact
    assert "lastSwingLow < prevSwingLow" in compact
    assert 'state == 1 ? "up" : state == -1 ? "down" : "range"' in compact


def test_practice_overlay_has_balanced_delimiters() -> None:
    pairs = {"(": ")", "[": "]", "{": "}"}
    closing = set(pairs.values())
    stack: list[str] = []
    for line in _source().splitlines():
        in_string = False
        escaped = False
        for index, char in enumerate(line):
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
                continue
            if char == "/" and index + 1 < len(line) and line[index + 1] == "/":
                break
            if char in pairs:
                stack.append(pairs[char])
            elif char in closing:
                assert stack, f"unmatched closing delimiter {char!r} in {line!r}"
                assert stack.pop() == char, f"mismatched delimiter {char!r} in {line!r}"
    assert not stack, f"unclosed delimiters: {stack}"


def test_practice_overlay_inputs_cover_each_layer() -> None:
    compact = _compact(_source())
    expected = [
        'input.bool(true, "Show HTF trend"',
        'input.timeframe("D", "HTF 1"',
        'input.timeframe("W", "HTF 2"',
        'input.bool(true, "Show structure levels"',
        'input.int(5, "Levels per side", minval=1, maxval=5',
        'input.bool(true, "Show order blocks"',
        'input.int(5, "Order blocks per side", minval=1, maxval=5',
        'input.bool(true, "Show fair-value gaps"',
        'input.int(5, "FVGs per side", minval=1, maxval=5',
        'input.bool(true, "Show fakeout markers"',
        'input.bool(true, "Show evidence count"',
        'input.string("Auto", "Evidence direction"',
        'input.bool(true, "Show trade plan"',
        'input.price(0.0, "Entry (0 = off)"',
        'input.price(0.0, "Stop (0 = off)"',
        'input.price(0.0, "Target 1 (0 = off)"',
        'input.price(0.0, "Target 2 (0 = off)"',
    ]
    for token in expected:
        assert token in compact


def test_practice_overlay_implements_confirmed_structure_levels() -> None:
    compact = _compact(_source())
    assert "ta.pivothigh(high, structurePivotLen, structurePivotLen)" in compact
    assert "ta.pivotlow(low, structurePivotLen, structurePivotLen)" in compact
    assert "line.set_color(item, brokenColor)" in compact
    assert "f_close_broke_since(structurePivotHigh, true, structurePivotLen)" in compact
    assert "while array.size(resistanceLines) > maxStructure" in compact
    assert "while array.size(supportLines) > maxStructure" in compact
    assert "line.delete(array.shift(resistanceLines))" in compact
    assert "line.delete(array.shift(supportLines))" in compact


def test_practice_overlay_implements_order_blocks_gaps_and_mitigation() -> None:
    compact = _compact(_source())
    assert "close[1] < open[1] and close > open[1]" in compact
    assert "close[1] > open[1] and close < open[1]" in compact
    assert "box.new(left=bar_index - 1, top=open[1]" in compact
    assert "box.new(left=bar_index - 1, top=close[1]" in compact
    assert "low > high[2]" in compact
    assert "high < low[2]" in compact
    assert "box.new(left=bar_index - 2, top=low" in compact
    assert "box.new(left=bar_index - 2, top=low[2]" in compact
    assert (
        "bullishSide ? low <= box.get_top(item) : high >= box.get_bottom(item)"
        in compact
    )
    assert "while array.size(bullObBoxes) > maxOrderBlocks" in compact
    assert "while array.size(bearFvgBoxes) > maxFvgs" in compact


def test_practice_overlay_implements_fakeouts_evidence_and_plan() -> None:
    compact = _compact(_source())
    assert "f_one_bar_resistance_fakeout" in compact
    assert "f_two_bar_support_fakeout" in compact
    assert compact.count("plotshape(") == 4
    assert (
        "close[1] <= levelPrice and high > levelPrice and close < levelPrice" in compact
    )
    assert (
        "close[1] >= levelPrice and low < levelPrice and close > levelPrice" in compact
    )
    assert "close[1] > levelPrice and close < levelPrice" in compact
    assert "close[1] < levelPrice and close > levelPrice" in compact
    assert "f_near_unbroken_level" in compact
    assert "evidenceCountShown" in compact
    assert "evidenceMaxShown" in compact
    assert "evidencePriceShown := close" in compact
    assert "str.tostring(evidencePriceShown, format.mintick)" in compact
    assert "table.new(position.top_right, 4, 4" in compact
    assert "f_r_multiple(entryPrice, stopPrice, target1Price)" in compact
    assert "f_r_multiple(entryPrice, stopPrice, target2Price)" in compact
    assert "100.0 / (1.0 + value)" in compact
    assert "r1 < 1.5" in compact
    assert "r2 < 1.5" in compact
    assert "plot(showPlan and entryPrice > 0 ? entryPrice : na" in compact
    assert "plot(showPlan and stopPrice > 0 ? stopPrice : na" in compact
    assert "plot(showPlan and target1Price > 0 ? target1Price : na" in compact
    assert "plot(showPlan and target2Price > 0 ? target2Price : na" in compact


def test_practice_overlay_drawings_are_gated_to_confirmed_bars() -> None:
    text = _source()
    assert "if barstate.isconfirmed" in text
    for line in text.splitlines():
        if "line.new(" in line or "box.new(" in line:
            assert line.startswith("            "), line


def test_readme_documents_bar_replay_and_input_table() -> None:
    text = README_PATH.read_text(encoding="utf-8")
    assert "## Practice overlay with Bar Replay" in text
    assert "### Practice overlay inputs" in text
    for token in [
        "HTF 1 / HTF 2",
        "Levels per side",
        "Order blocks per side",
        "FVGs per side",
        "Evidence direction",
        "Entry / Stop / Target 1 / Target 2",
        "lookahead_off",
        "break-even win rate",
    ]:
        assert token in text
