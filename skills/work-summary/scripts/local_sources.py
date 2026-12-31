"""Discover working repositories and retain commit, ref, and worktree provenance."""

from datetime import datetime
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

from evidence import GIT_ENV, HASH, UTC, command, git, iso, require, timestamp


PRUNED = {'.git', 'node_modules', 'vendor', '__pycache__', '.pytest_cache', '.venv', 'venv', 'go-cache'}
STATE_DIRS = {'.cache', '.local', '.config', '.ssh', '.gnupg', '.npm', '.cargo', '.rustup', '.mozilla',
              '.pki', '.kube', '.aws', '.azure', '.docker', '.password-store', '.claude', '.codex',
              '.android', '.gradle', '.m2', '.sdkman', '.vscode'}
# Home-level application data (macOS Library and Trash) holds no clones and can prompt for access.
HOME_STATE_DIRS = {'Library', '.Trash'}


def remote_info(name, url):
    """Retain routing evidence without exposing credential-bearing remote URLs."""
    if '://' in url:
        parts = urlsplit(url)
        hostname, path = parts.hostname, parts.path
    else:
        match = re.fullmatch(r'(?:[^@/]+@)?([^:/]+):(.+)', url)
        if not match:
            return {'name': name, 'host': None, 'repo': None}
        hostname, path = match.groups()
    hostname = hostname.lower() if hostname else None
    path = path.strip('/').removesuffix('.git')
    project = (path if re.fullmatch(r'(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+', path)
               and all(part not in {'.', '..'} for part in path.split('/')) else None)
    return {'name': name, 'host': hostname, 'repo': project}


def folded(name):
    return ' '.join(name.casefold().split())


def present_commits(repo, hashes):
    """The given hashes, sorted, whose commit objects this repository still has."""
    hashes = sorted(hashes)
    checked = git(repo, 'cat-file', '--batch-check=%(objectname) %(objecttype)',
                  stdin='\n'.join(hashes) + '\n').splitlines() if hashes else []
    return [sha for sha, line in zip(hashes, checked) if line == sha + ' commit']


def log_records(repo, tips, start=None, no_walk=False):
    if not tips:
        return []
    args = ['log', '--stdin', '--fixed-strings', '--no-use-mailmap', '--no-show-signature',
            '--no-color', '--encoding=UTF-8', '-z', '--format=%H%x00%ct%x00%at%x00%an%x00%ae%x00%s']
    if no_walk:
        args.append('--no-walk=unsorted')
    if start:
        args.append('--since-as-filter=' + iso(start))
    # Old commits can hold names or subjects that are not valid UTF-8 and that Git prints as they
    # are: one such commit, by anyone, must not cost the repository's other commits.
    raw = subprocess.run(['git', '--no-optional-locks', '-C', str(repo), *args], capture_output=True, check=True,
                         timeout=120, env=GIT_ENV, encoding='utf-8', errors='replace',
                         input='\n'.join(tips) + '\n').stdout
    fields = raw.split('\0')
    require(fields.pop() == '' and len(fields) % 6 == 0, 'Malformed Git log output')
    result = []
    for offset in range(0, len(fields), 6):
        sha, committed, authored, name, email, message = fields[offset:offset + 6]
        require(HASH.fullmatch(sha), 'Invalid commit identity')
        result.append({'hash': sha, 'message': message, 'author_name': name, 'author_email': email,
                       'authored_at': iso(datetime.fromtimestamp(int(authored), UTC)),
                       'committed_at': iso(datetime.fromtimestamp(int(committed), UTC))})
    return result


