"""Anonymous reads never carry a login, leave the API they were sent to, or trust an unverified server."""

from contextlib import nullcontext
from email.message import Message
from http.client import HTTPResponse
import io
from pathlib import Path
import ssl
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import public_http  # noqa: E402

BASE = 'https://tenant.atlassian.net'
URL = BASE + '/rest/api/3/issue/1/changelog?maxResults=100&startAt=0'


class PublicHttpTest(unittest.TestCase):
    def test_redirects_never_leave_the_api_that_was_asked(self):
        handler = public_http.SameApiRedirect()
        request = Request(URL)
        page = '/rest/api/3/x'
        for target in ('http://tenant.atlassian.net' + page, 'https://foreign.test' + page,
                       'https://user:secret@tenant.atlassian.net' + page, 'https://user@tenant.atlassian.net' + page,
                       'https://:secret@tenant.atlassian.net' + page, BASE + page + '#part', BASE + ':8443' + page,
                       BASE + '/login?next=x', BASE + '/rest/other/3/x'):
            with self.subTest(target=target):
                with self.assertRaises(public_http.PublicReadError):
                    handler.redirect_request(request, None, 302, '', {}, target)
        for target in (BASE + page, BASE + ':443' + page):
            with self.subTest(target=target):
                self.assertEqual(handler.redirect_request(request, None, 302, '', {}, target).full_url, target)

    def test_reader_is_anonymous_verified_tls_and_rejects_non_json(self):
        class Response:
            status, url = 200, URL

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, maximum):
                return b'not json'

        with patch.object(public_http, 'build_opener') as build:
            build.return_value.open.return_value = Response()
            with self.assertRaises(public_http.PublicReadError) as caught:
                public_http.read_public(URL)
            request = build.return_value.open.call_args.args[0]
            self.assertEqual(request.get_method(), 'GET')
            self.assertNotIn('Authorization', dict(request.header_items()))
            self.assertNotIn('Cookie', dict(request.header_items()))
            self.assertIsInstance(build.call_args.args[0], public_http.SameApiRedirect)
            self.assertEqual(build.return_value.open.call_args.kwargs, {'timeout': 20})
            context = build.call_args.args[1]._context
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual((caught.exception.reason, caught.exception.status), ('invalid_json', 200))
        for body, reason in ((b'[1]', 'invalid_json'), (b'{"a": "' + b'x' * 64 + b'"}', 'response_size_limit')):
            with self.subTest(reason=reason), patch.object(public_http, 'MAX_BODY', 32), \
                    patch.object(public_http, 'build_opener') as build:
                Response.read = lambda self, maximum, body=body: body[:maximum]
                build.return_value.open.return_value = Response()
                with self.assertRaises(public_http.PublicReadError) as caught:
                    public_http.read_public(URL)
                self.assertEqual(caught.exception.reason, reason)
        with patch.object(public_http, 'build_opener') as build:
            build.return_value.open.side_effect = OSError('unreachable')
            with self.assertRaises(public_http.PublicReadError) as caught:
                public_http.read_public(URL)
        self.assertEqual((caught.exception.reason, caught.exception.status), ('transport_error', None))

    def test_a_response_cut_short_is_a_transport_error(self):
        class Connection:
            def makefile(self, *args):
                return io.BytesIO(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n40\r\n{"startAt": 0')

        cut = HTTPResponse(Connection())
        cut.begin()
        with patch.object(public_http, 'build_opener') as build:
            build.return_value.open.return_value = cut
            with self.assertRaises(public_http.PublicReadError) as caught:
                public_http.read_public(URL)
        self.assertEqual((caught.exception.reason, caught.exception.status), ('transport_error', 200))

    def test_a_host_that_stalls_halfway_reads_as_unreachable(self):
        stalled = Mock(status=200, read=Mock(side_effect=TimeoutError('timed out')))
        with patch.object(public_http, 'build_opener') as build:
            build.return_value.open.return_value = nullcontext(stalled)
            with self.assertRaises(public_http.PublicReadError) as caught:
                public_http.read_public(URL)
        self.assertEqual((caught.exception.reason, caught.exception.status), ('transport_error', None))

    def test_reader_http_error_keeps_status(self):
        headers = Message()
        headers['Content-Type'] = 'application/json'
        error = HTTPError(URL, 404, 'Missing', headers, io.BytesIO(b'{"error":"private"}'))
        with patch.object(public_http, 'build_opener') as build:
            build.return_value.open.side_effect = error
            with self.assertRaises(public_http.PublicReadError) as caught:
                public_http.read_public(error.url)
        self.assertEqual((caught.exception.reason, caught.exception.status), ('http_error', 404))

    def test_a_good_answer_comes_with_the_address_that_gave_it(self):
        answer = io.BytesIO(b'{"id": 1}')
        answer.status, answer.url = 200, URL + '&moved=1'
        with patch.object(public_http, 'build_opener') as build:
            build.return_value.open.return_value = answer
            self.assertEqual(public_http.read_public(URL), ({'id': 1}, URL + '&moved=1'))


if __name__ == '__main__':
    unittest.main()
