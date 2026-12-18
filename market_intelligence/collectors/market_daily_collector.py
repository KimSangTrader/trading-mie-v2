"""
시장(KOSPI/KOSDAQ) 일별 지수 + 투자자/프로그램 순매수 수집기 (2026-12-18 신규)

================================================================================
【변경 이력】
================================================================================
【2026-12-18】최초 생성
- 배경: money_flow_data/market_data가 비어 있고 밤 분석의 시장 수급 입력은 main.py의 고정
  모의값이었다. 시장 수급/지수가 수익을 예측하는지 검증할 이력을 쌓기 위해 사용자가 지시.
- 데이터: KIS 시장별 투자자매매동향(일별, 지수 OHLC 포함, 1회 300영업일)과 프로그램매매
  종합현황(일별)을 날짜로 합쳐 market_investor_daily에 저장. 필드/단위는 12/18 실응답으로 확인
  (data/kis_client.py 변경이력 참고): 수량 천주, 금액 백만원.
- 매일(타이머, 평일 20:30 KST - 애프터마켓 종료 후, 22:00 밤 분석 전): 시장당 투자자 1회 +
  프로그램 1회(최근 PROGRAM_DAILY_DAYS일) = 총 4회 호출. 최근 구간을 다시 받아 바뀐 값은 덮어쓴다.
- --since YYYYMMDD: 그 날짜까지 과거로 채운다(투자자는 기준일을 옮겨 300일씩, 프로그램은 분기 단위).
- 장중(08:30~16:00 KST)에는 실행하지 않는다 - 실전 앱키를 장중 루프와 공유하므로 호출 한도 충돌 방지.
================================================================================
"""
import argparse
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
MARKETS = ("KOSPI", "KOSDAQ")
PROGRAM_DAILY_DAYS = 40          # 매일 프로그램매매를 다시 받는 기간(달력일)
PROGRAM_WINDOW_DAYS = 90         # 백필 시 한 번에 요청하는 구간(3년은 시간초과)
RATE_LIMIT_SEC = 0.5

INVESTOR_FIELDS = {
    "index_open": ("bstp_nmix_oprc", float),
    "index_high": ("bstp_nmix_hgpr", float),
    "index_low": ("bstp_nmix_lwpr", float),
    "index_close": ("bstp_nmix_prpr", float),
    "index_change_pct": ("bstp_nmix_prdy_ctrt", float),
    "foreign_net_qty": ("frgn_ntby_qty", int),
    "foreign_net_value": ("frgn_ntby_tr_pbmn", int),
    "individual_net_qty": ("prsn_ntby_qty", int),
    "individual_net_value": ("prsn_ntby_tr_pbmn", int),
    "institution_net_qty": ("orgn_ntby_qty", int),
    "institution_net_value": ("orgn_ntby_tr_pbmn", int),
    "financial_inv_net_value": ("scrt_ntby_tr_pbmn", int),
    "investment_trust_net_value": ("ivtr_ntby_tr_pbmn", int),
    "pension_fund_net_value": ("fund_ntby_tr_pbmn", int),
    "insurance_net_value": ("insu_ntby_tr_pbmn", int),
    "bank_net_value": ("bank_ntby_tr_pbmn", int),
    "private_fund_net_value": ("pe_fund_ntby_tr_pbmn", int),
    "other_corp_net_value": ("etc_corp_ntby_tr_pbmn", int),
}
PROGRAM_FIELDS = {
    "program_net_qty": ("whol_smtn_ntby_qty", int),
    "program_net_value": ("whol_smtn_ntby_tr_pbmn", int),
    "program_arbitrage_net_value": ("arbt_smtn_ntby_tr_pbmn", int),
    "program_non_arbitrage_net_value": ("nabt_smtn_ntby_tr_pbmn", int),
}
VALUE_COLUMNS = tuple(INVESTOR_FIELDS) + tuple(PROGRAM_FIELDS)


def _convert(raw: Any, cast) -> Optional[Any]:
    if raw in (None, ""):
        return None
    try:
        return cast(float(raw)) if cast is int else cast(raw)
    except (TypeError, ValueError):
        return None


def parse_rows(rows: Optional[List[Dict[str, Any]]], fields: Dict[str, tuple]) -> Dict[str, Dict[str, Any]]:
    """KIS 원본 행 -> {trade_date: {컬럼: 값}}. 날짜 없는 행은 버린다."""
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows or []:
        day = r.get("stck_bsop_date")
        if day:
            out[day] = {col: _convert(r.get(key), cast) for col, (key, cast) in fields.items()}
    return out


def merge_market_rows(market: str, investor: Dict[str, Dict], program: Dict[str, Dict]) -> List[Dict[str, Any]]:
    """같은 날짜의 투자자/프로그램 값을 한 행으로. 한쪽만 있는 날도 저장(없는 쪽은 None)."""
    rows = []
    for day in sorted(set(investor) | set(program)):
        row = {"market": market, "trade_date": day}
        row.update({c: None for c in VALUE_COLUMNS})
        row.update(investor.get(day, {}))
        row.update(program.get(day, {}))
        rows.append(row)
    return rows


