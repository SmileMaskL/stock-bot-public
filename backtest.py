"""일봉 기반 백테스트 + 파라미터 그리드 서치.

일봉 데이터만으로는 장중 가격 경로를 알 수 없으므로 아래의 결정론적 경로 가정을 사용한다.
  - 양봉(종가>=시가): 시가 → 저가 → 고가 → 종가
  - 음봉(종가<시가) : 시가 → 고가 → 저가 → 종가
경로를 따라 이동하면서 돌파 진입 / 익절 / 트레일링 / 손절 레벨을 '먼저 닿는 순서대로' 처리한다.
장마감 청산은 종가로 근사한다 (15:15 가격 데이터가 없으므로).
거래량은 전일 완성 거래량을 대용한다. 채택 판단에는 portfolio_replay의 분봉 검증이 필요하다.

사용 예)
  python backtest.py --csv data/005930.csv
  python backtest.py --code 005930 --start 20230101 --end 20241231
  python backtest.py --code 005930 --start 20230101 --end 20241231 --grid
"""
from __future__ import annotations

import argparse
import itertools
import math
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Sequence

from strategy import ExitAction, StrategyParams, breakout_target, partial_qty, rsi, trend_filter


@dataclass(frozen=True)
class CostModel:
    fee_pct: float = 0.015
    sell_tax_pct: float = 0.20
    slippage_pct: float = 0.05

    def buy_fill(self, price: float) -> float:
        return price * (1 + self.slippage_pct / 100)

    def sell_fill(self, price: float) -> float:
        return price * (1 - self.slippage_pct / 100)

    def buy_cost(self, price: float, qty: int) -> float:
        amt = price * qty
        return amt + amt * self.fee_pct / 100

    def sell_proceeds(self, price: float, qty: int) -> float:
        amt = price * qty
        return amt - amt * (self.fee_pct + self.sell_tax_pct) / 100


@dataclass
class Trade:
    code: str
    entry_date: str
    entry_price: float
    qty: int
    exit_date: str = ""
    exits: list[tuple[str, int, float, str]] = field(default_factory=list)  # (date, qty, price, reason)
    cost: float = 0.0
    proceeds: float = 0.0

    @property
    def pnl(self) -> float:
        return self.proceeds - self.cost

    @property
    def return_pct(self) -> float:
        return (self.pnl / self.cost * 100) if self.cost else 0.0


@dataclass
class BacktestResult:
    params: StrategyParams
    trades: list[Trade]
    equity_curve: list[tuple[str, float]]
    initial_cash: float

    @property
    def metrics(self) -> dict[str, Any]:
        closed = [t for t in self.trades if t.exit_date]
        wins = [t for t in closed if t.pnl > 0]
        losses = [t for t in closed if t.pnl <= 0]
        gross_win = sum(t.pnl for t in wins)
        gross_loss = -sum(t.pnl for t in losses)
        avg_win = (sum(t.return_pct for t in wins) / len(wins)) if wins else 0.0
        avg_loss = (sum(t.return_pct for t in losses) / len(losses)) if losses else 0.0
        final = self.equity_curve[-1][1] if self.equity_curve else self.initial_cash
        peak, mdd = -math.inf, 0.0
        for _, eq in self.equity_curve:
            peak = max(peak, eq)
            if peak > 0:
                mdd = min(mdd, (eq / peak - 1) * 100)
        return {
            "trades": len(closed),
            "win_rate_pct": round(len(wins) / len(closed) * 100, 2) if closed else 0.0,
            "avg_win_pct": round(avg_win, 3),
            "avg_loss_pct": round(avg_loss, 3),
            "payoff_ratio": round(avg_win / abs(avg_loss), 3) if avg_loss else (math.inf if avg_win else 0.0),
            "profit_factor": round(gross_win / gross_loss, 3) if gross_loss else (math.inf if gross_win else 0.0),
            "total_return_pct": round((final / self.initial_cash - 1) * 100, 3) if self.initial_cash else 0.0,
            "mdd_pct": round(mdd, 3),
            "final_equity": round(final, 0),
        }


