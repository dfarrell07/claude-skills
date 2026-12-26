#!/usr/bin/env python3
"""Offline tests for workflow-authorship.sh with a stand-in for gh."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'workflow-authorship.sh'
GH = '''#!/bin/sh
for last; do :; done
case "$*" in
  *o/none/contents*) echo 'gh: Not Found (HTTP 404)' >&2; exit 1;;
  *contents*) printf 'ci.yml\\nold.yml\\nempty.yml\\n';;
  *path=ci.yml*) jq -c "$last" "$PAGES";;
  *path=old.yml*) echo '["ANA"]';;
  *path=empty.yml*) echo '[]';;
esac
'''


class WorkflowAuthorship(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        (self.dir / 'gh').write_text(GH)
        (self.dir / 'gh').chmod(0o755)
        pages = [['Ana', 'bob', None, 'dependabot[bot]', 'CI-robot'], ['ana', 'bob']]  # newest first
        (self.dir / 'pages').write_text('\n'.join(json.dumps(
            [{'author': login and {'login': login}} for login in page]) for page in pages))

    def run_for(self, *args, bots=''):
        env = dict(os.environ, PATH=f'{self.dir}:{os.environ["PATH"]}', BOTS=bots, PAGES=str(self.dir / 'pages'))
        return subprocess.run(['bash', str(SCRIPT), *args], env=env, text=True, capture_output=True)

    def test_counts_every_page_and_leaves_out_bots_and_unlinked_commits(self):
        done = self.run_for('Ana', 'o/r', 'o/none', bots='ci-robot other')
        self.assertEqual((done.returncode, done.stderr), (0, ''))
        self.assertEqual(done.stdout, (
            'o/r workflows=3 oldest_path_author=1 human_file_changes=5 user_file_changes=3 unlinked=1\n'
            'o/none workflows=0 oldest_path_author=0 human_file_changes=0 user_file_changes=0 unlinked=0\n'
            'total workflows=3 oldest_path_author=1 human_file_changes=5 user_file_changes=3 unlinked=1\n'))
        self.assertIn('oldest_path_author=1 human_file_changes=6 user_file_changes=2',
                      self.run_for('bob', 'o/r').stdout)

    def test_a_failed_read_is_no_count(self):
        (self.dir / 'pages').write_text('not JSON')
        done = self.run_for('ana', 'o/r')
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn('total', done.stdout)


if __name__ == '__main__':
    unittest.main()
