"""Preview known rebuildable artifacts; --apply deletes only the audited allowlist.

Run with uv run --with psutil python tools/clean-rebuildable.py [--apply].
Business data, browser profiles, dependencies and evidence are never traversed.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
SKIP = {'.git', '.venv', '.venv-jianying', 'node_modules', 'vendor', 'target',
        'data', 'profiles', 'downloads', 'evidence', 'output', 'outputs',
        '.cache', '.agents', '.claude', '_tmp', 'background-music'}


def linked(path):
    return path.is_symlink() or bool(getattr(path.lstat(), 'st_file_attributes', 0)
                                    & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))


def safe(path):
    """Reject junctions/symlinks at every level, including nested contents."""
    path = Path(os.path.abspath(path))
    if not path.is_relative_to(ROOT) or path == ROOT:
        raise ValueError(f'Outside workspace: {path}')
    for part in (path, *path.parents):
        if part == ROOT:
            break
        if linked(part):
            raise ValueError(f'Linked path: {part}')
    if path.is_dir():
        for base, dirs, files in os.walk(path, followlinks=False):
            for name in dirs + files:
                item = Path(base) / name
                if linked(item):
                    raise ValueError(f'Linked content: {item}')
    return path


def candidates():
    for base, dirs, _files in os.walk(ROOT, followlinks=False):
        dirs[:] = [d for d in dirs if d not in SKIP and not d.startswith('data-backup-')
                   and not linked(Path(base) / d)]
        for name in list(dirs):
            folder = Path(base) / name
            if name == '__pycache__':
                items = list(folder.iterdir())
                # Preserve bytecode-only packages: every cache must have its source.
                if items and all(f.is_file() and f.suffix == '.pyc'
                                 and (folder.parent / (f.name.split('.')[0] + '.py')).is_file()
                                 for f in items):
                    yield folder, 'CPython bytecode; corresponding source exists'
                dirs.remove(name)
            elif name == '.pytest_cache':
                if (folder / 'CACHEDIR.TAG').is_file():
                    yield folder, 'pytest generated cache, identified by CACHEDIR.TAG'
                dirs.remove(name)
    archive = ROOT / 'Concat/src/target/debug/libconcat.rlib'
    if archive.is_file() and archive.with_name('concat.exe').is_file():
        with archive.open('rb') as stream:
            if stream.read(8) == b'!<arch>\n':
                yield archive, 'Rust link-time archive; executable and runtime DLLs retained'
    incremental = ROOT / 'Concat/src/target/quick/incremental'
    if incremental.is_dir() and incremental.parent.joinpath('concat-cli.exe').is_file():
        yield incremental, 'Rust incremental compilation cache; quick runtime retained'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    # Never delete a versioned file, even inside a generated-looking directory.
    tracked = {ROOT / p for p in subprocess.check_output(
        ['git', 'ls-files', '-z'], cwd=ROOT).decode('utf-8').split('\0') if p}
    if args.apply:
        import psutil
        builders = [p.pid for p in psutil.process_iter(['name'])
                    if (p.info['name'] or '').lower() in ('cargo.exe', 'rustc.exe', 'cargo', 'rustc')]
        if builders:
            raise RuntimeError(f'Rust build active; refusing cleanup: {builders}')
    report = {'at': datetime.now(timezone.utc).isoformat(), 'apply': args.apply,
              'root': str(ROOT), 'items': [], 'errors': [], 'bytes': 0}
    for path, reason in candidates():
        try:
            path = safe(path)
            if any(t == path or t.is_relative_to(path) for t in tracked):
                raise ValueError('Contains Git-tracked content; retained')
            files = list(path.rglob('*')) if path.is_dir() else [path]
            size = sum(f.stat().st_size for f in files if f.is_file())
            if args.apply:
                shutil.rmtree(path) if path.is_dir() else path.unlink()
            report['items'].append({'path': path.relative_to(ROOT).as_posix(),
                                    'bytes': size, 'reason': reason})
            report['bytes'] += size
        except (OSError, ValueError) as exc:
            report['errors'].append({'path': str(path.relative_to(ROOT)), 'error': str(exc)})
    out = ROOT / 'outputs/cleanup'
    out.mkdir(parents=True, exist_ok=True)
    file = out / (datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.json')
    file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'apply': args.apply, 'items': len(report['items']),
                      'bytes': report['bytes'], 'errors': report['errors'],
                      'manifest': str(file)}, ensure_ascii=False, indent=2))
    if report['errors']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
