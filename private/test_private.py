#!/usr/bin/env python3
"""Offline round-trip tests for private.py with throwaway age keys, run in a scratch copy of private/."""
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def run(*args, cwd=None):
    return subprocess.run(list(args), cwd=cwd, capture_output=True, text=True)


@unittest.skipUnless(shutil.which('age') and shutil.which('age-keygen'), 'age is not installed')
class RoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = self.tmp / 'repo'
        (self.repo / 'private').mkdir(parents=True)
        shutil.copy(HERE / 'private.py', self.repo / 'private')
        run('git', 'init', '-q', str(self.repo))
        self.keys = []
        for n in range(2):
            key = self.tmp / f'key{n}'
            run('age-keygen', '-o', str(key))
            self.keys.append(key)
        pubs = [run('age-keygen', '-y', str(k)).stdout.strip() for k in self.keys]
        (self.repo / 'private' / 'recipients').write_text('# test keys\n' + '\n'.join(pubs) + '\n')
        self.src = self.tmp / 'src'
        (self.src / 'sub' / 'deep').mkdir(parents=True)
        (self.src / 'a.md').write_text('alpha\n')
        (self.src / 'sub' / 'deep' / 'b.bin').write_bytes(bytes(range(256)) * 50)
        (self.src / 'sub' / 'run.sh').write_text('#!/bin/sh\n')
        os.chmod(self.src / 'sub' / 'run.sh', 0o755)

    def tool(self, *args):
        return run(sys.executable, '-I', str(self.repo / 'private' / 'private.py'), *args)

    def test_round_trip(self):
        sealed = self.tool('seal', 'demo', str(self.src))
        self.assertEqual(sealed.returncode, 0, sealed.stderr)
        archive = self.repo / 'private' / 'demo.tar.gz.age'
        self.assertTrue(archive.read_bytes().startswith(b'age-encryption.org/v1\n'))
        self.assertNotIn(b'a.md', archive.read_bytes())
        self.assertEqual(list((self.repo / 'private').glob('.*.tmp')), [])
        for key in self.keys:
            dest = self.tmp / f'out-{key.name}'
            opened = self.tool('open', 'demo', str(dest), '-i', str(key))
            self.assertEqual(opened.returncode, 0, opened.stderr)
            self.assertIn('3 files, all checksums match', opened.stdout)
            self.assertEqual((dest / 'a.md').read_text(), 'alpha\n')
            self.assertEqual((dest / 'sub' / 'deep' / 'b.bin').read_bytes(), bytes(range(256)) * 50)
            self.assertTrue(os.access(dest / 'sub' / 'run.sh', os.X_OK))
            self.assertEqual(os.stat(dest).st_mode & 0o777, 0o700)
            self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith('.')], [])

    def test_refusals(self):
        self.assertEqual(self.tool('seal', 'demo', str(self.src)).returncode, 0)
        resealed = self.tool('seal', 'demo', str(self.src))
        self.assertEqual(resealed.returncode, 0, resealed.stderr)
        archive = self.repo / 'private' / 'demo.tar.gz.age'
        pub = run('age-keygen', '-y', str(self.keys[0])).stdout.strip()
        subprocess.run(['age', '-r', pub, '-o', str(archive)], input=b'from another computer', check=True)
        clobber = self.tool('seal', 'demo', str(self.src))
        self.assertEqual(clobber.returncode, 1)
        self.assertIn('not the archive this computer last opened or sealed', clobber.stderr)
        self.assertEqual(archive.read_bytes()[:21], b'age-encryption.org/v1')
        self.assertEqual(self.tool('seal', 'demo', str(self.src), '--force').returncode, 0)
        exists = self.tmp / 'exists'
        exists.mkdir()
        self.assertIn('exists', self.tool('open', 'demo', str(exists), '-i', str(self.keys[0])).stderr)
        inside = self.tool('open', 'demo', str(self.repo / 'plain'), '-i', str(self.keys[0]))
        self.assertIn('inside this repository', inside.stderr)
        stranger = self.tmp / 'stranger'
        run('age-keygen', '-o', str(stranger))
        wrong = self.tool('open', 'demo', str(self.tmp / 'nope' / 'deeper'), '-i', str(stranger))
        self.assertIn('cannot decrypt', wrong.stderr)
        self.assertFalse((self.tmp / 'nope').exists())
        os.symlink('a.md', self.src / 'link')
        self.assertIn('symlinks and special files', self.tool('seal', 'other', str(self.src)).stderr)
        os.unlink(self.src / 'link')
        (self.src / 'bad\nname').write_text('x')
        self.assertIn('line break', self.tool('seal', 'other', str(self.src)).stderr)
        self.assertFalse((self.repo / 'private' / 'other.tar.gz.age').exists())

    def test_git_store_and_hard_link(self):
        store = self.tmp / 'store'
        run('git', 'init', '-q', str(store))
        for n in range(3):
            (store / 'notes.md').write_text(f'v{n}\n')
            run('git', '-C', str(store), 'add', '.')
            run('git', '-C', str(store), '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false',
                'commit', '-qm', f'v{n}')
        run('git', '-C', str(store), 'gc', '-q')
        (store / 'notes.md').write_text('dirty\n')
        (store / 'empty').mkdir()
        os.link(store / 'notes.md', store / 'linked.md')
        self.assertEqual(self.tool('seal', 'store', str(store)).returncode, 0)
        dest = self.tmp / 'opened'
        opened = self.tool('open', 'store', str(dest), '-i', str(self.keys[1]))
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertEqual(run('git', '-C', str(dest), 'fsck', '--full', '--strict').returncode, 0)
        self.assertEqual(run('git', '-C', str(dest), 'rev-parse', 'HEAD').stdout,
                         run('git', '-C', str(store), 'rev-parse', 'HEAD').stdout)
        self.assertEqual(run('git', '-C', str(dest), 'status', '--porcelain').stdout,
                         run('git', '-C', str(store), 'status', '--porcelain').stdout)
        self.assertTrue((dest / 'empty').is_dir())
        self.assertEqual((dest / 'linked.md').read_text(), 'dirty\n')

    def test_one_key_refused(self):
        rec = self.repo / 'private' / 'recipients'
        rec.write_text(rec.read_text().splitlines()[1] + '\n')
        self.assertIn('at least two keys', self.tool('seal', 'demo', str(self.src)).stderr)

    def test_check_header_and_tracked_files(self):
        self.assertEqual(self.tool('seal', 'demo', str(self.src)).returncode, 0)
        run('git', '-C', str(self.repo), 'add', 'private')
        checked = self.tool('check')
        self.assertEqual(checked.returncode, 0, checked.stderr)
        rec = self.repo / 'private' / 'recipients'
        extra = self.tmp / 'extra'
        run('age-keygen', '-o', str(extra))
        rec.write_text(rec.read_text() + run('age-keygen', '-y', str(extra)).stdout)
        self.assertIn('sealed to 2 keys, recipients lists 3', self.tool('check').stderr)
        rec.write_text('\n'.join(rec.read_text().splitlines()[:-1]) + '\n')
        (self.repo / 'private' / 'notes.md').write_text('plaintext\n')
        run('git', '-C', str(self.repo), 'add', '-f', 'private/notes.md')
        self.assertIn('only recipients', self.tool('check').stderr)

    def test_crafted_archives(self):
        pub = run('age-keygen', '-y', str(self.keys[0])).stdout.strip()
        cases = {
            'checksum mismatch': [('data/a.md', b'alpha\n'), ('MANIFEST.sha256', b'0' * 64 + b'  data/a.md\n')],
            'lacks its data directory': [('data', b'not a dir'), ('MANIFEST.sha256', b'')],
            'differ from its manifest': [('data/a.md', b'alpha\n'), ('MANIFEST.sha256', b'')],
            'unexpected archive member': [('etc/x', b''), ('MANIFEST.sha256', b'')],
        }
        for n, (want, members) in enumerate(cases.items()):
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode='w:gz') as tar:
                for name, body in members:
                    info = tarfile.TarInfo(name)
                    info.size = len(body)
                    tar.addfile(info, io.BytesIO(body))
            archive = self.repo / 'private' / f'bad{n}.tar.gz.age'
            subprocess.run(['age', '-r', pub, '-o', str(archive)], input=data.getvalue(), check=True)
            bad = self.tool('open', f'bad{n}', str(self.tmp / 'bad'), '-i', str(self.keys[0]))
            self.assertEqual(bad.returncode, 1, bad.stderr)
            self.assertIn(want, bad.stderr)
            self.assertFalse((self.tmp / 'bad').exists())
            self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith('.')], [])


class RealRecipients(unittest.TestCase):
    def test_repository_private_dir(self):
        sys.path.insert(0, str(HERE))
        import private
        keys = private.recipients_of(HERE / 'recipients')
        self.assertTrue(all(private.recipient_tag(k) for k in keys))


if __name__ == '__main__':
    unittest.main()
