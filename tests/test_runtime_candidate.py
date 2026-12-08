import ast
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from build_runtime_candidate import build
from risk_manager import OrderLock


def test_candidate_excludes_tests_state_secrets_and_experimental_commands(tmp_path):
    target=tmp_path/'candidate.zip'
    manifest=build(target)
    assert manifest['live_approved'] is False
    with zipfile.ZipFile(target) as archive:
        names=archive.namelist()
        assert not any(n.endswith(('.db','.enc','.yaml','.log')) or n.startswith(('.env','tests/','experiments/')) for n in names)
        assert not any(n in names for n in ('backtest.py','order_cli.py','github_paper_runner.py',
                                            'session_rehearsal.py','rehearsal_recovery.py'))
        assert 'pytest' not in archive.read('requirements.txt').decode()
        main=archive.read('main.py').decode()
        assert '--test-order' not in main and '--ai-test' not in main
        functions={n.name for n in ast.walk(ast.parse(main)) if isinstance(n,ast.FunctionDef)}
        assert 'run_order_test' not in functions and 'run_ai_test' not in functions
        assert {'_reconcile_orders','_manage_positions','_place'} <= functions
        archive.extractall(tmp_path/'isolated')
    result=subprocess.run([sys.executable,'main.py','--help'],cwd=tmp_path/'isolated',capture_output=True,timeout=30)
    assert result.returncode==0, result.stderr
    assert b'--test-order' not in result.stdout
    blocked=subprocess.run([sys.executable,'main.py','--test-order','005930'],cwd=tmp_path/'isolated',capture_output=True,timeout=30)
    assert blocked.returncode==2
    # The packaged candidate blocks real mode even when confirmation is bypassed
    # by a caller. No credentials, logging or DB creation can happen first.
    script = '''from pathlib import Path
import main
from config import AppConfig, ConfigError
main.load_config=lambda *_:AppConfig(mode='real',raw={})
def forbidden():
    raise AssertionError('Credentials must not be loaded')
main.load_secrets=forbidden
try:
    main.build_bot(skip_confirm=True)
except ConfigError as exc:
    assert 'Unapproved runtime candidate' in str(exc)
else:
    raise AssertionError('Unapproved candidate allowed real mode')
'''
    check=subprocess.run([sys.executable,'-c',script],cwd=tmp_path/'isolated',capture_output=True,timeout=30)
    assert check.returncode==0,check.stderr


def test_concurrent_duplicate_order_intents_have_single_winner():
    # Synthetic contention only; no broker or production DB.
    for _ in range(20):
        lock=OrderLock()
        barrier=Barrier(16)
        def attempt(_):
            barrier.wait(timeout=10)
            return lock.acquire('SYNTHETIC')
        with ThreadPoolExecutor(max_workers=16) as pool:
            assert sum(pool.map(attempt,range(16)))==1
        assert lock.is_locked('SYNTHETIC')
