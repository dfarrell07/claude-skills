"""Shared by the tests: made-up evidence in the shape the collector saves, and a private Git home."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SITE = 'jira.example.test'
REPOSITORY_SETTINGS = ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY',
                       'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_CONFIG', 'GIT_CONFIG_PARAMETERS', 'GIT_CONFIG_COUNT')


def pull(number, author='me', merged_at=None, repo='org/repo', **fields):
    return {'repo': repo, 'number': number, 'url': f'https://github.com/{repo}/pull/{number}', 'title': f'Change {number}',
            'body': '', 'state': 'merged' if merged_at else 'open', 'author_login': author, 'merged_at': merged_at,
            'closed_at': merged_at, 'created_at': '2026-10-01T00:00:00Z', 'updated_at': '2026-10-12T00:00:00Z', **fields}


def event(item, action, at, **fields):
    """The user's own action on a GitHub item."""
    return {'item_url': item['url'], 'repo': item['repo'], 'number': item['number'], 'actor': 'me', 'action': action,
            'at': at, 'url': item['url'], 'id': item['number'], 'body': '', **fields}


def ticket(key, title='Native ticket', fields=None, **values):
    """A Jira ticket whose detail read returned these fields."""
    return {'key': key, 'url': f'https://{SITE}/browse/{key}', 'title': title, 'status': 'Active',
            'status_category': 'indeterminate', 'sensitive': False, 'roles': [], 'detail': {'fields': fields or {}}, **values}


def commit(sha, message, day=11, **fields):
    at = f'2026-10-{day}T00:00:00Z'
    return {'hash': sha * 40, 'message': message, 'author_name': 'Me', 'author_email': 'me@example.test',
            'authored_at': at, 'committed_at': at, **fields}


def checkout(path, *origins, host='github.com'):
    """A local repository's entry; each origin is an owner/name."""
    return {'path': path, 'identities': ['me@example.test'],
            'remotes': [{'host': host, 'repo': repo, 'name': 'origin'} for repo in origins]}


def capture(prs=(), context_prs=(), activity=(), tickets=(), repositories=(), commits=None,
            since_at='2026-10-09T00:00:00Z', to_at='2026-10-16T00:00:00Z'):
    """A week in which every source answered."""
    return {
        'metadata': {'since_at': since_at, 'to_at': to_at, 'github_user': 'me', 'github_host': 'github.com',
                     'github_status': 'ok', 'local_status': 'ok', 'warnings': [], 'repositories': list(repositories)},
        'github': {'prs': list(prs), 'issues': [], 'context_prs': list(context_prs), 'context_issues': [],
                   'activity': list(activity)},
        'jira': {'metadata': {'status': 'ok', 'site': SITE}, 'issues': list(tickets), 'activity': []},
        'gitlab': {'items': [], 'metadata': {}},
        'commits': commits or {},
    }


class GitSandbox(unittest.TestCase):
    """Repositories under a temporary home, out of reach of this computer's Git settings."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='work-summary-test.')
        self.addCleanup(temporary.cleanup)
        # macOS exposes temporary directories through a symlink; the collector reports real paths.
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.env = {**{key: value for key, value in os.environ.items() if key not in REPOSITORY_SETTINGS},
                    'HOME': str(self.home), 'GIT_CONFIG_NOSYSTEM': '1',
                    'GIT_CONFIG_GLOBAL': str(self.home / '.gitconfig')}

    def isolate_collector(self):
        """Run the collector's own Git calls, made in this process, in the sandbox too."""
        import evidence
        environment = patch.dict(evidence.GIT_ENV, {**self.env, 'GIT_TERMINAL_PROMPT': '0', 'GIT_NO_LAZY_FETCH': '1',
                                                    'GIT_ALLOW_PROTOCOL': ''}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def git(self, repo, *args, **env):
        return subprocess.run(['git', '--no-optional-locks', '-C', str(repo), *args], env={**self.env, **env},
                              check=True, capture_output=True, text=True).stdout.strip()

    def repo(self, path, message='Initial', email='me@example.test', init=()):
        """A repository with one commit; a relative path is under the home directory."""
        path = self.home / path
        path.mkdir(parents=True)
        self.git(path, 'init', '-q', '--initial-branch=main', *init)
        self.git(path, 'config', 'user.name', 'Test User')
        self.git(path, 'config', 'user.email', email)
        self.git(path, 'commit', '--allow-empty', '-qm', message)
        return path
