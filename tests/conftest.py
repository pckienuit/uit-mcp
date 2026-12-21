"""Never use real credentials, caches or Zalo databases during tests."""
import pytest


@pytest.fixture
def tmp_path(tmp_path_factory):
    # macOS /var may be a symlink; security tests need a canonical safe root.
    return tmp_path_factory.mktemp('uit-test').resolve()


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    for name in ('UIT_USERNAME', 'UIT_PASSWORD', 'UIT_FACULTY', 'UIT_FACULTY_NOTICE_URL', 'UIT_FFMPEG_PATH'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('UIT_MCP_NO_NOTIFY', '1')
    monkeypatch.setenv('UIT_MCP_CACHE_DIR', str(tmp_path / 'cache'))
    monkeypatch.setenv('UIT_COURSES_DIR', str(tmp_path / 'courses'))
    monkeypatch.setenv('ZALO_DATA_DIR', str(tmp_path / 'missing-zalo'))
