"""Synthetic archive contracts; never install packages or contact indexes."""
import ast
import asyncio
from contextlib import asynccontextmanager
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tarfile
from types import SimpleNamespace
import uuid
import zipfile

import pytest

from conftest import ROOT

spec = importlib.util.spec_from_file_location('verify_artifacts', ROOT / 'scripts/verify_artifacts.py')
artifacts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(artifacts)


@pytest.mark.parametrize('module', ['transfer.py', 'local_io.py', 'transfer.pyd',
    'local_io.cp314-win_amd64.pyd', '__pycache__/transfer.cpython-314.pyc',
    '__pycache__/local_io.cpython-314.pyc'])
@pytest.mark.parametrize('kind', ['wheel', 'sdist'])
def test_retired_archive_members_rejected(tmp_path, module, kind):
    name = 'ssh_mcp_server/' + module
    if kind == 'wheel':
        path = tmp_path / 'synthetic.whl'
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr(name, b'')
        with pytest.raises(ValueError, match='retired runtime module'):
            artifacts.inspect_wheel(path)
    else:
        path = tmp_path / 'synthetic.tar.gz'
        with tarfile.open(path, 'w:gz') as archive:
            member = tarfile.TarInfo('ssh_mcp_server-0.1.0/src/' + name)
            archive.addfile(member, io.BytesIO(b''))
        with tarfile.open(path) as archive:
            with pytest.raises(ValueError, match='retired runtime module'):
                artifacts.safe_names(archive.getnames())


def test_clean_minimal_wheel_and_sdist_names_pass(tmp_path):
    path = tmp_path / 'clean.whl'
    with zipfile.ZipFile(path, 'w') as archive:
        for module in artifacts.RUNTIME_MODULES:
            archive.writestr('ssh_mcp_server/' + module + '.py', '')
        archive.writestr('ssh_mcp_server-0.1.0.dist-info/METADATA',
            'Name: ssh-mcp-server\nVersion: 0.1.0\nRequires-Python: >=3.14\n')
        archive.writestr('ssh_mcp_server-0.1.0.dist-info/entry_points.txt',
            '[console_scripts]\nssh-mcp-server = ssh_mcp_server:main\n')
    assert artifacts.inspect_wheel(path)['version'] == '0.1.0'
    _, sdist = synthetic_inputs(tmp_path)
    info, source = artifacts.inspect_sdist(sdist, tmp_path / 'unpacked')
    assert info['runtime_modules'] == sorted(artifacts.RUNTIME_MODULES)
    assert source.is_dir()
    compile(artifacts.HELPER, '<artifact-helper>', 'exec')


def helper_functions():
    """Execute only pure definitions, never the installed runtime helper body."""
    tree = ast.parse(artifacts.HELPER)
    functions = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and node.name in {'envelope', 'exercise_six_tools', 'exercise_switch', 'exercise_legacy', 'negotiation_evidence'}]
    assignments = [node for node in tree.body if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == 'LEGACY_SAMPLES' for target in node.targets)]
    namespace = {'json': json, 'uuid': uuid, 'hashlib': hashlib,
                 'TOOLS': ['list_nodes', 'connect_node', 'execute_command', 'close_session', 'set_switch_privilege', 'list_switch_command']}
    exec(compile(ast.Module(body=assignments + functions, type_ignores=[]), '<pure-helper-functions>', 'exec'), namespace)
    return namespace


@pytest.mark.async_runtime
@pytest.mark.parametrize('mutation', [None, 'two-tools', 'loose', 'old-name', 'wrong-force', 'text-mismatch',
                                     'missing-enabled', 'loose-privilege', 'wrong-enabled', 'privilege-success',
                                     'missing-name', 'loose-list', 'wrong-list-name', 'not-readonly', 'list-success'])
