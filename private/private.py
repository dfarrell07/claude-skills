#!/usr/bin/env python3
"""Private skill data, kept in this public repository only as YubiKey ciphertext (see README.md).

Archives live on the orphan branch private-data of the origin remote, one <name>.tar.gz.age each, so code
history and plugin installs never carry them. DIR defaults to the directory this computer syncs NAME with,
else ${XDG_DATA_HOME:-~/.local/share}/NAME. Every command except check fetches first; every command that changes
the branch pushes at once and leaves nothing unpushed.

  sync NAME [DIR]    open a newer archive, seal local changes, or stop on a conflict: the everyday command
  status             each archive: up to date, newer archive pushed elsewhere, local changes, or both
  seal NAME [DIR]    encrypt DIR to every key in recipients (--force: replace an archive this computer has not
                     seen, or switch the directory this computer syncs NAME with)
  open NAME [DIR]    decrypt into DIR (--force: replace local changes, which are kept aside, never deleted)
  verify NAME        decrypt in memory and check every file against the manifest; writes nothing
  rekey              re-encrypt every archive not sealed to exactly the keys in recipients
  squash             replace the branch's history with one commit of its current archives
  check              offline: private/ holds only the tool and the key list; fetched archives match the list

When DIR is a git work tree, its own .gitignore decides what is sealed, and ignored files stay where they are.
Under .git only history travels (objects, refs, logs, index, HEAD...): config, hooks and everything else stay on
each computer, and an archive carrying anything more is refused, so it cannot plant code that git would run.
The pattern is laptop-setup's chrome-bookmarks backups (recipients file, header check, identity stubs read from
the key) with Health's fingerprint and per-computer stamp, so nothing is silently overwritten.
"""
import argparse
import base64
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
REMOTE, BRANCH, MAIN = 'origin', 'private-data', 'main'
DATA = f'refs/remotes/{REMOTE}/{BRANCH}'
BECH32 = 'qpzry9x8gf2tvdw0s3jn54khce6mua7l'
MAGIC = b'age-encryption.org/v1\n'
MANIFEST = 'MANIFEST.sha256'
SUFFIX = '.tar.gz.age'
MAX_BYTES = 50 * 1024 * 1024  # GitHub refuses files over 100 MB; every version stays in the branch's history
TRACKED = re.compile(r'(README\.md|recipients|private\.py|test_private\.py)')
NAME = re.compile(r'[a-z0-9][a-z0-9-]*')
# Under .git, only history travels; config, hooks, commondir, alternates and the rest could make git run code or
# read elsewhere, so each computer keeps its own. Compared case-insensitively, as macOS's file system does.
GIT_FILES = {'head', 'orig_head', 'fetch_head', 'commit_editmsg', 'description', 'index', 'packed-refs', 'info',
             'info/exclude'}
GIT_TREES = ('refs', 'logs', 'objects')
GIT_DENIED = {'objects/info/alternates', 'objects/info/http-alternates'}
INVISIBLE = re.compile('[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]')
VOLATILE = {f'data/.git/{f}' for f in ('index', 'FETCH_HEAD', 'ORIG_HEAD')}  # sealed, but git rewrites them on reads
MINIMAL_CONFIG = '[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n'
SAFE_GIT = ('-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', '-c', 'core.excludesFile=/dev/null')


class Refused(Exception):
    pass


def git(*args, data=None, ok=(0,), cwd=None, env=None):
    result = subprocess.run(['git', '-C', str(cwd or HERE), *args], input=data, capture_output=True, env=env)
    if result.returncode not in ok:
        command = next(a for i, a in enumerate(args) if a[0] != '-' and (i == 0 or args[i - 1] != '-c'))
        raise Refused(f'git {command}: {result.stderr.decode(errors="replace").strip()[:300]}')
    return result


def sha256(data):
    return hashlib.sha256(data).hexdigest()


# Keys

def parse_recipients(text, where):
    found = [l.strip() for l in text.splitlines()]
    found = [l for l in found if l and not l.startswith('#')]
    for r in found:
        if not re.fullmatch(r'age1(yubikey1|pq1)?[' + BECH32 + r']{20,2000}', r):
            raise Refused(f'{where}: not an age recipient line: {r[:16]}...')
    if len(set(found)) != len(found):
        raise Refused(f'{where}: a recipient is listed twice')
    if len(found) < 2:
        raise Refused(f'{where}: list at least two keys, so losing one does not lose the data')
    if len({r.startswith('age1pq1') for r in found}) == 2:
        raise Refused(f'{where}: age never seals to post-quantum keys (age1pq1...) and others, such as YubiKeys, at '
                      f'once: make a plain key with age-keygen -pq=false, or list only post-quantum keys')
    return found


def recipients_of():
    return parse_recipients((HERE / 'recipients').read_text(encoding='utf-8'), 'private/recipients')


