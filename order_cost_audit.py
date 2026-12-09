"""Read-only structural reconciliation of broker cost evidence, never allocation."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal,InvalidOperation,localcontext
import json
from pathlib import Path
import re


MAX_EVIDENCE_BYTES=5_000_000
# Technical decimal/output budget, not a broker fee rate or a cost estimate.
MAX_AMOUNT_DIGITS=128
RECONCILIATION_PRECISION=MAX_AMOUNT_DIGITS*2+16


@dataclass(frozen=True)
class EvidenceInputError:
    code: str


def _unique_object(pairs):
    result={}
    for key,value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON field')
        result[key]=value
    return result


def _invalid_constant(_value):
    raise ValueError('Nonfinite JSON number')


def _valid_scope(value):
    return isinstance(value,str) and bool(value) and value.strip()==value


def _valid_day(day):
    if not isinstance(day,str) or re.fullmatch('[0-9]{8}',day) is None:
        return False
    try:
        datetime.strptime(day,'%Y%m%d')
        return True
    except ValueError:
        return False


def load_evidence(path):
    """Read optional private evidence without hiding an invalid file as absence.

    Financial decimals stay exact, duplicate JSON fields are rejected, and no
    raw file content/path is returned in an error. The caller can still report
    portfolio observations when a cost attachment is unreadable or malformed.
    """
    try:
        with Path(path).open('rb') as stream:
            raw=stream.read(MAX_EVIDENCE_BYTES+1)
        return parse_evidence(raw)
    except OSError:
        return EvidenceInputError('cost_evidence_file_unreadable')


def parse_evidence(raw):
    """Shared bounded parser for private files and encrypted archive members."""
    try:
        if len(raw)>MAX_EVIDENCE_BYTES:
            return EvidenceInputError('cost_evidence_file_too_large')
        parsed=json.loads(raw.decode('utf-8-sig'),parse_float=str,
                          parse_constant=_invalid_constant,object_pairs_hook=_unique_object)
        return parsed if parsed is not None else EvidenceInputError('invalid_cost_evidence_document')
    except (ValueError,UnicodeError,RecursionError):
        return EvidenceInputError('cost_evidence_file_invalid_json')


def _evidence_records(evidence):
    if evidence is None:
        return [],None,[],'absent'
    if isinstance(evidence,EvidenceInputError):
        return [],None,[evidence.code],'invalid'
    if (not isinstance(evidence,dict) or not isinstance(evidence.get('orders'),list)
        or ('schema' in evidence and (type(evidence['schema']) is not int or evidence['schema']!=1))
        or evidence.get('currency','KRW')!='KRW'
        or ('account_scope' in evidence and not _valid_scope(evidence['account_scope']))):
        return [],None,['invalid_cost_evidence_document'],'invalid'
    for row in evidence['orders']:
        if not isinstance(row,dict):
            return [],None,['invalid_cost_evidence_record'],'invalid'
        day=row.get('trade_date')
        try:
            if not _valid_day(day):
                raise ValueError('Invalid trade date')
            if (any(not isinstance(row.get(k),str) or not row[k] or row[k].strip()!=row[k]
                    for k in ('odno','code')) or row.get('side') not in ('BUY','SELL')
                or row.get('currency','KRW')!='KRW'
                or ('account_scope' in row and (not _valid_scope(row['account_scope'])
                    or row['account_scope']!=evidence.get('account_scope')))):
                raise ValueError('Invalid order identity or currency')
            qty=amount(row.get('filled_qty'))
            if qty<=0 or qty!=qty.to_integral_value() or amount(row.get('filled_amount'))<=0:
                raise ValueError('Invalid fill quantity or amount')
            amount(row.get('commission'))
            amount(row.get('tax'))
        except (ValueError,TypeError):
            return [],None,['invalid_cost_evidence_record'],'invalid'
    return evidence['orders'],evidence.get('account_scope'),[],'loaded'


def amount(value):
    if isinstance(value,bool) or value is None: raise ValueError('Invalid amount')
    try: n=Decimal(str(value))
    except InvalidOperation as exc: raise ValueError('Invalid amount') from exc
    if not n.is_finite() or n<0: raise ValueError('Invalid amount')
    integer_digits=max(n.adjusted()+1,1)
    decimal_places=max(-n.as_tuple().exponent,0)
    if integer_digits+decimal_places>MAX_AMOUNT_DIGITS:
        raise ValueError('Amount exceeds supported decimal precision')
    return n


def reconcile(executions, evidence=None, *, account_scope=None, daily_observations=None):
    # The imported decimal may legitimately be more precise than the caller's
    # context. Keep products and accumulated costs exact within the input budget.
    with localcontext() as context:
        context.prec=RECONCILIATION_PRECISION
        context.Emax=RECONCILIATION_PRECISION*2
        context.Emin=-RECONCILIATION_PRECISION*2
        return _reconcile(executions,evidence,account_scope=account_scope,daily_observations=daily_observations)


def _reconcile(executions, evidence=None, *, account_scope=None, daily_observations=None):
    groups={}
    unidentified=0
    invalid_executions=0
    execution_issues=[]
    seen_execution_ids=set()
    for row in executions:
        if not isinstance(row,dict):
            invalid_executions+=1
            execution_issues.append('invalid_execution_record')
            continue
        if not row.get('odno'):
            unidentified+=1
            continue
        try:
            if (not _valid_day(row.get('trade_date')) or row.get('side') not in ('BUY','SELL')
                    or any(not isinstance(row.get(k),str) or not row[k] or row[k].strip()!=row[k]
                           for k in ('odno','code'))):
                raise ValueError('invalid_execution_record')
            if row.get('currency','KRW')!='KRW':
                raise ValueError('execution_currency_mismatch')
            if ('account_scope' in row and (not _valid_scope(row['account_scope'])
                    or not _valid_scope(account_scope) or row['account_scope']!=account_scope)):
                raise ValueError('execution_account_scope_missing_or_mismatch')
            if 'id' in row:
                if type(row['id']) is not int or row['id']<=0:
                    raise ValueError('invalid_execution_record')
                if row['id'] in seen_execution_ids:
                    raise ValueError('duplicate_execution_records')
                seen_execution_ids.add(row['id'])
            qty=amount(row.get('qty')); price=amount(row.get('price'))
            if qty<=0 or qty!=qty.to_integral_value() or price<=0:
                raise ValueError('invalid_execution_record')
        except (ValueError,TypeError) as exc:
            invalid_executions+=1
            code=str(exc)
            execution_issues.append(code if code in ('execution_currency_mismatch',
                'execution_account_scope_missing_or_mismatch','duplicate_execution_records')
                else 'invalid_execution_record')
            continue
        key=(row['trade_date'],row['odno'],row['code'],row['side'])
        g=groups.setdefault(key,{'qty':Decimal(0),'amount':Decimal(0)})
        g['qty']+=qty; g['amount']+=qty*price
    records,evidence_scope,input_issues,input_status=_evidence_records(evidence)
    scope_ok=_valid_scope(account_scope) and _valid_scope(evidence_scope) and evidence_scope==account_scope
    keys=[(r.get('trade_date'),str(r.get('odno','')),r.get('code'),r.get('side')) for r in records]
    duplicate=any(n>1 for n in Counter(keys).values())
    identities={}
    for key in list(groups)+keys:
        identities.setdefault(key[:2],set()).add(key[2:])
    ambiguous={identity for identity,details in identities.items() if len(details)>1}
    matched=set(); issues=list(input_issues)+execution_issues; total=Decimal(0); cost_by_day={}
    if records and not scope_ok: issues.append('account_scope_missing_or_mismatch')
    if duplicate: issues.append('duplicate_cost_records')
    if ambiguous: issues.append('ambiguous_order_identity_requires_broker_context')
    # A rejected partial/duplicate execution must not disappear from a group
    # and make the remaining amount appear fully covered by imported costs.
    if scope_ok and not duplicate and not invalid_executions:
        for key,row in zip(keys,records):
            try:
                if key[:2] in ambiguous:
                    continue
                if key not in groups: raise ValueError('unknown_order')
                g=groups[key]
                if amount(row.get('filled_qty'))!=g['qty']: raise ValueError('quantity_mismatch')
                if amount(row.get('filled_amount'))!=g['amount']: raise ValueError('amount_mismatch')
                commission=amount(row.get('commission')); tax=amount(row.get('tax'))
                total+=commission+tax
                cost_by_day[key[0]]=cost_by_day.get(key[0],Decimal(0))+commission+tax
                matched.add(key)
            except ValueError as exc:
                issues.append(str(exc))
    return {'status':'matched_imported_records' if groups and len(matched)==len(groups) and not issues and not unidentified else 'incomplete',
            'unidentified_execution_rows':unidentified,'orders_with_fills':len(groups),'orders_with_matched_costs':len(matched),
            'invalid_execution_rows':invalid_executions,
            'execution_input_status':'invalid' if invalid_executions else 'loaded',
            'orders_missing_costs':len(groups)-len(matched),
            'ambiguous_order_identities':len(ambiguous),
            'matched_imported_cost_total_krw':format(total,'f') if matched else None,
            'evidence_input_status':input_status,
            'issues':sorted(set(issues)), 'source_authenticity_verified':False,
            'daily_cross_check':daily_cross_check(groups, matched, cost_by_day,
                [] if daily_observations is None else daily_observations, unidentified,
                account_scope=account_scope,invalid_executions=invalid_executions),
            'live_readiness_passed':False,
            'limitations':['Daily aggregate costs are not assigned pro-rata to individual orders.',
                          'Matching an imported record does not authenticate its broker origin.',
                          'Conflicting symbol/side for the same dated order number requires additional broker identity context.',
                          'Invalid execution input blocks cost matching; rejected rows are not silently discarded from coverage.',
                          'Final settlement and account/period coverage require independent review.']}


def daily_cross_check(groups, matched, cost_by_day, observations, unidentified=0, *,
                      account_scope=None, invalid_executions=0):
    """Compare only fully covered days; an intraday match is never settlement proof."""
    results=[]
    valid_observations=isinstance(observations,(list,tuple)) and all(isinstance(row,dict) for row in observations)
    for day in sorted({key[0] for key in groups}):
        keys={key for key in groups if key[0]==day}
        records=[r for r in observations if r.get('trade_date')==day] if valid_observations else []
        result={'trade_date':day,'status':'missing_daily_observation'}
        if unidentified or invalid_executions or not keys.issubset(matched):
            result['status']='incomplete_order_cost_coverage'
        elif not valid_observations:
            result['status']='invalid_daily_observation'
        elif len(records)>1:
            result['status']='ambiguous_daily_observations'
        elif records:
            row=records[0]
            try:
                if row.get('currency','KRW')!='KRW':
                    result['status']='daily_currency_mismatch'
                    results.append(result)
                    continue
                if ('account_scope' in row and (not _valid_scope(row['account_scope'])
                        or not _valid_scope(account_scope) or row['account_scope']!=account_scope)):
                    result['status']='daily_account_scope_missing_or_mismatch'
                    results.append(result)
                    continue
                buy=sum((groups[k]['amount'] for k in keys if k[3]=='BUY'),Decimal(0))
                sell=sum((groups[k]['amount'] for k in keys if k[3]=='SELL'),Decimal(0))
                if any(k[3] not in ('BUY','SELL') for k in keys):
                    raise ValueError('invalid_side')
                reported=amount(row.get('reported_daily_total_cost_krw'))
                result['cost_difference_krw']=format(cost_by_day[day]-reported,'f')
                notional_ok=(buy==amount(row.get('reported_daily_buy_amount_krw')) and
                             sell==amount(row.get('reported_daily_sell_amount_krw')))
                result['status']=('daily_notional_mismatch' if not notional_ok else
                                  'observed_cost_match' if cost_by_day[day]==reported else 'daily_cost_mismatch')
            except ValueError:
                result['status']='invalid_daily_observation'
        results.append(result)
    return {'days':results,'final_settlement_verified':False,
            'all_observed_days_match':bool(results) and all(r['status']=='observed_cost_match' for r in results),
            'warning':'Same-day observations may be provisional or from a different cutoff; never summed or substituted for settled costs.'}