def stale_worktree_heads(repo, common, record):
    """Commits a missing worktree's retained HEAD reflog names, read without repairing or pruning it.

    Returns the available commits and whether every commit the reflog names is still present.
    """
    try:
        for admin in (Path(common) / 'worktrees').iterdir():
            try:
                gitdir = (admin / 'gitdir').read_text(encoding='utf-8').removesuffix('\n')
                if Path(gitdir).resolve() != (Path(record['path']) / '.git').resolve():
                    continue
            except OSError:
                continue
            failed = False
            try:
                lines = (admin / 'logs' / 'HEAD').read_text(encoding='utf-8').splitlines()
                # Each reflog line starts "<old> <new> "; a malformed line names nothing.
                named = {sha for line in lines for sha in line.split(' ', 2)[:2]
                         if HASH.fullmatch(sha) and set(sha) != {'0'}}
            except FileNotFoundError:
                if not (admin / 'reftable').is_dir():
                    return [], False  # a files-backend reflog that is gone
                # A reftable repository keeps the reflog in admin/reftable; only Git reads it
                # (and it omits entries whose objects are gone).
                try:
                    raw = git(repo, '--git-dir=' + str(admin), 'reflog', 'show', '--no-color', '--format=%H', 'HEAD')
                except subprocess.SubprocessError:
                    raw, failed = '', True
                named = {sha for sha in raw.split() if HASH.fullmatch(sha)}
            if record['head'] and HASH.fullmatch(record['head']):
                named.add(record['head'])
            available = present_commits(repo, named)
            return available, not failed and bool(named) and len(available) == len(named)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return [], False


def reference_tips(entry, warn):
    """Every commit a ref, a worktree's HEAD or a missing worktree's reflog names."""
    try:
        tips = git(entry['path'], 'rev-list', '--all', '--no-walk=unsorted').splitlines()
    except subprocess.SubprocessError:
        # One worktree's HEAD whose commit is gone fails the whole listing: read them apart.
        tips = git(entry['path'], 'rev-list', '--single-worktree', '--all', '--no-walk=unsorted').splitlines()
        tips += present_commits(entry['path'], {tree['head'] for tree in entry['worktrees']
                                                if tree['head'] and HASH.fullmatch(tree['head'])})
        warn(f'Some registered HEADs are unavailable for {entry["path"]}; healthy refs and admin histories were retained.')
    tips = sorted({*tips, *(sha for tree in entry['worktrees'] for sha in tree.get('recovered_heads', []))})
    require(all(HASH.fullmatch(tip) for tip in tips), 'Invalid reference tip')
    return tips


def read_remotes(path):
    """Each remote's fetch and push routes; a fork is often only the push URL of its upstream."""
    routes = []
    for name in git(path, 'remote').splitlines():
        for options in ([], ['--push']):
            try:
                urls = git(path, 'remote', 'get-url', *options, '--all', name).splitlines()
            except subprocess.CalledProcessError:
                break  # settings without a URL, e.g. a global remote.origin.fetch: no route to record
            routes += [remote for remote in (remote_info(name, url) for url in urls) if remote not in routes]
    return routes


def foreign_owned(path):
    """True when another account owns the directory (the symlink target, not the link)."""
    try:
        uid = os.getuid()
        return uid != 0 and os.stat(path).st_uid != uid
    except (OSError, AttributeError):
        return False


