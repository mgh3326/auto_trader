# tests/test_candles_sync_common.py
from __future__ import annotations

from types import SimpleNamespace


class TestBuildInsertSql:
    def test_kr_insert_sql_structure(self) -> None:
        from app.services.candles_sync_common import SyncTableConfig, build_insert_sql

        cfg = SyncTableConfig(table_name="kr_candles_1m", partition_col="venue")
        sql_text = str(build_insert_sql(cfg))

        assert "INSERT INTO public.kr_candles_1m" in sql_text
        assert "%(venue)s" in sql_text
        assert "ON CONFLICT (time, symbol, venue)" in sql_text
        assert "DO NOTHING" in sql_text
        assert "DO UPDATE" not in sql_text

    def test_us_insert_sql_structure(self) -> None:
        from app.services.candles_sync_common import SyncTableConfig, build_insert_sql

        cfg = SyncTableConfig(table_name="us_candles_1m", partition_col="exchange")
        sql_text = str(build_insert_sql(cfg))

        assert "INSERT INTO public.us_candles_1m" in sql_text
        assert "%(exchange)s" in sql_text
        assert "ON CONFLICT (time, symbol, exchange)" in sql_text
        assert "DO NOTHING" in sql_text
        assert "DO UPDATE" not in sql_text


class TestBuildSymbolUnion:
    @staticmethod
    def _identity_normalize(value: object) -> str | None:
        s = str(value or "").strip().upper()
        return s or None

    def test_combines_kis_and_manual(self) -> None:
        from app.services.candles_sync_common import build_symbol_union

        kis = [{"pdno": "005930"}, {"pdno": "035420"}]
        manual = [SimpleNamespace(ticker="000660")]

        result = build_symbol_union(
            kis,
            manual,
            holdings_field="pdno",
            normalize_fn=self._identity_normalize,
        )

        assert result == {"005930", "035420", "000660"}

    def test_skips_none_values(self) -> None:
        from app.services.candles_sync_common import build_symbol_union

        kis = [{"pdno": None}, {"pdno": ""}]
        manual = [SimpleNamespace(ticker=None)]

        result = build_symbol_union(
            kis,
            manual,
            holdings_field="pdno",
            normalize_fn=self._identity_normalize,
        )

        assert result == set()

    def test_uses_ovrs_pdno_for_us(self) -> None:
        from app.services.candles_sync_common import build_symbol_union

        kis = [{"ovrs_pdno": "AAPL"}, {"ovrs_pdno": "MSFT"}]
        manual = [SimpleNamespace(ticker="NVDA")]

        result = build_symbol_union(
            kis,
            manual,
            holdings_field="ovrs_pdno",
            normalize_fn=self._identity_normalize,
        )

        assert result == {"AAPL", "MSFT", "NVDA"}

    def test_handles_object_attrs(self) -> None:
        from app.services.candles_sync_common import build_symbol_union

        kis = [SimpleNamespace(pdno="005930")]
        manual = [SimpleNamespace(ticker="000660")]

        result = build_symbol_union(
            kis,
            manual,
            holdings_field="pdno",
            normalize_fn=self._identity_normalize,
        )

        assert result == {"005930", "000660"}

    def test_deduplicates(self) -> None:
        from app.services.candles_sync_common import build_symbol_union

        kis = [{"pdno": "005930"}]
        manual = [SimpleNamespace(ticker="005930")]

        result = build_symbol_union(
            kis,
            manual,
            holdings_field="pdno",
            normalize_fn=self._identity_normalize,
        )

        assert result == {"005930"}
