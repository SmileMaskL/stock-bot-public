import json
from datetime import datetime, timezone
from types import SimpleNamespace
from runtime_evidence import record_runtime_evidence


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
