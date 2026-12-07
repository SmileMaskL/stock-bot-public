"""일일 매매일지(HTML) 생성 + 보관기간 지난 일지 자동 삭제.

- 매일 1개 파일: <document.dir>/매매일지_YYYY-MM-DD.html (브라우저로 열면 보기 좋게 표시)
- 장중에는 이벤트(주문/체결/에러) 발생 시 + 주기적으로 갱신, 장 마감 후 '마감 확정' 본으로 최종 저장
- 보관기간(retention_days, 기본 7일)이 지난 일지는 자동 삭제 (이 프로그램이 만든 파일명 패턴만 삭제)

이 모듈은 logger 만 import 한다 (순환 참조 방지).
"""
from __future__ import annotations

import html
import json
import os
import re
import tempfile
import time as _time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from logger import TradeRecorder, get_logger

KST = ZoneInfo("Asia/Seoul")
FILE_PREFIX = "매매일지_"
FILE_RE = re.compile(r"^매매일지_(\d{4})-(\d{2})-(\d{2})\.html$")

REASON_KR = {
    "STOP_LOSS": "손절",
    "TAKE_PROFIT_PARTIAL": "1차 익절(50%)",
    "TRAILING_STOP": "트레일링 스탑",
    "EOD_CLOSE": "장마감 청산",
    "KILL_SWITCH": "Kill-Switch 청산",
    "AI_NEWS_EXIT": "AI 뉴스 청산(두 AI 모두 악재)",
    "TEST_ORDER": "시험 주문(1주, 주문 흐름 점검)",
    "DART_EXIT": "공시 청산(상장폐지·횡령 등 중대 악재 공시)",
}
OUTLOOK_KR = {"risk_on": "위험선호", "neutral": "중립", "risk_off": "위험회피"}
STANCE_KR = {"positive": "호재", "neutral": "중립", "negative": "악재"}
STANCE_CLS = {"positive": "up", "neutral": "muted", "negative": "down"}
STATUS_KR = {
    "PENDING_SUBMIT": "전송중", "SUBMITTED": "접수", "PARTIAL": "부분체결", "UNCERTAIN": "확인중",
    "FILLED": "체결완료", "CANCELLED": "취소", "REJECTED": "거부", "EXPIRED": "만료",
}
LEVEL_KR = {"INFO": "정보", "TRADE": "매매", "ERROR": "오류"}

CSS = """
*{box-sizing:border-box}
body{margin:0;background:#f4f6f9;color:#1f2933;font-family:"Malgun Gothic","맑은 고딕","Apple SD Gothic Neo",sans-serif;font-size:14px;line-height:1.5}
.wrap{max-width:1080px;margin:0 auto;padding:28px 20px 48px}
header{display:flex;justify-content:space-between;align-items:flex-end;flex-wrap:wrap;gap:12px;margin-bottom:22px}
h1{margin:0;font-size:26px;letter-spacing:-.5px}
.sub{color:#616e7c;font-size:13px;margin-top:4px}
.badge{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:700;margin-left:6px;vertical-align:middle}
.b-virtual{background:#e3f2fd;color:#1565c0}.b-real{background:#ffebee;color:#c62828}
.b-live{background:#fff8e1;color:#b26a00}.b-final{background:#e8f5e9;color:#2e7d32}.b-kill{background:#c62828;color:#fff}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:22px}
.card{background:#fff;border-radius:12px;padding:16px 18px;box-shadow:0 1px 3px rgba(15,23,42,.08)}
.card .k{color:#7b8794;font-size:12px}.card .v{font-size:22px;font-weight:700;margin-top:4px;white-space:nowrap}
.card .s{font-size:12px;color:#7b8794;margin-top:2px}
section{background:#fff;border-radius:12px;padding:18px 20px;margin-bottom:18px;box-shadow:0 1px 3px rgba(15,23,42,.08)}
h2{font-size:16px;margin:0 0 12px;padding-left:10px;border-left:4px solid #3b82f6}
table{width:100%;border-collapse:collapse;font-size:13px}
th{background:#f8fafc;color:#52606d;font-weight:600;text-align:left;padding:9px 10px;border-bottom:1px solid #e4e7eb;white-space:nowrap}
td{padding:9px 10px;border-bottom:1px solid #f0f2f5;vertical-align:top}
tr:last-child td{border-bottom:none}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.up{color:#d32f2f}.down{color:#1565c0}.muted{color:#9aa5b1}
.tag{display:inline-block;padding:1px 8px;border-radius:6px;font-size:12px;font-weight:600}
.t-buy{background:#ffebee;color:#c62828}.t-sell{background:#e3f2fd;color:#1565c0}
.t-INFO{background:#eef2f7;color:#52606d}.t-TRADE{background:#e8f5e9;color:#2e7d32}.t-ERROR{background:#ffebee;color:#c62828}
.empty{color:#9aa5b1;text-align:center;padding:18px 0}
footer{color:#9aa5b1;font-size:12px;text-align:center;margin-top:26px}
@media print{body{background:#fff}.card,section{box-shadow:none;border:1px solid #e4e7eb}}
"""


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _won(v: Any, sign: bool = False) -> str:
    if v is None:
        return '<span class="muted">-</span>'
    v = float(v)
    s = f"{v:+,.0f}" if sign else f"{v:,.0f}"
    return f"{s}원"


