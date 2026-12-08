"""Bad optional statements must not erase the rest of the private audit."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from order_cost_audit import load_evidence,reconcile
from test_order_cost_audit import fill,evidence


@pytest.mark.parametrize('document',[
    [],'sensitive-placeholder',False,{'orders':{}},{'orders':[None]},
    {'orders':[],'schema':True},{'orders':[],'schema':2},
    {'orders':[],'currency':'USD'},
])
def test_invalid_document_is_incomplete_without_crashing_or_echoing(document):
    result=reconcile([fill(2)],document,account_scope='synthetic-account')
    assert result['evidence_input_status']=='invalid'
    assert result['status']=='incomplete'
    assert result['orders_with_matched_costs']==0
    assert 'sensitive-placeholder' not in json.dumps(result)


@pytest.mark.parametrize('changes',[
    {'trade_date':'20260230'},{'trade_date':20260102},{'odno':None},
    {'odno':123},{'code':[]},{'side':'BOTH'},{'filled_qty':0},
    {'filled_qty':'1.5'},{'filled_qty':True},{'filled_amount':0},
    {'currency':'USD'},
])
def test_invalid_order_identity_quantity_or_currency_is_not_matched(changes):
    result=reconcile([fill(2)],evidence(**changes),account_scope='synthetic-account')
    assert result['evidence_input_status']=='invalid'
    assert result['orders_with_matched_costs']==0


@pytest.mark.parametrize('raw',[
    b'{"private":"sensitive-placeholder",',
    b'{"orders":[],"orders":[]}',b'{"value":NaN}',b'\xff',b'null',
])
def test_invalid_file_is_distinct_from_missing_evidence(tmp_path,raw):
    source=tmp_path/'private.json';source.write_bytes(raw)
    result=reconcile([fill(2)],load_evidence(source),account_scope='synthetic-account')
    assert result['evidence_input_status']=='invalid'
    assert result['issues']
    assert 'sensitive-placeholder' not in json.dumps(result)
    assert source.read_bytes()==raw
    assert reconcile([fill(2)])['evidence_input_status']=='absent'


def test_unreadable_and_oversized_cost_files_report_fixed_issues(tmp_path,monkeypatch):
    source=tmp_path/'private.json'
    result=reconcile([fill(2)],load_evidence(source))
    assert result['issues']==['cost_evidence_file_unreadable']
    source.write_text('{"orders":[]}')
    monkeypatch.setattr('order_cost_audit.MAX_EVIDENCE_BYTES',5)
    result=reconcile([fill(2)],load_evidence(source))
    assert result['issues']==['cost_evidence_file_too_large']


def test_statement_decimals_remain_exact_and_bom_is_supported(tmp_path):
    source=tmp_path/'private.json'
    raw=json.dumps(evidence()).replace('"1.20"','0.10000000000000000001')
    source.write_text(raw,encoding='utf-8-sig')
    result=reconcile([fill(2)],load_evidence(source),account_scope='synthetic-account')
    assert result['matched_imported_cost_total_krw']=='0.10000000000000000001'
    assert result['evidence_input_status']=='loaded'
    assert not result['source_authenticity_verified']
    assert not result['live_readiness_passed']


def test_malformed_attachment_preserves_audit_but_marks_health_failure(tmp_path,monkeypatch):
    import github_paper_runner as runner
    db_path=tmp_path/'trades.db'
    with sqlite3.connect(db_path) as db:
        db.execute('CREATE TABLE executions (id INTEGER,ts TEXT,trade_date TEXT,odno TEXT,code TEXT,side TEXT,qty INTEGER,price REAL,reason TEXT,pnl REAL)')
        db.execute('CREATE TABLE daily_reports (trade_date TEXT)')
        db.execute('CREATE TABLE meta (key TEXT,value TEXT)')
        db.execute("INSERT INTO meta VALUES('account','synthetic-account')")
        db.executemany('INSERT INTO executions VALUES(?,?,?,?,?,?,?,?,?,?)',[
            (1,'2026-01-02T09:01:00+09:00','20260102','s1','SYNTH','BUY',2,100,'ENTRY',None),
            (2,'2026-01-02T09:02:00+09:00','20260102','s2','SYNTH','SELL',2,101,'EOD_CLOSE',2),
        ])
    before=db_path.read_bytes()
    reports=tmp_path/'reports';reports.mkdir()
    (reports/'order-cost-evidence.json').write_text('{"private":"sensitive-placeholder",')
    monkeypatch.setenv('GITHUB_SHA','a'*40)
    with (tmp_path/'private.log').open('wb') as sink:
        assert runner.private_audit(tmp_path,sink) is False
    audit=json.loads((reports/'latest-audit.json').read_text(encoding='utf-8'))
    assert audit['completed_strategy_trades_excludes_test_and_external']==1
    assert audit['live_readiness_observation']['order_cost_reconciliation']['evidence_input_status']=='invalid'
    assert list(reports.glob('readiness-*.json'))
    assert list(reports.glob('strategy-review-*.json'))
    assert db_path.read_bytes()==before
    assert b'sensitive-placeholder' not in (tmp_path/'private.log').read_bytes()
