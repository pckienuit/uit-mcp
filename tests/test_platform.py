"""Portable paths use synthetic homes; no host user data or network."""
from pathlib import Path
from types import SimpleNamespace
import sqlite3

import pytest

from uit_mcp import platform as portable


@pytest.mark.parametrize('system,relative', [
    ('win32', 'AppData/Local/uit-mcp'),
    ('darwin', 'Library/Caches/uit-mcp'),
    ('linux', '.cache/uit-mcp'),
])
def test_cache_defaults(monkeypatch, tmp_path, system, relative):
    monkeypatch.delenv('UIT_MCP_CACHE_DIR', raising=False)
    monkeypatch.delenv('LOCALAPPDATA', raising=False)
    monkeypatch.setattr(portable.sys, 'platform', system)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    assert portable.cache_dir() == tmp_path / relative

def test_overrides_and_windows_env(monkeypatch, tmp_path):
    monkeypatch.setattr(portable.sys, 'platform', 'win32')
    monkeypatch.setenv('UIT_MCP_CACHE_DIR', str(tmp_path / 'custom'))
    assert portable.cache_dir() == tmp_path / 'custom'
    monkeypatch.delenv('UIT_MCP_CACHE_DIR')
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local'))
    assert portable.cache_dir() == tmp_path / 'local/uit-mcp'
    assert portable.courses_dir() == tmp_path / 'courses'
    monkeypatch.delenv('UIT_COURSES_DIR')
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    assert portable.courses_dir() == tmp_path / 'UIT_Courses'
    assert portable.zalo_data_dir() == tmp_path / 'missing-zalo'


