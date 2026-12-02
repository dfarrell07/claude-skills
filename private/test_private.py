#!/usr/bin/env python3
"""Offline lifecycle tests for private.py: two computers (clones of a scratch bare remote), throwaway age keys."""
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
GIT = ['-c', 'user.name=Test', '-c', 'user.email=test@example.test', '-c', 'commit.gpgsign=false',
       '-c', 'core.hooksPath=/dev/null', '-c', 'init.defaultBranch=main']


def run(*args, cwd=None, env=None, data=None):
    return subprocess.run(list(args), cwd=cwd, env=env, input=data, capture_output=True,
                          text=data is None or isinstance(data, str))


def git(*args, cwd):
    result = run('git', *GIT, *args, cwd=cwd)
    assert result.returncode == 0, result.stderr
    return result.stdout


@unittest.skipUnless(shutil.which('age') and shutil.which('age-keygen'), 'age is not installed')
class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.keys = [self.keygen(f'key{n}') for n in range(3)]
        remote = self.tmp / 'remote.git'
        git('init', '-q', '--bare', str(remote), cwd=self.tmp)
        a = self.tmp / 'a'
        git('clone', '-q', str(remote), str(a), cwd=self.tmp)
        (a / 'private').mkdir()
        shutil.copy(HERE / 'private.py', a / 'private')
        self.write_recipients(a, self.keys[:2])
        git('add', '.', cwd=a)
        git('commit', '-qm', 'code', cwd=a)
        git('push', '-q', 'origin', 'HEAD:main', cwd=a)
        git('clone', '-q', str(remote), str(self.tmp / 'b'), cwd=self.tmp)
        self.home = {c: self.tmp / f'home-{c}' for c in 'ab'}
        self.store = {c: self.home[c] / 'demo' for c in 'ab'}
        self.store['a'].mkdir(parents=True)
        (self.store['a'] / 'a.md').write_text('alpha\n')
        (self.store['a'] / 'sub').mkdir()
        (self.store['a'] / 'sub' / 'run.sh').write_text('#!/bin/sh\n')
        os.chmod(self.store['a'] / 'sub' / 'run.sh', 0o755)

    def keygen(self, name):
        key = self.tmp / name
        run('age-keygen', '-o', str(key))
        return key

    def pub(self, key):
        return run('age-keygen', '-y', str(key)).stdout.strip()

    def write_recipients(self, repo, keys):
        (repo / 'private' / 'recipients').write_text('# test keys\n' + ''.join(self.pub(k) + '\n' for k in keys))

    def tool(self, computer, *args, key=0):
        env = dict(os.environ, XDG_DATA_HOME=str(self.home[computer]), GIT_CONFIG_COUNT='3',
                   GIT_CONFIG_KEY_0='user.name', GIT_CONFIG_VALUE_0='Test', GIT_CONFIG_KEY_1='user.email',
                   GIT_CONFIG_VALUE_1='test@example.test', GIT_CONFIG_KEY_2='core.hooksPath',
                   GIT_CONFIG_VALUE_2='/dev/null')
        if args[0] in ('sync', 'open', 'verify', 'rekey') and key is not None:
            args = (*args, '-i', str(self.keys[key]))
        return run(sys.executable, '-I', str(self.tmp / computer / 'private' / 'private.py'), *args, env=env)

    def ok(self, computer, *args, key=0):
        result = self.tool(computer, *args, key=key)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def refused(self, computer, *args, key=0):
        result = self.tool(computer, *args, key=key)
        self.assertEqual(result.returncode, 1, result.stdout)
        return result.stderr

    def branch_files(self):
        return git('--git-dir', str(self.tmp / 'remote.git'), 'ls-tree', '--name-only', 'private-data',
                   cwd=self.tmp).split()

    def test_sync_between_computers(self):
        self.assertIn('sealed and pushed demo', self.ok('a', 'sync', 'demo'))
        self.assertEqual(self.branch_files(), ['demo.tar.gz.age'])
        self.assertNotIn('demo', git('--git-dir', str(self.tmp / 'remote.git'), 'ls-tree', '-r', '--name-only',
                                     'main', cwd=self.tmp))
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo', key=1))
        self.assertEqual((self.store['b'] / 'a.md').read_text(), 'alpha\n')
        self.assertTrue(os.access(self.store['b'] / 'sub' / 'run.sh', os.X_OK))
        self.assertEqual(os.stat(self.store['b']).st_mode & 0o777, 0o700)
        self.assertIn('up to date', self.ok('b', 'sync', 'demo'))
        (self.store['b'] / 'b.md').write_text('from b\n')
        self.assertIn('local changes', self.ok('b', 'status'))
        self.assertIn('sealed and pushed', self.ok('b', 'sync', 'demo'))
        self.assertIn('newer archive pushed elsewhere', self.ok('a', 'status'))
        self.assertIn('opened demo', self.ok('a', 'sync', 'demo'))
        self.assertEqual((self.store['a'] / 'b.md').read_text(), 'from b\n')
        self.assertEqual([p.name for p in self.home['a'].iterdir()], ['demo'])  # nothing left aside
        self.assertIn('demo: up to date', self.ok('a', 'status'))
        self.assertIn('verified demo', self.ok('a', 'verify', 'demo', key=1))

    def test_conflicts_are_never_overwritten(self):
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('a edit\n')
        (self.store['b'] / 'a.md').write_text('b edit\n')
        self.ok('a', 'sync', 'demo')
        self.assertIn('both changed (a.md)', self.refused('b', 'sync', 'demo'))
        self.assertIn('not the one this computer last opened', self.refused('b', 'seal', 'demo'))
        self.assertIn('has changes this computer has not sealed (a.md)', self.refused('b', 'open', 'demo'))
        other = self.tmp / 'theirs'
        self.ok('b', 'open', 'demo', str(other))
        self.assertEqual((other / 'a.md').read_text(), 'a edit\n')
        self.ok('b', 'seal', 'demo', str(self.store['b']), '--force')
        self.ok('a', 'sync', 'demo')
        self.assertEqual((self.store['a'] / 'a.md').read_text(), 'b edit\n')
        (self.store['a'] / 'a.md').write_text('unsealed\n')
        self.ok('a', 'open', 'demo', '--force')
        aside = [p for p in self.home['a'].iterdir() if '.replaced-' in p.name]
        self.assertEqual(len(aside), 1)
        self.assertEqual((aside[0] / 'a.md').read_text(), 'unsealed\n')

    def test_first_sync_with_identical_copy_is_no_conflict(self):
        self.ok('a', 'sync', 'demo')
        shutil.copytree(self.store['a'], self.store['b'])
        self.assertIn('matches the archive', self.ok('b', 'sync', 'demo'))

    def test_git_store_seals_by_its_gitignore_and_keeps_ignored_files(self):
        store = self.store['a']
        (store / '.gitignore').write_text('raw/\n')
        git('init', '-q', cwd=store)
        git('add', '.', cwd=store)
        git('commit', '-qm', 'one', cwd=store)
        (store / 'raw').mkdir()
        (store / 'raw' / 'capture.json').write_text('huge')
        (store / 'handoff.md').write_text('untracked, not ignored\n')
        os.link(store / 'handoff.md', store / 'linked.md')
        out = self.ok('a', 'sync', 'demo')
        self.assertNotIn('capture', out)
        self.ok('b', 'sync', 'demo')
        b = self.store['b']
        self.assertFalse((b / 'raw').exists())
        self.assertEqual((b / 'handoff.md').read_text(), 'untracked, not ignored\n')
        self.assertEqual(run('git', 'fsck', '--strict', cwd=b).returncode, 0)
        self.assertEqual(git('rev-parse', 'HEAD', cwd=b), git('rev-parse', 'HEAD', cwd=store))
        (b / 'raw').mkdir()
        (b / 'raw' / 'mine.json').write_text('b only')
        self.assertIn('up to date', self.ok('b', 'sync', 'demo'))  # ignored files are not changes
        (store / 'a.md').write_text('newer\n')
        self.ok('a', 'sync', 'demo')
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo'))
        self.assertEqual((b / 'a.md').read_text(), 'newer\n')
        self.assertEqual((b / 'raw' / 'mine.json').read_text(), 'b only')  # carried over, not deleted
        self.assertEqual([p.name for p in self.home['b'].iterdir()], ['demo'])

    def test_rekey_and_squash(self):
        self.ok('a', 'sync', 'demo')
        self.assertIn('cannot decrypt', self.refused('b', 'sync', 'demo', key=2))
        self.write_recipients(self.tmp / 'a', self.keys)
        self.assertIn('sealed to 2 keys, recipients lists 3', self.refused('a', 'check'))
        self.assertIn('resealed to 3 keys', self.ok('a', 'rekey'))
        self.assertIn('already sealed', self.ok('a', 'rekey'))
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo', key=2))
        self.write_recipients(self.tmp / 'a', self.keys[1:])
        self.ok('a', 'rekey', key=2)
        self.assertIn('cannot decrypt', self.refused('a', 'verify', 'demo', key=0))
        self.assertIn('demo: up to date', self.ok('a', 'status'))  # rekey kept the stamp
        self.assertIn('3 commits', self.ok('a', 'status'))
        self.ok('a', 'squash')
        self.assertEqual(git('--git-dir', str(self.tmp / 'remote.git'), 'rev-list', '--count', 'private-data',
                             cwd=self.tmp).strip(), '1')
        self.assertIn('verified demo', self.ok('b', 'verify', 'demo', key=1))
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo', key=1))  # b had the pre-rekey archive
        self.assertIn('up to date', self.ok('b', 'sync', 'demo', key=None))  # no key needed when nothing changed

    def test_refusals(self):
        self.assertIn('inside this repository', self.refused('a', 'open', 'demo', str(self.tmp / 'a' / 'x')))
        os.symlink('a.md', self.store['a'] / 'link')
        self.assertIn('symlinks and special files', self.refused('a', 'sync', 'demo'))
        os.unlink(self.store['a'] / 'link')
        (self.store['a'] / 'bad\nname').write_text('x')
        self.assertIn('line break', self.refused('a', 'sync', 'demo'))
        os.unlink(self.store['a'] / 'bad\nname')
        self.assertEqual(run('git', 'ls-remote', 'origin', 'refs/heads/private-data', cwd=self.tmp / 'a').stdout, '')
        self.ok('a', 'sync', 'demo')
        self.assertIn('cannot decrypt', self.refused('b', 'open', 'demo', str(self.tmp / 'n' / 'm'), key=2))
        self.assertFalse((self.tmp / 'n').exists())
        self.write_recipients(self.tmp / 'a', self.keys[:1])
        self.assertIn('at least two keys', self.refused('a', 'check'))

    def test_crafted_archives(self):
        sys.path.insert(0, str(self.tmp / 'a' / 'private'))
        self.addCleanup(sys.path.remove, str(self.tmp / 'a' / 'private'))
        cases = {
            'differ from its manifest': [('data', None), ('data/a.md', b'x'), ('MANIFEST.sha256', b'0' * 64 + b'  data/a.md\n')],
            'lacks its data directory': [('data', b'file'), ('MANIFEST.sha256', b'')],
            'unexpected archive member': [('etc/x', b''), ('MANIFEST.sha256', b'')],
        }
        pubs = [self.pub(k) for k in self.keys[:2]]
        for n, (want, members) in enumerate(cases.items()):
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode='w:gz') as tar:
                for name, body in members:
                    info = tarfile.TarInfo(name)
                    if body is None:
                        info.type = tarfile.DIRTYPE
                        tar.addfile(info)
                    else:
                        info.size = len(body)
                        tar.addfile(info, io.BytesIO(body))
            cipher = run('age', *[a for p in pubs for a in ('-r', p)], data=data.getvalue()).stdout
            blob = run('git', 'hash-object', '-w', '--stdin', cwd=self.tmp / 'a', data=cipher).stdout.strip()
            tree = run('git', 'mktree', cwd=self.tmp / 'a',
                       data=f'100644 blob {blob.decode()}\tbad{n}.tar.gz.age\n'.encode()).stdout.strip().decode()
            commit = git('commit-tree', tree, '-m', 'crafted', cwd=self.tmp / 'a').strip()
            git('push', '-q', '-f', 'origin', f'{commit}:refs/heads/private-data', cwd=self.tmp / 'a')
            self.assertIn(want, self.refused('b', 'open', f'bad{n}', str(self.tmp / 'bad')))
            self.assertIn(want, self.refused('b', 'verify', f'bad{n}'))
            self.assertFalse((self.tmp / 'bad').exists())
            self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith('.')], [])

    def test_size_cap_and_check(self):
        sys.path.insert(0, str(HERE))
        import private
        old = private.MAX_BYTES
        private.MAX_BYTES = 100
        self.addCleanup(setattr, private, 'MAX_BYTES', old)
        (self.store['a'] / 'big.bin').write_bytes(os.urandom(4096))
        with self.assertRaisesRegex(private.Refused, r'largest: big.bin'):
            private.pack(self.store['a'])
        (self.tmp / 'a' / 'private' / 'notes.md').write_text('plaintext\n')
        git('add', '-f', 'private/notes.md', cwd=self.tmp / 'a')
        self.assertIn('only the code', self.refused('a', 'check'))


class RealRecipients(unittest.TestCase):
    def test_repository_recipients_are_yubikeys(self):
        sys.path.insert(0, str(HERE))
        import private
        keys = private.recipients_of(HERE / 'recipients')
        self.assertTrue(all(private.recipient_tag(k) for k in keys))
        self.assertEqual(private.fingerprint(keys), '3ccf-550f-6c50-72bd')


if __name__ == '__main__':
    unittest.main()