def pushed_recipients(recipients):
    """Refuse unless recipients matches origin/main's: a computer that has not pulled must not seal to a dropped key."""
    shown = git('show', f'refs/remotes/{REMOTE}/{MAIN}:private/recipients', ok=(0, 128))
    if shown.returncode == 0 and sorted(parse_recipients(shown.stdout.decode(), f'{REMOTE}/{MAIN}')) != sorted(
            recipients):
        raise Refused(f'private/recipients differs from {REMOTE}/{MAIN}\'s: pull {MAIN}, or commit and push your '
                      f'change to it first')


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
    """Refuse unless cipher is age ciphertext with one stanza per listed recipient (YubiKeys by tag).

    This catches mistakes (a stale or edited key list), not forgeries: anyone can encrypt to public keys, and a
    crafted header could hide stanzas behind *-grease names. Nothing relies on it for authenticity.
    """
    head = cipher[:64 * 1024]
    if not head.startswith(MAGIC) or b'\n---' not in head:
        raise Refused(f'{name}: not age ciphertext')
    stanzas = [l[3:].split() for l in head[:head.index(b'\n---')].decode('ascii', 'replace').splitlines()
               if l.startswith('-> ')]
    stanzas = [s for s in stanzas if s and not s[0].endswith('-grease')]
    if len(stanzas) != len(recipients):
        raise Refused(f'{name}: sealed to {len(stanzas)} keys, recipients lists {len(recipients)} (pull {MAIN}, '
                      f'or rekey)')
    want = sorted(t for t in map(recipient_tag, recipients) if t)
    have = sorted(s[1] for s in stanzas if s[0] == 'piv-p256' and len(s) > 1)
    if want != have:
        raise Refused(f'{name}: not sealed to the YubiKeys in recipients (pull {MAIN}, or rekey)')


# The data branch: fetched into a remote-tracking ref, written with plumbing, pushed at once

SEEN = {}  # the branch's commit as this run read it


def head():
    """The fetched branch's commit, read once: a 'git fetch' in this clone while a key is touched or a directory
    packed moves DATA, and publishing on top of that would replace an archive nobody here has looked at."""
    if 'head' not in SEEN:
        SEEN['head'] = git('rev-parse', '--verify', '--quiet', f'{DATA}^{{commit}}',
                           ok=(0, 1)).stdout.decode().strip() or None
    return SEEN['head']


def fetch():
    SEEN.clear()
    if git('ls-remote', '--exit-code', REMOTE, f'refs/heads/{BRANCH}', ok=(0, 2)).returncode == 2:
        git('update-ref', '-d', DATA)
    else:
        git('fetch', '--quiet', '--no-tags', REMOTE, f'+refs/heads/{BRANCH}:{DATA}')
    # The commit to build on is read before main is fetched, so it is never newer than the key list that is checked:
    # a rekey it holds comes with that rekey's list, and one pushed or fetched later makes the push fail
    head()
    git('fetch', '--quiet', '--no-tags', REMOTE, f'+refs/heads/{MAIN}:refs/remotes/{REMOTE}/{MAIN}')


def in_history(blob):
    """Whether a blob is still reachable on the fetched branch (squash drops old versions)."""
    return bool(blob and head()) and blob in git('rev-list', '--objects', head()).stdout.decode().split()


def tree_entries():
    """{path: 'mode type id'} of the fetched branch's top level."""
    if not head():
        return {}
    out = git('ls-tree', '--full-tree', '-z', head()).stdout.decode().split('\0')[:-1]
    return {path: meta for meta, path in (entry.split('\t', 1) for entry in out)}


def archives():
    """{name: blob id} of the archives on the fetched branch."""
    return {p[:-len(SUFFIX)]: m.split()[2] for p, m in tree_entries().items()
            if p.endswith(SUFFIX) and m.split()[1] == 'blob'}


def read_archive(name):
    return git('cat-file', 'blob', archives()[name]).stdout


def store(cipher):
    """Write ciphertext to the clone's object store; its blob id identifies the archive from here on."""
    return git('hash-object', '-w', '--stdin', data=cipher).stdout.decode().strip()


def publish(changes, message, squash=False, again='the same command'):
    """Commit {name: blob id} onto the branch (or, squashing, its current tree alone) and push it.

    again: what to run after a push that failed."""
    base, entries = head(), tree_entries()
    entries.update({f'{name}{SUFFIX}': f'100644 blob {blob}' for name, blob in changes.items()})
    tree = git('mktree', '-z', data=b''.join(f'{m}\t{p}\0'.encode() for p, m in sorted(entries.items())))
    who = git('var', 'GIT_COMMITTER_IDENT').stdout.decode().rsplit(' ', 2)[0]
    message += f'\n\nSigned-off-by: {who}\n'
    parents = ['-p', base] if base and not squash else []
    commit = git('commit-tree', '--no-gpg-sign', tree.stdout.decode().strip(), *parents,
                 data=message.encode()).stdout.decode().strip()
    lease = [f'--force-with-lease=refs/heads/{BRANCH}:{base or ""}'] if squash else []
    try:
        git('push', '--quiet', *lease, REMOTE, f'{commit}:refs/heads/{BRANCH}')
    except Refused as error:  # the connection can also drop after the remote took it
        now = git('ls-remote', REMOTE, f'refs/heads/{BRANCH}', ok=(0, 128))
        if now.stdout.decode().split()[:1] != [commit]:
            raise Refused(f'{error}\n' + (f'{REMOTE} cannot be reached to see whether it arrived'
                                          if now.returncode else 'nothing changed; another computer may have pushed '
                                          'meanwhile') + f': run {again} again')
    git('update-ref', DATA, commit)
    SEEN['head'] = commit
    return commit


# Per-computer state, in the git directory: never committed or pushed

def state_file(name):
    common = git('rev-parse', '--git-common-dir').stdout.decode().strip()
    return (HERE / common).resolve() / 'private' / f'{name}.json'


def wait_for_others():
    """Let one command at a time change anything through this clone: two opens would move each other's copies about."""
    path = state_file('any').with_name('lock')
    path.parent.mkdir(mode=0o700, exist_ok=True)
    lock = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)  # held until this process ends
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('waiting for another private.py in this clone, which may want a YubiKey touch', file=sys.stderr)
        fcntl.flock(lock, fcntl.LOCK_EX)


