#!/usr/bin/env python3
"""Read-only personal Jira evidence collection and offline packet validation."""
import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.parse

VERSION = 1
KINDS = {'jira_identity', 'jira_inventory', 'jira_context', 'jira_issue', 'jira_comments',
         'jira_history', 'jira_metadata', 'git_identity', 'git_search',
         'git_pr', 'git_checks', 'artifact_identity', 'artifact'}
MUTABLE = KINDS - {'jira_identity', 'git_identity'}
JIRA_ROLES = {'reporter': 'reporter = currentUser()', 'watcher': 'watcher = currentUser()',
              'former-assignee': 'assignee WAS currentUser()'}
GIT_ROLES = ['author', 'assignee', 'review-requested', 'involves']
ROWS = {'jira_inventory': 'issues', 'jira_context': 'issues', 'jira_comments': 'comments',
        'jira_history': 'values', 'git_search': 'items'}  # The paginated kinds, and where a native page keeps its rows.
KEY = re.compile(r'^[A-Z][A-Z0-9_]*-[1-9][0-9]*$')


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def jira_site(value):
    parsed = urllib.parse.urlsplit(value if '://' in value else 'https://' + value)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.path not in {'', '/'} or parsed.query or parsed.fragment:
        raise ValueError('Jira site must identify one exact HTTPS host')
    return 'https://' + parsed.netloc.lower()


def timestamp(value):
    parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('capture timestamp must include timezone')
    return parsed


def canonical_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


def fingerprint(value):
    """Ignore native transport metadata, never document/user-content links."""
    def clean(v):
        if isinstance(v, list):
            return [clean(x) for x in v]
        if isinstance(v, dict):
            if v.get('type') == 'doc':
                return v
            return {k: x if k.startswith('customfield_') else clean(x) for k, x in v.items()
                    if k not in {'self', 'iconUrl', 'avatarUrls', 'lastViewed'}}
        return v
    return canonical_hash(clean(value))


def load_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def decode_comments(text):
    """Only the known acli comment-page stream permits multiple JSON documents."""
    decoder, offset, values = json.JSONDecoder(), 0, []
    while offset < len(text):
        while offset < len(text) and text[offset].isspace():
            offset += 1
        if offset == len(text):
            break
        value, offset = decoder.raw_decode(text, offset)
        values.append(value)
    if not values:
        raise ValueError('empty native comment JSON stream')
    if len(values) == 1:
        return values[0]
    if not all(isinstance(v, dict) and isinstance(v.get('comments'), list) for v in values):
        raise ValueError('multiple JSON documents only supported for native comment pages')
    rows(values, 'jira_comments')
    return values


def read_source(path, source):
    text = Path(path).read_bytes().decode('utf-8-sig')
    if source.get('kind') == 'jira_comments' and source.get('schema') == 'acli-comments-json-stream-v1':
        return decode_comments(text)
    value = json.loads(text)
    if source.get('kind') == 'jira_comments' and source.get('schema') == 'acli-issue-comments-json-v1':
        validate_shape('jira_issue', value)
        resource_identity('jira_issue', source['resource'], source['site'], value)
        return issue_comments(value)
    return value


def source_fingerprint(value, source):
    native = value if source.get('kind') in {'artifact', 'artifact_identity'} else fingerprint(value)
    bound = {'native': native, **{k: source.get(k) for k in
                                ['service', 'site', 'kind', 'resource', 'schema', 'access', 'identity_ref',
                                 'complete', 'pagination', 'fidelity']}}
    if source.get('kind') == 'artifact':
        bound['raw_sha256'] = source.get('sha256')  # OCI manifests are byte-addressed, not merely equivalent JSON.
    return canonical_hash(bound)


def valid_service(service, kind):
    if kind in {'artifact', 'artifact_identity'}:
        return isinstance(service, str) and bool(service) and service not in {'jira', 'git'}
    return service == ('jira' if kind.startswith('jira_') else 'git')


def needs_reader(source):
    """Whether a source must name the account that read it: not an account itself, nor a declared public artifact."""
    return not source['kind'].endswith('identity') and not (source['kind'] == 'artifact' and source.get('access') == 'anonymous_public')


def is_reader_of(identity, source):
    kind = 'artifact_identity' if source['kind'] == 'artifact' else source['service'] + '_identity'
    return (identity['service'], identity['site'], identity['kind']) == (source['service'], source['site'], kind)


def save_json(path, value):
    path = Path(path)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    path.chmod(0o600)


def contained_file(root, relative):
    root = Path(root).resolve()
    rel = Path(relative)
    if rel.is_absolute() or '..' in rel.parts:
        raise ValueError('raw path must be relative and contained')
    candidate = root / rel
    if any(p.is_symlink() for p in [candidate, *candidate.parents] if p != root.parent):
        raise ValueError('symlink raw paths are not permitted')
    result = candidate.resolve()
    if not result.is_relative_to(root) or not result.is_file():
        raise ValueError('raw file missing or outside packet')
    return result


def rows(value, kind):
    """Explicit supported native CLI and REST pagination shapes."""
    field = ROWS[kind]
    if isinstance(value, list):
        if kind == 'jira_comments' and value and all(isinstance(x, dict) and isinstance(x.get('comments'), list) for x in value):
            collected, expected_start, total = [], 0, None
            for index, page in enumerate(value):
                size = page.get('maxResults')
                count = page.get('total')
                if type(size) is not int or size <= 0 or type(count) is not int or count < 0 or type(page.get('startAt')) is not int or page['startAt'] != expected_start:
                    raise ValueError('missing/repeated/skipped native comment page offset')
                if total is not None and count != total:
                    raise ValueError('comment total changed during paging')
                total = count
                if len(page['comments']) != min(size, max(0, total - expected_start)):
                    raise ValueError('native comment page advertised rows are missing or extra')
                if page.get('isLast') is not (index == len(value) - 1):
                    raise ValueError('native comment page termination missing/contradictory')
                collected.extend(page['comments'])
                expected_start += size
            if len(collected) != total:
                raise ValueError('native comment page count does not match total')
            return collected
        if all(isinstance(x, dict) for x in value):
            return value
        if all(isinstance(x, list) and all(isinstance(y, dict) for y in x) for x in value):
            return [y for x in value for y in x]
        raise ValueError('unsupported paginated list shape')
    if isinstance(value, dict) and isinstance(value.get(field), list):
        result = value[field]
        if kind == 'jira_comments' and (type(value.get('total')) is not int or value['total'] < 0 or type(value.get('startAt')) is not int or value['startAt'] != 0):
            raise ValueError('native comment page requires total/count proof and first-page offset zero')
        if kind == 'git_search' and (type(value.get('total_count')) is not int or value['total_count'] < 0 or len(result) != value['total_count']):
            raise ValueError('Git search capture contains only a partial page or lacks count')
        if 'total' in value and (type(value['total']) is not int or value['total'] < 0 or type(value.get('startAt', 0)) is not int or value.get('startAt', 0) != 0 or len(result) != value['total']):
            raise ValueError('capture contains only a partial page')
        if value.get('incomplete_results') or value.get('nextPageToken') or value.get('isLast') is False:
            raise ValueError('capture is incomplete')
        return result
    raise ValueError('unsupported native response shape for ' + kind)


