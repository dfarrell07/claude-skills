"""Preserve explicit cross-source references without inferring delivery or ownership."""

import re
from urllib.parse import quote, urlsplit

from evidence import HOST, is_pr_url

KEY = re.compile(r'(?<![A-Za-z0-9_])([A-Z][A-Z0-9_]*-[1-9][0-9]*)(?![A-Za-z0-9_]|\.[0-9])', re.I)
NON_JIRA = {'CVE', 'GHSA', 'RFC', 'ISO'}
# A backslash never appears unescaped in a URL; JSON-escaped text ("\\n") would otherwise join two.
URL = re.compile(r'https?://[^\s<>"\[\]()\\]+')
MARKDOWN_LINK = re.compile(r'\[[^\]\n]*\]\((https?://[^\s<>"()]+)\)')
UUID = re.compile(r'(?<![0-9a-f])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?![0-9a-f])', re.I)
# A link may point into the PR (/files, /commits/...) or the MR (/diffs, /pipelines);
# GitLab project paths allow only [A-Za-z0-9_.-].
GITHUB_PR = re.compile(r'(/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*)(?:/.*)?')
GITLAB_MR = re.compile(r'(/(?:[A-Za-z0-9_.-]+/){2,}-/merge_requests/[1-9][0-9]*)(?:/.*)?')


def urls(text):
    """Each URL in text with trailing punctuation stripped, as (original, parts); bad authorities skipped."""
    for match in URL.finditer(text or ''):
        # Markdown emphasis around a link is not part of it; GitHub trims the same characters.
        original = match.group().rstrip('.,;:!?`\'’”*_~')
        try:
            parts = urlsplit(original)
            # Accessing port also rejects invalid and out-of-range authorities.
            if parts.port is not None and not 1 <= parts.port <= 65535:
                continue
        except ValueError:
            continue
        yield original, parts


def code_urls(text, github_host=None):
    """HTTPS GitHub PR (on the configured host) and GitLab MR links: (provider, url, original)."""
    for original, parts in urls(text):
        if (parts.scheme != 'https' or not HOST.fullmatch(parts.netloc) or parts.username or parts.password
                or any(part in {'.', '..'} for part in parts.path.split('/'))):
            continue
        pull, request = GITHUB_PR.fullmatch(parts.path), GITLAB_MR.fullmatch(parts.path)
        if github_host and parts.netloc.casefold() == github_host.casefold() and pull:
            yield 'github', 'https://' + parts.netloc.lower() + pull.group(1), original
        elif request:
            yield 'gitlab', 'https://' + parts.netloc.lower() + request.group(1), original


def jira_strings(value, sensitive=False):
    """Every string in a Jira value as (text, sensitive); a restricted object marks what it contains.

    Wiki markup separates link text from the URL with '|', so it becomes a space.
    """
    if isinstance(value, str):
        yield value.replace('|', ' '), sensitive
    elif isinstance(value, dict):
        fields = value.get('fields')
        for scope in [value] + ([fields] if isinstance(fields, dict) else []):
            labels = scope.get('labels')
            sensitive = sensitive or bool(scope.get('security') or scope.get('visibility')) or (
                isinstance(labels, list) and any(isinstance(label, str) and (
                    'security' in label.casefold() or label.upper().startswith('CVE-')) for label in labels))
        for child in value.values():
            yield from jira_strings(child, sensitive)
    elif isinstance(value, list):
        for child in value:
            yield from jira_strings(child, sensitive)


def _url_keys(text, site, confirmed=False):
    """An explicit authority is stronger evidence than a project-name heuristic."""
    explicit = set()
    for _, parts in urls(text):
        key = parts.path.removeprefix('/browse/')
        if (site and parts.netloc.casefold() == site.casefold()
                and (not confirmed or parts.scheme == 'https')
                and parts.path.startswith('/browse/') and KEY.fullmatch(key)):
            explicit.add(key.upper())
    return explicit


def _key_mentions(text, site, confirmed):
    """Separate discovery syntax from stronger native reference evidence."""
    text = text or ''
    explicit = _url_keys(text, site, confirmed)
    bare = UUID.sub(' ', URL.sub(' ', MARKDOWN_LINK.sub(' ', text)))
    for match in KEY.finditer(bare):
        key = match.group(1)
        # A numeric continuation belongs to the original identifier, such as
        # GO-2026-6354 or product-5-0; its truncated prefix is not a ticket lead.
        if (re.match(r'[.-][0-9]', bare[match.end():])
                or (confirmed and key != key.upper())):
            continue
        explicit.add(key.upper())
    return explicit


def confirmed_keys(text, site):
    """Accept native browse URLs or conventional uppercase ticket references."""
    return _key_mentions(text, site, confirmed=True)


def discovery_keys(text, site):
    """Keep broad ticket leads while recognizing explicit native URL authorities."""
    explicit = _url_keys(text, site)
    mentions = _key_mentions(text, site, confirmed=False)
    return {key for key in mentions
            if key.rsplit('-', 1)[0].upper() not in NON_JIRA or key in explicit}


def pr_identity(url):
    """GitHub treats owner and repository names case-insensitively."""
    parts = urlsplit(url)
    return parts.netloc.casefold(), parts.path.casefold()


