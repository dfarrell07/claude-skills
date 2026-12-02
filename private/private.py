#!/usr/bin/env python3
"""Private skill data, kept in this public repository only as YubiKey ciphertext (see README.md).

Archives live on the orphan branch private-data of the origin remote, one <name>.tar.gz.age each, so code
history and plugin installs never carry them. DIR defaults to the directory this computer last used for NAME,
else ${XDG_DATA_HOME:-~/.local/share}/NAME. Every command except check fetches the branch first; every command
that changes it pushes at once and leaves nothing unpushed.

  sync NAME [DIR]    open a newer archive, seal local changes, or stop on a conflict: the everyday command
  status             each archive: up to date, newer archive pushed elsewhere, local changes, or both
  seal NAME [DIR]    encrypt DIR to every key in recipients (--force: replace an archive this computer has not seen)
  open NAME [DIR]    decrypt into DIR with a plugged-in YubiKey (--force: set local changes aside, never deleted)
  verify NAME        decrypt in memory and check every file against the manifest; writes nothing
  rekey              re-encrypt every archive not sealed to exactly the keys in recipients
  squash             replace the branch's history with one commit of its current archives
  check              offline: private/ on this branch and every fetched archive are as they should be

When DIR is a git work tree, its own .gitignore decides what is sealed, and ignored files stay where they are.
The pattern is laptop-setup's chrome-bookmarks backups (recipients file, header check, identity stubs read from
the key) with Health's fingerprint and per-computer stamp, so nothing is silently overwritten.
"""
import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REMOTE, BRANCH = 'origin', 'private-data'
DATA = f'refs/remotes/{REMOTE}/{BRANCH}'
BECH32 = 'qpzry9x8gf2tvdw0s3jn54khce6mua7l'
MAGIC = b'age-encryption.org/v1\n'
MANIFEST = 'MANIFEST.sha256'
SUFFIX = '.tar.gz.age'
MAX_BYTES = 50 * 1024 * 1024  # GitHub refuses files over 100 MB; every version stays in the branch's history
TRACKED = re.compile(r'(README\.md|recipients|private\.py|test_private\.py)')
NAME = re.compile(r'[a-z0-9][a-z0-9-]*')


class Refused(Exception):
    pass


def git(*args, data=None, ok=(0,), cwd=None):
    result = subprocess.run(['git', '-C', str(cwd or HERE), *args], input=data, capture_output=True)
    if result.returncode not in ok:
        raise Refused(f'git {args[0]}: {result.stderr.decode(errors="replace").strip()[:300]}')
    return result


def sha256(data):
    return hashlib.sha256(data).hexdigest()


# Keys

def recipients_of(path=None):
    path = path or HERE / 'recipients'
    found = [l.strip() for l in path.read_text(encoding='utf-8').splitlines()]
    found = [l for l in found if l and not l.startswith('#')]
    for r in found:
        if not re.fullmatch(r'age1(yubikey1)?[' + BECH32 + r']{20,200}', r):
            raise Refused(f'{path}: not an age recipient line: {r[:16]}...')
    if len(set(found)) != len(found):
        raise Refused(f'{path}: a recipient is listed twice')
    if len(found) < 2:
        raise Refused(f'{path}: list at least two keys, so losing one does not lose the data')
    return found


def fingerprint(recipients):
    digest = sha256('\n'.join(sorted(set(recipients))).encode())
    return '-'.join(digest[i:i + 4] for i in range(0, 16, 4))


def recipient_tag(recipient):
    """The 4-byte tag age-plugin-yubikey writes in its piv-p256 stanza; None for other recipient types."""
    if not recipient.startswith('age1yubikey1'):
        return None
    acc = bits = 0
    out = bytearray()
    for v in [BECH32.index(c) for c in recipient[len('age1yubikey1'):]][:-6]:
        acc, bits = (acc << 5) | v, bits + 5
        while bits >= 8:
            bits -= 8
            out.append((acc >> bits) & 0xff)
    return base64.b64encode(hashlib.sha256(bytes(out)).digest()[:4]).decode().rstrip('=')


