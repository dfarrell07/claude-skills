"""The user's GitHub items, found by role, and their own events on them."""

from collections import deque
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
from urllib.parse import urlsplit

from evidence import LIMIT, PAGE_SIZE, REPO, UTC, integer, is_pr_url, iso, require, timestamp


ERRORS = (subprocess.SubprocessError, OSError, ValueError, TypeError, KeyError, AttributeError)
MAX_LIST_PAGES = 100
ACTIVITY_WORKERS = 4
MAX_SEARCH_REQUESTS = 128
# How the page URL of a comment or review ends, before its ID.
FRAGMENTS = {'issue_comment': '#issuecomment-', 'review_comment': '#discussion_r', 'review': '#pullrequestreview-'}


def same_url(left, right):
    """GitHub answers with one owner/repository in different letter case."""
    return isinstance(left, str) and left.casefold() == right.casefold()


def rest_item(row, kind, host):
    """One search row as the capture keeps it; a row that contradicts itself is refused."""
    is_pr = 'pull_request' in row
    require(is_pr == (kind == 'prs'), 'Wrong GitHub item kind')
    url, number, author = row['html_url'], row['number'], (row.get('user') or {}).get('login')
    repo = '/'.join(urlsplit(url).path.split('/')[1:3])
    require(REPO.fullmatch(repo) and not {'.', '..'} & set(repo.split('/')), 'Invalid GitHub repository')
    require(integer(number, 1) and url == f"https://{host}/{repo}/{'pull' if is_pr else 'issues'}/{number}",
            'GitHub citation does not match repository, number, and host')
    merged = row['pull_request']['merged_at'] if is_pr else None
    item = {'repo': repo, 'number': number, 'title': row['title'], 'state': 'merged' if merged else row['state'],
            'url': url, 'body': '' if row.get('body') is None else row['body'], 'created_at': row['created_at'],
            'updated_at': row['updated_at'], 'closed_at': row['closed_at'], 'merged_at': merged,
            'draft': row.get('draft', False), 'author_login': author}
    require(isinstance(item['title'], str) and isinstance(item['body'], str) and type(item['draft']) is bool
            and (author is None or isinstance(author, str) and author), 'Invalid GitHub item fields')
    require(item['state'] in {'open', 'closed', 'merged'} and bool(merged) == (item['state'] == 'merged')
            and bool(item['closed_at']) == (item['state'] != 'open'), 'GitHub state and timestamps disagree')
    updated = timestamp(item['updated_at'])
    require(timestamp(item['created_at']) <= updated
            and all(item[field] is None or timestamp(item[field]) <= updated for field in ('closed_at', 'merged_at')),
            'Inconsistent GitHub timestamps')
    return item


