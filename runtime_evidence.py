"""Record initialized capabilities, never mistake configuration for successful use."""
import json
import hashlib
import os
import re


def github_execution_binding(source_commit, env):
    """Bind child initialization to its exact workflow attempt and segment.

    Missing or inconsistent context remains unknown; never inherit a previous
    segment's initialization as proof that the new child initialized.
    """
    unknown={'github_run_id':None,'github_run_attempt':None,'active_segment':None}
    run,attempt,segment=(env.get(k,'') for k in
        ('GITHUB_RUN_ID','GITHUB_RUN_ATTEMPT','PAPER_ACTIVE_SEGMENT'))
    if (env.get('GITHUB_REPOSITORY')!='SmileMaskL/stock-bot-public'
            or env.get('GITHUB_REF')!='refs/heads/main'
            or not isinstance(source_commit,str) or re.fullmatch('[0-9a-f]{40}',source_commit) is None
            or env.get('GITHUB_SHA')!=source_commit
            or not all(isinstance(value,str) and re.fullmatch('[1-9][0-9]{0,19}',value)
                       for value in (run,attempt))
            or segment not in ('am','pm','check')):
        return unknown
    return {'github_run_id':int(run),'github_run_attempt':int(attempt),'active_segment':segment}


def config_digest(cfg):
    """Do not persist local paths, credentials or clear-text settings."""
    stable = {k: v for k,v in cfg.raw.items() if k not in ("paths","document")}
    stable["MODE"] = cfg.mode
    if "api" in stable:
        stable["api"] = {k:v for k,v in stable["api"].items() if k != "token_cache_file"}
    return hashlib.sha256(json.dumps(stable, sort_keys=True, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()


def record_runtime_evidence(bot, source_commit, observed_at):
    evidence={
        'schema':1,'observed_at':observed_at.isoformat(),'source_commit':source_commit,
        'mode':bot.cfg.mode,
        'effective_config_sha256':config_digest(bot.cfg),
        'ai_enabled':bot.cfg.raw.get("ai",{}).get("enabled") is True,
        'news_selection_configured':bool(bot.cfg.raw.get('news_selection',{}).get('enabled')),
        'macro_news_initialized':getattr(bot,'market_news',None) is not None,
        'dart_initialized':getattr(bot,'dart',None) is not None,
        'capital_protection_configured':bool(bot.cfg.risk.get('capital_protection',{}).get('enabled')),
        'paper_validation_requested':bot.cfg.risk.get('paper_validation',{}).get('enabled') is True,
        'paper_validation_initialized':getattr(getattr(getattr(bot,'risk',None),'capital',None),'paper_window',None) is not None,
        'paper_validation_live_authorized':False,
        'cost_collection_supported':True,
        'cost_collection_scope':'daily_aggregate_only',
        'cost_observation_verified':False,'news_profitability_verified':False,
        'meaning':'Initialization evidence only; inspect dated observations and fills for actual operation.',
        **github_execution_binding(source_commit,os.environ),
    }
    if evidence["github_run_id"] is not None:
        key = "runtime_config:v1:{github_run_id}:{github_run_attempt}:{active_segment}".format(**evidence)
        record = {k:evidence[k] for k in ("source_commit","mode","ai_enabled","effective_config_sha256")}
        encoded = json.dumps(record,sort_keys=True)
        prior = bot.db.get_meta(key)
        if prior and prior != encoded:
            raise RuntimeError("Runtime configuration changed within a segment")
        bot.db.set_meta(key,encoded)
    bot.db.set_meta('runtime_features_v1',json.dumps(evidence,ensure_ascii=False))
    return evidence
