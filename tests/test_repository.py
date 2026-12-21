"""Public source must stay independent of any developer's workstation."""
from pathlib import Path
import re


def test_no_personal_workstation_paths():
    root = Path(__file__).resolve().parents[1]
    files = [p for folder in ('src', 'tests') for p in (root / folder).rglob('*.py')]
    files += [root / 'README.md', root / '.env.example', root / 'pyproject.toml', root / 'uv.lock']
    files += list((root / '.github').rglob('*')) if (root / '.github').exists() else []
    files = [p for p in files if p.is_file()]
    pattern = re.compile(r'/home/[A-Za-z0-9._-]+(?:/|$)|/Users/[A-Za-z0-9._-]+(?:/|$)|[A-Za-z]:\\\\Users\\\\[A-Za-z0-9._-]+(?:\\\\|$)|/mnt/[A-Za-z0-9._-]+(?:/|$)')

    # Local file URLs only matter in lockfiles; other file URLs may be source refs.
    for path in files:
        text = path.read_text(encoding='utf-8')
        if path.name == 'uv.lock':
            assert not re.search(r'file://', text), path.relative_to(root)
        assert not pattern.search(text), path.relative_to(root)
