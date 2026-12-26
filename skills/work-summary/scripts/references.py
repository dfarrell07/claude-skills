"""Follow links one hop out from the user's own work.

The tickets named by PRs and issues the user worked on, the GitLab MRs those
tickets and PRs list, and the tickets those MRs name. Nothing else is read:
references in old or unrelated items are context, not reasons to crawl further.
"""

from evidence import progress
from work_links import associate_gitlab, code_urls, discovery_keys, github_items, issue_links


def active_items(github):
    """GitHub items with the user's own events in the window, or authored and updated in it."""
    urls = {event['item_url'] for event in github.get('activity', [])}
    urls.update(item['url'] for item in github.get('prs', []) + github.get('issues', []))
    return [item for item in github_items(github) if item['url'] in urls]


def item_texts(github, items):
    urls = {item['url'] for item in items}
    texts = [item.get(field) or '' for item in items for field in ('title', 'body')]
    texts += [comment['body'] for comment in github.get('reference_comments', []) if comment['item_url'] in urls]
    return texts


def named_keys(texts, site):
    return {key for text in texts for key in discovery_keys(text, site)}


def active_tickets(jira):
    """Tickets the user commented on, updated, or that their PRs name."""
    commented = {event['key'] for event in jira.get('activity', [])}
    roles = {'updated_by', 'referenced_by_github'}
    if jira.get('metadata', {}).get('coverage', {}).get('updated_by', {}).get('status') != 'ok':
        # Without a complete updatedBy() answer, fall back to every ticket updated in the window.
        roles.add('recent')
    return [issue for issue in jira.get('issues', []) if issue['key'] in commented or roles & set(issue.get('roles', []))]


def follow_references(jira, github, read_tickets, read_gitlab, read_history):
    site = jira.get('metadata', {}).get('site')
    texts = item_texts(github, active_items(github))
    keys = sorted(named_keys(texts, site))
    if keys:
        progress(f"references: reading {len(keys)} tickets named by your work")
        read_tickets(keys)
    tickets = active_tickets(jira)
    progress(f"references: reading public history for {len(tickets)} active tickets")
    read_history(tickets)
    targets = {link['url'] for issue in tickets for link in issue_links(issue, 'gitlab')}
    targets.update(url for text in texts for provider, url, _ in code_urls(text) if provider == 'gitlab')
    if targets:
        progress(f"references: reading {len(targets)} GitLab MRs")
    gitlab = read_gitlab(sorted(targets))
    known = {issue['key'] for issue in jira.get('issues', [])}
    mr_texts = [item['source'].get(field) or '' for item in gitlab.get('items', []) for field in ('title', 'description')]
    mr_keys = sorted(named_keys(mr_texts, site) - known - set(keys))
    if mr_keys:
        read_tickets(mr_keys)
    associate_gitlab(jira, gitlab)
    return gitlab, {'jira_keys': sorted(set(keys) | set(mr_keys)), 'gitlab_urls': sorted(targets)}
