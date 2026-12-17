import json
from datetime import datetime, timezone
from types import SimpleNamespace
from runtime_evidence import record_runtime_evidence
from runtime_evidence import github_execution_binding
import pytest


def test_runtime_evidence_distinguishes_configuration_initialization_and_results():
    records={}
    bot=SimpleNamespace(cfg=SimpleNamespace(mode='virtual',raw={'news_selection':{'enabled':True}},
                        risk={'capital_protection':{'enabled':True}}),
                        db=SimpleNamespace(set_meta=lambda k,v:records.update({k:v})),
                        market_news=object(),dart=None)
    result=record_runtime_evidence(bot,'a'*40,datetime(2026,1,2,tzinfo=timezone.utc))
    assert json.loads(records['runtime_features_v1'])==result
    assert result['news_selection_configured'] and result['macro_news_initialized']
    assert not result['dart_initialized']
    assert not result['cost_observation_verified'] and not result['news_profitability_verified']


def test_disabled_news_not_reported_initialized_or_profitable():
    bot=SimpleNamespace(cfg=SimpleNamespace(mode='virtual',raw={},risk={}),
                        db=SimpleNamespace(set_meta=lambda *args:None))
    r=record_runtime_evidence(bot,'unknown',datetime(2026,1,2,tzinfo=timezone.utc))
    assert not any(r[k] for k in ('news_selection_configured','macro_news_initialized',
                                  'dart_initialized','capital_protection_configured'))


def github_context():
    return {'GITHUB_REPOSITORY':'SmileMaskL/stock-bot-public','GITHUB_REF':'refs/heads/main',
            'GITHUB_SHA':'a'*40,'GITHUB_RUN_ID':'123456','GITHUB_RUN_ATTEMPT':'2',
            'PAPER_ACTIVE_SEGMENT':'pm'}


@pytest.mark.parametrize('field,bad', [('GITHUB_REPOSITORY','other/repo'),
    ('GITHUB_REF','refs/heads/other'),('GITHUB_SHA','b'*40),('GITHUB_RUN_ID','0'),
    ('GITHUB_RUN_ID','１２３'),('GITHUB_RUN_ID','1:2'),('GITHUB_RUN_ID','1'*21),
    ('GITHUB_RUN_ATTEMPT','0'),('GITHUB_RUN_ATTEMPT','02'),('GITHUB_RUN_ATTEMPT',None),
    ('PAPER_ACTIVE_SEGMENT','AM'),('PAPER_ACTIVE_SEGMENT',''),('GITHUB_RUN_ID',False)])
def test_inconsistent_workflow_context_cannot_claim_initialization_binding(field,bad):
    env=github_context();env[field]=bad
    assert all(value is None for value in github_execution_binding('a'*40,env).values())


def test_runtime_record_persists_exact_attempt_and_phase_without_result_claims(monkeypatch):
    for key,value in github_context().items():monkeypatch.setenv(key,value)
    saved={}
    bot=SimpleNamespace(cfg=SimpleNamespace(mode='virtual',raw={},risk={}),
        db=SimpleNamespace(set_meta=lambda key,value:saved.update({key:value}),get_meta=saved.get))
    value=record_runtime_evidence(bot,'a'*40,datetime(2026,12,9,tzinfo=timezone.utc))
    assert (value['github_run_id'],value['github_run_attempt'],value['active_segment'])==(123456,2,'pm')
    assert json.loads(saved['runtime_features_v1'])==value
    assert not value['news_profitability_verified'] and not value['cost_observation_verified']


def test_local_or_missing_context_stays_unverified():
    assert all(value is None for value in github_execution_binding('unknown',{}).values())