def check_header(name, cipher, recipients):
    """Refuse unless cipher is age ciphertext with one stanza per listed recipient (YubiKeys by tag)."""
    head = cipher[:64 * 1024]
    if not head.startswith(MAGIC) or b'\n---' not in head:
        raise Refused(f'{name}: not age ciphertext')
    stanzas = [l[3:].split() for l in head[:head.index(b'\n---')].decode('ascii', 'replace').splitlines()
               if l.startswith('-> ')]
    stanzas = [s for s in stanzas if s and not s[0].endswith('-grease')]
    if len(stanzas) != len(recipients):
        raise Refused(f'{name}: sealed to {len(stanzas)} keys, recipients lists {len(recipients)}')
    want = sorted(t for t in map(recipient_tag, recipients) if t)
    have = sorted(s[1] for s in stanzas if s[0] == 'piv-p256' and len(s) > 1)
    if want != have:
        raise Refused(f'{name}: not sealed to the YubiKeys in recipients')


# The data branch: fetched into a remote-tracking ref, written with plumbing, pushed at once

def fetch():
    if git('ls-remote', '--exit-code', REMOTE, f'refs/heads/{BRANCH}', ok=(0, 2)).returncode == 2:
        git('update-ref', '-d', DATA)
        return
    git('fetch', '--quiet', '--no-tags', REMOTE, f'+refs/heads/{BRANCH}:{DATA}')


def head():
    return git('rev-parse', '--verify', '--quiet', f'{DATA}^{{commit}}', ok=(0, 1)).stdout.decode().strip() or None


def archives():
    """{name: blob id} of the archives on the fetched branch."""
    if not head():
        return {}
    out = git('ls-tree', '--full-tree', '-z', DATA).stdout.decode().split('\0')[:-1]
    found = {}
    for entry in out:
        meta, path = entry.split('\t', 1)
        found[path[:-len(SUFFIX)] if path.endswith(SUFFIX) else path] = meta.split()[2]
    return found


def read_archive(name):
    blob = archives().get(name)
    return git('cat-file', 'blob', blob).stdout if blob else None


def publish(changes, message, squash=False):
    """Commit {name: ciphertext} onto the branch (or, squashing, its current tree alone) and push it."""
    base = head()
    entries = {n: b for n, b in archives().items()}
    for name, cipher in changes.items():
        entries[name] = git('hash-object', '-w', '--stdin', data=cipher).stdout.decode().strip()
    tree = git('mktree', '-z', data=b''.join(f'100644 blob {b}\t{n}{SUFFIX}\0'.encode()
                                               for n, b in sorted(entries.items()))).stdout.decode().strip()
    who = git('var', 'GIT_COMMITTER_IDENT').stdout.decode().rsplit(' ', 2)[0]
    message += f'\n\nSigned-off-by: {who}\n'
    parents = ['-p', base] if base and not squash else []
    commit = git('commit-tree', '--no-gpg-sign', tree, *parents, data=message.encode()).stdout.decode().strip()
    lease = [f'--force-with-lease=refs/heads/{BRANCH}:{base}'] if squash else []
    git('push', '--quiet', *lease, REMOTE, f'{commit}:refs/heads/{BRANCH}')
    git('update-ref', DATA, commit)
    return commit


# Per-computer state, in the git directory: never committed or pushed

def state_file(name):
    common = git('rev-parse', '--git-common-dir').stdout.decode().strip()
    return (HERE / common).resolve() / 'private' / f'{name}.json'


def load_state(name):
    path = state_file(name)
    return json.loads(path.read_text()) if path.is_file() else {}


def save_state(name, archive, folder, manifest):
    path = state_file(name)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(fd, 'w') as stream:
        json.dump({'archive': archive, 'dir': str(folder), 'manifest': manifest}, stream)
    os.replace(tmp, path)


def resolve_dir(name, folder, state):
    if folder:
        return Path(folder).expanduser().absolute()
    if state.get('dir'):
        return Path(state['dir'])
    return Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share') / name


def inside_repo(path):
    try:
        path.resolve().relative_to(HERE.parent)
        return True
    except ValueError:
        return False


# Plaintext: one walk serves seal, change detection and replacing, so their file sets always agree

