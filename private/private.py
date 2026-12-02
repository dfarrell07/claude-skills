#!/usr/bin/env python3
"""Seal a directory into private/<name>.tar.gz.age for the YubiKeys in private/recipients, open it again, check.

  private.py seal NAME SRC [--force]    tar SRC (MANIFEST.sha256 inside), encrypt to every key in recipients
  private.py open NAME DEST [-i FILE]   decrypt with a plugged-in YubiKey (or FILE), verify, create DEST
                                        (outside this repository)
  private.py check                      every tracked private/ file is allowed; every archive is sealed to recipients
  private.py fingerprint                64-bit fingerprint of recipients, to compare with the note kept with the spares

The pattern is laptop-setup's chrome-bookmarks backups (recipients file, header check, identity stubs from the key)
plus Health's fingerprint and its per-computer stamp: seal refuses to replace an archive this computer has not
opened or sealed, so a pull from another computer is never silently overwritten. Plaintext never lives here.
"""
import argparse
import base64
import hashlib
import io
import os
import shutil
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BECH32 = 'qpzry9x8gf2tvdw0s3jn54khce6mua7l'
MAGIC = b'age-encryption.org/v1\n'
MANIFEST = 'MANIFEST.sha256'
TRACKED = re.compile(r'(README\.md|recipients|private\.py|test_private\.py|[a-z0-9][a-z0-9-]*\.tar\.gz\.age)')
NAME = re.compile(r'[a-z0-9][a-z0-9-]*')


class Refused(Exception):
    pass


def recipients_of(path):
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
    digest = hashlib.sha256('\n'.join(sorted(recipients)).encode()).hexdigest()[:16]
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


def check_header(path, recipients):
    """Refuse unless the archive is age ciphertext for exactly the listed recipients (YubiKeys matched by tag)."""
    with open(path, 'rb') as stream:
        head = stream.read(64 * 1024)
    if not head.startswith(MAGIC) or b'\n---' not in head:
        raise Refused(f'{path.name}: not age ciphertext')
    stanzas = [l[3:].split() for l in head[:head.index(b'\n---')].decode('ascii', 'replace').splitlines()
               if l.startswith('-> ')]
    stanzas = [s for s in stanzas if s and not s[0].endswith('-grease')]
    if len(stanzas) != len(recipients):
        raise Refused(f'{path.name}: sealed to {len(stanzas)} keys, recipients lists {len(recipients)}')
    want = sorted(t for t in map(recipient_tag, recipients) if t)
    have = sorted(s[1] for s in stanzas if s[0] == 'piv-p256' and len(s) > 1)
    if want != have:
        raise Refused(f'{path.name}: not sealed to the YubiKeys in recipients')


def inside_repo(path):
    """True when path is in this repository's working tree, where plaintext could be committed."""
    try:
        path.resolve().relative_to(HERE.parent)
        return True
    except ValueError:
        return False


def sha256_of(path):
    with open(path, 'rb') as stream:
        return hashlib.sha256(stream.read()).hexdigest()


def stamp(name):
    """Per-computer record of the archive this computer last sealed or opened (in the git dir: never pushed)."""
    common = subprocess.run(['git', '-C', str(HERE), 'rev-parse', '--git-common-dir'], capture_output=True, text=True,
                            check=True).stdout.strip()
    return (HERE / common).resolve() / f'private-{name}'


def pack(src):
    """gzip'd tar of src as data/..., sorted, owners dropped, with MANIFEST.sha256 of every file."""
    buf, sums = io.BytesIO(), []
    with tarfile.open(fileobj=buf, mode='w:gz', format=tarfile.PAX_FORMAT) as tar:
        def add(path, arc):
            try:
                arc.encode('utf-8')
            except UnicodeEncodeError:
                raise Refused(f'{path}: name is not UTF-8')
            if arc.splitlines() != [arc]:
                raise Refused(f'{path}: name has a line break')
            info = tar.gettarinfo(str(path), arc)
            info.uid = info.gid = 0
            info.uname = info.gname = ''
            if info.islnk():  # a second hard link to a file already added: store it as its own copy
                info.type, info.linkname = tarfile.REGTYPE, ''
            if info.isdir():
                tar.addfile(info)
                for child in sorted(path.iterdir()):
                    add(child, f'{arc}/{child.name}')
            elif info.isreg():
                body = path.read_bytes()  # read once, so the manifest always matches what is archived
                info.size = len(body)
                sums.append(f'{hashlib.sha256(body).hexdigest()}  {arc}\n')
                tar.addfile(info, io.BytesIO(body))
            else:
                raise Refused(f'{path}: symlinks and special files cannot be sealed')
        add(src, 'data')
        manifest = ''.join(sums).encode()
        info = tarfile.TarInfo(MANIFEST)
        info.size, info.mode = len(manifest), 0o600
        tar.addfile(info, io.BytesIO(manifest))
    return buf.getvalue(), len(sums), hashlib.sha256(manifest).hexdigest()


