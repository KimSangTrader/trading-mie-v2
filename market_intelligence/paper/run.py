"""
대형 저변동 후보군(C5) 모의 운용 실행 (2026-12-19 신규) - 주문/잔고 API 호출 없음, DB 읽기 전용.

================================================================================
【변경 이력】
================================================================================
【2026-12-19】최초 생성
- 사용자 지시(12/19): 새 매입대상 기준(C5) + 60일 보유 + -20% 고정 손절 + 종목당 위험 1%, 추가매입 없음.
  10거래일 모의 운용 후 결과를 보고 2027년 정규장 실매매 여부를 결정한다.
- 매일(타이머 평일 21:15 KST - 15:41 일봉, 20:40 종목별 수급, 20:50 일봉 보정 이후) 마지막 처리일 다음
  거래일부터 오늘까지 하루씩: 시가 체결(대기 매도/매수) -> 장중 손절 -> 종가 평가 -> 후보군으로 다음날 대기 매수.
  상세 규칙은 portfolio.py, 후보 조건은 screen.py.
- 상태: data/state/paper_c5/state.json(git 제외), 체결 trades.csv, 일별 daily.csv. 상장주식수: data/state/listed_shares.csv.
- 오늘 수급이 아직 없으면(20:40 수집 실패/지연) 처리하지 않고 텔레그램으로 알린다(다음 실행이 이어서 처리).
- PAPER_DAYS 거래일 처리 후 최종 요약을 보내고 종료(이후 실행은 아무것도 하지 않음).

사용법:
    python -m market_intelligence.paper.run --init 20261218   # 시작(그날 종가 후보로 첫 대기 매수)
    python -m market_intelligence.paper.run                   # 매일
================================================================================
"""
import argparse
import csv
import json
import logging
import os
from datetime import datetime, timedelta
from typing import Dict, List
from zoneinfo import ZoneInfo

import pandas as pd

from market_intelligence.paper.portfolio import HOLD_DAYS, PaperState, place_orders, step
from market_intelligence.paper.screen import compute_candidates

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
CAPITAL = 4_780_000
PAPER_DAYS = 10
BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data", "state")
STATE_DIR = os.path.join(BASE, "paper_c5")
SHARES_CSV = os.path.join(BASE, "listed_shares.csv")
FLOW_READY_MIN = 0.8        # 오늘 일봉 종목 중 수급이 있어야 하는 비율
TRADE_FIELDS = ["type", "date", "ticker", "name", "qty", "price", "amount", "stop", "reason", "entry", "entry_date",
                "days", "pnl", "ret"]     # 매수/매도 이벤트 키가 달라 열을 고정


def _path(name: str) -> str:
    return os.path.join(STATE_DIR, name)


def load_state() -> PaperState:
    with open(_path("state.json")) as f:
        return PaperState.from_dict(json.load(f))


def save_state(state: PaperState) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = _path("state.json.tmp")
    with open(tmp, "w") as f:
        json.dump(state.to_dict(), f, ensure_ascii=False, indent=1)
    os.replace(tmp, _path("state.json"))


def _append_csv(name: str, rows: List[dict], fields: List[str] = None) -> None:
    if not rows:
        return
    path = _path(name)
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields or list(rows[0]), extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def load_market(session, since: str, until: str):
    from sqlalchemy import text

    q = {"s": since, "u": until}
    prices = pd.read_sql(text("""select ticker, trade_date, open, high, low, close, volume from stock_price_history
                                 where trade_date between :s and :u"""), session.bind, params=q)
    flows = pd.read_sql(text("""select ticker, trade_date, foreign_net_value from stock_investor_flow
                                where trade_date between :s and :u"""), session.bind, params=q)
    names = dict(session.execute(text("select distinct on (ticker) ticker, name from stock_sector_mapping order by ticker")).all())
    kospi = dict(session.execute(text("""select trade_date, index_close from market_investor_daily
                                         where market='KOSPI' and trade_date between :s and :u"""), q).all())
    for c in ("open", "high", "low", "close", "volume"):
        prices[c] = prices[c].astype(float)
    return prices, flows, names, kospi


def load_shares() -> Dict[str, float]:
    df = pd.read_csv(SHARES_CSV, dtype={"ticker": str})
    return dict(zip(df.ticker, df.listed_shares.astype(float)))


def candidates_for(prices, flows, shares, names, day) -> List[tuple]:
    cand = compute_candidates(prices, flows, shares, day)
    return [(t, names.get(t, "")) for t in cand.index]