def selection(folder):
    """Relative paths to seal when folder is a git work tree (its .gitignore decides; all of .git), else None."""
    if not (folder / '.git').exists():
        return None
    if not (folder / '.git').is_dir():
        raise Refused(f'{folder}/.git is not a directory (a worktree or submodule?): seal the main checkout')
    out = git('ls-files', '-z', '--cached', '--others', '--exclude-standard', cwd=folder).stdout
    keep = set()
    for path in os.fsdecode(out).split('\0')[:-1]:
        while path and path not in keep:
            keep.add(path)
            path = path.rpartition('/')[0]
    return keep


def kept(rel, keep):
    return keep is None or rel in keep or rel == '.git' or rel.startswith('.git/')


def walk(folder, keep, arc='data', rel=''):
    """(path, arc name) of folder and everything selected under it, sorted; refuses what cannot round-trip."""
    try:
        arc.encode('utf-8')
    except UnicodeEncodeError:
        raise Refused(f'{folder}: name is not UTF-8')
    if arc.splitlines() != [arc]:
        raise Refused(f'{folder}: name has a line break')
    if folder.is_symlink() or not (folder.is_dir() or folder.is_file()):
        raise Refused(f'{folder}: symlinks and special files cannot be sealed')
    yield folder, arc
    if folder.is_dir():
        for child in sorted(folder.iterdir()):
            sub = f'{rel}/{child.name}' if rel else child.name
            if kept(sub, keep):
                yield from walk(child, keep, f'{arc}/{child.name}', sub)


def manifest_line(body, arc):
    return f'{sha256(body)}  {arc}\n'


def manifest_of(folder):
    return ''.join(manifest_line(p.read_bytes(), arc) for p, arc in walk(folder, selection(folder)) if p.is_file())


def pack(folder):
    """gzip'd tar of folder as data/..., owners dropped, plus MANIFEST.sha256 of every file; (bytes, manifest)."""
    buf, lines, sizes = io.BytesIO(), [], []
    with tarfile.open(fileobj=buf, mode='w:gz', format=tarfile.PAX_FORMAT) as tar:
        for path, arc in walk(folder, selection(folder)):
            info = tar.gettarinfo(str(path), arc)
            info.uid = info.gid = 0
            info.uname = info.gname = ''
            if info.islnk():  # a second hard link to a file already added: store it as its own copy
                info.type, info.linkname = tarfile.REGTYPE, ''
            if info.isdir():
                tar.addfile(info)
                continue
            body = path.read_bytes()  # read once, so the manifest always matches what is archived
            info.size = len(body)
            lines.append(manifest_line(body, arc))
            sizes.append((len(body), arc[len('data/'):]))
            tar.addfile(info, io.BytesIO(body))
        manifest = ''.join(lines).encode()
        info = tarfile.TarInfo(MANIFEST)
        info.size, info.mode = len(manifest), 0o600
        tar.addfile(info, io.BytesIO(manifest))
    if buf.tell() > MAX_BYTES:
        largest = ', '.join(f'{p} ({s // 1024 // 1024} MB)' for s, p in sorted(sizes, reverse=True)[:5])
        raise Refused(f'{folder} packs to {buf.tell() // 1024 // 1024} MB, over {MAX_BYTES // 1024 // 1024} MB: '
                      f'ignore or remove large files (largest: {largest})')
    return buf.getvalue(), manifest.decode()


def verify_tar(data):
    """Check a decrypted archive's layout and every file against its manifest, in memory; return the manifest."""
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
        members = tar.getmembers()
        found, manifest = {}, None
        for m in members:
            if not (m.isreg() or m.isdir()) or not (m.name in (MANIFEST, 'data') or m.name.startswith('data/')):
                raise Refused(f'unexpected archive member {m.name!r}')
            if m.name == MANIFEST and m.isreg():
                manifest = tar.extractfile(m).read().decode('utf-8')
            elif m.isreg():
                found[m.name] = sha256(tar.extractfile(m).read())
    if manifest is None or not any(m.name == 'data' and m.isdir() for m in members):
        raise Refused('archive lacks its data directory or manifest')
    listed = {}
    for line in manifest.split('\n')[:-1]:
        digest, _, arc = line.partition('  ')
        listed[arc] = digest
    if found != listed:
        raise Refused('archive files differ from its manifest')
    return manifest


