"""
하이킨아시 일봉 백테스트 엔진 (2026-11-02 신규) - HA-1/HA-2 (변형 정의는 rules.py 변경이력).
HA-3(터틀 진입 + HA 청산)은 turtle.backtest.run_backtest(exit_mode="heikin_ashi")가 처리한다.

================================================================================
【변경 이력】
================================================================================
【2026-11-02】최초 생성
- 하루 처리 순서: ① 전날 마감에 확정된 청산 신호 -> 시가 매도, 아니면 비상 손절(시가 갭이면
  시가, 장중 저가가 손절가 이하면 손절가) -> ② 전날 마감에 확정된 진입 신호 -> 시가 매수
  (최근 20일 평균 거래대금 큰 순서), 진입일 저가가 손절가 이하면 손절(시가 진입이라 저가는
  진입 이후 - 보수적 가정 불필요) -> ③ 장 마감: 보유 종목 HA 음봉이면 다음날 청산 예약,
  신규 신호 계산 -> ④ 평가.
- 수량/한도/비용/데이터 불연속 처리는 터틀 백테스트와 같다(비교 가능하도록):
  1유닛 = 계좌 0.5% 위험 / 2N(추가매수 없음), 종목당 15%, 동시 4종목, 섹터당 2, 총 위험 5%,
  현금 10% 유보, 매수 0.115% / 매도 0.315%, 시가가 전일 대비 +29.5% 이상이면 매수 불가.
================================================================================
"""
from dataclasses import dataclass
from math import floor, isnan
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from market_intelligence.heikin_ashi.rules import heikin_ashi_matrices
from market_intelligence.turtle import rules as turtle_rules
from market_intelligence.turtle.backtest import (CASH_RESERVE_RATIO, COSTS, LIMIT_UP_RATIO, _Position,
                                                 compute_indicators)
from market_intelligence.turtle.rules import TurtleConfig


@dataclass(frozen=True)
class HAConfig:
    min_bearish: int = 2              # 진입 전 연속 HA 음봉 수
    trend_filter: bool = False        # HA-2: 종가 > MA, MA 상승
    ma_days: int = 60
    ma_slope_days: int = 5
    stop_n: float = 2.0               # 비상 손절 = 진입가 - stop_n * N
    n_period: int = 20
    unit_risk_ratio: float = 0.005
    max_position_ratio: float = 0.15
    min_avg_value: float = 1_000_000_000.0
    value_days: int = 20
    min_price: float = 2_000.0
    max_positions: int = 4
    max_per_sector: int = 2
    max_portfolio_risk_ratio: float = 0.05
    taint_days: int = 75              # 이 기간 안에 데이터 불연속이 있으면 진입 안 함


def ha_signals(m: Dict[str, pd.DataFrame], config: HAConfig) -> Dict[str, np.ndarray]:
    """장 마감 기준 신호 행렬: entry(진입 신호), bear(HA 음봉)."""
    O, H, L, C = (m[k].to_numpy() for k in ("open", "high", "low", "close"))
    ha = heikin_ashi_matrices(O, H, L, C)
    with np.errstate(invalid="ignore"):
        bull = ha["ha_close"] > ha["ha_open"]
        bear = ha["ha_close"] < ha["ha_open"]
        strong = bull & (ha["ha_low"] >= ha["ha_open"] * (1 - 1e-9))
    prior = np.ones_like(bear)
    for k in range(1, config.min_bearish + 1):
        shifted = np.zeros_like(bear)
        shifted[k:] = bear[:-k]
        prior &= shifted
    entry = strong & prior
    if config.trend_filter:
        ma = m["close"].rolling(config.ma_days).mean()
        with np.errstate(invalid="ignore"):
            entry &= (m["close"] > ma).to_numpy() & (ma > ma.shift(config.ma_slope_days)).to_numpy()
    return {"entry": entry, "bear": bear}


