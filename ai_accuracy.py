"""AI 판단 적중률 추적 · 피드백 (무료, 자체 데이터).

1) 채점: 장 마감 후, 그날 '첫(장 전) AI 분석'의 종목 판단(positive/negative)과 시장 전망을
   실제 당일 등락률(전일 종가 대비)과 비교해 ai_accuracy 테이블에 기록.
     positive → 상승 마감이면 적중, negative → 하락 마감이면 적중 (등락 ±0.3% 이내는 '보합'으로 채점 제외)
     risk_on → KOSPI 상승이면 적중, risk_off → 하락이면 적중
2) 신뢰도 반영 (적중률을 높이는 장치)
   - 다음 분석 때 각 AI 에게 '본인의 최근 적중률과 틀린 사례'를 알려줘 스스로 보정하게 함
   - 표본이 충분한데 적중률이 낮은 AI 는: 적극 매수(strong_buy) 표결에서 제외,
     매수 거부(악재) 판단은 더 높은 확신이 있을 때만 반영
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from logger import get_logger

FLAT_BAND_PCT = 0.3


@dataclass
class Reliability:
    provider: str
    n: int
    hits: int
    pos_n: int = 0
    pos_hits: int = 0
    neg_n: int = 0
    neg_hits: int = 0

    @property
    def rate(self) -> float | None:
        return self.hits / self.n if self.n else None

    def unreliable(self, min_samples: int, min_rate: float) -> bool:
        r = self.rate
        return self.n >= min_samples and r is not None and r < min_rate


def score_view(stance: str, ret_pct: float) -> bool | None:
    """적중 여부. 보합(±0.3%)·중립 판단은 None(채점 제외)."""
    if abs(ret_pct) < FLAT_BAND_PCT:
        return None
    if stance in ("positive", "risk_on"):
        return ret_pct > 0
    if stance in ("negative", "risk_off"):
        return ret_pct < 0
    return None


def day_return(rows: list[dict[str, Any]], trade_date: str) -> float | None:
    """일봉(오름차순)에서 trade_date 종가의 전일 대비 등락률(%)."""
    idx = next((i for i, r in enumerate(rows) if r["date"] == trade_date), None)
    if idx is None or idx == 0:
        return None
    prev, cur = float(rows[idx - 1]["close"]), float(rows[idx]["close"])
    return (cur / prev - 1) * 100 if prev > 0 and cur > 0 else None


class AIAccuracy:
    def __init__(self, recorder: Any, client: Any, *, lookback_days: int = 30, min_samples: int = 10,
                 min_rate: float = 0.45, backfill_days: int = 7) -> None:
        self.db = recorder
        self.client = client
        self.lookback_days = int(lookback_days)
        self.min_samples = int(min_samples)
        self.min_rate = float(min_rate)
        self.backfill_days = int(backfill_days)
        self.log = get_logger("ai_accuracy")
        self._done: set[str] = set()
        self.last_incomplete = 0   # 직전 grade_pending 에서 조회 실패로 미완료된 날짜 수

    # ----- 채점 -----
    def grade_pending(self, today: str, *, include_today: bool) -> int:
        """아직 채점 안 된 날짜(최근 backfill_days)를 채점. include_today=False 면 오늘 제외(장 마감 전)."""
        since = (datetime.strptime(today, "%Y%m%d") - timedelta(days=self.backfill_days)).strftime("%Y%m%d")
        total = 0
        self.last_incomplete = 0
        for d in self.db.ai_briefing_dates(since):
            if d in self._done or d > today or (d == today and not include_today):
                continue
            if self._is_complete(d):
                self._done.add(d)
                continue
            n, failed = self.grade_day_detail(d)
            total += n
            if failed:
                # 일부 종목 조회 실패 → 날짜를 완료 처리하지 않음 (다음 채점 때 재시도, 저장은 덮어쓰기라 중복 없음)
                self.log.info("AI 판단 채점 %s: 조회 실패 %d건 → 다음에 재시도", d, failed)
                self.last_incomplete += 1
                continue
            self._mark_complete(d)
            self._done.add(d)
        return total

    def _is_complete(self, trade_date: str) -> bool:
        try:
            return self.db.get_meta(f"ai_graded:{trade_date}") == "1"
        except Exception:  # noqa: BLE001
            return False

    def _mark_complete(self, trade_date: str) -> None:
        try:
            self.db.set_meta(f"ai_graded:{trade_date}", "1")
        except Exception as exc:  # noqa: BLE001
            self.log.debug("채점 완료 표시 실패: %s", exc)

    def grade_day(self, trade_date: str) -> int:
        return self.grade_day_detail(trade_date)[0]

    def grade_day_detail(self, trade_date: str) -> tuple[int, int]:
        """(채점 건수, 등락률 조회 실패 종목 수). 데이터 없음(신규상장 등)은 실패가 아니라 정상 제외."""
        data = self.db.first_ai_briefing(trade_date)
        if not data:
            return 0, 0
        failed: set[str] = set()
        start = (datetime.strptime(trade_date, "%Y%m%d") - timedelta(days=12)).strftime("%Y%m%d")
        returns: dict[str, float | None] = {}

        def ret_of(code: str) -> float | None:
            if code not in returns:
                try:
                    if code == "MARKET":
                        idx = self.client.get_index_daily("0001", start, trade_date)
                        rows = [{"date": dt, "close": c} for dt, c in idx["closes"]]
                    else:
                        rows = self.client.get_daily_ohlcv(code, start, trade_date)
                    returns[code] = day_return(rows, trade_date)
                except Exception as exc:  # noqa: BLE001 - 일부 실패는 건너뜀
                    self.log.debug("%s %s 등락률 조회 실패: %s", trade_date, code, exc)
                    returns[code] = None
                    failed.add(code)
            return returns[code]

        out: list[dict[str, Any]] = []
        for b in data.get("briefings") or []:
            prov = str(b.get("provider", "AI"))
            views = [("MARKET", str(b.get("market_outlook", "")), b.get("market_confidence", 0))]
            views += [(code, str(v.get("stance", "")), v.get("confidence", 0))
                      for code, v in (b.get("stocks") or {}).items() if isinstance(v, dict)]
            for code, stance, conf in views:
                if stance in ("neutral", ""):
                    continue
                r = ret_of(code)
                if r is None:
                    continue
                hit = score_view(stance, r)
                if hit is None:
                    continue
                try:
                    conf_f = max(0.0, min(1.0, float(conf)))
                except (TypeError, ValueError):
                    conf_f = 0.0
                out.append({"trade_date": trade_date, "provider": prov, "code": code, "stance": stance,
                            "confidence": conf_f, "ret_pct": round(r, 3), "hit": hit})
        if out:
            self.db.save_ai_accuracy(out)
        self.log.info("AI 판단 채점 %s: %d건", trade_date, len(out))
        return len(out), len(failed)

    # ----- 통계 / 피드백 -----
    def _rows(self, today: str) -> list[dict[str, Any]]:
        since = (datetime.strptime(today, "%Y%m%d") - timedelta(days=self.lookback_days)).strftime("%Y%m%d")
        try:
            return [r for r in self.db.ai_accuracy_since(since) if r["trade_date"] < today]
        except Exception:  # noqa: BLE001
            return []

    def reliability(self, today: str) -> dict[str, Reliability]:
        out: dict[str, Reliability] = {}
        for r in self._rows(today):
            rel = out.setdefault(r["provider"], Reliability(r["provider"], 0, 0))
            rel.n += 1
            rel.hits += int(r["hit"])
            if r["stance"] in ("positive", "risk_on"):
                rel.pos_n += 1
                rel.pos_hits += int(r["hit"])
            else:
                rel.neg_n += 1
                rel.neg_hits += int(r["hit"])
        return out

    def unreliable_providers(self, today: str) -> set[str]:
        return {p for p, r in self.reliability(today).items() if r.unreliable(self.min_samples, self.min_rate)}

    def feedback_text(self, provider: str, today: str, max_misses: int = 5) -> str:
        rows = [r for r in self._rows(today) if r["provider"] == provider]
        if not rows:
            return ""
        rel = self.reliability(today).get(provider)
        if rel is None or not rel.n:
            return ""

        def pct(h: int, n: int) -> str:
            return f"{h / n:.0%}({h}/{n})" if n else "-"

        hi = [r for r in rows if r["confidence"] >= 0.7]
        misses = [r for r in rows if not r["hit"]][-max_misses:]
        lines = [f"[너의 최근 {self.lookback_days}일 판단 성적 - 장 마감 등락으로 자동 채점]",
                 f"- 전체 적중률 {pct(rel.hits, rel.n)} · 호재 판단 {pct(rel.pos_hits, rel.pos_n)} · "
                 f"악재 판단 {pct(rel.neg_hits, rel.neg_n)} · 고확신(0.7↑) {pct(sum(int(r['hit']) for r in hi), len(hi))}"]
        if misses:
            lines.append("- 최근 틀린 사례: " + ", ".join(
                f"{r['trade_date'][4:]} {r['code']} {r['stance']}({r['confidence']:.1f})→{r['ret_pct']:+.1f}%"
                for r in misses))
        lines.append("- 성적이 낮은 유형의 판단은 confidence 를 낮추고, 근거가 약하면 neutral 을 써라.")
        return "\n".join(lines)

    def summary(self, today: str) -> str:
        rel = self.reliability(today)
        if not rel:
            return "AI 적중률: 채점 기록 없음 (장 마감 후 자동 채점, 기록이 쌓이면 반영)"
        parts = []
        for p, r in sorted(rel.items()):
            mark = " ⚠신뢰도 낮음" if r.unreliable(self.min_samples, self.min_rate) else ""
            parts.append(f"{p} {r.rate:.0%}({r.hits}/{r.n}){mark}")
        return f"AI 적중률(최근 {self.lookback_days}일): " + " · ".join(parts)
