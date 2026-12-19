"""
대형 저변동 후보군(C5) 선별 (2026-12-19 신규)

================================================================================
【변경 이력】
================================================================================
【2026-12-19】최초 생성
- 배경: 기존 매입대상 조회(테마/섹터/시장수급)를 폐기하고(12/19 사용자 지시) 3년 데이터로 검증한
  후보군을 새 기준으로 삼는다. 검증: 2023-08~2024 선택 / 2025~2026 확인, 20~60일 승률이 두 구간 모두
  기준(유동성 전 종목)보다 높았다(60일 A 54% vs 37%, B 58% vs 41%). 연구 스크립트는 커밋하지 않음.
- 조건(그날 20일 평균 거래대금 5억 이상 종목 중 순위, 모두 그날 종가까지의 정보만 사용):
  시가총액 상위 20%, 20일 일간수익률 표준편차 하위 40%, 63일 최고가 대비 위치 상위 40%,
  20일 수익률 상위 20% 제외, 거래량(5일/60일 평균) 상하위 20% 제외, 외국인 5일 순매수/시총 하위 20% 제외.
- 시가총액 = 종가 x 상장주식수(listed_shares CSV - KIS 현재가 lstn_stcn, 수시 갱신). 없는 종목은 제외된다.
================================================================================
"""
from typing import Dict

import pandas as pd

LIQUIDITY_MIN = 5e8          # 20일 평균 거래대금(원)
MIN_HISTORY = 63             # 최고가 기간


def compute_candidates(prices: pd.DataFrame, flows: pd.DataFrame, shares: Dict[str, float], asof: str) -> pd.DataFrame:
    """prices: ticker, trade_date, open, high, close, volume / flows: ticker, trade_date, foreign_net_value(백만원).
    asof 종가 기준 후보군과 지표를 돌려준다(index=ticker)."""
    P = prices[prices.trade_date <= asof]
    F = flows[flows.trade_date <= asof]
    H = P.pivot(index="trade_date", columns="ticker", values="high").sort_index().astype(float)
    C = P.pivot(index="trade_date", columns="ticker", values="close").reindex_like(H).astype(float)
    V = P.pivot(index="trade_date", columns="ticker", values="volume").reindex_like(H).astype(float)
    FV = F.pivot(index="trade_date", columns="ticker", values="foreign_net_value").reindex(
        index=H.index, columns=H.columns).astype(float) * 1e6
    if H.empty or H.index[-1] != asof or len(H) < MIN_HISTORY:
        return pd.DataFrame()

    last = asof
    c = C.loc[last]
    metrics = pd.DataFrame({
        "close": c,
        "mcap": c * pd.Series(shares, dtype=float).reindex(C.columns),
        "vol20": C.pct_change().rolling(20).std().loc[last],
        "near_high": (c / H.rolling(MIN_HISTORY, min_periods=60).max().loc[last] - 1),
        "ret20": c / C.shift(20).loc[last] - 1,
        "volume_ratio": V.rolling(5).mean().loc[last] / V.rolling(60).mean().loc[last],
        "foreign5": FV.rolling(5, min_periods=5).sum().loc[last],
        "tv20": (C * V).rolling(20, min_periods=20).mean().loc[last],
    })
    metrics["foreign5_mcap"] = metrics.foreign5 / metrics.mcap
    liquid = metrics[metrics.tv20 >= LIQUIDITY_MIN]
    rank = liquid.rank(pct=True)
    keep = ((rank.mcap > 0.8) & (rank.vol20 <= 0.4) & (rank.near_high > 0.6) & (rank.ret20 <= 0.8)
            & (rank.volume_ratio > 0.2) & (rank.volume_ratio <= 0.8) & (rank.foreign5_mcap > 0.2))
    return liquid[keep].sort_values("mcap", ascending=False)
