"""
터틀 신고가 돌파 일봉 백테스트 엔진 (2026-10-31 신규)

================================================================================
【변경 이력】
================================================================================
【2026-10-31】최초 생성 - rules.py의 규칙을 일봉으로 시뮬레이션한다(DB/API 접근 없음).
- 하루 처리 순서: ① 보유 종목 청산(시가 갭 하락이면 시가, 장중 저가가 기준가 이하면 기준가)
  -> ② 추가매수(고가가 트리거 이상이면 max(시가, 트리거)) -> ③ 장 마감 후 최고가 갱신 및
  청산기준가 상향 -> ④ 신규 진입(고가 > 전일까지 N일 최고가면 max(시가, 돌파가)) -> ⑤ 평가.
- 【보수적 가정】일봉은 장중 순서를 모른다:
  · 같은 날 청산기준가와 추가매수 트리거를 둘 다 건드리면 청산이 먼저라고 본다.
  · 진입일 손절(entry_day_stop): 기본 "realistic" - 시가 갭 진입이면 저가로, 장중 돌파 진입이면
    종가가 기준가 이하일 때만 손절(장중 돌파일의 저가는 대부분 돌파 전). "pessimistic"은 저가만
    보면 손절(첫 실행 결과 - 거래의 17%가 진입일 손절로 처리돼 과도). 진입일엔 추가매수 안 함.
  · 청산기준가 상향은 그날 고가를 반영해 "다음 날부터" 적용한다(장중 고점 후 같은 날 하락
    청산은 일봉으로 알 수 없음 - 장중 루프 배선 시 같은 규칙으로 맞출 것).
  · 시가가 돌파가 + 0.5N 위면 추격하지 않고 그날은 건너뛴다(장중엔 되돌림 후 매수 가능 - 보수적).
  · 시가 기준 상한가 근처(전일 대비 +29.5% 이상)면 매수 불가로 본다.
- 같은 날 돌파 종목이 여럿이면 최근 20일 평균 거래대금 큰 순서(장중엔 먼저 돌파한 순서 - 차이 있음).
- 비용: 매수 수수료+슬리피지, 매도 수수료+증권거래세+슬리피지(기본값은 COSTS 참고).
- 생존 편향: 입력이 현재 상장 종목뿐이면 결과가 실제보다 낙관적이다.
- 데이터 불연속(종가 변화가 가격제한폭 ±30% 초과 - 수정주가 반영 시점 차이 등): 그 구간이
  진입 판정 기간에 걸린 종목은 진입하지 않고, 보유 중이면 전일 종가로 중립 청산(DATA_BREAK).
【2026-11-02】exit_mode="heikin_ashi"(HA-3) 추가 - 청산기준가는 마지막 매수가 - 2N만(최고가 추적 없음),
  장 마감 HA 음봉이면 다음날 시가 청산(HA_EXIT). 정의는 heikin_ashi/rules.py.
================================================================================
"""
from dataclasses import dataclass, field, replace
from math import floor, isnan
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from market_intelligence.turtle import rules
from market_intelligence.turtle.rules import TurtleConfig

COSTS = {
    "buy": 0.00015 + 0.001,            # 수수료 0.015% + 슬리피지 0.1%
    "sell": 0.00015 + 0.0020 + 0.001,  # 수수료 0.015% + 증권거래세 0.20% + 슬리피지 0.1%
}
LIMIT_UP_RATIO = 1.295
JUMP_UP, JUMP_DOWN = 1.31, 0.69   # 종가 기준 이 범위를 벗어나면 데이터 불연속
CASH_RESERVE_RATIO = 0.10


@dataclass
class _Position:
    ticker: str
    sector: Optional[str]
    n: float
    entry_i: int
    entry_capital: float
    stop: float
    highest: float
    last_entry: float
    shares: int = 0
    cost: float = 0.0           # 매수 총비용(수수료 포함)
    units: int = 0
    fills: List[tuple] = field(default_factory=list)

    @property
    def average_price(self) -> float:
        return self.cost / self.shares if self.shares else 0.0


def stopped_on_entry_day(config: TurtleConfig, open_price: float, level: float, low: float, close: float,
                         stop: float) -> bool:
    """진입일에 손절됐다고 볼지. pessimistic: 저가가 기준가 이하면 손절.
    realistic: 시가 갭 진입(시가 >= 돌파가)이면 그 뒤 저가이므로 저가로 판정, 장중 돌파 진입이면 저가는
    대부분 돌파 전이라 종가가 기준가 이하일 때만 손절(돌파 후 되밀린 것이 확실한 경우)."""
    if config.entry_day_stop == "pessimistic" or open_price >= level:
        return low <= stop
    return close <= stop


