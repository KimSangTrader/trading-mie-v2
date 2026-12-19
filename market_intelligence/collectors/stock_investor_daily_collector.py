"""
종목별 투자자 순매수 일일 수집기 (2026-12-19 신규) - stock_investor_flow를 매일 이어서 채운다.

================================================================================
【변경 이력】
================================================================================
【2026-12-19】최초 생성
- 배경: 사용자 지시(12/19) - 기존 매입대상 조회 방식(테마/섹터/시장수급)을 폐기하고 서비스를
  모두 중지하되, "투자자별 매입 데이터 수집은 그대로 진행". 지금까지 종목별 수급은 밤 분석
  (main.py serve)이 부수적으로 저장했는데 밤 분석이 멈췄으므로 독립 수집기로 분리한다.
  새 매입대상 방식(외국인 매입 종목 기준)의 핵심 입력이다.
- 데이터: kis_client.get_investor_trade_daily(FHPTJ04160001) - 기준일부터 과거 30거래일,
  기관 세부(연기금/투신/사모 등) 포함. 3년 백필(scripts/backfill_investor_flow.py)과 같은 API라
  컬럼이 빠짐없이 채워진다(밤 분석의 FHKST01010900은 기관 세부가 없었다).
- 매일(타이머, 평일 20:40 KST - 애프터마켓 종료 후, 20:30 시장 수급 수집 뒤) 전 종목 1회씩.
  최근 30거래일을 다시 받아 바뀐 값은 덮어쓰므로, 며칠 빠져도 30거래일 안이면 다음 실행이 메운다.
- 대상: stock_price_history에 있는 종목(12/19 일봉 수집 중지로 이후 신규 상장은 빠진다).
- 장중(08:30~16:00 KST)에는 실행하지 않는다. 시세 조회 전용이며 주문/잔고 API는 호출하지 않는다.
- 실패 시(토큰 실패, 연속 조회 실패, 예외) 텔레그램으로 알린다. 성공은 로그만 남긴다.
================================================================================
"""
import argparse
import contextlib
import io
import logging
import time
from datetime import datetime
from typing import Dict, List, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
RATE_LIMIT_SEC = 0.12
SAVE_EVERY = 200              # 종목 이만큼마다 저장/커밋(트랜잭션 크기 제한)
MAX_CONSECUTIVE_FAIL = 20     # 연속 조회 실패 - API 이상으로 보고 중단


def collect(client, session, universe: List[Tuple[str, str]], base_date: str,
            rate_limit_sec: float = RATE_LIMIT_SEC) -> Dict[str, int]:
    """종목마다 base_date 기준 30거래일을 받아 저장. 연속 실패가 한도를 넘으면 RuntimeError."""
    from market_intelligence.collectors.investor_flow_pipeline import investor_trend_to_rows, save_investor_flow

    stats = {"tickers": 0, "failed": 0, "rows_saved": 0, "rows_updated": 0}
    pending: List[dict] = []
    consecutive_fail = 0

    def flush():
        if pending:
            result = save_investor_flow(session, pending)
            stats["rows_saved"] += result["rows_saved"]
            stats["rows_updated"] += result["rows_updated"]
            pending.clear()

    for i, (ticker, market) in enumerate(universe, 1):
        with contextlib.redirect_stdout(io.StringIO()):   # kis_client의 호출별 print 억제
            trend = client.get_investor_trade_daily(ticker, base_date)
        time.sleep(rate_limit_sec)
        stats["tickers"] += 1
        if trend is None:
            stats["failed"] += 1
            consecutive_fail += 1
            if consecutive_fail >= MAX_CONSECUTIVE_FAIL:
                flush()
                raise RuntimeError(f"{consecutive_fail}종목 연속 조회 실패({i}/{len(universe)}종목에서 중단)")
            continue
        consecutive_fail = 0
        pending.extend(investor_trend_to_rows(ticker, market, trend))
        if i % SAVE_EVERY == 0:
            flush()
            logger.info(f"  {i}/{len(universe)}종목 - 신규 {stats['rows_saved']:,}행, 갱신 {stats['rows_updated']:,}행")
    flush()
    return stats


def load_universe(session) -> List[Tuple[str, str]]:
    from sqlalchemy import func
    from db.models import StockPriceHistory

    return [(t, m) for t, m in session.query(StockPriceHistory.ticker, func.max(StockPriceHistory.market))
            .group_by(StockPriceHistory.ticker).order_by(StockPriceHistory.ticker).all()]


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")
    parser = argparse.ArgumentParser(description="종목별 투자자 순매수 일일 수집(최근 30거래일)")
    parser.add_argument("--limit", type=int, help="앞에서 N종목만(시험용)")
    parser.add_argument("--allow-market-hours", action="store_true", help="장중 실행 금지를 무시(테스트용)")
    args = parser.parse_args()

    now = datetime.now(KST)
    if not args.allow_market_hours and now.weekday() < 5 and 8 * 60 + 30 <= now.hour * 60 + now.minute < 16 * 60:
        logger.warning("⏭️  장중(08:30~16:00 KST)에는 실행하지 않습니다 - 실전 앱키 공유")
        return

    from config.database import SessionLocal   # .env 로드(텔레그램 설정 포함)
    from data.kis_client import KISClient
    from market_intelligence.utils.notifier import TelegramNotifier

    notifier = TelegramNotifier()
    started = time.monotonic()
    session = SessionLocal()
    try:
        with contextlib.redirect_stdout(io.StringIO()):   # 토큰/계좌 안내 출력 억제(비밀값 노출 방지)
            client = KISClient(environment="production")
            token_ok = client.ensure_valid_token()
        if not token_ok:
            raise RuntimeError("KIS 토큰 발급 실패(1분당 1회 제한일 수 있음)")
        universe = load_universe(session)
        if args.limit:
            universe = universe[: args.limit]
        logger.info(f"▶ 종목별 수급 수집 시작: {len(universe)}종목, 기준일 {now:%Y%m%d}")
        stats = collect(client, session, universe, now.strftime("%Y%m%d"))
        logger.info(f"✅ 종목별 수급 수집 완료: {stats}, {(time.monotonic() - started) / 60:.1f}분")
    except Exception as e:
        logger.exception("❌ 종목별 수급 수집 실패")
        notifier.send(f"[MIE] ❌ 종목별 수급 일일 수집 실패: {type(e).__name__}: {str(e)[:200]}\n"
                      f"로그: /var/log/mie-v2/stock_investor_daily.log")
        raise
    finally:
        session.close()


if __name__ == "__main__":
    main()
