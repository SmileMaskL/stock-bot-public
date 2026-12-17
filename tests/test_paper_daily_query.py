"""Official paper query route, explicit KRX scope, and continued pagination."""
from unittest.mock import MagicMock
import pytest
from test_bot import make_client,FakeResp,token_resp
from kis_api import KISAPIError,_req_num


def detail(odno,side,qty,filled,remaining):
    return {'odno':odno,'pdno':'000001','sll_buy_dvsn_cd':side,
            'ord_qty':str(qty),'tot_ccld_qty':str(filled),'rmn_qty':str(remaining),
            'avg_prvs':'100','ord_gno_brno':'synthetic','ord_dt':'20260102',
            'ord_tmd':'090100','cncl_yn':'N','rjct_qty':'0'}


@pytest.mark.parametrize('mode,tr',[('virtual','VTTC0081R'),('real','TTTC0081R')])
def test_detail_route_preserves_pages_and_order_identity(tmp_path,mode,tr):
    session=MagicMock();session.post.return_value=token_resp()
    session.get.side_effect=[
        FakeResp(200,{'rt_cd':'0','output1':[detail('s1','02',3,2,1)],
                      'ctx_area_fk100':'synthetic-f','ctx_area_nk100':'synthetic-n'},headers={'tr_cont':'M'}),
        FakeResp(200,{'rt_cd':'0','output1':[detail('s2','01',1,1,0)]}),
    ]
    client=make_client(tmp_path,mode=mode,session=session)
    rows=client.get_today_orders('20260102')
    assert [x['odno'] for x in rows]==['s1','s2']
    assert [x['side'] for x in rows]==['BUY','SELL']
    assert rows[0]['filled_qty']==2 and rows[0]['remaining_qty']==1
    calls=session.get.call_args_list
    assert len(calls)==2
    for call in calls:
        assert call.kwargs['headers']['tr_id']==tr
        assert call.kwargs['params'].get('EXCG_ID_DVSN_CD')==('KRX' if mode=='virtual' else 'ALL')
    assert calls[1].kwargs['params']['CTX_AREA_FK100']=='synthetic-f'
    assert calls[1].kwargs['params']['CTX_AREA_NK100']=='synthetic-n'
    assert calls[1].kwargs['headers']['tr_cont']=='N'
    assert all(x.args[0].endswith('/oauth2/tokenP') for x in session.post.call_args_list)


def test_paper_aggregate_query_uses_same_route_and_scope(tmp_path):
    session=MagicMock();session.post.return_value=token_resp()
    session.get.return_value=FakeResp(200,{'rt_cd':'0','output2':{
        'tot_ord_qty':'2','tot_ccld_qty':'2','tot_ccld_amt':'200'}})
    client=make_client(tmp_path,session=session)
    assert client.get_order_totals('20260102','000001','SELL')['filled_amt']==200
    call=session.get.call_args
    assert call.kwargs['headers']['tr_id']=='VTTC0081R'
    assert call.kwargs['params']['EXCG_ID_DVSN_CD']=='KRX'
    assert call.kwargs['params']['PDNO']=='000001'
    assert call.kwargs['params']['SLL_BUY_DVSN_CD']=='01'


@pytest.mark.parametrize('value',[None,True,False,'','1.5','NaN','Infinity','1e-1'])
def test_required_integer_quantity_is_not_coerced(value):
    with pytest.raises(KISAPIError):
        _req_num({'qty':value},'qty',int)


def test_integer_quantity_preserves_exact_digits():
    assert _req_num({'qty':'9,007,199,254,740,993'},'qty',int)==9007199254740993
    assert _req_num({'qty':'2.000'},'qty',int)==2


@pytest.mark.parametrize('change',[
    {'ord_qty':'-1'},{'tot_ccld_qty':'-1'},{'rmn_qty':'-1'},
    {'tot_ccld_qty':'4'},{'rmn_qty':'4'},{'ord_qty':'3.9'},
    {'tot_ccld_qty':'1.5'},{'rmn_qty':'1.5'},
])
def test_invalid_detail_quantities_cannot_become_confirmed_orders(tmp_path,change):
    row=detail('s1','02',3,2,1);row.update(change)
    session=MagicMock();session.post.return_value=token_resp()
    session.get.return_value=FakeResp(200,{'rt_cd':'0','output1':[row]})
    with pytest.raises(KISAPIError):
        make_client(tmp_path,session=session).get_today_orders('20260102')


def test_partial_cancel_with_unfilled_cancelled_balance_is_valid(tmp_path):
    row=detail('s1','02',3,1,0);row['cncl_yn']='Y'
    session=MagicMock();session.post.return_value=token_resp()
    session.get.return_value=FakeResp(200,{'rt_cd':'0','output1':[row]})
    result=make_client(tmp_path,session=session).get_today_orders('20260102')
    assert result[0]['cancelled'] and result[0]['filled_qty']==1


@pytest.mark.parametrize('row',[None,[],1,'sensitive-placeholder'])
def test_invalid_detail_rows_are_fixed_query_errors(tmp_path,row):
    session=MagicMock();session.post.return_value=token_resp()
    session.get.return_value=FakeResp(200,{'rt_cd':'0','output1':[row]})
    with pytest.raises(KISAPIError) as exc:
        make_client(tmp_path,session=session).get_today_orders('20260102')
    assert exc.value.msg_cd=='BAD_CCLD'
    assert 'sensitive-placeholder' not in str(exc.value)
