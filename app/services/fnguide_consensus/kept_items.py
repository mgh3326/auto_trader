"""The only FnGuide cells worth storing (hk 8654, decision at-store-needed-only).

Every reader of ``fnguide_values`` asks for a closed set of (section, item) pairs:

* ``app/services/kr_screener/inputs.py`` ``_FNGUIDE`` / ``_FNGUIDE_ROE`` /
  ``_FNGUIDE_FINANCE`` (the last takes its names from
  ``financials._FNGUIDE_GRADE_ACCOUNTS``);
* ``app/services/candidate_scoring/non_price.py`` and
  ``app/services/fnguide_consensus/query.py``, which read the ``consensus`` section. The latter also projects the kept
  Invest and Finance cells for the symbol context.

Nothing else is read, so nothing else is written. ``tests/services/fnguide_consensus/
test_kept_items.py`` fails when a reader asks for an item outside this list, and when
this list holds an item no reader asks for.

The cleanup migration ``20261210_hk8654_fnguide_trim`` keeps its own literal copy of
this list (a migration must not follow later edits); a test pins the two together.
"""

from __future__ import annotations

from collections.abc import Mapping

#: Sections stored whole: the consensus read model returns every item of the section.
KEPT_WHOLE_SECTIONS: frozenset[str] = frozenset({"consensus"})

#: (section -> item names) for every other section a reader asks for.
KEPT_ITEMS: Mapping[str, frozenset[str]] = {
    "finIncome": frozenset(
        {
            "매출액(수익)",
            "매출액",
            "매출총이익",
            "영업이익",
            "(지배주주지분)당기순이익",
            "당기순이익",
            "법인세비용차감전계속사업이익",
            "법인세비용",
        }
    ),
    "finBalance": frozenset(
        {
            "자산총계",
            "지배주주지분",
            "자본총계",
            "부채총계",
            "유동자산",
            "유동부채",
            "현금및현금성자산",
            "단기차입금",
            "장기차입금",
            "사채",
            "유동성장기부채",
        }
    ),
    "finCashFlow": frozenset({"영업활동으로인한현금흐름"}),
    "invValueIndex": frozenset(
        {
            "EPS",
            "EBITDA",
            "EV/EBITDA",
            "CAPEX",
            "FCF",
            "매출액",
            "당기순이익(지배)",
            "자본총계(지배)",
        }
    ),
    "invDividend": frozenset({"DPS"}),
}

#: Pages whose snapshot is not stored again when its kept cells equal the latest
#: stored snapshot of the same symbol and page. Readers pick "the latest
#: ``observed_date <= D``" snapshot, so a skipped day resolves to the first
#: observation of the run, which holds the same values. Consensus and Invest are
#: excluded: their readers also use the snapshot's own ``observed_date`` and
#: ``fetched_at`` (the consensus freshness window and ``vs_previous_day``), which a
#: skipped day would change.
SKIP_UNCHANGED_PAGES: frozenset[str] = frozenset({"Finance"})

#: ``raw_reason`` of every snapshot written from hk 8654 on: the embedded JSON is
#: not stored (nothing reads it).
RAW_NOT_STORED = "not_stored"

#: Page reason when a page carried values but none of them is in the kept list.
NO_KEPT_ITEMS = "no_kept_items"


def is_kept(section: str, item_name: str) -> bool:
    """True when a reader asks for this cell."""
    if section in KEPT_WHOLE_SECTIONS:
        return True
    return item_name in KEPT_ITEMS.get(section, frozenset())


__all__ = [
    "KEPT_ITEMS",
    "KEPT_WHOLE_SECTIONS",
    "NO_KEPT_ITEMS",
    "RAW_NOT_STORED",
    "SKIP_UNCHANGED_PAGES",
    "is_kept",
]
