"""
터틀 신고가 돌파(2번 분석기법) 순수 규칙 함수 (2026-10-31 신규)

================================================================================
【변경 이력】
================================================================================
【2026-10-31】최초 생성
- 1번 분석기법(섹터/테마 계층형 랭킹)과 무관하게 개별 종목 N일 신고가 돌파로 진입하는
  두 번째 방식. 사용자가 터틀 트레이딩 방식 적용을 지시, 설계안 승인(10/31).
- 백테스트(market_intelligence/turtle/backtest.py)와 이후 장중 루프 배선이 같은 함수를
  쓰도록 DB/API 접근 없는 순수 함수로만 둔다(trade_execution/atr.py 등과 같은 원칙).
- 진입: 현재가 > 전일까지 entry_days일 최고가(S2=55, S1=20). 돌파 가격 + max_chase_n*N
  보다 높으면 추격하지 않는다. 거래대금/주가 하한 미달 종목 제외.
- 자금: 1유닛 = 계좌 unit_risk_ratio(0.5%) 위험 / (stop_n*N). 마지막 매수가 + 0.5N마다
  1유닛 추가, 최대 max_units(3). 종목당 max_position_ratio(15%) 상한.
- 【사용자 지정 청산 규칙 - 10/31】청산기준가 = 보유 중 최고가 - 2N, 위로만 올린다.
  추가매수 때도 (마지막 매수가 - 2N)과 비교해 올린다. 현재가가 청산기준가 이하면 전량
  청산(최고가가 오르기 전이면 손절, 올린 뒤면 익절). 원래 터틀의 N일 최저가 이탈 청산
  (exit_mode="channel")은 백테스트 비교용으로만 남긴다.
- N = 20일 ATR(단순평균, trade_execution/atr.py와 같은 방식). 청산기준가 계산의 N은
  첫 진입 시점 값으로 고정한다(터틀 관례 - 보유 중 변동성이 커져도 기준가 폭이 넓어지지 않음).
================================================================================
"""
from dataclasses import dataclass
from math import floor
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class TurtleConfig:
    entry_days: int = 55                 # 돌파 기준 기간(S2=55, S1=20)
    n_period: int = 20                   # N(ATR) 기간
    stop_n: float = 2.0                  # 청산기준가 = 최고가(또는 매수가) - stop_n * N
    pyramid_step_n: float = 0.5          # 마지막 매수가 + 이 배수*N마다 1유닛 추가
    max_units: int = 3                   # 종목당 최대 유닛 수(원래 터틀 4 - 소액 계좌라 3)
    unit_risk_ratio: float = 0.005       # 1유닛 위험 = 계좌의 0.5%
    max_position_ratio: float = 0.15     # 종목당 최대 투자 비중
    max_chase_n: float = 0.5             # 돌파 가격 + 이 배수*N 위면 추격 안 함
    min_avg_value: float = 1_000_000_000.0  # 최근 value_days일 평균 거래대금 하한(원)
    value_days: int = 20
    min_price: float = 2_000.0
    max_positions: int = 4               # 2번 방식 동시 보유 상한
    max_per_sector: int = 2
    max_portfolio_risk_ratio: float = 0.05
    use_s1_filter: bool = False          # 직전 돌파가 수익이었으면 이번 돌파를 건너뜀(원래 S1 규칙)
    exit_mode: str = "trailing"          # "trailing"(사용자 규칙) | "channel"(원래 터틀, 비교용) | "heikin_ashi"(HA-3, 11/2)
    exit_days: int = 20                  # channel 모드의 N일 최저가 기간
    entry_day_stop: str = "realistic"    # 백테스트 전용 - 진입일 장중 순서 가정(backtest.py 변경이력 참고)


DEFAULT_TURTLE_CONFIG = TurtleConfig()


def is_common_stock(ticker: str, name: Optional[str] = None) -> bool:
    """보통주만(우선주 코드는 끝자리가 0이 아님), 스팩 제외."""
    if not ticker or ticker[-1] != "0":
        return False
    return not (name and "스팩" in name)


