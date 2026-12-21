"""OS-specific paths, private POSIX modes and optional desktop notifications."""
import asyncio
import os
import shutil
import sys
from pathlib import Path


def cache_dir() -> Path:
    if value := os.getenv('UIT_MCP_CACHE_DIR'):
        return Path(value).expanduser()
    if sys.platform == 'win32':
        return Path(os.getenv('LOCALAPPDATA') or Path.home() / 'AppData/Local') / 'uit-mcp'
    if sys.platform == 'darwin':
        return Path.home() / 'Library/Caches/uit-mcp'
    return Path.home() / '.cache/uit-mcp'


def courses_dir() -> Path:
    return Path(os.getenv('UIT_COURSES_DIR') or Path.home() / 'UIT_Courses').expanduser()


def zalo_data_dir() -> Path:
    if value := os.getenv('ZALO_DATA_DIR'):
        return Path(value).expanduser()
    home = Path.home()
    if sys.platform == 'win32':
        roaming = Path(os.getenv('APPDATA') or home / 'AppData/Roaming')
        local = Path(os.getenv('LOCALAPPDATA') or home / 'AppData/Local')
        candidates = [roaming / 'ZaloData', local / 'ZaloData', local / 'ZaloPC']
    elif sys.platform == 'darwin':
        candidates = [home / 'Library/Application Support/ZaloData']
    else:
        candidates = [home / '.config/ZaloData']
    return next((path for path in candidates if path.exists()), candidates[0])


def ffmpeg_path() -> str | None:
    if value := os.getenv('UIT_FFMPEG_PATH'):
        path = Path(value).expanduser()
        if path.is_file():
            return str(path)
    return shutil.which('ffmpeg')


def faculty_notice_url() -> str | None:
    if value := os.getenv('UIT_FACULTY_NOTICE_URL'):
        return value
    return {
        'fce': 'https://fce.uit.edu.vn/category/hoc-vu/',
        'cs': 'https://cs.uit.edu.vn/',
        'se': 'https://se.uit.edu.vn/',
        'is': 'https://httt.uit.edu.vn/',
        'mmt': 'https://nc.uit.edu.vn/',
        'ise': 'https://fit.uit.edu.vn/',
    }.get(os.getenv('UIT_FACULTY', '').strip().lower())


def is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def check_no_link_chain(path: Path, stop_at: Path | None = None):
    path = Path(path)
    stop_at = Path(stop_at) if stop_at is not None else None
    current = path
    while True:
        if is_link(current):
            raise ValueError('Symlink or junction refused')
        if stop_at is not None and current == stop_at:
            break
        if current.parent == current:
            break
        current = current.parent


def chmod_private_dir(path: Path):
    if os.name == 'posix':
        path.chmod(0o700)


def chmod_private_file(path: Path):
    if os.name == 'posix':
        path.chmod(0o600)


def fchmod_private(fd: int):
    if os.name == 'posix':
        os.fchmod(fd, 0o600)


async def desktop_notify(title: str, message: str):
    """Best effort only; await/reap child so failures never leak task warnings."""
    if os.getenv('UIT_MCP_NO_NOTIFY') == '1':
        return
    env = os.environ.copy()
    if sys.platform.startswith('linux'):
        binary = shutil.which('notify-send')
        if not binary:
            return
        if hasattr(os, 'getuid'):
            env.setdefault('DBUS_SESSION_BUS_ADDRESS', f'unix:path=/run/user/{os.getuid()}/bus')
        args = [binary, '-a', 'UIT MCP', '-t', '3000', title, str(message)[:240]]
    elif sys.platform == 'darwin':
        binary = shutil.which('osascript')
        if not binary:
            return
        # argv keeps untrusted chat text out of AppleScript source.
        script = 'on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run'
        args = [binary, '-e', script, title, str(message)[:240]]
    else:
        return
    process = None
    try:
        process = await asyncio.create_subprocess_exec(*args, env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(process.wait(), timeout=5)
    except (OSError, RuntimeError, TimeoutError):
        if process is not None and process.returncode is None:
            try:
                process.kill()
                await process.wait()
            except (OSError, ProcessLookupError):
                pass
