"""Synthetic archive contracts; never install packages or contact indexes."""
import importlib.util
import io
import tarfile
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
        archive.writestr('ssh_mcp_server/commands.py', '')
        archive.writestr('ssh_mcp_server-0.1.0.dist-info/METADATA',
            'Name: ssh-mcp-server\nVersion: 0.1.0\nRequires-Python: >=3.14\n')
        archive.writestr('ssh_mcp_server-0.1.0.dist-info/entry_points.txt',
            '[console_scripts]\nssh-mcp-server = ssh_mcp_server:main\n')
    assert artifacts.inspect_wheel(path)['version'] == '0.1.0'
    sdist = tmp_path / 'clean.tar.gz'
    with tarfile.open(sdist, 'w:gz') as archive:
        archive.addfile(tarfile.TarInfo('ssh_mcp_server-0.1.0/src/ssh_mcp_server/commands.py'), io.BytesIO(b''))
    with tarfile.open(sdist) as archive:
        artifacts.safe_names(archive.getnames())
    compile(artifacts.HELPER, '<artifact-helper>', 'exec')
