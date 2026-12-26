"""Anonymous JSON reads of public GitLab and Jira API pages: no cookie, login or credential file is used."""

from http.client import HTTPException
from pathlib import Path
import ssl
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from evidence import decode_json, require


MAX_BODY = 20 * 1024 * 1024


class PublicReadError(Exception):
    """Why a page could not be read; status is None if the server did not answer or its answer stalled."""

    def __init__(self, reason, status=None):
        super().__init__(reason)
        self.reason, self.status = reason, status


class SameApiRedirect(HTTPRedirectHandler):
    """Follow a redirect only within the API that was asked: same HTTPS host, same first two path parts."""

    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        original, target = urlsplit(req.full_url), urlsplit(newurl)
        if (target.scheme != 'https' or target.hostname != original.hostname or target.port not in {None, 443}
                or target.username is not None or target.password is not None or target.fragment
                or target.path.split('/')[:3] != original.path.split('/')[:3]):
            raise PublicReadError('unsafe_redirect', code)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def read_public(url, timeout=20):
    """(JSON object, the URL that answered); anything else raises PublicReadError."""
    request = Request(url, headers={'Accept': 'application/json', 'User-Agent': 'work-summary'}, method='GET')
    status = None
    try:
        context = ssl.create_default_context()
        # Some Python distributions use a separate CA store from the host OS.
        for bundle in ('/etc/pki/tls/certs/ca-bundle.crt', '/etc/ssl/certs/ca-certificates.crt'):
            if Path(bundle).is_file():
                context.load_verify_locations(cafile=bundle)
        with build_opener(SameApiRedirect(), HTTPSHandler(context=context)).open(request, timeout=timeout) as response:
            status = response.status
            raw = response.read(MAX_BODY + 1)
            final = response.url
    except HTTPError as error:
        raise PublicReadError('http_error', error.code) from error
    except HTTPException as error:
        raise PublicReadError('transport_error', status) from error
    except OSError as error:
        raise PublicReadError('transport_error') from error
    if len(raw) > MAX_BODY:
        raise PublicReadError('response_size_limit', status)
    try:
        value = decode_json(raw.decode('utf-8'))
        require(isinstance(value, dict), 'Invalid public JSON object')
    except (ValueError, TypeError) as error:
        raise PublicReadError('invalid_json', status) from error
    return value, final
