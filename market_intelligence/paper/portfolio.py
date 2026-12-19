"""
모의 포트폴리오 상태와 하루 체결 처리 (2026-12-19 신규) - 순수 로직(DB/API 없음).

================================================================================
【변경 이력】
================================================================================
【2026-12-19】최초 생성
- 규칙(사용자 확정 12/19, 시뮬레이션 turtle_sim_v2 "-20% 고정, 추가매입 없음"과 동일):
  1) t일 저녁 후보군 -> 대기 매수(날짜 시드 무작위 순서). t+1 시가에 순서대로, 현금 한도 안에서 체결.
  2) 수량 = 주문 시점 총자산 x 1% / (시가 x 20%) -> 손절 시 총자산 1% 손실(1종목 약 5%).
  3) 손절 = 매수가 x 0.8 고정. 장중 저가가 닿으면 그 가격(시가가 이미 아래면 시가)에 전량 청산.
  4) 보유 60거래일 경과 -> 다음 거래일 시가에 전량 청산. 추가매입 없음.
  5) 비용 매수 0.015%, 매도 0.215%. 시가 체결 가정(슬리피지 없음).
- 시세가 없는 날(거래정지 등)은 그 종목의 체결/손절을 건너뛰고 다음 날 다시 본다.
================================================================================
"""
import random
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple

RISK = 0.01
STOP_PCT = 0.20
HOLD_DAYS = 60
BUY_COST, SELL_COST = 0.00015, 0.00215

Bar = Tuple[float, float, float]   # (open, low, close)


@dataclass
class Position:
    ticker: str
    name: str
    qty: int
    entry: float
    entry_date: str
    stop: float
    cost: float
    age: int = 0
    last_close: float = 0.0


@dataclass
class PaperState:
    capital: float
    cash: float
    start_date: str
    days_run: int = 0
    last_run_date: str = ""
    positions: Dict[str, Position] = field(default_factory=dict)
    pending_buys: List[dict] = field(default_factory=list)     # {ticker, name, equity_ref, order_date}
    pending_sells: List[str] = field(default_factory=list)

    def equity(self) -> float:
        return self.cash + sum(p.qty * (p.last_close or p.entry) for p in self.positions.values())

    def to_dict(self) -> dict:
        d = asdict(self)
        d["positions"] = {t: asdict(p) for t, p in self.positions.items()}
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "PaperState":
        d = dict(d)
        d["positions"] = {t: Position(**p) for t, p in d.get("positions", {}).items()}
        return cls(**d)


def _sell(state: PaperState, pos: Position, price: float, day: str, reason: str) -> dict:
    proceeds = pos.qty * price * (1 - SELL_COST)
    state.cash += proceeds
    del state.positions[pos.ticker]
    return {"type": "SELL", "date": day, "ticker": pos.ticker, "name": pos.name, "qty": pos.qty, "price": price,
            "reason": reason, "entry": pos.entry, "entry_date": pos.entry_date, "days": pos.age,
            "pnl": proceeds - pos.cost, "ret": proceeds / pos.cost - 1}


def step(state: PaperState, day: str, bars: Dict[str, Bar]) -> List[dict]:
    """day 하루 처리: 대기 매도(시가) -> 대기 매수(시가) -> 장중 손절 -> 종가 평가/보유일. 체결 이벤트 목록."""
    events: List[dict] = []
    for t in list(state.pending_sells):
        if t not in state.positions:
            state.pending_sells.remove(t)
        elif t in bars:
            events.append(_sell(state, state.positions[t], bars[t][0], day, f"{HOLD_DAYS}일 보유 만료"))
            state.pending_sells.remove(t)

    for order in state.pending_buys:
        t = order["ticker"]
        if t in state.positions or t not in bars:
            continue
        o = bars[t][0]
        qty = int(order["equity_ref"] * RISK / (o * STOP_PCT))
        cost = qty * o * (1 + BUY_COST)
        if qty <= 0 or cost > state.cash:
            continue
        state.cash -= cost
        state.positions[t] = Position(t, order.get("name", ""), qty, o, day, o * (1 - STOP_PCT), cost)
        events.append({"type": "BUY", "date": day, "ticker": t, "name": order.get("name", ""), "qty": qty,
                       "price": o, "stop": o * (1 - STOP_PCT), "amount": cost})
    state.pending_buys = []

    for pos in list(state.positions.values()):
        if pos.ticker not in bars:
            continue
        o, low, close = bars[pos.ticker]
        if low <= pos.stop:
            events.append(_sell(state, pos, min(o, pos.stop), day, "손절(-20%)"))
            continue
        pos.last_close = close
        pos.age += 1
        if pos.age >= HOLD_DAYS and pos.ticker not in state.pending_sells:
            state.pending_sells.append(pos.ticker)

    state.days_run += 1
    state.last_run_date = day
    return events


def place_orders(state: PaperState, day: str, candidates: List[Tuple[str, str]], seed: Optional[int] = None) -> List[dict]:
    """day 종가 기준 후보 -> 다음 거래일 시가 대기 매수(보유 종목 제외, 날짜 시드로 순서 섞음)."""
    picks = [(t, n) for t, n in candidates if t not in state.positions]
    random.Random(seed if seed is not None else int(day)).shuffle(picks)
    equity = state.equity()
    state.pending_buys = [{"ticker": t, "name": n, "equity_ref": equity, "order_date": day} for t, n in picks]
    return state.pending_buys
