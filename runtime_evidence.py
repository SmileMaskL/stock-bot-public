"""Record initialized capabilities, never mistake configuration for successful use."""
import json


def record_runtime_evidence(bot, source_commit, observed_at):
    evidence={
        'schema':1,'observed_at':observed_at.isoformat(),'source_commit':source_commit,
        'mode':bot.cfg.mode,
        'news_selection_configured':bool(bot.cfg.raw.get('news_selection',{}).get('enabled')),
        'macro_news_initialized':getattr(bot,'market_news',None) is not None,
        'dart_initialized':getattr(bot,'dart',None) is not None,
        'capital_protection_configured':bool(bot.cfg.risk.get('capital_protection',{}).get('enabled')),
        'cost_collection_supported':True,
        'cost_observation_verified':False,'news_profitability_verified':False,
        'meaning':'Initialization evidence only; inspect dated observations and fills for actual operation.',
    }
    bot.db.set_meta('runtime_features_v1',json.dumps(evidence,ensure_ascii=False))
    return evidence
