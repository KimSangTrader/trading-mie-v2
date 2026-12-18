"""
하이킨아시(2번 분석기법 후보) 백테스트 실행기 (2026-11-02 신규)

변형(결과를 보기 전에 고정 - market_intelligence/heikin_ashi/rules.py 변경이력):
  HA-1 순수 / HA-2 추세필터 / HA-3 터틀 55일 돌파 진입 + HA 청산, 비교용으로 터틀 S2-55(사용자 규칙).
데이터/비용/자본은 scripts/backtest_turtle.py와 같다(같은 --cache 파일을 쓴다). DB 읽기 전용.

사용법:
    venv/bin/python scripts/backtest_heikin_ashi.py --cache 경로.pkl [--start 20230801] [--trades-dir 디렉터리]
"""
import argparse
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backtest_turtle import CAPITAL, load_inputs  # noqa: E402
from market_intelligence.heikin_ashi import backtest as ha_bt  # noqa: E402
from market_intelligence.turtle import backtest as turtle_bt  # noqa: E402
from market_intelligence.turtle.rules import TurtleConfig  # noqa: E402

VARIANTS = [
    ("HA-1 순수(음봉2+ -> 아래꼬리 없는 양봉 / 첫 음봉 청산)", "ha", ha_bt.HAConfig()),
    ("HA-2 추세필터(HA-1 + 종가>MA60, MA60 상승)", "ha", ha_bt.HAConfig(trend_filter=True)),
    ("HA-3 터틀 55일 돌파 진입 + HA 첫 음봉 청산", "turtle", TurtleConfig(entry_days=55, exit_mode="heikin_ashi")),
    ("[비교] 터틀 S2-55 최고가-2N (사용자 규칙)", "turtle", TurtleConfig(entry_days=55)),
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="20230801")
    parser.add_argument("--cache", required=True)
    parser.add_argument("--trades-dir")
    args = parser.parse_args()

    data = load_inputs(args.cache)
    m = turtle_bt.build_matrices(data["bars"])
    print(f"데이터: {m['close'].shape[1]}종목, {m['close'].index[0]}~{m['close'].index[-1]}, 시작 {args.start}, "
          f"자본 {CAPITAL:,.0f}원, 비용 매수 {turtle_bt.COSTS['buy']:.3%} / 매도 {turtle_bt.COSTS['sell']:.3%}")

    rows = []
    for name, kind, cfg in VARIANTS:
        engine = ha_bt.run_backtest if kind == "ha" else turtle_bt.run_backtest
        res = engine(m, cfg, CAPITAL, args.start, sectors=data["sectors"], names=data["names"])
        s = turtle_bt.summarize(res, CAPITAL)
        yr = turtle_bt.yearly(res, CAPITAL)
        t = res["trades"]
        # 2023-08~2025 / 2026 구간 손익비(사후에 고르지 않았는지 확인용으로 나눠 본다)
        for label, mask in (("pf_2023_2025", t["exit_date"] < "20260101"), ("pf_2026", t["exit_date"] >= "20260101")):
            part = t[mask]
            loss = -part[part["pnl"] <= 0]["pnl"].sum()
            s[label] = part[part["pnl"] > 0]["pnl"].sum() / loss if loss else float("nan")
        rows.append({"variant": name, **s})
        print(f"\n=== {name} ===")
        print(yr.to_string(index=False, float_format=lambda v: f"{v:.2f}"))
        if not t.empty:
            print("청산 사유:", t["reason"].value_counts().to_dict())
        if args.trades_dir:
            os.makedirs(args.trades_dir, exist_ok=True)
            safe = "".join(ch if ch.isalnum() else "_" for ch in name)[:40]
            t.to_csv(os.path.join(args.trades_dir, f"{safe}.csv"), index=False)

    cols = ["variant", "trades", "win_rate_pct", "profit_factor", "pf_2023_2025", "pf_2026", "avg_r", "avg_win_r",
            "avg_loss_r", "total_return_pct", "cagr_pct", "mdd_pct", "max_consecutive_losses", "avg_hold_days",
            "exposure_pct"]
    print("\n=== 요약 ===")
    print(pd.DataFrame(rows).reindex(columns=cols).to_string(index=False, float_format=lambda v: f"{v:.2f}"))


if __name__ == "__main__":
    main()
