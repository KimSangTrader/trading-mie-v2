"""터틀 신고가 돌파(2번 분석기법) 규칙/백테스트 엔진 테스트 (2026-10-31)."""
import pandas as pd
import pytest

from market_intelligence.turtle import backtest, rules
from market_intelligence.turtle.rules import TurtleConfig

CFG = TurtleConfig(entry_days=5, n_period=3, exit_days=3, value_days=3, min_avg_value=0, min_price=0)


def _rows(highs, lows=None, closes=None, volume=1000):
    lows = lows or [h - 10 for h in highs]
    closes = closes or [h - 5 for h in highs]
    return [{"high": h, "low": lo, "close": c, "volume": volume} for h, lo, c in zip(highs, lows, closes)]


class TestLevels:
    def test_insufficient_rows_returns_none(self):
        assert rules.compute_levels(_rows([100, 101]), CFG) is None

    def test_levels(self):
        lv = rules.compute_levels(_rows([100, 102, 104, 103, 101, 105]), CFG)
        assert lv["entry_high"] == 105
        assert lv["exit_low"] == 91        # 최근 3일 저가 93, 91, 95
        assert lv["last_close"] == 100
        assert lv["n"] == pytest.approx(10)  # 최근 3일 TR = max(H-L, |H-Cprev|, |L-Cprev|) 모두 10


class TestBreakout:
    LV = {"n": 10.0, "entry_high": 100.0, "exit_low": 80.0, "avg_value": 2e9, "last_close": 3000.0}

    def test_buy_above_level(self):
        assert rules.check_breakout(101, self.LV) == ("BUY", "BREAKOUT")

    def test_no_breakout_at_level(self):
        assert rules.check_breakout(100, self.LV)[1] == "NO_BREAKOUT"

    def test_chase_limit(self):
        assert rules.check_breakout(105.1, self.LV)[1] == "CHASE_LIMIT"

    def test_liquidity_and_price_filters(self):
        assert rules.check_breakout(101, dict(self.LV, avg_value=5e8))[1] == "LOW_LIQUIDITY"
        assert rules.check_breakout(101, dict(self.LV, last_close=1500))[1] == "LOW_PRICE"

    def test_common_stock_filter(self):
        assert rules.is_common_stock("005930")
        assert not rules.is_common_stock("005935")
        assert not rules.is_common_stock("123450", "엔에이치스팩29호")


class TestSizingAndStops:
    def test_unit_shares_by_risk(self):
        # 계좌 478만 * 0.5% = 23,900 / (2 * 1,000) = 11주, 비중 상한 15% = 717,000 / 10,000 = 71주
        assert rules.unit_shares(10_000, 1_000, 4_780_000) == 11

    def test_unit_shares_capped_by_position_limit_including_held(self):
        assert rules.unit_shares(10_000, 100, 4_780_000, held_shares=65) == 6

    def test_stop_trails_highest_minus_2n_and_never_drops(self):
        stop = rules.initial_stop(10_000, 500)
        assert stop == 9_000
        stop = rules.update_stop(stop, highest_price=11_000, last_entry_price=10_000, n=500)
        assert stop == 10_000
        assert rules.update_stop(stop, highest_price=10_500, last_entry_price=10_000, n=500) == 10_000

    def test_pyramid_raises_stop_from_last_entry(self):
        assert rules.update_stop(9_000, highest_price=10_000, last_entry_price=10_250, n=500) == 9_250

    def test_channel_mode_ignores_highest(self):
        cfg = TurtleConfig(exit_mode="channel")
        assert rules.update_stop(9_000, 12_000, 10_000, 500, cfg) == 9_000

    def test_pyramid_trigger_and_max_units(self):
        assert rules.should_add_unit(10_250, 1, 10_000, 500)
        assert not rules.should_add_unit(10_249, 1, 10_000, 500)
        assert not rules.should_add_unit(20_000, 3, 10_000, 500)

    def test_exit_reason(self):
        assert rules.check_exit(9_000, 9_000, 10_000) == "TURTLE_STOP"
        assert rules.check_exit(10_100, 10_200, 10_000) == "TURTLE_TRAIL_PROFIT"
        assert rules.check_exit(10_300, 10_200, 10_000) is None


def _bars(prices):
    """prices: [(date, open, high, low, close)] 한 종목."""
    return pd.DataFrame([{"ticker": "000010", "trade_date": d, "open": o, "high": h, "low": lo, "close": c,
                          "volume": 1_000_000} for d, o, h, lo, c in prices])


