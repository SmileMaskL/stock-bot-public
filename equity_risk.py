"""Read-only sampled equity diagnostics, never risk approval or a live signal."""
from datetime import date, datetime
import math


def equity_risk(rows, *, start_date, as_of):
    start, end = date.fromisoformat(start_date), date.fromisoformat(as_of)
    samples=[]
    invalid=0
    for row in rows:
        try:
            day=datetime.strptime(row['trade_date'],'%Y%m%d').date()
            if not start <= day <= end:
                continue
            stamp=datetime.fromisoformat(row['ts'])
            value=row['total_equity']
            if (stamp.tzinfo is None or isinstance(value,bool) or
                not isinstance(value,(int,float)) or not math.isfinite(value) or value<=0):
                raise ValueError('Invalid equity sample')
            samples.append((stamp,day,float(value)))
        except (KeyError,TypeError,ValueError,OverflowError):
            invalid+=1
    samples.sort(key=lambda r:r[0])
    peak=worst=0.0
    max_gap=0.0
    for i,(stamp,day,value) in enumerate(samples):
        peak=max(peak,value)
        worst=max(worst,(peak-value)/peak*100)
        if i and samples[i-1][1]==day:
            max_gap=max(max_gap,(stamp-samples[i-1][0]).total_seconds())
    sufficient=len(samples)>=2 and invalid==0
    return {'status':'observed_unadjusted' if sufficient else 'invalid_samples' if invalid else 'insufficient_samples',
            'start_date':start_date,'as_of':as_of,'sample_count':len(samples),'invalid_samples':invalid,
            'days_observed':len({r[1] for r in samples}),
            'latest_sample_at':samples[-1][0].isoformat() if samples else None,
            'unadjusted_observed_max_drawdown_pct':round(worst,4) if sufficient else None,
            'max_same_day_sampling_gap_seconds':round(max_gap,2) if len(samples)>=2 else None,
            'cash_flows_verified':False,'loss_tolerance_verified':False,'risk_acceptance_passed':False,
            'limitations':['Sampled marks omit intra-sample drawdowns and session coverage gaps.',
                          'Deposits, withdrawals and account resets are not independently verified.',
                          'This unadjusted diagnostic cannot certify live risk tolerance.']}
