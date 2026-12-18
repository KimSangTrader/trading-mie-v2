"""
market_daily_collector 테스트 (2026-12-18 신규) - Fake KIS 클라이언트 + SQLite in-memory.

핵심: 원본 필드 변환, 투자자/프로그램 날짜 병합, 300영업일 페이지 넘김(since), 프로그램 구간
분할, (market, trade_date) 유일 저장과 값 변경 시 갱신, 조회 실패 시 중단.
"""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from db.models import Base, MarketInvestorDaily
from market_intelligence.collectors import market_daily_collector as mdc


def _inv(day, close="5150.48", frgn="-273345"):
    return {"stck_bsop_date": day, "bstp_nmix_oprc": "5145.57", "bstp_nmix_hgpr": "5236.44",
            "bstp_nmix_lwpr": "5113.76", "bstp_nmix_prpr": close, "bstp_nmix_prdy_ctrt": "-0.06",
            "frgn_ntby_qty": "-1826", "frgn_ntby_tr_pbmn": frgn, "prsn_ntby_qty": "-1954",
            "prsn_ntby_tr_pbmn": "-239180", "orgn_ntby_qty": "2604", "orgn_ntby_tr_pbmn": "443903",
            "scrt_ntby_tr_pbmn": "556150", "ivtr_ntby_tr_pbmn": "-128017", "fund_ntby_tr_pbmn": "741",
            "insu_ntby_tr_pbmn": "-7046", "bank_ntby_tr_pbmn": "1605", "pe_fund_ntby_tr_pbmn": "12499",
            "etc_corp_ntby_tr_pbmn": "68622"}


def _prog(day, value="458334"):
    return {"stck_bsop_date": day, "whol_smtn_ntby_qty": "873", "whol_smtn_ntby_tr_pbmn": value,
            "arbt_smtn_ntby_tr_pbmn": "84735", "nabt_smtn_ntby_tr_pbmn": "373599"}


class FakeClient:
    """투자자: base_date 이하 날짜 중 최신 page개. 프로그램: 구간 안의 날짜."""

    def __init__(self, days, page=3, fail=False):
        self.days, self.page, self.fail = sorted(days, reverse=True), page, fail
        self.investor_calls, self.program_calls = [], []

    def get_market_investor_daily(self, market, base_date):
        self.investor_calls.append((market, base_date))
        if self.fail:
            return None
        return [_inv(d) for d in self.days if d <= base_date][:self.page]

    def get_program_trade_daily(self, market, start, end):
        self.program_calls.append((market, start, end))
        return [_prog(d) for d in self.days if start <= d <= end]


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(mdc.time, "sleep", lambda s: None)


class TestParseAndMerge:
    def test_parse_units_and_types(self):
        row = mdc.parse_rows([_inv("20261218")], mdc.INVESTOR_FIELDS)["20261218"]
        assert row["index_close"] == 5150.48 and row["index_change_pct"] == -0.06
        assert row["foreign_net_value"] == -273345 and row["foreign_net_qty"] == -1826
        assert row["pension_fund_net_value"] == 741

    def test_blank_and_bad_values_become_none(self):
        raw = _inv("20261218")
        raw.update(frgn_ntby_tr_pbmn="", prsn_ntby_qty="abc")
        row = mdc.parse_rows([raw, {"bstp_nmix_prpr": "1"}], mdc.INVESTOR_FIELDS)
        assert list(row) == ["20261218"]
        assert row["20261218"]["foreign_net_value"] is None and row["20261218"]["individual_net_qty"] is None

    def test_merge_keeps_days_present_on_one_side(self):
        rows = mdc.merge_market_rows("KOSPI", mdc.parse_rows([_inv("20261217")], mdc.INVESTOR_FIELDS),
                                     mdc.parse_rows([_prog("20261217"), _prog("20261218")], mdc.PROGRAM_FIELDS))
        assert [r["trade_date"] for r in rows] == ["20261217", "20261218"]
        assert rows[0]["index_close"] == 5150.48 and rows[0]["program_net_value"] == 458334
        assert rows[1]["index_close"] is None and rows[1]["program_net_value"] == 458334


class TestFetch:
    def test_daily_mode_one_investor_call_per_market(self, session):
        client = FakeClient(["20261216", "20261217", "20261218"])
        result = mdc.collect(client, session, "20261218")
        assert len(client.investor_calls) == 2
        assert result["KOSPI"]["rows_saved"] == 3 and result["KOSDAQ"]["rows_saved"] == 3
        assert session.query(MarketInvestorDaily).count() == 6

    def test_backfill_pages_back_until_since(self, session):
        days = [f"202612{d:02d}" for d in range(1, 19)]
        client = FakeClient(days, page=5)
        mdc.fetch_investor(client, "KOSPI", "20261218", "20261203")
        bases = [b for _, b in client.investor_calls]
        assert bases[0] == "20261218" and bases[1] == "20261213"   # 가장 오래된 날짜 하루 전부터 다음 페이지
        got = mdc.fetch_investor(FakeClient(days, page=5), "KOSPI", "20261218", "20261203")
        assert min(got) == "20261203" and len(got) == 16

    def test_program_split_into_windows(self, monkeypatch):
        monkeypatch.setattr(mdc, "PROGRAM_WINDOW_DAYS", 10)
        client = FakeClient([])
        mdc.fetch_program(client, "KOSPI", "20261218", "20261120")
        assert [(s, e) for _, s, e in client.program_calls] == [
            ("20261209", "20261218"), ("20261129", "20261208"), ("20261120", "20261128")]

    def test_failure_raises(self, session):
        with pytest.raises(RuntimeError):
            mdc.collect(FakeClient(["20261218"], fail=True), session, "20261218")


class TestSave:
    def test_rerun_idempotent_then_update_on_change(self, session):
        rows = mdc.merge_market_rows("KOSPI", mdc.parse_rows([_inv("20261218")], mdc.INVESTOR_FIELDS), {})
        assert mdc.save_market_rows(session, rows)["rows_saved"] == 1
        assert mdc.save_market_rows(session, rows) == {"rows_fetched": 1, "rows_saved": 0, "rows_updated": 0}
        changed = mdc.merge_market_rows("KOSPI", mdc.parse_rows([_inv("20261218", frgn="-1")], mdc.INVESTOR_FIELDS),
                                        mdc.parse_rows([_prog("20261218")], mdc.PROGRAM_FIELDS))
        assert mdc.save_market_rows(session, changed)["rows_updated"] == 1
        rec = session.query(MarketInvestorDaily).one()
        assert rec.foreign_net_value == -1 and rec.program_net_value == 458334
        assert float(rec.index_close) == pytest.approx(5150.48)

    def test_none_does_not_erase(self, session):
        mdc.save_market_rows(session, mdc.merge_market_rows(
            "KOSPI", {}, mdc.parse_rows([_prog("20261218")], mdc.PROGRAM_FIELDS)))
        mdc.save_market_rows(session, mdc.merge_market_rows(
            "KOSPI", mdc.parse_rows([_inv("20261218")], mdc.INVESTOR_FIELDS), {}))
        rec = session.query(MarketInvestorDaily).one()
        assert rec.program_net_value == 458334 and rec.foreign_net_value == -273345
