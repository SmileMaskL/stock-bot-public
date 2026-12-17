"""Build an unapproved runtime candidate without experiments, secrets or state.
Never deploys, changes MODE, sends orders or copies trading records.
"""
import ast
import hashlib
import json
from pathlib import Path
import zipfile
import argparse

ROOT = Path(__file__).resolve().parent
EXCLUDED = {'backtest', 'order_cli', 'github_paper_runner', 'github_watchdog',
            'fill_alerts', 'server_runner', 'build_runtime_candidate', 'session_rehearsal',
            'rehearsal_recovery', 'paper_validation', 'paper_validation_runtime',
            'paper_validation_register'}


class RuntimeOnly(ast.NodeTransformer):
    def visit_Constant(self, node):
        if isinstance(node.value, str):
            node.value = node.value.replace('(실제 호출 테스트: python main.py --ai-test, 비용 발생)',
                                            '(실험 명령은 배포 후보에서 제외됨)')
        return node

    def visit_FunctionDef(self, node):
        if node.name in {'run_order_test', 'run_ai_test'}:
            return None
        if node.name == '_configure_paper_validation':
            # Keep the call as an explicit rejection boundary. The packaged
            # runtime must not silently ignore a requested paper experiment.
            node.body = ast.parse('''
if cfg.risk.get('paper_validation', {}).get('enabled', False):
    raise ConfigError('Paper validation experiments excluded from runtime candidate')
return None
''').body
            return node
        return self.generic_visit(node)

    def visit_Expr(self, node):
        call = node.value
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == 'add_argument':
            if any(isinstance(a, ast.Constant) and a.value in {'--test-order', '--ai-test'} for a in call.args):
                return None
        return self.generic_visit(node)

    def visit_If(self, node):
        if isinstance(node.test, ast.Attribute) and isinstance(node.test.value, ast.Name):
            if node.test.value.id == 'args' and node.test.attr in {'test_order', 'ai_test'}:
                return None
        return self.generic_visit(node)


def runtime_main(source):
    tree = RuntimeOnly().visit(ast.parse(source))
    ast.fix_missing_locations(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in {'run_order_test', 'run_ai_test'}:
            raise ValueError('Experimental entrypoint remains')
    return ast.unparse(tree)+'\n'


def build(destination, root=ROOT):
    root = Path(root)
    payload = {}
    pending = ['main']
    if (root/'trade_mode.py').is_file():
        pending.append('trade_mode')
    while pending:
        name = pending.pop()
        if name+'.py' in payload:
            continue
        if name in EXCLUDED or name.startswith(('test_', 'experiment')):
            raise ValueError('Runtime imports an excluded module')
        path = root/(name+'.py')
        if path.is_symlink():
            raise ValueError('Symlink source rejected')
        source = path.read_text(encoding='utf-8')
        if name == 'main':
            source = runtime_main(source)
        compile(source, name+'.py', 'exec')
        payload[name+'.py'] = source.encode()
        for node in ast.walk(ast.parse(source)):
            imports = [a.name for a in node.names] if isinstance(node, ast.Import) else ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            for module in imports:
                local = module.split('.')[0]
                if (root/(local+'.py')).is_file():
                    pending.append(local)
    requirements = (root/'requirements.txt').read_text().splitlines()
    payload['requirements.txt'] = ('\n'.join(x for x in requirements if not x.lower().startswith('pytest'))+'\n').encode()
    payload['CANDIDATE-NOT-APPROVED.txt'] = (
        'NOT APPROVED FOR LIVE TRADING. No credentials, config, ledger or experiments included.\n'
        'Requires separate acceptance testing, live configuration and explicit activation.\n'
        'Risk limits, reconciliation and duplicate prevention remain in runtime.\n').encode()
    if 'trade_mode.py' in payload:
        payload['StockBot.cmd'] = (
            '@echo off\r\nsetlocal\r\ncd /d "%~dp0" || exit /b 2\r\n'
            'python -E -s -B -X utf8 "%~dp0trade_mode.py" menu\r\n'
            'set "rc=%errorlevel%"\r\npause\r\nexit /b %rc%\r\n').encode('ascii')
    manifest = {'live_approved':False, 'experimental_entrypoints_removed':['--test-order','--ai-test','paper_validation_window'],
                'files':{p:hashlib.sha256(v).hexdigest() for p,v in payload.items()}}
    payload['manifest.json'] = json.dumps(manifest,indent=2).encode()
    destination=Path(destination)
    destination.parent.mkdir(parents=True,exist_ok=True)
    # Exclusive creation prevents silently replacing a reviewed release.
    with zipfile.ZipFile(destination,'x',zipfile.ZIP_DEFLATED) as archive:
        for path,value in sorted(payload.items()):
            archive.writestr(path,value)
    return manifest


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output')
    build(parser.parse_args().output)