class Github:
    def __init__(self, api, host, login, start, end, warn, bound_creation=False):
        self.api, self.host, self.login = api, host, login
        self.start, self.end, self.warn = start, end, warn
        # Explicit windows (quarters, years) skip items created after the window:
        # they cannot hold activity inside it, and on old windows they dominate.
        self.created_until = end.replace(microsecond=0) if bound_creation else None
        self.coverage = {}

    def problem(self, key, message):
        info = self.coverage.setdefault(key, {'status': 'ok', 'pages': 0, 'count': 0})
        info['status'] = 'partial'
        self.warn(f'GitHub {key}: {message}')

    def listing(self, endpoint, key, report=None):
        info = self.coverage.setdefault(key, {'status': 'ok', 'pages': 0, 'count': 0})
        result, fingerprints = [], set()
        page = 1
        while page <= MAX_LIST_PAGES:
            try:
                rows = self.api('--method', 'GET', endpoint, '-F', 'per_page=100', '-F', f'page={page}')
                require(isinstance(rows, list) and len(rows) <= PAGE_SIZE, 'Malformed GitHub list page')
                fingerprint = json.dumps(rows, sort_keys=True)
                require(not rows or fingerprint not in fingerprints, 'Repeated GitHub page')
                fingerprints.add(fingerprint)
                result.extend(rows)
                info['pages'] += 1
                info['count'] = len(result)
                if len(rows) < PAGE_SIZE:
                    break
                page += 1
            except ERRORS:
                (report or self.problem)(key, 'read failed or paging did not terminate; retained earlier pages')
                break
        else:
            (report or self.problem)(key, 'list reached the 10,000-row safety cap; coverage is incomplete')
        return result

    def search(self, query, key, kind, created_until=None):
        """Recover capped inventories with bounded native creation-time partitions.

        Keep the original query intact: an upper updated cutoff would hide old
        personal activity on items subsequently updated by somebody else.
        Creation timestamps are immutable, and native rows validate every slice.
        With created_until, the root query and every partition stop at that time.
        """
        base = query
        if created_until is not None:
            query = f'{base} created:<={iso(created_until)}'
        info = self.coverage.setdefault(key, {'status': 'ok', 'pages': 0, 'count': 0,
                                             'query': query, 'incomplete_results': False})
        found, seen = [], set()
        requests = 0
        observed = datetime.now(UTC).replace(microsecond=0)
        if created_until is not None:
            observed = min(observed, created_until)
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        info['partition_observed_at'] = iso(observed)

        def read(search_query, lower=None, upper=None):
            nonlocal requests
            record = {'query': search_query, 'pages': 0, 'count': 0,
                      'status': 'ok', 'incomplete_results': False}
            if lower is not None:
                record.update(since_at=iso(lower), to_at=iso(upper))
                info.setdefault('created_partitions', []).append(record)
            local_seen, first_total, capped, in_bounds = set(), None, False, True
            for page in range(1, LIMIT // PAGE_SIZE + 1):
                if requests >= MAX_SEARCH_REQUESTS:
                    record['status'] = 'partial'
                    self.problem(key, 'search stopped at its request cap; results may be incomplete')
                    return record, True, False
                requests += 1
                try:
                    response = self.api('--method', 'GET', 'search/issues', '-f', 'q=' + search_query,
                                        '-f', 'sort=updated', '-f', 'order=desc', '-F', 'per_page=100', '-F', f'page={page}')
                    require(isinstance(response, dict) and integer(response.get('total_count'))
                            and type(response.get('incomplete_results')) is bool and isinstance(response.get('items'), list)
                            and len(response['items']) <= PAGE_SIZE, 'Malformed GitHub search')
                    total = response['total_count']
                    record['pages'] += 1
                    info['pages'] += 1
                    record['total_count'] = total
                    if lower is None:
                        info['total_count'] = total
                    if first_total is not None and total != first_total:
                        record['status'] = 'partial'
                        self.problem(key, 'result count changed during collection')
                    first_total = total if first_total is None else first_total
                    record['incomplete_results'] |= response['incomplete_results']
                    info['incomplete_results'] |= response['incomplete_results']
                    capped |= response['incomplete_results'] or total > LIMIT
                    for row in response['items']:
                        try:
                            item = rest_item(row, kind, self.host)
                            identity = (self.host.casefold(), item['repo'].casefold(), item['number'])
                            require(identity not in local_seen, 'Duplicate item during paging')
                            local_seen.add(identity)
                            if lower is not None and not lower <= timestamp(item['created_at']) <= upper:
                                in_bounds = False
                                record['status'] = 'partial'
                            if identity not in seen:
                                seen.add(identity)
                                found.append(item)
                        except ERRORS:
                            record['status'] = 'partial'
                            self.problem(key, 'an invalid/duplicate item was skipped')
                    record['count'] = len(local_seen)
                    info['count'] = len(found)
                    # A capped child needs narrower queries, not another nine
                    # pages of the same truncated inventory.
                    if lower is not None and capped and in_bounds:
                        break
                    expected = min(PAGE_SIZE, max(0, min(total, LIMIT) - (page - 1) * PAGE_SIZE))
                    if len(response['items']) < expected:
                        if capped:
                            break
                        record['status'] = 'partial'
                        self.problem(key, 'server returned fewer rows than its reported count')
                        break
                    if page * PAGE_SIZE >= min(total, LIMIT):
                        if not capped and len(local_seen) != min(total, LIMIT):
                            record['status'] = 'partial'
                            self.problem(key, 'search count disagrees with retained rows')
                        break
                except ERRORS:
                    record['status'] = 'partial'
                    self.problem(key, 'search failed; retained earlier pages')
                    break
            if not in_bounds:
                self.problem(key, 'GitHub ignored a creation-date filter used to split the search; results may be incomplete')
            return record, capped, in_bounds

        root, capped, _ = read(query)
        if not capped:
            return found
        pending = deque([(epoch, observed)])
        while pending and requests < MAX_SEARCH_REQUESTS:
            lower, upper = pending.popleft()
            if lower == upper:
                self.problem(key, 'GitHub reported incomplete results or more than 1,000 results, even for items created within the same second; results may be incomplete')
                continue
            middle = lower + timedelta(seconds=int((upper - lower).total_seconds()) // 2)
            for lo, hi in ((lower, middle), (middle + timedelta(seconds=1), upper)):
                partition = base + ' created:' + iso(lo) + '..' + iso(hi)
                record, overflow, in_bounds = read(partition, lo, hi)
                if overflow and in_bounds:
                    record['partitioned'] = True
                    pending.append((lo, hi))
                elif overflow:
                    self.problem(key, 'part of the split search could not be finished; results may be incomplete')
        if pending:
            self.problem(key, 'search stopped at its request cap; results may be incomplete')
        if len(found) != root.get('total_count', 0):
            self.problem(key, 'split search found a different number of results than the full search; results may be incomplete')
        return found

    def own(self, item):
        return (item.get('author_login') or '').casefold() == self.login.casefold()

    def touched(self, item):
        return any(item[field] and self.start <= timestamp(item[field]) <= self.end
                   for field in ('created_at', 'updated_at', 'merged_at', 'closed_at'))

    def discover(self, github):
        """Search the user's PRs, reviews, comments and open work, then read their activity.

        Items the user authored and touched in the window are primary work; the rest is
        context. Search dates only select candidates: native event times decide credit.
        """
        github.update(prs=[], issues=[], context_prs=[], context_issues=[], activity=[])
        since = iso(self.start.replace(microsecond=0))
        specifications = [
            ('open_authored_prs', 'prs', f'is:pr author:{self.login} is:open'),
            ('open_assigned_prs', 'prs', f'is:pr assignee:{self.login} is:open'),
            ('requested_reviews', 'prs', f'is:pr review-requested:{self.login} is:open'),
            ('recent_authored_prs', 'prs', f'is:pr author:{self.login} updated:>={since}'),
            ('recent_reviews', 'prs', f'is:pr reviewed-by:{self.login} updated:>={since}'),
            ('recent_comments', 'prs', f'is:pr commenter:{self.login} updated:>={since}'),
            ('recent_involvement', 'prs', f'is:pr involves:{self.login} updated:>={since}'),
            ('open_authored_issues', 'issues', f'is:issue author:{self.login} is:open'),
            ('open_assigned_issues', 'issues', f'is:issue assignee:{self.login} is:open'),
            ('recent_issue_involvement', 'issues', f'is:issue involves:{self.login} updated:>={since}'),
        ]
        items = {}
        for key, kind, query in specifications:
            bound = self.created_until if key.startswith('recent_') else None
            try:
                rows = self.search(query, key, kind, bound)
            except Exception as error:  # noqa: BLE001 - one search must not discard the others
                self.problem(key, f'search stopped early ({type(error).__name__}); other searches are kept')
                continue
            for item in rows:
                original = items.setdefault(item['url'].casefold(), {**item, 'roles': []})
                if key not in original['roles']:
                    original['roles'].append(key)
        for item in items.values():
            kind = 'prs' if is_pr_url(item['url']) else 'issues'
            github[kind if self.own(item) and self.touched(item) else 'context_' + kind].append(item)
        # PRs found only through involvement, assignment or review requests had no creditable
        # events in a real quarter (0 of 276); their activity reads cost four calls each.
        worked = {'open_authored_prs', 'recent_authored_prs', 'recent_reviews', 'recent_comments'}
        self._inspect_activity(github, [item for item in items.values()
                                        if not is_pr_url(item['url']) or worked & set(item['roles'])])
        return items

    def _inspect_activity(self, github, items):
        """Credit the user's own events in the window, and keep every comment's text to read ticket keys from."""
        jobs = []
        for item in items:
            # New comments, reviews and timeline events all advance updated_at, so an
            # item last updated before the window has no in-window activity to read.
            if timestamp(item['updated_at']) < self.start:
                self.coverage.setdefault('activity_skipped_inactive', {'status': 'ok', 'pages': 0, 'count': 0})['count'] += 1
                continue
            created = timestamp(item['created_at'])
            if self.own(item) and self.start <= created <= self.end:
                github['activity'].append({'item_url': item['url'], 'repo': item['repo'], 'number': item['number'],
                                           'actor': item['author_login'], 'action': 'opened', 'at': iso(created),
                                           'url': item['url'], 'id': item['number'], 'body': ''})
            route = f"repos/{item['repo']}/issues/{item['number']}"
            endpoints = [('issue_comment', route + '/comments'), ('timeline', route + '/timeline')]
            if is_pr_url(item['url']):
                endpoints.extend([('review', f"repos/{item['repo']}/pulls/{item['number']}/reviews"),
                                  ('review_comment', f"repos/{item['repo']}/pulls/{item['number']}/comments")])
            jobs.extend((item, category, endpoint, f"activity:{item['repo']}#{item['number']}:{category}")
                        for category, endpoint in endpoints)

        # Reads are independent and dominated by latency; process results in order afterwards.
        def read(job):
            problems = []
            return self.listing(job[2], job[3], lambda key, message: problems.append((key, message))), problems

        with ThreadPoolExecutor(max_workers=ACTIVITY_WORKERS) as pool:
            listings = list(pool.map(read, jobs))
        texts, credited = {}, {}
        for (item, category, _, key), (events, problems) in zip(jobs, listings):
            for problem in problems:
                self.problem(*problem)
            for event in events:
                if not isinstance(event, dict):
                    self.problem(key, 'an invalid actor event was skipped')
                    continue
                kind = 'review' if category == 'timeline' and event.get('event') == 'reviewed' else category
                if kind in FRAGMENTS:
                    try:
                        text = self._comment_text(item, event, kind)
                        texts.setdefault((text['url'], text['body']), text)
                    except ERRORS:
                        self.problem(key, f"a {'review' if kind == 'review' else 'comment'} GitHub returned was malformed "
                                          'and skipped; discussion coverage is incomplete')
                try:
                    credit = self._own_event(item, event, category)
                    if credit:
                        credited.setdefault(credit[0], credit[1])
                except ERRORS:
                    self.problem(key, 'an invalid actor event was skipped')
        github['activity'].extend(credited.values())
        github['reference_comments'] = list(texts.values())

    def _comment_text(self, item, event, kind):
        """A comment or review body, whoever wrote it: it can name the ticket its item is for."""
        url, body = event.get('html_url'), event.get('body')
        require(integer(event.get('id'), 1) and same_url(url, item['url'] + FRAGMENTS[kind] + str(event['id'])),
                'Comment URL does not identify this item')
        require(body is None or isinstance(body, str), 'Invalid comment body')
        return {'item_url': item['url'], 'url': url, 'body': body or '',
                'author_login': (event.get('user') or {}).get('login')}

    def _own_event(self, item, event, category):
        """(identity, activity row) for the user's own event in the window, else None.

        Comment edits are not credited: who edited, and when, needs a revision history
        read per comment, and an edit is rarely work worth reporting.
        """
        actor = (event.get('actor') or event.get('user') or {}).get('login', '')
        action = event.get('event', category)
        at = event.get('submitted_at' if category == 'review' else 'created_at')
        if (actor.casefold() != self.login.casefold() or at is None
                or category == 'timeline' and action in {'commented', 'reviewed', 'committed'}):
            return None
        when = timestamp(at)
        if not self.start <= when <= self.end:
            return None
        url, event_id = event.get('html_url') or item['url'], event.get('id')
        require(isinstance(url, str) and same_url(url.partition('#')[0], item['url']), 'Invalid event URL')
        require(isinstance(action, str) and action, 'Invalid actor action')
        require(event.get('body') is None or isinstance(event['body'], str), 'Invalid event body')
        # A cross-reference has no ID of its own; the item it came from tells two apart.
        identity = (event['source']['issue']['id'] if event_id is None and action == 'cross-referenced' else event_id)
        require(integer(identity, 1), 'Missing actor event identity')
        return ((item['url'], category, identity, action, when),
                {'item_url': item['url'], 'repo': item['repo'], 'number': item['number'], 'actor': actor,
                 'action': action, 'at': iso(when), 'url': url, 'id': event_id, 'body': event.get('body') or '',
                 **({'review_state': event.get('state')} if category == 'review' else {})})