def collect_local(roots, start, end, warn, api=None, identity=None, author_emails=(), own_repos=()):
    """own_repos: repositories on the GitHub host where the user has a pull request in the window."""
    identity = identity or {}
    host = os.environ.get('GH_HOST', 'github.com').lower()
    entries, inspected, queue = {}, set(), []
    # A repository's own name, such as a fixture's "Test", says nothing about commits elsewhere.
    account_names = {folded(identity['name'])} if identity.get('name') else set()
    try:
        account_names.add(folded(command(['git', 'config', '--global', '--includes', '--get', 'user.name'], env=GIT_ENV)))
    except (subprocess.SubprocessError, OSError, UnicodeError):
        pass  # no global name
    own_names, configured_names = {}, set(account_names)  # own_names: by common directory

    def add_repo(directory, marked=False):
        directory = Path(directory)
        if directory in inspected:
            return
        inspected.add(directory)
        try:
            bare = git(directory, 'rev-parse', '--is-bare-repository').strip() == 'true'
            if bare:
                canonical = directory.resolve()
            else:
                canonical = Path(git(directory, 'rev-parse', '--show-toplevel').removesuffix('\n')).resolve()
            common = Path(git(canonical, 'rev-parse', '--git-common-dir').removesuffix('\n'))
            common = (common if common.is_absolute() else canonical / common).resolve()
            if foreign_owned(canonical) or foreign_owned(common):
                # Roots, registered worktrees and bare backups reach here too: another
                # account's repository config must never supply the user's identity.
                exclusions.append(str(canonical))
                return
            entry = entries.setdefault(str(common), {'path': str(canonical), 'common_dir': str(common), 'bare': bare,
                                                      'identities': set(), 'paths': set(), 'worktrees': []})
            if str(canonical) in entry['paths']:
                return
            entry['paths'].add(str(canonical))
            try:
                email = git(canonical, 'config', '--get', 'user.email').strip()
                require(email and '\n' not in email, 'Missing author email')
                entry['identities'].add(email)
            except (subprocess.SubprocessError, ValueError):
                warn(f'No Git author email configured for {canonical}; that worktree identity is unavailable.')
            try:
                name = folded(git(canonical, 'config', '--get', 'user.name'))
                if name:
                    configured_names.add(name)
                    own_names.setdefault(str(common), set()).add(name)
            except (subprocess.SubprocessError, UnicodeError):
                pass
            if len(entry['paths']) == 1:  # one listing names every worktree
                try:
                    raw = git(canonical, 'worktree', 'list', '--porcelain', '-z')
                    for block in raw.split('\0\0'):
                        fields = block.strip('\0').split('\0')
                        if not fields or not fields[0].startswith('worktree '):
                            continue
                        path = Path(fields[0][9:])
                        record = {'path': str(path), 'exists': path.is_dir(),
                                  'head': next((field[5:] for field in fields if field.startswith('HEAD ')), None)}
                        entry['worktrees'].append(record)
                        if record['exists'] and 'bare' not in fields:
                            queue.append(path)
                        elif not record['exists']:
                            record['recovered_heads'], complete = stale_worktree_heads(canonical, common, record)
                            if not complete:
                                warn(f'Registered worktree is missing: {path}; some of its retained history is '
                                     'unavailable.')
                except (subprocess.SubprocessError, OSError, ValueError):
                    warn(f'Cannot enumerate registered worktrees for {canonical}.')
        except (subprocess.SubprocessError, OSError, UnicodeError):
            if marked:
                warn(f'Cannot inspect Git repository at {directory}; local coverage is incomplete.')

    try:
        home = Path.home()
    except (OSError, RuntimeError):
        home = None
        warn('Home directory could not be resolved; home-wide discovery and home-based cache exclusions are unavailable.')
    scan_roots = []
    if roots:
        for root in roots:
            try:
                scan_roots.append(Path(root).expanduser())
            except (OSError, RuntimeError):
                warn(f'Cannot expand requested scan root {root}; other roots remain usable.')
    else:
        if home is not None:
            scan_roots.append(home)
        try:
            scan_roots.append(Path.cwd())
        except (OSError, RuntimeError):
            warn('Current directory could not be resolved; current-directory discovery is unavailable.')
    dependency_roots = []
    for relative in ('go/pkg', 'go/.cache-go-build-container') if home is not None else ():
        candidate = home / relative
        try:
            dependency_roots.append(candidate.resolve())
        except (OSError, RuntimeError):
            dependency_roots.append(candidate.absolute())
    exclusions, unreadable = [], []
    visited = set()
    try:
        home_real = home.resolve() if home is not None else None
    except (OSError, RuntimeError):
        home_real = None

    def scan_error(error):
        # Respect the user's permissions. A directory another account owns (container or
        # build output) cannot hold the user's own clones and is only excluded; one the
        # user owns but cannot read is a stated gap.
        try:
            foreign = os.lstat(error.filename).st_uid != os.getuid()
        except (OSError, TypeError, AttributeError):
            foreign = False
        (exclusions if foreign else unreadable).append(str(error.filename))

    def directory_id(path):
        try:
            info = path.stat()
            return info.st_dev, info.st_ino
        except OSError:
            return None

    # resolve() can preserve an alias's spelling on case-insensitive volumes.
    home_state = {directory_id(home_real / name) for name in HOME_STATE_DIRS} if home_real else set()
    home_state.discard(None)
    home_id = directory_id(home_real) if home_real else None

    for root in dict.fromkeys(scan_roots):
        try:
            if not root.is_dir():
                scope = 'Requested' if roots else 'Default'
                warn(f'{scope} scan root is missing or not a directory: {root}')
                continue
            root = root.resolve()
        except (OSError, RuntimeError):
            warn(f'Cannot access scan root {root}; local coverage is incomplete.')
            continue
        add_repo(root, marked=any(os.path.lexists(parent / '.git') for parent in (root, *root.parents)))
        # String prefix checks: pathlib containment tests dominated large home scans.
        root_text = str(root)
        root_prefix = root_text.rstrip(os.sep) + os.sep
        dependency_prefixes = [text.rstrip(os.sep) + os.sep for text in map(str, dependency_roots)
                               if not (root_text + os.sep).startswith(text.rstrip(os.sep) + os.sep)]
        walk_targets = {root: root}
        for directory, dirs, files in os.walk(root, followlinks=True, onerror=scan_error):
            current = Path(directory)
            real = walk_targets.pop(current, None)
            if real is None:
                try:
                    real = current.resolve()
                except (OSError, RuntimeError):
                    warn(f'Cannot resolve scan directory {current}; local coverage is incomplete.')
                    dirs[:] = []
                    continue
            if real in visited:
                dirs[:] = []
                continue
            visited.add(real)
            if '.git' in dirs or '.git' in files:
                add_repo(current, marked=True)
            # Bare backups have no .git child. Detect their native shape before pruning objects.
            bare = 'HEAD' in files and 'objects' in dirs and 'refs' in dirs
            if bare:
                try:
                    verified_bare = git(current, 'rev-parse', '--is-bare-repository').strip() == 'true'
                except (OSError, ValueError, subprocess.SubprocessError):
                    verified_bare = False
                if verified_bare:
                    add_repo(current, marked=True)
                    dirs[:] = []
                    continue
            keep = []
            for name in sorted(dirs):
                child = current / name
                try:
                    is_link = child.is_symlink()
                    target = child.resolve() if is_link else real / name
                except (OSError, RuntimeError):
                    warn(f'Cannot resolve scan directory {child}; local coverage is incomplete.')
                    exclusions.append(str(child))
                    continue
                # Apply exclusions to symlink destinations before os.walk enters
                # them. An innocuously named alias must not expose tool state.
                target_text = str(target)
                if target_text == root_text:
                    parts = ()
                elif target_text.startswith(root_prefix):
                    parts = tuple(target_text[len(root_prefix):].split(os.sep))
                else:
                    parts = target.parts
                dependency_cache = any((target_text + os.sep).startswith(prefix) for prefix in dependency_prefixes)
                hidden_state = (name in STATE_DIRS or any(part in STATE_DIRS for part in parts)
                                or (name in HOME_STATE_DIRS and home_id is not None and directory_id(real) == home_id)
                                or (is_link and any(directory_id(parent) in home_state
                                                    for parent in (target, *target.parents))))
                excluded_target = any(part in PRUNED or part.startswith('pytest-of-') for part in parts)
                if name in PRUNED or name.startswith('pytest-of-') or dependency_cache or hidden_state or excluded_target:
                    if name != '.git':
                        exclusions.append(str(child))
                elif foreign_owned(target):
                    # Another account's tree, readable or not, holds none of the user's clones;
                    # its git config must never supply the user's identity.
                    exclusions.append(str(child))
                else:
                    keep.append(name)
                    walk_targets[child] = target
            dirs[:] = keep
    while queue:
        add_repo(queue.pop(), marked=True)
    if unreadable:
        warn(f'Cannot scan {len(unreadable)} unreadable director{"y" if len(unreadable) == 1 else "ies"} '
             f'(first: {unreadable[0]}); local coverage is incomplete.')

    aliases = {email: {'email': email, 'source': 'explicit'} for email in author_emails}
    if identity.get('email'):
        aliases[identity['email']] = {'email': identity['email'], 'source': 'authenticated_github_profile'}
    if identity.get('login') and host == 'github.com' and isinstance(identity.get('id'), int):
        email = f"{identity['id']}+{identity['login']}@users.noreply.github.com"
        aliases[email] = {'email': email, 'source': 'authenticated_github_noreply'}
    records, tip_records, skipped, cut_short, whole = {}, {}, 0, [], set()
    for entry in entries.values():
        entry['identities'] = sorted(entry['identities'])
        entry['paths'] = sorted(entry['paths'])
        try:
            tips = reference_tips(entry, warn)
            entry['remotes'] = read_remotes(entry['path'])
            recent_records = log_records(entry['path'], tips, start)
            since_start = {record['hash'] for record in recent_records}
            recent_records = [record for record in recent_records if timestamp(record['committed_at']) <= end]
            tip_records[entry['path']] = log_records(entry['path'], tips, no_walk=True)
            records[entry['path']] = recent_records
            shallow = Path(entry['common_dir']) / 'shallow'
            # A boundary commit's parents were never fetched; if it is not older than the window, work in it may be cut off.
            boundary = since_start & set(shallow.read_text(encoding='ascii').split()) if shallow.is_file() else set()
            if boundary:
                cut_short.append((entry, boundary))
            else:
                whole |= since_start
            entry['status'] = 'ok'
        except (subprocess.SubprocessError, OSError, ValueError, OverflowError):
            skipped += 1
            entry['status'] = 'skipped'
            warn(f'Could not read Git data for {entry["path"]}; local work there may be missing.')

    # Names select verification leads only. They never establish ownership.
    unknown = {}
    for entry in entries.values():
        # Mail addresses are compared without case: a config and an older commit can spell one differently.
        known = {email.casefold() for email in [*entry['identities'], *aliases]}
        # Historical backup tips can supply alias leads even when no commit
        # using that email falls inside the requested rolling window.
        for commit in records.get(entry['path'], []) + tip_records.get(entry['path'], []):
            email = commit['author_email']
            if email.casefold() not in known and folded(commit['author_name']) in configured_names:
                unknown.setdefault(email, (entry, commit))
    for email, (entry, commit) in unknown.items():
        if api and identity.get('login'):
            try:
                response = api('--method', 'GET', 'search/commits', '-f',
                               f'q=author:{identity["login"]} author-email:{email}', '-F', 'per_page=1')
                for item in response.get('items', []):
                    if item.get('author', {}).get('login', '').casefold() == identity['login'].casefold() and item.get('commit', {}).get('author', {}).get('email', '').casefold() == email.casefold():
                        aliases[email] = {'email': email, 'source': 'github_commit_account', 'url': item.get('html_url'), 'hash': item['sha']}
                        break
            except (subprocess.SubprocessError, OSError, ValueError, TypeError, KeyError, AttributeError):
                warn('Could not verify a commit author address with GitHub; commits made under it may be missing.')

    commits, uncredited = {}, {}
    for entry in entries.values():
        entry['identities'] = sorted({*entry['identities'], *aliases})
        if not entry['identities'] and entry.get('status') == 'ok':
            entry['status'] = 'skipped'
            skipped += 1
        own = {email.casefold() for email in entry['identities']}
        found = [record for record in records.get(entry['path'], []) if record['author_email'].casefold() in own]
        names = account_names | own_names.get(entry['common_dir'], set())
        for record in records.get(entry['path'], []):
            if (record['author_email'].casefold() not in own
                    and folded(record['author_name']) in names):
                uncredited.setdefault(record['hash'], entry['path'])
        if found:
            commits[entry['path']] = found
            # Readers of the capture match a commit's address exactly, so list it as spelled there.
            entry['identities'] = sorted({*entry['identities'], *(record['author_email'] for record in found)})
    for found in commits.values():
        for record in found:  # credited through another clone that configures the address
            uncredited.pop(record['hash'], None)
    if uncredited:
        warn(f'{len(uncredited)} commit(s) in the window carry your name under an address that is neither configured there '
             f'nor confirmed as yours by GitHub, so they are left out (first in {next(iter(uncredited.values()))}).')

    def projects(entry):
        return {(remote['host'], remote['repo'].casefold()) for remote in entry['remotes'] if remote['repo']}

    # A shallow clone of any busy repository is cut inside the window. It counts where the user is known to work, by a
    # commit in it or in another clone of its remote, or by a pull request, unless another clone holds what is cut off.
    # Work that only the missing commits show (pushed without a pull request, never in another clone) goes undetected.
    worked = {(host, repo.casefold()) for repo in own_repos}.union(
        *(projects(entry) for entry in entries.values() if entry['path'] in commits))
    cut_short = [entry['path'] for entry, boundary in cut_short
                 if not boundary <= whole and (entry['path'] in commits or projects(entry) & worked)]
    if cut_short:
        warn(f'{len(cut_short)} shallow clone(s) of repositories you work in are cut inside or after the window '
             f'(first: {cut_short[0]}); earlier work there may be missing.')
    return {'metadata': {'repos_searched': len(entries), 'repos_skipped': skipped, 'repos_with_commits': len(commits),
                         'scan_roots': [str(root.absolute()) for root in scan_roots], 'scan_exclusions': sorted(set(exclusions)),
                         'scan_unreadable': sorted(set(unreadable)),
                         'repositories': list(entries.values()), 'author_aliases': list(aliases.values())},
            'commits': commits}