def validate_shape(kind, data):
    if kind not in KINDS:
        raise ValueError('unsupported resource kind: ' + str(kind))
    if kind in ROWS:
        values = rows(data, kind)
        if not all(isinstance(v, dict) for v in values):
            raise ValueError('native resource rows must be objects')
        if kind in {'jira_inventory', 'jira_context'} and any(
                not isinstance(v.get('key'), str) or not KEY.fullmatch(v['key'])
                or not isinstance(v.get('fields', {}), dict) for v in values):
            raise ValueError('native inventory issue key/fields malformed')
        if kind in {'jira_inventory', 'jira_context'}:
            for value in values:
                status = value.get('fields', {}).get('status')
                if status is not None and not isinstance(status, dict):
                    raise ValueError('native inventory status must be an object or null')
                category = (status or {}).get('statusCategory')
                if category is not None and not isinstance(category, dict):
                    raise ValueError('native inventory status category must be an object or null')
                if category and category.get('key') is not None and not isinstance(category['key'], str):
                    raise ValueError('native inventory status category key must be a string or null')
            if len({v['key'] for v in values}) != len(values):
                raise ValueError('repeated native inventory Jira keys')
        ids = [v.get('id', v.get('key')) for v in values]
        if any(not ((isinstance(i, str) and bool(i.strip())) or (type(i) is int and i > 0)) for i in ids):
            raise ValueError('missing/malformed resource identities')
        if len(ids) != len({str(i) for i in ids}):
            raise ValueError('missing/repeated resource identities')
        if kind == 'jira_comments' and any(not isinstance(v.get('body'), str) and not valid_adf(v.get('body')) for v in values):
            raise ValueError('native comment body missing or malformed')
        if kind == 'jira_history' and any(not isinstance(v.get('items'), list) for v in values):
            raise ValueError('native changelog items missing')
    elif kind == 'artifact_identity':
        if not isinstance(data, str) or not data.strip():
            raise ValueError('artifact reader identity must retain a nonempty native principal string')
    elif kind == 'artifact' and (not isinstance(data, dict) or not data):
        raise ValueError('artifact capture must retain a nonempty native JSON object')
    elif not isinstance(data, dict):
        raise ValueError('native resource must be an object')
    elif kind == 'jira_identity' and not (isinstance(data.get('accountId'), str) and data['accountId'].strip()):
        raise ValueError('native Jira accountId is required')
    elif kind == 'git_identity' and not (isinstance(data.get('login'), str) and data['login'].strip() and type(data.get('id')) is int and data['id'] > 0):
        raise ValueError('native Git identity is required')
    elif kind == 'jira_issue' and not (KEY.fullmatch(data.get('key', '')) and isinstance(data.get('fields'), dict)):
        raise ValueError('native issue key/fields are required')
    elif kind == 'git_pr' and not (data.get('number') and isinstance(data.get('head'), dict) and data['head'].get('sha') and isinstance(data.get('base'), dict) and data['base'].get('sha') and data['base'].get('repo', {}).get('full_name') and data.get('html_url')):
        raise ValueError('native PR number/head/base SHAs/repository/URL are required')
    elif kind == 'git_checks' and not (isinstance(data.get('check_runs'), list) and isinstance(data.get('statuses'), list)):
        raise ValueError('native checks and commit statuses must be separate lists')


def comment_fidelity(data):
    return 'native' if all(valid_adf(v.get('body')) and isinstance(v.get('author'), dict)
                           and isinstance(v['author'].get('accountId'), str) and bool(v['author']['accountId'].strip())
                           and ('visibility' not in v or v['visibility'] is None or isinstance(v['visibility'], dict))
                           for v in rows(data, 'jira_comments')) else 'rendered'


def all_listed(comments, issue):
    """Refuse a list shorter than the issue capture's count, unless its pages carry a total of their own."""
    if isinstance(comments, dict) or any(isinstance(page, dict) and 'comments' in page for page in comments):
        return
    embedded, listed = issue['fields'].get('comment'), len(rows(comments, 'jira_comments'))
    advertised = embedded.get('total') if isinstance(embedded, dict) else None
    if type(advertised) is int and listed < advertised:
        raise ValueError(f'comment list returned {listed} of the {advertised} comments in the issue capture')


def issue_comments(issue):
    comments = issue['fields'].get('comment')
    if not isinstance(comments, dict):
        raise ValueError('native issue comments require an object with count/offset proof')
    try:
        validate_shape('jira_comments', comments)
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise ValueError('malformed native issue comment page') from e
    return comments


def same_visibility(left, right):
    """Jira returns a group or role with both value and identifier; a request may name it by either."""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return left == right
    return left.get('type') == right.get('type') and any(
        left.get(k) and left.get(k) == right.get(k) for k in ['value', 'identifier'])


def resource_identity(kind, resource, site, data):
    if kind == 'jira_inventory' and resource != 'assigned':
        raise ValueError('assigned inventory resource must be assigned; use jira_context for other roles')
    if kind == 'jira_context' and resource not in {*JIRA_ROLES, 'explicit'}:
        raise ValueError('unsupported Jira context role')
    if kind == 'jira_issue' and data['key'] != resource:
        raise ValueError('native issue/resource identity mismatch')
    if kind == 'git_pr':
        match = re.fullmatch(r'([^/]+)/([^/#]+)#([1-9][0-9]*)', resource)
        if not match:
            raise ValueError('PR resource must be owner/repository#number')
        repository = match.group(1) + '/' + match.group(2)
        parsed = urllib.parse.urlsplit(data['html_url'])
        if data['number'] != int(match.group(3)) or data['base']['repo']['full_name'].casefold() != repository.casefold() or parsed.scheme != 'https' or parsed.hostname != site or parsed.path.casefold() != ('/' + repository + '/pull/' + match.group(3)).casefold():
            raise ValueError('native PR/resource repository/number/host mismatch')


def source_errors(source, value):
    """Why a record cannot vouch for its (well-shaped) value: collect refuses the source, check reports each reason."""
    timestamp(source['captured_at'])
    resource_identity(source['kind'], source['resource'], source['site'], value)
    artifact, public = source['kind'] == 'artifact', source.get('access') == 'anonymous_public'
    rules = [(type(source.get('complete')) is bool, 'source complete must be boolean'),
             (valid_service(source['service'], source['kind']), 'resource service/kind mismatch'),
             (source['service'] == 'git' or jira_site(source['site']) == source['site'], 'source site must identify canonical HTTPS host'),
             (source['kind'] not in ROWS or not source.get('complete') or source.get('pagination', {}).get('terminated') is True,
              'complete source lacks pagination proof'),
             (not artifact or public or source.get('access') == 'authenticated', 'artifact capture must explicitly declare reader access'),
             (not artifact or not public or not source.get('identity_ref'), 'anonymous public capture must not invent an authenticated principal')]
    return [reason for holds, reason in rules if not holds]


def status_category(issue):
    return ((issue.get('fields', {}).get('status') or {}).get('statusCategory') or {}).get('key')


def adf_links(value):
    found = set()
    def walk(v):
        if isinstance(v, dict):
            if v.get('type') in {'inlineCard', 'blockCard'}:
                url = v.get('attrs', {}).get('url')
                if isinstance(url, str):
                    found.add(url)
            for mark in v.get('marks', []):
                if mark.get('type') == 'link' and isinstance(mark.get('attrs', {}).get('href'), str):
                    found.add(mark['attrs']['href'])
            for x in v.get('content', []):
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
    walk(value)
    return found


def adf_text(value):
    """The words a reader sees in an ADF document, run together; links are in adf_links."""
    if isinstance(value, list):
        return ''.join(adf_text(x) for x in value)
    if not isinstance(value, dict):
        return ''
    if value.get('type') == 'text':
        return value.get('text', '')
    if value.get('type') == 'mention':
        return value.get('attrs', {}).get('text', '')
    if value.get('type') in {'hardBreak', 'inlineCard', 'blockCard'}:  # Jira shows nothing nested in these
        return ''
    return adf_text(value.get('content', []))


def valid_adf(value):
    def node(v):
        if not isinstance(v, dict) or not isinstance(v.get('type'), str):
            return False
        if v['type'] == 'text' and not isinstance(v.get('text'), str):
            return False
        if 'attrs' in v and not isinstance(v['attrs'], dict):
            return False
        if 'marks' in v and (not isinstance(v['marks'], list) or not all(isinstance(m, dict) and isinstance(m.get('type'), str) for m in v['marks'])):
            return False
        return 'content' not in v or (isinstance(v['content'], list) and all(node(n) for n in v['content']))
    return isinstance(value, dict) and value.get('type') == 'doc' and type(value.get('version')) is int and value['version'] == 1 and isinstance(value.get('content'), list) and node(value)


def patched_adf(document, patches):
    """A copy of the document with exactly the declared changes: existing text replaced, or new content appended."""
    result = json.loads(json.dumps(document))
    if not patches:
        raise ValueError('ADF changes require explicit exact patches')
    for patch in patches:
        path = patch['path']
        if not (isinstance(path, list) and len(path) % 2 == 1 and path[-1] in {'text', 'content'}
                and all(name == 'content' for name in path[:-1:2])
                and all(type(index) is int and index >= 0 for index in path[1::2])):
            raise ValueError('ADF patch path must traverse only content children with nonnegative integer indices')
        node, last = result, path[-1]
        for part in path[:-1]:
            node = node[part]
        if patch.get('op') == 'append':
            if last != 'content' or not isinstance(node[last], list):
                raise ValueError('append target must be ADF content list')
            if adf_links(patch['value']) & adf_links(result):
                raise ValueError('existing content link appended again')
            node[last].append(patch['value'])
        else:
            if last != 'text' or node.get('type') != 'text' or not isinstance(patch.get('value'), str):
                raise ValueError('ADF replacements only change existing text values; attrs/marks/unknown nodes preserved')
            if patch.get('op') != 'replace' or node[last] != patch['old']:
                raise ValueError('ADF exact old text mismatch')
            node[last] = patch['value']
    return result