def load_state(name):
    """What this computer remembers of NAME, {} for nothing:

    blob, dir, manifest  the archive it last sealed or opened, the directory it syncs and the files both held then
    pushing              the same three for a seal that has not been recorded as pushed
    looked               the archive last opened elsewhere to look at or merge, until the next seal or sync
    opening              {work directory: directory opened} for each unfinished open (see open_archive)
    """
    path = state_file(name)
    try:
        state = dict(json.loads(path.read_text())) if path.is_file() else {}
    except (TypeError, ValueError):
        raise Refused(f'{path}, which holds what this computer remembers of {name}, is damaged: delete it, then sync '
                      f'{name} again (with DIR if its data is not in the default directory)')
    if in_history(state.get('pushing', {}).get('blob')):  # its push arrived, but it was stopped before it said so
        state.update(state.pop('pushing'))
        state.pop('looked', None)
    return state


def update_state(name, **changes):
    """Replace these values in what is remembered of NAME; None or {} forgets one."""
    path = state_file(name)
    state = {k: v for k, v in {**load_state(name), **changes}.items() if v not in (None, {})}
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(fd, 'w') as stream:
        json.dump(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def synced_with(name, folder, manifest):
    """Remember that folder, holding manifest, matches the archive on the branch."""
    update_state(name, blob=archives()[name], dir=str(folder), manifest=manifest, pushing=None, looked=None)


def leftovers(name):
    """(work directory, directory opened) of each unfinished open of NAME whose work directory is still there."""
    return [(Path(w), opened) for w, opened in load_state(name).get('opening', {}).items() if os.path.lexists(w)]


def refuse_moved_aside(name, folder):
    """Refuse to seal what appeared in folder after an open set it aside and was killed: it is not the whole."""
    for work, opened in leftovers(name):
        if opened == str(folder) and (work / 'previous').exists() and (work / 'data').exists():
            raise Refused(f'an interrupted open moved {folder} to {work / "previous"} and stopped before the new copy '
                          f'was in place, so {folder} may hold only what was written since: move back what you need, '
                          f'delete {work} and repeat this command')


def resolve_dir(name, folder, state):
    if folder:
        return Path(folder).expanduser().absolute()
    if state.get('dir'):
        return Path(state['dir'])
    return Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share') / name


def refuse_committable(folder):
    """Plaintext must never land where a git repository would pick it up: neither folder nor open_archive's
    work directories beside it."""
    try:
        folder.resolve().relative_to(HERE.parent)
        raise Refused(f'{folder} is inside this repository: open outside it')
    except ValueError:
        pass
    folder = folder.parent.resolve() / folder.name  # git takes no path that reaches its work tree through a link
    probe = folder.parent
    while not probe.exists():
        probe = probe.parent
    top = git(*SAFE_GIT, 'rev-parse', '--show-toplevel', cwd=probe, ok=(0, 128)).stdout.decode().strip()
    if not top:
        return
    beside = [(folder.name, ''), (f'{folder.name}.replaced-', '*')]
    tracked = [(name, rest) for name, rest in beside if git(
        *SAFE_GIT, 'check-ignore', '-q', str(folder.with_name(name + rest)), cwd=top, ok=(0, 1)).returncode]
    if tracked:
        inside = Path('/', git('rev-parse', '--show-prefix', cwd=probe).stdout.decode().rstrip('\n'),
                      folder.parent.relative_to(probe))
        lines = [re.sub(r'([\\*?[])', r'\\\1', str(inside / name)) + rest for name, rest in tracked]
        what = 'it' if tracked[0] == beside[0] else 'the copies an open keeps beside it'
        # An ignore line does nothing for files that are already in the index
        listed = git('--literal-pathspecs', *SAFE_GIT, 'ls-files', '--', str(folder), cwd=top).stdout
        command = ['git', '-C', top, 'rm', '-r', '--cached', str(folder)]
        untrack = f'. Git tracks files there already: also run {shlex.join(command)}' if listed else ''
        raise Refused(f'{folder} is inside the git work tree {top}, which would track {what}: add '
                      f'{" and ".join(lines)} to {top}/.gitignore, or open elsewhere{untrack}')


# Plaintext: one walk serves seal, change detection and replacing, so their file sets always agree

def composed(path):
    """A path with its accents composed: git on macOS reports names that way, however the disk stores them."""
    return unicodedata.normalize('NFC', path)


def git_in(folder, *args, **options):
    """Ask git about the files of folder, a git work tree. Case counts even on a Mac, where git init turns that off:
    the disk and the copies on other computers go by it. Naming the repository keeps git from falling back to one
    further up when this .git is empty or broken."""
    return git(*SAFE_GIT, '-c', 'core.ignorecase=false', f'--git-dir={folder / ".git"}', f'--work-tree={folder}',
               *args, cwd=folder, env={**os.environ, 'LC_ALL': 'C'}, **options)


def matching_rules(folder, paths):
    """Those of paths that folder's ignore rules match as they are spelled or, as git on a Mac sees them, composed."""
    # With ./ in front git takes a name that starts with a colon for a name
    asked = ''.join(f'./{path}\0' for path in {*paths, *map(composed, paths)})
    out = git_in(folder, 'check-ignore', '--no-index', '-z', '--stdin', data=os.fsencode(asked), ok=(0, 1)).stdout
    matched = {composed(path[2:]) for path in os.fsdecode(out).split('\0')[:-1]}
    return {path for path in paths if composed(path) in matched}


def selection(folder):
    """Relative paths to seal when folder is a git work tree (its .gitignore decides; .git too), else None."""
    if not (folder / '.git').exists():
        return None
    gitdir = folder / '.git'
    if not gitdir.is_dir():
        raise Refused(f'{folder}/.git is not a directory (a worktree or submodule?): seal the main checkout')
    extensions = ''
    if (gitdir / 'config').is_file():
        extensions = git('config', '--file', str(gitdir / 'config'), '--get-regexp', r'^extensions\.(objectformat|'
                         r'refstorage)$', ok=(0, 1)).stdout.decode().lower()
    # A split index names the sharedindex file it needs; git keeps unused ones too. The last 20 bytes, its checksum,
    # can equal an unused one's name
    index = (gitdir / 'index').read_bytes()[:-20].hex() if (gitdir / 'index').is_file() else ''
    odd = [what for what, found in (
        ('reftable refs', (gitdir / 'reftable').exists() or 'reftable' in extensions),
        ('SHA-256 objects', 'sha256' in extensions),
        ('a split index (undo it with git update-index --no-split-index)',
         any(shared.name.partition('.')[2] in index for shared in gitdir.glob('sharedindex.*'))),
        ('a shallow history', (gitdir / 'shallow').exists()),
        ('borrowed objects (alternates)', (gitdir / 'objects' / 'info' / 'alternates').exists())) if found]
    if odd:
        raise Refused(f'{folder} is a git repository with {" and ".join(odd)}, which would not survive the trip')
    out = git_in(folder, 'ls-files', '-z', '--stage', '--others', '--exclude-standard')
    # git only warns about a directory or .gitignore that it cannot read, and goes on without it
    unread = [line for line in out.stderr.decode(errors='replace').splitlines()
              if 'could not open directory' in line or 'unable to access' in line]
    if unread:
        raise Refused(f'{folder}: git cannot list all of it: {describe(unread, 3)}')
    entries = [re.fullmatch(r'(?:(\d{6}) [0-9a-f]{40} \d\t)?(.*?)/?', entry, re.DOTALL).groups()
               for entry in os.fsdecode(out.stdout).split('\0')[:-1]]
    # git on a Mac also ignores the names that match once composed: seal the same set everywhere
    unwanted = matching_rules(folder, [path for mode, path in entries if not mode and path != composed(path)])
    keep = set()
    for mode, path in entries:
        if path in unwanted:
            continue
        path = composed(path)
        inner = folder / path
        if mode == '160000' and inner.is_dir() and not is_empty(inner) and not (inner / '.git').exists():
            raise Refused(f'git has {inner} down as a submodule and does not list its files, so they would not be '
                          f'sealed: run {shlex.join(["git", "-C", str(folder), "rm", "-f", "--cached", path])}')
        while path and path not in keep:
            keep.add(path)
            path = path.rpartition('/')[0]
    return keep


def plain(part):
    """A path part as a case-insensitive file system that ignores invisible characters (HFS+) may see it."""
    return INVISIBLE.sub('', part).rstrip('. ').lower()


def git_sealable(inner):
    """Whether a path under .git (given without '.git/') is history that may travel."""
    low = '/'.join(plain(p) for p in inner.split('/'))
    if low.endswith('.lock') or low in GIT_DENIED:
        return False
    return low in GIT_FILES or low.split('/')[0] in GIT_TREES


def kept(rel, keep):
    top, _, inner = rel.partition('/')
    if top == '.git':
        return not inner or git_sealable(inner)
    return keep is None or composed(rel) in keep


def looks_like_repository(names):
    """Whether a directory's entry names make it a bare git repository, which git would run code from."""
    names = {plain(n) for n in names}
    return {'head', 'objects', 'refs'} <= names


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
    if rel and rel != '.git' and not rel.startswith('.git/') and (folder / '.git').exists():
        raise Refused(f'{folder} is a nested git repository: it would not be sealed; move it out')
    if folder.is_dir() and rel != '.git' and looks_like_repository(c.name for c in folder.iterdir()):
        raise Refused(f'{folder} is laid out as a bare git repository: move it out')
    yield folder, arc
    if folder.is_dir():
        for child in sorted(folder.iterdir()):
            sub = f'{rel}/{child.name}' if rel else child.name
            if kept(sub, keep):
                yield from walk(child, keep, f'{arc}/{child.name}', sub)


def manifest_line(body, arc):
    return f'{sha256(body)}  {arc}\n'


def manifest_of(folder, everything=False):
    keep = None if everything else selection(folder)
    return ''.join(manifest_line(p.read_bytes(), arc) for p, arc in walk(folder, keep) if p.is_file())


def digests(manifest):
    """{archive path: SHA-256} of a manifest's lines."""
    return {arc: digest for digest, _, arc in (line.partition('  ') for line in manifest.split('\n')[:-1])}


def content(manifest):
    """A manifest's digests without the files git rewrites on reads, for deciding whether anything really changed."""
    return {arc: digest for arc, digest in digests(manifest or '').items() if arc not in VOLATILE}


def is_empty(folder):
    return folder.is_dir() and not folder.is_symlink() and not any(folder.iterdir())


def flush(folder):
    """Wait until folder and everything in it is on disk."""
    for path in (*folder.rglob('*'), folder):
        fd = os.open(path, os.O_RDONLY)
        os.fsync(fd)
        if path == folder and hasattr(fcntl, 'F_FULLFSYNC'):  # a Mac's fsync leaves it all in the drive's own cache
            with contextlib.suppress(OSError):  # which not every disk can be told to write out
                fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
        os.close(fd)


def pack(folder):
    """gzip'd tar of folder as data/..., owners dropped, plus MANIFEST.sha256 of every file; (bytes, manifest)."""
    buf, lines, sizes = io.BytesIO(), [], []
    keep, spelled = selection(folder), {}
    with tarfile.open(fileobj=buf, mode='w:gz', format=tarfile.PAX_FORMAT) as tar:
        for path, arc in walk(folder, keep):
            twin = spelled.setdefault(composed(arc), path)
            if keep is not None and twin != path and not arc.startswith('data/.git/'):
                raise Refused(f'{path.parent}: {twin.name!a} and {path.name!a} are two spellings of one name, so an '
                              f'ignored file could be sealed with a wanted one: rename one, or move it out')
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
            rel = m.name[len('data/'):] if m.name.startswith('data/') else ''
            parts = rel.split('/')
            if rel and (any(p in ('', '.', '..') for p in parts) or not kept(rel, None)
                        or any(plain(p) == '.git' for p in parts[1 if parts[0] == '.git' else 0:])):
                raise Refused(f'archive carries {rel}, which is never sealed: refusing it')
            if m.name == MANIFEST and m.isreg():
                manifest = tar.extractfile(m).read().decode('utf-8')
            elif m.isreg():
                found[m.name] = sha256(tar.extractfile(m).read())
    if manifest is None or not any(m.name == 'data' and m.isdir() for m in members):
        raise Refused('archive lacks its data directory or manifest')
    children = {}
    for m in members:
        parent, _, child = m.name.rpartition('/')
        children.setdefault(parent, []).append(child)
    for parent, names in children.items():
        if parent != 'data/.git' and looks_like_repository(names):
            raise Refused(f'archive carries {parent[len("data/"):] or "a top level"} laid out as a bare git '
                          f'repository: refusing it')
    if found != digests(manifest):
        raise Refused('archive files differ from its manifest')
    return manifest


def now_ignored(folder, before, after):
    """The files in manifest before, not in after, that the rules in folder, the new copy, ignore: nobody deleted
    those, they only stopped travelling."""
    keep = selection(folder)
    if keep is None:
        return set()
    gone = {arc[len('data/'):] for arc in digests(before or '').keys() - digests(after)}
    gone = {path for path in gone if not path.startswith('.git/') and composed(path) not in keep}
    return matching_rules(folder, gone)


def carry_unselected(old, new, keep, ignored, rel=''):
    """Move what old holds outside the selection (files ignored there or in new, local git config and hooks) into new.

    Returns the paths left behind in old (a clash, or an error); the caller then keeps old.
    """
    left = []
    for child in sorted((old / rel).iterdir()):
        sub = f'{rel}/{child.name}' if rel else child.name
        if sub in ignored or not kept(sub, keep):
            if sub.startswith('.git/') and sub.endswith('.lock'):
                continue
            if sub.startswith('.git/') and not (new / '.git').is_dir():
                left.append(sub)  # the new copy is not a git repository any more
                continue
            try:
                if os.path.lexists(new / sub):
                    raise FileExistsError(sub)
                (new / sub).parent.mkdir(parents=True, exist_ok=True)
                os.rename(child, new / sub)
            except OSError:
                left.append(sub)
        elif child.is_dir() and not child.is_symlink():
            left += carry_unselected(old, new, keep, ignored, sub)
    return left


# age

def encrypt(data, recipients):
    cmd = ['age', '--encrypt'] + [a for r in recipients for a in ('-r', r)]
    result = subprocess.run(cmd, input=data, capture_output=True)
    if result.returncode:
        raise Refused(f'age: {result.stderr.decode(errors="replace").strip()[:300]}')
    check_header('new archive', result.stdout, recipients)
    return result.stdout


RECIPIENT = re.compile(r'^(?:#\s*Recipient:\s*)?(age1[0-9a-z]+)\s*$', re.MULTILINE)


def own_recipients(identity=None):
    """The recipients of the keys this person holds: the identity file's (a YubiKey stub names its own), or
    the plugged-in YubiKeys'. Refused when none can be found."""
    if identity is not None:
        try:
            text = Path(identity).read_text(errors='replace')
        except OSError as error:
            raise Refused(f'{identity}: {error.strerror or error}')
        stub = 'AGE-PLUGIN-YUBIKEY-' in text
        found = set(RECIPIENT.findall(text)) if stub else set()
        if found:
            return found
        cmd = ['age-plugin-yubikey', '--list'] if stub else ['age-keygen', '-y', str(identity)]
    else:
        cmd = ['age-plugin-yubikey', '--list']
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Refused(f'{cmd[0]}: {error}')
    found = set(RECIPIENT.findall(result.stdout)) if result.returncode == 0 else set()
    if not found:
        detail = result.stderr.strip()[:200]
        where = (f'could not read the public key of {identity}' if cmd[0] == 'age-keygen' else
                 'no YubiKey found: plug in your YubiKey (Linux: pcscd running)'
                 + ('' if identity else ' or pass IDENTITY=<file>'))
        raise Refused(f'{where}, so private/recipients cannot be checked' + (f' ({detail})' if detail else ''))
    return found


def holds_a_recipient(recipients, identity=None):
    """Refuse to seal to a list that leaves out every key this person holds: they could not open their own
    archive, and the listed keys' owners could (a fork that kept someone else's recipients)."""
    if not own_recipients(identity) & set(recipients):
        raise Refused('none of your keys is in private/recipients, so you could not open this archive and the '
                      'listed keys\' owners could. In a fork, replace recipients with only your own keys '
                      '(private/README.md, Keys); otherwise plug in a listed YubiKey')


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
                raise Refused('no YubiKey age identity found: plug one in (Linux: pcscd running), or pass '
                              'IDENTITY=<file>')
            fd = os.open(identity, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as stream:
                stream.write(stub.stdout)
            print(f'{name}: touch your YubiKey when it blinks (enter its PIN first if asked)', file=sys.stderr)
        result = subprocess.run(['age', '--decrypt', '-i', str(identity), str(source)], capture_output=True)
    if result.returncode:
        raise Refused(f'cannot decrypt {name}: {result.stderr.decode(errors="replace").strip()[:300]}')
    return result.stdout


# Commands: main has fetched before each one but check

def changed_files(old, new):
    return sorted({arc[len('data/'):] for arc, _ in content(old).items() ^ content(new).items()})


def describe(names, limit=8):
    return ', '.join(names[:limit]) + (f' and {len(names) - limit} more' if len(names) > limit else '')


def report(verb, name, folder, cipher, manifest, recipients=None):
    print(f'{verb} {name} ({folder}): {manifest.count(chr(10))} files, all checksums match')
    print(f'  archive sha256  {sha256(cipher)}')
    print(f'  manifest sha256 {sha256(manifest.encode())}')
    if recipients:
        print(f'  recipients      {len(recipients)} keys, fingerprint {fingerprint(recipients)}')


def seal(name, folder=None, force=False, identity=None):
    recipients, state = recipients_of(), load_state(name)
    pushed_recipients(recipients)
    holds_a_recipient(recipients, identity)
    folder, current = resolve_dir(name, folder, state), archives().get(name)
    refuse_moved_aside(name, folder)
    if not folder.is_dir() or folder.is_symlink() or is_empty(folder):
        raise Refused(f'{folder}: not a directory with data in it')
    switching = bool(state.get('dir')) and str(folder) != state['dir']
    if switching and not force:
        raise Refused(f'this computer syncs {name} with {state["dir"]}: pass --force (FORCE=1) to seal {folder} '
                      f'instead and sync with it from now on')
    unseen = current is not None and state.get('blob') != current
    if unseen and switching:
        raise Refused(f'the pushed {name} archive is newer than this computer\'s: sync {state["dir"]} first, '
                      f'then switch')
    if unseen and not force:
        raise Refused(f'the pushed {name} archive is not the one this computer last opened or sealed: run sync, '
                      f'or pass --force (FORCE=1) to replace it')
    if unseen and state.get('looked', current) != current:
        update_state(name, looked=None)
        raise Refused(f'the pushed {name} archive changed since you opened it: open it elsewhere again and merge '
                      f'that too, or repeat this command to replace it anyway')
    if current is not None and not force:
        check_header(name, read_archive(name), recipients)
    data, manifest = pack(folder)
    try:
        verify_tar(data)
    except Refused as error:
        raise Refused(f'{folder} cannot be sealed, as no computer could open it: {error}. Rename or move it out')
    cipher = encrypt(data, recipients)
    blob = store(cipher)
    update_state(name, pushing={'blob': blob, 'dir': str(folder), 'manifest': manifest})
    publish({name: blob}, f'private: seal {name}', again='sync')
    synced_with(name, folder, manifest)
    report('sealed and pushed', name, folder, cipher, manifest, recipients)


def open_archive(name, folder=None, force=False, identity=None, adopt=False):
    if not hasattr(tarfile, 'data_filter'):
        raise Refused('this Python lacks safe tar extraction: use Python 3.12+ (or 3.10.12+, 3.11.4+)')
    state, blob = load_state(name), archives().get(name)
    folder = resolve_dir(name, folder, state)
    # Opening anywhere but the synced directory is only a look; with none yet, only sync or the default adopt one
    synced = state['dir'] == str(folder) if state.get('dir') else adopt or folder == resolve_dir(name, None, {})
    refuse_committable(folder)
    if blob is None:
        raise Refused(f'no {name} archive on {REMOTE}/{BRANCH}')
    local = None
    if os.path.lexists(folder) and not is_empty(folder):
        if not folder.is_dir() or folder.is_symlink():
            raise Refused(f'{folder} exists and is not a directory')
        local = manifest_of(folder)
        if not force and (not synced or content(local) != content(state.get('manifest'))):
            changes = changed_files(state.get('manifest'), local) if synced else []
            raise Refused(f'{folder} has data this computer has not sealed '
                          f'({describe(changes) or "it is not where this computer syncs " + name}): run sync, '
                          f'or pass --force (FORCE=1) to set it aside')
    cipher = read_archive(name)
    data = decrypt(name, cipher, identity)
    manifest = verify_tar(data)
    folder.parent.mkdir(parents=True, exist_ok=True)
    # What folder holds moves into the work directory as previous, then the new copy moves out of it: whatever an
    # interrupted open leaves there says how far it got
    now = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    work = folder.with_name(f'{folder.name}.replaced-{now}-{os.getpid()}')  # two opens can start in one second
    new, previous, earlier = work / 'data', work / 'previous', leftovers(name)
    update_state(name, opening={str(w): opened for w, opened in [*earlier, (work, str(folder))]})
    work.mkdir(mode=0o700)
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
            tar.extractall(work, [m for m in tar if m.name != MANIFEST], filter='data')
        selection(new)  # refuses a repository that could not be sealed again
        # All files, not this computer's selection: the one that sealed may have read an accented ignore rule otherwise
        if manifest_of(new, everything=True) != manifest:
            raise Refused('extracted files differ from the manifest')
        os.chmod(new, 0o700)
        ignored = now_ignored(new, local, manifest)
        flush(new)  # else a power cut in the next seconds can leave empty files, with the old ones gone
        if os.path.lexists(folder):
            os.rename(folder, previous)
        try:
            os.rename(new, folder)
        except OSError:
            if os.path.lexists(previous):
                os.rename(previous, folder)
            raise
    finally:
        if not os.path.lexists(previous):
            shutil.rmtree(work)
    for old, opened in earlier:
        if opened == str(folder) and (old / 'previous').exists():
            shutil.rmtree(old / 'data', ignore_errors=True)  # folder is whole again without it
    if synced:
        synced_with(name, folder, manifest)
    if os.path.lexists(previous):
        reasons = []
        if force and local is not None:
            reasons.append('replaced with --force')
        try:
            changed = content(manifest_of(previous)) != content(local) if local is not None else not is_empty(previous)
        except Refused:
            changed = True
        if changed:
            reasons.append('it changed while decrypting')
        if local is not None and not in_history(state.get('blob')):
            reasons.append(f'the version it held is no longer on {BRANCH}')
        if ignored:
            print(f'{name} now ignores {describe(sorted(ignored))}: kept here, but no longer sealed')
        left = carry_unselected(previous, folder, selection(previous), ignored)
        if left:
            reasons.append(f'could not move {describe(left)} into the new copy')
        if reasons:
            print(f'the previous {folder.name} is kept at {previous} ({"; ".join(reasons)})')
        else:
            shutil.rmtree(work)  # it matched the archive this computer last sealed or opened, still in history
    if (folder / '.git').is_dir() and not (folder / '.git' / 'config').exists():
        (folder / '.git' / 'config').write_text(MINIMAL_CONFIG)
    update_state(name, opening={str(w): opened for w, opened in leftovers(name) if w != work})
    report('opened', name, folder, cipher, manifest)
    if not synced:
        update_state(name, looked=blob)
        print(f'  this computer still syncs {name} with {state.get("dir") or resolve_dir(name, None, {})}')


def assess(name, folder=None):
    """(folder, state, blob, local, pulled, edited) for NAME on this computer."""
    state, blob = load_state(name), archives().get(name)
    folder = resolve_dir(name, folder, state)
    for work, opened in leftovers(name):
        previous = work / 'previous'
        print(f'{name}: an open was interrupted (unless it is still running) and left '
              + (f'the previous {opened} at {previous}: it may hold edits that were never sealed, besides ignored '
                 f'files, .git/config and hooks. Compare it with {opened}, keep what you need, then delete {work}'
                 if previous.exists() else f'an unfinished copy at {work}: delete it'))
    present = folder.is_dir() and not is_empty(folder)
    local = manifest_of(folder) if present else None
    pulled = blob is not None and state.get('blob') != blob
    edited = present and content(local) != content(state.get('manifest'))
    return folder, state, blob, local, pulled, edited


def sync(name, folder=None, identity=None):
    folder, state, blob, local, pulled, edited = assess(name, folder)
    if state.get('dir') and str(folder) != state['dir']:
        raise Refused(f'this computer syncs {name} with {state["dir"]}: sync without DIR, or switch with '
                      f'seal {name} {folder} --force')
    if blob is None and local is None:
        raise Refused(f'neither a {name} archive nor data in {folder} exists')
    if blob is None and state.get('blob'):
        raise Refused(f'the {name} archive is gone from {REMOTE}/{BRANCH}, and {folder} may be older than it was. If '
                      f'it was removed on purpose, delete {state_file(name)} to forget {name} here. If not, run make '
                      f'private-seal NAME={name} on the computer with the newest copy')
    if local is None:
        return open_archive(name, folder, identity=identity, adopt=True)
    if blob is None or (edited and not pulled):
        return seal(name, folder, identity=identity)
    if not pulled and not edited:
        print(f'{name}: up to date ({folder})')
        return
    if pulled and not edited and state.get('blob'):
        return open_archive(name, folder, identity=identity, adopt=True)
    manifest = verify_tar(decrypt(name, read_archive(name), identity))  # first sync here, or both changed
    if content(manifest) == content(local):
        synced_with(name, folder, manifest)
        print(f'{name}: up to date ({folder} matches the archive)')
        return
    if state.get('blob') and content(manifest) == content(state['manifest']):  # resealed (rekey), same content
        synced_with(name, folder, state['manifest'])
        return seal(name, folder, identity=identity)
    raise Refused(f'{name}: the archive and {folder} both changed ({describe(changed_files(manifest, local))}). '
                  f'Open the archive elsewhere (make private-open NAME={name} DIR=<new dir>), merge it into '
                  f'{folder}, then make private-seal NAME={name} FORCE=1'
                  + ('' if folder == resolve_dir(name, None, {}) else f' DIR={folder}'))


def remembered(name):
    try:
        return load_state(name).get('blob')
    except Refused:
        return True  # status says why


def status():
    known = {p.stem for p in state_file('x').parent.glob('*.json')}
    names = set(archives()) | {name for name in known if remembered(name)}
    if not names:
        print(f'no archives on {REMOTE}/{BRANCH}')
    refused = []
    for name in sorted(names):
        try:
            folder, state, blob, local, pulled, edited = assess(name)
        except (Refused, OSError) as error:  # one directory must not hide what the others need
            refused.append(name)
            print(f'{name}: sync would refuse: {error}')
            continue
        if blob is None:
            word = f'no archive on {REMOTE}/{BRANCH} any more: run sync for what to do'
        elif not state.get('blob'):
            word = 'not opened on this computer: run sync'
        elif local is None:
            word = 'no data on this computer: run sync to open it'
        else:
            word = {(False, False): 'up to date', (True, False): 'newer archive pushed elsewhere: run sync',
                    (False, True): 'local changes: run sync to seal',
                    (True, True): 'archive and local copy both changed: run sync for details'}[pulled, edited]
        print(f'{name}: {word} ({len(read_archive(name)) if blob else 0} bytes; {folder})')
    if head():
        objects = git('rev-list', '--objects', head()).stdout.decode().split('\n')
        sizes = git('cat-file', '--batch-check=%(objectsize)', data=''.join(o.split(' ')[0] + '\n' for o in objects
                                                                           if o).encode()).stdout.split()
        commits = git('rev-list', '--count', head()).stdout.decode().strip()
        print(f'{BRANCH}: {commits} commits, {sum(map(int, sizes)) // 1024} KiB across its history '
              f'(squash drops old versions)')
    if refused:
        raise Refused(f'cannot tell whether {describe(refused)} needs a sync: see above')


def verify(name, identity=None):
    if name not in archives():
        raise Refused(f'no {name} archive on {REMOTE}/{BRANCH}')
    cipher, recipients = read_archive(name), recipients_of()
    check_header(name, cipher, recipients)
    report('verified', name, f'{REMOTE}/{BRANCH}', cipher, verify_tar(decrypt(name, cipher, identity)),
           recipients)


def rekey(identity=None):
    recipients, before, changes = recipients_of(), archives(), {}
    pushed_recipients(recipients)
    for name in sorted(before):
        cipher = read_archive(name)
        try:
            check_header(name, cipher, recipients)
            if all(map(recipient_tag, recipients)):
                print(f'{name}: already sealed to the current recipients')
                continue  # a plain age key leaves no trace in the header, so a swapped one would look the same
        except Refused:
            pass
        data = decrypt(name, cipher, identity)
        verify_tar(data)
        changes[name] = store(encrypt(data, recipients))
    if changes:
        publish(changes, f'private: rekey {", ".join(sorted(changes))} to {fingerprint(recipients)}')
        for name in changes:
            state = load_state(name)
            if state.get('blob') == before[name]:
                synced_with(name, state['dir'], state['manifest'])
            print(f'{name}: resealed to {len(recipients)} keys and pushed')
    print(f'recipients fingerprint {fingerprint(recipients)}')


def squash():
    old = head()
    if not old:
        raise Refused(f'no {BRANCH} branch on {REMOTE}')
    new = publish({}, f'private: squash to {", ".join(sorted(archives()))}', squash=True)
    print(f'{BRANCH} is now one commit, so new clones get no old versions. GitHub keeps unreachable objects '
          f'until it collects them (GitHub Support can purge them), and existing clones and forks keep them.\n'
          f'This clone keeps them for about 30 days. To undo the squash until then:\n'
          f'git -C {shlex.quote(str(HERE))} push --force-with-lease={BRANCH}:{new} {REMOTE} {old}:refs/heads/{BRANCH}')


def check():
    recipients = recipients_of()
    tracked = git('ls-files', '-z', '--', '.').stdout.decode().split('\0')[:-1]
    for rel in tracked:
        if not TRACKED.fullmatch(rel):
            raise Refused(f'private/{rel}: only the code, README.md and recipients belong here; archives go to '
                          f'{BRANCH}')
    for path, meta in tree_entries().items():
        if not (path.endswith(SUFFIX) and NAME.fullmatch(path[:-len(SUFFIX)]) and meta.split()[1] == 'blob'):
            raise Refused(f'{BRANCH}: {path}: only <name>{SUFFIX} files belong there')
    for name in archives():
        check_header(name, read_archive(name), recipients)
    print(f'private/ OK; {len(archives())} fetched archives sealed to recipients '
          f'(fingerprint {fingerprint(recipients)})')


COMMANDS = {'sync': sync, 'seal': seal, 'open': open_archive, 'verify': verify, 'rekey': rekey, 'status': status,
            'squash': squash, 'check': check}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)
    for command in COMMANDS:  # an argument is stored under the name of the function's parameter
        p = sub.add_parser(command)
        if command in ('sync', 'seal', 'open', 'verify'):
            p.add_argument('name', type=lambda s: s if NAME.fullmatch(s) else parser.error(f'bad name {s!r}'))
        if command in ('sync', 'seal', 'open'):
            p.add_argument('folder', nargs='?', metavar='dir')
        if command in ('seal', 'open'):
            p.add_argument('--force', action='store_true')
        if command in ('sync', 'seal', 'open', 'verify', 'rekey'):
            p.add_argument('-i', '--identity', type=Path, help='age identity file instead of a plugged-in YubiKey')
    args = vars(parser.parse_args(argv))
    command = args.pop('cmd')
    try:
        # What git sets for a hook would point every git command here at the hook's repository, and publish the
        # author of its commit. GIT_CONFIG_COUNT is a person's own way to configure git
        inherited = set(git('rev-parse', '--local-env-vars').stdout.decode().split()) - {'GIT_CONFIG_COUNT'}
        for variable in list(os.environ):
            if variable in inherited or variable.startswith(('GIT_AUTHOR_', 'GIT_COMMITTER_')):
                del os.environ[variable]
        if command not in ('verify', 'status', 'check'):
            wait_for_others()
        if command != 'check':
            fetch()
        COMMANDS[command](**args)
    except Refused as error:
        print(f'private.py: {error}', file=sys.stderr)
        return 1
    except OSError as error:  # a full disk, a directory that cannot be read
        print(f'private.py: stopped: {error}. Run status to see where each side stands', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
