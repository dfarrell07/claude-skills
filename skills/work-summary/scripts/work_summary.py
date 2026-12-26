#!/usr/bin/env python3
"""Collect read-only work evidence and render validated, source-linked reports."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import urlsplit


# Collection must not write bytecode into the installed skill or a scanned checkout.
sys.dont_write_bytecode = True

from evidence import (  # noqa: E402
    HOST, command, decode_json, integer, iso, network_calls, one_line, progress, read_json, require,
    reset_network_state, timestamp,
)
from candidates import candidates  # noqa: E402
from local_sources import collect_local  # noqa: E402
from capabilities import collect_local_safely, empty_local  # noqa: E402
from github_sources import Github  # noqa: E402
from jira_sources import collect_jira, add_referenced_jira  # noqa: E402
from work_links import associate_work, code_urls, direct_urls, github_items, issue_links, work_urls  # noqa: E402
from gitlab_api import collect_gitlab, public_get, verified_aliases  # noqa: E402
from jira_public_history import collect_public_history, public_field_events  # noqa: E402
from references import follow_references  # noqa: E402
from reporting_window import resolve_window  # noqa: E402


def collect(days_text, roots, now=None, *, since=None, until=None):
    start, end, window = resolve_window(days_text, now, since=since, until=until)
    reset_network_state()
    progress(f"collecting {iso(start)} to {iso(end)}")
    warnings, printed, hidden, failed = [], set(), set(), set()

    def warn(message):
        # The capture keeps every warning; stderr shows each distinct one once, bounded,
        # so per-item failures cannot flood the agent's context.
        warnings.append(message)
        if message in printed or message in hidden:
            return
        if len(printed) < 40:
            printed.add(message)
            print(f"Warning: {message}", file=sys.stderr)
            return
        if not hidden:
            print("Warning: more distinct warnings than are listed here; all of them are in the capture's metadata.warnings.",
                  file=sys.stderr)
        hidden.add(message)

    def phase(name, run, fallback):
        """Run one source; an unexpected failure is a stated gap, never a lost collection."""
        try:
            return run()
        except Exception as error:  # noqa: BLE001 - any failure here must keep the other sources
            warn(f"{name} stopped early ({type(error).__name__}: {error}); evidence collected so far is kept.")
            failed.add(name)
            return fallback()

    host = os.environ.get("GH_HOST", "github.com").lower()
    github_host_valid = HOST.fullmatch(host) is not None
    if not github_host_valid:
        warn("Configured GitHub host is invalid; GitHub reads are unavailable.")
        host = "github.com"
    gh_env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_PAGER": "cat"}

    def api(*args):
        return decode_json(command(["gh", "api", "--hostname", host, *args], env=gh_env))

    github = {"prs": [], "issues": [], "context_prs": [], "context_issues": [], "activity": []}
    github_user, identity, ledger = "", {}, None
    if github_host_valid and shutil.which("gh"):
        try:
            identity = api("user")
            github_user = identity["login"]
            require(isinstance(github_user, str) and re.fullmatch(r"[A-Za-z0-9_-]+", github_user),
                    "Invalid GitHub login")
        except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError):
            warn("GitHub identity lookup failed; GitHub activity is unavailable.")
            github_user, identity = "", {}
    elif github_host_valid:
        warn("GitHub CLI is missing; GitHub activity is unavailable.")
    if github_user:
        progress("GitHub: searching your PRs, reviews, comments and open work")
        ledger = Github(api, host, github_user, start, end, warn,
                        bound_creation=window.get('window_kind') == 'explicit')
        phase("GitHub discovery", lambda: ledger.discover(github), lambda: None)

    progress("scanning local repositories")
    local, local_status, local_capability = phase(
        "Local Git", lambda: collect_local_safely(collect_local, roots, start, end, warn,
                                                  api=api if github_user else None, identity=identity,
                                                  own_repos={item["repo"] for item in github["prs"]}),
        lambda: (empty_local(), "unavailable", {"status": "unavailable", "reason": "collection failed"}))
    # Git timestamps have whole-second precision and its lower-bound parser truncates
    # fractions; keep exactly the commits inside the window.
    local['commits'] = {repo: selected for repo, rows in local['commits'].items()
                        if (selected := [row for row in rows if start <= timestamp(row['committed_at']) <= end])}
    local['metadata']['repos_with_commits'] = len(local['commits'])
    progress(f"local: {local['metadata']['repos_searched']} repositories, "
             f"{local['metadata']['repos_with_commits']} with commits in the window")
    progress("Jira: reading inventories and active tickets")
    jira = phase("Jira", lambda: collect_jira(start, end, warn),
                 lambda: {'metadata': {'status': 'unavailable', 'warnings': [], 'coverage': {}},
                          'issues': [], 'activity': []})

    progress(f"Jira: {len(jira.get('issues', []))} tickets; following links between tickets, PRs and MRs")
    public_cache = {}

    def read_public(url):
        if url not in public_cache:
            public_cache[url] = public_get(url)
        return public_cache[url]
    history_warnings = set()

    def read_history(tickets):
        def once(message):
            if jira['metadata']['status'] == 'ok':
                jira['metadata']['status'] = 'partial'
            if message not in history_warnings:
                history_warnings.add(message)
                warn(message)
        # Only active tickets: all-time role inventories are context, and private tickets
        # are never publicly readable.
        jira['metadata']['public_history'] = collect_public_history(
            {'metadata': jira['metadata'], 'issues': tickets}, once, reuse=True)

    def no_references():
        # Expansion only adds counterparts and history; drop its partial results.
        for issue in jira.get('issues', []):
            issue.pop('public_history', None)
        jira.get('metadata', {}).pop('public_history', None)
        return collect_gitlab([], warn), {'status': 'failed'}

    gitlab, expansion = phase("Reference expansion", lambda: follow_references(
        jira, github,
        lambda keys: add_referenced_jira(jira, keys, start, end, warn),
        lambda urls: collect_gitlab(urls, warn, verified_emails=verified_aliases(local['metadata'], jira),
                                    read=read_public,
                                    trusted_hosts=trusted_gitlab_hosts(local['metadata'], jira, github, github_user)),
        read_history), no_references)
    phase("Linking tickets and PRs", lambda: associate_work(jira, github), lambda: None)
    if {"Jira", "Reference expansion"} & failed and jira.get('metadata', {}).get('status') == 'ok':
        jira['metadata']['status'] = 'partial'
    discovery = ledger.coverage if ledger else {}
    github_status = ("unavailable" if not github_user else
                     "partial" if {"GitHub discovery", "Reference expansion"} & failed
                     or any(info.get("status") == "partial" for info in discovery.values()) else "ok")
    progress(f"done; {len(warnings)} coverage warnings ({len(set(warnings))} distinct) are in metadata.warnings")
    return {
        "metadata": {**window, **local["metadata"], "network_requests": network_calls(),
                     "local_status": local_status, "capabilities": {"local_git": local_capability},
                     "github_discovery": discovery, "reference_expansion": expansion,
                     "github_status": github_status, "github_user": github_user, "github_host": host,
                     "warnings": warnings},
        "github": github, "jira": jira, "gitlab": gitlab,
        "commits": local["commits"],
    }


def trusted_gitlab_hosts(local_metadata, jira, github=None, login=''):
    """GitLab hosts the user already works with: remotes, Jira review fields, own PR text."""
    hosts = {'gitlab.com'}
    for item in (github or {}).get('prs', []):
        if login and (item.get('author_login') or '').casefold() == login.casefold():
            hosts.update(urlsplit(url).hostname or '' for text in (item.get('title'), item.get('body'))
                         for provider, url, _ in code_urls(text or '') if provider == 'gitlab')
    hosts.update(remote['host'].casefold() for entry in local_metadata.get('repositories', [])
                 for remote in entry.get('remotes', []) if isinstance(remote.get('host'), str))
    for issue in jira.get('issues', []):
        for link in issue_links(issue, 'gitlab'):
            # review fields only: a description or comment is text someone else may have written
            if link['proof'] in ('issue_link', 'custom_field'):
                hosts.add(urlsplit(link['url']).hostname or '')
    return hosts


def validate(data):
    """Check an agent's analysis against the capture it cites.

    The capture itself is the collector's own output and is trusted; what needs
    checking is that every theme cites captured evidence and every displayed link
    is supported by those citations.
    """
    require(isinstance(data, dict) and isinstance(data.get("metadata"), dict), "Capture must be an object with metadata")
    if "analysis" not in data:
        return
    evidence = {item["url"]: item for item in reversed(github_items(data.get("github", {})))}
    jira_items = {item["key"]: item for item in data.get("jira", {}).get("issues", [])}
    commits = data.get("commits", {})
    analysis = data["analysis"]
    if isinstance(analysis, dict):
        analysis.setdefault("in_progress", [])
    require(isinstance(analysis, dict) and isinstance(analysis.get("themes"), list)
            and isinstance(analysis.get("in_progress"), list),
            'Invalid analysis: expected {"themes": [...], "in_progress": [...]}')

    def known_fields(node, fields):
        # A misspelled field would otherwise drop its topics, citations or links without a word.
        unknown = sorted(set(node) - set(fields.split())) if isinstance(node, dict) else []
        require(not unknown, f"Unknown field {', '.join(map(repr, unknown))}; expected only: {fields}")

    known_fields(analysis, "themes in_progress")

    def reference(item):
        require(isinstance(item, dict), "Invalid analysis citation")
        require(integer(item.get("number"), 1) and isinstance(item.get("url"), str), "Invalid analysis citation identity")
        original = evidence.get(item.get("url"))
        require(original is not None and all(item.get(key) == original[key] for key in ("repo", "number", "url")),
                "Analysis citation is absent from source evidence")
        return original

    def theme_node(theme):
        try:
            check_theme(theme)
        except (ValueError, KeyError, TypeError) as error:
            name = theme.get('name') if isinstance(theme, dict) else None
            raise ValueError(f"Theme {name!r}: {error}") from error

    def check_theme(theme):
        known_fields(theme, "name description items jira commits merge_requests links subtopics")
        if isinstance(theme, dict):
            theme.setdefault("items", [])
        require(isinstance(theme, dict) and all(isinstance(theme.get(key), str) and theme[key].strip()
                for key in ("name", "description")) and isinstance(theme.get("items"), list), "Invalid theme")
        for item in theme["items"]:
            reference(item)
        jira_refs = theme.get("jira", [])
        require(isinstance(jira_refs, list), "Invalid Jira citations")
        for item in jira_refs:
            require(isinstance(item, dict) and item.get("key") in jira_items
                    and item.get("url") == jira_items[item["key"]]["url"], "Jira citation absent from capture")
        mr_refs = theme.get('merge_requests', [])
        require(isinstance(mr_refs, list), 'Invalid GitLab MR citations')
        native_mrs = {item['url']: item for item in data.get('gitlab', {}).get('items', [])}
        for reference_mr in mr_refs:
            require(isinstance(reference_mr, dict) and reference_mr.get('url') in native_mrs,
                    'GitLab MR citation absent from capture')
            native_mr = native_mrs[reference_mr['url']]
            require(all(reference_mr.get(key, native_mr[key]) == native_mr[key] for key in ('host', 'repo', 'number')),
                    'GitLab MR citation identity mismatch')
        local = theme.get("commits", [])
        require(isinstance(local, list), "Invalid local commit citations")
        for item in local:
            require(isinstance(item, dict) and isinstance(item.get("repo"), str)
                    and any(entry["hash"] == item.get("hash") for entry in commits.get(item["repo"], [])),
                    f"Commit {item.get('hash')} is not in this capture's commits for {item.get('repo')}; "
                    "cite a full 40-character hash listed in the digest")
        children = theme.get("subtopics", [])
        require(isinstance(children, list), "Invalid subtopics")
        for child in children:
            theme_node(child)
        require(theme["items"] or local or jira_refs or mr_refs or children,
                "A theme needs at least one source citation or evidenced subtopic")
        validate_selected_links(data, theme)

    for theme in analysis["themes"]:
        theme_node(theme)
    for item in analysis["in_progress"]:
        known_fields(item, "name description repo number key url links")
        require(isinstance(item, dict) and isinstance(item.get("description"), str) and item["description"].strip(),
                "Invalid in-progress item")
        if "key" in item:
            require(item["key"] in jira_items and item.get("url") == jira_items[item["key"]]["url"]
                    and jira_items[item["key"]].get("status_category") in {"new", "indeterminate"}, "In-progress Jira must be active")
        else:
            require(reference(item)["state"] == "open", "In-progress citation must refer to an open item")
        validate_selected_links(data, ongoing_topic(item))


def markdown(text):
    # Keep untrusted text on one line; encode HTML and escape Markdown syntax.
    text = one_line(text)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = re.sub(r"([\\`*_{}\[\]()#+!|~])", r"\\\1", text)
    # Only a leading ordered-list marker makes a period structural here.
    return re.sub(r"^([0-9]{1,9})\.(?=\s|$)", r"\1\\.", text)


def validate_selected_links(data, topic):
    if 'links' not in topic:
        return
    selected = topic['links']
    require(isinstance(selected, list) and all(isinstance(url, str) for url in selected),
            "Invalid selected links")
    allowed = set(work_urls(data, topic))
    missing = [url for url in selected if url not in allowed]
    require(not missing, f"Selected link {missing[0] if missing else ''} is not among this topic's cited "
            f"evidence; cite its item, ticket or MR in the same topic (candidates: {sorted(allowed)})")


def ongoing_topic(item):
    topic = {'description': 'Ongoing: ' + item['description']}
    if 'key' in item:
        topic['jira'] = [{key: item[key] for key in ('key', 'url')}]
    else:
        topic['items'] = [{key: item[key] for key in ('repo', 'number', 'url')}]
    if 'links' in item:
        topic['links'] = item['links']
    return topic


def display_urls(topic):
    """The URLs a topic selects, else the ones it cites. Related URLs may be selected, never added."""
    return list(dict.fromkeys(topic['links'] if 'links' in topic else direct_urls(topic)))


def topic_nodes(topics):
    """Walk authored order without inheriting evidence or links between nodes."""
    for topic in topics:
        yield topic
        yield from topic_nodes(topic.get('subtopics', []))


def authored_line(text):
    """The agent's own description: one line, pasteable, without Markdown escapes.

    Only a leading list, heading or quote marker is neutralized so the bullet
    structure cannot change; text inside the line stays as written.
    """
    text = one_line(text)
    # Constructs that hide or fetch content when the list is rendered: raw HTML,
    # links and images, strikethrough. Prose echoing untrusted titles must not gain them.
    text = re.sub(r"<(?=[A-Za-z/!?])", r"\\<", text)
    text = re.sub(r"(!?)\[([^\]]*)\]\(", r"\1\\[\2\\](", text)
    text = text.replace("~", "\\~")
    text = re.sub(r"^([0-9]{1,9})([.)])(?=\s|$)", r"\1\\\2", text)
    return re.sub(r"^([-+*#>])(?=\s|$)", r"\\\1", text)


def render_topic_lines(data, topic, depth=0, authored=False):
    label = authored_line(topic['description']) if authored else markdown(topic['description'])
    lines = ['  ' * depth + '- ' + label]
    for url in display_urls(topic):
        # Intraword underscores (merge_requests) are already literal Markdown.
        # Delimiter-position underscores and tildes may still need an autolink.
        lines.append('  ' * (depth + 1) + '- ' +
                     (f'<{url}>' if re.search(r'(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])|~', url) else url))
    for child in topic.get('subtopics', []):
        lines.extend(render_topic_lines(data, child, depth + 1, authored))
    return lines


FALLBACK_LIMIT = 12


def fallback_topics(data):
    """Rank a deterministic list from event proof, never backlog roles."""
    metadata = data['metadata']
    start, end = timestamp(metadata['since_at']), timestamp(metadata['to_at'])
    best = {}

    def in_window(at):
        return bool(at) and start <= timestamp(at) <= end

    def add(key, priority, at, description, **citations):
        rank = priority, -timestamp(at).timestamp(), key
        if key not in best or rank < best[key][0]:
            best[key] = rank, {'description': description, **citations}

    def add_item(item, priority, at, verb):
        add(item['url'], priority, at, verb + ': ' + item['title'],
            items=[{key: item[key] for key in ('repo', 'number', 'url')}])

    for item in data['github']['prs']:
        if in_window(item.get('merged_at')):
            add_item(item, 0, item['merged_at'], 'Merged')
    items = {item['url']: item for item in reversed(github_items(data['github']))}
    login = (metadata.get('github_user') or '').casefold()
    # Merging someone else's PR also records a "closed" event; say what happened, and to whose work.
    actions = {'opened': (1, 'Opened'), 'merged': (1, 'Merged'), 'review': (2, 'Reviewed'),
               'review_comment': (3, 'Discussed'), 'issue_comment': (3, 'Discussed'),
               'closed': (4, 'Closed'),
               'reopened': (4, 'Reopened')}
    for event in data['github'].get('activity', []):
        # Actor/time proof establishes participation, not substantive work.
        # Passive notifications and unknown timeline actions stay in the capture.
        action, item = event['action'], items.get(event['item_url'])
        if action not in actions or item is None:
            continue
        author = item.get('author_login') or ''
        if action == 'review' and login and author.casefold() == login:
            action = 'review_comment'  # answering reviewers on your own PR is not a review
        priority, verb = actions[action]
        if action == 'merged' and author.casefold() != login:
            priority, verb = 2, f"Merged {author or 'unknown'}'s PR"
        add_item(item, priority, event['at'], verb)
    jira = data.get('jira', {})
    tickets = {item['key']: item for item in jira.get('issues', [])}
    for events, priority, verb in ((jira.get('activity', []), 3, 'Commented on: '),
                                   (public_field_events(jira, start, end), 4, 'Updated tracker: ')):
        for event in events:
            item = tickets[event['key']]
            add(item['url'], priority, event['occurred_at'],
                verb + ('restricted Jira ticket' if item['sensitive'] else item['title']),
                jira=[{key: item[key] for key in ('key', 'url')}])
    gitlab = data.get('gitlab', {})
    principals = {(row['host'], row['user_id']) for row in gitlab.get('metadata', {}).get('identities', [])}
    for item in gitlab.get('items', []):
        native = item['source']
        if (item['host'], (native.get('author') or {}).get('id')) in principals:
            for field, priority, verb in (('merged_at', 0, 'Merged: '), ('created_at', 1, 'Opened: ')):
                if in_window(native.get(field)):
                    add(item['url'], priority, native[field], verb + native['title'], merge_requests=[{'url': item['url']}])
    identities = {item['path']: item['identities'] for item in metadata.get('repositories', [])}
    seen_hashes = set()
    for repo, entries in sorted(data['commits'].items()):
        verified = [entry for entry in entries if entry.get('author_email') in identities.get(repo, [])
                    and in_window(entry.get('committed_at'))]
        verified.sort(key=lambda entry: (timestamp(entry['committed_at']), entry['hash']), reverse=True)
        entry = next((entry for entry in verified if entry['hash'] not in seen_hashes), None)
        seen_hashes.update(entry['hash'] for entry in verified)
        if entry:
            add(repo, 5, entry['committed_at'], f"Local change in {Path(repo).name}: {entry['message']}",
                commits=[{'repo': repo, 'hash': entry['hash']}])
    return [topic for _, topic in sorted(best.values(), key=lambda value: value[0])]


def render(data):
    validate(data)
    topics = list(data['analysis']['themes']) if 'analysis' in data else fallback_topics(data)
    unlisted = 0 if 'analysis' in data else max(0, len(topics) - FALLBACK_LIMIT)
    topics = topics[:len(topics) - unlisted]
    represented = {url for topic in topic_nodes(topics)
                   for url in direct_urls(topic) + display_urls(topic)}
    for ongoing in data.get('analysis', {}).get('in_progress', []):
        if ongoing['url'] in represented:
            continue
        topic = ongoing_topic(ongoing)
        topics.append(topic)
        represented.update(direct_urls(topic) + display_urls(topic))
    lines = []
    for topic in topics:
        lines.extend(render_topic_lines(data, topic, authored='analysis' in data))
    if not topics:
        lines.append('No supported work found in the available evidence.')
    notes = ([f"{unlisted} more not listed here; the digest (render-report.sh --candidates) has them all."]
             if unlisted else [])
    states = [('GitHub', data['metadata'].get('github_status')),
              ('Jira', data.get('jira', {}).get('metadata', {}).get('status')),
              ('local Git', data['metadata'].get('local_status')),
              ('GitLab API', data.get('gitlab', {}).get('metadata', {}).get('status'))]
    unavailable = [name + ' unavailable' for name, status in states if status == 'unavailable']
    # With an analysis the agent writes the one source sentence the reader needs,
    # unless it found no work: then the gap must not read as "nothing happened".
    if unavailable and ('analysis' not in data or not topics):
        notes.append('Coverage is incomplete: ' + '; '.join(unavailable) + '.')
    if any(status == 'partial' for _, status in states) and ('analysis' not in data or not topics):
        notes.append('Some sources were only partly read; the run directory has the details.')
    if notes:
        lines += ['', ' '.join(notes)]
    return '\n'.join(lines)


def write_atomic(filename, text):
    partial = filename + ".partial"
    with open(partial, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(partial, filename)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    collector = modes.add_parser("collect", help="Read local Git and authored GitHub work")
    collector.add_argument("days", nargs="?")
    collector.add_argument("roots", nargs="*")
    collector.add_argument("--since", help="Inclusive RFC3339 reporting start; requires --until")
    collector.add_argument("--until", help="Exclusive RFC3339 reporting end; requires --since")
    collector.add_argument("--root", action="append", default=[], dest="explicit_roots",
                           help="Repository scan root (repeatable; use with explicit dates)")
    collector.add_argument("--output", help="Write the capture atomically to this file instead of stdout")
    renderer = modes.add_parser("render", help="Validate evidence and render Markdown")
    renderer.add_argument("--analysis", help="Analysis JSON to apply to the unchanged capture")
    renderer.add_argument("--candidates", action="store_true",
                          help="List cite-ready personal window evidence for writing an analysis")
    renderer.add_argument("capture")
    args = parser.parse_args()
    try:
        if args.mode == "collect":
            explicit = args.since is not None or args.until is not None
            require(not explicit or not args.roots, "Use repeatable --root with --since/--until")
            require(explicit or not args.explicit_roots, "--root requires --since and --until; rolling roots are positional")
            data = collect(args.days, args.explicit_roots if explicit else args.roots,
                           since=args.since, until=args.until)
            output = json.dumps(data, indent=2, ensure_ascii=True) + "\n"
            if args.output:
                write_atomic(args.output, output)
                return 0
        elif args.candidates:
            data = read_json(args.capture)
            require(not args.analysis and "analysis" not in data,
                    "--candidates takes only the original capture")
            validate(data)
            output = candidates(data)
        elif args.analysis:
            analysis = read_json(args.analysis)
            if isinstance(analysis, dict) and set(analysis) == {"analysis"}:
                analysis = analysis["analysis"]
            capture = read_json(args.capture)
            require(isinstance(capture, dict) and "analysis" not in capture,
                    "--analysis takes only the original capture")
            output = render({**capture, "analysis": analysis}) + "\n"
        else:
            data = read_json(args.capture)
            require(not isinstance(data, dict) or "analysis" not in data,
                    "Pass the analysis with --analysis, not inside the capture")
            output = render(data) + "\n"
    except (OSError, ValueError, KeyError, TypeError, OverflowError, subprocess.SubprocessError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
