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
