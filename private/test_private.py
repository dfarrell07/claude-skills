#!/usr/bin/env python3
"""Offline lifecycle tests for private.py: two computers (clones of a scratch bare remote), throwaway age keys."""
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
EMPTY_SHA256 = b'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'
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
        if run('age-keygen', '-pq=false', '-o', str(key)).returncode:  # age before 1.3 makes only plain keys
            run('age-keygen', '-o', str(key))
        return key

    def pub(self, key):
        return run('age-keygen', '-y', str(key)).stdout.strip()

    def write_recipients(self, repo, keys):
        (repo / 'private' / 'recipients').write_text('# test keys\n' + ''.join(self.pub(k) + '\n' for k in keys))

    def push_recipients(self, computer, keys):
        repo = self.tmp / computer
        self.write_recipients(repo, keys)
        git('commit', '-qam', 'swap', cwd=repo)
        git('push', '-q', 'origin', 'HEAD:main', cwd=repo)

    def env(self, computer, **extra):
        return dict(os.environ, XDG_DATA_HOME=str(self.home[computer]), GIT_CONFIG_COUNT='3', **extra,
                    GIT_CONFIG_KEY_0='user.name', GIT_CONFIG_VALUE_0='Test', GIT_CONFIG_KEY_1='user.email',
                    GIT_CONFIG_VALUE_1='test@example.test', GIT_CONFIG_KEY_2='core.hooksPath',
                    GIT_CONFIG_VALUE_2='/dev/null')

    def tool(self, computer, *args, key=0, extra_env=None):
        if args[0] in ('sync', 'seal', 'open', 'verify', 'rekey') and key is not None:
            args = (*args, '-i', str(self.keys[key]))
        return run(sys.executable, '-I', str(self.tmp / computer / 'private' / 'private.py'), *args,
                   env=self.env(computer, **(extra_env or {})))

    def ok(self, computer, *args, key=0, extra_env=None):
        result = self.tool(computer, *args, key=key, extra_env=extra_env)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def refused(self, computer, *args, key=0):
        result = self.tool(computer, *args, key=key)
        self.assertEqual(result.returncode, 1, result.stdout)
        return result.stderr

    def shim(self, program, script):
        """An environment where a shell script runs before program does, which it can also call as $REAL."""
        folder = self.tmp / 'shim'
        folder.mkdir(exist_ok=True)
        (folder / program).write_text(f'#!/bin/sh\nREAL={shutil.which(program)}\n{script}\nexec $REAL "$@"\n')
        os.chmod(folder / program, 0o755)
        return {'PATH': f'{folder}:{os.environ["PATH"]}'}

    def patched(self, computer, patch, *command):
        """Run a command after Python code that changes the module (imported as private) or what it calls."""
        code = (f'import os, signal, sys\nsys.path.insert(0, {str(self.tmp / computer / "private")!r})\n'
                f'import private\n{patch}\nsys.exit(private.main({[*command, "-i", str(self.keys[0])]!r}))\n')
        return run(sys.executable, '-c', code, env=self.env(computer))

    def set_aside(self, folder):
        """The previous copies of folder that an open kept or left behind."""
        return list(folder.parent.glob(f'{folder.name}.replaced-*/previous'))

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

    def test_never_seals_to_a_list_without_your_key(self):
        # A fork that kept someone else's recipients: key 2 is not listed.
        for command in ('sync', 'seal'):
            self.assertIn('none of your keys is in private/recipients', self.refused('a', command, 'demo', key=2))
        self.assertNotIn('private-data', git('--git-dir', str(self.tmp / 'remote.git'), 'branch', cwd=self.tmp))
        self.assertIn('sealed and pushed', self.ok('a', 'sync', 'demo', key=1))

    def test_seal_checks_the_plugged_in_yubikey(self):
        def plugged(*keys, status=0):
            lines = ''.join(f'#       Serial: {n}, Slot: 1\\n#   PIN policy: Once\\n{self.pub(k)}\\n'
                            for n, k in enumerate(keys))
            return self.shim('age-plugin-yubikey', f'[ "$1" = --list ] || exit 2\nprintf "{lines}"\nexit {status}')

        def seal(*args):
            return self.tool('a', 'seal', 'demo', *args, key=None, extra_env=env)

        env = plugged(self.keys[2])
        self.assertEqual(seal().returncode, 1)
        self.assertIn('none of your keys', seal().stderr)
        plugged(self.keys[0], status=1)
        self.assertIn('no YubiKey found', seal().stderr)
        stub = self.tmp / 'stub'
        stub.write_text(f'#       Recipient: {self.pub(self.keys[2])}\nAGE-PLUGIN-YUBIKEY-1TEST\n')
        self.assertIn('none of your keys', seal('-i', str(stub)).stderr)
        self.assertIn('No such file', seal('-i', str(self.tmp / 'nope')).stderr)
        bare = self.tmp / 'bare-stub'
        bare.write_text('AGE-PLUGIN-YUBIKEY-1TEST\n')  # no Recipient comment: the plugged-in key decides
        self.assertIn('no YubiKey found', seal('-i', str(bare)).stderr)
        plugged(self.keys[2], self.keys[0])
        self.assertIn('sealed and pushed', self.ok('a', 'seal', 'demo', key=None, extra_env=env))
        (self.store['a'] / 'a.md').write_text('alpha 2\n')
        stub.write_text(f'#       Recipient: {self.pub(self.keys[1])}\nAGE-PLUGIN-YUBIKEY-1TEST\n')
        self.assertIn('sealed and pushed', seal('-i', str(stub)).stdout)

    def test_conflicts_are_never_overwritten(self):
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('a edit\n')
        (self.store['b'] / 'a.md').write_text('b edit\n')
        self.ok('a', 'sync', 'demo')
        self.assertIn('both changed (a.md)', self.refused('b', 'sync', 'demo'))
        self.assertIn('not the one this computer last opened', self.refused('b', 'seal', 'demo'))
        self.assertIn('has data this computer has not sealed (a.md)', self.refused('b', 'open', 'demo'))
        other = self.tmp / 'theirs'  # the README's recipe: open elsewhere, merge, seal FORCE=1 with no DIR
        self.assertIn('still syncs demo with', self.ok('b', 'open', 'demo', str(other)))
        self.assertEqual((other / 'a.md').read_text(), 'a edit\n')
        (self.store['b'] / 'a.md').write_text('merged\n')
        self.assertIn(str(self.store['b']), self.ok('b', 'seal', 'demo', '--force'))
        self.ok('a', 'sync', 'demo')
        self.assertEqual((self.store['a'] / 'a.md').read_text(), 'merged\n')
        self.assertIn('this computer syncs demo with', self.refused('a', 'sync', 'demo', str(other)))
        self.assertIn('this computer syncs demo with', self.refused('a', 'seal', 'demo', str(other)))
        (self.store['a'] / 'a.md').write_text('unsealed\n')
        self.ok('a', 'open', 'demo', '--force')
        aside = self.set_aside(self.store['a'])
        self.assertEqual(len(aside), 1)
        self.assertEqual((aside[0] / 'a.md').read_text(), 'unsealed\n')
        self.assertEqual(aside[0].parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.ok('a', 'status').count('demo'), 2)  # up to date, and no word of an interrupted open

    def test_forced_seal_after_a_merge_never_drops_a_third_computers_push(self):
        # a and b conflict; while b merges a's version, c opens it, edits it and pushes.
        git('clone', '-q', str(self.tmp / 'remote.git'), str(self.tmp / 'c'), cwd=self.tmp)
        self.home['c'] = self.tmp / 'home-c'
        self.store['c'] = self.home['c'] / 'demo'
        for computer in 'abc':
            self.ok(computer, 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('a edit\n')
        (self.store['b'] / 'b.md').write_text('b edit\n')
        self.ok('a', 'sync', 'demo')
        self.assertIn('both changed', self.refused('b', 'sync', 'demo'))
        self.ok('b', 'open', 'demo', str(self.tmp / 'theirs'))
        self.ok('c', 'sync', 'demo')
        (self.store['c'] / 'c.md').write_text('c edit\n')
        self.ok('c', 'sync', 'demo')
        (self.store['b'] / 'a.md').write_text('a edit\n')
        self.assertIn('archive changed since you opened it', self.refused('b', 'seal', 'demo', '--force'))
        self.ok('b', 'open', 'demo', str(self.tmp / 'theirs2'))
        self.assertEqual((self.tmp / 'theirs2' / 'c.md').read_text(), 'c edit\n')
        (self.store['b'] / 'c.md').write_text('c edit\n')
        self.ok('b', 'seal', 'demo', '--force')
        self.ok('c', 'sync', 'demo')
        self.assertEqual({p.name for p in self.store['c'].glob('*.md')}, {'a.md', 'b.md', 'c.md'})
        self.ok('c', 'open', 'demo', str(self.tmp / 'look'))
        (self.store['b'] / 'b.md').write_text('b again\n')
        self.ok('b', 'sync', 'demo')
        (self.store['c'] / 'c.md').write_text('c wins\n')
        self.refused('c', 'seal', 'demo', '--force')
        self.assertIn('sealed and pushed', self.ok('c', 'seal', 'demo', '--force'))  # said once, then your call

    def test_what_was_opened_elsewhere_is_forgotten_after_a_sync(self):
        for computer in 'ab':
            self.ok(computer, 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('v2\n')
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'open', 'demo', str(self.tmp / 'look'))
        self.ok('b', 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('v3\n')
        self.ok('a', 'sync', 'demo')
        (self.store['b'] / 'a.md').write_text('b wins\n')
        self.assertIn('sealed and pushed', self.ok('b', 'seal', 'demo', '--force'))

    def on_push(self, script):
        """An environment where git push runs, then a shell script decides how it ends."""
        return self.shim('git', f'case " $* " in *" push "*) $REAL "$@"; {script};; esac')

    def test_a_push_that_arrived_is_no_conflict(self):
        killed = self.on_push('kill -9 $PPID; exit 1')
        self.assertEqual(self.tool('a', 'sync', 'demo', extra_env=killed).returncode, -9)  # the first seal
        self.assertIn('demo: up to date', self.ok('a', 'status', key=None))
        (self.store['a'] / 'a.md').write_text('v2\n')
        self.assertEqual(self.tool('a', 'sync', 'demo', extra_env=killed).returncode, -9)
        (self.store['a'] / 'a.md').write_text('v3\n')
        self.assertIn('demo: local changes', self.ok('a', 'status'))
        self.assertIn('sealed and pushed', self.ok('a', 'sync', 'demo'))
        (self.store['a'] / 'a.md').write_text('v4\n')
        self.assertEqual(self.tool('a', 'sync', 'demo', extra_env=killed).returncode, -9)
        self.ok('b', 'sync', 'demo')
        (self.store['b'] / 'b.md').write_text('on top of v4\n')
        self.ok('b', 'sync', 'demo')
        self.assertIn('newer archive pushed elsewhere', self.ok('a', 'status'))
        self.assertIn('opened demo', self.ok('a', 'sync', 'demo'))
        (self.store['a'] / 'a.md').write_text('v5\n')
        dropped = self.on_push('echo "the remote end hung up unexpectedly" >&2; exit 128')
        self.assertIn('sealed and pushed', self.ok('a', 'sync', 'demo', extra_env=dropped))
        self.assertIn('demo: up to date', self.ok('a', 'status'))

    def test_a_push_older_than_what_was_opened_since_never_counts(self):
        for computer in 'ab':
            self.ok(computer, 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('v2\n')
        self.assertEqual(self.tool('a', 'sync', 'demo', extra_env=self.on_push('kill -9 $PPID')).returncode, -9)
        self.ok('b', 'sync', 'demo')
        (self.store['b'] / 'a.md').write_text('v3\n')
        self.ok('b', 'sync', 'demo')
        undo = self.ok('b', 'squash').splitlines()[-1]
        self.ok('a', 'open', 'demo', '--force')
        self.assertEqual(run('sh', '-c', undo).returncode, 0)  # v2 is on the branch again, below v3
        self.assertIn('demo: up to date', self.ok('a', 'status'))

    def test_a_full_disk_stops_without_changing_anything(self):
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('newer\n')
        self.ok('a', 'sync', 'demo')
        for step in ('private.tarfile.TarFile.extractall = full', 'private.now_ignored = full',
                     'rename = os.rename\nos.rename = lambda a, b: full() if a.name == "data" else rename(a, b)'):
            with self.subTest(step=step):
                result = self.patched('b', 'def full(*a, **k):\n    raise OSError(28, "No space left on device")\n'
                                      + step, 'sync', 'demo')
                self.assertEqual(result.returncode, 1)
                self.assertRegex(result.stderr, r'^private.py: stopped: .*No space left on device')
                self.assertEqual([p.name for p in self.home['b'].iterdir()], ['demo'])
                self.assertEqual((self.store['b'] / 'a.md').read_text(), 'alpha\n')
                self.assertIn('newer archive pushed elsewhere', self.ok('b', 'status'))
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo'))

    def test_a_push_that_never_arrived_is_still_a_local_change(self):
        self.ok('a', 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('v2\n')
        remote = self.tmp / 'remote.git'
        lost = self.on_push(f'mv {remote} {remote}.gone; exit 128')
        (remote / 'hooks').mkdir(exist_ok=True)
        (remote / 'hooks' / 'pre-receive').write_text('#!/bin/sh\nexit 1\n')
        os.chmod(remote / 'hooks' / 'pre-receive', 0o755)
        self.assertIn('cannot be reached to see whether it arrived',
                      self.tool('a', 'sync', 'demo', extra_env=lost).stderr)
        Path(f'{remote}.gone').rename(remote)
        self.assertIn('nothing changed', self.refused('a', 'sync', 'demo'))
        shutil.copytree(self.store['a'], self.home['a'] / 'other')
        self.refused('a', 'sync', 'other')
        self.assertNotIn('other', self.ok('a', 'status'))  # never pushed, so nothing to say about it
        (remote / 'hooks' / 'pre-receive').unlink()
        self.assertIn('demo: local changes', self.ok('a', 'status'))
        (self.store['a'] / 'a.md').write_text('alpha\n')  # undone: nothing left to seal
        self.assertIn('demo: up to date', self.ok('a', 'status'))
        self.ok('b', 'sync', 'demo')
        (self.store['b'] / 'a.md').write_text('v3\n')
        self.ok('b', 'sync', 'demo')
        self.assertIn('opened demo', self.ok('a', 'sync', 'demo'))

    def test_an_interrupted_open_says_where_the_previous_directory_is(self):
        git('init', '-q', cwd=self.store['a'])
        (self.store['a'] / '.gitignore').write_text('raw/\n')
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        (self.store['b'] / 'raw').mkdir()
        (self.store['b'] / 'raw' / 'mine.json').write_text('b only')
        (self.store['a'] / 'a.md').write_text('newer\n')
        self.ok('a', 'sync', 'demo')
        # killed when the new copy is in place and the ignored files are about to move into it
        kill = 'private.carry_unselected = lambda *a: os.kill(os.getpid(), signal.SIGKILL)'
        self.assertEqual(self.patched('b', kill, 'sync', 'demo').returncode, -9)
        aside, = self.set_aside(self.store['b'])
        self.assertEqual((aside / 'raw' / 'mine.json').read_text(), 'b only')
        left = f'left the previous {self.store["b"]} at {aside}: it may hold edits that were never sealed'
        self.assertIn('demo: up to date', self.ok('b', 'status'))
        for command in (('status',), ('sync', 'demo'), ('status',)):
            self.assertIn(left, self.ok('b', *command))
        (self.store['b'] / 'a.md').write_text('edited after the kill\n')
        self.assertIn('sealed and pushed', self.ok('b', 'sync', 'demo'))  # no conflict with the opened archive
        self.ok('a', 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('newest\n')
        self.ok('a', 'sync', 'demo')
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo'))
        self.assertIn(left, self.ok('b', 'status'))  # a later open keeps the note
        shutil.rmtree(aside.parent)
        look = self.tmp / 'look'
        self.ok('b', 'open', 'demo', str(look))
        (look / 'a.md').write_text('edited while looking\n')
        self.assertEqual(self.patched('b', kill, 'open', 'demo', str(look), '--force').returncode, -9)
        aside, = self.set_aside(look)
        self.assertIn(f'left the previous {look} at {aside}', self.ok('b', 'status'))
        self.assertIn(f'Compare it with {look}, keep', self.ok('b', 'status'))
        shutil.rmtree(aside.parent)
        self.assertNotIn('interrupted', self.ok('b', 'status'))

    def test_a_new_copy_is_on_disk_before_it_replaces_the_old_one(self):
        # A power cut in the seconds after a sync left every file empty, and the next sync sealed that. This records
        # what the disk was told to write, in which order; only a real crash shows the rest.
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('newer\n')
        self.ok('a', 'sync', 'demo')
        watch = ('fsync, rename, done = os.fsync, os.rename, set()\n'
                 'def note(*what):\n    print(*what, file=sys.stderr)\n'
                 'def flushed(fd):\n    fsync(fd)\n    done.add(os.fstat(fd).st_ino)\n    note("fsync")\n'
                 'def renamed(old, new):\n'
                 '    copy = old.parent.glob("*demo.*/data/**/*")\n'
                 '    note("rename", old.name, sorted(p.name for p in copy if p.stat().st_ino not in done))\n'
                 '    rename(old, new)\n'
                 'os.fsync, os.rename = flushed, renamed\n'
                 'private.fcntl.F_FULLFSYNC, private.fcntl.fcntl = 51, lambda *a: note("full")')  # as on a Mac
        result = self.patched('b', watch, 'sync', 'demo')
        self.assertEqual(result.returncode, 0, result.stderr)
        steps = result.stderr.split('\n')
        self.assertEqual([s for s in steps if s != 'fsync'], ['full', 'rename demo []', 'rename data []', ''])
        self.assertIn('fsync', steps[steps.index('rename data []'):])  # what this computer remembers of it, too

    def test_nothing_is_sealed_while_the_directory_is_still_moved_aside(self):
        # killed between setting the old directory aside and putting the new copy in place; a skill then writes again
        self.ok('a', 'sync', 'demo')
        store = self.store['a']
        (store / 'draft.md').write_text('never sealed\n')
        kill = 'rename = os.rename\nos.rename = lambda *a: (rename(*a), os.kill(os.getpid(), signal.SIGKILL))'
        self.assertEqual(self.patched('a', kill, 'open', 'demo', '--force').returncode, -9)
        self.assertFalse(store.exists())
        aside, = self.set_aside(self.store['a'])
        store.mkdir()
        (store / 'journal.md').write_text('all there is now\n')
        for command in (('sync', 'demo'), ('seal', 'demo'), ('seal', 'demo', '--force')):
            self.assertIn(f'moved {store} to {aside}', self.refused('a', *command))
        shutil.rmtree(store)
        self.assertIn('opened demo', self.ok('a', 'sync', 'demo'))
        self.assertIn(f'left the previous {store} at {aside}', self.ok('a', 'status'))
        (store / 'b.md').write_text('more\n')
        self.assertIn('sealed and pushed', self.ok('a', 'sync', 'demo'))  # a whole copy is in place again
        shutil.rmtree(aside.parent)
        self.assertNotIn('interrupted', self.ok('a', 'status'))

    def on_age(self, mode, script):
        """An environment where age --encrypt/--decrypt first runs a shell script, as if while it waits."""
        return self.shim('age', f'case "$1" in {mode}) ({script}) </dev/null >/dev/null 2>&1;; esac')

    def test_a_git_fetch_meanwhile_never_hides_another_computers_push(self):
        # b pushes, and something runs "git fetch" in a's clone, while a encrypts (seal) or waits for a touch (rekey).
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        for mode, command in (('--encrypt', ('sync', 'demo')), ('--decrypt', ('rekey',))):
            with self.subTest(command=command[0]):
                (self.store['b'] / 'b.md').write_text(f'from b before {mode}\n')
                (self.store['a'] / 'a.md').write_text(f'from a before {mode}\n')
                if command == ('rekey',):
                    self.push_recipients('a', self.keys)
                    git('pull', '-q', '--ff-only', cwd=self.tmp / 'b')
                    seal = 'seal demo --force'  # b's own archive still lists the old keys
                else:
                    seal = 'sync demo'
                env = self.on_age(mode, f'PATH={os.environ["PATH"]}; XDG_DATA_HOME={self.home["b"]} '
                                        f'{sys.executable} -I {self.tmp}/b/private/private.py {seal} '
                                        f'-i {self.keys[0]}; git -C {self.tmp}/a fetch -q')
                result = self.tool('a', *command, extra_env=env)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn('nothing changed; another computer may have pushed', result.stderr)
                self.assertIn('run the same command again' if command == ('rekey',) else 'run sync again',
                              result.stderr)  # a sync would leave the dropped key working
                self.assertIn('demo: up to date', self.ok('b', 'status'))  # b's version is still the pushed one
                self.assertIn('both changed', self.ok('a', 'status'))
                (self.store['a'] / 'b.md').write_text(f'from b before {mode}\n')
                self.ok('a', 'seal', 'demo', '--force')
                self.ok('b', 'sync', 'demo')

    def test_an_old_copy_never_takes_the_place_of_an_archive_that_is_gone(self):
        for computer in 'ab':
            self.ok(computer, 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('newer\n')
        self.ok('a', 'sync', 'demo')
        git('push', '-q', 'origin', ':private-data', cwd=self.tmp / 'a')
        self.assertIn('demo: no archive on origin/private-data any more', self.ok('b', 'status'))
        for computer in 'ab':
            self.assertIn('archive is gone from origin/private-data', self.refused(computer, 'sync', 'demo'))
        self.ok('a', 'seal', 'demo')  # the computer with the newest copy, as sync says
        self.ok('b', 'sync', 'demo')
        self.assertEqual((self.store['b'] / 'a.md').read_text(), 'newer\n')
        git('push', '-q', 'origin', ':private-data', cwd=self.tmp / 'a')  # on purpose this time
        remembered = re.search(r'on purpose, delete (\S+) to forget demo here', self.refused('b', 'sync', 'demo'))
        Path(remembered[1]).unlink()
        self.assertEqual(self.ok('b', 'status'), 'no archives on origin/private-data\n')

    def test_two_syncs_at_once_take_turns(self):
        # Both opened the same archive: one moved the other's half-finished copy, ignored files and all, aside
        git('init', '-q', cwd=self.store['a'])
        (self.store['a'] / '.gitignore').write_text('raw/\n')
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        (self.store['b'] / 'raw').mkdir()
        (self.store['b'] / 'raw' / 'mine.json').write_text('b only')
        (self.store['a'] / 'a.md').write_text('newer\n')
        self.ok('a', 'sync', 'demo')
        second = (f'PATH={os.environ["PATH"]}; XDG_DATA_HOME={self.home["b"]} {sys.executable} -I '
                  f'{self.tmp}/b/private/private.py sync demo -i {self.keys[0]} >{self.tmp}/second 2>&1; '
                  f'echo $? >{self.tmp}/ended')
        env = self.on_age('--decrypt', f'({second}) & for _ in $(seq 300); do [ -s {self.tmp}/second ] && break; '
                                       'sleep 0.1; done')  # the first goes on once the second has said something
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo', extra_env=env))
        for _ in range(300):
            if (self.tmp / 'ended').exists():
                break
            time.sleep(0.1)
        self.assertRegex((self.tmp / 'second').read_text(), r'^waiting for another private.py.*\ndemo: up to date')
        self.assertEqual((self.store['b'] / 'raw' / 'mine.json').read_text(), 'b only')
        self.assertEqual([p.name for p in self.home['b'].iterdir()], ['demo'])

    def test_empty_directory_counts_as_absent(self):
        self.ok('a', 'sync', 'demo')
        self.store['b'].mkdir(parents=True)
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo'))

    def test_a_directory_of_empty_folders_is_data(self):
        shutil.rmtree(self.store['a'])
        (self.store['a'] / 'inbox').mkdir(parents=True)
        self.ok('a', 'sync', 'demo')
        self.assertIn('resealed', self.ok('a', 'rekey'))
        self.assertIn('demo: up to date', self.ok('a', 'status'))
        self.ok('b', 'sync', 'demo')
        self.assertTrue((self.store['b'] / 'inbox').is_dir())

    def test_status_of_a_missing_directory_is_not_up_to_date(self):
        self.ok('a', 'sync', 'demo')
        shutil.rmtree(self.store['a'])
        self.assertIn('demo: no data on this computer: run sync', self.ok('a', 'status'))
        self.store['a'].mkdir()
        self.assertIn('demo: no data on this computer: run sync', self.ok('a', 'status'))
        self.assertIn('opened demo', self.ok('a', 'sync', 'demo'))
        self.assertIn('demo: up to date', self.ok('a', 'status'))

    def test_a_damaged_memory_is_named(self):
        self.ok('a', 'sync', 'demo')
        path = self.tmp / 'a' / '.git' / 'private' / 'demo.json'
        (self.home['a'] / 'other').mkdir()
        (self.home['a'] / 'other' / 'x.md').write_text('x\n')
        self.ok('a', 'sync', 'other')
        for damaged in ('', '[1]', path.read_text()[:-9]):
            path.write_text(damaged)
            for command in (('sync', 'demo'), ('seal', 'demo', '--force'), ('open', 'demo')):
                message = self.refused('a', *command)
                self.assertRegex(message, rf'^private.py: \S*{path}, which holds .* is damaged: delete it.*\n$')
            status = self.tool('a', 'status').stdout  # names it too, and still shows the others
            self.assertRegex(status, rf'demo: sync would refuse: \S*{path}, which holds .* is damaged: delete it')
            self.assertIn('other: up to date', status)
        path.unlink()
        self.assertIn('matches the archive', self.ok('a', 'sync', 'demo'))

    def test_status_shows_the_others_when_one_directory_is_refused(self):
        self.ok('a', 'sync', 'demo')
        first = self.home['a'] / 'alpha'
        first.mkdir()
        (first / 'x.md').write_text('x\n')
        self.ok('a', 'sync', 'alpha')
        os.symlink('x.md', first / 'latest')
        (self.store['a'] / 'a.md').write_text('not sealed yet\n')
        result = self.tool('a', 'status')
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stdout, r'alpha: sync would refuse: .*/latest: symlinks')
        self.assertIn('demo: local changes: run sync to seal', result.stdout)
        self.assertIn('cannot tell whether alpha needs a sync', result.stderr)

    def test_two_opens_in_one_second_keep_both_copies(self):
        self.ok('a', 'sync', 'demo')
        for edit in ('first\n', 'second\n'):
            (self.store['a'] / 'a.md').write_text(edit)
            result = self.patched('a', 'private.time.strftime = lambda *a: "now"', 'open', 'demo', '--force')
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({(p / 'a.md').read_text() for p in self.set_aside(self.store['a'])}, {'first\n', 'second\n'})

    def test_edits_during_decrypt_are_kept(self):
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('newer\n')
        self.ok('a', 'sync', 'demo')
        late = self.on_age('--decrypt', f'echo late >> {self.store["b"]}/journal.md')
        out = self.ok('b', 'sync', 'demo', extra_env=late)
        self.assertIn('changed while decrypting', out)
        aside = self.set_aside(self.store['b'])
        self.assertEqual((aside[0] / 'journal.md').read_text(), 'late\n')

    def test_writes_into_a_new_directory_during_decrypt_are_kept(self):
        self.ok('a', 'sync', 'demo')
        store = self.store['b']
        first = self.on_age('--decrypt', f'mkdir -p {store}; echo first >> {store}/journal.md')
        self.assertIn('changed while decrypting', self.ok('b', 'sync', 'demo', extra_env=first))
        aside = self.set_aside(self.store['b'])
        self.assertEqual((aside[0] / 'journal.md').read_text(), 'first\n')

    def test_old_version_dropped_by_squash_is_kept(self):
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('v2\n')
        self.ok('a', 'sync', 'demo')
        self.ok('a', 'squash')
        self.assertIn('no longer on private-data', self.ok('b', 'sync', 'demo'))
        self.assertEqual((self.store['b'] / 'a.md').read_text(), 'v2\n')

    def test_switching_directory_never_replaces_an_unseen_archive(self):
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('important\n')
        self.ok('a', 'sync', 'demo')
        moved = self.tmp / 'moved'
        shutil.copytree(self.store['b'], moved)
        self.assertIn('sync', self.refused('b', 'seal', 'demo', str(moved), '--force'))
        self.ok('b', 'sync', 'demo')
        self.assertIn('sealed and pushed', self.ok('b', 'seal', 'demo', str(moved), '--force'))
        self.assertIn(str(moved), self.ok('b', 'status'))

    def test_open_refuses_another_work_tree(self):
        self.ok('a', 'sync', 'demo')
        other = self.tmp / 'other'
        git('init', '-q', str(other), cwd=self.tmp)
        self.assertIn('would track it', self.refused('b', 'open', 'demo', str(other / 'sub')))
        self.assertEqual([p.name for p in other.iterdir()], ['.git'])
        (other / '.gitignore').write_text('*\n')
        self.ok('b', 'open', 'demo', str(other / 'sub'))

    def test_open_names_the_ignore_lines_an_enclosing_work_tree_needs(self):
        # An open also keeps plaintext beside the directory: the unfinished copy, and the previous one set aside.
        self.ok('a', 'sync', 'demo')
        other = self.tmp / 'other'
        look, ignore = other / 'my [data]' / 'demo', (other / '.gitignore').resolve()  # /var is a link on a Mac
        git('init', '-q', str(other), cwd=self.tmp)
        lines = [r'/my \[data]/demo', r'/my \[data]/demo.replaced-*']
        for have, what in enumerate(('it', 'the copies an open keeps beside it')):
            ignore.write_text('\n'.join(lines[:have]) + '\n')
            message = self.refused('b', 'open', 'demo', str(look))
            self.assertIn(f'would track {what}: add {" and ".join(lines[have:])} to {ignore}, or open', message)
            self.assertFalse(look.parent.exists())
        ignore.write_text('\n'.join(lines) + '\n')
        self.ok('b', 'open', 'demo', str(look))
        (look / 'a.md').write_text('mine\n')
        self.ok('b', 'open', 'demo', str(look), '--force')
        self.assertEqual(len(self.set_aside(look)), 1)
        self.assertEqual(git('status', '--porcelain', cwd=other), '?? .gitignore\n')

    def test_open_reaches_an_enclosing_work_tree_through_a_link(self):
        self.ok('a', 'sync', 'demo')
        other, link = self.tmp / 'other', self.tmp / 'link'
        git('init', '-q', str(other), cwd=self.tmp)
        (other / 'share').mkdir()
        link.symlink_to(other / 'share')
        self.assertIn('would track it: add /share/demo', self.refused('b', 'open', 'demo', str(link / 'demo')))
        (other / '.gitignore').write_text('/share/\n')
        self.ok('b', 'open', 'demo', str(link / 'demo'))

    def test_open_says_how_to_untrack_files_an_enclosing_work_tree_already_has(self):
        self.ok('a', 'sync', 'demo')
        other = (self.tmp / 'other').resolve()
        look = other / 'demo'
        git('init', '-q', str(other), cwd=self.tmp)
        look.mkdir()
        (look / 'a.md').write_text('old\n')
        git('add', '.', cwd=other)
        (other / '.gitignore').write_text('*\n')
        message = self.refused('b', 'open', 'demo', str(look), '--force')
        self.assertIn(f'run git -C {other} rm -r --cached {look}', message)
        git('rm', '-rq', '--cached', str(look), cwd=other)
        self.ok('b', 'open', 'demo', str(look), '--force')

    def test_first_sync_conflict_recipe_keeps_the_merge(self):
        self.ok('a', 'sync', 'demo')
        self.store['b'].mkdir(parents=True)
        (self.store['b'] / 'a.md').write_text('b never synced\n')
        self.assertIn('both changed', self.refused('b', 'sync', 'demo'))
        self.assertIn('still syncs demo with', self.ok('b', 'open', 'demo', str(self.tmp / 'theirs')))
        (self.store['b'] / 'a.md').write_text('merged\n')
        self.assertIn(str(self.store['b']), self.ok('b', 'seal', 'demo', '--force'))
        self.ok('a', 'sync', 'demo')
        self.assertEqual((self.store['a'] / 'a.md').read_text(), 'merged\n')

    def test_first_sync_into_a_chosen_directory_is_remembered(self):
        self.ok('a', 'sync', 'demo')
        custom = self.tmp / 'custom'
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo', str(custom)))
        self.assertIn(f'demo: up to date (', self.ok('b', 'status'))
        self.assertIn(str(custom), self.ok('b', 'status'))
        self.assertIn('still syncs demo with', self.ok('b', 'open', 'demo', str(self.tmp / 'look')))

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
        run('git', 'status', cwd=b)  # rewrites .git/index: not a change
        self.assertIn('up to date', self.ok('b', 'sync', 'demo'))
        (store / '.gitignore').write_text('raw/\n*.tmp\n')
        (store / 'notes').write_text('now a file\n')
        self.ok('a', 'sync', 'demo')
        (b / 'notes').mkdir()  # b holds an ignored file where a now has a file
        (b / 'notes' / 'cache.tmp').write_text('x')
        (b / '.gitignore').write_text('raw/\n*.tmp\n')
        out = self.ok('b', 'open', 'demo', '--force')
        self.assertIn('could not move notes into the new copy', out)
        self.assertEqual((b / 'raw' / 'mine.json').read_text(), 'b only')
        aside = self.set_aside(self.store['b'])
        self.assertEqual((aside[0] / 'notes' / 'cache.tmp').read_text(), 'x')

    def test_a_file_another_computer_starts_to_ignore_stays(self):
        for name in ('directory', 'repository'):  # which a then turns into one, or already is one
            with self.subTest(name=name):
                a, b = self.home['a'] / name, self.home['b'] / name
                (a / 'raw').mkdir(parents=True)
                (a / 'raw' / ':(x) scan.pdf').write_text('scan\n')
                (a / 'raw' / 're\u0301sume\u0301.md').write_text('mine\n')
                (a / 'old.md').write_text('to be deleted\n')
                if name == 'repository':
                    git('init', '-q', cwd=a)
                self.ok('a', 'sync', name)
                self.ok('b', 'sync', name)
                git('init', '-q', cwd=a)
                (a / '.gitignore').write_text('/raw/*.pdf\nr\u00e9sum\u00e9.md\n')  # as typed; a Mac stores it as above
                (a / 'old.md').unlink()
                self.ok('a', 'sync', name)
                # git minds that somebody else owns b's directory unless told which repository it is
                other_owner = self.shim('git', f'case "$2" in {self.home["b"]}/*) '
                                               'export GIT_TEST_ASSUME_DIFFERENT_OWNER=1;; esac')
                self.assertIn(f'{name} now ignores raw/:(x) scan.pdf, raw/re\u0301sume\u0301.md: kept here, but',
                              self.ok('b', 'sync', name, extra_env=other_owner))
                self.assertEqual((b / 'raw' / ':(x) scan.pdf').read_text(), 'scan\n')
                self.assertEqual((b / 'raw' / 're\u0301sume\u0301.md').read_text(), 'mine\n')
                self.assertFalse((b / 'old.md').exists())
                self.assertFalse([p for p in self.home['b'].iterdir() if '.replaced-' in p.name])
                self.assertIn(f'{name}: up to date', self.ok('b', 'status'))

    def test_a_deleted_file_that_an_ignore_rule_matches(self):
        store = self.store['a']
        git('init', '-q', cwd=store)
        (store / '.gitignore').write_text('*.pdf\n')
        for name in ('one.pdf', 'two.pdf'):
            (store / name).write_text('scan\n')
        git('add', '-f', '-A', cwd=store)
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        (store / 'one.pdf').unlink()  # git still tracks it, so it does not count as ignored
        git('rm', '-q', '-f', 'two.pdf', cwd=store)
        self.ok('a', 'sync', 'demo')
        self.assertIn('demo now ignores two.pdf: kept here', self.ok('b', 'sync', 'demo'))
        self.assertEqual([p.name for p in self.store['b'].glob('*.pdf')], ['two.pdf'])
        self.assertIn('demo: up to date', self.ok('b', 'status'))

    def test_a_folder_that_became_a_submodule_elsewhere(self):
        store = self.store['a']
        git('init', '-q', cwd=store)
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        (self.store['b'] / '.git' / 'hooks').mkdir()
        (store / 'sub' / 'run.sh').unlink()
        git('update-index', '--add', '--cacheinfo', '160000,' + '1' * 40 + ',sub', cwd=store)
        self.ok('a', 'sync', 'demo')
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo'))
        self.assertFalse((self.store['b'] / 'sub' / 'run.sh').exists())
        self.assertTrue((self.store['b'] / '.git' / 'hooks').exists())
        self.assertEqual([p.name for p in self.home['b'].iterdir()], ['demo'])

    def test_decomposed_names_are_sealed_where_git_composes_them(self):
        # git on macOS (core.precomposeunicode, set by git init) reports "e + accent" names as one character,
        # while listing the directory returns them as stored. This shim does the same anywhere.
        compose = ('import sys, unicodedata; '
                   'sys.stdout.buffer.write(unicodedata.normalize("NFC", sys.stdin.buffer.read().decode()).encode())')
        mac = self.shim('git', f'case " $* " in *" ls-files "*) $REAL "$@" | {sys.executable} -c \'{compose}\'; exit;; '
                               'esac')
        store, stored = self.store['a'], 're\u0301sume\u0301'
        git('init', '-q', cwd=store)
        (store / stored).mkdir()
        (store / stored / f'{stored}.md').write_text('mine\n')
        self.ok('a', 'sync', 'demo', extra_env=mac)
        self.ok('b', 'sync', 'demo')
        self.assertEqual((self.store['b'] / stored / f'{stored}.md').read_text(), 'mine\n')

    def needs_apart(self, one, other):
        """Skip on a disk where both names are one file, as on a Mac."""
        (self.tmp / one).touch()
        if (self.tmp / other).exists():
            self.skipTest(f'this disk does not tell {one!a} from {other!a}')

    def test_an_ignore_pattern_matches_a_decomposed_name_everywhere(self):
        # The pattern as typed, the folder as a Mac's Finder names it: only git on a Mac takes the two for one name
        store, folder = self.store['a'], 'zdje\u0328cia'
        git('init', '-q', cwd=store)
        (store / '.gitignore').write_text('zdj\u0119cia/\n')
        (store / folder).mkdir()
        (store / folder / 'scan.png').write_text('scan\n')
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        self.assertFalse((self.store['b'] / folder).exists())
        (self.store['b'] / 'a.md').write_text('newer\n')
        self.ok('b', 'sync', 'demo')
        self.assertIn('opened demo', self.ok('a', 'sync', 'demo'))
        self.assertEqual((store / folder / 'scan.png').read_text(), 'scan\n')  # carried over like any ignored file
        self.assertIn('demo: up to date', self.ok('a', 'status'))

    def test_an_archive_opens_whatever_this_computer_would_have_sealed(self):
        store = self.store['a']
        git('init', '-q', cwd=store)
        (store / '.gitignore').write_text('*.png\n')
        (store / 'scan.png').write_text('scan\n')
        other_reading = 'real = private.selection\nprivate.selection = lambda folder: {*real(folder), "scan.png"}'
        sealed = self.patched('a', other_reading, 'sync', 'demo')
        self.assertIn('sealed and pushed', sealed.stdout, sealed.stderr)
        self.ok('b', 'sync', 'demo')
        self.assertEqual((self.store['b'] / 'scan.png').read_text(), 'scan\n')

    def test_two_spellings_of_one_name_are_refused(self):
        self.needs_apart('caf\u00e9.md', 'cafe\u0301.md')
        store = self.store['a']
        git('init', '-q', cwd=store)
        (store / '.gitignore').write_text('cafe\u0301.md\n')
        (store / 'caf\u00e9.md').write_text('wanted\n')
        self.ok('a', 'sync', 'demo')
        (store / 'cafe\u0301.md').write_text('ignored\n')  # git lists the other one, to which this name composes
        self.assertIn('local changes', self.ok('a', 'status'))
        message = self.refused('a', 'sync', 'demo')
        self.assertIn(r"'cafe\u0301.md'", message)
        self.assertIn(r"'caf\xe9.md'", message)
        (store / 'cafe\u0301.md').rename(store / 'other-cafe\u0301.md')
        self.ok('a', 'sync', 'demo')

    def test_case_only_renames_travel_where_git_ignores_case(self):
        # git init sets core.ignorecase on a Mac; git then lists a file renamed only in case by its old name.
        store = self.store['a']
        git('init', '-q', cwd=store)
        git('config', 'core.ignorecase', 'true', cwd=store)
        (store / 'Drafts').mkdir()
        for old in ('Notes.md', 'Drafts/\u00c9t\u00e9.md'):
            (store / old).write_text('first\n')
        git('add', '-A', cwd=store)
        git('commit', '-qm', 'add notes', cwd=store)
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        (store / 'Notes.md').rename(store / 'notes.md')
        (store / 'Drafts').rename(store / 'drafts')
        for new in ('notes.md', 'drafts/\u00c9t\u00e9.md'):
            (store / new).write_text('edited\n')
        self.assertIn('sealed and pushed', self.ok('a', 'sync', 'demo'))
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo'))
        for new in ('notes.md', 'drafts/\u00c9t\u00e9.md'):
            self.assertEqual((self.store['b'] / new).read_text(), 'edited\n')
        names = {p.name for p in self.store['b'].iterdir()}
        self.assertFalse(names & {'Notes.md', 'Drafts'}, names)
        self.assertIn('demo: up to date', self.ok('b', 'status'))

    def test_an_ignore_pattern_means_the_same_where_git_ignores_case(self):
        # a is the Mac: *.pdf would ignore b's Scan.PDF there, and its next seal would drop the file.
        for computer in 'ab':
            self.ok(computer, 'sync', 'demo')
        git('init', '-q', cwd=self.store['b'])
        (self.store['b'] / '.gitignore').write_text('*.pdf\n')
        (self.store['b'] / 'Scan.PDF').write_text('scan\n')
        (self.store['b'] / 'draft.pdf').write_text('ignored\n')
        self.ok('b', 'sync', 'demo')
        self.ok('a', 'sync', 'demo')
        git('config', 'core.ignorecase', 'true', cwd=self.store['a'])
        self.assertIn('demo: up to date', self.ok('a', 'status'))
        (self.store['a'] / 'a.md').write_text('edited\n')
        self.ok('a', 'sync', 'demo')
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo'))
        self.assertEqual((self.store['b'] / 'Scan.PDF').read_text(), 'scan\n')
        self.assertFalse((self.store['a'] / 'draft.pdf').exists())

    def test_an_ignored_file_renamed_only_in_case_leaves_an_archive_that_opens(self):
        # Tracked as Scan.pdf despite *.pdf, now scan.pdf: ignored everywhere until git tracks the new spelling.
        store = self.store['a']
        git('init', '-q', cwd=store)
        git('config', 'core.ignorecase', 'true', cwd=store)
        (store / '.gitignore').write_text('*.pdf\n')
        (store / 'Scan.pdf').write_text('scan\n')
        git('add', '-f', '-A', cwd=store)
        git('commit', '-qm', 'add a scan', cwd=store)
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        (store / 'Scan.pdf').rename(store / 'scan.pdf')
        self.ok('a', 'sync', 'demo')
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo'))
        git('rm', '-q', '--cached', 'Scan.pdf', cwd=store)
        git('add', '-f', 'scan.pdf', cwd=store)
        self.ok('a', 'sync', 'demo')
        self.assertIn('opened demo', self.ok('b', 'sync', 'demo'))
        self.assertEqual((self.store['b'] / 'scan.pdf').read_text(), 'scan\n')

    def test_files_where_git_recorded_a_submodule_are_never_left_behind(self):
        store, inner = self.store['a'], self.store['a'] / 'my proj'
        git('init', '-q', cwd=store)
        git('init', '-q', str(inner), cwd=store)
        (inner / 'plan.md').write_text('plan\n')
        git('add', '-A', cwd=inner)
        git('commit', '-qm', 'plan', cwd=inner)
        git('add', '-A', cwd=store)
        self.assertIn('is a nested git repository', self.refused('a', 'sync', 'demo'))
        shutil.rmtree(inner / '.git')  # git still has the folder down as a submodule, and lists nothing in it
        message = self.refused('a', 'sync', 'demo')
        self.assertIn(f"git has {inner} down as a submodule", message)
        self.assertEqual(run('sh', '-c', message.partition('sealed: run ')[2]).returncode, 0)
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        self.assertEqual((self.store['b'] / 'my proj' / 'plan.md').read_text(), 'plan\n')

    def test_another_repositorys_rules_never_decide_what_is_sealed(self):
        # An empty .git (say a git init that was stopped) in a home directory kept in git, which ignores the data
        home, store = self.home['a'], self.store['a']
        git('init', '-q', cwd=home)
        (home / '.gitignore').write_text('*\n')
        self.ok('a', 'sync', 'demo')
        (store / '.git').mkdir()
        self.assertIn(f"git ls-files: fatal: not a git repository: '{store}/.git'", self.refused('a', 'sync', 'demo'))
        shutil.rmtree(store / '.git')
        # Run from a git hook of some repository, which sets these: that one is empty, the data's own tracks a.md
        git('init', '-q', cwd=store)
        (store / '.gitignore').write_text('a.md\n')
        git('add', '-f', 'a.md', cwd=store)
        for variable, value in (('GIT_DIR', home / '.git'), ('GIT_INDEX_FILE', home / '.git' / 'index')):
            with self.subTest(variable=variable):
                (store / 'edit.md').write_text(variable)
                self.assertIn('sealed and pushed', self.ok('a', 'sync', 'demo', extra_env={variable: str(value)}))
                self.ok('b', 'sync', 'demo')
                self.assertTrue((self.store['b'] / 'a.md').exists())

    def test_a_hooks_author_is_never_published(self):
        # git sets these for a hook: the private repository's own identity, say a work address
        mine = {f'GIT_{who}_{what}': 'private@example.test' for who in ('AUTHOR', 'COMMITTER')
                for what in ('NAME', 'EMAIL')}
        self.ok('a', 'sync', 'demo', extra_env={**mine, 'GIT_AUTHOR_DATE': '1000000000 +0900',
                                                'GIT_CONFIG_PARAMETERS': "'user.email=private@example.test'"})
        commit = git('--git-dir', str(self.tmp / 'remote.git'), 'cat-file', '-p', 'private-data', cwd=self.tmp)
        self.assertEqual(commit.count('Test <test@example.test>'), 3, commit)
        self.assertNotIn('+0900', commit)

    def test_only_what_git_cannot_read_stops_a_seal(self):
        git('init', '-q', cwd=self.store['a'])
        for n, (warning, stops) in enumerate((('some option is deprecated', False),
                                              ("could not open directory 'sub/': Permission denied", True),
                                              ("unable to access '.gitignore': Permission denied", True))):
            with self.subTest(warning=warning):
                (self.store['a'] / 'a.md').write_text(f'{n}\n')
                says = self.shim('git', 'case " $* " in *" ls-files "*) [ "$LC_ALL" = C ] && '
                                        f'echo "warning: {warning}" >&2 || echo "auf Deutsch" >&2;; esac')
                result = self.tool('a', 'sync', 'demo', extra_env={**says, 'LC_ALL': 'de_DE.UTF-8'})
                self.assertIn(f'git cannot list all of it: warning: {warning}' if stops else 'sealed and pushed',
                              result.stderr if stops else result.stdout, result)

    def test_a_folder_git_cannot_read_is_not_taken_for_a_deleted_one(self):
        store = self.store['a']
        git('init', '-q', cwd=store)
        self.ok('a', 'sync', 'demo')
        os.chmod(store / 'sub', 0)
        self.addCleanup(os.chmod, store / 'sub', 0o700)
        if os.access(store / 'sub', os.R_OK):
            self.skipTest('root can read every folder')
        self.assertIn("git cannot list all of it: warning: could not open directory 'sub/'",
                      self.refused('a', 'sync', 'demo'))
        self.assertIn('demo: sync would refuse', self.tool('a', 'status').stdout)
        os.chmod(store / 'sub', 0o700)
        self.assertIn('up to date', self.ok('a', 'sync', 'demo'))

    def test_git_config_and_hooks_never_travel(self):
        store = self.store['a']
        git('init', '-q', cwd=store)
        git('config', 'user.name', 'only-on-a', cwd=store)
        (store / '.git' / 'hooks' / 'post-checkout').write_text('#!/bin/sh\n')
        self.ok('a', 'sync', 'demo')
        b = self.store['b']
        self.ok('b', 'sync', 'demo')
        self.assertNotIn('only-on-a', (b / '.git' / 'config').read_text())
        self.assertFalse((b / '.git' / 'hooks').exists())
        self.assertIn('only-on-a', (store / '.git' / 'config').read_text())
        (store / 'vendor').mkdir()
        git('init', '-q', str(store / 'vendor'), cwd=self.tmp)
        self.assertIn('nested git repository', self.refused('a', 'sync', 'demo'))
        shutil.rmtree(store / 'vendor')
        (store / '.git' / 'shallow').write_text('0' * 40 + '\n')
        self.assertIn('a shallow history', self.refused('a', 'sync', 'demo'))
        os.unlink(store / '.git' / 'shallow')
        git('config', 'extensions.objectFormat', 'sha256', cwd=store)
        self.assertIn('SHA-256 objects', self.refused('a', 'sync', 'demo'))

    def test_never_seals_what_could_not_be_opened(self):
        self.needs_apart('.probe', '.Probe')
        self.ok('a', 'sync', 'demo')
        before = git('ls-remote', 'origin', 'private-data', cwd=self.tmp / 'a')
        store = self.store['a']
        for name in ('sub/.Git', '.Git', '.git.'):  # git on a Mac would run code from it, so no archive may carry it
            (store / name).mkdir()
            (store / name / 'note.md').write_text('x\n')
            for command in (('sync', 'demo'), ('seal', 'demo', '--force')):
                message = self.refused('a', *command)
                self.assertIn(f'{store} cannot be sealed, as no computer could open it: archive carries {name}',
                              message)
                self.assertEqual(message.count('\n'), 1, message)
            self.assertEqual(git('ls-remote', 'origin', 'private-data', cwd=self.tmp / 'a'), before)
            shutil.rmtree(store / name)
        self.assertIn('up to date', self.ok('a', 'sync', 'demo'))

    def test_a_split_index_is_refused(self):
        # .git/index then needs .git/sharedindex.*, which does not travel: git could not read an opened copy
        store = self.store['a']
        git('init', '-q', cwd=store)
        git('add', '-A', cwd=store)
        git('update-index', '--split-index', cwd=store)
        self.assertTrue(list((store / '.git').glob('sharedindex.*')))
        self.assertIn('a split index (undo it with git update-index --no-split-index)',
                      self.refused('a', 'sync', 'demo'))
        git('update-index', '--no-split-index', cwd=store)
        self.assertTrue(list((store / '.git').glob('sharedindex.*')))  # git leaves the unused file for two weeks
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo')
        self.assertIn('up to date', self.ok('b', 'sync', 'demo'))

    def test_rekey_and_squash(self):
        self.ok('a', 'sync', 'demo')
        self.ok('b', 'sync', 'demo', key=1)
        self.assertIn('cannot decrypt', self.refused('a', 'verify', 'demo', key=2))
        self.write_recipients(self.tmp / 'a', self.keys)
        self.assertIn('differs from origin/main', self.refused('a', 'rekey'))
        self.push_recipients('a', self.keys)
        self.assertIn('sealed to 2 keys, recipients lists 3', self.refused('a', 'check'))
        self.assertIn('resealed to 3 keys', self.ok('a', 'rekey'))
        self.assertIn('verified demo', self.ok('a', 'verify', 'demo', key=2))
        self.push_recipients('a', self.keys[1:])  # key0 is lost
        self.ok('a', 'rekey', key=2)
        self.assertIn('cannot decrypt', self.refused('a', 'verify', 'demo', key=0))
        self.assertIn('demo: up to date', self.ok('a', 'status'))  # rekey kept the stamp
        (self.store['b'] / 'b.md').write_text('from b\n')  # b has not pulled main: it must not seal to key0
        self.assertIn('differs from origin/main', self.refused('b', 'sync', 'demo', key=1))
        git('pull', '-q', '--ff-only', cwd=self.tmp / 'b')
        self.assertIn('sealed and pushed', self.ok('b', 'sync', 'demo', key=1))  # a rekey is no conflict
        self.assertIn('cannot decrypt', self.refused('a', 'verify', 'demo', key=0))
        self.assertIn('4 commits', self.ok('a', 'status'))
        self.ok('a', 'squash')
        self.assertEqual(git('--git-dir', str(self.tmp / 'remote.git'), 'rev-list', '--count', 'private-data',
                             cwd=self.tmp).strip(), '1')
        self.assertIn('opened demo', self.ok('a', 'sync', 'demo', key=1))
        self.assertIn('kept at', self.ok('b', 'open', 'demo', '--force', key=1))
        self.assertIn('up to date', self.ok('b', 'sync', 'demo', key=None))  # no key needed when nothing changed

    def test_post_quantum_keys_work_but_never_beside_others(self):
        # What age-keygen makes by default since age 1.4
        quantum = [self.tmp / f'quantum{n}' for n in range(2)]
        if run('age-keygen', '-pq', '-o', str(quantum[0])).returncode:
            self.skipTest('this age knows no post-quantum keys')
        run('age-keygen', '-pq', '-o', str(quantum[1]))
        self.ok('a', 'sync', 'demo')
        self.push_recipients('a', [self.keys[0], quantum[0]])
        self.assertIn('make a plain key with age-keygen -pq=false', self.refused('a', 'check'))
        self.push_recipients('a', quantum)
        self.assertIn('resealed to 2 keys', self.ok('a', 'rekey'))
        self.keys += quantum
        self.assertIn('verified demo', self.ok('a', 'verify', 'demo', key=4))
        self.assertIn('cannot decrypt', self.refused('a', 'verify', 'demo', key=0))
        self.store['a'].joinpath('a.md').write_text('newer\n')
        self.assertIn('sealed and pushed', self.ok('a', 'sync', 'demo', key=3))

    def test_the_way_back_to_an_older_version(self):
        self.ok('a', 'sync', 'demo')
        (self.store['a'] / 'a.md').write_text('a bad edit\n')
        self.ok('a', 'sync', 'demo')
        undo = self.ok('a', 'squash').splitlines()[-1]
        git('gc', '-q', '--prune=now', cwd=self.tmp / 'a')
        self.assertEqual(run('sh', '-c', undo).returncode, 0)
        self.assertIn('private-data: 2 commits', self.ok('a', 'status'))
        self.assertIn('demo: up to date', self.ok('a', 'status'))
        # The README's commands, with a key file for the YubiKey and the tool itself for make
        steps = (HERE / 'README.md').read_text().partition('## Getting an older version back')[2].split('```')[1]
        commit = git('rev-parse', 'origin/private-data~1', cwd=self.tmp / 'a').strip()
        for name, value in (('sh\n', ''), ('make private-', f'{sys.executable} private/private.py '), ('NAME', 'demo'),
                            ('COMMIT', commit), ('OLD', str(self.tmp / 'old')),
                            ('age-plugin-yubikey --identity', f'cat {self.keys[0]}')):
            self.assertIn(name, steps)
            steps = steps.replace(name, value)
        result = run('sh', '-ec', steps, cwd=self.tmp / 'a')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'commit {commit}', result.stdout)
        self.assertEqual((self.tmp / 'old' / 'data' / 'a.md').read_text(), 'alpha\n')

    def test_rekey_after_swapping_one_age_key_for_another(self):
        # Same number of keys, and a header does not name plain age keys: only resealing shuts the old one out.
        self.ok('a', 'sync', 'demo')
        self.push_recipients('a', [self.keys[0], self.keys[2]])
        self.assertIn('demo: resealed to 2 keys', self.ok('a', 'rekey'))
        self.assertIn('verified demo', self.ok('a', 'verify', 'demo', key=2))
        self.assertIn('cannot decrypt', self.refused('a', 'verify', 'demo', key=1))
        self.assertIn('demo: up to date', self.ok('a', 'status'))

    def test_a_rekey_during_a_fetch_never_leaves_the_dropped_key_in_use(self):
        # b drops key 1 and rekeys between a's two fetches: a must not seal that new archive to its old list.
        self.ok('a', 'sync', 'demo')
        self.write_recipients(self.tmp / 'b', [self.keys[0], self.keys[2]])
        git('commit', '-qam', 'swap', cwd=self.tmp / 'b')
        (self.store['a'] / 'a.md').write_text('edited\n')
        raced = self.shim('git', '$REAL "$@"; status=$?\n'
                          f'case " $* " in *" fetch "*) if mkdir {self.tmp}/raced 2>/dev/null; then\n'
                          f'PATH={os.environ["PATH"]}; $REAL -C {self.tmp}/b push -q origin HEAD:main\n'
                          f'{sys.executable} -I {self.tmp}/b/private/private.py rekey -i {self.keys[0]} '
                          f'>{self.tmp}/raced/log 2>&1\nfi;; esac\nexit $status')
        result = self.tool('a', 'sync', 'demo', extra_env=raced)
        self.assertIn('resealed to 2 keys', (self.tmp / 'raced' / 'log').read_text())
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('differs from origin/main', result.stderr)
        self.assertIn('cannot decrypt', self.refused('b', 'verify', 'demo', key=1))
        git('pull', '-q', '--ff-only', 'origin', 'main', cwd=self.tmp / 'a')
        self.assertIn('sealed and pushed', self.ok('a', 'sync', 'demo'))
        self.assertIn('verified demo', self.ok('b', 'verify', 'demo', key=2))

    def test_a_rekey_while_your_key_is_checked_never_leaves_the_dropped_key_in_use(self):
        # b drops key 1 and rekeys, and something runs "git fetch" in a's clone, after a compared its key list with
        # main's. Neither a new name nor --force looks at the pushed archive's own keys.
        self.ok('a', 'sync', 'demo')
        other = self.home['a'] / 'other'
        other.mkdir()
        (other / 'o.md').write_text('other\n')
        for replacement, command in ((2, ('seal', 'other')), (1, ('seal', 'demo', '--force'))):
            with self.subTest(command=command):
                self.write_recipients(self.tmp / 'b', [self.keys[0], self.keys[replacement]])
                git('commit', '-qam', 'swap', cwd=self.tmp / 'b')
                raced = self.shim('age-keygen', f'(PATH={os.environ["PATH"]}; git -C {self.tmp}/b push -q origin '
                                  f'HEAD:main; {sys.executable} -I {self.tmp}/b/private/private.py rekey '
                                  f'-i {self.keys[0]}; git -C {self.tmp}/a fetch -q) >{self.tmp}/raced 2>&1')
                result = self.tool('a', *command, extra_env=raced)
                self.assertIn('demo: resealed to 2 keys', (self.tmp / 'raced').read_text())
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn('nothing changed; another computer may have pushed', result.stderr)
                self.assertEqual(self.branch_files(), ['demo.tar.gz.age'])
                git('pull', '-q', '--ff-only', 'origin', 'main', cwd=self.tmp / 'a')

    def test_rekey_leaves_archives_sealed_to_the_same_yubikeys(self):
        sys.path.insert(0, str(HERE))
        import contextlib
        import private
        from unittest.mock import patch
        out = io.StringIO()
        with patch.multiple(private, pushed_recipients=lambda r: None, check_header=lambda *a: None,
                            archives=lambda: {'demo': 'blob'}, git=lambda *a: subprocess.CompletedProcess(a, 0, b'')), \
                contextlib.redirect_stdout(out):  # the repository's own list: YubiKeys only
            private.rekey()
        self.assertIn('demo: already sealed', out.getvalue())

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
            'differ from its manifest': [('data', None), ('data/a.md', b'x'),
                                         ('MANIFEST.sha256', b'0' * 64 + b'  data/a.md\n')],
            'lacks its data directory': [('data', b'file'), ('MANIFEST.sha256', b'')],
            'unexpected archive member': [('etc/x', b''), ('MANIFEST.sha256', b'')],
            'carries .git/config': [('data', None), ('data/.git', None), ('data/.git/config', b'[core]\n'),
                                    ('MANIFEST.sha256', b'')],
            'carries .git/commondir': [('data', None), ('data/.git', None), ('data/.git/commondir', b'x\n'),
                                       ('MANIFEST.sha256', b'')],
            'carries .git/CONFIG': [('data', None), ('data/.git', None), ('data/.git/CONFIG', b'[core]\n'),
                                    ('MANIFEST.sha256', b'')],
            'carries .GIT,': [('data', None), ('data/.GIT', None), ('data/.GIT/config', b'[core]\n'),
                                    ('MANIFEST.sha256', b'')],
            'carries sub/.git,': [('data', None), ('data/sub', None), ('data/sub/.git', None),
                                        ('data/sub/.git/config', b''), ('MANIFEST.sha256', b'')],
            'carries .git/objects/../config': [('data', None), ('data/.git', None), ('data/.git/objects', None),
                                               ('data/.git/objects/../config', b''), ('MANIFEST.sha256', b'')],
            'carries .g\u200cit': [('data', None), ('data/.g\u200cit', None), ('data/.g\u200cit/config', b''),
                                   ('MANIFEST.sha256', b'')],
            'laid out as a bare git repository': [('data', None), ('data/notes', None), ('data/notes/HEAD', b''),
                                                  ('data/notes/objects', None), ('data/notes/refs', None),
                                                  ('MANIFEST.sha256', EMPTY_SHA256 + b'  data/notes/HEAD\n')],
            'carries .git/objects/info/alternates': [('data', None), ('data/.git', None),
                                                     ('data/.git/objects', None), ('data/.git/objects/info', None),
                                                     ('data/.git/objects/info/alternates', b'/x\n'),
                                                     ('MANIFEST.sha256', b'')],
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
            self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith('bad')], [])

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
        keys = private.recipients_of()
        self.assertTrue(all(private.recipient_tag(k) for k in keys))
        self.assertEqual(private.fingerprint(keys), '3ccf-550f-6c50-72bd')


@unittest.skipUnless(shutil.which('make'), 'make is not installed')
class MakeTargets(unittest.TestCase):
    def test_make_does_not_expand_values_when_exporting_to_a_real_recipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / 'python3'
            stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            stub.chmod(0o755)
            value = 'a$b $(shell echo EXPANDED >&2)'
            result = run('make', '--no-print-directory', 'private-sync', 'NAME=demo', 'DIR=' + value,
                         cwd=HERE.parent, env=dict(os.environ, PATH=tmp + os.pathsep + os.environ['PATH']))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('EXPANDED', result.stderr)
            self.assertEqual(result.stdout.splitlines(), ['-I', 'private/private.py', 'sync', 'demo', value])

    def test_a_value_with_a_space_or_a_semicolon_reaches_the_tool_as_one_argument(self):
        # The recipe once pasted NAME, DIR and IDENTITY into the shell line as they were
        result = subprocess.run(['make', '-n', '--no-print-directory', 'private-sync', 'NAME=demo', "DIR=/tmp/a b;touch pwn", "IDENTITY=/tmp/it's key"],
                                cwd=HERE.parent, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        line = ' '.join(result.stdout.replace('\\\n', ' ').split())
        self.assertIn("private.py sync 'demo' '/tmp/a b;touch pwn' -i '/tmp/it'\\''s key'", line)
        # make must not expand a $ of its own in a value
        dollar = subprocess.run(['make', '-n', '--no-print-directory', 'private-sync', 'NAME=demo', 'DIR=a$b $(shell echo X)'],
                                cwd=HERE.parent, capture_output=True, text=True)
        self.assertIn("'a$b $(shell echo X)'", ' '.join(dollar.stdout.replace('\\\n', ' ').split()), dollar.stderr)
        bare = subprocess.run(['make', '-n', '--no-print-directory', 'private-status'], cwd=HERE.parent, capture_output=True, text=True)
        self.assertEqual(' '.join(bare.stdout.replace('\\\n', ' ').split()), 'python3 -I private/private.py status')


if __name__ == '__main__':
    unittest.main()
