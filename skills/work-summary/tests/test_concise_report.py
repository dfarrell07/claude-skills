"""Offline primary-output contract: ranked work bullets and raw source URLs."""

import contextlib
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError

sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import gitlab_api  # noqa: E402
import work_summary as ws  # noqa: E402
from work_links import associate_work  # noqa: E402
from capabilities import empty_local  # noqa: E402
from jira_public_history import PublicReadError, collect_public_history  # noqa: E402


class ConciseReportTest(unittest.TestCase):
    def test_native_own_field_change_supports_tracker_update_without_delivery_claim(self):
        data = self.capture()
        data['github']['prs'] = []
        site = 'jira.example.test'
        native = {'id': '123', 'key': 'TEST-123', 'self': f'https://{site}/rest/api/3/issue/123',
                  'fields': {'summary': 'Prepare release', 'status': {'name': 'Active',
                             'statusCategory': {'key': 'indeterminate'}}}}
        item = {'key': 'TEST-123', 'url': f'https://{site}/browse/TEST-123', 'title': 'Prepare release',
                'roles': ['assigned'], 'sensitive': False, 'status': 'Active',
                'status_category': 'indeterminate', 'source': native}
        jira = {'metadata': {'status': 'ok', 'site': site, 'account_id': 'native-person',
                            'identity_verified': True}, 'issues': [item], 'activity': []}
        def read(url):
            self.assertEqual(url, f'https://{site}/rest/api/3/issue/123/changelog?maxResults=100&startAt=0')
            return {'startAt': 0, 'maxResults': 100, 'isLast': True, 'total': 1, 'values': [{
                        'id': '77', 'created': '2026-01-12T12:00:00Z',
                        'author': {'accountId': 'native-person'},
                        'items': [{'field': 'status', 'fromString': 'New', 'toString': 'Active'}]}]}
        jira['metadata']['public_history'] = ws.collect_public_history(jira, self.fail, reader=read)
        data['jira'] = jira
        ws.validate(data)
        self.assertEqual(ws.render(data), '- Updated tracker: Prepare release\n  - ' + item['url'])
        jira['metadata']['account_id'] = 'another-person'
        self.assertNotIn('Updated tracker', ws.render(data))

    def test_public_gitlab_identity_and_native_creation_support_a_work_bullet(self):
        data = self.capture()
        data['metadata']['author_aliases'] = [{'email': 'own@example.test', 'source': 'authenticated_github_profile'}]
        url = 'https://gitlab.example.test/group/project/-/merge_requests/42'
        native = {'id': 100, 'iid': 42, 'project_id': 99, 'web_url': url,
                  'title': 'Prepare catalog pipeline', 'description': '', 'state': 'opened',
                  'created_at': '2026-01-10T12:00:00Z', 'updated_at': '2026-01-11T12:00:00Z',
                  'merged_at': None, 'closed_at': None, 'user_notes_count': 0,
                  'author': {'id': 7, 'public_email': 'own@example.test', 'username': 'different-provider-name'},
                  'assignees': [], 'reviewers': []}
        def read(request):
            return {'url': request, 'status': 200, 'source': copy.deepcopy(native), 'redirects': []}
        data['gitlab'] = ws.collect_gitlab([url], self.fail, verified_emails=['own@example.test'], read=read)
        ws.validate(data)
        self.assertIn('- Opened: Prepare catalog pipeline\n  - ' + url, ws.render(data))
        enriched = copy.deepcopy(data)
        enriched['analysis'] = {'themes': [{'name': 'Catalog', 'description': 'Prepared the catalog pipeline.',
                                           'items': [], 'merge_requests': [{'url': url}], 'links': [url]}],
                                'in_progress': []}
        self.assertIn('  - ' + url, ws.render(enriched))

    def capture(self):
        item = {'repo':'org/repo', 'number':7, 'url':'https://github.com/org/repo/pull/7',
                'title':'Repair the edge case', 'body':'', 'state':'merged',
                'created_at':'2026-01-10T12:00:00Z', 'updated_at':'2026-01-11T12:00:00Z',
                'closed_at':'2026-01-11T12:00:00Z', 'merged_at':'2026-01-11T12:00:00Z'}
        return {'metadata':{'days':7, 'since_date':'2026-01-08', 'to_date':'2026-01-15',
                'since_at':'2026-01-08T12:00:00Z', 'to_at':'2026-01-15T12:00:00Z',
                'repos_searched':0, 'repos_with_commits':0, 'github_host':'github.com',
                'github_user':'person', 'github_status':'ok', 'local_status':'ok', 'warnings':[]},
                'github':{'prs':[item], 'issues':[]}, 'commits':{}}

    def reference(self, item):
        return {key:item[key] for key in ('repo','number','url')}

    def enrich(self, source, descriptions=('Fix the important behavior',)):
        enriched = copy.deepcopy(source)
        enriched['analysis'] = {'themes':[{'name':'Work', 'description':text,
            'items':[self.reference(source['github']['prs'][0])]} for text in descriptions],
            'in_progress':[]}
        return enriched

    def add_jira(self, data, sensitive=False):
        pr = data['github']['prs'][0]
        issue = {'key':'TEST-123', 'url':'https://jira.example.test/browse/TEST-123',
                 'title':'Native ticket', 'status':'Active', 'status_category':'indeterminate',
                 'roles':['assigned'], 'sensitive':sensitive,
                 'detail':{'fields':{'description':pr['url'], 'comment':{'comments':[]}}}}
        data['jira'] = {'metadata':{'status':'ok', 'site':'jira.example.test'},
                        'issues':[issue], 'activity':[]}
        associate_work(data['jira'],data['github'])
        return issue

    def test_ranked_descriptions_and_raw_paired_urls_are_the_entire_primary_output(self):
        source = self.capture()
        issue = self.add_jira(source)
        enriched = self.enrich(source,('Most important result','Less important follow-up'))
        for theme in enriched['analysis']['themes']:
            theme['links'] = [issue['url'], source['github']['prs'][0]['url']]
        original = copy.deepcopy(enriched)
        report = ws.render(enriched)
        self.assertEqual(report,
            '- Most important result\n  - '+issue['url']+'\n  - '+source['github']['prs'][0]['url']+
            '\n- Less important follow-up\n  - '+issue['url']+'\n  - '+source['github']['prs'][0]['url'])
        self.assertNotIn('# Work Summary',report)
        self.assertNotIn('Activity Stats',report)
        self.assertNotIn('](',report)
        self.assertEqual(enriched,original)

    def test_cli_defaults_to_bullets(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'data.json'
            path.write_text(json.dumps(self.capture()))
            env = {**os.environ,'PYTHONDONTWRITEBYTECODE':'1'}
            command = ['bash',str(SCRIPTS/'render-report.sh'),str(path)]
            brief = subprocess.run(command,text=True,capture_output=True,env=env,check=True).stdout
            self.assertTrue(brief.startswith('- Merged: '))
            self.assertNotIn('##',brief)

    def test_ticket_urls_in_pr_text_or_comments_are_not_selectable_links(self):
        source = self.capture()
        pr = source['github']['prs'][0]
        ticket = 'https://jira.example.test/browse/CONTEXT-9'
        pr['title'] = 'Fix https://jira.example.test/browse/TITLE-3'
        pr['body'] = 'Context ' + ticket
        source['github']['reference_comments'] = [{
            'item_url': pr['url'], 'repo': pr['repo'], 'number': pr['number'], 'kind': 'issue_comment', 'id': 42,
            'node_id': None, 'url': pr['url'] + '#issuecomment-42', 'body': 'See https://jira.example.test/browse/OTHER-1',
            'author_login': 'another-author', 'created_at': '2025-01-01T00:00:00Z', 'updated_at': '2025-01-02T00:00:00Z'}]
        source['jira'] = {'metadata': {'status': 'unavailable', 'site': ''}, 'issues': [], 'activity': []}
        original = copy.deepcopy(source)
        enriched = self.enrich(source)
        theme = enriched['analysis']['themes'][0]
        self.assertEqual(ws.work_urls(source, theme), [pr['url']])
        self.assertEqual(source, original)
        for selected in (ticket, 'https://jira.example.test/browse/TITLE-3', 'https://jira.example.test/browse/OTHER-1'):
            with self.subTest(selected=selected):
                theme['links'] = [selected, pr['url']]
                with self.assertRaisesRegex(ValueError, 'not among this topic'):
                    ws.render(enriched)

    def test_foreign_site_url_never_joins_a_same_key_native_ticket(self):
        source = self.capture()
        issue = self.add_jira(source)
        source['github']['prs'][0]['body'] = 'https://foreign.example/browse/TEST-123'
        enriched = self.enrich(source)
        theme = enriched['analysis']['themes'][0]
        urls = ws.work_urls(source, theme)
        self.assertIn(issue['url'], urls)
        self.assertNotIn('https://foreign.example/browse/TEST-123', urls)
        self.assertEqual(len(source['jira']['issues']), 1)
        pr_url = source['github']['prs'][0]['url']
        theme['links'] = [pr_url, issue['url']]  # the chosen order, not candidate order
        self.assertIn('  - ' + pr_url + '\n  - ' + issue['url'], ws.render(enriched))

    def test_untrusted_descriptions_cannot_create_work_rows_html_or_formatting(self):
        source = self.capture()
        payload='Shipped ~~not~~\n# Forged\n  - https://evil.example <img src=x> [label](javascript:evil)\u202e'
        report=ws.render(self.enrich(source,(payload,)))
        self.assertEqual(len([line for line in report.splitlines() if line.startswith('- ')]),1)
        self.assertNotIn('\n#',report)
        self.assertNotIn(' <img',report)
        self.assertIn(r'\<img',report)
        self.assertIn(r'\[label\](javascript',report)
        self.assertNotIn('\u202e',report)
        self.assertIn(r'\~\~not\~\~',report)
        self.assertNotIn('  - https://evil.example',report)

    def test_authored_descriptions_stay_pasteable(self):
        source=self.capture()
        description='Tuned lease_duration (default 15s) for C++ clients and #123 follow-ups; 3 < 5.'
        report=ws.render(self.enrich(source,(description,)))
        self.assertEqual(report.splitlines()[0],'- '+description)

    def test_sentence_periods_and_versions_remain_plain_in_the_work_list(self):
        source=self.capture()
        description='Updated Kubernetes 1.37.1. Release 0.23.4 remains pending.'
        enriched=self.enrich(source,(description,))
        self.assertEqual(ws.render(enriched).splitlines()[0],'- '+description)

    def test_forged_citations_fail_before_output(self):
        enriched=self.enrich(self.capture())
        enriched['analysis']['themes'][0]['items'][0]['number']=99
        with self.assertRaises(ValueError):
            ws.render(enriched)

    def test_misspelled_analysis_fields_fail_instead_of_dropping_work(self):
        source=self.capture()
        reference=self.reference(source['github']['prs'][0])
        child={'name':'Part','description':'Second result','items':[reference]}
        for where,field,value in (('theme','subtopic',[child]),('theme','pull_requests',[{**reference,'number':99}]),
                                  ('theme','link',[]),('analysis','ongoing',[{**reference,'description':'More'}]),
                                  ('in_progress','subtopics',[child])):
            with self.subTest(field=field):
                enriched=self.enrich(source)
                analysis=enriched['analysis']
                analysis['in_progress']=[{**reference,'description':'More'}]
                target={'theme':analysis['themes'][0],'analysis':analysis,'in_progress':analysis['in_progress'][0]}[where]
                target[field]=value
                with self.assertRaisesRegex(ValueError,f"Unknown field '{field}'"):
                    ws.render(enriched)
        enriched=self.enrich(source)
        enriched['github']['prs'][0].update(state='open',merged_at=None)
        enriched['analysis']['in_progress']=[{**reference,'name':'Label','description':'More'}]
        ws.render(enriched)  # themes have a name; the same label here is no mistake

    def test_fallback_uses_native_merge_time_and_events_not_backlog_roles(self):
        source=self.capture()
        pr=source['github']['prs'][0]
        pr.update(merged_at='2025-01-01T00:00:00Z',closed_at='2025-01-01T00:00:00Z')
        issue=self.add_jira(source)
        self.assertEqual(ws.render(source),'No supported work found in the available evidence.')
        source['github']['activity']=[{'item_url':pr['url'],'repo':pr['repo'],'number':pr['number'],
            'actor':'person','action':'review_comment','at':'2026-01-12T12:00:00Z',
            'url':pr['url']+'#discussion_r1','id':1,'body':'Native review'}]
        source['github']['activity'].append({**source['github']['activity'][0],'item_url':pr['url']+'99'})  # not captured
        report=ws.render(source)
        self.assertTrue(report.startswith('- Discussed: '))
        self.assertNotIn(issue['url'],report)
        self.assertIn(issue['url'],ws.work_urls(source,ws.fallback_topics(source)[0]))
        self.assertNotIn('Merged:',report)

    def test_fallback_names_merges_of_others_and_replies_on_your_own_pr(self):
        source=self.capture()
        pr=source['github']['prs'][0]
        def report(author, *actions):
            source['github']={'prs':[],'issues':[],'context_prs':[{**pr,'author_login':author}],'activity':[
                {'item_url':pr['url'],'repo':pr['repo'],'number':pr['number'],'actor':'person','action':action,
                 'at':f'2026-01-11T12:00:0{number}Z','url':pr['url'],'id':number,'body':''}
                for number,action in enumerate(actions,1)]}
            return ws.render(source).splitlines()[0]
        self.assertEqual(report('teammate','merged','closed'),"- Merged teammate's PR: "+pr['title'])
        self.assertEqual(report('teammate','review','merged','closed'),"- Merged teammate's PR: "+pr['title'])
        self.assertEqual(report('teammate','review'),'- Reviewed: '+pr['title'])
        self.assertEqual(report('Person','review'),'- Discussed: '+pr['title'])
        # Merging someone else's PR later in the week does not outrank opening your own.
        report('teammate','merged','closed')
        own={**pr,'number':8,'url':pr['url']+'8','title':'Own change','author_login':'person','state':'open','merged_at':None}
        source['github']['prs']=[own]
        source['github']['activity'].append({'item_url':own['url'],'repo':own['repo'],'number':8,'actor':'person',
            'action':'opened','at':'2026-01-10T12:00:00Z','url':own['url'],'id':8,'body':''})
        self.assertEqual(ws.render(source).splitlines()[0],'- Opened: Own change')

    def test_passive_native_actor_events_are_context_until_substantive_work_exists(self):
        source=self.capture()
        pr=source['github']['prs'][0]
        pr.update(state='open',created_at='2025-01-01T00:00:00Z',merged_at=None,closed_at=None)
        passive=['mentioned','subscribed','unsubscribed','assigned','unassigned',
                 'review_requested','review_request_removed','cross-referenced','labeled','unknown_action']
        for action in passive:
            with self.subTest(action=action):
                source['github']['activity']=[{'item_url':pr['url'],'repo':pr['repo'],
                    'number':pr['number'],'actor':'person','action':action,
                    'at':'2026-01-12T12:00:00Z','url':pr['url'],'id':1,'body':''}]
                original=copy.deepcopy(source)
                self.assertEqual(ws.render(source),'No supported work found in the available evidence.')
                self.assertEqual(source,original)
        source['github']['activity'].append({'item_url':pr['url'],'repo':pr['repo'],
            'number':pr['number'],'actor':'person','action':'issue_comment',
            'at':'2026-01-12T13:00:00Z','url':pr['url']+'#issuecomment-2',
            'id':2,'body':'Explained the proposed implementation'})
        report=ws.render(source)
        self.assertEqual(report,'- Discussed: '+pr['title']+'\n  - '+pr['url'])
        self.assertEqual(len(source['github']['activity']),2)

    def test_curated_ongoing_work_is_kept_without_duplicate_topic(self):
        source=self.capture()
        pr=source['github']['prs'][0]
        pr.update(state='open',merged_at=None,closed_at=None)
        enriched=copy.deepcopy(source)
        enriched['analysis']={'themes':[],'in_progress':[{**self.reference(pr),'description':'Continue the proposal'}]}
        self.assertTrue(ws.render(enriched).startswith('- Ongoing: Continue the proposal'))
        enriched=self.enrich(source)
        enriched['analysis']['in_progress']=[{**self.reference(pr),'description':'Same proposal'}]
        self.assertEqual(len([line for line in ws.render(enriched).splitlines() if line.startswith('- ')]),1)

    def test_ongoing_links_are_validated_selected_and_deduplicated(self):
        source=self.capture()
        pr=source['github']['prs'][0]
        pr.update(state='open',merged_at=None,closed_at=None,
                  body='https://unknown.example/browse/TEST-1')
        enriched=copy.deepcopy(source)
        ongoing={**self.reference(pr),'description':'Continue work','links':[]}
        enriched['analysis']={'themes':[],'in_progress':[ongoing]}
        self.assertEqual(ws.render(enriched),'- Ongoing: Continue work')
        ongoing['links']=[pr['url'],pr['url']]
        self.assertEqual(ws.render(enriched),'- Ongoing: Continue work\n  - '+pr['url'])
        for selected in (['https://unknown.example/browse/TEST-1'],['https://forged.example/browse/TEST-1'],None,'invalid'):
            with self.subTest(selected=selected):
                ongoing['links']=selected
                with self.assertRaises(ValueError):
                    ws.render(enriched)

    def test_local_only_fallback_is_grounded_and_keeps_private_proof_out_of_primary_output(self):
        source=self.capture()
        source['github']['prs']=[]
        repo='/private/work/checker'
        source['metadata'].update(repos_searched=1,repos_with_commits=1,repositories=[{
            'path':repo,'common_dir':repo+'/.git','paths':[repo],'status':'ok','identities':['me@example.test']}])
        source['commits']={repo:[{'hash':'a'*40,'message':'Fix local edge case',
            'author_email':'me@example.test','committed_at':'2026-01-12T12:00:00Z'}]}
        # A clone with the same commit, or with work from another week, adds no line.
        source['commits'][repo+'-copy']=copy.deepcopy(source['commits'][repo])
        source['commits'][repo+'-old']=[{**source['commits'][repo][0],'hash':'b'*40,'committed_at':'2025-01-12T12:00:00Z'}]
        source['metadata']['repositories'] += [{'path':repo+end,'identities':['me@example.test']} for end in ('-copy','-old')]
        report=ws.render(source)
        self.assertEqual(report,'- Local change in checker: Fix local edge case')
        self.assertNotIn('/private',report)
        self.assertNotIn('a'*12,report)

    def test_coverage_note_names_sources_without_dumping_warning_text(self):
        source=self.capture()
        source['metadata'].update(github_status='partial',local_status='unavailable',
                                  warnings=['Private failure detail '+str(n) for n in range(2000)])
        report=ws.render(source)
        self.assertIn('local Git unavailable',report)
        self.assertIn('Some sources were only partly read',report)
        self.assertNotIn('GitHub unavailable',report)
        self.assertNotIn('Private failure',report)
        self.assertLess(len(report.splitlines()),8)

    def local_capture(self):
        source=self.capture()
        source['github']['prs']=[]
        source['metadata'].update(github_status='unavailable',warnings=['No remote tools'],
            repos_searched=1,repos_with_commits=1,repositories=[{
                'path':'/private/checker','common_dir':'/private/checker/.git',
                'paths':['/private/checker'],'status':'ok','identities':['me@example.test']}])
        source['jira']={'metadata':{'status':'unavailable','site':''},'issues':[],'activity':[]}
        source['commits']={'/private/checker':[{'hash':'b'*40,'message':'Fix local behavior',
            'author_email':'me@example.test','committed_at':'2026-01-12T12:00:00Z'}]}
        return source

    def test_urls_in_local_commit_subjects_are_not_selectable_links(self):
        source = self.local_capture()
        entry = source['commits']['/private/checker'][0]
        entry['message'] = 'Fix https://jira.example/browse/TEST-123 and https://github.com/org/repo/pull/8'
        original = copy.deepcopy(source)
        topic = ws.fallback_topics(source)[0]
        self.assertEqual(ws.work_urls(source, topic), [])
        self.assertNotIn('unverified', ws.render(source))
        self.assertEqual(source, original)

    def test_native_mr_context_is_raw_and_markdown_sensitive_url_stays_literal(self):
        source=self.capture()
        issue=self.add_jira(source)
        url='https://git.example.test/group/_project_/-/merge_requests/17'
        issue['detail']['fields']['description'] += '\nContext '+url
        associate_work(source['jira'],source['github'])
        enriched=self.enrich(source)
        enriched['analysis']['themes'][0]['links']=[url]
        report=ws.render(enriched)
        self.assertIn('  - <'+url+'>',report)
        self.assertNotIn('MR merged',report)
        self.assertEqual(issue['review_links'][0]['proof'],'description')

    def test_normal_gitlab_url_uses_plain_text_despite_intraword_underscore(self):
        source=self.capture()
        issue=self.add_jira(source)
        url='https://git.example.test/group/project/-/merge_requests/17'
        issue['detail']['fields']['description']+='\n'+url
        associate_work(source['jira'],source['github'])
        enriched=self.enrich(source)
        enriched['analysis']['themes'][0]['links']=[url]
        report=ws.render(enriched)
        self.assertIn('  - '+url,report)
        self.assertNotIn('<'+url+'>',report)

    def test_agent_analysis_gets_no_automatic_coverage_note(self):
        source=self.capture()
        source['metadata'].update(github_status='partial',local_status='unavailable',warnings=['gap'])
        report=ws.render(self.enrich(source))
        self.assertNotIn('Coverage is incomplete',report)
        self.assertNotIn('partly read',report)

    def test_partial_verification_is_distinct_from_unavailable_sources(self):
        source=self.capture()
        source['metadata'].update(github_status='partial',local_status='partial',
                                  warnings=['Historical reference could not be verified.'])
        source['jira']={'metadata':{'status':'partial','site':'jira.example.test'},
                        'issues':[],'activity':[]}
        report=ws.render(source)
        self.assertIn('Some sources were only partly read',report)
        self.assertNotIn('unavailable',report)
        self.assertNotIn('Coverage is incomplete:',report)
        self.assertEqual(source['metadata']['github_status'],'partial')

    def test_repository_name_cannot_turn_a_raw_url_into_active_emphasis(self):
        source=self.capture()
        pr=source['github']['prs'][0]
        pr.update(repo='org/_not_',url='https://github.com/org/_not_/pull/7')
        self.assertIn('  - <'+pr['url']+'>',ws.render(source))

    def test_fallback_is_bounded_deterministic_and_preserves_all_capture_rows(self):
        source=self.capture()
        template=source['github']['prs'][0]
        source['github']['prs']=[{**template,'number':number,'url':f'https://github.com/org/repo/pull/{number}',
            'title':f'Change {number}','merged_at':f'2026-01-11T12:00:{number:02d}Z',
            'closed_at':f'2026-01-11T12:00:{number:02d}Z','updated_at':f'2026-01-11T12:00:{number:02d}Z'}
            for number in range(1,21)]
        original=copy.deepcopy(source)
        report=ws.render(source)
        self.assertEqual(len([line for line in report.splitlines() if line.startswith('- ')]),12)
        self.assertTrue(report.startswith('- Merged: Change 20'))
        self.assertEqual(ws.render(source),report)
        self.assertEqual(source,original)
        self.assertTrue(report.endswith('\n\n8 more not listed here; '
                                        'the digest (render-report.sh --candidates) has them all.'))
        source['github']['prs']=source['github']['prs'][:12]
        self.assertNotIn('not listed',ws.render(source))

    def selective_capture(self):
        source=self.capture()
        template=source['github']['prs'][0]
        source['github']['prs'] += [{**template,'number':number,
            'url':f'https://github.com/org/repo/pull/{number}', 'title':f'Peripheral change {number}'}
            for number in (8,9)]
        issue=self.add_jira(source)
        mr='https://git.example.test/group/project/-/merge_requests/17'
        issue['detail']['fields']['description']=' '.join(
            [item['url'] for item in source['github']['prs']]+[mr])
        associate_work(source['jira'],source['github'])
        return source,issue,mr

    def test_explicit_links_select_core_work_without_losing_full_audit(self):
        source,issue,mr=self.selective_capture()
        enriched=self.enrich(source)
        theme=enriched['analysis']['themes'][0]
        theme['jira']=[{key:issue[key] for key in ('key','url')}]
        theme['links']=[issue['url'],source['github']['prs'][0]['url']]
        original=copy.deepcopy(enriched)
        candidates=ws.work_urls(source,theme)
        self.assertIn(mr,candidates)
        self.assertEqual(len(candidates),5)
        brief=ws.render(enriched)
        for url in candidates:
            self.assertEqual(url in brief,url in theme['links'])
        self.assertEqual(enriched,original)

    def test_legacy_links_are_direct_citations_even_with_many_native_relations(self):
        source,issue,mr=self.selective_capture()
        enriched=self.enrich(source)
        theme=enriched['analysis']['themes'][0]
        report=ws.render(enriched)
        self.assertEqual(ws.display_urls(theme),[theme['items'][0]['url']])
        self.assertNotIn(issue['url'],report)
        self.assertNotIn(mr,report)
        theme['items']=[]
        theme['jira']=[{key:issue[key] for key in ('key','url')}]
        self.assertEqual(ws.render(enriched),'- Fix the important behavior\n  - '+issue['url'])

    def test_explicit_empty_suppresses_links_and_duplicate_ongoing_citation(self):
        source=self.capture()
        pr=source['github']['prs'][0]
        pr.update(state='open',merged_at=None,closed_at=None,
                  body='https://unknown.example/browse/TEST-8')
        enriched=self.enrich(source)
        enriched['analysis']['themes'][0]['links']=[]
        enriched['analysis']['in_progress']=[{**self.reference(pr),'description':'Same work'}]
        self.assertEqual(ws.render(enriched),'- Fix the important behavior')

    def test_omitted_candidate_does_not_hide_distinct_ongoing_work(self):
        source,issue,_=self.selective_capture()
        other=source['github']['prs'][1]
        other.update(state='open',merged_at=None,closed_at=None)
        enriched=self.enrich(source)
        theme=enriched['analysis']['themes'][0]
        theme['jira']=[{key:issue[key] for key in ('key','url')}]
        theme['links']=[]
        enriched['analysis']['in_progress']=[{**self.reference(other),'description':'Distinct work'}]
        report=ws.render(enriched)
        self.assertIn('- Ongoing: Distinct work',report)
        self.assertIn('  - '+other['url'],report)

    def test_selected_links_reject_sibling_global_forged_and_wrong_types(self):
        source=self.capture()
        first=source['github']['prs'][0]
        second={**first,'number':8,'url':first['url'].replace('/7','/8')}
        source['github']['prs'].append(second)
        enriched=self.enrich(source)
        theme=enriched['analysis']['themes'][0]
        enriched['analysis']['themes'].append({'name':'Other','description':'Other work',
            'items':[self.reference(second)]})
        for selected in ([second['url']], [first['url']+'#forged'],
                         ['https://forged.example/browse/TEST-1'], [None], first['url']):
            with self.subTest(selected=selected):
                theme['links']=selected
                with self.assertRaises(ValueError):
                    ws.render(enriched)

    def test_nested_topics_have_independent_links_and_valid_markdown_nesting(self):
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest('Markdown parser is not installed')
        source=self.capture()
        pr=source['github']['prs'][0]
        enriched=copy.deepcopy(source)
        enriched['analysis']={'themes':[{'name':'Group','description':'Main result','items':[],
            'links':[], 'subtopics':[{'name':'Child','description':'Substantive detail',
                'items':[self.reference(pr)],'links':[pr['url'],pr['url']],
                'subtopics':[{'name':'Further','description':'Further detail',
                    'items':[self.reference(pr)],'links':[pr['url']]}]}]}], 'in_progress':[]}
        original=copy.deepcopy(enriched)
        report=ws.render(enriched)
        self.assertEqual(report,'- Main result\n  - Substantive detail\n    - '+pr['url']+
            '\n    - Further detail\n      - '+pr['url'])
        tokens=MarkdownIt().parse(report)
        contents=[(token.level,token.content) for token in tokens if token.type=='inline']
        self.assertEqual(contents,[(3,'Main result'),(5,'Substantive detail'),
            (7,pr['url']),(7,'Further detail'),(9,pr['url'])])
        self.assertEqual(enriched,original)
        for description in ('1. Main result.','1.'):
            enriched['analysis']['themes'][0]['description']=description
            numbered=MarkdownIt().parse(ws.render(enriched))
            self.assertNotIn('ordered_list_open',[token.type for token in numbered])
            self.assertEqual(sum(token.type=='bullet_list_open' for token in numbered),
                             sum(token.type=='bullet_list_open' for token in tokens))
        group=enriched['analysis']['themes'][0]
        group['links']=[pr['url']]
        with self.assertRaises(ValueError):
            ws.render(enriched)

    def test_child_cannot_select_parent_or_sibling_artifacts_without_own_citation(self):
        source=self.capture()
        first=source['github']['prs'][0]
        second={**first,'number':8,'url':first['url'].replace('/7','/8')}
        source['github']['prs'].append(second)
        enriched=self.enrich(source)
        parent=enriched['analysis']['themes'][0]
        child={'name':'Child','description':'Child work','items':[self.reference(second)]}
        parent['subtopics']=[child,{'name':'Sibling','description':'Sibling work',
            'items':[self.reference(first)]}]
        child['links']=[first['url']]
        with self.assertRaises(ValueError):
            ws.render(enriched)
        child['links']=[second['url']]
        parent['links']=[]
        report=ws.render(enriched)
        self.assertIn('  - Child work\n    - '+second['url'],report)
        self.assertIn('  - Sibling work\n    - '+first['url'],report)

    def test_parent_and_children_preserve_deliberately_reused_selected_url(self):
        source=self.capture()
        enriched=self.enrich(source)
        theme=enriched['analysis']['themes'][0]
        url=source['github']['prs'][0]['url']
        theme['links']=[url,url]
        theme['subtopics']=[{**copy.deepcopy(theme),'description':'Child work'}]
        report=ws.render(enriched)
        self.assertEqual(report.count(url),2)
        self.assertIn('  - Child work\n    - '+url,report)

    def test_grouping_nodes_require_evidenced_children(self):
        source=self.capture()
        enriched=self.enrich(source)
        group=enriched['analysis']['themes'][0]
        group.update(items=[],links=[])
        for children in ([],{},[{'name':'Empty','description':'Empty','items':[]}]):
            with self.subTest(children=children):
                group['subtopics']=children
                with self.assertRaises(ValueError):
                    ws.render(enriched)

    def test_bad_github_configuration_does_not_block_other_capable_sources(self):
        jira={'metadata':{'status':'ok','site':'jira.example.test'},'issues':[],'activity':[]}
        with patch.dict(os.environ,{'GH_HOST':'invalid@host'}), \
             patch.object(ws,'collect_local_safely',return_value=(empty_local(),'ok',{'status':'ok'})), \
             patch.object(ws,'collect_jira',return_value=jira), \
             patch.object(ws,'command',side_effect=AssertionError('No GitHub calls allowed')):
            source=ws.collect('7',[])
        ws.validate(source)
        self.assertEqual(source['metadata']['github_status'],'unavailable')
        self.assertEqual(source['metadata']['local_status'],'ok')
        self.assertEqual(source['jira']['metadata']['status'],'ok')
        self.assertIn('GitHub unavailable',ws.render(source))

    def test_reference_expansion_failure_keeps_primary_evidence_renderable(self):
        jira={'metadata':{'status':'ok','site':'jira.example.test','warnings':[]},'issues':[],'activity':[]}
        with patch.dict(os.environ,{'GH_HOST':'invalid@host'}), \
             patch.object(ws,'collect_local_safely',return_value=(empty_local(),'ok',{'status':'ok'})), \
             patch.object(ws,'collect_jira',return_value=jira), \
             patch.object(ws,'follow_references',side_effect=ValueError('identity mismatch')):
            source=ws.collect('7',[])
        ws.validate(source)
        self.assertTrue(any('Reference expansion stopped early' in w for w in source['metadata']['warnings']))
        self.assertEqual(source['jira']['metadata']['status'],'partial')
        self.assertEqual(source['metadata']['reference_expansion']['status'],'failed')

    def test_lost_public_history_makes_jira_partial_but_a_private_ticket_does_not(self):
        def jira():
            return {'metadata':{'status':'ok','site':'jira.example.test','warnings':[],'coverage':{'updated_by':{'status':'ok'}}},
                    'activity':[],'issues':[{'key':'ACM-1','url':'https://jira.example.test/browse/ACM-1','title':'T',
                                             'sensitive':False,'roles':['updated_by'],'source':{'key':'ACM-1','id':'1'}}]}
        for code,status in ((429,'partial'),(503,'partial'),(404,'ok')):
            def read(tickets,warn,reuse,code=code):
                def reader(url):
                    raise PublicReadError('http_error',code)
                return collect_public_history(tickets,warn,reader=reader,reuse=reuse)
            with self.subTest(code=code), patch.dict(os.environ,{'GH_HOST':'invalid@host'}), \
                 patch.object(ws,'collect_local_safely',return_value=(empty_local(),'ok',{'status':'ok'})), \
                 patch.object(ws,'collect_jira',return_value=jira()), \
                 patch.object(ws,'collect_public_history',side_effect=read):
                source=ws.collect('7',[])
                self.assertEqual(source['jira']['metadata']['status'],status)
                self.assertEqual('partly read' in ws.render(source),status=='partial')

    def test_a_gitlab_host_whose_name_lookup_stalls_costs_a_bounded_wait(self):
        jira={'metadata':{'status':'ok','site':'jira.example.test','coverage':{'updated_by':{'status':'ok'}}},'activity':[],
              'issues':[{'key':'ACM-1','url':'https://jira.example.test/browse/ACM-1','title':'T','sensitive':False,
                         'roles':['updated_by'],'source':{},
                         'detail':{'fields':{'customfield_1':'https://gitlab.off.test/team/repo/-/merge_requests/1'}}}]}
        with patch.dict(os.environ,{'GH_HOST':'invalid@host'}), \
             patch.object(ws,'collect_local_safely',return_value=(empty_local(),'ok',{'status':'ok'})), \
             patch.object(ws,'collect_jira',return_value=jira), \
             patch.object(gitlab_api,'getproxies',return_value={}), \
             patch.object(gitlab_api,'resolve',side_effect=URLError('name lookup timed out')) as resolve, \
             patch('urllib.request.OpenerDirector.open',side_effect=AssertionError('unbounded read')):
            source=ws.collect('7',[])
        resolve.assert_called_once_with('gitlab.off.test')
        self.assertEqual(source['gitlab']['metadata']['status'],'partial')

    def test_local_collection_is_told_where_the_user_has_pull_requests(self):
        def discover(ledger,github):
            github['prs'].append({'url':'https://github.com/org/project/pull/7','repo':'org/project','number':7,
                                  'title':'T','body':'','state':'open','author_login':'me'})
            github['context_prs'].append({'url':'https://github.com/org/reviewed/pull/8','repo':'org/reviewed','number':8,
                                          'title':'T','body':'','state':'open','author_login':'other'})
        jira={'metadata':{'status':'ok','site':'jira.example.test'},'issues':[],'activity':[]}
        with patch.dict(os.environ,{'GH_HOST':'github.com'}), \
             patch.object(ws.shutil,'which',return_value='/usr/bin/gh'), \
             patch.object(ws,'command',return_value='{"login":"me","id":1}'), \
             patch.object(ws.Github,'discover',discover), \
             patch.object(ws,'collect_jira',return_value=jira), \
             patch.object(ws,'collect_local_safely',return_value=(empty_local(),'ok',{'status':'ok'})) as local:
            ws.collect('7',[])
        self.assertEqual(local.call_args.kwargs['own_repos'],{'org/project'})

    def test_unexpected_source_failure_is_a_gap_not_a_lost_collection(self):
        with patch.object(ws,'collect_local_safely',side_effect=AttributeError('bad record')), \
             patch.object(ws,'collect_jira',side_effect=RuntimeError('acli changed')), \
             patch.object(ws.shutil,'which',return_value=None):
            source=ws.collect('7',[])
        self.assertEqual(source['metadata']['local_status'],'unavailable')
        self.assertEqual(source['jira']['metadata']['status'],'unavailable')
        warnings=' '.join(source['metadata']['warnings'])
        self.assertIn('Local Git stopped early (AttributeError: bad record)',warnings)
        self.assertIn('Jira stopped early (RuntimeError: acli changed)',warnings)
        self.assertIn('No supported work found',ws.render(source))

    def test_trusted_gitlab_hosts_come_from_own_work_not_other_peoples_text(self):
        local = {'repositories': [{'remotes': [{'host': 'gitlab.work.test'}]}]}
        mr = 'https://gitlab.{}.test/group/project/-/merge_requests/1'
        github = {'prs': [{'author_login': 'Me', 'title': '', 'body': 'Pairs with ' + mr.format('mine')},
                          {'author_login': 'stranger', 'title': '', 'body': mr.format('elsewhere')}]}
        hosts = ws.trusted_gitlab_hosts(local, {'issues': []}, github, 'me')
        self.assertEqual(hosts, {'gitlab.com', 'gitlab.work.test', 'gitlab.mine.test'})

    def test_a_jira_comment_or_description_cannot_name_a_trusted_gitlab_host(self):
        mr = 'https://gitlab.{}.test/group/project/-/merge_requests/1'
        issue = {'url': 'https://jira.example.test/browse/T-1', 'sensitive': False,
                 'detail': {'fields': {
                     'description': 'see ' + mr.format('described'),
                     'issuelinks': [{'outwardIssue': {'fields': {'summary': 'Review ' + mr.format('linked')}}}],
                     'customfield_10001': mr.format('field'),
                     'comment': {'comments': [
                         {'id': '1', 'body': mr.format('commented'), 'author': {'accountId': 'x'}},
                         {'id': '2', 'body': mr.format('restricted'), 'author': {'accountId': 'x'},
                          'visibility': {'type': 'group', 'value': 'staff'}}]}}}}
        hosts = ws.trusted_gitlab_hosts({}, {'issues': [issue]}, None, '')
        self.assertEqual(hosts, {'gitlab.com', 'gitlab.linked.test', 'gitlab.field.test'})

    def test_the_log_says_when_it_stops_listing_distinct_warnings(self):
        def noisy(collector, roots, start, end, warn, **kwargs):
            for number in range(45):
                warn(f'Problem number {number}')
            return empty_local(), 'partial', {'status': 'ok'}
        stderr = io.StringIO()
        with patch.object(ws, 'collect_local_safely', side_effect=noisy), patch.object(ws.shutil, 'which', return_value=None), \
             patch.dict(os.environ, {'GH_HOST': 'github.com'}), contextlib.redirect_stderr(stderr):
            source = ws.collect('7', [])
        log = stderr.getvalue()
        listed = [line for line in log.splitlines() if line.startswith('Warning: ') and 'more distinct' not in line]
        self.assertEqual(len(listed), 40)
        self.assertEqual(log.count('more distinct warnings'), 1)
        self.assertIn('metadata.warnings', log)
        self.assertEqual(len([w for w in source['metadata']['warnings'] if w.startswith('Problem number')]), 45)

    def test_an_empty_analysis_over_unavailable_sources_still_names_the_coverage_gap(self):
        with patch.object(ws.shutil,'which',return_value=None), patch.dict(os.environ,{'GH_HOST':'github.com'}):
            source=ws.collect('7',[])
        report=ws.render({**source,'analysis':{'themes':[]}})
        self.assertIn('No supported work found',report)
        self.assertIn('GitHub unavailable',report)
        self.assertIn('Jira unavailable',report)
        self.assertIn('local Git unavailable',report)

    def test_no_execution_capabilities_returns_honest_empty_note_and_named_sources(self):
        with patch.object(ws.shutil,'which',return_value=None), patch.dict(os.environ,{'GH_HOST':'github.com'}):
            source=ws.collect('7',[])
        ws.validate(source)
        report=ws.render(source)
        self.assertIn('No supported work found',report)
        self.assertIn('GitHub unavailable',report)
        self.assertIn('Jira unavailable',report)
        self.assertIn('local Git unavailable',report)


if __name__=='__main__':
    unittest.main()