class TestBacktestEngine:
    def _base(self):
        # 6일 횡보(고가 105, 저가 95, N=10) 후 돌파
        return [(f"202601{i:02d}", 100, 105, 95, 100) for i in range(1, 7)]

    def test_breakout_then_trailing_profit_exit(self):
        days = self._base() + [
            ("20260107", 104, 110, 103, 109),   # 105 돌파 -> 105 매수, 최초 기준가 85
            ("20260108", 109, 135, 108, 133),   # 추가매수 110,115 / 최고가 135 -> 기준가 115
            ("20260109", 125, 126, 100, 101),   # 저가 100 <= 115 -> 115 청산(평균단가 ~110 위라 익절)
        ]
        m = backtest.build_matrices(_bars(days))
        cfg = TurtleConfig(entry_days=5, n_period=3, exit_days=3, value_days=3, min_avg_value=0, min_price=0,
                           max_position_ratio=1.0)
        res = backtest.run_backtest(m, cfg, capital=10_000_000, start_date="20260107")
        t = res["trades"].iloc[0]
        assert t["entry_date"] == "20260107" and t["exit_date"] == "20260109"
        assert t["units"] == 3
        assert t["exit_price"] == pytest.approx(115)
        assert t["reason"] == "TURTLE_TRAIL_PROFIT"

    def test_gap_down_exits_at_open(self):
        days = self._base() + [
            ("20260107", 104, 106, 103, 105),
            ("20260108", 80, 82, 78, 80),       # 시가 80 < 기준가 85 (-24%, 가격제한폭 이내)
        ]
        m = backtest.build_matrices(_bars(days))
        res = backtest.run_backtest(m, CFG, capital=10_000_000, start_date="20260107")
        t = res["trades"].iloc[0]
        assert t["exit_price"] == 80 and t["reason"] == "TURTLE_STOP"
        assert t["r"] < -1

    def test_chase_limit_skips_gap_up(self):
        days = self._base() + [("20260107", 120, 125, 118, 122)]   # 시가 120 > 105 + 0.5*10
        m = backtest.build_matrices(_bars(days))
        res = backtest.run_backtest(m, CFG, capital=10_000_000, start_date="20260107")
        assert res["trades"].empty

    def test_preferred_stock_excluded(self):
        bars = _bars(self._base() + [("20260107", 104, 110, 103, 109)])
        bars["ticker"] = "000015"
        res = backtest.run_backtest(backtest.build_matrices(bars), CFG, capital=10_000_000, start_date="20260107")
        assert res["trades"].empty

    def test_data_break_blocks_entry_and_neutral_exits(self):
        # 분할 반영 전후가 섞여 종가가 절반이 된 경우: 그 뒤 돌파는 진입 금지
        days = [(f"202601{i:02d}", 200, 210, 190, 200) for i in range(1, 4)] + \
               [(f"202601{i:02d}", 100, 105, 95, 100) for i in range(4, 10)] + [("20260110", 104, 110, 103, 109)]
        m = backtest.build_matrices(_bars(days))
        res = backtest.run_backtest(m, CFG, capital=10_000_000, start_date="20260110")
        assert res["trades"].empty

    def test_data_break_while_holding_exits_at_previous_close(self):
        days = self._base() + [("20260107", 104, 110, 103, 109), ("20260108", 50, 52, 48, 50)]
        m = backtest.build_matrices(_bars(days))
        res = backtest.run_backtest(m, CFG, capital=10_000_000, start_date="20260107")
        t = res["trades"].iloc[0]
        assert t["reason"] == "DATA_BREAK" and t["exit_price"] == 109


class TestEntryDayStop:
    def test_intraday_breakout_low_before_breakout_is_not_a_stop(self):
        cfg = TurtleConfig()
        assert not backtest.stopped_on_entry_day(cfg, open_price=95, level=105, low=80, close=108, stop=85)
        assert backtest.stopped_on_entry_day(cfg, open_price=95, level=105, low=80, close=84, stop=85)

    def test_gap_entry_uses_low(self):
        assert backtest.stopped_on_entry_day(TurtleConfig(), open_price=106, level=105, low=84, close=100, stop=85)

    def test_pessimistic_uses_low(self):
        cfg = TurtleConfig(entry_day_stop="pessimistic")
        assert backtest.stopped_on_entry_day(cfg, open_price=95, level=105, low=80, close=108, stop=85)
