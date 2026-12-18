"""
investor_flow_pipeline 테스트 (2026-12-18 신규) - SQLite in-memory, KIS/RDS 호출 없음.

핵심: get_investor_trend() 응답 변환, (ticker, trade_date) 유일 저장, 다시 받은 같은 날짜는
값이 다를 때만 갱신, 새 값이 None이면 기존 값을 지우지 않음, main.analyze_stock 배선.
"""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from db.models import Base, StockInvestorFlow
from market_intelligence.collectors.investor_flow_pipeline import investor_trend_to_rows, save_investor_flow


def _trend(dates, foreign, inst=None, indiv=None):
    n = len(dates)
    return {
        "symbol": "005930", "dates": dates,
        "foreign_net_qty": foreign, "institution_net_qty": inst or [10] * n, "individual_net_qty": indiv or [-10] * n,
        "foreign_net_value": [v * 100 if v is not None else None for v in foreign],
        "institution_net_value": [1000] * n, "individual_net_value": [-1000] * n,
    }


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


class TestInvestorTrendToRows:
    def test_converts_columns_to_rows(self):
        rows = investor_trend_to_rows("005930", "KOSPI", _trend(["20261216", "20261217"], [5, -3]))
        assert [r["trade_date"] for r in rows] == ["20261216", "20261217"]
        assert rows[1]["foreign_net_qty"] == -3 and rows[1]["foreign_net_value"] == -300
        assert rows[0]["ticker"] == "005930" and rows[0]["market"] == "KOSPI"

    def test_empty_or_failed_response(self):
        assert investor_trend_to_rows("005930", "KOSPI", {}) == []
        assert investor_trend_to_rows("005930", "KOSPI", None) == []

    def test_skips_day_with_all_values_missing(self):
        trend = {"dates": ["20261217", "20261218"], **{k: [1, None] for k in (
            "foreign_net_qty", "institution_net_qty", "individual_net_qty",
            "foreign_net_value", "institution_net_value", "individual_net_value")}}
        assert [r["trade_date"] for r in investor_trend_to_rows("005930", "KOSPI", trend)] == ["20261217"]


class TestSaveInvestorFlow:
    def test_insert_then_rerun_is_idempotent(self, session):
        rows = investor_trend_to_rows("005930", "KOSPI", _trend(["20261216", "20261217"], [5, -3]))
        assert save_investor_flow(session, rows) == {"rows_fetched": 2, "rows_saved": 2, "rows_updated": 0}
        assert save_investor_flow(session, rows) == {"rows_fetched": 2, "rows_saved": 0, "rows_updated": 0}
        assert session.query(StockInvestorFlow).count() == 2

    def test_updates_changed_values_and_adds_new_day(self, session):
        save_investor_flow(session, investor_trend_to_rows("005930", "KOSPI", _trend(["20261216", "20261217"], [5, -3])))
        result = save_investor_flow(session, investor_trend_to_rows(
            "005930", "KOSPI", _trend(["20261217", "20261218"], [-4, 7])))
        assert result == {"rows_fetched": 2, "rows_saved": 1, "rows_updated": 1}
        row = session.query(StockInvestorFlow).filter_by(trade_date="20261217").one()
        assert row.foreign_net_qty == -4 and row.foreign_net_value == -400

    def test_none_does_not_erase_existing(self, session):
        save_investor_flow(session, investor_trend_to_rows("005930", "KOSPI", _trend(["20261217"], [5])))
        save_investor_flow(session, investor_trend_to_rows("005930", "KOSPI", _trend(["20261217"], [None])))
        assert session.query(StockInvestorFlow).one().foreign_net_qty == 5

    def test_duplicate_rows_in_batch_saved_once(self, session):
        rows = investor_trend_to_rows("005930", "KOSPI", _trend(["20261217"], [5]))
        assert save_investor_flow(session, rows + rows)["rows_saved"] == 1

    def test_empty_rows(self, session):
        assert save_investor_flow(session, []) == {"rows_fetched": 0, "rows_saved": 0, "rows_updated": 0}


class TestAnalyzeStockWiring:
    def test_analyze_stock_fills_investor_sink_without_extra_calls(self, monkeypatch):
        import main

        class FakeClient:
            calls = {"chart": 0, "investor": 0}

            def get_stock_daily_chart(self, symbol, days=60):
                self.calls["chart"] += 1
                return {}

            def get_investor_trend(self, symbol):
                self.calls["investor"] += 1
                return _trend(["20261217"], [5])

        class FakeManager:
            def run_all(self, data):
                return {"success": True, "final_score": 50, "individual_scores": {}}

        monkeypatch.setattr(main.time, "sleep", lambda s: None)
        client, sink = FakeClient(), []
        main.analyze_stock(FakeManager(), {}, {"symbol": "005930", "market": "KOSPI"}, client,
                           supply_demand_sink={}, investor_rows_sink=sink)
        assert client.calls == {"chart": 1, "investor": 1}
        assert len(sink) == 1 and sink[0]["ticker"] == "005930" and sink[0]["foreign_net_qty"] == 5