def run_backtest(
    m: Dict[str, pd.DataFrame],
    config: HAConfig,
    capital: float,
    start_date: str,
    sectors: Optional[Dict[str, str]] = None,
    names: Optional[Dict[str, str]] = None,
    market_ok: Optional[pd.Series] = None,
    costs: Dict[str, float] = COSTS,
) -> Dict[str, Any]:
    sectors, names = sectors or {}, names or {}
    sizing = TurtleConfig(stop_n=config.stop_n, unit_risk_ratio=config.unit_risk_ratio,
                          max_position_ratio=config.max_position_ratio, n_period=config.n_period,
                          value_days=config.value_days)
    ind = compute_indicators(m, sizing)
    sig = ha_signals(m, config)
    dates = list(m["close"].index)
    tickers = list(m["close"].columns)
    O, L, C = (m[k].to_numpy() for k in ("open", "low", "close"))
    N, AV, PC, JUMP = ind["n"].to_numpy(), ind["avg_value"].to_numpy(), ind["prev_close"].to_numpy(), ind["jump"]
    tainted = pd.DataFrame(JUMP.astype(float)).rolling(config.taint_days, min_periods=1).max().to_numpy() > 0
    eligible = np.array([turtle_rules.is_common_stock(t, names.get(t)) for t in tickers])
    last_close = np.full(len(tickers), np.nan)

    cash, equity_prev = capital, capital
    positions: Dict[int, _Position] = {}
    pending_exit: set = set()
    pending_entry: List[int] = []
    trades: List[Dict[str, Any]] = []
    equity_curve: List[tuple] = []

    def open_risk() -> float:
        return sum(max(0.0, p.shares * (p.average_price - p.stop)) for p in positions.values())

    def sell(j: int, price: float, i: int, reason: str) -> None:
        nonlocal cash
        pos = positions.pop(j)
        pending_exit.discard(j)
        proceeds = price * pos.shares * (1 - costs["sell"])
        cash += proceeds
        pnl = proceeds - pos.cost
        trades.append({
            "ticker": pos.ticker, "sector": pos.sector, "entry_date": dates[pos.entry_i], "exit_date": dates[i],
            "hold_days": i - pos.entry_i, "units": pos.units, "shares": pos.shares,
            "avg_price": round(pos.average_price, 2), "exit_price": price, "pnl": round(pnl),
            "r": pnl / (pos.entry_capital * config.unit_risk_ratio), "reason": reason,
        })

    start_i = next((i for i, d in enumerate(dates) if d >= start_date), len(dates))
    for i in range(start_i, len(dates)):
        exited_today = set()

        # ① 청산
        for j in list(positions):
            pos = positions[j]
            o, lo = O[i, j], L[i, j]
            if isnan(o):
                continue
            if JUMP[i, j]:
                sell(j, float(last_close[j]), i, "DATA_BREAK")
            elif j in pending_exit:
                sell(j, o, i, "HA_EXIT")
            elif o <= pos.stop:
                sell(j, o, i, "HA_STOP")
            elif lo <= pos.stop:
                sell(j, pos.stop, i, "HA_STOP")
            else:
                continue
            exited_today.add(j)

        # ② 진입(전날 마감 신호)
        allow_market = market_ok is None or bool(market_ok.get(dates[i], False))
        for j in pending_entry if allow_market else []:
            if j in positions or j in exited_today or len(positions) >= config.max_positions:
                continue
            o, n = O[i, j], N[i, j]
            if isnan(o) or isnan(n) or n <= 0 or o >= PC[i, j] * LIMIT_UP_RATIO:
                continue
            sector = sectors.get(tickers[j])
            if sector and sum(1 for p in positions.values() if p.sector == sector) >= config.max_per_sector:
                continue
            shares = turtle_rules.unit_shares(o, n, equity_prev, 0, sizing)
            room = config.max_portfolio_risk_ratio * equity_prev - open_risk()
            shares = min(shares, floor(max(room, 0) / (config.stop_n * n)))
            spend = o * shares * (1 + costs["buy"])
            if shares <= 0 or spend > cash - CASH_RESERVE_RATIO * equity_prev:
                continue
            cash -= spend
            positions[j] = _Position(ticker=tickers[j], sector=sector, n=n, entry_i=i, entry_capital=equity_prev,
                                     stop=o - config.stop_n * n, highest=o, last_entry=o, shares=shares,
                                     cost=spend, units=1, fills=[(dates[i], o, shares)])
            if L[i, j] <= positions[j].stop:
                sell(j, positions[j].stop, i, "HA_STOP")
                exited_today.add(j)

        # ③ 장 마감 신호
        for j in positions:
            if sig["bear"][i, j]:
                pending_exit.add(j)
        cand = np.flatnonzero(sig["entry"][i] & eligible & ~tainted[i] & ~np.isnan(C[i]))
        with np.errstate(invalid="ignore"):
            cand = cand[(C[i, cand] >= config.min_price) & (np.nan_to_num(AV[i, cand]) >= config.min_avg_value)]
        pending_entry = list(cand[np.argsort(-np.nan_to_num(AV[i, cand]))])

        # ④ 평가
        has = ~np.isnan(C[i])
        last_close[has] = C[i, has]
        equity = cash + sum(p.shares * (last_close[j] if not isnan(last_close[j]) else p.average_price)
                            for j, p in positions.items())
        equity_curve.append((dates[i], equity, len(positions)))
        equity_prev = equity

    for j in list(positions):
        sell(j, float(last_close[j]), len(dates) - 1, "OPEN_AT_END")
    return {"trades": pd.DataFrame(trades),
            "equity": pd.DataFrame(equity_curve, columns=["date", "equity", "positions"]).set_index("date")}
