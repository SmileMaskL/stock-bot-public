"""Single shared reference for the unapproved domestic simulation and its research limits."""
from strategy import strategy_defaults

MAX_SYMBOLS = 2
MAX_ENTRIES = 2
POSITION_PCT = 5.0
TARGET_PCT = .5
MARGIN_PCT = .15
HALT_PCT = TARGET_PCT - MARGIN_PCT
FEE_PCT = .5
TAX_PCT = .3
SLIP_PCT = .1
BUY_BUFFER = FEE_PCT + SLIP_PCT
SELL_BUFFER = BUY_BUFFER + TAX_PCT
MIN_NET = .3


def reference_risk():
    return dict(daily_loss_limit_pct=TARGET_PCT, max_positions=MAX_SYMBOLS,
                max_position_pct=POSITION_PCT, fee_buffer_pct=BUY_BUFFER,
                manage_external_holdings=False, order_timeout_sec=120,
                capital_protection=dict(
                    enabled=True, peak_scope="historical", daily_target_pct=TARGET_PCT,
                    drawdown_target_pct=TARGET_PCT, reserve_pct=MARGIN_PCT,
                    buy_fee_pct=FEE_PCT, sell_fee_pct=FEE_PCT, sell_tax_pct=TAX_PCT,
                    slippage_each_side_pct=SLIP_PCT, stop_loss_pct=strategy_defaults()["stop_loss_pct"],
                    min_net_target_pct=MIN_NET, max_entries_per_day=MAX_ENTRIES,
                    broker_rates_verified=False, cost_basis="conservative_unverified_assumptions_v1"))


def _same(actual, expected):
    if isinstance(expected, dict):
        return (isinstance(actual, dict) and actual.keys() == expected.keys()
                and all(_same(actual[k], v) for k, v in expected.items()))
    return actual == expected and isinstance(actual, bool) == isinstance(expected, bool)


def check_profile(cfg):
    """Enforce parity before credentials are read. Existing approval checks still apply."""
    risk = {k:v for k,v in cfg.risk.items() if k != "paper_validation"}
    if (cfg.mode != "virtual" or not _same(risk, reference_risk())
            or not _same(cfg.strategy, strategy_defaults())
            or cfg.ai.get("enabled") is not False or cfg.ai.get("active_buy") is not False
            or cfg.raw["us"]["enabled"] is not False or cfg.raw["nxt"]["enabled"] is not False):
        raise ValueError("Unreviewed domestic risk or strategy settings")
    checks = {"dart": ("enabled", "block_negative", "exit_on_severe"),
              "insights": ("enabled", "flow_enabled", "market_enabled", "flow_block_dual_sell"),
              "realtime": ("enabled", "fast_exit")}
    if (any(cfg.raw[name].get(k) is not True for name, fields in checks.items() for k in fields)
            or any(cfg.market[k] != v for k,v in dict(open_time="09:00", close_time="15:20",
                    exchange_close_time="15:30", report_time="15:40").items())):
        raise ValueError("Unreviewed filter or session settings")
    for name, expected in (("news_selection", {"enabled":True}),
                           ("free_news", {"enabled":True, "require_fresh":True})):
        if not _same(cfg.raw.get(name, expected), expected):
            raise ValueError("Unreviewed news settings")


def apply_profile(cfg):
    check_profile(cfg)
    cfg.risk.setdefault("paper_validation", {"enabled":False})
    cfg.raw["news_selection"] = {"enabled":True}
    cfg.raw["free_news"] = {"enabled":True, "require_fresh":True}
    cfg.ai["provider"] = "api"