def seal(name, src, force=False):
    recipients = recipients_of(HERE / 'recipients')
    src = Path(src).expanduser()
    if not src.is_dir() or src.is_symlink():
        raise Refused(f'{src}: not a directory')
    out, record = HERE / f'{name}.tar.gz.age', stamp(name)
    if out.exists() and not force:
        if not record.is_file() or record.read_text().strip() != sha256_of(out):
            raise Refused(f'private/{out.name} is not the archive this computer last opened or sealed (pulled from '
                          f'another computer?): open it and merge first, or pass --force (FORCE=1) to replace it')
    data, files, manifest_sum = pack(src)
    fd, tmp = tempfile.mkstemp(dir=HERE, prefix=f'.{name}.', suffix='.tmp')
    os.close(fd)
    try:
        cmd = ['age', '--encrypt', '-o', tmp] + [a for r in recipients for a in ('-r', r)]
        result = subprocess.run(cmd, input=data, capture_output=True)
        if result.returncode:
            raise Refused(f'age: {result.stderr.decode(errors="replace").strip()[:300]}')
        check_header(Path(tmp), recipients)
        os.chmod(tmp, 0o644)
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    archive_sum = sha256_of(out)
    record.write_text(archive_sum + '\n')
    print(f'sealed {files} files from {src} into private/{out.name} ({out.stat().st_size} bytes)')
    print(f'  archive sha256  {archive_sum}')
    print(f'  manifest sha256 {manifest_sum}')
    print(f'  recipients      {len(recipients)} keys, fingerprint {fingerprint(recipients)}')


def yubikey_identities(scratch):
    """Identity stubs (no secrets) for every plugged-in YubiKey, written 0600 into scratch."""
    try:
        stub = subprocess.run(['age-plugin-yubikey', '--identity'], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Refused(f'age-plugin-yubikey: {error}')
    if stub.returncode or 'AGE-PLUGIN-YUBIKEY-' not in stub.stdout:
        raise Refused('no YubiKey age identity found: plug one in (pcscd must be running) or pass -i FILE')
    path = Path(scratch) / 'identity'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(stub.stdout)
    return path


def unpack(data, into):
    """Extract a sealed tar into the empty directory into; return the manifest text after checking every file."""
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
        members = tar.getmembers()
        for m in members:
            if not (m.isreg() or m.isdir()) or not (m.name == MANIFEST or m.name == 'data'
                                                    or m.name.startswith('data/')):
                raise Refused(f'unexpected archive member {m.name!r}')
        tar.extractall(into, members=members, filter='data')
    if not (into / 'data').is_dir() or (into / 'data').is_symlink() or not (into / MANIFEST).is_file():
        raise Refused('archive lacks its data directory or manifest')
    manifest = (into / MANIFEST).read_text(encoding='utf-8')
    listed = {}
    for line in manifest.split('\n')[:-1]:
        digest, _, arc = line.partition('  ')
        listed[arc] = digest
    found = {p.relative_to(into).as_posix() for p in (into / 'data').rglob('*') if p.is_file()}
    if found != set(listed):
        raise Refused('archive files differ from its manifest')
    for arc, digest in listed.items():
        if sha256_of(into / arc) != digest:
            raise Refused(f'{arc}: checksum mismatch')
    return manifest


def open_(name, dest, identity=None):
    if not hasattr(tarfile, 'data_filter'):
        raise Refused('this Python lacks safe tar extraction: use Python 3.12+ (or 3.10.12+, 3.11.4+)')
    archive = HERE / f'{name}.tar.gz.age'
    dest = Path(dest).expanduser().absolute()
    if not archive.is_file():
        raise Refused(f'private/{archive.name}: no such archive')
    if os.path.lexists(dest):
        raise Refused(f'{dest} exists: move it aside first')
    if inside_repo(dest):
        raise Refused(f'{dest} is inside this repository: open outside it')
    archive_sum = sha256_of(archive)
    with tempfile.TemporaryDirectory() as scratch:
        ids = identity or yubikey_identities(scratch)
        if not identity:
            print('touch your YubiKey when it blinks (enter its PIN first if asked)', file=sys.stderr)
        result = subprocess.run(['age', '--decrypt', '-i', str(ids), str(archive)], capture_output=True)
    if result.returncode:
        raise Refused(f'cannot decrypt {archive.name}: {result.stderr.decode(errors="replace").strip()[:300]}')
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=dest.parent, prefix=f'.{dest.name}.'))
    try:
        manifest = unpack(result.stdout, staging)
        os.chmod(staging / 'data', 0o700)
        os.rename(staging / 'data', dest)
    finally:
        shutil.rmtree(staging)
    stamp(name).write_text(archive_sum + '\n')
    print(f'opened private/{archive.name} into {dest}: {manifest.count(chr(10))} files, all checksums match')
    print(f'  archive sha256  {archive_sum}')
    print(f'  manifest sha256 {hashlib.sha256(manifest.encode()).hexdigest()}')


def check():
    recipients = recipients_of(HERE / 'recipients')
    tracked = subprocess.run(['git', '-C', str(HERE), 'ls-files', '-z', '--', '.'], capture_output=True, text=True,
                             check=True).stdout.split('\0')[:-1]
    for rel in tracked:
        if not TRACKED.fullmatch(rel):
            raise Refused(f'private/{rel}: only recipients, README.md, the scripts and *.tar.gz.age belong here')
        if rel.endswith('.age'):
            check_header(HERE / rel, recipients)
    print(f'private/: {len(tracked)} tracked files OK; recipients fingerprint {fingerprint(recipients)}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('seal')
    p.add_argument('name', type=lambda s: s if NAME.fullmatch(s) else parser.error(f'bad name {s!r}'))
    p.add_argument('src')
    p.add_argument('--force', action='store_true')
    p = sub.add_parser('open')
    p.add_argument('name', type=lambda s: s if NAME.fullmatch(s) else parser.error(f'bad name {s!r}'))
    p.add_argument('dest')
    p.add_argument('-i', '--identity', type=Path)
    sub.add_parser('check')
    sub.add_parser('fingerprint')
    args = parser.parse_args(argv)
    try:
        if args.cmd == 'seal':
            seal(args.name, args.src, args.force)
        elif args.cmd == 'open':
            open_(args.name, args.dest, args.identity)
        elif args.cmd == 'check':
            check()
        else:
            print(fingerprint(recipients_of(HERE / 'recipients')))
    except Refused as error:
        print(f'private.py: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
