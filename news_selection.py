"""Fresh official disclosures rank an existing universe; never order on a headline."""
from datetime import timedelta


def select_candidates(codes, disclosures, now, *, last_ok, macro_pause=''):
    result={'version':'official-disclosure-selection-v1','as_of':now.isoformat(),
            'candidates':[],'excluded':[], 'status':'unavailable',
            'scope':'Existing domestic universe; official macro guard and DART disclosures only'}
    if macro_pause:
        result['reason']=macro_pause
        return result
    if last_ok is None or last_ok.tzinfo is None or not timedelta(0)<=now-last_ok<=timedelta(minutes=15):
        result['reason']='DART collection missing or stale; new entries paused'
        return result
    result['status']='ready'
    today=now.strftime('%Y%m%d')
    since=(now-timedelta(days=1)).strftime('%Y%m%d')
    for code in dict.fromkeys(codes):
        rows=[r for r in disclosures if r.get('stock_code')==code
              and since<=str(r.get('rcept_dt',''))<=today]
        adverse=[r for r in rows if r.get('severity') in ('negative','severe')]
        positive=[r for r in rows if r.get('severity')=='positive']
        if adverse:
            result['excluded'].append({'code':code,'reason':'recent_adverse_disclosure',
                                        'evidence':[r['rcept_no'] for r in adverse]})
        else:
            result['candidates'].append({'code':code,'priority':1 if positive else 0,
                                         'evidence':[r['rcept_no'] for r in positive]})
    result['candidates'].sort(key=lambda r:-r['priority'])
    result['limitations']=['Title classification is not earnings analysis or predicted return.',
                          'No news is neutral, never evidence of positive expected return.',
                          'Risk, cost, technical and liquidity gates remain mandatory.']
    return result
