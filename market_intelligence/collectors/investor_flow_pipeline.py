"""
종목별 투자자 순매수(stock_investor_flow) 저장 파이프라인 (2026-12-18 신규)

================================================================================
【변경 이력】
================================================================================
【2026-12-18】최초 생성
- 배경: 밤 분석이 종목마다 kis_client.get_investor_trend()(FHKST01010900)를 호출해
  수급 점수만 계산하고 원본을 버리고 있었다. 수급이 실제로 수익을 예측하는지 나중에
  검증하려면 이력이 있어야 하는데, 이 API는 최근 영업일분만 돌려주므로 지금부터
  쌓지 않으면 영영 없다. 사용자 승인(12/18) - API 호출은 늘리지 않고 이미 받은 응답만 저장.
- 저장 규칙(price_history_pipeline.update_existing과 같은 방식): (ticker, trade_date)로
  유일. 없으면 insert, 있으면 값이 다를 때만 덮어쓴다(매일 밤 최근 구간을 다시 받으므로
  나중 값이 확정치). 새 값이 None이면 기존 값을 지우지 않는다.
- 실응답 확인(12/18, 005930): 조회 1회에 최근 30영업일, *_net_value 단위는 백만원.
- 순수 변환(investor_trend_to_rows)과 DB 저장(save_investor_flow)만 둔다 - API 호출 없음.
================================================================================
"""
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

VALUE_FIELDS = (
    "foreign_net_qty", "institution_net_qty", "individual_net_qty",
    "foreign_net_value", "institution_net_value", "individual_net_value",
    # 【2026-12-18】일별 API(get_investor_trade_daily) 전용 - 밤 분석 응답엔 없어 None으로 둔다
    "financial_inv_net_value", "investment_trust_net_value", "pension_fund_net_value",
    "private_fund_net_value", "insurance_net_value", "bank_net_value", "other_corp_net_value",
)


def investor_trend_to_rows(symbol: str, market: Optional[str], trend: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """get_investor_trend() 응답(열 단위 리스트) -> 저장용 행 리스트. 값이 전부 비어 있는 날은 뺀다
    (장중 조회 시 당일 행이 빈 값으로 오는 경우)."""
    if not trend or not trend.get("dates"):
        return []
    rows = []
    for i, day in enumerate(trend["dates"]):
        values = {f: (trend.get(f) or [None] * len(trend["dates"]))[i] for f in VALUE_FIELDS}
        if all(v is None for v in values.values()):
            continue
        rows.append({"ticker": symbol, "market": market, "trade_date": day, **values})
    return rows


def save_investor_flow(session, rows: List[Dict[str, Any]]) -> Dict[str, int]:
    """rows를 stock_investor_flow에 저장(insert / 값이 다르면 update). 커밋까지 한다."""
    from db.models import StockInvestorFlow

    if not rows:
        return {"rows_fetched": 0, "rows_saved": 0, "rows_updated": 0}

    tickers = sorted({r["ticker"] for r in rows})
    min_date = min(r["trade_date"] for r in rows)
    existing: Dict[tuple, Any] = {}
    for start in range(0, len(tickers), 500):   # IN 절이 너무 길어지지 않게 나눠 조회
        chunk = tickers[start:start + 500]
        for rec in (session.query(StockInvestorFlow.id, StockInvestorFlow.ticker, StockInvestorFlow.trade_date,
                                  *[getattr(StockInvestorFlow, f) for f in VALUE_FIELDS])
                    .filter(StockInvestorFlow.ticker.in_(chunk), StockInvestorFlow.trade_date >= min_date)):
            existing[(rec[1], rec[2])] = (rec[0], rec[3:])

    saved, updates, seen = 0, [], set()
    for r in rows:
        key = (r["ticker"], r["trade_date"])
        if key in seen:
            continue
        seen.add(key)
        if key in existing:
            row_id, old = existing[key]
            changed = {f: r[f] for f, o in zip(VALUE_FIELDS, old) if r.get(f) is not None and r[f] != o}
            if changed:
                updates.append({"id": row_id, **changed})
            continue
        session.add(StockInvestorFlow(**{k: r.get(k) for k in ("ticker", "market", "trade_date", *VALUE_FIELDS)}))
        saved += 1

    if updates:
        session.bulk_update_mappings(StockInvestorFlow, updates)
    session.commit()
    logger.info(f"✅ 투자자 순매수 저장: {len(tickers)}종목, {len(rows)}행 중 신규 {saved}행, 갱신 {len(updates)}행")
    return {"rows_fetched": len(rows), "rows_saved": saved, "rows_updated": len(updates)}
