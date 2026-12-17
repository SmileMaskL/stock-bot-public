"""Exercise packaged runtime code with synthetic fixtures, never a broker.
Test helpers/config are added only to a disposable verification directory.
They are not written back into the candidate ZIP.
"""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

from build_runtime_candidate import ROOT, build

CRITICAL_SUITES = ('test_trade_mode.py', 'test_broker_reconciliation_integrity.py', 'test_paper_daily_query.py',
                   'test_protection_heartbeat.py', 'test_broker_cost_bounds.py', 'test_market_news.py',
                   'test_order_news_evidence.py', 'test_order_trade_date_guard.py',
                   'test_runtime_evidence.py', 'test_paper_orderbook.py', 'test_inventory_boundary.py')
SELECT = ('uncertain or partial or duplicate or cancel or kill_switch or restart or bounded or limit or timeout or journal or capital or insights'
          + ''.join(' or ' + Path(name).stem for name in CRITICAL_SUITES))


def verify(output):
    with tempfile.TemporaryDirectory(prefix='runtime-acceptance-') as tmp:
        base=Path(tmp)
        bundle=base/'candidate.zip'
        manifest=build(bundle)
        runtime=base/'runtime'; runtime.mkdir()
        with zipfile.ZipFile(bundle) as archive:
            archive.extractall(runtime)
        for name,digest in manifest['files'].items():
            assert hashlib.sha256((runtime/name).read_bytes()).hexdigest()==digest
        # Fixtures, never production configuration or account data.
        shutil.copy2(ROOT/'config.yaml',runtime/'config.yaml')
        shutil.copy2(ROOT/'backtest.py',runtime/'backtest.py')
        test_source=(ROOT/'tests'/'test_bot.py').read_text(encoding='utf-8')
        original='ROOT = Path(__file__).resolve().parents[1]'
        assert test_source.count(original)==1
        test_source=test_source.replace(original,'ROOT = Path('+repr(str(runtime))+')')
        (runtime/'test_candidate_acceptance.py').write_text(test_source,encoding='utf-8')
        journal_tests=(ROOT/'tests'/'test_order_journal_gate.py').read_text(encoding='utf-8')
        (runtime/'test_order_journal_gate.py').write_text(
            journal_tests.replace('from test_bot import', 'from test_candidate_acceptance import'), encoding='utf-8')
        capital_tests=(ROOT/'tests'/'test_capital_guard.py').read_text(encoding='utf-8')
        (runtime/'test_capital_guard.py').write_text(
            capital_tests.replace('from test_bot import','from test_candidate_acceptance import'), encoding='utf-8')
        # Exercise the current order-identity/restart and broker response gates
        # against the transformed runtime, not only the source checkout.
        # These synthetic fixtures remain outside the candidate ZIP.
        for name in CRITICAL_SUITES:
            source=(ROOT/'tests'/name).read_text(encoding='utf-8')
            (runtime/name).write_text(
                source.replace('from test_bot import','from test_candidate_acceptance import'), encoding='utf-8')
        (runtime/'conftest.py').write_text('''import socket
from pathlib import Path
import pytest
import main, kis_api, risk_manager, logger

def pytest_sessionstart(session):
    root=Path(__file__).resolve().parent
    for module in (main,kis_api,risk_manager,logger):
        assert Path(module.__file__).resolve().parent==root

@pytest.fixture(autouse=True)
def prohibit_external_network(monkeypatch):
    def blocked(*args,**kwargs):
        raise AssertionError('External network forbidden in candidate verification')
    monkeypatch.setattr(socket.socket,'connect',blocked)
    monkeypatch.setattr(socket.socket,'connect_ex',blocked)
''',encoding='utf-8')
        env={k:v for k,v in os.environ.items() if not k.startswith(('KIS_','ANTHROPIC_','OPENAI_','DART_','STATE_','GH_','GITHUB_'))}
        env.pop('PYTHONPATH',None)
        p=subprocess.run([sys.executable,'-m','pytest','-q','test_candidate_acceptance.py','test_order_journal_gate.py','test_capital_guard.py',*CRITICAL_SUITES,'-k',SELECT,
                          '--junitxml=acceptance.xml','--basetemp='+str(base/'pytest')],
                         cwd=runtime,env=env,capture_output=True,timeout=180)
        report={'status':'failed' if p.returncode else 'passed','live_approved':False,
                'network':'blocked','production_state_access':'none',
                'candidate_sha256':hashlib.sha256(bundle.read_bytes()).hexdigest(),
                'runtime_hashes':manifest['files'], 'selection':SELECT,
                'critical_suites':list(CRITICAL_SUITES)}
        if (runtime/'acceptance.xml').exists():
            suites=ET.parse(runtime/'acceptance.xml').getroot()
            report['tests']=sum(int(s.get('tests',0)) for s in suites.iter('testsuite'))
            report['failures']=sum(int(s.get('failures',0))+int(s.get('errors',0)) for s in suites.iter('testsuite'))
        Path(output).write_text(json.dumps(report,indent=2),encoding='utf-8')
        if p.returncode:
            print(p.stdout.decode(errors='replace'))
            print(p.stderr.decode(errors='replace'))
        else:
            print(f"Packaged runtime acceptance passed: {report.get('tests')} cases; no broker access.")
        return p.returncode


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',default='candidate-acceptance.json')
    raise SystemExit(verify(parser.parse_args().output))
