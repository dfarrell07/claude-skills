"""Optional, read-only Jira discovery through the installed Atlassian CLI.

Search membership is a discovery lead, not proof of work by the authenticated
person. Only native comment actors and timestamps establish activity events.
All returned evidence is private capture data, including sensitivity markers.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import partial
import json
import os
import re
import shutil
import subprocess
from urllib.parse import quote, urlsplit

from evidence import HOST, command, decode_json, integer, iso, require, timestamp


KEY = re.compile(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*\Z")
BACKEND = re.compile(r"jira-prod-[a-z0-9]+(?:-[a-z0-9]+)*\.prod\.atl-paas\.net\Z")
SEARCH_FIELDS = "key,summary,status,assignee,reporter,labels"
ERRORS = (OSError, ValueError, KeyError, TypeError, OverflowError, subprocess.SubprocessError)


def _acli(*args):
    return command(["acli", "jira", *args], stdin="")


def _gap(metadata, warn, message):
    if metadata["status"] != "unavailable":
        metadata["status"] = "partial"
    metadata["warnings"].append(message)
    warn(f"Jira: {message}")


def _read_details(keys):
    """{key: Jira's answer or the error}. Only these independent reads run in workers."""
    def read(key):
        try:
            return decode_json(_acli("workitem", "view", key, "--fields", "*all", "--json"))
        except ERRORS as error:
            return error

    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(zip(keys, pool.map(read, keys)))


def _in_order(result):
    result["issues"].sort(key=lambda item: item["key"])
    result["activity"].sort(key=lambda event: (timestamp(event["occurred_at"]), event["key"], event["comment_id"]))
    return result


def _failure(error):
    """Keep private native failure evidence without inventing an HTTP status."""
    result = {"type": type(error).__name__, "message": str(error)}
    if isinstance(error, subprocess.CalledProcessError):
        result["returncode"] = error.returncode
        result["stderr"] = error.stderr if isinstance(error.stderr, str) else ""
        result["stdout"] = error.stdout if isinstance(error.stdout, str) else ""
    elif isinstance(error, subprocess.TimeoutExpired):
        result["timeout"] = error.timeout
    return result


def _quoted(value):
    """JQL string quoting; never interpolate an identity as executable JQL."""
    return json.dumps(value, ensure_ascii=True)


def _auth_context(auth):
    site_match = re.search(r"^\s*Site:\s*(\S+)\s*$", auth, re.M)
    user_match = re.search(r"^\s*Email:\s*(\S+)\s*$", auth, re.M)
    require(site_match and user_match, "Missing authenticated site/email")
    site = site_match.group(1)
    parts = urlsplit(site if "://" in site else "https://" + site)
    require(parts.scheme == "https" and parts.netloc and HOST.fullmatch(parts.netloc)
            and not parts.path.strip("/") and not parts.query and not parts.fragment,
            "Invalid authenticated site")
    user = user_match.group(1)
    require(re.fullmatch(r"[^\s\x00-\x1f]+@[^\s\x00-\x1f]+", user), "Invalid auth email")
    return parts.netloc.lower(), user


def _normalize(row, site):
    require(isinstance(row, dict) and isinstance(row.get("key"), str)
            and KEY.fullmatch(row["key"]) and isinstance(row.get("fields"), dict), "Invalid Jira issue")
    fields = row["fields"]
    status = fields.get("status")
    require(isinstance(fields.get("summary"), str) and isinstance(status, dict)
            and isinstance(status.get("name"), str) and isinstance(status.get("statusCategory"), dict)
            and status["statusCategory"].get("key") in {"new", "indeterminate", "done"}, "Invalid Jira issue fields")
    if row.get("self") is not None:
        require(isinstance(row["self"], str), "Invalid Jira issue self URL")
        parts = urlsplit(row["self"])
        # acli can return Atlassian's production REST backend in `self` while
        # authentication names the tenant's browser site. Keep that API URL as
        # provenance, never as the tenant or browser citation authority.
        backend = (site.endswith(".atlassian.net") and parts.hostname is not None
                   and BACKEND.fullmatch(parts.hostname) is not None
                   and parts.netloc.lower() == parts.hostname)
        require(parts.scheme == "https" and parts.username is None and parts.password is None
                and not parts.query and not parts.fragment
                and (parts.netloc.lower() == site or backend), "Jira issue/site mismatch")
        route = re.fullmatch(r"/rest/api/(?:2|3)/issue/([1-9][0-9]*)", parts.path)
        require(route is not None and not isinstance(row.get("id"), bool)
                and str(row.get("id")) == route[1], "Jira REST resource identity mismatch")
    return {"key": row["key"], "url": f"https://{site}/browse/{row['key']}",
            "title": fields["summary"], "status": status["name"],
            "status_category": status["statusCategory"]["key"], "roles": [],
            "sensitive": True, "updated_at": None, "detail_status": "not_selected", "source": row}


def _detail_items(result, selected, start, end, warn, read=None):
    """Add each selected ticket's details and the user's comments; read holds answers already fetched."""
    metadata = result["metadata"]
    site = metadata["site"]
    account_id = metadata.get("account_id")
    verified = (metadata.get("identity_verified") is True and isinstance(account_id, str)
                and bool(account_id.strip()))
    gap = partial(_gap, metadata, warn)
    read = dict(read or {})
    read.update(_read_details([item["key"] for item in selected if item["key"] not in read]))
    for item in selected:
        detail = read[item["key"]]
        try:
            if isinstance(detail, Exception):
                raise detail
            normalized = _normalize(detail, site)
            require(normalized["key"] == item["key"], "Jira detail identity mismatch")
            fields = detail["fields"]
            updated = timestamp(fields["updated"])
            require("security" in fields and isinstance(fields.get("labels"), list)
                    and all(isinstance(label, str) for label in fields["labels"]), "Missing sensitivity evidence")
            item.update(title=normalized["title"], status=normalized["status"],
                        status_category=normalized["status_category"], updated_at=iso(updated),
                        sensitive=bool(fields["security"]) or any(
                            "security" in label.casefold() or label.upper().startswith("CVE-") for label in fields["labels"]),
                        detail_status="ok", detail=detail)
            item.pop("detail_error", None)
            metadata["coverage"]["details"]["returned_count"] += 1
        except ERRORS as error:
            item["detail_status"] = "failed"
            item["detail_error"] = _failure(error)
            metadata["coverage"]["details"]["status"] = "partial"
            gap("One ticket's details could not be read; the ticket is still listed.")
            continue
        # Jira embeds the newest 100 comments in the detail read. acli's comment list returns
        # older ones only with display names and no times, so they could not be credited
        # anyway; they are missed only if the window reaches back past the embedded ones.
        native = fields.get("comment")
        listed = native.get("comments") if isinstance(native, dict) else None
        listed = listed if isinstance(listed, list) else []
        by_id = {}
        for comment in listed:
            if isinstance(comment, dict) and isinstance(comment.get("id"), str) and comment["id"]:
                by_id.setdefault(comment["id"], comment)
        comments = list(by_id.values())
        # Repeated, id-less or undated comments also count as not read.
        complete = (integer(native.get("startAt")) and integer(native.get("total"))
                    and native["startAt"] + len(comments) == native["total"]
                    and len(comments) == len(listed)) if isinstance(native, dict) else False
        earliest = None
        for comment in comments:
            author = comment.get("author")
            try:
                created = timestamp(comment.get("created"))
            except ERRORS:
                complete = False
                continue
            earliest = created if earliest is None else min(earliest, created)
            if (verified and isinstance(author, dict) and author.get("accountId") == account_id
                    and start <= created <= end):
                result["activity"].append({"kind": "comment_created", "key": item["key"], "comment_id": comment["id"],
                                           "url": item["url"] + "?focusedCommentId=" + quote(comment["id"], safe=""),
                                           "actor_account_id": account_id, "occurred_at": iso(created),
                                           "sensitive": item["sensitive"] or bool(comment.get("visibility")),
                                           "source": comment})
        if complete and native["startAt"] and not (earliest is not None and earliest < start):
            complete = False  # older comments are missing and may fall inside the window
        if not complete:
            gap("One ticket's comments could not all be read; the comments that were read are kept.")


def collect_jira(start, end, warn):
    """Return private issue evidence and verified comment activity.

    ``metadata.site`` is the authenticated hostname; ``user`` is its auth email.
    ``account_id`` is correlated only through complete currentUser() assignment
    evidence, and is never guessed from an arbitrary reporter or comment author.
    """
    metadata = {"status": "ok", "site": "", "user": "", "account_id": None,
                "identity_verified": False, "coverage": {}, "warnings": []}
    result = {"metadata": metadata, "issues": [], "activity": []}

    gap = partial(_gap, metadata, warn)

    if not shutil.which("acli"):
        gap("Atlassian CLI is missing; Jira evidence is unavailable.")
        metadata["status"] = "unavailable"
        return result
    metadata["github_host"] = os.environ.get("GH_HOST", "github.com").lower()
    if not HOST.fullmatch(metadata["github_host"]):
        gap("Configured GitHub host is invalid; Jira PR links cannot be associated.")
        metadata["github_host"] = ""
    try:
        metadata["site"], metadata["user"] = _auth_context(_acli("auth", "status"))
    except ERRORS:
        gap("Authentication/site lookup failed; Jira evidence is unavailable.")
        metadata["status"] = "unavailable"
        return result

    site, user = metadata["site"], metadata["user"]
    try:
        # Text such as SHA-256, UTF-8 or RHSA-2026 looks like an issue key. Knowing the
        # tenant's projects avoids reading and warning about keys that cannot exist.
        projects = decode_json(_acli("project", "list", "--json", "--paginate"))
        require(isinstance(projects, list) and all(isinstance(row, dict) and isinstance(row.get("key"), str)
                                                   for row in projects), "Malformed project list")
        metadata["project_keys"] = sorted({row["key"] for row in projects})
    except ERRORS:
        metadata["project_keys"] = None
    # JQL updatedBy has whole-day granularity in the account's timezone. Widen
    # boundaries; native event timestamps below enforce the exact UTC window.
    since = (start - timedelta(days=1)).date().isoformat()
    until = (end + timedelta(days=1)).date().isoformat()
    issues = {}

    def count(query):
        output = _acli("workitem", "search", "--jql", query, "--count")
        match = re.search(r"Number of work items in the search:\s*([0-9]+)\s*$", output)
        require(match is not None, "Unrecognized Jira count output")
        return int(match.group(1))

    def search(role, query, checked=True):
        coverage = {"query": query, "status": "ok", "returned_count": 0}
        metadata["coverage"][role] = coverage
        before = after = None
        if checked:
            try:
                before = count(query)
            except ERRORS:
                coverage["status"] = "partial"
                gap(f"{role} count lookup failed; some results may be missing.")
        raw, rows = "", []
        try:
            raw = _acli("workitem", "search", "--jql", query, "--fields", SEARCH_FIELDS, "--json", "--paginate")
        except subprocess.CalledProcessError as error:
            raw = error.stdout if isinstance(error.stdout, str) else ""
            coverage["status"] = "partial"
            gap(f"{role} search failed; accessible evidence may be incomplete.")
        except ERRORS:
            coverage["status"] = "partial"
            gap(f"{role} search failed; evidence is missing or incomplete.")
        try:
            rows = decode_json(raw)
            require(isinstance(rows, list), "Jira search must be a combined array")
        except ERRORS:
            rows = []
            coverage["status"] = "partial"
            gap(f"{role} search response is unavailable or malformed.")
        found, seen = [], set()
        for row in rows:
            try:
                item = _normalize(row, site)
                require(item["key"] not in seen, "Repeated Jira search item")
                seen.add(item["key"])
                found.append(row)
                current = issues.setdefault(item["key"], item)
                if role not in current["roles"]:
                    current["roles"].append(role)
            except ERRORS:
                coverage["status"] = "partial"
                gap(f"{role} search contained an invalid or duplicate issue; it was skipped.")
        if checked:
            try:
                after = count(query)
            except ERRORS:
                coverage["status"] = "partial"
                gap(f"{role} recount failed; paging changes are unverified.")
            coverage.update(count_before=before, count_after=after)
            if before is not None and after is not None and not (before == after == len(found)):
                coverage["status"] = "partial"
                gap(f"{role}: Jira's ticket count changed or did not match the tickets read; some results may be missing.")
        coverage["returned_count"] = len(found)
        return found

    assigned_rows = search("assigned", "assignee = currentUser() ORDER BY key")
    # Every row must corroborate the same account and the authenticated email.
    # A foreign reporter in another query cannot become the activity principal.
    identities = set()
    identity_valid = bool(assigned_rows) and metadata["coverage"]["assigned"]["status"] == "ok"
    for row in assigned_rows:
        author = row["fields"].get("assignee")
        if not (isinstance(author, dict) and isinstance(author.get("accountId"), str) and author["accountId"].strip()
                and (author.get("emailAddress") is None or isinstance(author["emailAddress"], str)
                     and author["emailAddress"].casefold() == user.casefold())):
            identity_valid = False
        else:
            identities.add(author["accountId"])
    if identity_valid and len(identities) == 1:
        metadata["account_id"] = next(iter(identities))
        metadata["identity_verified"] = True
    else:
        gap("Your Jira account ID could not be confirmed, so your Jira comments and field changes are not credited to you; matching tickets are still listed.")

    # updatedBy() drives field-update credit; its recount catches silent truncation.
    search("updated_by", f"issuekey IN updatedBy({_quoted(user)}, {_quoted(since)}, {_quoted(until)}) ORDER BY key")
    # All-time reporter, creator, watcher and former-assignee inventories reached back years
    # (about 2,000 tickets) without contributing activity; tickets in those roles updated in
    # the window arrive here.
    search("recent", "(assignee = currentUser() OR reporter = currentUser() OR watcher = currentUser() "
           f"OR creator = currentUser() OR assignee WAS currentUser()) AND updated >= {_quoted(since)} ORDER BY key",
           checked=False)
    # Read details for recently updated tickets and for unfinished assigned work, whose PR
    # fields can pair with current changes; done assignments stay as role context.
    selected = [item for item in issues.values()
                if {"updated_by", "recent"} & set(item["roles"]) or item["status_category"] != "done"]
    selected.sort(key=lambda item: ("updated_by" not in item["roles"], item["key"]))
    metadata["coverage"]["details"] = {"requested_count": len(selected), "returned_count": 0,
                                         "status": "ok", "skipped_inactive_count": len(issues) - len(selected)}
    _detail_items(result, selected, start, end, warn)
    result["issues"] = list(issues.values())
    return _in_order(result)


def add_referenced_jira(result, keys, start, end, warn):
    """Read captured issue-key candidates without rerunning inventories.

    Mutates and returns the capture. Unresolved or inaccessible candidates are coverage gaps,
    never invented tickets. Existing completed detail reads are reused.
    """
    metadata = result["metadata"]

    gap = partial(_gap, metadata, warn)

    coverage = metadata["coverage"].setdefault("referenced_by_github", {
        "status": "ok", "requested_keys": [], "returned_keys": [], "failures": {}})
    failures = coverage["failures"]
    requested = sorted(set(keys))
    coverage["requested_keys"] += [key for key in requested if key not in coverage["requested_keys"]]
    if metadata["status"] == "unavailable":
        coverage["status"] = "partial"
        gap("Keys found in your work could not be checked because Jira is unavailable.")
        return result
    try:
        site, user = _auth_context(_acli("auth", "status"))
        require(site == metadata["site"] and user.casefold() == metadata["user"].casefold(),
                "Jira authentication changed between collection stages")
    except ERRORS:
        coverage["status"] = "partial"
        gap("Jira site/account changed or became unavailable; referenced tickets were not read.")
        return result
    by_key = {item["key"]: item for item in result["issues"]}
    key_aliases = result.setdefault('key_aliases', {})
    projects = set(metadata.get("project_keys") or ())
    known = set(by_key) | set(key_aliases)
    foreign = {key for key in requested if projects and key.split("-")[0] not in projects and key not in known}
    read = _read_details([key for key in requested if key not in foreign and key_aliases.get(key, key) not in by_key])
    selected, unreadable = [], 0
    for key in requested:
        if key in foreign:
            not_issues = coverage.setdefault("not_a_project", [])
            if key not in not_issues:
                not_issues.append(key)
            continue
        try:
            item = by_key.get(key_aliases.get(key, key))
            if item is None:
                raw = read[key]
                if isinstance(raw, Exception):
                    raise raw
                item = _normalize(raw, site)
                canonical_key = item['key']
                existing = by_key.get(canonical_key)
                if existing is None:
                    by_key[canonical_key] = item
                    result['issues'].append(item)
                else:
                    item = existing
                read[canonical_key] = raw
                if canonical_key != key:
                    # Jira answered the old key with the moved ticket: remember the move.
                    key_aliases[key] = canonical_key
            if "referenced_by_github" not in item["roles"]:
                item["roles"].append("referenced_by_github")
            if item["detail_status"] != "ok" and item not in selected:
                selected.append(item)
            if key not in coverage["returned_keys"]:
                coverage["returned_keys"].append(key)
            failures.pop(key, None)
        except ERRORS as error:
            failures[key] = _failure(error)
            coverage["status"] = "partial"
            unreadable += 1
    if unreadable:
        gap(f"{unreadable} referenced ticket(s) could not be read (restricted, deleted or not tickets); "
            "failures are in coverage.referenced_by_github.failures.")
    metadata["coverage"]["details"]["requested_count"] += len(selected)
    _detail_items(result, selected, start, end, warn, read)
    return _in_order(result)
