"""
종목별 투자자 순매수 장기 백필 (2026-12-18 신규) - stock_investor_flow를 일봉과 같은 범위로 채운다.

================================================================================
【변경 이력】
================================================================================
【2026-12-18】최초 생성
- 배경: 사용자 지시 - "3년치 일봉 데이터 개수와 동일하게 종목 단위 투자자 매매현황 필요".
  밤 분석의 get_investor_trend()는 최근 30일뿐이라, 기준일을 줄 수 있는 종목별 투자자매매동향
  (일별, FHPTJ04160001 - kis_client.get_investor_trade_daily)으로 과거 방향으로 30거래일씩 받는다.
- 대상: stock_price_history에 있는 종목 전부, 종목별 기간 = max(--since, 그 종목 첫 일봉일) ~ 오늘.
- 재개 가능: 종목별로 "기관 세부(연기금) 값이 채워진 가장 오래된 날" 하루 전부터 이어서 받는다
  (밤 분석이 넣은 최근 30일 행은 기관 세부가 비어 있으므로 백필이 다시 받아 채운다).
  저장은 investor_flow_pipeline.save_investor_flow(insert / 값이 다르면 update).
- 【주의】실전 계좌와 같은 앱키 - 평일 08:20~23:50 KST(장중 루프, 20:30 시장 수집, 22:00 밤 분석)
  에는 시작하지 않고, 실행 중 그 시간대에 들어가면 스스로 멈춘다(다시 실행하면 이어서 받음).
  주말은 종일 허용. 시세 조회 전용이며 주문/잔고 API는 호출하지 않는다.
- 생존 편향은 일봉과 같다(현재 종목만).
- 종료 시(완료/중단/오류 모두) 텔레그램으로 결과를 보낸다 - 완료면 일봉과의 건수 대조 포함(사용자 요청).

사용법:
    venv/bin/python scripts/backfill_investor_flow.py [--since 20230502] [--limit N] [--ignore-window]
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
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

logger = logging.getLogger("backfill_investor_flow")

KST = ZoneInfo("Asia/Seoul")
RATE_LIMIT_SEC = 0.12
MAX_CONSECUTIVE_FAIL = 20
BLOCK_START, BLOCK_END = (8, 20), (23, 50)   # 평일 금지 구간(KST)


def in_blocked_window(now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    hm = (now.hour, now.minute)
    return BLOCK_START <= hm < BLOCK_END


def _shift(yyyymmdd: str, days: int) -> str:
    return (datetime.strptime(yyyymmdd, "%Y%m%d") + timedelta(days=days)).strftime("%Y%m%d")


def backfill_ticker(client, ticker, market, end, since, rate_limit_sec=RATE_LIMIT_SEC):
    """end부터 since까지 과거 방향으로 30거래일씩. (행 리스트, 호출 수, 실패 여부)."""
    from market_intelligence.collectors.investor_flow_pipeline import investor_trend_to_rows

    rows, calls = [], 0
    while end >= since:
        with contextlib.redirect_stdout(io.StringIO()):
            trend = client.get_investor_trade_daily(ticker, end)
        calls += 1
        time.sleep(rate_limit_sec)
        if trend is None:
            return rows, calls, True
        picked = [r for r in investor_trend_to_rows(ticker, market, trend) if since <= r["trade_date"] <= end]
        if not picked:
            break   # 상장 전 구간 - 더 과거는 없다
        rows.extend(picked)
        end = _shift(min(r["trade_date"] for r in picked), -1)
    return rows, calls, False


def parity_report(session, since: str) -> str:
    """일봉(since 이후)과 수급의 건수 대조 요약."""
    from sqlalchemy import text
    price, flow, matched, tickers = session.execute(text("""
        with p as (select ticker, count(*) n from stock_price_history where trade_date >= :s group by ticker),
             f as (select ticker, count(*) n from stock_investor_flow where trade_date >= :s group by ticker)
        select (select sum(n) from p), (select sum(n) from f),
               (select count(*) from p join f using (ticker) where f.n >= p.n), (select count(*) from p)
    """), {"s": since}).one()
    return (f"일봉 {int(price or 0):,}행 / 수급 {int(flow or 0):,}행, "
            f"일봉 거래일 수 이상 채워진 종목 {matched:,}/{tickers:,}")


def main():
    import config.database  # noqa: F401  .env 로드 - 초반 오류 알림도 텔레그램 설정을 읽도록 먼저
    from market_intelligence.utils.notifier import TelegramNotifier

    started = time.monotonic()
    notifier = None
    try:
        status, summary, notifier, session_factory, since = run()
    except Exception as e:   # 예상 못 한 오류도 알린다
        logger.exception("❌ 백필 오류")
        notifier = notifier or TelegramNotifier()
        notifier.send(f"[MIE] ❌ 종목별 수급 3년 백필 오류로 중단: {type(e).__name__}: {str(e)[:200]}\n"
                      f"다시 실행하면 이어서 받습니다. 로그: /var/log/mie-v2/backfill_investor_flow.log")
        raise
    if status == "skip":
        return
    elapsed = (time.monotonic() - started) / 3600
    session = session_factory()
    try:
        parity = parity_report(session, since)
    except Exception as e:
        parity = f"대조 실패({type(e).__name__})"
    finally:
        session.close()
    head = "✅ 종목별 수급 3년 백필 완료" if status == "done" else "⚠️ 종목별 수급 3년 백필 중단(재실행하면 이어서 받음)"
    notifier.send(f"[MIE] {head}\n{summary}\n{parity}\n소요 {elapsed:.1f}시간")


def run():
    """(status, 요약, notifier, SessionLocal, since). status: done | stopped | skip."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")
    parser = argparse.ArgumentParser(description="종목별 투자자 순매수 장기 백필(재개 가능)")
    parser.add_argument("--since", default="20230502", help="이 날짜(YYYYMMDD)까지 거슬러 받는다(일봉 시작일)")
    parser.add_argument("--limit", type=int, help="앞에서 N종목만(시험용)")
    parser.add_argument("--ignore-window", action="store_true", help="평일 금지 시간대 무시(시험용)")
    args = parser.parse_args()

    if not args.ignore_window and in_blocked_window(datetime.now(KST)):
        logger.warning("⏭️  평일 08:20~23:50 KST에는 실행하지 않습니다(실전 앱키 공유) - 시간대 밖에서 다시 실행")
        return "skip", "", None, None, args.since

    from sqlalchemy import func
    from config.database import SessionLocal   # .env 로드(텔레그램 설정 포함)
    from data.kis_client import KISClient
    from db.models import StockInvestorFlow, StockPriceHistory
    from market_intelligence.collectors.investor_flow_pipeline import save_investor_flow
    from market_intelligence.utils.notifier import TelegramNotifier

    notifier = TelegramNotifier()
    status, summary = "done", ""

    session = SessionLocal()
    with contextlib.redirect_stdout(io.StringIO()):
        client = KISClient(environment="production")
    try:
        universe = session.query(StockPriceHistory.ticker, func.max(StockPriceHistory.market),
                                 func.min(StockPriceHistory.trade_date)).group_by(StockPriceHistory.ticker).order_by(
                                     StockPriceHistory.ticker).all()
        if args.limit:
            universe = universe[: args.limit]
        done_until = dict(
            session.query(StockInvestorFlow.ticker, func.min(StockInvestorFlow.trade_date))
            .filter(StockInvestorFlow.pension_fund_net_value.isnot(None)).group_by(StockInvestorFlow.ticker).all()
        )
        with contextlib.redirect_stdout(io.StringIO()):
            token_ok = client.ensure_valid_token()
        if not token_ok:
            logger.error("❌ KIS 토큰 발급 실패(1분당 1회 제한일 수 있음) - 1분 뒤 다시 실행")
            return "stopped", "KIS 토큰 발급 실패(1분당 1회 제한일 수 있음)", notifier, SessionLocal, args.since
        today = datetime.now(KST).strftime("%Y%m%d")
        logger.info(f"▶ 백필 시작: {len(universe)}종목, since {args.since}")
        total_rows = total_calls = processed = skipped = consecutive_fail = failed_tickers = 0
        started = time.monotonic()
        for i, (ticker, market, first_price_date) in enumerate(universe, 1):
            if not args.ignore_window and in_blocked_window(datetime.now(KST)):
                logger.warning(f"⏸️  금지 시간대 진입 - {i - 1}종목에서 멈춤(다시 실행하면 이어서 받음)")
                status = "stopped"
                summary = f"평일 금지 시간대 진입으로 {i - 1}/{len(universe)}종목에서 멈춤. "
                break
            since = max(args.since, first_price_date)
            oldest_done = done_until.get(ticker)
            if oldest_done and oldest_done <= since:
                skipped += 1
                continue
            end = _shift(oldest_done, -1) if oldest_done else today
            rows, calls, failed = backfill_ticker(client, ticker, market, end, since)
            total_calls += calls
            failed_tickers += int(failed)
            if rows:
                total_rows += save_investor_flow(session, rows)["rows_saved"]
            consecutive_fail = consecutive_fail + 1 if failed and not rows else 0
            if consecutive_fail >= MAX_CONSECUTIVE_FAIL:
                logger.error(f"❌ {consecutive_fail}종목 연속 조회 실패 - API 이상으로 보고 중단(재실행하면 이어서 받음)")
                return ("stopped", f"{consecutive_fail}종목 연속 조회 실패로 {i}/{len(universe)}종목에서 중단. "
                        f"신규 {total_rows:,}행, 호출 {total_calls:,}회", notifier, SessionLocal, args.since)
            processed += 1
            if i % 50 == 0 or i == len(universe):
                elapsed = time.monotonic() - started
                logger.info(f"  {i}/{len(universe)}종목 - 신규 {total_rows:,}행, 호출 {total_calls:,}회, {elapsed/60:.1f}분")
        logger.info(f"✅ 백필 종료: 처리 {processed}종목, 이미 완료 {skipped}종목, 신규 {total_rows:,}행, 호출 {total_calls:,}회")
        summary += (f"처리 {processed:,}종목(이미 완료 {skipped:,}), 신규 {total_rows:,}행, 호출 {total_calls:,}회, "
                    f"조회 실패로 덜 채운 종목 {failed_tickers:,}(재실행하면 이어서 받음)")
        return status, summary, notifier, SessionLocal, args.since
    finally:
        session.close()


if __name__ == "__main__":
    main()