class _Sim:
    """한 종목 일봉 시뮬레이터."""

    def __init__(self, code: str, p: StrategyParams, costs: CostModel, cash: float, position_pct: float) -> None:
        self.code, self.p, self.costs = code, p, costs
        self.cash = cash
        self.position_pct = position_pct
        self.qty = 0
        self.avg = 0.0
        self.highest = 0.0
        self.partial = False
        self.trade: Trade | None = None
        self.trades: list[Trade] = []

    # ----- 체결 처리 -----
    def _buy(self, date: str, level: float) -> None:
        fill = self.costs.buy_fill(level)
        unit = self.costs.buy_cost(fill, 1)
        qty = int((self.cash * self.position_pct / 100) // unit) if unit > 0 else 0
        if qty <= 0:
            return
        cost = self.costs.buy_cost(fill, qty)
        self.cash -= cost
        self.qty, self.avg, self.highest, self.partial = qty, fill, fill, False
        self.trade = Trade(self.code, date, fill, qty, cost=cost)

    def _sell(self, date: str, level: float, qty: int, reason: str) -> None:
        qty = min(qty, self.qty)
        if qty <= 0 or self.trade is None:
            return
        fill = self.costs.sell_fill(level)
        proceeds = self.costs.sell_proceeds(fill, qty)
        self.cash += proceeds
        self.qty -= qty
        self.trade.proceeds += proceeds
        self.trade.exits.append((date, qty, fill, reason))
        if self.qty == 0:
            self.trade.exit_date = date
            self.trades.append(self.trade)
            self.trade = None
            self.partial = False

    # ----- 하루 시뮬레이션 -----
    def run_day(self, date: str, bar: dict[str, float], entry_ok: bool, target: float) -> None:
        o, h, l, c = bar["open"], bar["high"], bar["low"], bar["close"]
        path = [o, l, h, c] if c >= o else [o, h, l, c]
        entered_today = False
        p = self.p
        # 시가 시점: 보유 포지션 갭 체크 (오버나잇)
        if self.qty > 0:
            self._check_down(date, o, o)
        if self.qty > 0 and not self.partial and o >= self.avg * (1 + p.take_profit_pct / 100):
            self._sell(date, o, partial_qty(self.qty, p.take_profit_ratio), ExitAction.TAKE_PROFIT_PARTIAL.value)
            self.partial = self.qty > 0
        if self.qty > 0:
            self.highest = max(self.highest, o)
        if self.qty == 0 and entry_ok and not entered_today and o >= target:
            self._buy(date, o)
            entered_today = True
        for p0, p1 in zip(path, path[1:]):
            if p1 >= p0:  # 상승 구간
                if self.qty == 0 and entry_ok and not entered_today and p0 < target <= p1:
                    self._buy(date, target)
                    entered_today = True
                if self.qty > 0:
                    start = max(p0, self.avg) if entered_today else p0
                    tp = self.avg * (1 + p.take_profit_pct / 100)
                    if not self.partial and tp <= p1:
                        self._sell(date, max(start, tp), partial_qty(self.qty, p.take_profit_ratio), ExitAction.TAKE_PROFIT_PARTIAL.value)
                        self.partial = self.qty > 0
                    self.highest = max(self.highest, p1)
            else:  # 하락 구간
                if self.qty > 0:
                    self._check_down(date, p0, p1)
        if self.qty > 0 and not p.allow_overnight:
            self._sell(date, c, self.qty, ExitAction.EOD_CLOSE.value)

    def _check_down(self, date: str, p0: float, p1: float) -> None:
        """p0 → p1 하락 구간에서 트레일링/손절 레벨 중 먼저 닿는(더 높은) 레벨로 청산."""
        p = self.p
        levels: list[tuple[float, str]] = [(self.avg * (1 - p.stop_loss_pct / 100), ExitAction.STOP_LOSS.value)]
        if self.partial:
            levels.append((self.highest * (1 - p.trailing_stop_pct / 100), ExitAction.TRAILING_STOP.value))
        levels.sort(key=lambda x: -x[0])
        for level, reason in levels:
            if p1 <= level:
                self._sell(date, min(p0, level), self.qty, reason)  # 갭 하락이면 p0(시가)에 체결
                return

    def equity(self, close: float) -> float:
        return self.cash + self.qty * close


def run_backtest(bars: Sequence[dict[str, Any]], params: StrategyParams, *, code: str = "TEST",
                 initial_cash: float = 10_000_000, costs: CostModel | None = None,
                 position_pct: float = 5.0) -> BacktestResult:
    costs = costs or CostModel()
    bars = sorted(bars, key=lambda b: str(b["date"]))
    if not math.isfinite(position_pct) or not (0 < position_pct <= 100):
        raise ValueError(f"position_pct 는 0 초과 100 이하: {position_pct}")
    sim = _Sim(code, params, costs, float(initial_cash), position_pct)
    curve: list[tuple[str, float]] = []
    for i in range(len(bars)):
        bar = {k: float(bars[i][k]) for k in ("open", "high", "low", "close", "volume")}
        date = str(bars[i]["date"])
        entry_ok, target = False, math.inf
        history = bars[:i]
        if len(history) >= params.min_history and bar["open"] > 0:
            prev = history[-1]
            target = breakout_target(bar["open"], float(prev["high"]), float(prev["low"]), params.k)
            entry_price = max(bar["open"], target)
            ok, _, _ = trend_filter(history, params, entry_price)  # 진입 시점 가격 기준 (실거래의 현재가와 동일)
            # Daily diagnostics cannot observe intraday volume. Only use
            # the previous completed session against its own prior history.
            vols = [float(b["volume"]) for b in history[-params.volume_avg_days-1:-1]]
            avg_vol = sum(vols) / len(vols) if vols else 0
            vol_ok = avg_vol > 0 and float(prev["volume"]) >= avg_vol * params.volume_ratio
            r = rsi([float(b["close"]) for b in history] + [entry_price], params.rsi_period)
            rsi_ok = r is not None and params.rsi_min <= r <= params.rsi_max
            entry_ok = ok and vol_ok and rsi_ok and bar["high"] >= target
        sim.run_day(date, bar, entry_ok, target)
        curve.append((date, sim.equity(bar["close"])))
    if sim.qty > 0 and bars:  # 기간 종료 시 강제 청산
        sim._sell(str(bars[-1]["date"]), float(bars[-1]["close"]), sim.qty, "END")
        curve[-1] = (curve[-1][0], sim.cash)
    return BacktestResult(params, sim.trades, curve, float(initial_cash))


def grid_search(bars: Sequence[dict[str, Any]], base: StrategyParams, *, ks: Sequence[float],
                tps: Sequence[float], sls: Sequence[float], min_trades: int = 3, **kwargs: Any) -> list[dict[str, Any]]:
    rows = []
    for k, tp, sl in itertools.product(ks, tps, sls):
        p = replace(base, k=k, take_profit_pct=tp, stop_loss_pct=sl)
        m = run_backtest(bars, p, **kwargs).metrics
        rows.append({"k": k, "take_profit_pct": tp, "stop_loss_pct": sl, **m})
    for row in rows:
        row.update(sample_ok=row["trades"] >= min_trades, eligible_for_selection=False)
    # Keep declared candidate order. Daily paths do not select a winner.
    return rows


def load_csv(path: str | Path) -> list[dict[str, Any]]:
    import pandas as pd

    df = pd.read_csv(path, dtype={"date": str})
    df.columns = [c.strip().lower() for c in df.columns]
    required = {"date", "open", "high", "low", "close", "volume"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"CSV 에 필요한 컬럼이 없습니다: {sorted(missing)} (필요: {sorted(required)})")
    df["date"] = df["date"].astype(str).str.replace("-", "", regex=False).str.slice(0, 8)
    df = df.dropna(subset=list(required))
    return df[list(required)].to_dict("records")


CLI_RANGES = {"k": (0, 2), "take_profit_pct": (0, 100), "stop_loss_pct": (0, 50), "trailing_stop_pct": (0, 50)}


def validate_cli_values(position_pct: float, overrides: dict[str, Any]) -> None:
    """CLI 로 바꾼 값도 설정 파일과 같은 수준으로 검증 (무자금 초과매수/음수 등 방지)."""
    if not math.isfinite(position_pct) or not (0 < position_pct <= 100):
        raise ValueError(f"--position-pct 는 0 초과 100 이하: {position_pct}")
    for key, (lo, hi) in CLI_RANGES.items():
        if key in overrides:
            v = float(overrides[key])
            if not math.isfinite(v) or not (lo < v <= hi):
                raise ValueError(f"{key} 는 {lo} 초과 {hi} 이하: {v}")


def _print_metrics(title: str, m: dict[str, Any]) -> None:
    print(f"\n===== {title} =====")
    labels = {"trades": "거래 횟수", "win_rate_pct": "승률(%)", "avg_win_pct": "평균 수익(%)",
              "avg_loss_pct": "평균 손실(%)", "payoff_ratio": "손익비", "profit_factor": "Profit Factor",
              "total_return_pct": "총 수익률(%)", "mdd_pct": "최대낙폭 MDD(%)", "final_equity": "최종 자산(원)"}
    for k, label in labels.items():
        print(f"  {label:<16}: {m[k]}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="일봉 진단만 지원 · 성과 검증은 portfolio_review.py 사용")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--csv", help="일봉 CSV 경로 (date,open,high,low,close,volume)")
    src.add_argument("--code", help="종목코드 (KIS API 로 일봉 다운로드, .env 필요)")
    ap.add_argument("--start", help="시작일 YYYYMMDD (--code 사용 시)")
    ap.add_argument("--end", help="종료일 YYYYMMDD (--code 사용 시)")
    ap.add_argument("--k", type=float)
    ap.add_argument("--tp", type=float, help="익절률(%%)")
    ap.add_argument("--sl", type=float, help="손절률(%%)")
    ap.add_argument("--trail", type=float, help="트레일링 스탑(%%)")
    ap.add_argument("--overnight", action="store_true", help="오버나잇 허용")
    ap.add_argument("--position-pct", type=float, default=5.0, help="1회 진입 시 자금 비중(%%)")
    ap.add_argument("--grid", action="store_true", help="K/익절/손절 그리드 서치")
    ap.add_argument("--config", default=None)
    ap.add_argument("--diagnostic-only",action="store_true",help="진단 전용 실행 확인")
    args = ap.parse_args(argv)
    print("일봉 진단 전용 · 전일 거래량 대용 · 장중 체결 순서 미검증 · 전략 채택 금지")

    from config import ConfigError, load_config, load_secrets

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"설정 오류: {exc}")
        return 2
    params = StrategyParams.from_dict(cfg.strategy)
    overrides: dict[str, Any] = {}
    if args.k is not None:
        overrides["k"] = args.k
    if args.tp is not None:
        overrides["take_profit_pct"] = args.tp
    if args.sl is not None:
        overrides["stop_loss_pct"] = args.sl
    if args.trail is not None:
        overrides["trailing_stop_pct"] = args.trail
    if args.overnight:
        overrides["allow_overnight"] = True
    try:
        validate_cli_values(args.position_pct, overrides)
    except ValueError as exc:
        print(f"인자 오류: {exc}")
        return 2
    if not args.diagnostic_only:
        print("진단에만 --diagnostic-only 옵션을 지정하세요.")
        return 2
    params = replace(params, **overrides)
    bt = cfg.backtest
    costs = CostModel(float(bt.get("fee_pct", 0.015)), float(bt.get("sell_tax_pct", 0.2)), float(bt.get("slippage_pct", 0.05)))

    try:
        if args.csv:
            bars, code = load_csv(args.csv), Path(args.csv).stem
        else:
            if not (args.start and args.end):
                print("--code 사용 시 --start 와 --end 를 지정하세요.")
                return 2
            from kis_api import build_client

            client = build_client(cfg, load_secrets())
            bars, code = client.get_daily_ohlcv_range(args.code, args.start, args.end), args.code
    except Exception as exc:  # noqa: BLE001 - CLI 최상위에서 사용자에게 원인 표시
        print(f"데이터 로드 실패: {exc}")
        return 1
    if len(bars) <= params.min_history:
        print(f"데이터가 부족합니다: {len(bars)}일 (최소 {params.min_history + 1}일 필요)")
        return 1

    kw = {"code": code, "initial_cash": float(bt.get("initial_cash", 10_000_000)), "costs": costs,
          "position_pct": args.position_pct}
    if args.grid:
        rows = grid_search(bars, params, ks=[0.3, 0.4, 0.5, 0.6, 0.7], tps=[2.5, 3.5, 5.0], sls=[1.5, 2.0, 3.0], **kw)
        import pandas as pd

        df = pd.DataFrame(rows)
        print(df.to_string(index=False))
        out = cfg.path("report_dir")
        out.mkdir(parents=True, exist_ok=True)
        fp = out / f"grid_{code}.csv"
        df.to_csv(fp, index=False, encoding="utf-8-sig")
        print(f"\n전체 결과 저장: {fp}")
    else:
        res = run_backtest(bars, params, **kw)
        _print_metrics(f"{code} 백테스트 ({bars[0]['date']}~{bars[-1]['date']}, K={params.k}, "
                       f"TP={params.take_profit_pct}%, SL={params.stop_loss_pct}%)", res.metrics)
    return 0


if __name__ == "__main__":
    sys.exit(main())
