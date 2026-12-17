"""설정(config.yaml) 및 민감정보(.env) 로더.

- 민감정보는 오직 환경변수/.env 에서만 읽는다 (하드코딩 금지).
- MODE 가 "real" 이면 실행 전 이중 확인을 받는다.
"""
from __future__ import annotations

import math
import os
import re
import sys
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import yaml
from strategy import strategy_defaults
from paper_profile import reference_risk, apply_profile
from dotenv import load_dotenv

KST = ZoneInfo("Asia/Seoul")
BASE_DIR = Path(__file__).resolve().parent
VALID_MODES = ("virtual", "real")


class ConfigError(Exception):
    """설정 오류."""


def now_kst() -> datetime:
    return datetime.now(KST)


def parse_hhmm(value: str) -> time:
    try:
        hh, mm = str(value).strip().split(":")
        return time(int(hh), int(mm))
    except (ValueError, AttributeError) as exc:
        raise ConfigError(f"시각 형식이 잘못되었습니다(HH:MM 필요): {value!r}") from exc


@dataclass(frozen=True)
class Secrets:
    app_key: str
    app_secret: str
    account_no: str
    account_prdt_cd: str
    anthropic_key: str = ""
    openai_key: str = ""
    dart_key: str = ""

    def __repr__(self) -> str:  # 로그에 실수로 찍혀도 키가 노출되지 않도록
        return (
            f"Secrets(app_key=***, app_secret=***, account_no={mask(self.account_no)}, "
            f"account_prdt_cd={self.account_prdt_cd}, claude_key={'set' if self.anthropic_key else 'unset'}, "
            f"openai_key={'set' if self.openai_key else 'unset'}, dart_key={'set' if self.dart_key else 'unset'})"
        )

    __str__ = __repr__


def mask(value: str, keep: int = 2) -> str:
    if not value:
        return ""
    return "*" * max(len(value) - keep, 0) + value[-keep:]


@dataclass
class AppConfig:
    mode: str
    raw: dict[str, Any]
    base_dir: Path = field(default=BASE_DIR)

    # ----- 편의 접근자 -----
    @property
    def is_real(self) -> bool:
        return self.mode == "real"

    @property
    def domain(self) -> str:
        return self.raw["domains"][self.mode]

    @property
    def api(self) -> dict[str, Any]:
        return self.raw["api"]

    @property
    def throttle_sec(self) -> float:
        return float(self.api["throttle_sec"][self.mode])

    @property
    def strategy(self) -> dict[str, Any]:
        return self.raw["strategy"]

    @property
    def risk(self) -> dict[str, Any]:
        return self.raw["risk"]

    @property
    def market(self) -> dict[str, Any]:
        return self.raw["market"]

    @property
    def loop(self) -> dict[str, Any]:
        return self.raw["loop"]

    @property
    def backtest(self) -> dict[str, Any]:
        return self.raw.get("backtest", {})

    @property
    def watchlist(self) -> list[str]:
        return list(self.raw["watchlist"])

    def path(self, key: str) -> Path:
        p = Path(self.raw["paths"][key])
        return p if p.is_absolute() else self.base_dir / p

    @property
    def ai(self) -> dict[str, Any]:
        return self.raw["ai"]

    @property
    def insights(self) -> dict[str, Any]:
        return self.raw["insights"]

    @property
    def document(self) -> dict[str, Any]:
        return self.raw["document"]

    @property
    def document_dir(self) -> Path:
        p = Path(str(self.document["dir"]))
        return p if p.is_absolute() else self.base_dir / p

    @property
    def nxt(self) -> dict[str, Any]:
        return {**DEFAULTS["nxt"], **(self.raw.get("nxt") or {})}

    @property
    def us(self) -> dict[str, Any]:
        return {**DEFAULTS["us"], **(self.raw.get("us") or {})}

    @property
    def token_cache_path(self) -> Path:
        p = Path(self.api["token_cache_file"])
        return p if p.is_absolute() else self.base_dir / p


