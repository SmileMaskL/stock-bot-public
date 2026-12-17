"""Optional entry-only guard. Existing exits and ledgers are unaffected.

Not automatically enabled: evaluate out of sample before live paper activation.
"""
import math
from strategy import EntrySignal


def guard_entry(signal, current_price, max_extension_pct=1.0):
    if not math.isfinite(max_extension_pct) or max_extension_pct <= 0:
        raise ValueError('Positive finite extension limit required')
    if not signal.buy:
        return signal
    target = signal.target_price
    if not math.isfinite(current_price) or not math.isfinite(target) or target <= 0 or current_price <= 0:
        return EntrySignal(False, 'Invalid breakout price', target, dict(signal.details))
    extension = (current_price / target - 1) * 100
    if extension > max_extension_pct + 1e-10:
        details = dict(signal.details, breakout_extension_pct=extension)
        return EntrySignal(False, f'Chase entry blocked: {extension:.2f}%', target, details)
    return signal


def recheck_limit(history, sized_price, fresh, params, now, open_time, extension_limit,
                  adjust_volume, *, momentum=False):
    """Re-evaluate a bounded order on the latest information available before submission."""
    from kis_api import krx_tick
    from strategy import evaluate_entry, evaluate_ai_momentum_entry, day_fraction, breakout_target, is_entry_time
    price = fresh["price"]
    if (fresh.get("trading_halt") is not False or not is_entry_time(now, params)
            or any(type(x) not in (int,float) or not math.isfinite(x) or x <= 0
                   for x in (price, sized_price, fresh["open"], fresh["volume"]))
            or price > sized_price):
        return None, None, "주문 직전 가격 상승/거래정지로 보류"
    evaluate = evaluate_ai_momentum_entry if momentum else evaluate_entry
    fraction = day_fraction(now, open_time) if adjust_volume else None
    sig = evaluate(history, fresh["open"], price, fresh["volume"], params, fraction)
    if not sig.buy:
        return sig, None, "주문 직전 신호 소멸"
    target = breakout_target(fresh["open"], float(history[-1]["high"]), float(history[-1]["low"]), params.k)
    if extension_limit > 0 and not guard_entry(EntrySignal(True,"",target,{}),price,extension_limit).buy:
        return sig, None, "주문 직전 추격 제한"
    tick = krx_tick(price)
    limit = math.floor(price / tick) * tick
    if limit <= 0 or (not momentum and limit < sig.target_price):
        return sig, None, "호가단위 내 유효 진입가 없음"
    return sig, limit, ""
