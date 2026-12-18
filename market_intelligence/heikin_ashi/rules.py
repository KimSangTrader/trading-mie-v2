"""
하이킨아시(Heikin-Ashi) 캔들 계산/신호 (2026-11-02 신규) - 2번 분석기법 후보 백테스트용

================================================================================
【변경 이력】
================================================================================
【2026-11-02】최초 생성
- 터틀 백테스트(손익비 1.07/비관 0.90, 통과 기준 미달) 후 사용자가 하이킨아시 기준
  백테스트를 지시. 과최적화를 피하려고 변형 3개를 결과를 보기 전에 정했다:
    HA-1 순수: HA 음봉 2개 이상 연속 뒤 아래꼬리 없는 HA 양봉 -> 다음날 시가 매수,
         첫 HA 음봉 -> 다음날 시가 매도.
    HA-2 추세필터: HA-1 + 종가 > 60일 이동평균, 60일 이동평균이 5일 전보다 높음.
    HA-3 터틀 진입 + HA 청산: 55일 돌파 진입(터틀 추가매수 포함), 첫 HA 음봉 -> 다음날 시가 매도
         (turtle.backtest의 exit_mode="heikin_ashi").
  모든 변형에 진입가 - 2N 비상 손절(장중)을 둔다 - 수량 계산(1유닛 0.5% 위험)과 위험 관리용.
- HA 정의: HA종가 = (O+H+L+C)/4, HA시가 = (전일 HA시가 + 전일 HA종가)/2(첫 봉은 (O+C)/2),
  HA고가 = max(H, HA시가, HA종가), HA저가 = min(L, HA시가, HA종가).
  HA 값은 그날 종가가 나와야 확정되므로 신호는 장 마감 후 확정, 체결은 다음날 시가(미래 참조 없음).
================================================================================
"""
from typing import Any, Dict, List

import numpy as np


def heikin_ashi(rows: List[Dict[str, Any]]) -> List[Dict[str, float]]:
    """과거->최근 일봉 dict 리스트 -> 같은 길이의 HA 캔들 리스트(ha_open/ha_high/ha_low/ha_close)."""
    out: List[Dict[str, float]] = []
    for r in rows:
        o, h, lo, c = (float(r[k]) for k in ("open", "high", "low", "close"))
        ha_close = (o + h + lo + c) / 4
        ha_open = (o + c) / 2 if not out else (out[-1]["ha_open"] + out[-1]["ha_close"]) / 2
        out.append({"ha_open": ha_open, "ha_close": ha_close,
                    "ha_high": max(h, ha_open, ha_close), "ha_low": min(lo, ha_open, ha_close)})
    return out


def is_bullish(candle: Dict[str, float]) -> bool:
    return candle["ha_close"] > candle["ha_open"]


def is_bearish(candle: Dict[str, float]) -> bool:
    return candle["ha_close"] < candle["ha_open"]


def is_strong_bullish(candle: Dict[str, float], tol: float = 1e-9) -> bool:
    """아래꼬리 없는 HA 양봉(HA저가 == HA시가)."""
    return is_bullish(candle) and candle["ha_low"] >= candle["ha_open"] * (1 - tol)


def entry_flip(candles: List[Dict[str, float]], min_bearish: int = 2) -> bool:
    """마지막 봉이 아래꼬리 없는 양봉이고 그 직전 min_bearish개가 모두 음봉."""
    if len(candles) < min_bearish + 1:
        return False
    return is_strong_bullish(candles[-1]) and all(is_bearish(c) for c in candles[-1 - min_bearish:-1])


def heikin_ashi_matrices(o: np.ndarray, h: np.ndarray, lo: np.ndarray, c: np.ndarray) -> Dict[str, np.ndarray]:
    """날짜 x 종목 행렬 버전(heikin_ashi()와 같은 정의). 결측 봉(거래정지)은 HA도 결측으로 두고,
    다음 유효 봉은 마지막 유효 HA 값에서 이어간다."""
    ha_close = (o + h + lo + c) / 4
    ha_open = np.full_like(ha_close, np.nan)
    prev_o = np.full(o.shape[1], np.nan)
    prev_c = np.full(o.shape[1], np.nan)
    for i in range(o.shape[0]):
        valid = ~np.isnan(ha_close[i])
        seed = valid & np.isnan(prev_o)
        cont = valid & ~np.isnan(prev_o)
        ha_open[i, seed] = (o[i, seed] + c[i, seed]) / 2
        ha_open[i, cont] = (prev_o[cont] + prev_c[cont]) / 2
        prev_o[valid] = ha_open[i, valid]
        prev_c[valid] = ha_close[i, valid]
    ha_high = np.fmax(h, np.fmax(ha_open, ha_close))
    ha_low = np.fmin(lo, np.fmin(ha_open, ha_close))
    ha_high[np.isnan(ha_close)] = np.nan
    ha_low[np.isnan(ha_close)] = np.nan
    return {"ha_open": ha_open, "ha_close": ha_close, "ha_high": ha_high, "ha_low": ha_low}