def carry_unselected(old, new, keep, rel=''):
    """Move what old holds outside the selection (ignored files) into new, so replacing never deletes them."""
    left = []
    for child in sorted((old / rel).iterdir()) if (old / rel).is_dir() else []:
        sub = f'{rel}/{child.name}' if rel else child.name
        if not kept(sub, keep):
            if os.path.lexists(new / sub):
                left.append(sub)
            else:
                (new / sub).parent.mkdir(parents=True, exist_ok=True)
                os.rename(child, new / sub)
        elif child.is_dir() and not child.is_symlink() and sub != '.git':
            left += carry_unselected(old, new, keep, sub)
    return left


# age

def encrypt(data, recipients):
    cmd = ['age', '--encrypt'] + [a for r in recipients for a in ('-r', r)]
    result = subprocess.run(cmd, input=data, capture_output=True)
    if result.returncode:
        raise Refused(f'age: {result.stderr.decode(errors="replace").strip()[:300]}')
    check_header('new archive', result.stdout, recipients)
    return result.stdout


def decrypt(name, cipher, identity=None):
    with tempfile.TemporaryDirectory() as scratch:
        source = Path(scratch) / f'{name}{SUFFIX}'
        source.write_bytes(cipher)
        if identity is None:
            identity = Path(scratch) / 'identity'
            try:
                stub = subprocess.run(['age-plugin-yubikey', '--identity'], capture_output=True, text=True,
                                      timeout=60)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise Refused(f'age-plugin-yubikey: {error}')
            if stub.returncode or 'AGE-PLUGIN-YUBIKEY-' not in stub.stdout:
                raise Refused('no YubiKey age identity found: plug one in (Linux: pcscd running), or pass -i FILE')
            fd = os.open(identity, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as stream:
                stream.write(stub.stdout)
            print(f'{name}: touch your YubiKey when it blinks (enter its PIN first if asked)', file=sys.stderr)
        result = subprocess.run(['age', '--decrypt', '-i', str(identity), str(source)], capture_output=True)
    if result.returncode:
        raise Refused(f'cannot decrypt {name}: {result.stderr.decode(errors="replace").strip()[:300]}')
    return result.stdout


# Commands (the _ forms run after fetch)

def changed_files(old, new):
    a, b = set((old or '').split('\n')), set((new or '').split('\n'))
    return sorted({l.split('  ', 1)[1][len('data/'):] for l in a ^ b if '  ' in l})


def describe(names, limit=8):
    return ', '.join(names[:limit]) + (f' and {len(names) - limit} more' if len(names) > limit else '')


def report(verb, name, folder, cipher, manifest, recipients=None):
    print(f'{verb} {name} ({folder}): {manifest.count(chr(10))} files, all checksums match')
    print(f'  archive sha256  {sha256(cipher)}')
    print(f'  manifest sha256 {sha256(manifest.encode())}')
    if recipients:
        print(f'  recipients      {len(recipients)} keys, fingerprint {fingerprint(recipients)}')


def _seal(name, folder=None, force=False):
    recipients, state = recipients_of(), load_state(name)
    folder, current = resolve_dir(name, folder, state), read_archive(name)
    if not folder.is_dir() or folder.is_symlink():
        raise Refused(f'{folder}: not a directory')
    if current is not None and not force and state.get('archive') != sha256(current):
        raise Refused(f'the pushed {name} archive is not the one this computer last opened or sealed: run sync, '
                      f'or pass --force (FORCE=1) to replace it')
    data, manifest = pack(folder)
    cipher = encrypt(data, recipients)
    publish({name: cipher}, f'private: seal {name}')
    save_state(name, sha256(cipher), folder, manifest)
    report('sealed and pushed', name, folder, cipher, manifest, recipients)


def _open(name, folder=None, force=False, identity=None):
    if not hasattr(tarfile, 'data_filter'):
        raise Refused('this Python lacks safe tar extraction: use Python 3.12+ (or 3.10.12+, 3.11.4+)')
    state, cipher = load_state(name), read_archive(name)
    folder = resolve_dir(name, folder, state)
    if inside_repo(folder):
        raise Refused(f'{folder} is inside this repository: open outside it')
    if cipher is None:
        raise Refused(f'no {name} archive on {REMOTE}/{BRANCH}')
    if os.path.lexists(folder):
        if not folder.is_dir() or folder.is_symlink():
            raise Refused(f'{folder} exists and is not a directory')
        local = manifest_of(folder)
        if not force and (local != state.get('manifest') or str(folder) != state.get('dir')):
            raise Refused(f'{folder} has changes this computer has not sealed '
                          f'({describe(changed_files(state.get("manifest"), local)) or "not opened here before"}): '
                          f'run sync, or pass --force (FORCE=1) to set them aside')
    data = decrypt(name, cipher, identity)
    manifest = verify_tar(data)
    folder.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=folder.parent, prefix=f'.{folder.name}.'))
    aside = left = None
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
            tar.extractall(staging, filter='data')
        if manifest_of(staging / 'data') != manifest:
            raise Refused('extracted files differ from the manifest')
        os.chmod(staging / 'data', 0o700)
        if os.path.lexists(folder):
            left = carry_unselected(folder, staging / 'data', selection(folder))
            aside = folder.with_name(f'{folder.name}.replaced-{time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())}')
            os.rename(folder, aside)
        os.rename(staging / 'data', folder)
    finally:
        shutil.rmtree(staging)
    if aside and (force or left):
        print(f'the previous {folder.name} is kept at {aside}' + (f' (holds {describe(left)})' if left else ''))
    elif aside:
        shutil.rmtree(aside)  # it matched the archive this computer last sealed or opened, still in history
    save_state(name, sha256(cipher), folder, manifest)
    report('opened', name, folder, cipher, manifest)


