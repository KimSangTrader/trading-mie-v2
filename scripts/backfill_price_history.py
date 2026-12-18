"""
과거 일봉 장기 백필 (2026-10-31 신규) - 터틀 신고가 돌파(2번 분석기법) 백테스트용.

================================================================================
【변경 이력】
================================================================================
【2026-10-31】최초 생성
- 배경: stock_price_history는 2026-05-19부터 111거래일뿐이라 55일 돌파 + 추세 청산을
  검증할 수 없다(실제 시험 구간 ~2.5개월, 상승장 1개 국면). 전 종목을 --since(기본
  2023-05-01)까지 거슬러 받는다.
- KIS 일봉(FHKST03010100)은 응답이 최대 100건이라 종목마다 140일(달력) 구간으로 나눠
  과거 방향으로 반복 호출한다. 구간 응답이 비면(상장 전) 그 종목은 멈춘다.
- 재개 가능: 종목별 DB 최소 거래일 하루 전부터 이어서 받는다. 저장은 insert-only
  (update_existing=False) - 이미 있는 행(10/30 공식 종가로 보정됨)은 건드리지 않는다.
- 수정주가(FID_ORG_ADJ_PRC=0) - 백테스트에는 분할/병합이 반영된 값이 맞다.
- 【주의】실전 계좌와 같은 앱키를 쓰므로 장중에는 돌리지 않는다(초당 호출 제한 공유).
  시세 조회 전용이며 주문/잔고 API는 호출하지 않는다.
- 생존 편향: 대상은 현재 stock_valuation 종목뿐이라 상장폐지 종목은 빠진다.

사용법:
    venv/bin/python scripts/backfill_price_history.py [--since 20230501] [--limit N]
================================================================================
"""
import argparse
import contextlib
import io
import logging
import os
import sys
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

logger = logging.getLogger("backfill_price_history")

WINDOW_DAYS = 140        # 달력 140일 ~= 95거래일 < 응답 최대 100건
RATE_LIMIT_SEC = 0.12
MAX_CONSECUTIVE_EMPTY = 20  # 신규 상장 종목이 이만큼 연달아 나올 수는 없다


def _shift(yyyymmdd: str, days: int) -> str:
    return (datetime.strptime(yyyymmdd, "%Y%m%d") + timedelta(days=days)).strftime("%Y%m%d")


def backfill_ticker(client, ticker, market, oldest_in_db, since, rate_limit_sec=RATE_LIMIT_SEC):
    """oldest_in_db 전날부터 since까지 과거 방향으로 받아 행 리스트를 돌려준다."""
    from data.price_history_collector import chart_to_price_rows

    rows, calls = [], 0
    end = _shift(oldest_in_db, -1) if oldest_in_db else datetime.now().strftime("%Y%m%d")
    while end >= since:
        start = max(since, _shift(end, -WINDOW_DAYS))
        with contextlib.redirect_stdout(io.StringIO()):  # kis_client의 호출별 print 억제
            chart = client.get_stock_daily_chart(ticker, start_date=start, end_date=end)
        calls += 1
        time.sleep(rate_limit_sec)
        picked = [r for r in chart_to_price_rows(ticker, market, chart) if start <= r["date"] <= end] if chart else []
        if not picked:
            break  # 상장 전 구간(또는 조회 실패) - 더 과거는 없다고 본다
        rows.extend(picked)
        end = _shift(min(r["date"] for r in picked), -1)
    return rows, calls


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")
    parser = argparse.ArgumentParser(description="과거 일봉 장기 백필(insert-only, 재개 가능)")
    parser.add_argument("--since", default="20230501", help="이 날짜(YYYYMMDD)까지 거슬러 받는다")
    parser.add_argument("--limit", type=int, help="앞에서 N종목만(시험용)")
    args = parser.parse_args()

    from sqlalchemy import func
    from config.database import SessionLocal
    from data.kis_client import KISClient
    from db.models import StockPriceHistory
    from market_intelligence.collectors.daily_close_collector import load_universe
    from market_intelligence.collectors.price_history_pipeline import run_full_price_history_pipeline

    session = SessionLocal()
    with contextlib.redirect_stdout(io.StringIO()):
        client = KISClient()
    try:
        universe = load_universe(session)[: args.limit] if args.limit else load_universe(session)
        oldest = dict(
            session.query(StockPriceHistory.ticker, func.min(StockPriceHistory.trade_date))
            .group_by(StockPriceHistory.ticker).all()
        )
        # 토큰 발급은 1분당 1회 제한(EGW00133) - 실패한 채로 돌면 종목마다 빈 응답이라 "상장 전"으로
        # 오인하고 넘어간다(10/31 첫 실행에서 150종목). 시작 전에 확인하고, 연속 빈 종목이 많으면 멈춘다.
        with contextlib.redirect_stdout(io.StringIO()):
            token_ok = client.ensure_valid_token()
        if not token_ok:
            logger.error("❌ KIS 토큰 발급 실패(1분당 1회 제한일 수 있음) - 1분 뒤 다시 실행")
            return
        logger.info(f"▶ 백필 시작: {len(universe)}종목, since {args.since}")
        total_rows = total_calls = done = consecutive_empty = 0
        started = time.monotonic()
        for i, (ticker, market) in enumerate(universe, 1):
            if oldest.get(ticker) and oldest[ticker] <= args.since:
                continue
            rows, calls = backfill_ticker(client, ticker, market, oldest.get(ticker), args.since)
            total_calls += calls
            consecutive_empty = 0 if rows else consecutive_empty + 1
            if consecutive_empty >= MAX_CONSECUTIVE_EMPTY:
                logger.error(f"❌ {consecutive_empty}종목 연속 빈 응답 - API 이상으로 보고 중단(재실행하면 이어서 받음)")
                return
            if rows:
                saved = run_full_price_history_pipeline(session, records=rows)
                total_rows += saved.get("rows_saved", 0)
            done += 1
            if i % 50 == 0 or i == len(universe):
                elapsed = time.monotonic() - started
                logger.info(f"  {i}/{len(universe)}종목 - 신규 {total_rows:,}행, 호출 {total_calls:,}회, {elapsed/60:.1f}분")
        logger.info(f"✅ 백필 완료: 처리 {done}종목, 신규 {total_rows:,}행, 호출 {total_calls:,}회")
    finally:
        session.close()


if __name__ == "__main__":
    main()
