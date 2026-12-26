"""Anonymous GitLab MR detail reads for MRs linked from the user's work."""

import re
import socket
import threading
from urllib.parse import quote, urlsplit
from urllib.request import getproxies, proxy_bypass

from evidence import HOST, integer, require, timestamp
from public_http import PublicReadError, read_public

SCOPE = 'explicit_public_merge_requests'
ERRORS = (PublicReadError, ValueError, TypeError, KeyError, AttributeError)
PART = re.compile(r'[A-Za-z0-9_.-]+\Z')


def project_path(value):
    return (isinstance(value, str) and len(value.split('/')) >= 2
            and all(PART.fullmatch(part) and part not in {'.', '..'} for part in value.split('/')))


def verified_aliases(metadata, jira=None):
    """Emails proven to be the user's: GitHub account addresses and a verified Jira login."""
    native = {'authenticated_github_profile', 'authenticated_github_noreply', 'github_commit_account'}
    result = {row['email'] for row in metadata.get('author_aliases', [])
              if isinstance(row, dict) and row.get('source') in native and isinstance(row.get('email'), str)}
    identity = (jira or {}).get('metadata', {})
    if identity.get('identity_verified') is True and identity.get('account_id') and isinstance(identity.get('user'), str):
        result.add(identity['user'])
    return sorted(result)


def mr_route(url):
    require(isinstance(url, str), 'Invalid MR URL')
    p = urlsplit(url)
    match = re.fullmatch(r'/(.+)/-/merge_requests/([1-9][0-9]*)', p.path)
    require(p.scheme == 'https' and p.netloc == p.hostname and p.hostname and HOST.fullmatch(p.hostname)
            and not p.query and not p.fragment and match and project_path(match[1])
            and len(match[2]) <= 20, 'Invalid MR route')
    return p.hostname, match[1], int(match[2])


def valid_mr(source):
    require(isinstance(source, dict) and all(integer(source.get(k), 1) for k in ('id', 'iid', 'project_id')),
            'Invalid MR identity')
    host, repo, number = mr_route(source.get('web_url'))
    require(number == source['iid'] and source.get('state') in {'opened', 'closed', 'merged', 'locked'}
            and isinstance(source.get('title'), str)
            and (source.get('description') is None or isinstance(source['description'], str)), 'Invalid MR')
    require(timestamp(source.get('created_at')) <= timestamp(source.get('updated_at')), 'Invalid MR dates')
    for field in ('merged_at', 'closed_at'):
        if source.get(field) is not None:
            timestamp(source[field])
    require(source.get('author') is None or isinstance(source['author'], dict)
            and integer(source['author'].get('id'), 1), 'Invalid MR author')
    return host, repo, number


def resolve(host, timeout=5):
    """Name lookup ignores socket timeouts; an internal host off VPN can stall it for minutes."""
    found = []

    def look_up():
        try:
            found.append(socket.getaddrinfo(host, 443))
        except (OSError, UnicodeError):  # UnicodeError: no host can have this name
            pass

    # A daemon thread: a stalled lookup must not hold up the result or interpreter exit.
    worker = threading.Thread(target=look_up, daemon=True)
    worker.start()
    worker.join(timeout)
    if not found:
        raise PublicReadError('name_lookup_failed')


class PublicReader:
    def __init__(self, read):
        self.read, self.unreachable = read, set()

    def get(self, url):
        host = urlsplit(url).hostname
        # A host that cannot be reached (VPN down, firewall) times out on every request;
        # one failure is enough to skip the rest of its reads in this run.
        if host in self.unreachable:
            raise PublicReadError('host_unreachable_earlier_in_this_run')
        try:
            # A proxy looks the name up itself, and may be the only one that can.
            if self.read is read_public and (not getproxies().get('https') or proxy_bypass(host)):
                resolve(host)
            return self.read(url)
        except PublicReadError as error:
            if error.status is None:
                self.unreachable.add(host)
            raise


def collect_gitlab(urls, warn, *, verified_emails=(), read=None, trusted_hosts=None):
    """Read each MR's public detail and bind its author only through a verified email."""
    aliases = {email.casefold() for email in verified_emails if isinstance(email, str) and email}
    result = {'items': [], 'metadata': {'status': 'not_applicable', 'scope': SCOPE, 'failures': [],
                                        'identities': [], 'verified_aliases': sorted(aliases)}}
    reader, users_read = PublicReader(read or read_public), set()
    for original in dict.fromkeys(urls):
        try:
            host, repo, number = mr_route(original)
            # Hosts named only by other people's comments are context, not read targets:
            # contacting them would disclose the run and let that host claim identities.
            require(trusted_hosts is None or host in trusted_hosts, 'unconfigured_gitlab_host')
            endpoint = f'https://{host}/api/v4/projects/{quote(repo, safe="")}/merge_requests/{number}'
            source, final = reader.get(endpoint)
            native_host, native_repo, native_number = valid_mr(source)
            require(native_host == host and native_number == number, 'MR response identity mismatch')
            require(native_repo == repo or final != endpoint, 'Unverified MR project rename')
            existing = next((item for item in result['items'] if item['url'] == source['web_url']), None)
            if existing:
                existing['requested_urls'].append(original)
                continue
            result['items'].append({'url': source['web_url'], 'host': native_host, 'repo': native_repo,
                                    'number': native_number, 'source': source, 'requested_urls': [original]})
            actor = (source.get('author') or {}).get('id')
            if actor and aliases and (host, actor) not in users_read:
                users_read.add((host, actor))
                identity(result, reader, host, source['author'], aliases)
        except ERRORS as error:
            # Never save a rejected URL that could contain userinfo or tokens.
            url = original if isinstance(original, str) and re.fullmatch(r'https://[A-Za-z0-9./_-]+', original) else ''
            result['metadata']['failures'].append(
                {'url': url, 'reason': failure_reason(error)})
    metadata = result['metadata']
    metadata['status'] = 'partial' if metadata['failures'] else 'ok' if result['items'] else 'not_applicable'
    if metadata['failures']:
        warn('GitLab public MR reads are incomplete; readable MR details were retained.')
    return result


def failure_reason(error):
    """A short single-line reason; a server's text never reaches the capture unbounded."""
    if isinstance(error, PublicReadError):
        return f'http_{error.status}' if error.reason == 'http_error' else error.reason
    if not isinstance(error, ValueError):
        return type(error).__name__
    return ' '.join(str(error).split())[:200]


def identity(result, reader, host, author, aliases):
    """Credit a GitLab account only when its public email is an already verified alias."""
    try:
        email = author.get('public_email')
        if isinstance(email, str) and email and email.casefold() not in aliases:
            return
        user = author if isinstance(email, str) and email else reader.get(
            f"https://{host}/api/v4/users/{author['id']}")[0]
        require(isinstance(user, dict) and user.get('id') == author['id'], 'Public user identity mismatch')
        email = user.get('public_email')
        if isinstance(email, str) and email.casefold() in aliases:
            result['metadata']['identities'].append({'host': host, 'user_id': author['id'], 'matched_email': email})
    except ERRORS as error:
        # A lost lookup would otherwise hide the user's own MR behind an "ok" read.
        url = f"https://{host}/api/v4/users/{author.get('id')}"
        result['metadata']['failures'].append(
            {'url': url if re.fullmatch(r'https://[A-Za-z0-9./_-]+', url) else '',
             'reason': failure_reason(error)})