DEFAULTS: dict[str, Any] = {
    "MODE": "virtual",
    "domains": {
        "virtual": "https://openapivts.koreainvestment.com:29443",
        "real": "https://openapi.koreainvestment.com:9443",
    },
    "api": {
        "throttle_sec": {"virtual": 0.6, "real": 0.07},
        "max_retries": 3,
        "backoff_base_sec": 1.0,
        "timeout_sec": 10,
        "token_cache_file": "token_cache.json",
        "token_refresh_margin_sec": 3600,
    },
    "watchlist": [],
    "strategy": strategy_defaults(),
    "risk": reference_risk(),
    "market": {"open_time": "09:00", "close_time": "15:20", "exchange_close_time": "15:30", "report_time": "15:40",
               "extra_holidays": []},
    "loop": {"interval_sec": 10, "idle_interval_sec": 60, "entry_scan_sec": 60, "scan_budget_sec": 15},
    "paths": {"log_dir": "logs", "db_file": "trades.db", "report_dir": "reports"},
    "document": {"dir": "journal", "retention_days": 7, "refresh_sec": 300},
    "ai": {"enabled": False, "provider": "auto", "claude_cli_model": "", "codex_cli_model": "", "schedule": ["08:35"], "claude_model": "claude-opus-5-5", "claude_effort": "medium",
           "openai_model": "gpt-6-astra", "max_searches": 8, "timeout_sec": 300, "min_confidence": 0.6,
           "max_new_candidates": 3, "exit_on_consensus_negative": True, "active_buy": False,
           "buy_confidence": 0.7, "accuracy_feedback": True, "accuracy_lookback_days": 30, "accuracy_min_samples": 10,
           "accuracy_min_rate": 0.45},
    # 실시간 시세(웹소켓, 시세 전용) / 전자공시(DART)
    "realtime": {"enabled": True, "url": "ws://ops.koreainvestment.com:21000", "max_codes": 40, "stale_sec": 15,
                 "fast_exit": True},
    "dart": {"enabled": True, "refresh_sec": 180, "lookback_days": 4, "max_pages": 40, "block_negative": True,
             "exit_on_severe": True},
    "backtest": {"initial_cash": 10_000_000, "fee_pct": 0.015, "sell_tax_pct": 0.20, "slippage_pct": 0.05},
    # 수동 주문 도구(order_cli.py) 전용: NXT(대체거래소) / 미국 주식. 기본은 모두 꺼짐. 자동매매 루프와 무관.
    "nxt": {"enabled": False, "route": "NXT", "sessions": ["pre", "main", "after"], "max_order_krw": 1_000_000,
            "price_band_pct": 5.0},
    "us": {"enabled": False, "exchanges": ["NASD", "NYSE", "AMEX"], "sessions": ["regular"], "max_order_usd": 1000,
           "price_band_pct": 5.0, "symbols": []},
    # 매매 데이터 기반 진입 필터 (trade_insights.py): 시장 수급 + 우리 봇의 과거 매매 기록 학습
    "insights": {"enabled": True, "flow_enabled": True, "flow_days": 3, "flow_block_dual_sell": True,
                 "min_strength": 100, "learn_lookback_days": 30, "code_loss_streak": 2, "code_cooldown_days": 5,
                 "daily_loss_streak": 3, "kind_min_trades": 5, "kind_min_profit_factor": 0.8,
                 "market_enabled": True, "market_indexes": ["0001", "1001"], "market_block_drop_pct": 2.0,
                 "market_half_drop_pct": 1.0, "market_ma_days": 20, "market_below_ma_factor": 0.7,
                 "market_refresh_sec": 120, "upper_limit_buffer_pct": 3.0, "max_day_gain_pct": 15.0},
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def as_bool(value: Any, name: str) -> bool:
    """엄격한 불리언 변환. bool("false") == True 같은 실수를 막는다."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise ConfigError(f"{name} 는 true 또는 false 여야 합니다: {value!r}")


def normalize_watchlist(value: Any) -> list[str]:
    """종목코드 목록 검증. 반드시 YAML 리스트 + 따옴표로 감싼 6자리 문자열이어야 한다.
    (따옴표 없는 000660 은 YAML 에서 8진수 432 로 해석되므로 숫자 입력은 거절)"""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ConfigError(f"watchlist 는 목록(- \"005930\" 형식)이어야 합니다: {value!r}")
    out: list[str] = []
    for code in value:
        if not isinstance(code, str):
            raise ConfigError(f"종목코드는 따옴표로 감싼 문자열이어야 합니다(예: \"000660\"): {code!r}")
        code = code.strip()
        if not re.fullmatch(r"\d{6}", code):
            raise ConfigError(f"종목코드는 6자리 숫자여야 합니다: {code!r}")
        if code not in out:
            out.append(code)
    return out


def _num(section: dict[str, Any], key: str, name: str, lo: float, hi: float, *, integer: bool = False,
         lo_open: bool = False) -> float:
    """숫자 설정 검증: 숫자형 + 유한값 + 범위. 모든 오류를 ConfigError 로 통일."""
    v = section.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ConfigError(f"{name} 는 숫자여야 합니다: {v!r}")
    if not math.isfinite(v):
        raise ConfigError(f"{name} 값이 유효하지 않습니다: {v!r}")
    if integer and int(v) != v:
        raise ConfigError(f"{name} 는 정수여야 합니다: {v!r}")
    if (v <= lo if lo_open else v < lo) or v > hi:
        raise ConfigError(f"{name} 범위 오류: {v!r} (허용 {'(' if lo_open else '['}{lo}, {hi}])")
    return float(v)


def validate_config(raw: dict[str, Any]) -> None:
    mode = str(raw.get("MODE", "")).strip().lower()
    if mode not in VALID_MODES:
        raise ConfigError(f"MODE 는 'virtual' 또는 'real' 이어야 합니다: {raw.get('MODE')!r}")
    for sec in ("domains", "api", "strategy", "risk", "market", "loop", "paths", "backtest", "document", "ai", "insights", "realtime", "dart"):
        if not isinstance(raw.get(sec), dict):
            raise ConfigError(f"{sec} 섹션은 key: value 형식이어야 합니다.")
    if not isinstance(raw["api"].get("throttle_sec"), dict):
        raise ConfigError("api.throttle_sec 는 virtual/real 하위 항목이 필요합니다.")
    from kis_api import validate_base_url  # 지연 import (kis_api 는 config 를 import 하지 않음 → 순환 없음)

    for m in VALID_MODES:
        try:
            validate_base_url(str(raw["domains"].get(m, "")), m)
        except ValueError as exc:
            raise ConfigError(f"domains.{m}: {exc}") from exc

    s, r, api, mk, lp, bt = (raw[k] for k in ("strategy", "risk", "api", "market", "loop", "backtest"))
    paper = r.get('paper_validation', {'enabled': False})
    if (not isinstance(paper, dict) or set(paper) != {'enabled'}
            or type(paper.get('enabled')) is not bool):
        raise ConfigError('risk.paper_validation requires only a boolean enabled flag')
    if paper['enabled'] and mode != 'virtual':
        raise ConfigError('Paper validation cannot be enabled in live mode')
    if type(s.get("bounded_entry_orders")) is not bool:
        raise ConfigError("strategy.bounded_entry_orders must be a boolean")
    if mode == "real" and (r.get("manage_external_holdings") is not False or not s["bounded_entry_orders"]):
        raise ConfigError("Live profile requires isolated holdings and bounded entry")
    s["max_breakout_extension_pct"] = _num(s, "max_breakout_extension_pct", "strategy.max_breakout_extension_pct", 0, 100)
    if mode == "real" and not 0 < s["max_breakout_extension_pct"] <= 1:
        raise ConfigError("Missing or unsafe breakout ceiling")
    # 전략
    ma_s = _num(s, "ma_short", "strategy.ma_short", 1, 250, integer=True)
    ma_l = _num(s, "ma_long", "strategy.ma_long", 2, 250, integer=True)
    if ma_s >= ma_l:
        raise ConfigError("strategy.ma_short < strategy.ma_long 이어야 합니다.")
    _num(s, "momentum_ma", "strategy.momentum_ma", 2, 250, integer=True)
    tp_ma = _num(s, "trend_price_ma", "strategy.trend_price_ma", 0, 250, integer=True)
    if tp_ma == 1:
        raise ConfigError("strategy.trend_price_ma 는 0(사용 안 함) 또는 2 이상이어야 합니다.")
    _num(s, "k", "strategy.k", 0, 2, lo_open=True)
    _num(s, "volume_avg_days", "strategy.volume_avg_days", 1, 60, integer=True)
    _num(s, "volume_ratio", "strategy.volume_ratio", 0, 100, lo_open=True)
    _num(s, "rsi_period", "strategy.rsi_period", 2, 100, integer=True)
    if _num(s, "rsi_min", "strategy.rsi_min", 0, 100) >= _num(s, "rsi_max", "strategy.rsi_max", 0, 100):
        raise ConfigError("strategy.rsi_min < strategy.rsi_max 이어야 합니다.")
    _num(s, "take_profit_pct", "strategy.take_profit_pct", 0, 100, lo_open=True)
    _num(s, "take_profit_ratio", "strategy.take_profit_ratio", 0, 1, lo_open=True)
    _num(s, "trailing_stop_pct", "strategy.trailing_stop_pct", 0, 50, lo_open=True)
    _num(s, "stop_loss_pct", "strategy.stop_loss_pct", 0, 50, lo_open=True)
    _num(s, "max_entries_per_code_per_day", "strategy.max_entries_per_code_per_day", 0, 100, integer=True)
    # 리스크
    _num(r, "daily_loss_limit_pct", "risk.daily_loss_limit_pct", 0, 100, lo_open=True)
    _num(r, "max_position_pct", "risk.max_position_pct", 0, 100, lo_open=True)
    _num(r, "max_positions", "risk.max_positions", 1, 100, integer=True)
    _num(r, "fee_buffer_pct", "risk.fee_buffer_pct", 0, 10)
    _num(r, "order_timeout_sec", "risk.order_timeout_sec", 10, 3600)
    if r.get('capital_protection',{}).get('enabled'):
        from capital_guard import validate as validate_capital
        try:
            validate_capital(r['capital_protection'])
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
    # API
    _num(api, "max_retries", "api.max_retries", 0, 3, integer=True)
    _num(api, "backoff_base_sec", "api.backoff_base_sec", 0, 60)
    _num(api, "timeout_sec", "api.timeout_sec", 1, 120)
    _num(api, "token_refresh_margin_sec", "api.token_refresh_margin_sec", 0, 43200)
    _num(api["throttle_sec"], "virtual", "api.throttle_sec.virtual(모의 호출한도)", 0.5, 10)
    _num(api["throttle_sec"], "real", "api.throttle_sec.real", 0.05, 10)
    # 루프 / 백테스트
    _num(lp, "interval_sec", "loop.interval_sec", 1, 3600)
    _num(lp, "idle_interval_sec", "loop.idle_interval_sec", 1, 3600)
    _num(lp, "entry_scan_sec", "loop.entry_scan_sec", 0, 3600)
    _num(lp, "scan_budget_sec", "loop.scan_budget_sec", 1, 600)
    for key in ("log_dir", "db_file", "report_dir"):
        v = raw["paths"].get(key)
        if not isinstance(v, str) or not v.strip():
            raise ConfigError(f"paths.{key} 에 파일/폴더 경로를 문자열로 지정하세요: {v!r}")
    if not isinstance(raw["api"].get("token_cache_file"), str) or not raw["api"]["token_cache_file"].strip():
        raise ConfigError("api.token_cache_file 에 파일 경로를 문자열로 지정하세요.")
    xc = parse_hhmm(raw["market"].get("exchange_close_time", "15:30"))
    if xc < parse_hhmm(raw["market"]["close_time"]):
        raise ConfigError("market.exchange_close_time(거래소 마감) 은 close_time(봇 주문 중단) 이후여야 합니다.")
    doc = raw["document"]
    if not isinstance(doc.get("dir"), str) or not doc["dir"].strip():
        raise ConfigError("document.dir 에 매매일지 저장 폴더 경로를 문자열로 지정하세요.")
    _num(doc, "retention_days", "document.retention_days", 0, 3650, integer=True)
    _num(doc, "refresh_sec", "document.refresh_sec", 10, 3600)
    ai = raw["ai"]
    sched = ai.get("schedule")
    if not isinstance(sched, list) or not sched:
        raise ConfigError('ai.schedule 은 ["08:35", "11:30"] 같은 시각 목록이어야 합니다.')
    # "8:35" 같은 입력을 "08:35" 로 정규화 (문자열 비교로 시각을 판단하는 곳이 있어도 안전하도록)
    ai["schedule"] = sorted({parse_hhmm(t_).strftime("%H:%M") for t_ in sched})
    for key in ("claude_model", "openai_model"):
        if not isinstance(ai.get(key), str) or not ai[key].strip():
            raise ConfigError(f"ai.{key} 에 모델 이름을 문자열로 지정하세요.")
    if ai.get("provider") not in ("auto", "api", "cli"):
        raise ConfigError("ai.provider 는 auto / api / cli 중 하나여야 합니다.")
    for key in ("claude_cli_model", "codex_cli_model"):
        if not isinstance(ai.get(key) or "", str):
            raise ConfigError(f"ai.{key} 는 문자열이어야 합니다.")
    if ai.get("claude_effort") not in ("low", "medium", "high", "xhigh", "max"):
        raise ConfigError("ai.claude_effort 는 low/medium/high/xhigh/max 중 하나여야 합니다.")
    _num(ai, "max_searches", "ai.max_searches", 1, 30, integer=True)
    _num(ai, "timeout_sec", "ai.timeout_sec", 30, 1800)
    _num(ai, "min_confidence", "ai.min_confidence", 0, 1)
    _num(ai, "max_new_candidates", "ai.max_new_candidates", 0, 10, integer=True)
    _num(ai, "buy_confidence", "ai.buy_confidence", 0, 1)
    _num(ai, "accuracy_lookback_days", "ai.accuracy_lookback_days", 5, 365, integer=True)
    _num(ai, "accuracy_min_samples", "ai.accuracy_min_samples", 1, 1000, integer=True)
    _num(ai, "accuracy_min_rate", "ai.accuracy_min_rate", 0, 1)
    rt = raw["realtime"]
    from realtime import validate_ws_url  # 지연 import (순환 방지)
    try:
        validate_ws_url(str(rt.get("url", "")))
    except ValueError as exc:
        raise ConfigError(f"realtime.url: {exc}") from exc
    _num(rt, "max_codes", "realtime.max_codes", 1, 41, integer=True)
    _num(rt, "stale_sec", "realtime.stale_sec", 1, 300)
    dc = raw["dart"]
    _num(dc, "refresh_sec", "dart.refresh_sec", 60, 3600)
    _num(dc, "lookback_days", "dart.lookback_days", 1, 30, integer=True)
    _num(dc, "max_pages", "dart.max_pages", 1, 100, integer=True)
    ins = raw["insights"]
    _num(ins, "flow_days", "insights.flow_days", 1, 20, integer=True)
    _num(ins, "min_strength", "insights.min_strength", 0, 500)
    _num(ins, "learn_lookback_days", "insights.learn_lookback_days", 1, 365, integer=True)
    _num(ins, "code_loss_streak", "insights.code_loss_streak", 0, 20, integer=True)
    _num(ins, "code_cooldown_days", "insights.code_cooldown_days", 0, 60, integer=True)
    _num(ins, "daily_loss_streak", "insights.daily_loss_streak", 0, 20, integer=True)
    _num(ins, "kind_min_trades", "insights.kind_min_trades", 1, 1000, integer=True)
    _num(ins, "kind_min_profit_factor", "insights.kind_min_profit_factor", 0, 10)
    idx = ins.get("market_indexes")
    if not isinstance(idx, list) or not all(isinstance(x, str) and re.fullmatch(r"\d{4}", x) for x in idx):
        raise ConfigError('insights.market_indexes 는 ["0001", "1001"] 처럼 따옴표로 감싼 4자리 지수코드 목록이어야 합니다.')
    half = _num(ins, "market_half_drop_pct", "insights.market_half_drop_pct", 0, 30, lo_open=True)
    if _num(ins, "market_block_drop_pct", "insights.market_block_drop_pct", 0, 30, lo_open=True) < half:
        raise ConfigError("insights.market_block_drop_pct 는 market_half_drop_pct 이상이어야 합니다.")
    _num(ins, "market_ma_days", "insights.market_ma_days", 2, 120, integer=True)
    _num(ins, "market_below_ma_factor", "insights.market_below_ma_factor", 0, 1)
    _num(ins, "market_refresh_sec", "insights.market_refresh_sec", 10, 3600)
    _num(ins, "upper_limit_buffer_pct", "insights.upper_limit_buffer_pct", 0, 30)
    _num(ins, "max_day_gain_pct", "insights.max_day_gain_pct", 0, 30)
    _num(bt, "initial_cash", "backtest.initial_cash", 0, 1e13, lo_open=True)
    for key in ("fee_pct", "sell_tax_pct", "slippage_pct"):
        _num(bt, key, f"backtest.{key}", 0, 10)
    # 시각
    t = {k: parse_hhmm(s[k]) for k in ("force_exit_time", "entry_start_time", "entry_end_time")}
    m = {k: parse_hhmm(mk[k]) for k in ("open_time", "close_time", "report_time")}
    if m["open_time"] < time(9) or m["close_time"] > time(15, 20):
        raise ConfigError("자동매매 루프의 주문 경로는 국내 정규장 09:00~15:20만 지원합니다. "
                          "NXT 프리/애프터마켓·미국 주식은 수동 주문 도구(order_cli.py)와 nxt/us 설정을 사용하세요.")
    _validate_ext_orders(raw)
    if m["open_time"] >= m["close_time"]:
        raise ConfigError("market.open_time < market.close_time 이어야 합니다.")
    if not (m["open_time"] <= t["entry_start_time"] < t["entry_end_time"] <= m["close_time"]):
        raise ConfigError("open_time <= entry_start_time < entry_end_time <= close_time 이어야 합니다.")
    if not (m["open_time"] < t["force_exit_time"] < m["close_time"]):
        raise ConfigError("strategy.force_exit_time 은 장중(open_time~close_time 사이)이어야 합니다.")
    if m["report_time"] < m["close_time"]:
        raise ConfigError("market.report_time 은 close_time 이후여야 합니다.")
    if not isinstance(mk.get("extra_holidays") or [], list):
        raise ConfigError("market.extra_holidays 는 목록이어야 합니다.")
    for d in mk.get("extra_holidays") or []:
        try:
            datetime.strptime(str(d), "%Y-%m-%d")
        except ValueError as exc:
            raise ConfigError(f"extra_holidays 날짜 형식은 YYYY-MM-DD: {d!r}") from exc


NXT_SESSIONS = ("pre", "main", "after")
US_SESSIONS = ("overnight", "pre_market", "regular", "after_market")
US_EXCHANGE_CODES = ("NASD", "NYSE", "AMEX")


def _str_list(section: dict[str, Any], key: str, name: str, allowed: tuple[str, ...] | None = None,
              *, allow_empty: bool = False) -> list[str]:
    v = section.get(key)
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v) or (not v and not allow_empty):
        raise ConfigError(f"{name} 는 문자열 목록이어야 합니다: {v!r}")
    if allowed is not None and any(x not in allowed for x in v):
        raise ConfigError(f"{name} 허용값: {', '.join(allowed)} (입력: {v!r})")
    return v


def _validate_ext_orders(raw: dict[str, Any]) -> None:
    """nxt / us 섹션(수동 주문 도구 전용) 검증. 섹션이 없으면 기본값(꺼짐)으로 채운다."""
    for sec in ("nxt", "us"):
        if raw.get(sec) is None:
            raw[sec] = dict(DEFAULTS[sec])
        if not isinstance(raw[sec], dict):
            raise ConfigError(f"{sec} 섹션은 key: value 형식이어야 합니다.")
        raw[sec] = {**DEFAULTS[sec], **raw[sec]}
        raw[sec]["enabled"] = as_bool(raw[sec].get("enabled"), f"{sec}.enabled")
        _num(raw[sec], "price_band_pct", f"{sec}.price_band_pct", 0, 30, lo_open=True)
    nxt, us = raw["nxt"], raw["us"]
    if nxt.get("route") not in ("NXT", "SOR"):
        raise ConfigError(f"nxt.route 는 NXT 또는 SOR 여야 합니다: {nxt.get('route')!r}")
    _str_list(nxt, "sessions", "nxt.sessions", NXT_SESSIONS)
    _num(nxt, "max_order_krw", "nxt.max_order_krw", 0, 1e11, lo_open=True)
    _str_list(us, "exchanges", "us.exchanges", US_EXCHANGE_CODES)
    _str_list(us, "sessions", "us.sessions", US_SESSIONS)
    _num(us, "max_order_usd", "us.max_order_usd", 0, 1e8, lo_open=True)
    syms = _str_list(us, "symbols", "us.symbols", allow_empty=True)
    if any(not re.fullmatch(r"[A-Z][A-Z0-9./-]{0,11}", s) for s in syms):
        raise ConfigError(f"us.symbols 는 대문자 심볼 목록이어야 합니다(예: [\"AAPL\", \"MSFT\"]): {syms!r}")
    if nxt["enabled"] and str(raw.get("MODE", "")).strip().lower() != "real":
        raise ConfigError("nxt.enabled: true 는 실전투자(MODE: real)에서만 가능합니다. 모의투자 서버는 NXT 주문을 지원하지 않습니다.")


def load_config(path: str | Path | None = None) -> AppConfig:
    cfg_path = Path(path) if path else BASE_DIR / "config.yaml"
    if not cfg_path.exists():
        raise ConfigError(f"설정 파일이 없습니다: {cfg_path}")
    try:
        with open(cfg_path, encoding="utf-8") as f:
            loaded = yaml.safe_load(f) or {}
    except UnicodeDecodeError as exc:
        raise ConfigError(f"config.yaml 은 UTF-8 로 저장해야 합니다: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"config.yaml 문법 오류 (들여쓰기/따옴표 확인): {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"설정 파일을 읽을 수 없습니다: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ConfigError("config.yaml 최상위는 key: value 형식이어야 합니다.")
    raw = _deep_merge(DEFAULTS, loaded)
    for sec in ("domains", "api", "strategy", "risk", "market", "loop", "paths", "backtest", "document", "ai", "insights", "realtime", "dart"):
        if not isinstance(raw.get(sec), dict):
            raise ConfigError(f"{sec} 섹션은 key: value 형식이어야 합니다.")
    raw["watchlist"] = normalize_watchlist(raw.get("watchlist"))
    raw["strategy"]["allow_overnight"] = as_bool(raw["strategy"].get("allow_overnight"), "strategy.allow_overnight")
    raw["ai"]["enabled"] = as_bool(raw["ai"].get("enabled"), "ai.enabled")
    raw["ai"]["active_buy"] = as_bool(raw["ai"].get("active_buy"), "ai.active_buy")
    raw["strategy"]["volume_time_adjust"] = as_bool(raw["strategy"].get("volume_time_adjust"),
                                                    "strategy.volume_time_adjust")
    raw["ai"]["exit_on_consensus_negative"] = as_bool(raw["ai"].get("exit_on_consensus_negative"),
                                                      "ai.exit_on_consensus_negative")
    raw["risk"]["manage_external_holdings"] = as_bool(raw["risk"].get("manage_external_holdings"),
                                                      "risk.manage_external_holdings")
    for sec_, keys_ in (("realtime", ("enabled", "fast_exit")), ("dart", ("enabled", "block_negative", "exit_on_severe")),
                        ("ai", ("accuracy_feedback",))):
        for key in keys_:
            raw[sec_][key] = as_bool(raw[sec_].get(key), f"{sec_}.{key}")
    for key in ("enabled", "flow_enabled", "flow_block_dual_sell", "market_enabled"):
        raw["insights"][key] = as_bool(raw["insights"].get(key), f"insights.{key}")
    validate_config(raw)
    raw["MODE"] = str(raw["MODE"]).strip().lower()
    return AppConfig(mode=raw["MODE"], raw=raw, base_dir=cfg_path.resolve().parent)


def load_secrets(env_file: str | Path | None = None, *, require_kis: bool = True) -> Secrets:
    env_path = Path(env_file) if env_file else BASE_DIR / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)

    def get(name: str) -> str:
        return (os.getenv(name) or "").strip()

    secrets = Secrets(
        app_key=get("KIS_APP_KEY"),
        app_secret=get("KIS_APP_SECRET"),
        account_no=get("KIS_ACCOUNT_NO").replace("-", ""),
        account_prdt_cd=get("KIS_ACCOUNT_PRDT_CD") or "01",
        anthropic_key=get("ANTHROPIC_API_KEY"),
        openai_key=get("OPENAI_API_KEY"),
        dart_key=get("DART_API_KEY"),
    )
    if require_kis:
        missing = [n for n, v in (("KIS_APP_KEY", secrets.app_key), ("KIS_APP_SECRET", secrets.app_secret),
                                  ("KIS_ACCOUNT_NO", secrets.account_no)) if not v]
        if missing:
            raise ConfigError(f".env 에 필수 값이 비어 있습니다: {', '.join(missing)} (.env.example 참고)")
        if not re.fullmatch(r"\d{8}", secrets.account_no):
            raise ConfigError("KIS_ACCOUNT_NO 는 계좌번호 앞 8자리 숫자여야 합니다.")
        if not re.fullmatch(r"\d{2}", secrets.account_prdt_cd):
            raise ConfigError("KIS_ACCOUNT_PRDT_CD 는 2자리 숫자여야 합니다(보통 01).")
    return secrets


def confirm_real_mode(
    config: AppConfig,
    input_func: Callable[[str], str] = input,
    is_interactive: Callable[[], bool] | None = None,
) -> bool:
    """MODE 가 real 이면 이중 확인. 모의투자는 바로 True."""
    if not config.is_real:
        return True
    interactive = is_interactive() if is_interactive else sys.stdin.isatty()
    banner = (
        "\n" + "!" * 70 + "\n"
        "  [경고] MODE = \"real\" : 실전투자 서버에 연결합니다.\n"
        "  실제 계좌의 실제 돈으로 주문이 체결됩니다. 손실은 전적으로 본인 책임입니다.\n"
        f"  서버: {config.domain}\n" + "!" * 70
    )
    print(banner)
    if not interactive:
        print("대화형 터미널이 아니므로 실전 모드 확인을 할 수 없어 종료합니다.")
        return False
    try:
        first = input_func("1차 확인: 실전 매매를 진행하려면 'REAL' 을 입력하세요: ").strip()
        if first != "REAL":
            print("확인 실패. 종료합니다.")
            return False
        second = input_func("2차 확인: 정말로 실전 계좌로 자동매매를 시작합니까? (YES/no): ").strip()
        if second != "YES":
            print("확인 실패. 종료합니다.")
            return False
    except (EOFError, KeyboardInterrupt):
        print("\n입력이 중단되어 종료합니다.")
        return False
    return True


def load_domestic_runtime(path=None):
    return enforce_domestic_runtime(load_config(path))


def enforce_domestic_runtime(cfg):
    if cfg.is_real:
        raise ConfigError("Unapproved runtime candidate: live execution is disabled pending acceptance review.")
    try:
        for section in ("insights", "dart", "realtime"):
            if cfg.raw[section] != DEFAULTS[section]:
                raise ValueError("Unreviewed " + section + " settings")
        apply_profile(cfg)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    return cfg