def issue_links(issue, provider, github_host=None):
    """The GitHub PRs (on github_host) or GitLab MRs a ticket's own fields and comments name, and where."""
    fields = (issue.get('detail') or {}).get('fields', {})
    sources = [('description', '', fields.get('description'), issue['sensitive'], {}),
               ('issue_link', '', fields.get('issuelinks'), issue['sensitive'], {})]
    sources += [('custom_field', '', value, issue['sensitive'], {'field_id': field_id})
                for field_id, value in fields.items() if re.fullmatch(r'customfield_[1-9][0-9]*', field_id)]
    native = fields.get('comment')
    comments = native.get('comments') if isinstance(native, dict) else None
    # A comment without an author object may be a restricted projection: keep its links private.
    sources += [('comment', '?focusedCommentId=' + quote(comment['id'], safe=''), comment.get('body'),
                 issue['sensitive'] or bool(comment.get('visibility')) or not isinstance(comment.get('author'), dict), {})
                for comment in (comments if isinstance(comments, list) else [])
                if isinstance(comment, dict) and isinstance(comment.get('id'), str) and comment['id']]
    links = {}
    for proof, place, value, sensitive, extra in sources:
        for text, private in jira_strings(value, sensitive):
            for found, url, _ in code_urls(text, github_host):
                if found == provider:
                    links[url, proof, place, private, extra.get('field_id', '')] = {
                        'url': url, 'proof': proof, 'evidence_url': issue['url'] + place, 'sensitive': private, **extra}
    return [links[key] for key in sorted(links)]


def named_tickets(text, jira, proof, evidence_url):
    """(key, relation) for each captured ticket the text names; a moved ticket keeps the key that was written."""
    issues = {issue['key']: issue for issue in jira.get('issues', [])}
    for written in sorted(confirmed_keys(text, jira.get('metadata', {}).get('site'))):
        key = jira.get('key_aliases', {}).get(written, written)
        if key in issues:
            yield key, {'proof': proof, 'evidence_url': evidence_url, 'sensitive': issues[key]['sensitive'],
                        **({} if key == written else {'source_key': written})}


def github_items(github):
    return [item for bucket in ('prs', 'issues', 'context_prs', 'context_issues') for item in github.get(bucket, [])]


def associate_work(jira, github):
    """Link tickets and PRs both ways, each pair by the strongest place that names it."""
    issues = {issue['key']: issue for issue in jira['issues']}
    items = github_items(github)
    canonical = {pr_identity(item['url']): item['url'] for item in reversed(items) if is_pr_url(item['url'])}
    ranks = {'github_title_key': 0, 'custom_field': 1, 'github_body_key': 2}
    relations = {}

    def relate(key, url, relation):
        current = relations.setdefault((key, url), relation)
        if ranks.get(relation['proof'], len(ranks)) < ranks.get(current['proof'], len(ranks)):
            relations[key, url] = relation

    for issue in issues.values():
        for link in issue_links(issue, 'github', jira.get('metadata', {}).get('github_host', 'github.com')):
            relate(issue['key'], canonical.get(pr_identity(link['url']), link['url']), link)
    texts = [(item['url'], item.get(field), 'github_' + field + '_key', item['url'])
             for item in items if is_pr_url(item['url']) for field in ('title', 'body')]
    texts += [(comment['item_url'], comment['body'], 'github_comment_key', comment['url'])
              for comment in github.get('reference_comments', []) if is_pr_url(comment['item_url'])]
    for url, text, proof, evidence_url in texts:
        for key, relation in named_tickets(text, jira, proof, evidence_url):
            relate(key, url, relation)
    for item in items:
        item['jira_links'] = [{**relations[key, url], 'key': key, 'url': issues[key]['url']}
                              for key, url in sorted(relations) if url == item['url']]
    for issue in issues.values():
        issue['pr_links'] = [{**relations[key, url], 'url': url} for key, url in sorted(relations) if key == issue['key']]
        issue['review_links'] = issue_links(issue, 'gitlab')


def associate_gitlab(jira, gitlab):
    urls = {issue['key']: issue['url'] for issue in jira.get('issues', [])}
    for item in gitlab.get('items', []):
        links = {}
        for field in ('title', 'description'):
            for key, relation in named_tickets(item['source'].get(field), jira, 'gitlab_' + field + '_key', item['url']):
                links.setdefault(key, {**relation, 'key': key, 'url': urls[key]})
        item['jira_links'] = [links[key] for key in sorted(links)]


def direct_urls(topic):
    """The GitHub, Jira and GitLab URLs a topic cites itself."""
    return list(dict.fromkeys(cited['url'] for field in ('items', 'jira', 'merge_requests')
                              for cited in topic.get(field, [])))


def work_urls(data, topic):
    """Every URL a topic may show: tickets, then changes, that it cites or that a cited one links to."""
    tickets = {issue['key']: issue for issue in data.get('jira', {}).get('issues', [])}
    changes = {item['url']: item for item in data.get('gitlab', {}).get('items', []) + github_items(data['github'])[::-1]}
    ticket_urls, change_urls, context_urls = set(), set(), set()
    for cited in topic.get('jira', []):
        ticket = tickets[cited['key']]
        ticket_urls.add(ticket['url'])
        change_urls.update(link['url'] for link in ticket.get('pr_links', []))
        context_urls.update(link['url'] for link in ticket.get('review_links', []))
    for cited in topic.get('items', []) + topic.get('merge_requests', []):
        change_urls.add(cited['url'])
        for relation in changes[cited['url']].get('jira_links', []):
            if relation['key'] in tickets:
                ticket_urls.add(tickets[relation['key']]['url'])
                context_urls.update(link['url'] for link in tickets[relation['key']].get('review_links', []))
    return sorted(ticket_urls) + sorted(change_urls - ticket_urls) + sorted(context_urls - ticket_urls - change_urls)