@pytest.mark.parametrize('system,relative', [
    ('linux', '.config/ZaloData'),
    ('darwin', 'Library/Application Support/ZaloData'),
    ('win32', 'AppData/Roaming/ZaloData'),
])
def test_zalo_defaults(monkeypatch, tmp_path, system, relative):
    for key in ('ZALO_DATA_DIR', 'APPDATA', 'LOCALAPPDATA'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(portable.sys, 'platform', system)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    assert portable.zalo_data_dir() == tmp_path / relative


def test_windows_zalo_probe_order(monkeypatch, tmp_path):
    monkeypatch.delenv('ZALO_DATA_DIR')
    monkeypatch.setattr(portable.sys, 'platform', 'win32')
    monkeypatch.setenv('APPDATA', str(tmp_path / 'roaming'))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local'))
    primary = tmp_path / 'roaming/ZaloData'
    secondary = tmp_path / 'local/ZaloData'
    third = tmp_path / 'local/ZaloPC'
    assert portable.zalo_data_dir() == primary
    third.mkdir(parents=True)
    assert portable.zalo_data_dir() == third
    secondary.mkdir()
    assert portable.zalo_data_dir() == secondary
    primary.mkdir(parents=True)
    assert portable.zalo_data_dir() == primary


def test_ffmpeg_override_requires_file(monkeypatch, tmp_path):
    monkeypatch.setattr(portable.shutil, 'which', lambda _: 'ffmpeg-on-path')
    monkeypatch.setenv('UIT_FFMPEG_PATH', str(tmp_path))
    assert portable.ffmpeg_path() == 'ffmpeg-on-path'
    binary = tmp_path / 'ffmpeg.exe'
    binary.touch()
    monkeypatch.setenv('UIT_FFMPEG_PATH', str(binary))
    assert portable.ffmpeg_path() == str(binary)
    monkeypatch.delenv('UIT_FFMPEG_PATH')
    monkeypatch.setattr(portable.shutil, 'which', lambda _: None)
    assert portable.ffmpeg_path() is None


@pytest.mark.parametrize('faculty,host', [
    ('fce', 'fce'), ('cs', 'cs'), ('se', 'se'), ('is', 'httt'), ('mmt', 'nc'), ('ise', 'fit'),
])
def test_faculty_presets(monkeypatch, faculty, host):
    monkeypatch.setenv('UIT_FACULTY', faculty)
    url = portable.faculty_notice_url()
    assert url is not None and url.startswith('https://' + host + '.uit.edu.vn/')


def test_faculty_opt_in_and_override(monkeypatch):
    assert portable.faculty_notice_url() is None
    monkeypatch.setenv('UIT_FACULTY', 'unknown')
    assert portable.faculty_notice_url() is None
    monkeypatch.setenv('UIT_FACULTY_NOTICE_URL', 'https://example.edu/notices/')
    assert portable.faculty_notice_url() == 'https://example.edu/notices/'


def test_non_posix_permissions_never_call_missing_api(monkeypatch, tmp_path):
    monkeypatch.setattr(portable, 'os', SimpleNamespace(name='nt'))
    # No fchmod attribute: Windows branch must not even resolve it.
    portable.fchmod_private(-1)
    portable.chmod_private_dir(tmp_path / 'missing')
    portable.chmod_private_file(tmp_path / 'missing')
    from uit_mcp.auth import private_write
    path = tmp_path / 'private/cookies.json'
    private_write(path, '[]')
    assert path.read_text(encoding='utf-8') == '[]'


@pytest.mark.skipif(__import__('os').name != 'posix', reason='POSIX permission bits')
def test_private_permissions(tmp_path):
    import stat
    from uit_mcp.auth import private_write
    from uit_mcp.zalo_graph import ZaloGraph
    path = tmp_path / 'private/cookies.json'
    private_write(path, '[]')
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    graph = ZaloGraph(tmp_path / 'graph/index.db')
    assert stat.S_IMODE(graph.path.stat().st_mode) == 0o600
    with graph._db() as db:
        db.execute("INSERT INTO meta VALUES('test','private')")
        for suffix in ('-wal', '-shm'):
            assert stat.S_IMODE(Path(str(graph.path) + suffix).stat().st_mode) == 0o600
    with path.open('r') as stream:
        portable.fchmod_private(stream.fileno())


def test_sqlite_uri_reserved_characters_and_readonly(tmp_path):
    from contextlib import closing
    from uit_mcp.zalo_local import ZaloLocalDB
    from uit_mcp.zalo_graph import ZaloGraph
    # Spaces, #, %, Unicode must round-trip on native OS, including Windows drives.
    path = tmp_path / 'dữ liệu # 100%.db'
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE example(value TEXT)')
    uri = path.absolute().as_uri() + '?mode=ro'
    assert '%23' in uri and '%25' in uri and '%20' in uri
    with closing(ZaloLocalDB(tmp_path)._open(path)) as db:
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            db.execute('DROP TABLE example')
    if __import__('os').name == 'nt':
        assert uri.startswith('file:///') and path.drive.replace(':', '') in uri
        assert chr(92) not in uri
    graph = ZaloGraph(tmp_path / 'graph # 100%/index.db')
    assert graph.stats()['messages'] == 0


@pytest.mark.parametrize('system', ['win32', 'darwin', 'linux'])
async def test_notification_disabled(monkeypatch, system):
    monkeypatch.setattr(portable.sys, 'platform', system)
    async def forbidden(*args, **kwargs):
        raise AssertionError('Notification disabled')
    monkeypatch.setattr(portable.asyncio, 'create_subprocess_exec', forbidden)
    await portable.desktop_notify('title', 'message')


@pytest.mark.parametrize('system,binary', [('linux', 'notify-send'), ('darwin', 'osascript')])
async def test_notification_dispatch_and_reap(monkeypatch, system, binary):
    monkeypatch.delenv('UIT_MCP_NO_NOTIFY')
    monkeypatch.setattr(portable.sys, 'platform', system)
    monkeypatch.setattr(portable.shutil, 'which', lambda command: command)
    calls = []
    class Process:
        returncode = 0
        async def wait(self):
            calls.append('wait')
    async def spawn(*args, **kwargs):
        calls.append(args)
        return Process()
    monkeypatch.setattr(portable.asyncio, 'create_subprocess_exec', spawn)
    await portable.desktop_notify('title', 'untrusted "message"')
    assert calls[0][0] == binary and calls[1] == 'wait'
    assert 'untrusted "message"' in calls[0]


async def test_notification_missing_getuid_and_spawn_failure(monkeypatch):
    monkeypatch.delenv('UIT_MCP_NO_NOTIFY')
    monkeypatch.setattr(portable.sys, 'platform', 'linux')
    monkeypatch.setattr(portable, 'os', SimpleNamespace(getenv=lambda _: None, environ={}))
    monkeypatch.setattr(portable.shutil, 'which', lambda _: 'notify-send')
    async def spawn(*args, **kwargs):
        raise OSError('No desktop session')
    monkeypatch.setattr(portable.asyncio, 'create_subprocess_exec', spawn)
    await portable.desktop_notify('title', 'message')


async def test_faculty_not_fetched_by_default(tmp_path):
    import httpx
    from uit_mcp.auth import Auth
    from uit_mcp.portal import Portal
    calls = []
    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(200, text='<a href="/bai-viet/test">Notice</a>')
    auth = Auth(cookie_file=tmp_path / 'cookies.json', transport=httpx.MockTransport(handler))
    try:
        result = await Portal(auth).notices()
        assert len(result) == 1 and calls == ['portal.uit.edu.vn']
    finally:
        await auth.close()