def report(state: PaperState, day: str, events: List[dict], n_cand: int, kospi: Dict[str, float], final: bool) -> str:
    eq = state.equity()
    k0, k1 = kospi.get(state.start_date), kospi.get(day)
    kospi_txt = f", KOSPI {(float(k1) / float(k0) - 1) * 100:+.1f}%" if k0 and k1 else ""
    head = "🏁 모의 운용 종료" if final else f"📒 모의 운용 {state.days_run}/{PAPER_DAYS}일차"
    lines = [f"[MIE 모의] {head} ({day})",
             f"총자산 {eq:,.0f}원 ({(eq / state.capital - 1) * 100:+.2f}%{kospi_txt}), 현금 {state.cash:,.0f}원, "
             f"보유 {len(state.positions)}종목"]
    buys = [e for e in events if e["type"] == "BUY"]
    sells = [e for e in events if e["type"] == "SELL"]
    if buys:
        lines.append(f"매수 {len(buys)}건: " + ", ".join(f"{e['name'] or e['ticker']} {e['qty']}주@{e['price']:,.0f}" for e in buys))
    for e in sells:
        lines.append(f"매도 {e['name'] or e['ticker']} {e['qty']}주@{e['price']:,.0f} {e['reason']} "
                     f"{e['ret'] * 100:+.1f}% ({e['pnl']:+,.0f}원)")
    if state.positions:
        rows = sorted(state.positions.values(), key=lambda p: (p.last_close or p.entry) / p.entry)
        lines.append("보유: " + ", ".join(f"{p.name or p.ticker} {((p.last_close or p.entry) / p.entry - 1) * 100:+.1f}%"
                                         for p in rows))
    if not final:
        lines.append(f"오늘 후보 {n_cand}종목 -> 다음 거래일 시가 대기 매수(현금 한도 내)")
    return "\n".join(lines)


def run(today: str, init: str = "") -> List[str]:
    from config.database import SessionLocal

    messages: List[str] = []
    shares = load_shares()
    session = SessionLocal()
    try:
        if init:
            since = (datetime.strptime(init, "%Y%m%d") - timedelta(days=200)).strftime("%Y%m%d")
            prices, flows, names, kospi = load_market(session, since, init)
            state = PaperState(capital=CAPITAL, cash=CAPITAL, start_date=init, last_run_date=init)
            cand = candidates_for(prices, flows, shares, names, init)
            place_orders(state, init, cand)
            save_state(state)
            return [f"[MIE 모의] ▶ 모의 운용 시작: 자금 {CAPITAL:,}원, {init} 종가 후보 {len(cand)}종목 -> "
                    f"다음 거래일 시가 대기 매수. 규칙: 종목당 위험 1%, 손절 -20% 고정, {HOLD_DAYS}일 보유, "
                    f"추가매입 없음, {PAPER_DAYS}거래일 운용"]

        state = load_state()
        if state.days_run >= PAPER_DAYS:
            logger.info("모의 운용 종료 상태 - 처리 없음")
            return []
        since = (datetime.strptime(state.last_run_date, "%Y%m%d") - timedelta(days=200)).strftime("%Y%m%d")
        prices, flows, names, kospi = load_market(session, since, today)
        days = sorted(d for d in prices.trade_date.unique() if state.last_run_date < d <= today)
        for day in days:
            bars_df = prices[prices.trade_date == day]
            flow_n = (flows.trade_date == day).sum()
            if flow_n < FLOW_READY_MIN * len(bars_df):
                messages.append(f"[MIE 모의] ⚠️ {day} 종목별 수급이 아직 없음({flow_n}/{len(bars_df)}) - "
                                f"처리 보류, 다음 실행에서 이어서 처리")
                break
            bars = {r.ticker: (r.open, r.low, r.close) for r in bars_df.itertuples() if r.open > 0}
            events = step(state, day, bars)
            final = state.days_run >= PAPER_DAYS
            cand = [] if final else candidates_for(prices, flows, shares, names, day)
            if final:
                state.pending_buys = []
            else:
                place_orders(state, day, cand)
            _append_csv("trades.csv", events, TRADE_FIELDS)
            _append_csv("daily.csv", [{"date": day, "equity": round(state.equity()), "cash": round(state.cash),
                                       "positions": len(state.positions), "candidates": len(cand),
                                       "kospi": kospi.get(day)}])
            save_state(state)
            messages.append(report(state, day, events, len(cand), kospi, final))
            if final:
                break
        return messages
    finally:
        session.close()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(message)s")
    parser = argparse.ArgumentParser(description="C5 후보군 모의 운용(주문 없음)")
    parser.add_argument("--init", help="시작 기준일 YYYYMMDD(그날 종가 후보로 첫 대기 매수, 기존 상태 덮어씀)")
    parser.add_argument("--no-telegram", action="store_true")
    args = parser.parse_args()

    import config.database  # noqa: F401  .env 로드(텔레그램 설정)
    from market_intelligence.utils.notifier import TelegramNotifier

    notifier = TelegramNotifier()
    try:
        messages = run(datetime.now(KST).strftime("%Y%m%d"), args.init or "")
    except Exception as e:
        logger.exception("❌ 모의 운용 실패")
        if not args.no_telegram:
            notifier.send(f"[MIE 모의] ❌ 모의 운용 처리 실패: {type(e).__name__}: {str(e)[:200]}")
        raise
    for m in messages:
        logger.info(m)
        if not args.no_telegram:
            notifier.send(m)


if __name__ == "__main__":
    main()
