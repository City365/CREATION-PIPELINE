"""Deletion boundaries: retain business data, bytecode-only modules and linked paths."""
import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('clean_rebuildable', Path(__file__).with_name('clean-rebuildable.py'))
clean = importlib.util.module_from_spec(spec)
spec.loader.exec_module(clean)


class CleanupBoundaries(unittest.TestCase):
    def test_candidates_require_sources_and_preserve_data(self):
        with tempfile.TemporaryDirectory() as temp:
            before = clean.ROOT
            clean.ROOT = Path(temp).resolve()
            try:
                for name in ('app', 'data', 'vendor', '.venv'):
                    folder = clean.ROOT / name
                    (folder / '__pycache__').mkdir(parents=True)
                    (folder / 'sample.py').write_text('pass')
                    (folder / '__pycache__/sample.cpython-311.pyc').write_bytes(b'cache')
                orphan = clean.ROOT / 'orphan/__pycache__'
                orphan.mkdir(parents=True)
                (orphan / 'only.cpython-311.pyc').write_bytes(b'cache')
                found = [p.relative_to(clean.ROOT).as_posix() for p, _ in clean.candidates()]
                self.assertEqual(found, ['app/__pycache__'])
            finally:
                clean.ROOT = before

    def test_outside_workspace_rejected(self):
        with self.assertRaises(ValueError):
            clean.safe(clean.ROOT.parent / 'outside')

    def test_nested_links_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            before = clean.ROOT
            clean.ROOT = Path(temp).resolve()
            try:
                folder = clean.ROOT / 'cache'
                folder.mkdir()
                target = clean.ROOT / 'business.txt'
                target.write_text('keep')
                try:
                    (folder / 'link').symlink_to(target)
                except OSError:
                    self.skipTest('Symlink creation not permitted')
                with self.assertRaises(ValueError):
                    clean.safe(folder)
                self.assertEqual(target.read_text(), 'keep')
            finally:
                clean.ROOT = before


if __name__ == '__main__':
    unittest.main()