def source_id(service, site, kind, resource):
    return canonical_hash([service, site, kind, resource])[:24]


def pr_resource(url, host):
    parsed = urllib.parse.urlsplit(url)
    match = re.fullmatch(r'/([^/]+)/([^/]+)/pull/([1-9][0-9]*)/?', parsed.path)
    if parsed.scheme != 'https' or parsed.netloc != host or parsed.username or parsed.password or parsed.query or parsed.fragment or not match:
        raise ValueError('PR URL must identify exact selected HTTPS Git host/repository/number')
    owner, repo, number = match.groups()
    return owner + '/' + repo + '#' + number


class Collector:
    def __init__(self, directory, timeout):
        self.root = Path(directory).expanduser().resolve()
        if self.root.exists() and any(self.root.iterdir()):
            raise ValueError('run directory must be new or empty')
        if any((p / '.git').exists() for p in [self.root, *self.root.parents]):
            raise ValueError('run directory must be outside a Git checkout')
        if any((p / 'SKILL.md').exists() or (p.name == 'skills' and p.parent.name in {'.agents', '.claude', '.codex'}) for p in [self.root, *self.root.parents]):
            raise ValueError('run directory must be outside installed skill roots')
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        (self.root / 'raw').mkdir(mode=0o700)
        self.timeout = timeout
        self.packet = {'schema_version': VERSION, 'collected_at': now(), 'identities': {},
                       'sources': [], 'inventory': [], 'gaps': [], 'leads': [], 'local': [],
                       'scope': {'selected_context_keys': []}}
        self.data = {}
        self.cli_jira_identity_ref = None
        self.cli_jira_site = None
        self.jira_import_site_hints = set()
        self.cli_git_identity_ref = None

    def gap(self, source, reason):
        entry = {'source': source, 'reason': str(reason)[:500]}
        if entry not in self.packet['gaps']:
            self.packet['gaps'].append(entry)

    def command(self, *argv, config=()):
        """The exact stdout bytes of one read-only native command; config is (key, value) git settings for it."""
        try:
            # A lazy fetch can run the repo's ssh or helper command. Older Git needs the transport ban.
            env = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1')
            if argv[0] == 'git':
                env['GIT_ALLOW_PROTOCOL'] = ''
            # In the environment, not as -c: a key holding an '=' (a filter named a=b) would be split at it there.
            if config:
                first = int(env['GIT_CONFIG_COUNT']) if env.get('GIT_CONFIG_COUNT', '').isdigit() else 0
                for number, (key, value) in enumerate(config, first):
                    env['GIT_CONFIG_KEY_%d' % number], env['GIT_CONFIG_VALUE_%d' % number] = key, value
                env['GIT_CONFIG_COUNT'] = str(first + len(config))
            r = subprocess.run(argv, capture_output=True, timeout=self.timeout, check=False, env=env)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ValueError(type(e).__name__ + ': native read unavailable') from e
        if r.returncode:
            # Do not copy arbitrary client errors (which may contain credentials).
            raise ValueError('native read exit ' + str(r.returncode) + ': ' + ' '.join(argv[:4]))
        return r.stdout

    def read(self, *argv, decode=json.loads):
        """The JSON a native command printed, and its exact bytes to keep as evidence."""
        raw = self.command(*argv)
        try:
            return decode(raw.decode('utf-8-sig')), raw
        except ValueError as e:
            raise ValueError('malformed native JSON') from e

    def add(self, service, site, kind, resource, data, complete=True, schema='normalized-native-json-v1',
            captured_at=None, identity_ref=None, ident=None, pagination=None, raw_bytes=None, access=None,
            replace_incomplete=False):
        validate_shape(kind, data)
        record = {'service': service, 'site': site if service == 'git' else jira_site(site), 'kind': kind, 'resource': resource,
                  'schema': schema, 'captured_at': captured_at or now(), 'complete': complete,
                  'pagination': pagination or {'terminated': bool(complete)}}
        if identity_ref is not None:
            if not isinstance(identity_ref, str) or not identity_ref.strip():
                raise ValueError('source identity reference must be a nonempty string')
            record['identity_ref'] = identity_ref
        if kind == 'artifact':
            record['access'] = access
        errors = source_errors(record, data)
        if errors:
            raise ValueError('; '.join(errors))
        if kind == 'git_pr':  # GitHub ignores case: one PR has one name however the URL or import spelled it.
            record['resource'] = data['base']['repo']['full_name'] + '#' + str(data['number'])
        service, site, resource = (record[k] for k in ['service', 'site', 'resource'])
        ident = ident or source_id(service, site, kind, resource)
        if not isinstance(ident, str) or not ident.strip():
            raise ValueError('source id must be a nonempty string')
        logical_prior = next((s for s in self.packet['sources']
                              if (s['service'], s['site'], s['kind'], s['resource']) == (service, site, kind, resource)), None)
        replacing = logical_prior and replace_incomplete and complete and not logical_prior['complete']
        if replacing:
            ident = logical_prior['id']  # Keep imported references valid in this new packet.
        path = 'raw/' + canonical_hash(ident)[:24] + '.json'
        record = {'id': ident, **record, 'raw_path': path}
        if kind == 'jira_comments':
            record['fidelity'] = comment_fidelity(data)
            pages = [data] if isinstance(data, dict) else data
            if isinstance(pages, list) and pages and all(isinstance(p, dict) and 'comments' in p for p in pages):
                record['pagination']['pages'] = [{k: p.get(k) for k in ['startAt', 'maxResults', 'total', 'isLast']} for p in pages]
        if raw_bytes is None:
            raw_bytes = (json.dumps(data, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
        record['sha256'] = hashlib.sha256(raw_bytes).hexdigest()
        record['fingerprint'] = source_fingerprint(data, record)
        if logical_prior and not replacing and logical_prior['fingerprint'] != record['fingerprint']:
            raise ValueError('contradictory duplicate native resource: ' + kind + ':' + resource)
        if logical_prior and not replacing and not complete and logical_prior['id'] != ident:
            raise ValueError('duplicate incomplete native resource alias: ' + kind + ':' + resource)
        prior = next((s for s in self.packet['sources'] if s['id'] == ident), None)
        if prior and not replacing:
            if prior['fingerprint'] != record['fingerprint']:
                raise ValueError('contradictory duplicate source ' + ident)
            return ident
        (self.root / path).write_bytes(raw_bytes)
        (self.root / path).chmod(0o600)
        if replacing:
            self.packet['sources'].remove(logical_prior)
            self.packet['gaps'] = [g for g in self.packet['gaps'] if g['source'] != ident]
        if kind == 'jira_comments':
            if record['fidelity'] != 'native':
                self.gap(ident, 'complete rendered comment projection; native ADF/author/visibility needed for audited operations')
        self.packet['sources'].append(record)
        self.data[ident] = data
        if not complete:
            self.gap(ident, 'source capture explicitly incomplete')
        return ident

    def imports(self, manifest, fresh_issue_keys=(), fresh_pr_resources=()):
        path = Path(manifest).resolve()
        doc = load_json(path)
        if type(doc.get('schema_version')) is not int or doc['schema_version'] != VERSION or not isinstance(doc.get('sources'), list):
            raise ValueError('unsupported import manifest')
        for s in doc['sources']:
            if not isinstance(s, dict):
                self.gap('import:?', 'source record must be an object')
                continue
            try:
                if s.get('kind') in {'jira_issue', 'jira_comments'} and s.get('resource') in fresh_issue_keys:
                    self.jira_import_site_hints.add(jira_site(s['site']))
                    continue  # Original import directory remains immutable; this new run requests a live capture.
                if s.get('kind') == 'git_pr' and (s.get('site'), str(s.get('resource')).casefold()) in fresh_pr_resources:
                    continue
                raw = contained_file(path.parent, s['raw_path'])
                if hashlib.sha256(raw.read_bytes()).hexdigest() != s['sha256']:
                    raise ValueError('import raw hash mismatch')
                if not all(s.get(k) for k in ['service', 'site', 'kind', 'resource', 'schema', 'captured_at']):
                    raise ValueError('missing source provenance')
                if type(s.get('complete')) is not bool:
                    raise ValueError('source complete must be boolean')
                complete = s['complete'] and (s['kind'] not in ROWS or s.get('pagination', {}).get('terminated') is True)
                self.add(s['service'], s['site'], s['kind'], s['resource'], read_source(raw, s), complete,
                         s['schema'], s['captured_at'], s.get('identity_ref'), s.get('id'), s.get('pagination'), raw.read_bytes(), s.get('access'))
            except (ValueError, KeyError, OSError, TypeError, AttributeError, IndexError) as e:
                self.gap('import:' + str(s.get('resource', '?')), e)
        self.identities()

    def short_comment_lists(self):
        """Mark an imported comment list incomplete where the issue capture, imported or new, counts more."""
        issues = {(s['site'], s['resource']): self.data[s['id']] for s in self.packet['sources']
                  if s['kind'] == 'jira_issue' and s['complete']}
        for s in self.packet['sources']:
            if s['kind'] == 'jira_comments' and s['complete'] and (s['site'], s['resource']) in issues:
                try:
                    all_listed(self.data[s['id']], issues[s['site'], s['resource']])
                except ValueError as e:
                    s['complete'] = False
                    s['fingerprint'] = source_fingerprint(self.data[s['id']], s)
                    self.gap(s['id'], e)

    def identities(self):
        for s in self.packet['sources']:
            if s['kind'] == 'jira_identity':
                if not s['complete']:
                    self.gap(s['id'], 'incomplete native Jira identity')
                    continue
                identity = {'site': s['site'], 'account_id': self.data[s['id']]['accountId']}
                old = self.packet['identities'].get('jira')
                if old and old != identity:
                    raise ValueError('conflicting native Jira identities')
                self.packet['identities']['jira'] = identity
            elif s['kind'] == 'git_identity':
                if not s['complete']:
                    self.gap(s['id'], 'incomplete native Git identity')
                    continue
                d = self.data[s['id']]
                identity = {'host': s['site'], 'login': d['login'], 'id': d['id']}
                old = self.packet['identities'].get('github')
                if old and old != identity:
                    raise ValueError('conflicting native Git identities')
                self.packet['identities']['github'] = identity
        by_id = {s['id']: s for s in self.packet['sources']}
        for s in self.packet['sources']:
            if needs_reader(s) and s.get('identity_ref') in by_id and not is_reader_of(by_id[s['identity_ref']], s):
                raise ValueError('source authenticated identity/site mismatch')

    def native_jira(self):
        try:
            imported_sites = self.jira_import_site_hints | {s['site'] for s in self.packet['sources'] if s['service'] == 'jira'}
            if len(imported_sites) > 1:
                raise ValueError('ambiguous imported Jira source sites')
            auth = self.command('acli', 'jira', 'auth', 'status').decode('utf-8-sig')
            match = re.search(r'^\s*Site:\s*(\S+)\s*$', auth, re.M)
            if not match:
                raise ValueError('native Jira auth status lacks Site')
            site = jira_site(match.group(1))
            if imported_sites - {site}:
                raise ValueError('CLI/connector Jira site mismatch')
            self.cli_jira_site = site
            self.packet['identities'].setdefault('jira', {'site': site})
            email_match = re.search(r'^\s*Email:\s*(\S+)\s*$', auth, re.M)
            identity = self.captured('jira_identity')
            imported_email = self.data[identity['id']].get('emailAddress') if identity else None
            if email_match and imported_email:
                if email_match.group(1).casefold() != imported_email.casefold():
                    raise ValueError('CLI/connector Jira account mismatch')
                self.cli_jira_identity_ref = identity['id']
            elif identity:
                self.gap('jira_identity', 'CLI email cannot be matched to native /myself account; CLI evidence remains provisional')
            if not self.packet['identities']['jira'].get('account_id'):
                self.gap('jira_identity', 'acli auth status has no native accountId; import /myself for audited ownership')
            if not self.captured('jira_inventory'):
                data, raw = self.search('assignee = currentUser() ORDER BY key')
                self.add('jira', site, 'jira_inventory', 'assigned', data, schema='acli-search-json-v1', raw_bytes=raw,
                         identity_ref=self.cli_jira_identity_ref, replace_incomplete=True)
            for role, clause in JIRA_ROLES.items():
                if self.captured('jira_context', role):
                    continue
                query = clause + ' AND statusCategory != Done AND (assignee != currentUser() OR assignee IS EMPTY) ORDER BY key'
                try:
                    data, raw = self.search(query)
                    self.add('jira', site, 'jira_context', role, data, identity_ref=self.cli_jira_identity_ref,
                             pagination={'terminated': True, 'query': query}, schema='acli-search-json-v1', raw_bytes=raw, replace_incomplete=True)
                except ValueError as e:
                    self.gap('jira_context:' + role, e)
        except ValueError as e:
            self.gap('jira_inventory', e)

    def captured(self, kind, resource=None, site=None):
        """The first complete source of this kind, at this resource and site when given, or None."""
        return next((s for s in self.packet['sources'] if s['complete'] and s['kind'] == kind
                     and resource in (None, s['resource']) and site in (None, s['site'])), None)

    def search(self, jql):
        return self.read('acli', 'jira', 'workitem', 'search', '--jql', jql, '--fields', 'key,summary,status,assignee', '--json', '--paginate')

    def github(self, host, *args):
        return self.read('gh', 'api', '--hostname', host, '--method', 'GET', *args)

    def native_git(self, host):
        try:
            data, raw = self.github(host, 'user')
            validate_shape('git_identity', data)
            existing_identity = self.captured('git_identity', site=host)
            if existing_identity:
                native = self.data[existing_identity['id']]
                if (native['login'], native['id']) != (data['login'], data['id']):
                    raise ValueError('CLI/connector Git account mismatch')
                identity = existing_identity['id']
            else:
                identity = self.add('git', host, 'git_identity', 'user', data, schema='gh-rest-json-v1', raw_bytes=raw, replace_incomplete=True)
            self.identities()
            self.cli_git_identity_ref = identity
            login = data['login']
        except ValueError as e:
            self.gap('git_identity', e)
            return
        for role in GIT_ROLES:
            if self.captured('git_search', role, host):
                continue
            query = 'is:pr is:open ' + role + ':' + login
            pages = []
            total, complete, page = None, False, 0
            try:
                for page in range(1, 11):
                    result, _ = self.github(host, 'search/issues', '-f', 'q=' + query, '-f', 'per_page=100', '-f', 'page=' + str(page))
                    if not isinstance(result, dict) or not isinstance(result.get('items'), list):
                        raise ValueError('unsupported Git search shape')
                    pages.extend(result['items'])
                    count = result.get('total_count')
                    if type(count) is not int or count < 0 or result.get('incomplete_results'):
                        raise ValueError('Git search incomplete or missing count')
                    if total is not None and total != count:
                        raise ValueError('Git search membership count changed while paging')
                    total = count
                    if len(pages) >= total:
                        complete = len(pages) == total and total <= 1000
                        break
                if not complete:
                    raise ValueError('Git search cap/incomplete coverage; split query through native imports')
            except ValueError as e:
                self.gap('git_search:' + role, e)
            # Partial accessible data remains usable as leads, with failed coverage explicit.
            try:
                self.add('git', host, 'git_search', role, pages, complete, identity_ref=identity,
                         pagination={'terminated': complete, 'pages': page, 'total_count': total, 'query': query}, replace_incomplete=True)
            except ValueError as e:
                self.gap('git_search:' + role, e)

    def inventory(self):
        found = {}
        for s in [s for s in self.packet['sources'] if s['kind'] == 'jira_inventory']:
            for item in rows(self.data[s['id']], s['kind']):
                category = status_category(item)
                if category not in {'new', 'indeterminate', 'done'}:
                    self.gap(item['key'], 'native status category missing; active membership provisional')
                value = {'key': item['key'], 'site': s['site'], 'issue_id': item.get('id'), 'role': 'assigned', 'active': category != 'done'}
                if found.setdefault(item['key'], value) != value:
                    raise ValueError('contradictory inventory membership')
        for s in [s for s in self.packet['sources'] if s['kind'] == 'jira_context']:
            for item in rows(self.data[s['id']], s['kind']):
                member = found.setdefault(item['key'], {'key': item['key'], 'site': s['site'], 'issue_id': item.get('id'), 'role': 'context',
                                                        'active': status_category(item) != 'done'})
                member.setdefault('context_roles', []).append(s['resource'])
        self.packet['inventory'] = list(found.values())

    def enrich(self, keys, offline):
        """Capture each issue, then its comments: from an issue capture that embeds them all, else from the comment list."""
        site = self.packet['identities'].get('jira', {}).get('site', '')
        if not offline:
            self.read_missing('jira_issue', keys, site)
        self.short_comment_lists()
        self.embedded_comments(keys, site, offline)
        if offline:
            self.missing_imports(keys)
        else:
            self.read_missing('jira_comments', keys, site)

    def read_missing(self, kind, keys, site):
        """Read what no complete capture holds yet, four issues at a time."""
        keys = [key for key in keys if not self.captured(kind, key, site)]
        if not site or self.cli_jira_site != site:
            for key in keys:
                self.gap(key + ':' + kind, 'selected Jira site not established by current CLI authentication')
            return
        def read(key):
            if kind == 'jira_issue':
                data, raw = self.read('acli', 'jira', 'workitem', 'view', key, '--fields', '*all', '--json')
            else:
                data, raw = self.read('acli', 'jira', 'workitem', 'comment', 'list', '--key', key, '--json', '--paginate', decode=decode_comments)
            return data, raw, now()
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            for key, reading in [(key, pool.submit(read, key)) for key in keys]:
                try:
                    data, raw, captured_at = reading.result()
                    issue = self.captured('jira_issue', key, site)
                    if kind == 'jira_comments' and issue:
                        all_listed(data, self.data[issue['id']])
                    self.add('jira', site, kind, key, data, raw_bytes=raw, captured_at=captured_at,
                             schema='acli-issue-json-v1' if kind == 'jira_issue' else 'acli-comments-json-stream-v1',
                             identity_ref=self.cli_jira_identity_ref, replace_incomplete=True)
                except ValueError as e:
                    self.gap(key + ':' + kind, e)

    def embedded_comments(self, keys, site, offline):
        """Take comments from complete issue captures, each at its own site, time and reader."""
        for issue in list(self.packet['sources']):
            if issue['kind'] != 'jira_issue' or not issue['complete'] or issue['resource'] not in keys:
                continue
            held = [s for s in self.packet['sources'] if (s['kind'], s['site'], s['resource']) == ('jira_comments', issue['site'], issue['resource'])]
            if offline:
                skip = held  # Even an incomplete import: it may hold comments newer than the issue capture.
            else:
                skip = issue['site'] != site or any(s['complete'] for s in held)
            if skip:
                continue
            try:
                comments = issue_comments(self.data[issue['id']])
                if comment_fidelity(comments) == 'native':
                    self.add('jira', issue['site'], 'jira_comments', issue['resource'], comments, schema='acli-issue-comments-json-v1',
                             captured_at=issue['captured_at'], identity_ref=issue.get('identity_ref'), replace_incomplete=True,
                             raw_bytes=contained_file(self.root, issue['raw_path']).read_bytes())
            except ValueError:
                pass  # Missing, partial or malformed embedded comments: the comment list is read, or offline stays a gap.

    def missing_imports(self, keys):
        """Name each selected issue or comment capture that the imports lack. The same key on another site is another issue."""
        held = {(s['site'], s['kind'], s['resource']) for s in self.packet['sources'] if s['kind'] in {'jira_issue', 'jira_comments'}}
        listed = {i['key']: i['site'] for i in self.packet['inventory'] if i.get('site')}
        for key in keys:
            sites = {site for site, _, resource in held if resource == key} | ({listed[key]} if key in listed else set())
            for site in sorted(sites) or ['']:
                for kind in ['jira_issue', 'jira_comments']:
                    if (site, kind, key) not in held:
                        self.gap(key + ':' + kind, 'selected issue capture unavailable in offline imports')

    def pr(self, resource, host):
        repository, number = resource.split('#')
        try:
            data, raw = self.github(host, 'repos/' + repository + '/pulls/' + number)
            self.add('git', host, 'git_pr', resource, data, schema='gh-rest-json-v1', raw_bytes=raw, identity_ref=self.cli_git_identity_ref, replace_incomplete=True)
            self.gap(resource, 'PR comments/review threads/checks/current target ancestry require complete native enrichment imports')
        except ValueError as e:
            self.gap(resource, e)

    def local(self, roots, plan_roots):
        seen = set()
        plan_roots = list(plan_roots)
        def traversal_error(error):
            self.gap('local:' + str(error.filename), 'local traversal inaccessible: ' + str(error))
        for name in roots:
            root = Path(name).expanduser().resolve()
            candidates = [root]
            self.packet['local'].append({'search_root': str(root), 'maximum_depth': 4, 'excluded_directories': ['.git', 'node_modules', '.venv', '__pycache__']})
            if not root.is_dir():
                self.gap('local:' + str(root), 'local root inaccessible or not a directory')
                continue
            if not (root / '.git').exists():
                for current, directories, files in os.walk(root, followlinks=False, onerror=traversal_error):
                    path = Path(current)
                    depth = len(path.relative_to(root).parts)
                    if '.git' in directories or '.git' in files:
                        candidates.append(path)
                        directories[:] = []
                    else:
                        directories[:] = [d for d in directories if d not in {'.git', 'node_modules', '.venv', '__pycache__'} and not (path / d).is_symlink()]
                        if depth >= 4:
                            if directories:
                                self.gap('local:' + str(root), 'configured depth 4 omits deeper repositories')
                            directories[:] = []
            for path in candidates:
                if path in seen:
                    continue
                if not (path / '.git').exists():
                    continue
                seen.add(path)
                def git(*args):
                    # A repository's own config must not run a command during these reads: core.fsmonitor runs in status, and a
                    # filter driver (with .gitattributes) runs when status hashes a file whose stat data differs from the index.
                    return self.command('git', '-c', 'core.fsmonitor=false', '-C', str(path), *args, config=drivers).decode('utf-8-sig')
                drivers = []
                try:
                    # All key names (--list always exits 0 for a readable repository): a failure must not read as "no filter"
                    named = self.command('git', '-c', 'core.fsmonitor=false', '-C', str(path), 'config', '--name-only', '--list')
                    # fsdecode undoes the fsencode that subprocess applies to the environment: a name that is not UTF-8 reaches git byte for byte
                    for key in sorted(set(re.findall(r'^filter\.(.+)\.(?:clean|smudge|process|required)$',
                                                     os.fsdecode(named).lstrip('\ufeff'), re.M))):
                        drivers += [('filter.%s.clean' % key, ''), ('filter.%s.smudge' % key, ''),
                                    ('filter.%s.process' % key, ''), ('filter.%s.required' % key, 'false')]
                except ValueError as e:
                    self.gap('local:' + str(path), 'repository config unreadable, so its git state was not read: ' + str(e))
                    continue
                try:
                    worktrees = git('worktree', 'list', '--porcelain', '-z')
                    for entry in worktrees.split('\0\0'):
                        fields = entry.split('\0')
                        if not fields[0].startswith('worktree ') or 'bare' in fields:
                            continue
                        worktree = Path(fields[0][len('worktree '):]).resolve()
                        if not worktree.is_dir() or not (worktree / '.git').exists():
                            self.gap('local:' + str(worktree), 'registered worktree inaccessible')
                        elif worktree not in seen and worktree not in candidates:
                            candidates.append(worktree)
                except ValueError as e:
                    self.gap('local:' + str(path), 'registered worktree discovery unavailable: ' + str(e))
                try:
                    remotes = git('remote', '-v')
                    def safe_remote(match):
                        url = urllib.parse.urlsplit(match.group(0))
                        return urllib.parse.urlunsplit((url.scheme, url.netloc.rsplit('@', 1)[-1], url.path, '', ''))
                    remotes = re.sub(r'[A-Za-z][A-Za-z0-9+.-]*://[^\s]+', safe_remote, remotes)
                    remotes = re.sub(r'[^\s@/:]+@([^\s:]+):', r'<user>@\1:', remotes)
                    state = git('status', '--porcelain=v1', '--ignore-submodules=all')
                    branches = git('branch', '--format=%(refname:short)')
                    self.packet['local'].append({'path': str(path), 'remotes': remotes, 'dirty': state, 'branches': branches.splitlines()})
                    if (path / 'plans').is_dir():
                        plan_roots.append(str(path / 'plans'))
                except ValueError as e:
                    self.gap('local:' + str(path), e)
        for name in set(plan_roots):
            root = Path(name).expanduser().resolve()
            if not root.is_dir():
                self.gap('plans:' + str(root), 'plan root inaccessible')
                continue
            for current, directories, files in os.walk(root, followlinks=False, onerror=traversal_error):
                directories[:] = [d for d in directories if not (Path(current) / d).is_symlink()]
                for filename in files:
                    path = Path(current) / filename
                    if path.suffix != '.md' or path.is_symlink():
                        continue
                    try:
                        text = path.read_text(encoding='utf-8', errors='replace')
                    except OSError as e:
                        self.gap('plans:' + str(path), 'plan read inaccessible: ' + str(e))
                        continue
                    keys = sorted(set(re.findall(r'\b[A-Z][A-Z0-9_]*-[1-9][0-9]*\b', text)))
                    if keys:
                        self.packet['leads'].append({'path': str(path), 'candidate_keys': keys, 'verified': False})

    def finish(self):
        known, unbound = {s['id'] for s in self.packet['sources']}, {}
        for s in self.packet['sources']:
            if needs_reader(s) and s.get('identity_ref') not in known:
                unbound.setdefault(s['service'], []).append(s['id'])
        if unbound:  # One summary gap, not one per source, so real coverage gaps stay visible; check() reports each source.
            self.gap('native_identity', 'native authenticated account identity unavailable for ' + ', '.join(
                f"{len(ids)} {service} source{'s' if len(ids) > 1 else ''} (first: {ids[0]})" for service, ids in sorted(unbound.items())))
        self.packet['collected_at'] = now()
        save_json(self.root / 'packet.json', self.packet)
        return 2 if self.packet['gaps'] else 0


def check_sources(root, packet, require, provisional):
    """The saved sources and their values, by ID, each checked against its raw file and the account that read it."""
    sources, data = {}, {}
    resources = {}
    for s in packet.get('sources', []):
        try:
            require(s.get('id') not in sources, 'duplicate source id')
            path = contained_file(root, s['raw_path'])
            require(hashlib.sha256(path.read_bytes()).hexdigest() == s['sha256'], 'raw evidence hash mismatch: ' + s['id'])
            value = read_source(path, s)
            validate_shape(s['kind'], value)
            for error in source_errors(s, value):
                require(False, error)
            require(all(s.get(k) for k in ['service', 'site', 'resource', 'schema', 'captured_at']), 'missing native source provenance')
            require(source_fingerprint(value, s) == s['fingerprint'], 'source fingerprint mismatch: ' + s['id'])
            resource_key = (s['service'], s['site'], s['kind'], s['resource'])
            require(resource_key not in resources or resources[resource_key] == s['fingerprint'], 'contradictory duplicate native resource')
            resources[resource_key] = s['fingerprint']
            sources[s['id']], data[s['id']] = s, value
        except (KeyError, ValueError, OSError) as e:
            require(False, 'invalid source: ' + str(e))
    for s in sources.values():
        if s['kind'] in {'jira_identity', 'git_identity'}:
            native = data[s['id']]
            if not s.get('complete'):
                provisional.append('incomplete native identity: ' + s['id'])
            elif s['kind'] == 'jira_identity':
                expected = packet.get('identities', {}).get('jira', {})
                require((expected.get('account_id'), expected.get('site')) == (native['accountId'], s['site']), 'packet/native Jira identity mismatch')
            else:
                expected = packet.get('identities', {}).get('github', {})
                require((expected.get('login'), expected.get('host')) == (native['login'], s['site']), 'packet/native Git identity mismatch')
        # An artifact's reader is never a Jira/Git account, and whether a public artifact really is public is for reviewers.
        if not needs_reader(s):
            continue
        identity = sources.get(s.get('identity_ref'))
        require(not s.get('identity_ref') or identity is not None, 'dangling authenticated identity reference')
        if identity:
            require(is_reader_of(identity, s), 'mixed authenticated identity/site')
        else:
            provisional.append('missing native identity: ' + s['id'])
    return sources, data


def check_inventory(packet, sources, data, require, provisional):
    """The issue keys that need a decision, once the inventory is shown to match the native one."""
    inventory = packet.get('inventory', [])
    require(len({i['key'] for i in inventory}) == len(inventory), 'duplicate inventory key')
    assigned = [i for i in inventory if i.get('role') in {'assigned', 'specialist'}]
    captures = [s for s in sources.values() if s['kind'] == 'jira_inventory']
    native = {item['key']: (s['site'], status_category(item)) for s in captures for item in rows(data[s['id']], s['kind'])}
    if captures:
        require(set(native) == {i['key'] for i in assigned}, 'inventory omits/adds assigned native members')
        for item in assigned:
            if item['key'] in native:
                site, category = native[item['key']]
                require(item.get('site') == site, 'inventory site differs from native query')
                if category in {'new', 'indeterminate', 'done'}:
                    require(item.get('active') == (category != 'done'), 'inventory active category differs from native query')
                else:
                    provisional.append('unknown native assigned status category: ' + item['key'])
                    require(item.get('active') is True, 'unknown assigned status category cannot exclude decision accounting')
    require(all(i.get('role') in {'assigned', 'context', 'specialist'} for i in inventory), 'unsupported inventory role')
    def scope_keys(field, label, allow_empty=False):
        keys = packet.get('scope', {}).get(field, [])
        valid = (isinstance(keys, list) and (allow_empty or bool(keys))
                 and all(isinstance(key, str) and KEY.fullmatch(key) for key in keys))
        require(valid, label + ' scope must be a list of valid issue keys' if allow_empty
                else label + ' scope must be a nonempty list of valid issue keys')
        if not valid:
            return set()
        require(len(set(keys)) == len(keys), 'duplicate ' + label + ' scope key')
        require(set(keys) <= {i['key'] for i in inventory}, label + ' scope key outside inventory')
        return set(keys)

    required_decisions = {i['key'] for i in assigned if i.get('active')}
    if 'triage_keys' in packet.get('scope', {}):
        required_decisions = scope_keys('triage_keys', 'triage')
    return required_decisions, scope_keys('selected_context_keys', 'context', allow_empty=True)


def check_operation(draft, fields, comments, metadata, audited, require):
    """Check the native request a draft would send against the saved issue, comments and operation metadata."""
    request = draft.get('request', {})
    kind = draft.get('kind')
    if kind == 'fields':
        changes = request.get('fields', {})
        require(bool(changes) and set(request) == {'fields'}, 'invalid fields request')
        for field, value in changes.items():
            require(field in {'summary', 'description'} or field.startswith('customfield_'), 'unsupported field mutation: ' + field)
            require(field in fields, 'field missing from native baseline: ' + field)
            require(value != fields.get(field), 'no-op field mutation: ' + field)
            fieldmeta = ((metadata.get('editmeta') or {}).get('fields') or {}).get(field) or {}
            if field == 'summary':
                require(isinstance(value, str) and bool(value.strip()), 'invalid summary')
            elif field == 'description' or field.startswith('customfield_'):
                require(valid_adf(value), 'only native ADF description/link changes supported')
                old = fields.get(field)
                require(adf_links(old) <= adf_links(value), 'existing content link removed')
                schema = fieldmeta.get('schema', {})
                textarea = schema.get('type') == 'string' and schema.get('custom') == 'com.atlassian.jira.plugin.system.customfieldtypes:textarea'
                if old in (None, ''):
                    old = {'type': 'doc', 'version': 1, 'content': []}
                    require(field == 'description' or textarea and 'set' in fieldmeta.get('operations', []),
                            'empty custom ADF field requires editable native textarea metadata')
                if audited and field != 'description':
                    require(valid_adf(fields.get(field)) or textarea, 'custom field lacks native ADF/textarea support')
                try:  # The agent declares exactly which nodes change, so everything else is shown to be preserved.
                    require(patched_adf(old, draft.get('adf_changes', {}).get(field)) == value, 'ADF diff exceeds declared exact patches')
                except ValueError as e:
                    require(False, str(e))
                except (LookupError, TypeError) as e:
                    require(False, 'invalid ADF patch: ' + str(e))
            if audited:
                require('set' in fieldmeta.get('operations', []), 'field not editable in native metadata')
        for field in draft.get('preserved_fields', []):
            require(field not in changes, 'preserved field included in mutation')
        permission = 'EDIT_ISSUES'
    elif kind == 'comment':
        require(set(request) <= {'body', 'visibility'} and valid_adf(request.get('body')), 'invalid native comment request')
        visibility = request.get('visibility')
        valid_visibility = visibility is None or (
            isinstance(visibility, dict) and visibility.get('type') in ('group', 'role')
            and ('value' not in visibility or isinstance(visibility['value'], str))
            and (visibility.get('identifier') is None or isinstance(visibility['identifier'], str))
            and any(isinstance(visibility.get(k), str) and bool(visibility[k].strip())
                    for k in ['value', 'identifier']))
        require(valid_visibility, 'invalid native comment visibility')
        require(bool(adf_text(request.get('body')).strip() or adf_links(request.get('body'))), 'empty native comment')
        require(not any(c.get('body') == request.get('body') and same_visibility(c.get('visibility'), visibility) for c in comments), 'exact duplicate comment')
        if audited:
            require('comment_visibility' in metadata and request.get('visibility') == metadata['comment_visibility'].get('requested'), 'unverified comment visibility policy')
        permission = 'ADD_COMMENTS'
    elif kind == 'transition':
        require(set(request) <= {'transition', 'fields'} and isinstance(request.get('transition'), dict), 'invalid transition request')
        require(set(request.get('fields', {})) <= {'resolution'}, 'unexpected transition fields')
        transitions = metadata.get('transitions', [])
        if isinstance(transitions, dict):
            transitions = transitions.get('transitions', [])
        transition = next((t for t in transitions if t.get('id') == request.get('transition', {}).get('id')), None)
        if audited:
            require(transition is not None, 'transition not in current native metadata')
        if transition:
            specs = transition.get('fields', {})
            resolution = request.get('fields', {}).get('resolution')
            same_status = (fields.get('status') or {}).get('id') == transition.get('to', {}).get('id')
            same_resolution = not resolution or (isinstance(resolution, dict) and (fields.get('resolution') or {}).get('id') == resolution.get('id'))
            require(not (same_status and same_resolution), 'no-op workflow transition')
            require(all(k in request.get('fields', {}) for k, v in specs.items() if v.get('required')), 'missing required transition field')
            if specs.get('resolution', {}).get('required') or transition.get('to', {}).get('statusCategory', {}).get('key') == 'done':
                require(isinstance(resolution, dict) and bool(resolution.get('id')), 'required/terminal transition lacks explicit resolution')
            if resolution:
                require(isinstance(resolution, dict) and any(v.get('id') == resolution.get('id') for v in specs.get('resolution', {}).get('allowedValues', [])), 'resolution not in current allowed values')
        permission = 'TRANSITION_ISSUES'
    else:
        require(False, 'unsupported operation kind')
        permission = ''
    if audited:
        permissions = metadata.get('permissions', {})
        permissions = permissions.get('permissions', permissions)
        require(permissions.get(permission, {}).get('havePermission') is True, 'native operation permission missing')


def check_reviews(draft, reviews, sources, refresh, require):
    """An audited draft needs two independent accepting reviews of this exact revision, and a final refresh."""
    inputs = {i: sources[i] for i in draft.get('decision_inputs', []) if i in sources}
    accepting = []
    for r in [r for r in reviews if r.get('draft_id') == draft.get('id')]:
        fingerprints = r.get('evidence_fingerprints', {})
        current = r.get('draft_hash') == draft.get('hash') and all(fingerprints.get(i) == s['fingerprint'] for i, s in inputs.items())
        current = current and all(i in sources and h == sources[i]['fingerprint'] for i, h in fingerprints.items())
        if not current:
            continue
        valid = r.get('context_mode') == 'history_free' and r.get('verdict') == 'accept' and isinstance(r.get('execution_id'), str) and bool(r['execution_id'].strip()) and r['execution_id'] == r['execution_id'].strip()
        require(r.get('verdict') not in {'hold', 'revise'}, 'unresolved material reviewer objection')
        if valid:
            accepting.append(r)
    pairs = [(e, p) for e in accepting if e.get('lens') == 'evidence' and e.get('reviewer_id')
             for p in accepting if p.get('lens') == 'preservation' and p.get('reviewer_id')
             and e['reviewer_id'] != p['reviewer_id']]
    require(bool(pairs), 'two independent revision-bound accepting reviews required')
    require(any(e['execution_id'] != p['execution_id'] for e, p in pairs), 'review lenses require distinct actual returned context/execution IDs')
    require(bool(refresh.get('captured_at')), 'missing final refresh cutoff')
    cutoff = timestamp(refresh['captured_at']) if refresh.get('captured_at') else None
    for sid, s in inputs.items():
        if s['kind'] in MUTABLE:
            require(sid in refresh.get('source_ids', []) and refresh.get('fingerprints', {}).get(sid) == s['fingerprint'], 'missing/stale decision-input final refresh: ' + sid)
            require(cutoff is not None and cutoff >= timestamp(s['captured_at']), 'refresh cutoff predates decision-input capture')


def check(directory):
    root = Path(directory).resolve()
    errors, provisional = [], []
    def require(condition, message):
        if not condition:
            errors.append(message)
    packet = load_json(root / 'packet.json')
    require(type(packet.get('schema_version')) is int and packet['schema_version'] == VERSION, 'unsupported packet schema')
    gaps = packet.get('gaps') or []
    for g in gaps if isinstance(gaps, list) else [gaps]:
        named = isinstance(g, dict) and isinstance(g.get('source'), str) and isinstance(g.get('reason'), str)
        # A hand-edited gap of another shape is shown as it is, without losing the rest of the report.
        provisional.append('collection gap: ' + (g['source'] + ': ' + g['reason'] if named else json.dumps(g)))
    sources, data = check_sources(root, packet, require, provisional)
    required_decisions, context_keys = check_inventory(packet, sources, data, require, provisional)
    inventory, scope = packet.get('inventory', []), packet.get('scope', {})
    authored = [root / name for name in ['decisions.json', 'drafts.json', 'reviews.json']]
    decisions, drafts, reviews = (load_json(path) if path.exists() else [] for path in authored)
    if not all(isinstance(value, list) for value in (decisions, drafts, reviews)):
        raise ValueError('decision/draft/review files must be lists')
    if authored[0].exists() or drafts:
        require(len({d['key'] for d in decisions}) == len(decisions), 'duplicate decision key')
        require(required_decisions <= {d['key'] for d in decisions},
                'missing scoped triage decision' if scope.get('triage_keys') is not None else 'missing active assigned decision')
    else:
        provisional.append('collection only; deep triage not yet recorded')
    allowed_dispositions = {'no_change', 'candidate', 'held', 'needs_decision', 'specialist'}
    for decision in decisions:
        require(decision.get('key') in {i['key'] for i in inventory}, 'orphan decision outside inventory')
        role = next((i.get('role') for i in inventory if i['key'] == decision.get('key')), None)
        if role == 'specialist':
            require(decision.get('disposition') == 'specialist' and not decision.get('draft_ids'), 'specialist work cannot enter generic draft batch')
        require(decision.get('disposition') in allowed_dispositions, 'invalid disposition')
        require(bool(decision.get('reason')), 'missing decision reason')
        require(all(i in sources for i in decision.get('evidence', [])), 'unknown decision evidence')
    valid_drafts = []
    for index, draft in enumerate(drafts):
        if (not isinstance(draft, dict) or not isinstance(draft.get('id'), str) or not draft['id'].strip()
                or not isinstance(draft.get('key'), str) or not isinstance(draft.get('kind'), str)):
            require(False, f'malformed draft at index {index}')
            continue
        valid_drafts.append(draft)
    drafts = valid_drafts
    require(len({d['id'] for d in drafts}) == len(drafts), 'duplicate draft id')
    def check_draft(draft):
        ident, key = draft['id'], draft.get('key')
        if 'triage_keys' in scope:
            require(key in required_decisions, 'draft outside declared triage scope')
        audited = draft.get('ready', 'provisional') == 'audited'
        if audited:
            user_request = scope.get('user_request')
            require(isinstance(user_request, str) and bool(user_request.strip()), 'audited draft lacks recorded user request')
        if audited or 'scope_hash' in draft:
            require(draft.get('scope_hash') == canonical_hash(scope), 'draft user scope changed since review')
        decision = next((d for d in decisions if d['key'] == key), None)
        require(decision is not None and decision.get('disposition') == 'candidate' and ident in decision.get('draft_ids', []), 'orphan/noncandidate draft: ' + ident)
        require(draft.get('hash') == canonical_hash({k: v for k, v in draft.items() if k != 'hash'}), 'draft hash mismatch: ' + ident)
        inputs = draft.get('decision_inputs', [])
        used = [sources[i] for i in inputs if i in sources]
        require(bool(inputs) and all(i in sources for i in inputs), 'missing/unknown decision inputs: ' + ident)
        require(set(draft.get('evidence', [])) <= set(inputs), 'draft evidence missing from decision inputs')
        if decision is not None:
            require(set(decision.get('evidence', [])) <= set(inputs), 'candidate decision evidence missing from decision inputs')
        baseline = draft.get('baseline', {})
        issue_id, comment_id, metadata_id = (baseline.get(k) for k in ['issue', 'comments', 'metadata'])
        require({issue_id, comment_id} <= set(inputs), 'native issue/comments baseline missing from decision inputs')
        if audited:
            require(metadata_id in inputs, 'native operation metadata missing from decision inputs')
            require(all(s['identity_ref'] in inputs for s in used if s.get('identity_ref')), 'native reader identity missing from decision inputs')
        for sid, kind in [(issue_id, 'jira_issue'), (comment_id, 'jira_comments')]:
            require(sid in sources and sources[sid]['kind'] == kind and sources[sid]['resource'] == key, 'missing/wrong draft baseline ' + kind)
        if issue_id not in data or comment_id not in data:
            return
        fields = data[issue_id]['fields']
        for sid in [comment_id, metadata_id]:
            if sid in sources:
                require(sources[sid]['site'] == sources[issue_id]['site'] and sources[sid].get('identity_ref') == sources[issue_id].get('identity_ref'), 'cross-site/account draft baseline')
        owner = (fields.get('assignee') or {}).get('accountId')
        identity = packet.get('identities', {}).get('jira', {})
        in_scope = key in context_keys
        owned = bool(identity.get('account_id')) and owner == identity['account_id']
        if audited:
            require(owned or in_scope, 'audited draft lacks ownership/explicit context scope')
            require(all(s.get('complete') for s in used), 'audited draft has incomplete evidence')
            require(all(s.get('identity_ref') in sources for s in used if needs_reader(s)), 'audited draft lacks authenticated source identity')
            require(all(sources[s['identity_ref']].get('complete') for s in used if s.get('identity_ref') in sources), 'audited draft relies on incomplete identity')
            all_listed(data[comment_id], data[issue_id])
            require(comment_fidelity(data[comment_id]) == 'native', 'audited operation requires complete native comment ADF/authors/visibility, not rendered CLI projection')
            require(metadata_id in sources and sources[metadata_id]['kind'] == 'jira_metadata' and sources[metadata_id]['resource'] == key, 'audited draft lacks native metadata')
        elif not owned and not in_scope:
            provisional.append('unverified ownership/scope: ' + ident)
        check_operation(draft, fields, rows(data[comment_id], 'jira_comments'), data.get(metadata_id, {}), audited, require)
        if audited:
            check_reviews(draft, reviews, sources, packet.get('refresh', {}), require)
    for draft in drafts:
        try:
            check_draft(draft)
        except (ValueError, LookupError, TypeError, AttributeError) as e:  # Hand-written: keep the rest of the report.
            require(False, 'malformed draft, or review or refresh of it: ' + str(draft['id']) + ': ' + str(e))
    for decision in decisions:
        for ident in decision.get('draft_ids', []):
            require(any(d.get('id') == ident and d.get('key') == decision['key'] for d in drafts), 'orphan decision draft reference')
    targets = [(d.get('key'), d.get('kind')) for d in drafts]
    require(len(targets) == len(set(targets)), 'conflicting/uncombined operations on same issue')
    return {'valid': not errors, 'errors': errors, 'provisional': sorted(set(provisional)),
            'audited_drafts': [d['id'] for d in drafts if d.get('ready') == 'audited'] if not errors else [],
            'freshness': 'saved evidence cutoff only; no live reads'}


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='command', required=True)
    c = sub.add_parser('collect', help='collect read-only evidence into a private run directory')
    default = Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local/state'))) / 'personal-jira-triage' / (dt.datetime.now().strftime('%Y%m%dT%H%M%S') + '-' + os.urandom(4).hex())
    c.add_argument('--run-dir', default=str(default),
                   help='new private packet directory (default: $XDG_STATE_HOME/personal-jira-triage/<timestamp>)')
    c.add_argument('--imports', help='manifest of captured connector evidence (see references/evidence.md)')
    c.add_argument('--offline', action='store_true', help='read Jira and PRs only from --imports (local Git discovery still runs)')
    helps = {'issue': 'triage only this Jira key (repeatable); without it, all active assigned work',
             'pr': 'also capture this PR URL (repeatable)',
             'root': 'local repository search root, searched 4 levels deep (repeatable; default: the working directory)',
             'plan-root': 'directory of Markdown plans scanned for issue keys (repeatable)'}
    for arg, text in helps.items():
        c.add_argument('--' + arg, action='append', default=[], help=text)
    c.add_argument('--github-host', default='github.com', help='Git host for gh reads (default: github.com)')
    c.add_argument('--timeout', type=float, default=30, help='seconds per native command (default: 30)')
    ck = sub.add_parser('check', help='validate a saved packet offline')
    ck.add_argument('packet_dir', help='absolute path of a collected packet directory')
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == 'check':
            report = check(args.packet_dir)
            print(json.dumps(report, indent=2))
            return 0 if report['valid'] else 2
        collector = Collector(args.run_dir, args.timeout)
        prs = {}  # By case-folded name: GitHub ignores case.
        for url in args.pr:
            try:
                resource = pr_resource(url, args.github_host)
                prs.setdefault((args.github_host, resource.casefold()), resource)
            except ValueError as e:
                collector.gap(url, e)
        if args.imports:
            fresh_issues, fresh_prs = ((), ()) if args.offline else (args.issue, prs)
            collector.imports(args.imports, fresh_issues, fresh_prs)
        if not args.offline:
            collector.native_jira()
            collector.native_git(args.github_host)
        collector.inventory()
        known = {i['key'] for i in collector.packet['inventory']}
        explicit_keys = list(dict.fromkeys(args.issue))
        if explicit_keys:
            collector.packet['scope']['triage_keys'] = explicit_keys
        for key in explicit_keys:
            if not KEY.fullmatch(key):
                raise ValueError('invalid explicit Jira key')
            if key not in known:
                collector.packet['inventory'].append({'key': key, 'role': 'context', 'active': True})
                known.add(key)
        selected = explicit_keys or [i['key'] for i in collector.packet['inventory'] if i.get('active') and i.get('role') in {'assigned', 'specialist'}]
        collector.enrich(selected, args.offline)
        imported = {(s['site'], s['resource'].casefold()) for s in collector.packet['sources'] if s['kind'] == 'git_pr' and s['complete']}
        for name, resource in prs.items():
            if not args.offline:
                collector.pr(resource, args.github_host)
            elif name not in imported:
                collector.gap(resource, 'selected PR complete capture unavailable in offline imports')
        collector.local(args.root or [str(Path.cwd())], args.plan_root)
        if not collector.captured('jira_inventory'):
            collector.gap('jira_inventory', 'complete assigned inventory unavailable')
        for role in JIRA_ROLES:
            if not collector.captured('jira_context', role):
                collector.gap('jira_context:' + role, 'active contextual role discovery not completely captured')
        for role in GIT_ROLES:
            if not collector.captured('git_search', role):
                collector.gap('git_search:' + role, 'open Git role discovery not completely captured')
        code = collector.finish()
        print(json.dumps({'packet_dir': str(collector.root), 'inventory_count': len(collector.packet['inventory']), 'gaps': collector.packet['gaps']}, indent=2))
        return code
    except (ValueError, KeyError, OSError, TypeError, AttributeError, IndexError, RecursionError) as e:
        print(json.dumps({'valid': False, 'errors': [str(e)]}), file=sys.stderr)
        # A failed collect exits 1 so callers can tell it from exit 2, an incomplete but usable packet.
        return 1 if args.command == 'collect' else 2


if __name__ == '__main__':
    sys.exit(main())