def compute_levels(rows: List[Dict[str, Any]], config: TurtleConfig = DEFAULT_TURTLE_CONFIG) -> Optional[Dict[str, float]]:
    """전일까지의 일봉(과거->최근, 당일 제외)으로 진입/청산 기준을 계산한다. 데이터 부족이면 None."""
    need = max(config.entry_days, config.n_period + 1, config.exit_days, config.value_days)
    if not rows or len(rows) < need:
        return None
    try:
        highs = [float(r["high"]) for r in rows]
        lows = [float(r["low"]) for r in rows]
        closes = [float(r["close"]) for r in rows]
        values = [float(r["close"]) * float(r["volume"]) for r in rows[-config.value_days:]]
    except (KeyError, TypeError, ValueError):
        return None
    trs = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
           for i in range(len(rows) - config.n_period, len(rows))]
    n = sum(trs) / len(trs)
    if n <= 0:
        return None
    return {
        "n": n,
        "entry_high": max(highs[-config.entry_days:]),
        "exit_low": min(lows[-config.exit_days:]),
        "avg_value": sum(values) / len(values),
        "last_close": closes[-1],
    }


def check_breakout(current_price: Optional[float], levels: Optional[Dict[str, float]],
                   config: TurtleConfig = DEFAULT_TURTLE_CONFIG) -> Tuple[str, str]:
    """("BUY"|"NO_ENTRY", 사유)."""
    if not current_price or not levels:
        return "NO_ENTRY", "MISSING_DATA"
    if levels["last_close"] < config.min_price:
        return "NO_ENTRY", "LOW_PRICE"
    if levels["avg_value"] < config.min_avg_value:
        return "NO_ENTRY", "LOW_LIQUIDITY"
    if current_price <= levels["entry_high"]:
        return "NO_ENTRY", "NO_BREAKOUT"
    if current_price > levels["entry_high"] + config.max_chase_n * levels["n"]:
        return "NO_ENTRY", "CHASE_LIMIT"
    return "BUY", "BREAKOUT"


def unit_shares(price: float, n: float, capital: float, held_shares: int = 0,
                config: TurtleConfig = DEFAULT_TURTLE_CONFIG) -> int:
    """이번에 살 1유닛 수량 - 위험 기준과 종목당 비중 상한(이미 보유분 포함) 중 작은 값."""
    if not price or price <= 0 or not n or n <= 0 or capital <= 0:
        return 0
    by_risk = floor(capital * config.unit_risk_ratio / (config.stop_n * n))
    by_limit = floor(capital * config.max_position_ratio / price) - held_shares
    return max(min(by_risk, by_limit), 0)


def initial_stop(entry_price: float, n: float, config: TurtleConfig = DEFAULT_TURTLE_CONFIG) -> float:
    return entry_price - config.stop_n * n


def update_stop(current_stop: float, highest_price: float, last_entry_price: float, n: float,
                config: TurtleConfig = DEFAULT_TURTLE_CONFIG) -> float:
    """청산기준가 = max(현재 기준가, 최고가 - 2N, 마지막 매수가 - 2N) - 절대 내리지 않는다.
    channel 모드(원래 터틀)는 최고가 추적 없이 마지막 매수가 - 2N만 본다."""
    candidates = [current_stop, last_entry_price - config.stop_n * n]
    if config.exit_mode == "trailing":
        candidates.append(highest_price - config.stop_n * n)
    return max(candidates)


def pyramid_trigger(last_entry_price: float, n: float, config: TurtleConfig = DEFAULT_TURTLE_CONFIG) -> float:
    return last_entry_price + config.pyramid_step_n * n


def should_add_unit(current_price: float, units: int, last_entry_price: float, n: float,
                    config: TurtleConfig = DEFAULT_TURTLE_CONFIG) -> bool:
    return units < config.max_units and current_price >= pyramid_trigger(last_entry_price, n, config)


def check_exit(current_price: Optional[float], stop_price: float, average_price: float,
               exit_low: Optional[float] = None, config: TurtleConfig = DEFAULT_TURTLE_CONFIG) -> Optional[str]:
    """청산 사유 또는 None. 기준가가 평균단가 이상이면 익절(TURTLE_TRAIL_PROFIT), 아래면 손절."""
    if not current_price:
        return None
    if current_price <= stop_price:
        return "TURTLE_TRAIL_PROFIT" if stop_price >= average_price else "TURTLE_STOP"
    if config.exit_mode == "channel" and exit_low is not None and current_price < exit_low:
        return "TURTLE_CHANNEL_EXIT"
    return None
