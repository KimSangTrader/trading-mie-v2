"""
stock_investor_daily_collector 테스트 (2026-12-19 신규) - Fake KIS 클라이언트 + SQLite in-memory.

핵심: 종목마다 기준일 1회 조회, 기관 세부까지 저장, 재실행 시 중복 없이 바뀐 값만 갱신,
일부 실패는 건너뛰고 연속 실패는 중단(그 전까지 받은 건 저장).
"""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from db.models import Base, StockInvestorFlow
from market_intelligence.collectors import stock_investor_daily_collector as sidc


def _trend(ticker, days, foreign=100):
    n = len(days)
    return {"symbol": ticker, "dates": list(days), "foreign_net_qty": [10] * n, "foreign_net_value": [foreign] * n,
            "institution_net_qty": [5] * n, "institution_net_value": [50] * n,
            "individual_net_qty": [-15] * n, "individual_net_value": [-150] * n,
            "pension_fund_net_value": [7] * n}


class FakeClient:
    def __init__(self, fail=(), foreign=100):
        self.fail, self.foreign, self.calls = set(fail), foreign, []

    def get_investor_trade_daily(self, ticker, base_date):
        self.calls.append((ticker, base_date))
        if ticker in self.fail:
            return None
        return _trend(ticker, ["20261217", "20261218"], self.foreign)


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


UNIVERSE = [("005930", "KOSPI"), ("035720", "KOSPI"), ("091990", "KOSDAQ")]


def test_one_call_per_ticker_and_breakdown_saved(session):
    client = FakeClient()
    stats = sidc.collect(client, session, UNIVERSE, "20261218", rate_limit_sec=0)
    assert client.calls == [(t, "20261218") for t, _ in UNIVERSE]
    assert stats == {"tickers": 3, "failed": 0, "rows_saved": 6, "rows_updated": 0}
    rec = session.query(StockInvestorFlow).filter_by(ticker="091990", trade_date="20261218").one()
    assert rec.market == "KOSDAQ" and rec.foreign_net_value == 100 and rec.pension_fund_net_value == 7


def test_rerun_updates_only_changed(session):
    sidc.collect(FakeClient(), session, UNIVERSE, "20261218", rate_limit_sec=0)
    assert sidc.collect(FakeClient(), session, UNIVERSE, "20261218", rate_limit_sec=0)["rows_updated"] == 0
    stats = sidc.collect(FakeClient(foreign=-1), session, UNIVERSE, "20261218", rate_limit_sec=0)
    assert stats["rows_saved"] == 0 and stats["rows_updated"] == 6
    assert session.query(StockInvestorFlow).count() == 6


def test_single_failure_skipped(session):
    stats = sidc.collect(FakeClient(fail={"035720"}), session, UNIVERSE, "20261218", rate_limit_sec=0)
    assert stats["failed"] == 1 and stats["rows_saved"] == 4


def test_consecutive_failures_stop_but_keep_saved(session, monkeypatch):
    monkeypatch.setattr(sidc, "MAX_CONSECUTIVE_FAIL", 2)
    with pytest.raises(RuntimeError):
        sidc.collect(FakeClient(fail={"035720", "091990"}), session, UNIVERSE, "20261218", rate_limit_sec=0)
    assert session.query(StockInvestorFlow).count() == 2
