"""Cost-aware paper capital controls. Limits are triggers, not guaranteed losses."""
import math
import json


def validate(policy):
    if policy.get('peak_scope','historical') not in ('historical','policy_start'):
        raise ValueError('Invalid drawdown baseline scope')
    for key in ('daily_target_pct','drawdown_target_pct','reserve_pct','buy_fee_pct',
                'sell_fee_pct','sell_tax_pct','slippage_each_side_pct','stop_loss_pct','min_net_target_pct'):
        value=policy.get(key)
        if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or value<0:
            raise ValueError('Invalid capital protection parameter: '+key)
    if not 0 < policy['reserve_pct'] < min(policy['daily_target_pct'],policy['drawdown_target_pct']) <= 100:
        raise ValueError('Reserve must be positive and smaller than loss targets')
    if not 0 < policy['stop_loss_pct'] < 100:
        raise ValueError('Invalid stop loss assumption')
    if policy['buy_fee_pct']+policy['slippage_each_side_pct']>=100 or policy['sell_fee_pct']+policy['sell_tax_pct']+policy['slippage_each_side_pct']>=100:
        raise ValueError('Invalid cost assumptions')
    if type(policy.get('max_entries_per_day')) is not int or policy['max_entries_per_day']<1:
        raise ValueError('Invalid daily entry cap')


class CapitalGuard:
    PEAK='capital_peak_v1'
    HALT='capital_drawdown_halt_v1'
    def __init__(self, policy, recorder):
        validate(policy)
        self.p=policy
        self.scope=policy.get('peak_scope','historical')
        if self.scope=='policy_start':
            self.PEAK='capital_policy_start_peak_v1'
            self.HALT='capital_policy_start_halt_v1'
        self.db=recorder
        self.latest_equity=None
        self.peak=None

    @property
    def round_trip_cost_pct(self):
        p=self.p
        return p['buy_fee_pct']+p['sell_fee_pct']+p['sell_tax_pct']+2*p['slippage_each_side_pct']

    def observe(self, day, equity):
        if not math.isfinite(equity) or equity<=0:
            self.latest_equity=None
            raise ValueError('Invalid account equity; new entries blocked')
        policy_text=json.dumps(self.p,sort_keys=True)
        if self.db.get_meta('capital_policy_v1') != policy_text:
            self.db.set_meta('capital_policy_v1',policy_text)
        self.day=day
        self.latest_equity=equity
        saved=self.db.get_meta(self.PEAK)
        if saved is None:
            rows=self.db._query('SELECT MAX(total_equity) AS peak FROM balances WHERE total_equity>0')
            peak=max(equity,float(rows[0]['peak'] or equity)) if self.scope=='historical' else equity
            self.db.set_meta('capital_baseline_scope_v1',self.scope)
            self.db.set_meta('capital_baseline_date_v1',day)
        else:
            peak=float(saved)
            if not math.isfinite(peak) or peak<=0:
                raise ValueError('Invalid persisted capital peak')
            peak=max(peak,equity)
        self.peak=peak
        if saved is None or peak>float(saved):
            self.db.set_meta(self.PEAK,str(peak))
        dd_trigger=self.p['drawdown_target_pct']-self.p['reserve_pct']
        if self.db.get_meta(self.HALT) or equity <= peak*(1-dd_trigger/100)+1e-6:
            reason=f'Account drawdown protection: trigger {dd_trigger:.2f}%, target {self.p["drawdown_target_pct"]:.2f}%'
            self.db.set_meta(self.HALT,reason)
            self.db.set_kill_switch(day,reason)
            return reason
        start=self.db.get_daily_state(day).get('start_equity')
        trigger=self.p['daily_target_pct']-self.p['reserve_pct']
        if start and equity<=float(start)*(1-trigger/100)+1e-6:
            reason=f'Daily loss protection: trigger {trigger:.2f}%, target {self.p["daily_target_pct"]:.2f}%'
            self.db.set_kill_switch(day,reason)
            return reason
        return None

    def allow_entry(self, day, gross_target_pct, *, is_real=False, exclude_order_id=None):
        if self.latest_equity is None or self.db.get_meta(self.HALT):
            return False,'Capital observation unavailable or persistent halt'
        if is_real and self.p.get('broker_rates_verified') is not True:
            return False,'Live broker fees/taxes not verified'
        count=self.db._query("SELECT COUNT(*) AS n FROM orders WHERE trade_date=? AND side='BUY' AND status!='REJECTED' AND id!=?",(day,exclude_order_id or -1))[0]['n']
        if count>=self.p['max_entries_per_day']:
            return False,'Daily entry count cap (turnover control)'
        buy=self.p['buy_fee_pct']+self.p['slippage_each_side_pct']
        sell=self.p['sell_fee_pct']+self.p['sell_tax_pct']+self.p['slippage_each_side_pct']
        net=((1+gross_target_pct/100)*(1-sell/100)/(1+buy/100)-1)*100
        if not math.isfinite(net) or net<self.p['min_net_target_pct']:
            return False,'Profit target insufficient after assumed costs (not a forecast)'
        return True,'cost target checked; profit not guaranteed'

    def position_budget(self, day, equity, max_positions):
        if self.latest_equity is None or self.peak is None:
            return 0.0
        start=float(self.db.get_daily_state(day).get('start_equity') or equity)
        floor=max(start*(1-(self.p['daily_target_pct']-self.p['reserve_pct'])/100),
                  self.peak*(1-(self.p['drawdown_target_pct']-self.p['reserve_pct'])/100))
        headroom=max(0,equity-floor)
        # Divide remaining account risk among all slots, including held positions.
        # Stop gaps and correlated losses can still exceed this planning budget.
        risk_pct=self.p['stop_loss_pct']+self.round_trip_cost_pct
        return headroom/(risk_pct/100)/max_positions