def _pct(v: Any) -> str:
    return '<span class="muted">-</span>' if v is None else f"{float(v):+.2f}%"


def _cls(v: Any) -> str:
    if v is None:
        return ""
    return "up" if float(v) > 0 else ("down" if float(v) < 0 else "")


def _reason_kr(reason: str | None) -> str:
    if not reason:
        return ""
    if reason.startswith("ENTRY"):
        return "신규 진입 · " + reason[len("ENTRY"):].strip()
    if reason.startswith("AI_MOMENTUM"):
        return "AI 호재 진입 · " + reason[len("AI_MOMENTUM"):].strip()
    return REASON_KR.get(reason, reason)


def _hms(ts: str | None) -> str:
    try:
        return datetime.fromisoformat(str(ts)).strftime("%H:%M:%S")
    except (TypeError, ValueError):
        return _e(ts)


class DailyDocument:
    def __init__(self, recorder: TradeRecorder, out_dir: str | Path, *, mode: str = "virtual",
                 retention_days: int = 7, refresh_sec: int = 300,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.clock = clock or (lambda: datetime.now(KST))
        self.db = recorder
        self.out_dir = Path(out_dir)
        self.mode = mode
        self.retention_days = int(retention_days)
        self.refresh_sec = int(refresh_sec)
        self.log = get_logger("report_doc")
        self._last_render: dict[str, float] = {}
        self._last_cleanup: str | None = None

    # ------------------------------------------------------------------
    def path_for(self, trade_date: str) -> Path:
        d = datetime.strptime(trade_date, "%Y%m%d")
        return self.out_dir / f"{FILE_PREFIX}{d:%Y-%m-%d}.html"

    def maybe_render(self, trade_date: str, *, force: bool = False, final: bool = False) -> Path | None:
        """force=False 면 refresh_sec 간격으로만 갱신. 문서 작성 실패가 매매를 멈추게 하지 않도록 예외를 삼킨다."""
        now = _time.monotonic()
        if not force and not final and now - self._last_render.get(trade_date, -1e9) < self.refresh_sec:
            return None
        try:
            path = self.render(trade_date, final=final)
            self._last_render[trade_date] = now
            self.cleanup_once_per_day(keep=path)
            return path
        except Exception as exc:  # noqa: BLE001
            self.log.error("매매일지 작성 실패: %s", exc)
            return None

    def cleanup_once_per_day(self, keep: Path | None = None) -> None:
        today = self.clock().strftime("%Y%m%d")
        if self._last_cleanup != today:
            self.cleanup(keep=keep)
            self._last_cleanup = today

    def cleanup(self, today: date | None = None, keep: Path | None = None) -> list[Path]:
        """보관기간이 지난 '매매일지_YYYY-MM-DD.html' 파일만 삭제 (다른 파일은 절대 건드리지 않음).
        keep: 방금 작성한 파일은 날짜와 무관하게 보존."""
        if self.retention_days <= 0 or not self.out_dir.is_dir():
            return []
        today = today or self.clock().date()
        cutoff = today - timedelta(days=self.retention_days - 1)   # 7일 보관 = 오늘 포함 최근 7일
        removed: list[Path] = []
        for p in self.out_dir.iterdir():
            m = FILE_RE.match(p.name)
            if not m or not p.is_file() or (keep is not None and p.name == keep.name):
                continue
            try:
                d = date(int(m[1]), int(m[2]), int(m[3]))
            except ValueError:
                continue
            if d < cutoff:
                try:
                    p.unlink()
                    removed.append(p)
                    self.log.info("보관기간 경과 매매일지 삭제: %s", p.name)
                except OSError as exc:
                    self.log.warning("매매일지 삭제 실패(%s): %s", p.name, exc)
        return removed

    # ------------------------------------------------------------------
    def _names(self, trade_date: str) -> dict[str, str]:
        names: dict[str, str] = {}
        for r in self.db._query("SELECT holdings_json FROM balances WHERE trade_date<=? ORDER BY id DESC LIMIT 200",
                                (trade_date,)):
            try:
                for h in json.loads(r["holdings_json"]):
                    if h.get("code") and h.get("name"):
                        names.setdefault(h["code"], h["name"])
            except (ValueError, TypeError):
                continue
        return names

    def render(self, trade_date: str, *, final: bool = False) -> Path:
        rep = self.db.build_daily_report(trade_date)
        state = self.db.get_daily_state(trade_date)
        final = final or bool(state.get("report_done"))   # 마감 정산 이후 갱신돼도 '마감 확정' 유지
        names = self._names(trade_date)
        nm = lambda c: f"{_e(names.get(c, ''))} <span class='muted'>{_e(c)}</span>" if names.get(c) else _e(c)  # noqa: E731
        execs = self.db.executions_on(trade_date)
        orders = [dict(r) for r in self.db._query("SELECT * FROM orders WHERE trade_date=? ORDER BY id", (trade_date,))]
        events = [dict(r) for r in self.db._query("SELECT * FROM events WHERE trade_date=? ORDER BY id", (trade_date,))]
        day_prefix = f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:]}"
        errors = [dict(r) for r in self.db._query("SELECT * FROM errors WHERE ts LIKE ? ORDER BY id", (day_prefix + "%",))]
        bal = self.db._query("SELECT * FROM balances WHERE trade_date=? ORDER BY id DESC LIMIT 1", (trade_date,))
        holdings = json.loads(bal[0]["holdings_json"]) if bal else []
        realized = sum(float(e["pnl"]) for e in execs if e["side"] == "SELL" and e.get("pnl") is not None)
        d = datetime.strptime(trade_date, "%Y%m%d")
        weekday = "월화수목금토일"[d.weekday()]
        now = self.clock()

        mode_badge = ('<span class="badge b-real">실전투자</span>' if self.mode == "real"
                      else '<span class="badge b-virtual">모의투자</span>')
        status_badge = ('<span class="badge b-final">마감 확정</span>' if final
                        else '<span class="badge b-live">장중 진행중</span>')
        kill_badge = '<span class="badge b-kill">KILL-SWITCH 발동</span>' if state.get("kill_switch") else ""
        win_rate = (rep["wins"] / rep["realized_trades"] * 100) if rep["realized_trades"] else None

        cards = f"""
<div class="cards">
  <div class="card"><div class="k">시작 평가금액</div><div class="v">{_won(rep['start_equity'])}</div></div>
  <div class="card"><div class="k">{'마감' if final else '현재'} 평가금액</div><div class="v">{_won(rep['end_equity'])}</div></div>
  <div class="card"><div class="k">당일 손익</div><div class="v {_cls(rep['pnl'])}">{_won(rep['pnl'], True)}</div>
    <div class="s {_cls(rep['return_pct'])}">{_pct(rep['return_pct'])}</div></div>
  <div class="card"><div class="k">실현 손익 (수수료 제외)</div><div class="v {_cls(realized)}">{_won(realized, True)}</div></div>
  <div class="card"><div class="k">매수 / 매도 체결</div><div class="v">{rep['buy_count']} / {rep['sell_count']}건</div></div>
  <div class="card"><div class="k">승 / 패</div><div class="v">{rep['wins']}승 {rep['losses']}패</div>
    <div class="s">승률 {'-' if win_rate is None else f'{win_rate:.0f}%'}</div></div>
</div>"""

        def table(head: list[tuple[str, bool]], rows: list[str], empty: str) -> str:
            th = "".join(f'<th class="n">{_e(h)}</th>' if num else f"<th>{_e(h)}</th>" for h, num in head)
            body = "".join(rows) if rows else f'<tr><td class="empty" colspan="{len(head)}">{_e(empty)}</td></tr>'
            return f"<table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table>"

        h_rows = []
        for h in holdings:
            pnl = h.get("eval_pnl")
            h_rows.append(
                f"<tr><td>{nm(h.get('code'))}</td><td class='n'>{int(h.get('qty', 0)):,}주</td>"
                f"<td class='n'>{_won(h.get('avg_price'))}</td><td class='n'>{_won(h.get('current_price'))}</td>"
                f"<td class='n {_cls(pnl)}'>{_won(pnl, True)}</td>"
                f"<td class='n {_cls(h.get('eval_pnl_pct'))}'>{_pct(h.get('eval_pnl_pct'))}</td></tr>")
        e_rows = []
        for e in execs:
            buy = e["side"] == "BUY"
            e_rows.append(
                f"<tr><td>{_hms(e['ts'])}</td><td>{nm(e['code'])}</td>"
                f"<td><span class='tag {'t-buy' if buy else 't-sell'}'>{'매수' if buy else '매도'}</span></td>"
                f"<td class='n'>{int(e['qty']):,}주</td><td class='n'>{_won(e['price'])}</td>"
                f"<td class='n {_cls(e.get('pnl'))}'>{'' if buy else _won(e.get('pnl'), True)}</td>"
                f"<td>{_e(_reason_kr(e['reason']))}</td></tr>")
        o_rows = []
        for o in orders:
            buy = o["side"] == "BUY"
            o_rows.append(
                f"<tr><td>{_hms(o['ts'])}</td><td>{nm(o['code'])}</td>"
                f"<td><span class='tag {'t-buy' if buy else 't-sell'}'>{'매수' if buy else '매도'}</span></td>"
                f"<td class='n'>{int(o['qty']):,}주</td><td class='n'>{int(o['filled_qty'] or 0):,}주</td>"
                f"<td>{_e(STATUS_KR.get(o['status'], o['status']))}</td><td>{_e(_reason_kr(o['reason']))}</td>"
                f"<td class='muted'>{_e(o['odno'])}</td></tr>")
        ev_rows = [
            f"<tr><td>{_hms(v['ts'])}</td><td><span class='tag t-{_e(v['level'])}'>{_e(LEVEL_KR.get(v['level'], v['level']))}"
            f"</span></td><td>{_e(v['message']).replace(chr(10), '<br>')}</td></tr>" for v in events]
        er_rows = [f"<tr><td>{_hms(r['ts'])}</td><td>{_e(r['source'])}</td><td>{_e(r['message'])}</td></tr>"
                   for r in errors]

        ai_section = self._ai_section(trade_date, nm, table)
        refresh = "" if final else '<meta http-equiv="refresh" content="60">'
        kill_line = (f"<section><h2>Kill-Switch</h2><p class='up'><b>{_e(state.get('kill_reason'))}</b> "
                     "→ 전 종목 청산 및 당일 신규 매수 중단</p></section>") if state.get("kill_switch") else ""
        doc = f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8">{refresh}
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>매매일지 {d:%Y-%m-%d}</title><style>{CSS}</style></head>
<body><div class="wrap">
<header>
  <div><h1>📈 매매일지 · {d:%Y년 %m월 %d일} ({weekday}){mode_badge}{status_badge}{kill_badge}</h1>
  <div class="sub">KIS 자동매매 봇 · 마지막 갱신 {now:%Y-%m-%d %H:%M:%S}{'' if final else ' · 장중에는 1분마다 화면 자동 새로고침'}</div></div>
