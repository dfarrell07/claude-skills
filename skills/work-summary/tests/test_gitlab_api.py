"""Anonymous GitLab MR detail reads and verified-email identity binding."""

from contextlib import redirect_stderr
import copy
import io
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import gitlab_api as api  # noqa: E402
from public_http import PublicReadError  # noqa: E402

HOST = 'gitlab.example.test'
WEB = 'https://' + HOST + '/group/project/-/merge_requests/7'
DETAIL = 'https://' + HOST + '/api/v4/projects/group%2Fproject/merge_requests/7'


def mr(number=7, repo='group/project', user=41, email='own@example.test'):
    return {'id': number + 100, 'iid': number, 'project_id': 12,
            'web_url': f'https://{HOST}/{repo}/-/merge_requests/{number}', 'title': 'MR work',
            'description': 'Implements NET-5.', 'state': 'opened',
            'created_at': '2026-10-10T00:00:00Z', 'updated_at': '2026-10-12T00:00:00Z',
            'author': {'id': user, 'username': 'someone', 'public_email': email}}


def response(url, source, answered_by=None):
    return copy.deepcopy(source), answered_by or url


class GitLabApiTest(unittest.TestCase):
    def test_only_native_account_aliases_can_supply_public_identity_bridge(self):
        from gitlab_api import verified_aliases
        self.assertEqual(verified_aliases({'author_aliases': [
            {'email': 'own@example.test', 'source': 'authenticated_github_profile'},
            {'email': 'guessed@example.test', 'source': 'configured_git_email'},
            {'email': 'historical@example.test', 'source': 'github_commit_account'}]}),
            ['historical@example.test', 'own@example.test'])

    def collect(self, read, urls=(WEB,), emails=('own@example.test',), trusted=None):
        calls, warnings = [], []

        def transport(url):
            calls.append(url)
            return read(url)
        result = api.collect_gitlab(list(urls), warnings.append, verified_emails=emails, read=transport,
                                    trusted_hosts=trusted)
        return result, calls, warnings

    def test_detail_and_verified_public_email_bind_the_author(self):
        result, calls, warnings = self.collect(lambda url: response(url, mr()))
        self.assertEqual(calls, [DETAIL])
        self.assertEqual([item['url'] for item in result['items']], [WEB])
        self.assertEqual(result['metadata']['identities'],
                         [{'host': HOST, 'user_id': 41, 'matched_email': 'own@example.test'}])
        self.assertEqual(result['metadata']['status'], 'ok')
        self.assertEqual(warnings, [])

    def test_foreign_email_is_not_bound_and_hidden_email_needs_a_user_lookup(self):
        result, calls, _ = self.collect(lambda url: response(url, mr(email='other@example.test')))
        self.assertEqual(result['metadata']['identities'], [])
        self.assertEqual(calls, [DETAIL])

        def read(url):
            if url.endswith('/users/41'):
                return response(url, {'id': 41, 'public_email': 'own@example.test'})
            return response(url, mr(email=None))
        result, calls, _ = self.collect(read)
        self.assertEqual(calls, [DETAIL, f'https://{HOST}/api/v4/users/41'])
        self.assertEqual(len(result['metadata']['identities']), 1)

    def test_a_failed_identity_lookup_makes_the_read_partial(self):
        def read(url):
            if url.endswith('/users/41'):
                raise PublicReadError('transport_error')
            return response(url, mr(email=None))
        result, calls, warnings = self.collect(read)
        self.assertEqual(calls, [DETAIL, f'https://{HOST}/api/v4/users/41'])
        self.assertEqual([item['url'] for item in result['items']], [WEB])
        self.assertEqual(result['metadata']['identities'], [])
        self.assertEqual(result['metadata']['failures'],
                         [{'url': f'https://{HOST}/api/v4/users/41', 'reason': 'transport_error'}])
        self.assertEqual(result['metadata']['status'], 'partial')
        self.assertTrue(warnings)

    def test_a_failure_reason_is_one_bounded_line(self):
        def read(url):
            raise ValueError('bad\n' + 'x' * 500)
        result, _, _ = self.collect(read)
        reason = result['metadata']['failures'][0]['reason']
        self.assertNotIn('\n', reason)
        self.assertEqual(len(reason), 200)

    def test_a_mismatched_identity_response_makes_the_read_partial(self):
        def read(url):
            if url.endswith('/users/41'):
                return response(url, {'id': 99, 'public_email': 'own@example.test'})
            return response(url, mr(email=None))
        result, _, _ = self.collect(read)
        self.assertEqual(result['metadata']['identities'], [])
        self.assertEqual(result['metadata']['status'], 'partial')

    def test_unconfigured_host_is_never_contacted(self):
        result, calls, _ = self.collect(lambda url: self.fail('no read expected'), trusted={'gitlab.com'})
        self.assertEqual(calls, [])
        self.assertEqual(result['metadata']['failures'], [{'url': WEB, 'reason': 'unconfigured_gitlab_host'}])

    def test_unreachable_host_is_read_once(self):
        def unreachable(url):
            raise PublicReadError('transport_error')
        other = 'https://' + HOST + '/group/project/-/merge_requests/8'
        result, calls, warnings = self.collect(unreachable, urls=(WEB, other))
        self.assertEqual(len(calls), 1)
        self.assertEqual(result['items'], [])
        self.assertEqual(len(result['metadata']['failures']), 2)
        self.assertEqual(result['metadata']['status'], 'partial')
        self.assertTrue(warnings)

    def test_a_name_is_looked_up_here_only_when_no_proxy_does_it(self):
        proxy = {'https': 'http://proxy.example.test:3128'}
        for proxies, bypassed, looked_up in (({}, False, 1), (proxy, False, 0), (proxy, True, 1)):
            with self.subTest(proxies=proxies, bypassed=bypassed), \
                    patch.object(api, 'getproxies', return_value=proxies), \
                    patch.object(api, 'proxy_bypass', return_value=bypassed), \
                    patch.object(api, 'resolve') as resolve, \
                    patch.object(api, 'read_public', side_effect=lambda url: response(url, mr())):
                result = api.collect_gitlab([WEB], self.fail)
                self.assertEqual(resolve.call_count, looked_up)
                self.assertEqual([item['url'] for item in result['items']], [WEB])

    def test_a_name_no_host_can_have_fails_quietly(self):
        with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(PublicReadError):
            api.resolve('a' * 64 + '.example.test')
        self.assertEqual(stderr.getvalue(), '')

    def test_stalled_name_lookup_is_bounded(self):
        started = time.monotonic()
        with patch.object(api.socket, 'getaddrinfo', side_effect=lambda *args: time.sleep(3)):
            with self.assertRaises(PublicReadError):
                api.resolve(HOST, timeout=0.2)
        self.assertLess(time.monotonic() - started, 2)

    def test_failed_read_keeps_other_mrs(self):
        other = 'https://' + HOST + '/group/project/-/merge_requests/8'

        def read(url):
            if url == DETAIL:
                raise PublicReadError('http_error', 404)
            return response(url, mr(8))
        result, _, _ = self.collect(read, urls=(WEB, other))
        self.assertEqual([item['number'] for item in result['items']], [8])
        self.assertEqual(result['metadata']['failures'][0]['reason'], 'http_404')

    def test_a_response_cut_short_keeps_other_mrs(self):
        other = 'https://' + HOST + '/group/project/-/merge_requests/8'

        def read(url):
            if url == DETAIL:
                raise PublicReadError('transport_error', 200)
            return response(url, mr(8))
        result, _, _ = self.collect(read, urls=(WEB, other))
        self.assertEqual([item['number'] for item in result['items']], [8])
        self.assertEqual(result['metadata']['failures'], [{'url': WEB, 'reason': 'transport_error'}])
        self.assertEqual(result['metadata']['status'], 'partial')

    def test_project_rename_needs_a_redirect_and_identity_must_match(self):
        renamed = mr(repo='group/renamed')
        result, _, _ = self.collect(lambda url: response(url, renamed))
        self.assertEqual(result['items'], [])
        result, _, _ = self.collect(lambda url: response(url, renamed, answered_by=DETAIL.replace('project', 'renamed')))
        self.assertEqual(result['items'][0]['repo'], 'group/renamed')
        result, _, _ = self.collect(lambda url: response(url, mr(number=9)))
        self.assertEqual(result['items'], [])

    def test_unsafe_urls_are_rejected_without_requests(self):
        for url in ('http://' + HOST + '/g/p/-/merge_requests/1', 'https://user:pw@' + HOST + '/g/p/-/merge_requests/1',
                    'https://' + HOST + '/g/p/-/merge_requests/1?x=1', 'https://' + HOST + '/g/../p/-/merge_requests/1'):
            with self.subTest(url=url):
                result, calls, _ = self.collect(lambda url: self.fail('no read expected'), urls=(url,))
                self.assertEqual(calls, [])
                self.assertEqual(len(result['metadata']['failures']), 1)


if __name__ == '__main__':
    unittest.main()
