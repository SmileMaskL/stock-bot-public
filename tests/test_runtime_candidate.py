import ast
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from build_runtime_candidate import build, runtime_main
from config import ConfigError
from risk_manager import OrderLock


def test_candidate_excludes_tests_state_secrets_and_experimental_commands(tmp_path):
    target=tmp_path/'candidate.zip'
    manifest=build(target)
    assert manifest['live_approved'] is False
    assert 'paper_validation_window' in manifest['experimental_entrypoints_removed']
    with zipfile.ZipFile(target) as archive:
        names=archive.namelist()
        assert {"StockBot.cmd", "trade_mode.py", "desktop_profile.py"} <= set(names)
        assert b"trade_mode.py" in archive.read("StockBot.cmd")
        assert b" live" not in archive.read("StockBot.cmd")
        assert not any(n.endswith(('.db','.enc','.yaml','.log')) or n.startswith(('.env','tests/','experiments/')) for n in names)
        assert not any(n in names for n in ('backtest.py','order_cli.py','github_paper_runner.py',
                                            'session_rehearsal.py','rehearsal_recovery.py',
                                            'paper_validation.py','paper_validation_runtime.py'))
        assert 'pytest' not in archive.read('requirements.txt').decode()
        main=archive.read('main.py').decode()
        assert '--test-order' not in main and '--ai-test' not in main
        functions={n.name for n in ast.walk(ast.parse(main)) if isinstance(n,ast.FunctionDef)}
        assert 'run_order_test' not in functions and 'run_ai_test' not in functions
        assert {'_reconcile_orders','_manage_positions','_place','_market_guard',
                '_buy_guard','_cancel_order','_liquidate_all'} <= functions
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


def test_paper_validation_bootstrap_becomes_rejection_stub_not_runtime_experiment(tmp_path):
    source = '''from config import ConfigError
def _configure_paper_validation(cfg, risk, recorder, fingerprint, clock):
    from paper_validation_runtime import PaperValidationRuntime
    risk.window = PaperValidationRuntime(recorder, fingerprint, clock)
def configure(cfg, risk):
    _configure_paper_validation(cfg, risk, None, None, None)
'''
    transformed = runtime_main(source)
    tree = ast.parse(transformed)
    helper = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                  and n.name == '_configure_paper_validation')
    assert not any(isinstance(n, (ast.Import, ast.ImportFrom)) for n in ast.walk(helper))
    assert 'PaperValidationRuntime' not in transformed
    assert any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
               and n.func.id == '_configure_paper_validation' for n in ast.walk(tree))
    namespace = {}
    exec(compile(transformed, '<synthetic-candidate>', 'exec'), namespace)
    risk = SimpleNamespace()
    namespace['configure'](SimpleNamespace(risk={}), risk)
    namespace['configure'](SimpleNamespace(risk={'paper_validation': {'enabled': False}}), risk)
    assert vars(risk) == {}
    with pytest.raises(ConfigError, match='Paper validation experiments excluded'):
        namespace['configure'](SimpleNamespace(risk={'paper_validation': {'enabled': True}}), risk)
    assert vars(risk) == {}
    # Exercise the graph builder with source files present, not merely a text
    # search. Neither excluded module may enter the distributable archive.
    (tmp_path / 'main.py').write_text(source, encoding='utf-8')
    (tmp_path / 'requirements.txt').write_text('', encoding='utf-8')
    for name in ('paper_validation', 'paper_validation_runtime'):
        (tmp_path / (name + '.py')).write_text("raise AssertionError('Synthetic experiment must not load')", encoding='utf-8')
    target = tmp_path / 'candidate.zip'
    build(target, root=tmp_path)
    with zipfile.ZipFile(target) as archive:
        assert 'paper_validation.py' not in archive.namelist()
        assert 'paper_validation_runtime.py' not in archive.namelist()


@pytest.mark.parametrize('module', ['paper_validation', 'paper_validation_runtime', 'paper_validation_register'])
def test_experiment_import_outside_removable_bootstrap_blocks_candidate(tmp_path, module):
    (tmp_path / 'main.py').write_text('import ' + module + '\n', encoding='utf-8')
    (tmp_path / (module + '.py')).write_text('', encoding='utf-8')
    (tmp_path / 'requirements.txt').write_text('', encoding='utf-8')
    target = tmp_path / 'candidate.zip'
    with pytest.raises(ValueError, match='Runtime imports an excluded module'):
        build(target, root=tmp_path)
    assert not target.exists()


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
