"""
모의 운용 로직 테스트 (2026-12-19 신규) - portfolio.step/place_orders, screen.compute_candidates.

핵심: 시가 체결·수량(위험 1%/손절 20%), 현금 한도, 장중 손절(갭 하락은 시가), 60일 만료 후 다음날 시가 청산,
시세 없는 날 보류, 상태 직렬화 왕복, 후보 조건(대형·저변동·고점 근접).
"""
import numpy as np
import pandas as pd
import pytest

from market_intelligence.paper import portfolio as pf
from market_intelligence.paper.screen import compute_candidates


def _state(cash=1_000_000):
    return pf.PaperState(capital=cash, cash=cash, start_date="20261218", last_run_date="20261218")


def test_buy_at_open_sized_by_risk():
    s = _state()
    pf.place_orders(s, "20261218", [("A", "에이")], seed=1)
    ev = pf.step(s, "20261221", {"A": (10_000, 9_900, 10_100)})
    # 1,000,000 x 1% / (10,000 x 20%) = 5주
    assert ev[0]["type"] == "BUY" and ev[0]["qty"] == 5
    p = s.positions["A"]
    assert p.stop == pytest.approx(8_000) and p.age == 1 and p.last_close == 10_100
    assert s.cash == pytest.approx(1_000_000 - 5 * 10_000 * (1 + pf.BUY_COST))
    assert s.pending_buys == []


def test_cash_limit_skips_unaffordable():
    s = _state(cash=100_000)
    s.pending_buys = [{"ticker": "BIG", "name": "", "equity_ref": 10_000_000, "order_date": "20261218"},
                      {"ticker": "SMALL", "name": "", "equity_ref": 100_000, "order_date": "20261218"}]
    pf.step(s, "20261221", {"BIG": (50_000, 49_000, 50_000), "SMALL": (1_000, 990, 1_000)})
    assert "BIG" not in s.positions and s.positions["SMALL"].qty == 5


def test_stop_hits_intraday_and_gap_down_uses_open():
    s = _state()
    pf.place_orders(s, "20261218", [("A", ""), ("B", "")], seed=1)
    pf.step(s, "20261221", {"A": (10_000, 9_900, 10_000), "B": (10_000, 9_900, 10_000)})
    ev = pf.step(s, "20261222", {"A": (9_000, 7_500, 7_600), "B": (7_000, 6_900, 7_100)})
    sells = {e["ticker"]: e for e in ev if e["type"] == "SELL"}
    assert sells["A"]["price"] == pytest.approx(8_000)        # 장중 손절가
    assert sells["B"]["price"] == 7_000                        # 시가가 이미 손절가 아래
    assert not s.positions


def test_time_exit_next_open_after_hold_days(monkeypatch):
    monkeypatch.setattr(pf, "HOLD_DAYS", 2)
    s = _state()
    pf.place_orders(s, "20261218", [("A", "")], seed=1)
    pf.step(s, "20261221", {"A": (10_000, 9_900, 10_000)})
    pf.step(s, "20261222", {"A": (10_000, 9_900, 10_500)})
    assert s.pending_sells == ["A"]
    ev = pf.step(s, "20261223", {"A": (11_000, 10_900, 11_000)})
    assert ev[0]["type"] == "SELL" and ev[0]["price"] == 11_000 and "만료" in ev[0]["reason"]


def test_missing_bar_defers():
    s = _state()
    pf.place_orders(s, "20261218", [("A", "")], seed=1)
    pf.step(s, "20261221", {"A": (10_000, 9_900, 10_000)})
    pf.step(s, "20261222", {})                                 # 거래정지 등
    assert s.positions["A"].age == 1


def test_state_roundtrip_and_orders_exclude_held():
    s = _state()
    pf.place_orders(s, "20261218", [("A", "")], seed=1)
    pf.step(s, "20261221", {"A": (10_000, 9_900, 10_000)})
    s2 = pf.PaperState.from_dict(s.to_dict())
    assert s2.positions["A"].qty == s.positions["A"].qty and s2.equity() == pytest.approx(s.equity())
    orders = pf.place_orders(s2, "20261221", [("A", ""), ("B", "")])
    assert [o["ticker"] for o in orders] == ["B"]


def test_screen_picks_large_lowvol_near_high():
    rng = np.random.default_rng(0)
    days = [f"2026{m:02d}{d:02d}" for m in (8, 9, 10, 11) for d in range(1, 29)][:90]
    rows, flows, shares = [], [], {}
    for k in range(50):
        t = f"{k:06d}"
        shares[t] = 1e6 * (k + 1)                               # 번호가 클수록 대형
        calm = k % 2 == 0                                        # 짝수 = 저변동 완만한 상승, 거래량 일정
        rets = rng.normal(0.0005, 0.003, len(days)) if calm else rng.normal(-0.002, 0.04, len(days))
        price = 10_000 * np.cumprod(1 + rets)
        for d, p in zip(days, price):
            rows.append({"ticker": t, "trade_date": d, "open": p, "high": p * 1.001, "close": p,
                         "volume": 1.5e5 if calm else 1e5 * (1 + rng.random())})
            flows.append({"ticker": t, "trade_date": d, "foreign_net_value": 0})
    cand = compute_candidates(pd.DataFrame(rows), pd.DataFrame(flows), shares, days[-1])
    assert len(cand) > 0
    assert all(int(t) % 2 == 0 for t in cand.index)                 # 고변동(홀수)은 없음
    assert cand.index.astype(int).min() >= 30                                   # 대형 쪽만
    assert compute_candidates(pd.DataFrame(rows), pd.DataFrame(flows), shares, "20991231").empty