</header>
{cards}
{kill_line}
{ai_section}
<section><h2>보유 종목 ({len(holdings)})</h2>
{table([("종목", False), ("수량", True), ("평균단가", True), ("현재가", True), ("평가손익", True), ("수익률", True)], h_rows, "보유 종목 없음")}
</section>
<section><h2>체결 내역 ({len(execs)})</h2>
{table([("시각", False), ("종목", False), ("구분", False), ("수량", True), ("체결가", True), ("실현손익", True), ("사유", False)], e_rows, "오늘 체결 없음")}
</section>
<section><h2>주문 내역 ({len(orders)})</h2>
{table([("시각", False), ("종목", False), ("구분", False), ("주문", True), ("체결", True), ("상태", False), ("사유", False), ("주문번호", False)], o_rows, "오늘 주문 없음")}
</section>
<section><h2>알림 타임라인 ({len(events)})</h2>
{table([("시각", False), ("구분", False), ("내용", False)], ev_rows, "알림 없음")}
</section>
<section><h2>오류 기록 ({len(errors)})</h2>
{table([("시각", False), ("위치", False), ("내용", False)], er_rows, "오류 없음 👍")}
</section>
<footer>손익은 증권사 평가금액 기준이며 실현손익은 수수료·세금 제외 근사치입니다 · 최근 {self.retention_days}일치만 보관됩니다</footer>
</div></body></html>"""
        return self._atomic_write(self.path_for(trade_date), doc)

    def _ai_section(self, trade_date: str, nm: Callable[[str], str], table: Callable[..., str]) -> str:
        data = self.db.latest_ai_briefing(trade_date)
        if not data:
            return ""
        briefings = data.get("briefings") or []
        errors = data.get("errors") or {}
        if data.get("block_new_buys"):
            verdict = "<b class='down'>두 AI 모두 위험회피 → 오늘 신규 매수 중단</b>"
        elif float(data.get("market_size_factor", 1)) < 1:
            verdict = f"<b>매수 규모 {float(data['market_size_factor']):.0%}로 축소</b>"
        elif briefings:
            verdict = "<b class='up'>정상 매매 (AI 필터 적용)</b>"
        else:
            verdict = "<b class='muted'>AI 분석 실패 → 기술적 규칙만 적용</b>"
        cards = []
        for b in briefings:
            o = b.get("market_outlook", "neutral")
            cls = {"risk_on": "up", "risk_off": "down"}.get(o, "")
            events = "".join(
                f"<li><span class='{STANCE_CLS.get(ev.get('impact'), '')}'>[{_e(STANCE_KR.get(ev.get('impact'), ''))}]</span> "
                f"{_e(ev.get('title'))} <span class='muted'>{_e(ev.get('region'))}</span></li>"
                for ev in b.get("key_events") or [])
            cards.append(
                f"<div class='card'><div class='k'>{_e(b.get('provider'))}</div>"
                f"<div class='v {cls}'>{_e(OUTLOOK_KR.get(o, o))} <span class='s'>확신 {float(b.get('market_confidence', 0)):.0%}</span></div>"
                f"<p style='margin:8px 0 4px'>{_e(b.get('market_summary'))}</p>"
                f"<ul style='margin:4px 0 4px 18px;padding:0'>{events}</ul>"
                f"<div class='s'>{_e(b.get('cost_note'))}</div></div>")
        for name, err in errors.items():
            cards.append(f"<div class='card'><div class='k'>{_e(name)}</div><div class='v down'>분석 실패</div>"
                         f"<p class='muted'>{_e(err)[:300]}</p></div>")
        providers = [b.get("provider") for b in briefings]
        codes: list[str] = []
        for b in briefings:
            for code in (b.get("stocks") or {}):
                if code not in codes:
                    codes.append(code)
        rows = []
        for code in codes:
            cells = []
            for b in briefings:
                v = (b.get("stocks") or {}).get(code)
                if v:
                    cells.append(f"<td><span class='{STANCE_CLS.get(v['stance'], '')}'><b>{_e(STANCE_KR.get(v['stance']))}</b>"
                                 f" {float(v.get('confidence', 0)):.0%}</span><br><span class='muted'>{_e(v.get('reason'))}</span></td>")
                else:
                    cells.append("<td class='muted'>-</td>")
            rows.append(f"<tr><td>{nm(code)}</td>{''.join(cells)}</tr>")
        stock_table = table([("종목", False)] + [(p, False) for p in providers], rows, "종목 분석 없음") if briefings else ""
        extra = data.get("extra_candidates") or []
        extra_html = ("<p><b>두 AI 공통 추천 → 오늘 감시 추가:</b> " +
                      ", ".join(f"{_e(x.get('code'))} {_e(x.get('name'))} <span class='muted'>({_e(x.get('reason'))})</span>"
                                for x in extra) + "</p>") if extra else ""
        return (f"<section><h2>🤖 AI 뉴스 브리핑 <span class='muted' style='font-weight:400;font-size:12px'>"
                f"{_hms(data.get('ts'))} 분석</span></h2><p>합의 결과: {verdict}</p>"
                f"<div class='cards'>{''.join(cards)}</div>{extra_html}{stock_table}"
                "<p class='muted' style='font-size:12px'>AI 는 주문을 직접 내지 않습니다. 기술적 매수 신호를 거르거나 규모를 줄이는 "
                "용도이며, 손절·Kill-Switch·장마감 청산은 AI 와 무관하게 항상 작동합니다.</p></section>")

    def _atomic_write(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=".html")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, path)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        return path
