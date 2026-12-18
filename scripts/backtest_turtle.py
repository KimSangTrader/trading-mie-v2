"""
터틀 신고가 돌파(2번 분석기법) 백테스트 실행기 (2026-10-31 신규)

DB 일봉(stock_price_history, 수정주가)을 읽어 market_intelligence/turtle/backtest.py로
여러 변형을 비교한다. DB는 읽기만 한다. --fetch-market은 KODEX 200(069500) 일봉을 KIS에서
받아 시장 필터(전일 종가 > 200일 이동평균)에 쓴다 - 시세 조회 전용, 장중 실행 금지.

사용법:
    venv/bin/python scripts/backtest_turtle.py [--start 20230801] [--cache 경로.pkl] [--fetch-market] [--trades-dir 디렉터리]
"""
import argparse
import contextlib
import io
import os
import sys
from dataclasses import replace
from datetime import datetime, timedelta

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from market_intelligence.turtle import backtest  # noqa: E402
from market_intelligence.turtle.rules import TurtleConfig  # noqa: E402

CAPITAL = 4_780_000.0

VARIANTS = {
    "S2-55 최고가-2N (사용자 규칙)": TurtleConfig(entry_days=55),
    "S1-20 최고가-2N": TurtleConfig(entry_days=20),
    "S1-20 최고가-2N + S1필터": TurtleConfig(entry_days=20, use_s1_filter=True),
    "S2-55 원래 터틀(20일 최저가 청산, 비교용)": TurtleConfig(entry_days=55, exit_mode="channel", exit_days=20),
}
MARKET_VARIANTS = {
    "S2-55 최고가-2N + 시장필터(KODEX200>MA200)": TurtleConfig(entry_days=55),
    "S1-20 최고가-2N + 시장필터": TurtleConfig(entry_days=20),
}


def load_inputs(cache_path=None):
    if cache_path and os.path.exists(cache_path):
        return pd.read_pickle(cache_path)
    from sqlalchemy import text
    from config.database import SessionLocal

    session = SessionLocal()
    try:
        bars = pd.read_sql(text("select ticker, trade_date, open, high, low, close, volume from stock_price_history"),
                           session.bind)
        latest = session.execute(text("select max(timestamp) from stock_sector_mapping")).scalar()
        mapping = pd.read_sql(text("select ticker, name, sector from stock_sector_mapping where timestamp = :ts"),
                              session.bind, params={"ts": latest})
    finally:
        session.close()
    data = {"bars": bars, "sectors": dict(zip(mapping.ticker, mapping.sector)), "names": dict(zip(mapping.ticker, mapping.name))}
    if cache_path:
        pd.to_pickle(data, cache_path)
    return data


def fetch_market_filter(since="20220101"):
    """KODEX 200 일봉 -> 날짜별 '전일 종가 > 전일 200일 이동평균' 여부."""
    import time
    from data.kis_client import KISClient

    with contextlib.redirect_stdout(io.StringIO()):
        client = KISClient()
        rows, end = {}, datetime.now().strftime("%Y%m%d")
        while end >= since:
            start = max(since, (datetime.strptime(end, "%Y%m%d") - timedelta(days=140)).strftime("%Y%m%d"))
            for _ in range(3):   # 구간 하나가 비면 그 이전 전체가 빠지므로 재시도
                chart = client.get_stock_daily_chart("069500", start_date=start, end_date=end)
                time.sleep(0.5)
                if chart and chart.get("dates"):
                    break
            if not chart or not chart.get("dates"):
                break
            rows.update(zip(chart["dates"], chart["closes"]))
            end = (datetime.strptime(min(chart["dates"]), "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
    if not rows:   # 토큰 1분당 1회 제한 등으로 비면 "전 기간 매수 금지"로 오인된다 - 멈춘다
        raise SystemExit("KODEX 200 일봉을 받지 못했습니다(토큰 발급 제한일 수 있음) - 1분 뒤 다시 실행")
    close = pd.Series(rows).sort_index()
    return (close > close.rolling(200).mean()).shift(1).fillna(False).astype(bool)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="20230801")
    parser.add_argument("--cache")
    parser.add_argument("--fetch-market", action="store_true")
    parser.add_argument("--trades-dir")
    parser.add_argument("--entry-day-stop", choices=["realistic", "pessimistic"], default="realistic")
    args = parser.parse_args()

    data = load_inputs(args.cache)
    m = backtest.build_matrices(data["bars"])
    print(f"데이터: {m['close'].shape[1]}종목, {m['close'].index[0]}~{m['close'].index[-1]} ({len(m['close'])}거래일), "
          f"시작 {args.start}, 진입일 손절 가정 {args.entry_day_stop}, 자본 {CAPITAL:,.0f}원, 비용 매수 {backtest.COSTS['buy']:.3%} / 매도 {backtest.COSTS['sell']:.3%}")

    parser_entry_day = args.entry_day_stop
    variants = [(name, replace(cfg, entry_day_stop=parser_entry_day), None) for name, cfg in VARIANTS.items()]
    if args.fetch_market:
        market_cache = os.path.splitext(args.cache)[0] + "_market.pkl" if args.cache else None
        if market_cache and os.path.exists(market_cache):
            market_ok = pd.read_pickle(market_cache)
        else:
            market_ok = fetch_market_filter()
            if market_cache:
                pd.to_pickle(market_ok, market_cache)
        print(f"시장필터: {market_ok.index[0]}~{market_ok.index[-1]} {len(market_ok)}일, 매수 허용 {market_ok.mean():.0%}")
        variants += [(name, replace(cfg, entry_day_stop=parser_entry_day), market_ok) for name, cfg in MARKET_VARIANTS.items()]

    summary_rows = []
    for name, cfg, market_ok in variants:
        res = backtest.run_backtest(m, cfg, CAPITAL, args.start, sectors=data["sectors"], names=data["names"],
                                    market_ok=market_ok)
        s = backtest.summarize(res, CAPITAL)
        summary_rows.append({"variant": name, **s})
        print(f"\n=== {name} ===")
        print(backtest.yearly(res, CAPITAL).to_string(index=False, float_format=lambda v: f"{v:.2f}"))
        if not res["trades"].empty:
            print("청산 사유:", res["trades"]["reason"].value_counts().to_dict())
        if args.trades_dir:
            os.makedirs(args.trades_dir, exist_ok=True)
            safe = "".join(ch if ch.isalnum() else "_" for ch in name)
            res["trades"].to_csv(os.path.join(args.trades_dir, f"{safe}.csv"), index=False)
            res["equity"].to_csv(os.path.join(args.trades_dir, f"{safe}_equity.csv"))

    cols = ["variant", "trades", "win_rate_pct", "profit_factor", "avg_r", "avg_win_r", "avg_loss_r", "best_r",
            "total_return_pct", "cagr_pct", "mdd_pct", "max_consecutive_losses", "avg_hold_days", "exposure_pct"]
    print("\n=== 요약 ===")
    print(pd.DataFrame(summary_rows).reindex(columns=cols).to_string(index=False, float_format=lambda v: f"{v:.2f}"))


if __name__ == "__main__":
    main()
