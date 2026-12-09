"""Synthetic broker cost parsing cannot expand or silently rewrite money."""
from decimal import Decimal,localcontext

import pytest

from broker_costs import daily_costs


@pytest.mark.parametrize('raw',[
    '1e1000000000','1e-1000000000','0e1000000000','0e-1000000000',
    '9'*129,'0.'+'0'*127+'1','0'*10000+'1',10**1000,
    '1e999999999999999999999999','1e-999999999999999999999999',
])
@pytest.mark.parametrize('field', ['thdt_tlex_amt','thdt_buy_amt','thdt_sll_amt'])
def test_extreme_values_are_unknown_without_expanding_output(raw,field):
    summary={'thdt_tlex_amt':'0','thdt_buy_amt':'100','thdt_sll_amt':'200',field:raw}
    before=dict(summary)
    result=daily_costs(summary)
    target={'thdt_tlex_amt':'reported_daily_total_cost_krw',
            'thdt_buy_amt':'reported_daily_buy_amount_krw',
            'thdt_sll_amt':'reported_daily_sell_amount_krw'}[field]
    assert result[target] is None
    assert result['status']==('unavailable' if field=='thdt_tlex_amt' else 'reported_aggregate')
    assert summary==before
    assert len(str(result))<1000


@pytest.mark.parametrize('raw',[
    '1,2',',123','123,','1,,000','1,00,000','1234,567','1.2,3','1,234.5,6',
    '1_000','1 000','1,000e1,0',True,False,None,'','NaN','Infinity','-0.01',{},[],
])
def test_malformed_amounts_are_not_reinterpreted_as_reported_money(raw):
    result=daily_costs({'thdt_tlex_amt':raw})
    assert result['reported_daily_total_cost_krw'] is None
    assert result['status']=='unavailable'


@pytest.mark.parametrize('raw,expected',[
    ('0','0'),(0,'0'),('0.00','0.00'),('1,234.50','1234.50'),
    ('  1,234,567.89  ','1234567.89'),('12,345','12345'),
    ('1.25e2','125'),('1e-4','0.0001'),(Decimal('1.20'),'1.20'),
    ('9'*128,'9'*128),
])
def test_valid_costs_remain_exact_and_never_become_verified_rates(raw,expected):
    with localcontext() as context:
        context.prec=5;context.Emax=1;context.Emin=-1
        result=daily_costs({'thdt_tlex_amt':raw})
    assert result['reported_daily_total_cost_krw']==expected
    assert result['status']=='reported_aggregate'
    assert result['per_order_cost_verified'] is False
    assert result['fee_tax_split_verified'] is False
    assert result['final_settlement_verified'] is False


def test_invalid_cost_field_does_not_discard_other_daily_observations():
    result=daily_costs({'thdt_tlex_amt':'1e1000000000','thdt_buy_amt':'1,234.00','thdt_sll_amt':'0'})
    assert result['reported_daily_total_cost_krw'] is None
    assert result['reported_daily_buy_amount_krw']=='1234.00'
    assert result['reported_daily_sell_amount_krw']=='0'


def synthetic_balance_client(tmp_path,summary,holding_qty='2'):
    from unittest.mock import MagicMock
    from kis_api import KISClient
    client=KISClient(mode='virtual',base_url='https://openapivts.koreainvestment.com:29443',
                     app_key='synthetic-key',app_secret='synthetic-secret',account_no='12345678',
                     token_cache_path=tmp_path/'synthetic-token.json',throttle_sec=0)
    client.request=MagicMock(return_value=({'output1':[
        {'pdno':'000001','prdt_name':'SYNTHETIC ONLY','hldg_qty':holding_qty,'ord_psbl_qty':'2',
         'pchs_avg_pric':'100','prpr':'100'}], 'output2':[summary]},{}))
    return client


def test_malformed_optional_cost_cannot_break_verified_cash_and_holding_query(tmp_path):
    client=synthetic_balance_client(tmp_path,{
        'dnca_tot_amt':'1000','tot_evlu_amt':'1200','thdt_tlex_amt':'1e1000000000',
        'thdt_buy_amt':'200','thdt_sll_amt':'0'})
    balance=client.get_balance()
    assert balance['cash']==1000 and balance['total_equity']==1200
    assert [(h['code'],h['qty']) for h in balance['holdings']]==[('000001',2)]
    assert balance['broker_costs']['status']=='unavailable'
    assert balance['broker_costs']['reported_daily_total_cost_krw'] is None
    assert balance['broker_costs']['reported_daily_buy_amount_krw']=='200'
    client.request.assert_called_once()


@pytest.mark.parametrize('failure',['missing_equity','fractional_holding'])
def test_unavailable_optional_cost_does_not_weaken_mandatory_balance_validation(tmp_path,failure):
    from kis_api import KISAPIError
    summary={'dnca_tot_amt':'1000','tot_evlu_amt':'1200','thdt_tlex_amt':'1e1000000000'}
    if failure=='missing_equity':
        del summary['tot_evlu_amt']
    client=synthetic_balance_client(tmp_path,summary,'1.5' if failure=='fractional_holding' else '2')
    with pytest.raises(KISAPIError):
        client.get_balance()
