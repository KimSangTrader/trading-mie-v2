"""하이킨아시 규칙/백테스트 엔진 테스트 (2026-11-02)."""
import numpy as np
import pandas as pd
import pytest

from market_intelligence.heikin_ashi import backtest, rules
from market_intelligence.turtle import backtest as turtle_bt
from market_intelligence.turtle.rules import TurtleConfig


def _row(o, h, lo, c):
    return {"open": o, "high": h, "low": lo, "close": c}


class TestHeikinAshi:
    def test_formula(self):
        ha = rules.heikin_ashi([_row(100, 110, 90, 104), _row(104, 112, 100, 110)])
        assert ha[0]["ha_open"] == 102 and ha[0]["ha_close"] == 101
        assert ha[1]["ha_open"] == pytest.approx(101.5)
        assert ha[1]["ha_close"] == pytest.approx(106.5)
        assert ha[1]["ha_high"] == 112 and ha[1]["ha_low"] == 100

    def test_matrix_matches_list_version_with_gap(self):
        rows = [_row(100, 110, 90, 104), _row(104, 112, 100, 110), _row(110, 115, 108, 109)]
        ha = rules.heikin_ashi(rows)
        nan = {"open": np.nan, "high": np.nan, "low": np.nan, "close": np.nan}
        seq = [rows[0], nan, rows[1], rows[2]]          # 둘째 날 거래정지
        o, h, lo, c = (np.array([[r[k]] for r in seq], dtype=float) for k in ("open", "high", "low", "close"))
        mat = rules.heikin_ashi_matrices(o, h, lo, c)
        assert np.isnan(mat["ha_open"][1, 0])            # 거래정지일은 결측
        assert mat["ha_open"][3, 0] == pytest.approx(ha[2]["ha_open"])   # 결측 다음은 이어서 계산

    def test_entry_flip_requires_bearish_run_then_strong_bull(self):
        bear = {"ha_open": 110, "ha_close": 100, "ha_high": 111, "ha_low": 99}
        strong = {"ha_open": 100, "ha_close": 108, "ha_high": 109, "ha_low": 100}
        weak = {"ha_open": 100, "ha_close": 108, "ha_high": 109, "ha_low": 97}
        assert rules.entry_flip([bear, bear, strong])
        assert not rules.entry_flip([bear, bear, weak])      # 아래꼬리 있음
        assert not rules.entry_flip([strong, bear, strong])  # 음봉 1개뿐


def _bars(prices, ticker="000010"):
    return pd.DataFrame([{"ticker": ticker, "trade_date": d, "open": o, "high": h, "low": lo, "close": c,
                          "volume": 1_000_000} for d, o, h, lo, c in prices])


CFG = backtest.HAConfig(n_period=3, value_days=3, min_avg_value=0, min_price=0, taint_days=3)


def _downtrend_then_flip():
    # 하락(HA 음봉 연속) -> 강한 양봉 전환 -> 상승 -> HA 음봉
    days = [(f"202601{i:02d}", 120 - 4 * i, 122 - 4 * i, 114 - 4 * i, 116 - 4 * i) for i in range(1, 7)]
    days += [("20260107", 98, 106, 98, 105),      # 아래꼬리 없는 HA 양봉(저가 98 >= HA시가 97.9) -> 다음날 시가 매수
             ("20260108", 106, 112, 105, 111),    # 시가 106 매수
             ("20260109", 111, 116, 110, 115),
             ("20260110", 112, 113, 100, 101),    # HA 음봉 -> 다음날 시가 매도
             ("20260111", 102, 103, 99, 100)]
    return days


class TestHABacktest:
    def test_flip_entry_next_open_and_exit_on_first_bear(self):
        res = backtest.run_backtest(turtle_bt.build_matrices(_bars(_downtrend_then_flip())), CFG,
                                    capital=10_000_000, start_date="20260105")
        t = res["trades"].iloc[0]
        assert (t["entry_date"], t["exit_date"]) == ("20260108", "20260111")
        assert t["avg_price"] == pytest.approx(106 * 1.00115, abs=0.01)   # 매수 비용 포함, 소수 2자리 반올림
        assert t["exit_price"] == 102 and t["reason"] == "HA_EXIT"

    def test_trend_filter_blocks_entry_in_downtrend(self):
        cfg = backtest.HAConfig(n_period=3, value_days=3, min_avg_value=0, min_price=0, taint_days=3,
                                trend_filter=True, ma_days=5, ma_slope_days=1)
        res = backtest.run_backtest(turtle_bt.build_matrices(_bars(_downtrend_then_flip())), cfg,
                                    capital=10_000_000, start_date="20260105")
        assert res["trades"].empty

    def test_emergency_stop(self):
        days = _downtrend_then_flip()[:8] + [("20260109", 100, 101, 80, 85)]
        res = backtest.run_backtest(turtle_bt.build_matrices(_bars(days)), CFG, capital=10_000_000,
                                    start_date="20260105")
        t = res["trades"].iloc[0]
        assert t["reason"] == "HA_STOP" and t["exit_price"] < 106


class TestTurtleHAExit:
    def test_breakout_entry_exits_next_open_after_bear(self):
        days = [(f"202601{i:02d}", 100, 105, 95, 100) for i in range(1, 7)]
        days += [("20260107", 104, 110, 103, 109), ("20260108", 108, 108, 95, 96), ("20260109", 97, 99, 96, 98)]   # 8일 HA 음봉
        cfg = TurtleConfig(entry_days=5, n_period=3, exit_days=3, value_days=3, min_avg_value=0, min_price=0,
                           exit_mode="heikin_ashi")
        res = turtle_bt.run_backtest(turtle_bt.build_matrices(_bars(days)), cfg, capital=10_000_000,
                                     start_date="20260107")
        t = res["trades"].iloc[0]
        assert t["exit_date"] == "20260109" and t["exit_price"] == 97 and t["reason"] == "HA_EXIT"