def situation(name, folder=None):
    """(folder, state, pulled, edited): whether the archive and DIR changed since this computer last synced."""
    state, cipher = load_state(name), read_archive(name)
    folder = resolve_dir(name, folder, state)
    pulled = cipher is not None and state.get('archive') != sha256(cipher)
    edited = folder.is_dir() and (manifest_of(folder) != state.get('manifest') or str(folder) != state.get('dir'))
    return folder, state, pulled, edited


def sync(name, folder=None, identity=None):
    fetch()
    folder, state, pulled, edited = situation(name, folder)
    cipher = read_archive(name)
    if cipher is None and not folder.is_dir():
        raise Refused(f'neither a {name} archive nor {folder} exists')
    if not folder.exists() or (pulled and not edited):
        return _open(name, folder, identity=identity)
    if cipher is None or (edited and not pulled):
        return _seal(name, folder)
    if not pulled and not edited:
        print(f'{name}: up to date ({folder})')
        return
    manifest = verify_tar(decrypt(name, cipher, identity))  # first sync here, or both changed
    local = manifest_of(folder)
    if manifest == local:
        save_state(name, sha256(cipher), folder, manifest)
        print(f'{name}: up to date ({folder} matches the archive)')
        return
    raise Refused(f'{name}: the archive and {folder} both changed ({describe(changed_files(manifest, local))}). '
                  f'Open the archive elsewhere (open {name} <new dir>), merge it into {folder}, then seal {name} '
                  f'--force')


def status():
    fetch()
    names = set(archives()) | {p.stem for p in state_file('x').parent.glob('*.json')}
    if not names:
        print(f'no archives on {REMOTE}/{BRANCH}')
    for name in sorted(names):
        folder, state, pulled, edited = situation(name)
        cipher = read_archive(name)
        if cipher is None:
            word = f'no archive on {REMOTE}/{BRANCH} any more'
        elif not state:
            word = 'not opened on this computer: run sync'
        else:
            word = {(False, False): 'up to date', (True, False): 'newer archive pushed elsewhere: run sync',
                    (False, True): 'local changes: run sync to seal',
                    (True, True): 'archive and local copy both changed: run sync for details'}[pulled, edited]
        print(f'{name}: {word} ({len(cipher or b"")} bytes; {folder})')
    if head():
        objects = git('rev-list', '--objects', DATA).stdout.decode().split('\n')
        sizes = git('cat-file', '--batch-check=%(objectsize)', data=''.join(o.split(' ')[0] + '\n' for o in objects
                                                                           if o).encode()).stdout.split()
        commits = git('rev-list', '--count', DATA).stdout.decode().strip()
        print(f'{BRANCH}: {commits} commits, {sum(map(int, sizes)) // 1024} KiB across its history '
              f'(squash drops old versions)')


