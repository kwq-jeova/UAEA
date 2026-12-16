import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from rtx import check_baseline


@contextmanager
def fixture():
    previous = Path.cwd()
    with tempfile.TemporaryDirectory() as tmp:
        try:
            os.chdir(tmp)
            def git(*args):
                return subprocess.check_output(['git', '-c', 'user.name=Fixture',
                    '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false',
                    '-c', 'core.hooksPath=/dev/null', *args], text=True).strip()
            git('init','-q')
            Path('core').write_text('base')
            git('add','core')
            git('commit','-qm','fixture')
            yield git,git('rev-parse','HEAD')
        finally:
            os.chdir(previous)


class Baseline(unittest.TestCase):
    def test_packaging_only(self):
        with fixture() as (git,base):
            check_baseline(base)
            folder = Path('scripts/research/sky_transfer')
            folder.mkdir(parents=True)
            (folder/'notes').write_text('test')
            git('add',str(folder))
            git('commit','-qm','package')
            check_baseline(base)

    def test_dirty_or_other_tree(self):
        with fixture() as (git,base):
            Path('core').write_text('changed')
            with self.assertRaises(RuntimeError):
                check_baseline(base)
            git('add','core')
            git('commit','-qm','changed')
            with self.assertRaises(subprocess.CalledProcessError):
                check_baseline(base)