def test_artifact_helper_six_tool_sequence_and_strict_schema(mutation):
    calls, clients = [], []
    names = ['list_nodes', 'connect_node', 'execute_command', 'close_session', 'set_switch_privilege', 'list_switch_command']
    props = [{'name', 'group', 'tags'}, {'name'}, {'session_id', 'command'}, {'session_id', 'force'}, {'session_id', 'enabled'}, {'name'}]
    required = [[], ['name'], ['session_id', 'command'], ['session_id'], ['session_id', 'enabled'], ['name']]
    tools = [SimpleNamespace(name=name, inputSchema={'type': 'object', 'additionalProperties': False,
             'required': keys, 'properties': dict.fromkeys(fields, {})})
             for name, fields, keys in zip(names, props, required)]
    tools[3].inputSchema['properties']['force'] = {'type': 'boolean', 'default': False}
    tools[4].inputSchema['properties']['enabled'] = {'type': 'boolean'}
    tools[5].annotations = SimpleNamespace(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    if mutation == 'two-tools':
        tools = tools[::2]
    elif mutation == 'loose':
        tools[2].inputSchema['additionalProperties'] = True
    elif mutation == 'old-name':
        tools[2].inputSchema['required'] = ['name', 'command']
    elif mutation == 'wrong-force':
        tools[3].inputSchema['properties']['force']['default'] = True
    elif mutation == 'missing-enabled':
        tools[4].inputSchema['required'] = ['session_id']
    elif mutation == 'loose-privilege':
        tools[4].inputSchema['additionalProperties'] = True
    elif mutation == 'wrong-enabled':
        tools[4].inputSchema['properties']['enabled'] = {'type': 'string'}
    elif mutation == 'missing-name':
        tools[5].inputSchema['required'] = []
    elif mutation == 'loose-list':
        tools[5].inputSchema['additionalProperties'] = True
    elif mutation == 'wrong-list-name':
        tools[5].inputSchema['properties']['name'] = {'type': 'integer'}
    elif mutation == 'not-readonly':
        tools[5].annotations.readOnlyHint = False
    data = [{'nodes': [{'name': 'smoke', 'group': 'smoke-group', 'tags': [], 'description': ''}]},
            {'session_id': 'TEST_ONLY_ID', 'idle_timeout_s': 1800},
            {'stdout': 'artifact-ok 中文\n', 'stderr': '', 'exit_code': 0, 'timed_out': False, 'output_limited': False},
            {'session_id': 'TEST_ONLY_ID', 'closed': True}, None, None]
    class Session:
        async def initialize(self):
            return SimpleNamespace(serverInfo=SimpleNamespace(version='0.1.0'))
        async def list_tools(self):
            return SimpleNamespace(tools=tools)
        async def call_tool(self, name, arguments):
            calls.append((len(clients), name, arguments))
            payload = {'ok': True, 'operation_id': str(uuid.uuid4()), 'data': data[names.index(name)],
                       'error': None, 'audit_warning': False}
            if name == 'set_switch_privilege' and mutation != 'privilege-success':
                payload.update(ok=False, error={'code': 'SWITCH_UNSUPPORTED'})
            if name == 'list_switch_command' and mutation != 'list-success':
                payload.update(ok=False, error={'code': 'SWITCH_UNSUPPORTED'})
            return SimpleNamespace(isError=not payload['ok'], structuredContent=payload,
                content=[SimpleNamespace(text='{}' if mutation == 'text-mismatch' else json.dumps(payload))])
    @asynccontextmanager
    async def client():
        clients.append(Session())
        yield clients[-1]
    operation = helper_functions()['exercise_six_tools'](client, '0.1.0')
    if mutation:
        with pytest.raises(AssertionError):
            asyncio.run(operation)
    else:
        assert asyncio.run(operation) == 'TEST_ONLY_ID'
        assert calls == [(1, 'list_nodes', {'name': 'smoke'}),
            (1, 'list_switch_command', {'name': 'smoke'}), (1, 'connect_node', {'name': 'smoke'}),
            (2, 'execute_command', {'session_id': 'TEST_ONLY_ID', 'command': 'artifact-smoke'}),
            (2, 'set_switch_privilege', {'session_id': 'TEST_ONLY_ID', 'enabled': True}),
            (2, 'close_session', {'session_id': 'TEST_ONLY_ID', 'force': False})]
        assert len(clients) == 2 and clients[0] is not clients[1]
    compile(artifacts.HELPER, '<artifact-helper>', 'exec')


def synthetic_inputs(tmp_path):
    wheel = tmp_path / 'input.whl'
    with zipfile.ZipFile(wheel, 'w') as archive:
        for module in artifacts.RUNTIME_MODULES:
            archive.writestr('ssh_mcp_server/' + module + '.py', '')
        archive.writestr('ssh_mcp_server-0.1.0.dist-info/METADATA',
            'Name: ssh-mcp-server\nVersion: 0.1.0\nRequires-Python: >=3.14\n')
        archive.writestr('ssh_mcp_server-0.1.0.dist-info/entry_points.txt',
            '[console_scripts]\nssh-mcp-server = ssh_mcp_server:main\n')
    sdist = tmp_path / 'input.tar.gz'
    with tarfile.open(sdist, 'w:gz') as archive:
        contents = {**{'src/ssh_mcp_server/' + m + '.py': b'' for m in artifacts.RUNTIME_MODULES},
            'PKG-INFO': b'Name: ssh-mcp-server\nVersion: 0.1.0\nRequires-Python: >=3.14\n',
            'pyproject.toml': b'[project]\nversion="0.1.0"\nrequires-python=">=3.14"\n[project.scripts]\nssh-mcp-server="ssh_mcp_server:main"\n'}
        for name, content in contents.items():
            member = tarfile.TarInfo('ssh_mcp_server-0.1.0/' + name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return wheel, sdist


def fake_process_boundary(monkeypatch, wheel, calls, failure=None):
    """All installation commands terminate at this inert Popen replacement."""
    class Process:
        pid = 123456
        def __init__(self, command, *, cwd, env, **kwargs):
            self.command, self.cwd, self.returncode = command, Path(cwd), None
            self.stdout = io.BytesIO()
            self.waited = False
            calls.append((self, env))
        def communicate(self, timeout):
            cmd = self.command
            output = ''
            if cmd[-1] == '--version':
                output = 'ssh-mcp-server 0.1.0' if 'ssh-mcp-server.exe' in cmd[0] else 'uv 0.13.0'
            elif cmd[-1] == 'HEAD':
                output = 'a' * 40
            elif '--porcelain' in cmd:
                output = ' M README.md'
            elif cmd[-1] == '-z':
                output = 'README.md\0'
            elif 'build' in cmd:
                directory = Path(cmd[cmd.index('--out-dir') + 1])
                directory.mkdir()
                shutil.copyfile(wheel, directory / 'rebuilt.whl')
            elif 'sync' in cmd and failure == 'cache':
                self.returncode = 1
                return b'not found in the cache PRIVATE_DIAGNOSTIC TEST_ONLY_SECRET', None
            elif cmd[-1] == '--help':
                output = 'usage: ssh-mcp-server --config PATH'
            elif '-I' in cmd:
                (self.cwd / 'env').write_text('TEST_ONLY_SECRET')
                (self.cwd / 'inventory.json').write_text('TEST_ONLY_SECRET')
                if failure == 'timeout':
                    raise subprocess.TimeoutExpired(cmd, timeout, output=b'TEST_ONLY_SECRET PRIVATE_DIAGNOSTIC')
                if failure == 'exception':
                    raise OSError('TEST_ONLY_SECRET PRIVATE_DIAGNOSTIC')
                prefix = Path(cmd[0]).parent.parent
                summary = installed_summary(prefix)
                for relative in ('ios-cbc', 'comware-cbc', 'ios-kex'):
                    directory = self.cwd / relative
                    directory.mkdir()
                    for filename in ('env', 'inventory.json', 'config.json'):
                        (directory / filename).write_text('TEST_ONLY_SECRET')
                if failure == 'legacy-incomplete':
                    del summary['legacy_samples']['ios-kex']['negotiation']['host_key_signature']
                elif failure == 'legacy-wrong':
                    summary['legacy_samples']['comware-cbc']['queries'][1]['exit_code'] = 0
                output = json.dumps(summary)
            self.returncode = 0
            return output.encode(), None
        def poll(self):
            return self.returncode
        def kill(self):
            self.returncode = -9
        def wait(self, timeout):
            self.waited = True
            return self.returncode
    def stop(process):
        process.kill()
        process.wait(15)
    import shutil
    monkeypatch.setattr(artifacts.subprocess, 'Popen', Process)
    monkeypatch.setattr(artifacts, 'stop_process_tree', stop)


@pytest.mark.parametrize('offline', [False, True])
def test_artifact_commands_keep_two_isolated_noneditable_environments(tmp_path, monkeypatch, offline):
    wheel, sdist = synthetic_inputs(tmp_path)
    calls = []
    fake_process_boundary(monkeypatch, wheel, calls)
    monkeypatch.setenv('PYTHONPATH', 'PRIVATE_SOURCE')
    monkeypatch.setenv('SSH_MCP_BEARER_TOKEN', 'TEST_ONLY_SECRET')
    monkeypatch.setenv('SSH_AUTH_SOCK', 'PRIVATE_AGENT')
    monkeypatch.setenv('UV_PROJECT_ENVIRONMENT', 'PRIVATE_ENV')
    run = tmp_path / 'run'
    result = artifacts.verify(run, wheel, sdist, Path('C:/fake/uv.exe'), offline=offline)
    assert result['status'] == 'passed'
    commands = [process.command for process, _ in calls]
    uv = [cmd for cmd in commands if cmd[0].endswith('uv.exe')]
    assert all(('--offline' in cmd) is offline and '--no-config' in cmd for cmd in uv)
    export = next(cmd for cmd in uv if 'export' in cmd)
    assert {'--locked', '--no-dev', '--no-emit-project'} <= set(export)
    assert all('-e' not in cmd and '--editable' not in cmd for cmd in commands)
    rebuild = next(process for process, _ in calls if 'build' in process.command)
    assert rebuild.cwd == run / 'sdist-source/ssh_mcp_server-0.1.0'
    for name in ('wheel', 'sdist'):
        prefix = run / (name + '-env')
        assert any('venv' in cmd and cmd[-1] == str(prefix) for cmd in commands)
        assert any('sync' in cmd and str(prefix / 'Scripts/python.exe') in cmd for cmd in commands)
        install = next(cmd for cmd in commands if 'install' in cmd and str(prefix / 'Scripts/python.exe') in cmd)
        assert '--no-deps' in install
        assert install[-1] == str(wheel if name == 'wheel' else run / 'sdist-wheel/rebuilt.whl')
        for option in ('--help', '--version'):
            assert [str(prefix / 'Scripts/ssh-mcp-server.exe'), option] in commands
        helper = next(process for process, _ in calls if process.command[0] == str(prefix / 'Scripts/python.exe') and '-I' in process.command)
        assert helper.cwd == run / (name + '-work')
        assert helper.command[1:3] == ['-I', str(run / 'smoke.py')]
        assert all(result['environments'][name][key] is True for key in artifacts.CHECKS)
        assert set(result['environments'][name]['legacy_samples']) == {'ios-cbc', 'comware-cbc', 'ios-kex'}
        assert not list(helper.cwd.glob('*/env')) and not list(helper.cwd.glob('*/inventory.json'))
        assert not list(helper.cwd.glob('*/config.json'))
        assert not (helper.cwd / 'env').exists() and not (helper.cwd / 'inventory.json').exists()
    for _, env in calls:
        assert not {'PYTHONPATH', 'SSH_MCP_BEARER_TOKEN', 'SSH_AUTH_SOCK', 'UV_PROJECT_ENVIRONMENT'} & env.keys()
        assert env['HOME'] == env['USERPROFILE'] == str(run / 'home')
        assert env['USERNAME'] == env['USER'] == 'TEST_ONLY_LOCAL_USER'


@pytest.mark.parametrize('failure', ['timeout', 'exception'])
def test_artifact_failure_and_timeout_report_is_safe(tmp_path, monkeypatch, failure):
    wheel, sdist = synthetic_inputs(tmp_path)
    calls = []
    fake_process_boundary(monkeypatch, wheel, calls, failure)
    run = tmp_path / 'run'
    result = artifacts.verify(run, wheel, sdist, Path('C:/fake/uv.exe'), offline=True)
    assert result['status'] == 'failed' and result['failed_stage'] == 'wheel-http'
    assert result['environments']['wheel']['status'] == 'failed'
    assert result['environments']['sdist']['status'] == 'not_run'
    assert result['environments']['wheel']['cleanup'] is False
    assert result['temporary_inputs_removed'] is True
    record = result['stages'][-1]
    assert record['status'] == 'failed' and record['timeout'] is (failure == 'timeout')
    assert record['exit_code'] == -9 and record['child_reaped'] is True and record['end']
    process = calls[-1][0]
    assert process.waited and process.stdout.closed
    assert not (run / 'wheel-work/env').exists()
    evidence = (run / 'result.json').read_text() + ''.join(path.read_text() for path in run.glob('*.log'))
    assert 'TEST_ONLY_SECRET' not in evidence and 'PRIVATE_DIAGNOSTIC' not in evidence


@pytest.mark.parametrize('name', ['../escape', '/absolute', 'C:/escape', 'pkg/.env', 'pkg/secrets/key', 'pkg/test.pem'])
def test_archive_unsafe_or_sensitive_members_rejected(name):
    with pytest.raises(ValueError):
        artifacts.safe_names([name])


def test_incomplete_installed_summary_is_not_passed(tmp_path):
    with pytest.raises(AssertionError):
        artifacts.validate_summary({'cleanup': True}, tmp_path, '0.1.0')


@pytest.mark.parametrize('module', sorted(artifacts.RUNTIME_MODULES))
def test_missing_runtime_module_is_not_accepted(tmp_path, module):
    with pytest.raises(AssertionError):
        artifacts.runtime_members(['ssh_mcp_server/' + name + '.py'
                                   for name in artifacts.RUNTIME_MODULES if name != module])


@pytest.mark.parametrize('kind', ['wheel', 'sdist'])
def test_archive_links_rejected_before_extract(tmp_path, kind):
    if kind == 'wheel':
        path = tmp_path / 'link.whl'
        with zipfile.ZipFile(path, 'w') as archive:
            member = zipfile.ZipInfo('ssh_mcp_server/link')
            member.create_system = 3
            member.external_attr = 0o120777 << 16
            archive.writestr(member, b'outside')
        with pytest.raises(ValueError, match='links and special'):
            artifacts.inspect_wheel(path)
    else:
        path = tmp_path / 'link.tar.gz'
        with tarfile.open(path, 'w:gz') as archive:
            member = tarfile.TarInfo('ssh_mcp_server-0.1.0/link')
            member.type, member.linkname = tarfile.SYMTYPE, 'outside'
            archive.addfile(member)
        with pytest.raises(ValueError, match='links and special'):
            artifacts.inspect_sdist(path, tmp_path / 'unpacked')
        assert not (tmp_path / 'unpacked').exists()


def test_process_tree_stop_always_reaps_parent(monkeypatch):
    calls = []
    class Process:
        pid = 123456
        def poll(self):
            return None
        def kill(self):
            calls.append('kill')
        def wait(self, timeout):
            calls.append('wait')
    def failed_tree(*args, **kwargs):
        calls.append('tree')
        raise OSError('PRIVATE_DIAGNOSTIC')
    if artifacts.os.name == 'nt':
        monkeypatch.setattr(artifacts.subprocess, 'run', failed_tree)
    else:
        monkeypatch.setattr(artifacts.os, 'killpg', failed_tree)
    with pytest.raises(OSError):
        artifacts.stop_process_tree(Process())
    assert calls == ['tree', 'kill', 'wait']


def test_archive_failure_keeps_uninstalled_environments_not_run(tmp_path, monkeypatch):
    wheel, sdist = synthetic_inputs(tmp_path)
    calls = []
    fake_process_boundary(monkeypatch, wheel, calls)
    wheel.write_bytes(b'TEST_ONLY_SECRET PRIVATE_DIAGNOSTIC')
    result = artifacts.verify(tmp_path / 'run', wheel, sdist, Path('C:/fake/uv.exe'), offline=True)
    assert result['status'] == 'failed' and result['failed_stage'] == 'inspect-inputs'
    assert result['stages'][-1]['status'] == 'failed'
    assert all(state['status'] == 'not_run' and not any(state[key] for key in artifacts.CHECKS)
               for state in result['environments'].values())
    assert 'PRIVATE_DIAGNOSTIC' not in json.dumps(result)


def test_offline_cache_failure_is_explicit_without_network_fallback(tmp_path, monkeypatch):
    wheel, sdist = synthetic_inputs(tmp_path)
    calls = []
    fake_process_boundary(monkeypatch, wheel, calls, failure='cache')
    result = artifacts.verify(tmp_path / 'run', wheel, sdist, Path('C:/fake/uv.exe'), offline=True)
    assert result['status'] == 'failed' and result['failed_stage'] == 'wheel-sync'
    assert result['stages'][-1]['category'] == 'offline_cache_unavailable'
    assert all('--offline' in process.command for process, _ in calls if process.command[0].endswith('uv.exe'))
    assert result['environments']['sdist']['status'] == 'not_run'
    assert all(result['environments']['wheel'][key] is False for key in artifacts.CHECKS)
    assert 'PRIVATE_DIAGNOSTIC' not in json.dumps(result)
    assert not any('install' in process.command for process, _ in calls)


@pytest.mark.async_runtime
@pytest.mark.parametrize('mutation', [None, 'no-change', 'wrong-mode', 'leaked-output', 'denial-success', 'not-closed', 'wrong-whitelist', 'extra-field'])
def test_artifact_helper_positive_switch_contract(mutation):
    cli = SimpleNamespace(mode='user')
    manager = SimpleNamespace(_sessions={'TEST_SWITCH_ID': SimpleNamespace(physical=SimpleNamespace(
        transport=SimpleNamespace(switch_cli=cli)))})
    calls, queries = [], []
    class Session:
        async def initialize(self):
            return SimpleNamespace(serverInfo=SimpleNamespace(version='0.1.0'))
        async def call_tool(self, name, arguments):
            calls.append((name, arguments))
            code = None
            if name == 'list_nodes':
                data = {'nodes': [{'name': 'switch-smoke', 'group': 'switch-group', 'tags': [], 'description': '', 'os_type': 'ios'}]}
            elif name == 'list_switch_command':
                data = {'name': 'switch-smoke', 'whitelist': ['show other'] if mutation == 'wrong-whitelist' else ['show version']}
                if mutation == 'extra-field':
                    data['host'] = 'TEST_ONLY_PRIVATE'
            elif name == 'connect_node':
                data = {'session_id': 'TEST_SWITCH_ID', 'mode': 'user'}
            elif name == 'execute_command':
                data = None
                if arguments['command'] == 'show version':
                    queries.append(arguments)
                    data = {'stdout': f'artifact-switch 中文 {len(queries)}\nbody > # text', 'stderr': '',
                            'exit_code': None, 'timed_out': False, 'output_limited': False,
                            'duration_ms': 1, 'remote_process_may_continue': True}
                    if mutation == 'leaked-output':
                        data['stdout'] += 'Password: TEST_ONLY_ENABLE_PASSWORD'
                elif mutation != 'denial-success':
                    code = 'COMMAND_REJECTED'
            elif name == 'set_switch_privilege':
                mode = 'privileged' if arguments['enabled'] else 'user'
                cli.mode = 'user' if mutation == 'wrong-mode' else mode
                data = {'mode': mode, 'changed': mutation != 'no-change', 'reason': None}
            else:
                data = {'session_id': 'TEST_SWITCH_ID', 'closed': mutation != 'not-closed'}
            payload = {'ok': code is None, 'operation_id': str(uuid.uuid4()), 'data': data,
                       'error': {'code': code} if code else None, 'audit_warning': False}
            return SimpleNamespace(structuredContent=payload, content=[SimpleNamespace(text=json.dumps(payload))], isError=code is not None)
    @asynccontextmanager
    async def client():
        yield Session()
    operation = helper_functions()['exercise_switch'](client, '0.1.0', manager)
    if mutation:
        with pytest.raises(AssertionError):
            asyncio.run(operation)
    else:
        assert asyncio.run(operation) == 'TEST_SWITCH_ID'
        assert [name for name, _ in calls] == ['list_nodes', 'list_switch_command', 'connect_node', 'execute_command',
            'set_switch_privilege', 'execute_command', 'execute_command', 'set_switch_privilege', 'execute_command', 'close_session']


@pytest.mark.parametrize('field,value', [('switch_pty', False), ('switch_privilege', False),
    ('pty_count', 0), ('privilege_changes', 0), ('credential_submissions', 2), ('ssh_connections', 1)])
def test_positive_switch_evidence_required_in_summary(tmp_path, field, value):
    summary = installed_summary(tmp_path)
    artifacts.validate_summary(summary, tmp_path, '0.1.0')
    summary[field] = value
    with pytest.raises(AssertionError):
        artifacts.validate_summary(summary, tmp_path, '0.1.0')


def installed_summary(prefix):
    return {'package': str(prefix / 'Lib/site-packages/ssh_mcp_server/__init__.py'),
        'distribution': str(prefix / 'Lib/site-packages'), 'version': '0.1.0',
        'tools': ['list_nodes', 'connect_node', 'execute_command', 'close_session', 'set_switch_privilege', 'list_switch_command'],
        **{key: True for key in artifacts.CHECKS if not key.startswith('cli_')},
        'ssh_connections': 2, 'exec_count': 1, 'pty_count': 1, 'privilege_changes': 2,
        'credential_submissions': 1, 'sessions': 0, 'physicals': 0, 'reservations': 0, 'owned_tasks': 0,
        'legacy_samples': artifacts.expected_legacy_samples()}


@pytest.mark.parametrize('failure', ['legacy-incomplete', 'legacy-wrong'])
def test_invalid_legacy_evidence_fails_installed_environment(tmp_path, monkeypatch, failure):
    wheel, sdist = synthetic_inputs(tmp_path)
    calls = []
    fake_process_boundary(monkeypatch, wheel, calls, failure)
    run = tmp_path / 'run'
    result = artifacts.verify(run, wheel, sdist, Path('C:/fake/uv.exe'), offline=True)
    assert result['status'] == 'failed' and result['failed_stage'] == 'wheel-summary'
    assert result['environments']['wheel']['status'] == 'failed'
    assert result['environments']['wheel']['legacy_interop'] is False
    assert result['environments']['sdist']['status'] == 'not_run'
    assert result['temporary_inputs_removed'] is True
    assert not list((run / 'wheel-work').glob('*/env'))
    assert not list((run / 'wheel-work').glob('*/inventory.json'))
    assert not list((run / 'wheel-work').glob('*/config.json'))
    assert 'TEST_ONLY_SECRET' not in (run / 'result.json').read_text()


@pytest.mark.async_runtime
@pytest.mark.parametrize('sample', helper_functions()['LEGACY_SAMPLES'], ids=lambda sample: sample[0])
@pytest.mark.parametrize('mutation', [None, 'wrong-os', 'wrong-mode', 'wrong-query-mode', 'not-synced',
    'text-mismatch', 'business-failure', 'wrong-first-body', 'repeated-body', 'leaked-banner', 'exit-code',
    'stderr', 'timed-out', 'limited', 'wrong-duration', 'not-closed'])
def test_legacy_helper_HTTP_readonly_contract(sample, mutation):
    name, os_type, *_ = sample
    query = 'show version' if os_type == 'ios' else 'display version'
    cli = SimpleNamespace(mode='user', synced=mutation != 'not-synced', discarded=False)
    physical = SimpleNamespace(transport=SimpleNamespace(switch_cli=cli))
    manager = SimpleNamespace(_sessions={'TEST_LEGACY_ID': SimpleNamespace(physical=physical)})
    calls, queries = [], []
    class Session:
        async def initialize(self):
            return SimpleNamespace(serverInfo=SimpleNamespace(version='0.1.0'))
        async def call_tool(self, tool, arguments):
            calls.append((tool, arguments))
            if tool == 'list_nodes':
                data = {'nodes': [{'name': name, 'group': 'legacy-group', 'tags': [], 'description': '',
                                  'os_type': 'linux' if mutation == 'wrong-os' else os_type}]}
            elif tool == 'connect_node':
                data = {'session_id': 'TEST_LEGACY_ID', 'idle_timeout_s': 1800,
                        'mode': 'privileged' if mutation == 'wrong-mode' else 'user',
                        'query_mode': 'all' if mutation == 'wrong-query-mode' else 'whitelist'}
            elif tool == 'execute_command':
                assert arguments == {'session_id': 'TEST_LEGACY_ID', 'command': query}
                queries.append(arguments)
                index = 1 if mutation == 'repeated-body' else len(queries)
                data = {'stdout': f'模拟版本 {index}\nbody > # text', 'stderr': '', 'exit_code': None,
                        'timed_out': False, 'output_limited': False, 'remote_process_may_continue': True, 'duration_ms': 1}
                if mutation == 'wrong-first-body':
                    data['stdout'] = 'different version'
                elif mutation == 'leaked-banner':
                    data['stdout'] += 'PRIVATE_LOGIN_BANNER'
                for fault, field, value in [('exit-code', 'exit_code', 0), ('stderr', 'stderr', 'unexpected'),
                    ('timed-out', 'timed_out', True), ('limited', 'output_limited', True), ('wrong-duration', 'duration_ms', True)]:
                    if mutation == fault:
                        data[field] = value
            else:
                assert tool == 'close_session' and arguments == {'session_id': 'TEST_LEGACY_ID'}
                data = {'session_id': 'TEST_LEGACY_ID', 'closed': mutation != 'not-closed'}
            failed = mutation == 'business-failure' and tool == 'connect_node'
            payload = {'ok': not failed, 'operation_id': str(uuid.uuid4()), 'data': None if failed else data,
                       'error': {'code': 'SSH_PROFILE_INCOMPATIBLE'} if failed else None, 'audit_warning': False}
            return SimpleNamespace(structuredContent=payload, isError=failed,
                content=[SimpleNamespace(text='{}' if mutation == 'text-mismatch' else json.dumps(payload))])
    @asynccontextmanager
    async def client():
        yield Session()
    operation = helper_functions()['exercise_legacy'](client, '0.1.0', sample, manager)
    if mutation:
        with pytest.raises(AssertionError):
            asyncio.run(operation)
    else:
        sid, returned_physical, evidence = asyncio.run(operation)
        assert sid == 'TEST_LEGACY_ID' and returned_physical is physical
        assert evidence == artifacts.expected_legacy_samples()[name]['queries']
        assert calls == [('list_nodes', {'name': name}), ('connect_node', {'name': name}),
            ('execute_command', {'session_id': sid, 'command': query}),
            ('execute_command', {'session_id': sid, 'command': query}), ('close_session', {'session_id': sid})]


@pytest.mark.parametrize('sample', helper_functions()['LEGACY_SAMPLES'], ids=lambda sample: sample[0])
@pytest.mark.parametrize('mutation', [None, 'client-send_cipher', 'client-recv_cipher', 'client-send_mac', 'client-recv_mac',
                                     'server-send_cipher', 'server-recv_cipher', 'server-send_mac', 'server-recv_mac', 'signature'])
def test_legacy_helper_requires_both_peers_and_directions(sample, mutation):
    cipher = sample[-1]
    peers = {}
    for name in ('client', 'server'):
        values = {'send_cipher': cipher, 'recv_cipher': cipher, 'send_mac': 'hmac-sha1', 'recv_mac': 'hmac-sha1'}
        if mutation and mutation.startswith(name + '-'):
            values[mutation.split('-', 1)[1]] = 'unexpected'
        peers[name] = SimpleNamespace(get_extra_info=values.get,
            get_server_host_key=lambda: SimpleNamespace(sig_algorithm=b'rsa-sha2-256' if mutation == 'signature' else b'ssh-rsa'))
    if mutation and (mutation != 'signature' or sample[3] == 'legacy-kex'):
        with pytest.raises(AssertionError):
            helper_functions()['negotiation_evidence'](sample, peers['client'], peers['server'])
    else:
        assert helper_functions()['negotiation_evidence'](sample, peers['client'], peers['server']) == (
            artifacts.expected_legacy_samples()[sample[0]]['negotiation'])


LEGACY_BAD_FIELDS = [
    ('os_type', 'linux'), ('cli_profile', 'vrp'), ('ssh_profile', 'standard'), ('discovered', False),
    ('negotiation.offered_kex', ['diffie-hellman-group14-sha1', 'diffie-hellman-group1-sha1']),
    ('negotiation.kex', 'unknown'), ('negotiation.kex_evidence', 'advertisement_only'),
    ('negotiation.peers.client.send_cipher', 'aes256-ctr'), ('negotiation.peers.client.recv_cipher', 'aes256-ctr'),
    ('negotiation.peers.server.send_cipher', 'aes256-ctr'), ('negotiation.peers.server.recv_cipher', 'aes256-ctr'),
    ('negotiation.peers.client.send_mac', 'unknown'), ('negotiation.peers.client.recv_mac', 'unknown'),
    ('negotiation.peers.server.send_mac', 'unknown'), ('negotiation.peers.server.recv_mac', 'unknown'),
    ('negotiation.host_key_signature', 'unknown'), ('mode', 'privileged'), ('query_mode', 'all'),
    ('ssh_connections', 2), ('connect_attempts', 2), ('password_authentications', 0), ('pty_count', True),
    ('pty.command', 'show version'), ('pty.term_type', None), ('pty.term_size', [40, 120, 0, 0]), ('pty.env', {'LEAK': 'value'}),
    ('commands', []), ('same_session_id', False), ('exact_stdout', False), ('queries', []),
    ('queries.0.stdout_sha256', '0' * 64), ('queries.1.stdout_sha256', '0' * 64), ('queries.0.stdout_chars', 0),
    ('queries.1.stdout_lines', 1), ('queries.0.exit_code', 0), ('queries.1.exit_code', 0), ('queries.0.stderr', 'error'),
    ('queries.1.timed_out', True), ('queries.1.output_limited', True), ('queries.0.remote_process_may_continue', False),
    ('trust.node_fingerprint_matched', False), ('trust.pin_matched', False), ('trust.pins', True),
    ('audit.pairs', 4), ('audit.tool_pairs.execute_command', 1), ('audit.same_session_ref', False), ('audit.redacted', False),
    *[('cleanup.' + key, False) for key in ('normal_exit', 'terminal_closed', 'ssh_closed', 'server_ssh_closed',
        'http_port_released', 'trust_lock_released', 'audit_file_released', 'watcher_closed')],
    *[('cleanup.' + key, 1) for key in ('sessions', 'physicals', 'reservations', 'owned_tasks', 'handlers')],
]


@pytest.mark.parametrize('sample', ['ios-cbc', 'comware-cbc', 'ios-kex'])
@pytest.mark.parametrize('path,value', LEGACY_BAD_FIELDS)
@pytest.mark.parametrize('missing', [False, True], ids=['wrong', 'missing'])
def test_legacy_summary_requires_complete_exact_sample_evidence(tmp_path, sample, path, value, missing):
    summary = installed_summary(tmp_path)
    target = summary['legacy_samples'][sample]
    parts = path.split('.')
    for key in parts[:-1]:
        target = target[int(key)] if isinstance(target, list) else target[key]
    key = int(parts[-1]) if isinstance(target, list) else parts[-1]
    if missing:
        del target[key]
    else:
        target[key] = value
    with pytest.raises(AssertionError):
        artifacts.validate_summary(summary, tmp_path, '0.1.0')


@pytest.mark.parametrize('mutation', ['missing-cbc', 'missing-comware', 'missing-kex', 'no-samples',
    'extra-sample', 'extra-evidence', 'interop-false', 'interop-integer', 'sample-integer', 'repeat-body'])
def test_legacy_summary_cannot_pass_with_other_samples_or_claims(tmp_path, mutation):
    summary = installed_summary(tmp_path)
    if mutation.startswith('missing-'):
        del summary['legacy_samples'][{'missing-cbc': 'ios-cbc', 'missing-comware': 'comware-cbc', 'missing-kex': 'ios-kex'}[mutation]]
    elif mutation == 'no-samples':
        del summary['legacy_samples']
    elif mutation == 'extra-sample':
        summary['legacy_samples']['unknown'] = {}
    elif mutation == 'extra-evidence':
        summary['legacy_samples']['ios-kex']['fingerprint'] = 'PRIVATE_DIAGNOSTIC'
    elif mutation == 'interop-false':
        summary['legacy_interop'] = False
    elif mutation == 'interop-integer':
        summary['legacy_interop'] = 1
    elif mutation == 'sample-integer':
        summary['legacy_samples']['ios-kex']['exact_stdout'] = 1
    else:
        sample = summary['legacy_samples']['ios-kex']
        sample['queries'][1] = sample['queries'][0].copy()
    with pytest.raises(AssertionError):
        artifacts.validate_summary(summary, tmp_path, '0.1.0')