def verify(name, identity=None):
    fetch()
    cipher, recipients = read_archive(name), recipients_of()
    if cipher is None:
        raise Refused(f'no {name} archive on {REMOTE}/{BRANCH}')
    check_header(name, cipher, recipients)
    report('verified', name, f'{REMOTE}/{BRANCH}', cipher, verify_tar(decrypt(name, cipher, identity)),
           recipients)


def rekey(identity=None):
    fetch()
    recipients, changes, before = recipients_of(), {}, {}
    for name, blob in sorted(archives().items()):
        cipher = git('cat-file', 'blob', blob).stdout
        try:
            check_header(name, cipher, recipients)
            print(f'{name}: already sealed to the current recipients')
            continue
        except Refused:
            pass
        data = decrypt(name, cipher, identity)
        verify_tar(data)
        changes[name], before[name] = encrypt(data, recipients), sha256(cipher)
    if changes:
        publish(changes, f'private: rekey {", ".join(sorted(changes))} to {fingerprint(recipients)}')
        for name, cipher in changes.items():
            state = load_state(name)
            if state.get('archive') == before[name]:
                save_state(name, sha256(cipher), state['dir'], state['manifest'])
            print(f'{name}: resealed to {len(recipients)} keys and pushed')
    print(f'recipients fingerprint {fingerprint(recipients)}')


def squash():
    fetch()
    if not head():
        raise Refused(f'no {BRANCH} branch on {REMOTE}')
    publish({}, f'private: squash to {", ".join(sorted(archives()))}', squash=True)
    print(f'{BRANCH} is now one commit. Old versions are gone from the branch, but GitHub may keep unreachable '
          f'objects for a while, and existing clones and forks keep them.')


def check():
    recipients = recipients_of()
    tracked = git('ls-files', '-z', '--', '.').stdout.decode().split('\0')[:-1]
    for rel in tracked:
        if not TRACKED.fullmatch(rel):
            raise Refused(f'private/{rel}: only the code, README.md and recipients belong here; archives go to '
                          f'{BRANCH}')
    found = archives()
    for name, blob in found.items():
        if not NAME.fullmatch(name):
            raise Refused(f'{BRANCH}: {name}: only <name>{SUFFIX} files belong there')
        check_header(name, git('cat-file', 'blob', blob).stdout, recipients)
    print(f'private/ OK; {len(found)} fetched archives sealed to recipients (fingerprint {fingerprint(recipients)})')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)
    for cmd in ('sync', 'seal', 'open', 'verify', 'rekey', 'status', 'squash', 'check'):
        p = sub.add_parser(cmd)
        if cmd in ('sync', 'seal', 'open', 'verify'):
            p.add_argument('name', type=lambda s: s if NAME.fullmatch(s) else parser.error(f'bad name {s!r}'))
        if cmd in ('sync', 'seal', 'open'):
            p.add_argument('dir', nargs='?')
        if cmd in ('seal', 'open'):
            p.add_argument('--force', action='store_true')
        if cmd in ('sync', 'open', 'verify', 'rekey'):
            p.add_argument('-i', '--identity', type=Path, help='age identity file instead of a plugged-in YubiKey')
    a = parser.parse_args(argv)
    try:
        if a.cmd == 'sync':
            sync(a.name, a.dir, a.identity)
        elif a.cmd == 'seal':
            fetch()
            _seal(a.name, a.dir, a.force)
        elif a.cmd == 'open':
            fetch()
            _open(a.name, a.dir, a.force, a.identity)
        elif a.cmd == 'verify':
            verify(a.name, a.identity)
        elif a.cmd == 'rekey':
            rekey(a.identity)
        else:
            {'status': status, 'squash': squash, 'check': check}[a.cmd]()
    except Refused as error:
        print(f'private.py: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