def save_market_rows(session, rows: List[Dict[str, Any]]) -> Dict[str, int]:
    """market_investor_daily에 insert / 값이 다르면 update(새 값 None은 기존 값 유지). 커밋까지 한다."""
    from db.models import MarketInvestorDaily

    if not rows:
        return {"rows_fetched": 0, "rows_saved": 0, "rows_updated": 0}
    min_date = min(r["trade_date"] for r in rows)
    existing = {
        (rec.market, rec.trade_date): rec
        for rec in session.query(MarketInvestorDaily).filter(MarketInvestorDaily.trade_date >= min_date)
    }
    saved = updated = 0
    for r in rows:
        rec = existing.get((r["market"], r["trade_date"]))
        if rec is None:
            session.add(MarketInvestorDaily(**r))
            saved += 1
            continue
        changed = False
        for col in VALUE_COLUMNS:
            new, old = r.get(col), getattr(rec, col)
            if new is not None and (old is None or abs(float(old) - float(new)) > 1e-6):
                setattr(rec, col, new)
                changed = True
        if changed:
            rec.collected_at = datetime.now(timezone.utc)
            updated += 1
    session.commit()
    return {"rows_fetched": len(rows), "rows_saved": saved, "rows_updated": updated}


def fetch_investor(client, market: str, until: str, since: Optional[str]) -> Dict[str, Dict]:
    """until부터 과거로 300영업일씩. since가 없으면 1회만."""
    out: Dict[str, Dict] = {}
    base = until
    while True:
        rows = client.get_market_investor_daily(market, base)
        time.sleep(RATE_LIMIT_SEC)
        if rows is None:
            raise RuntimeError(f"시장별 투자자 조회 실패({market} {base})")
        parsed = parse_rows(rows, INVESTOR_FIELDS)
        if not parsed:
            break
        out.update(parsed)
        oldest = min(parsed)
        if not since or oldest <= since:
            break
        base = (datetime.strptime(oldest, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
    return {d: v for d, v in out.items() if not since or d >= since}


def fetch_program(client, market: str, until: str, since: str) -> Dict[str, Dict]:
    """since~until을 PROGRAM_WINDOW_DAYS 구간으로 나눠 조회(최근 구간부터)."""
    out: Dict[str, Dict] = {}
    end = datetime.strptime(until, "%Y%m%d")
    start_limit = datetime.strptime(since, "%Y%m%d")
    while end >= start_limit:
        start = max(start_limit, end - timedelta(days=PROGRAM_WINDOW_DAYS - 1))
        rows = client.get_program_trade_daily(market, start.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
        time.sleep(RATE_LIMIT_SEC)
        if rows is None:
            raise RuntimeError(f"프로그램매매 조회 실패({market} {start:%Y%m%d}~{end:%Y%m%d})")
        out.update(parse_rows(rows, PROGRAM_FIELDS))
        end = start - timedelta(days=1)
    return out


def collect(client, session, until: str, since: Optional[str] = None) -> Dict[str, Dict[str, int]]:
    """시장별로 받아 저장. since가 없으면 일일 모드(투자자 1회=300영업일, 프로그램 최근 40일)."""
    program_since = since or (datetime.strptime(until, "%Y%m%d") - timedelta(days=PROGRAM_DAILY_DAYS)).strftime("%Y%m%d")
    results = {}
    for market in MARKETS:
        investor = fetch_investor(client, market, until, since)
        program = fetch_program(client, market, until, program_since)
        results[market] = save_market_rows(session, merge_market_rows(market, investor, program))
        logger.info(f"✅ {market}: {results[market]}")
    return results


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--since", help="과거 백필 시작일 YYYYMMDD(없으면 일일 모드)")
    parser.add_argument("--allow-market-hours", action="store_true", help="장중 실행 금지를 무시(테스트용)")
    args = parser.parse_args()

    now = datetime.now(KST)
    if not args.allow_market_hours and now.weekday() < 5 and 8 * 60 + 30 <= now.hour * 60 + now.minute < 16 * 60:
        logger.warning("⏭️  장중(08:30~16:00 KST)에는 실행하지 않습니다 - 실전 앱키를 장중 루프와 공유")
        return

    import contextlib
    import io
    from config.database import SessionLocal
    from data.kis_client import KISClient

    with contextlib.redirect_stdout(io.StringIO()):   # 토큰/계좌 안내 출력 억제(비밀값 노출 방지)
        client = KISClient(environment="production")
        if not client.ensure_valid_token():
            raise SystemExit("KIS 토큰 발급 실패(1분당 1회 제한일 수 있음) - 1분 뒤 다시 실행")
    session = SessionLocal()
    try:
        collect(client, session, now.strftime("%Y%m%d"), args.since)
    finally:
        session.close()


if __name__ == "__main__":
    main()
