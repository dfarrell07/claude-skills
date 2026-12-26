"""References are followed one hop from the user's own work and nowhere else."""

from pathlib import Path
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from builders import SITE, pull, ticket  # noqa: E402
from references import follow_references  # noqa: E402

MR = 'https://gitlab.example.test/group/project/-/merge_requests/5'


class FollowReferencesTest(unittest.TestCase):
    def run_follow(self, github, jira, gitlab_items=()):
        reads = {'tickets': [], 'gitlab': [], 'history': []}

        def read_tickets(keys):
            reads['tickets'].append(list(keys))
            for key in keys:
                if key == 'NET-2':
                    jira['issues'].append(ticket(key, fields={'description': MR}, roles=['referenced_by_github']))

        def read_gitlab(urls):
            reads['gitlab'].append(list(urls))
            return {'items': list(gitlab_items), 'metadata': {}}

        gitlab, summary = follow_references(jira, github, read_tickets, read_gitlab,
                                            lambda tickets: reads['history'].append([t['key'] for t in tickets]))
        return reads, gitlab, summary

    def test_one_hop_from_active_work_reaches_ticket_then_mr(self):
        github = {'prs': [pull(1, body='Fixes NET-2')], 'context_prs': [pull(9, body='Old OLD-1 reference')]}
        jira = {'metadata': {'site': SITE}, 'issues': [], 'activity': []}
        mr = {'url': MR, 'host': 'gitlab.example.test', 'source': {'title': 'MR', 'description': 'See NET-3'}}
        reads, gitlab, summary = self.run_follow(github, jira, [mr])
        self.assertEqual(reads['tickets'], [['NET-2'], ['NET-3']])
        self.assertEqual(reads['gitlab'], [[MR]])
        self.assertEqual(reads['history'], [['NET-2']])
        self.assertEqual(summary['jira_keys'], ['NET-2', 'NET-3'])
        self.assertNotIn('OLD-1', summary['jira_keys'])

    def test_role_only_tickets_and_inactive_items_are_not_crawled(self):
        github = {'context_prs': [pull(9, 'other', body='NET-7')]}
        jira = {'metadata': {'site': SITE}, 'activity': [],
                'issues': [ticket('NET-8', fields={'description': MR}, roles=['watcher']), ticket('NET-9', roles=['updated_by'])]}
        reads, _, summary = self.run_follow(github, jira)
        self.assertEqual(reads['tickets'], [])
        self.assertEqual(reads['gitlab'], [[]])
        self.assertEqual(reads['history'], [['NET-9']])
        self.assertEqual(summary['gitlab_urls'], [])

    def test_failed_updated_by_search_falls_back_to_recently_updated_tickets(self):
        jira = {'metadata': {'site': SITE, 'coverage': {'updated_by': {'status': 'partial'}}}, 'activity': [],
                'issues': [ticket('NET-8', roles=['watcher', 'recent']), ticket('NET-9', roles=['watcher'])]}
        reads, _, _ = self.run_follow({}, jira)
        self.assertEqual(reads['history'], [['NET-8']])

    def test_comments_on_active_items_count_but_other_items_do_not(self):
        github = {'prs': [pull(1)], 'context_prs': [pull(9, 'other')],
                  'reference_comments': [
                      {'item_url': 'https://github.com/org/repo/pull/1', 'body': 'Tracked in NET-4'},
                      {'item_url': 'https://github.com/org/repo/pull/9', 'body': 'Tracked in NET-5'}]}
        jira = {'metadata': {'site': SITE}, 'issues': [], 'activity': []}
        reads, _, _ = self.run_follow(github, jira)
        self.assertEqual(reads['tickets'], [['NET-4']])


if __name__ == '__main__':
    unittest.main()
