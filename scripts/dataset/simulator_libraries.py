"""Locate ns-3 shared libraries across platform-specific build layouts."""
from pathlib import Path


def library_path(root: Path, name: str) -> Path:
    build = root / 'ns-3-dev' / 'build'
    filename = f'libns3.48-{name}-optimized.so'
    candidates = [build / directory / filename for directory in ('lib', 'lib64')]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f'{filename} missing from {candidates[0].parent} and {candidates[1].parent}')