def build_matrices(bars: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    """long 형식(ticker, trade_date, open, high, low, close, volume) -> 날짜 x 종목 행렬.
    시가/거래량 0(거래정지) 행은 결측으로 본다."""
    df = bars.copy()
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    bad = (df["open"] <= 0) | (df["volume"] <= 0) | (df["high"] <= 0) | (df["low"] <= 0)
    df.loc[bad, ["open", "high", "low", "close", "volume"]] = np.nan
    wide = {c: df.pivot(index="trade_date", columns="ticker", values=c).sort_index() for c in
            ("open", "high", "low", "close", "volume")}
    return wide


def compute_indicators(m: Dict[str, pd.DataFrame], config: TurtleConfig) -> Dict[str, pd.DataFrame]:
    """rules.compute_levels()와 같은 정의를 행렬로(모두 전일까지 데이터 = shift(1))."""
    h, l, c = m["high"], m["low"], m["close"]
    prev_c = c.shift(1)
    tr = pd.concat([(h - l), (h - prev_c).abs(), (l - prev_c).abs()]).groupby(level=0).max().reindex(h.index)
    # 가격제한폭(±30%)을 넘는 종가 변화 = 데이터 불연속(수정주가 반영 시점 차이, 신규상장 직후 등).
    # 불연속이 진입 판정 구간(entry_days + n_period) 안에 있으면 그 종목은 진입하지 않는다.
    ratio = c / prev_c.ffill()
    jump = ((ratio > JUMP_UP) | (ratio < JUMP_DOWN)).astype(float)
    tainted = jump.rolling(config.entry_days + config.n_period, min_periods=1).max() > 0
    entry_high = h.rolling(config.entry_days).max().shift(1).mask(tainted)
    return {
        "jump": jump.to_numpy() > 0,
        "n": tr.rolling(config.n_period).mean().shift(1),
        "entry_high": entry_high,
        "exit_low": l.rolling(config.exit_days).min().shift(1),
        "avg_value": (c * m["volume"]).rolling(config.value_days).mean().shift(1),
        "prev_close": prev_c,
    }


def run_backtest(
    m: Dict[str, pd.DataFrame],
    config: TurtleConfig,
    capital: float,
    start_date: str,
    sectors: Optional[Dict[str, str]] = None,
    names: Optional[Dict[str, str]] = None,
    market_ok: Optional[pd.Series] = None,
    costs: Dict[str, float] = COSTS,
) -> Dict[str, Any]:
    sectors, names = sectors or {}, names or {}
    ind = compute_indicators(m, config)
    ha_bear = None
    if config.exit_mode == "heikin_ashi":   # HA-3: 장 마감 HA 음봉 -> 다음날 시가 청산(2N 손절은 유지)
        from market_intelligence.heikin_ashi.backtest import HAConfig, ha_signals
        ha_bear = ha_signals(m, HAConfig())["bear"]
    pending_exit: set = set()
    dates = list(m["close"].index)
    tickers = list(m["close"].columns)
    O, H, L, C = (m[k].to_numpy() for k in ("open", "high", "low", "close"))
    N, HH, XL, AV, PC = (ind[k].to_numpy() for k in ("n", "entry_high", "exit_low", "avg_value", "prev_close"))
    JUMP = ind["jump"]
    eligible = np.array([rules.is_common_stock(t, names.get(t)) for t in tickers])
    last_close = np.full(len(tickers), np.nan)

    cash = capital
    equity_prev = capital
    positions: Dict[int, _Position] = {}
    trades: List[Dict[str, Any]] = []
    equity_curve: List[tuple] = []
    shadow: Dict[int, Dict[str, float]] = {}      # S1 필터용 가상 거래
    shadow_last_win: Dict[int, bool] = {}

    def open_risk() -> float:
        return sum(max(0.0, p.shares * (p.average_price - p.stop)) for p in positions.values())

    def buy(pos: _Position, price: float, shares: int, i: int) -> bool:
        nonlocal cash
        spend = price * shares * (1 + costs["buy"])
        if shares <= 0 or spend > cash - CASH_RESERVE_RATIO * equity_prev:
            return False
        cash -= spend
        pos.shares += shares
        pos.cost += spend
        pos.units += 1
        pos.last_entry = price
        pos.fills.append((dates[i], price, shares))
        return True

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
        d = dates[i]
        exited_today = set()

        # ① 청산 ② 추가매수 ③ 기준가 상향
        for j in list(positions):
            pos = positions[j]
            o, h, lo = O[i, j], H[i, j], L[i, j]
            if isnan(o):
                continue
            if JUMP[i, j]:   # 데이터 불연속 - 손익을 알 수 없으므로 전일 종가로 중립 청산
                sell(j, float(last_close[j]), i, "DATA_BREAK")
                exited_today.add(j)
                continue
            if j in pending_exit:
                sell(j, o, i, "HA_EXIT")
                exited_today.add(j)
                continue
            exit_price, reason = None, None
            if o <= pos.stop:
                exit_price = o
            elif lo <= pos.stop:
                exit_price = pos.stop
            elif config.exit_mode == "channel" and not isnan(XL[i, j]) and lo < XL[i, j]:
                exit_price, reason = min(o, XL[i, j]), "TURTLE_CHANNEL_EXIT"
            if exit_price is not None:
                reason = reason or rules.check_exit(exit_price, pos.stop, pos.average_price, config=config)
                sell(j, exit_price, i, reason or "TURTLE_STOP")
                exited_today.add(j)
                continue
            while rules.should_add_unit(h, pos.units, pos.last_entry, pos.n, config):
                price = max(o, rules.pyramid_trigger(pos.last_entry, pos.n, config))
                shares = rules.unit_shares(price, pos.n, equity_prev, pos.shares, config)
                room = config.max_portfolio_risk_ratio * equity_prev - open_risk()
                shares = min(shares, floor(max(room, 0) / (config.stop_n * pos.n)))
                if not buy(pos, price, shares, i):
                    break
                pos.stop = rules.update_stop(pos.stop, pos.highest, price, pos.n, config)
            pos.highest = max(pos.highest, h)
            pos.stop = rules.update_stop(pos.stop, pos.highest, pos.last_entry, pos.n, config)
            if ha_bear is not None and ha_bear[i, j]:
                pending_exit.add(j)

        # S1 필터용 가상 거래 갱신(실제 보유와 무관하게 모든 돌파를 추적)
        if config.use_s1_filter:
            for j in list(shadow):
                s = shadow[j]
                o, h, lo = O[i, j], H[i, j], L[i, j]
                if isnan(o):
                    continue
                if lo <= s["stop"]:
                    shadow_last_win[j] = min(o, s["stop"]) > s["entry"]
                    del shadow[j]
                    continue
                s["highest"] = max(s["highest"], h)
                s["stop"] = rules.update_stop(s["stop"], s["highest"], s["entry"], s["n"], config)

        # ④ 신규 진입
        breakout = (H[i] > HH[i]) & ~np.isnan(HH[i]) & ~np.isnan(N[i]) & ~np.isnan(O[i])
        idx = np.flatnonzero(breakout)
        if len(idx):
            idx = idx[np.argsort(-np.nan_to_num(AV[i, idx]))]
        allow_market = market_ok is None or bool(market_ok.get(d, False))
        for j in idx:
            n, level, o = N[i, j], HH[i, j], O[i, j]
            entry = max(o, level)
            was_win = shadow_last_win.get(j, False)
            if config.use_s1_filter and j not in shadow:
                shadow[j] = {"entry": entry, "n": n, "stop": rules.initial_stop(entry, n, config), "highest": H[i, j]}
            if not allow_market or not eligible[j] or j in positions or j in exited_today:
                continue
            if len(positions) >= config.max_positions:
                continue
            levels = {"n": n, "entry_high": level, "exit_low": XL[i, j], "avg_value": AV[i, j],
                      "last_close": PC[i, j]}
            # 체결가는 돌파가 자체로 보고(1호가 위 차이는 슬리피지 비용에 포함), 판정은 "돌파가 초과"로 한다
            action, _ = rules.check_breakout(entry if entry > level else np.nextafter(level, np.inf), levels, config)
            if action != "BUY" or entry >= PC[i, j] * LIMIT_UP_RATIO:
                continue
            if config.use_s1_filter and was_win:
                continue
            sector = sectors.get(tickers[j])
            if sector and sum(1 for p in positions.values() if p.sector == sector) >= config.max_per_sector:
                continue
            shares = rules.unit_shares(entry, n, equity_prev, 0, config)
            room = config.max_portfolio_risk_ratio * equity_prev - open_risk()
            shares = min(shares, floor(max(room, 0) / (config.stop_n * n)))
            pos = _Position(ticker=tickers[j], sector=sector, n=n, entry_i=i, entry_capital=equity_prev,
                            stop=rules.initial_stop(entry, n, config), highest=entry, last_entry=entry)
            if not buy(pos, entry, shares, i):
                continue
            positions[j] = pos
            if stopped_on_entry_day(config, o, level, L[i, j], C[i, j], pos.stop):
                sell(j, pos.stop, i, "TURTLE_STOP")
                exited_today.add(j)
                continue
            pos.highest = max(pos.highest, H[i, j])
            pos.stop = rules.update_stop(pos.stop, pos.highest, pos.last_entry, pos.n, config)
            if ha_bear is not None and ha_bear[i, j]:
                pending_exit.add(j)

        # ⑤ 평가
        today_close = C[i]
        has = ~np.isnan(today_close)
        last_close[has] = today_close[has]
        equity = cash + sum(p.shares * (last_close[j] if not isnan(last_close[j]) else p.average_price)
                            for j, p in positions.items())
        equity_curve.append((d, equity, len(positions)))
        equity_prev = equity

    # 기간 끝에 남은 포지션은 마지막 종가로 평가 청산(통계에 "OPEN_AT_END"로 표시)
    for j in list(positions):
        sell(j, float(last_close[j]), len(dates) - 1, "OPEN_AT_END")
    return {"trades": pd.DataFrame(trades),
            "equity": pd.DataFrame(equity_curve, columns=["date", "equity", "positions"]).set_index("date")}


def summarize(result: Dict[str, Any], capital: float) -> Dict[str, Any]:
    trades, eq = result["trades"], result["equity"]
    out: Dict[str, Any] = {"trades": len(trades)}
    if eq.empty:
        return out
    curve = eq["equity"]
    years = max(len(curve) / 245.0, 1e-9)
    out["total_return_pct"] = (curve.iloc[-1] / capital - 1) * 100
    out["cagr_pct"] = ((curve.iloc[-1] / capital) ** (1 / years) - 1) * 100
    out["mdd_pct"] = ((curve / curve.cummax()) - 1).min() * 100
    out["exposure_pct"] = (eq["positions"] > 0).mean() * 100
    if trades.empty:
        return out
    wins, losses = trades[trades["pnl"] > 0], trades[trades["pnl"] <= 0]
    out["win_rate_pct"] = len(wins) / len(trades) * 100
    out["profit_factor"] = wins["pnl"].sum() / -losses["pnl"].sum() if len(losses) and losses["pnl"].sum() else float("inf")
    out["avg_r"] = trades["r"].mean()
    out["avg_win_r"] = wins["r"].mean() if len(wins) else 0.0
    out["avg_loss_r"] = losses["r"].mean() if len(losses) else 0.0
    out["best_r"] = trades["r"].max()
    streak = longest = 0
    for pnl in trades.sort_values("exit_date")["pnl"]:
        streak = streak + 1 if pnl <= 0 else 0
        longest = max(longest, streak)
    out["max_consecutive_losses"] = longest
    out["avg_hold_days"] = trades["hold_days"].mean()
    return out


def yearly(result: Dict[str, Any], capital: float) -> pd.DataFrame:
    trades, eq = result["trades"], result["equity"]
    rows = []
    curve = eq["equity"]
    for year in sorted({d[:4] for d in curve.index}):
        part = curve[[d.startswith(year) for d in curve.index]]
        before = curve[[d < f"{year}0101" for d in curve.index]]
        base = before.iloc[-1] if len(before) else capital
        t = trades[trades["exit_date"].str.startswith(year)] if not trades.empty else trades
        gp = t[t["pnl"] > 0]["pnl"].sum() if len(t) else 0
        gl = -t[t["pnl"] <= 0]["pnl"].sum() if len(t) else 0
        rows.append({"year": year, "return_pct": (part.iloc[-1] / base - 1) * 100,
                     "mdd_pct": ((part / part.cummax()) - 1).min() * 100, "trades": len(t),
                     "pf": gp / gl if gl else float("nan")})
    return pd.DataFrame(rows)
