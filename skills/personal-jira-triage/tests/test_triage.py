#!/usr/bin/env python3
"""Offline contracts for personal triage; all accounts and resources are synthetic."""

import copy
import concurrent.futures
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unittest.mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "triage.py"
sys.dont_write_bytecode = True
SPEC = importlib.util.spec_from_file_location("personal_triage", SCRIPT)
triage = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = triage
SPEC.loader.exec_module(triage)

NOW = "2026-01-02T03:04:05Z"
KEY = "EXAMPLE-17"
SITE = "https://jira.example.invalid"
AUTH = ["acli", "jira", "auth", "status"]
VIEW = ["acli", "jira", "workitem", "view", KEY, "--fields", "*all", "--json"]
LIST = ["acli", "jira", "workitem", "comment", "list", "--key", KEY, "--json", "--paginate"]


def paragraph(text):
    return {"type": "paragraph", "content": [{"type": "text", "text": text}]}


def document(text):
    return {"version": 1, "type": "doc", "content": [paragraph(text)]}


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def packet_in(directory):
    return json.loads((directory / "packet.json").read_text())


def of_kind(packet, kind):
    return next(source for source in packet["sources"] if source["kind"] == kind)


class PacketCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="personal-triage-test-")
        self.addCleanup(self.temp.cleanup)
        # The collector resolves --root paths; macOS temp dirs sit behind the /var -> /private/var symlink.
        self.root = Path(self.temp.name).resolve()
        self.run = self.root / "packet with spaces; literal $(false)"
        self.run.mkdir()
        self.packet = {
            "schema_version": 1,
            "collected_at": NOW,
            "identities": {"jira": {"site": SITE, "account_id": "synthetic-user"}},
            "sources": [],
            "inventory": [{"key": KEY, "role": "assigned", "active": True, "site": SITE}],
            "gaps": [], "leads": [], "local": [],
            "scope": {"user_request": "Audit my assigned synthetic issues and draft needed tracking corrections.",
                      "selected_context_keys": []},
        }
        self.identity = self.source("identity", "jira_identity", "myself", {
            "accountId": "synthetic-user", "emailAddress": "synthetic@example.invalid", "active": True,
        })
        self.issue = self.source("issue", "jira_issue", KEY, {
            "id": "101", "key": KEY, "fields": {
                "summary": "Fix the synthetic title typo",
                "description": document("Keep this supported scope."),
                "assignee": {"accountId": "synthetic-user"},
                "status": {"id": "3", "name": "In Progress", "statusCategory": {"key": "indeterminate"}},
                "customfield_keep": {"untouched": ["value", 1]},
            },
        })
        self.comments = self.source("comments", "jira_comments", KEY, {
            "comments": [], "startAt": 0, "maxResults": 100, "total": 0,
        })
        self.metadata = self.source("metadata", "jira_metadata", KEY, {
            "editmeta": {"fields": {"summary": {"operations": ["set"], "schema": {"type": "string"}},
                                     "description": {"operations": ["set"], "schema": {"type": "string"}}}},
            "permissions": {"EDIT_ISSUES": {"havePermission": True}, "ADD_COMMENTS": {"havePermission": True},
                            "TRANSITION_ISSUES": {"havePermission": True}},
            "transitions": [{"id": "31", "name": "Done", "to": {
                "id": "100", "name": "Done", "statusCategory": {"key": "done"}},
                "fields": {"resolution": {"required": True, "allowedValues": [{"id": "1", "name": "Fixed"}]}},
            }],
        })
        self.decisions = [{"key": KEY, "disposition": "no_change", "reason": "Current tracking is accurate.",
                           "evidence": ["issue", "comments"], "draft_ids": []}]
        self.drafts = []
        self.reviews = []
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "calls.jsonl"
        self.env = os.environ.copy()
        self.env["PATH"] = str(self.bin) + os.pathsep + self.env.get("PATH", "")
        self.env["TRIAGE_TEST_LOG"] = str(self.log)
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        guard = self.root / "offline-guard"
        guard.mkdir()
        (guard / "sitecustomize.py").write_text(
            "import socket\n"
            "def forbidden(*args,**kwargs): raise RuntimeError('Offline test attempted network access')\n"
            "socket.socket=forbidden\nsocket.create_connection=forbidden\n")
        self.env["PYTHONPATH"] = str(guard)
        self.forbid_clients()

    def forbid_clients(self):
        for command in ("acli", "gh", "git", "curl"):
            path = self.bin / command
            path.write_text("#!" + sys.executable + "\nimport json,os,sys\n"
                            "with open(os.environ['TRIAGE_TEST_LOG'],'a') as f: f.write(json.dumps(sys.argv)+'\\n')\n"
                            "print('external command forbidden in this test',file=sys.stderr)\nsys.exit(97)\n")
            path.chmod(0o700)

    def stub_clients(self, responses):
        fixture = self.root / "client-responses.json"
        write_json(fixture, responses)
        self.env["TRIAGE_TEST_RESPONSES"] = str(fixture)
        stub = ("#!" + sys.executable + "\nimport json,os,sys\nfrom pathlib import Path\n"
                "name=Path(sys.argv[0]).name\n"
                "with open(os.environ['TRIAGE_TEST_LOG'],'a') as f: f.write(json.dumps([name]+sys.argv[1:])+'\\n')\n"
                "responses=json.load(open(os.environ['TRIAGE_TEST_RESPONSES']))\n"
                "key=json.dumps([name]+sys.argv[1:])\n"
                "if key not in responses:\n print('unexpected or forbidden command: '+key,file=sys.stderr);sys.exit(97)\n"
                "response=responses[key]\n"
                "sys.stdout.write(response.get('stdout',''))\n"
                "sys.stderr.write(response.get('stderr',''))\n"
                "sys.exit(response.get('exit',0))\n")
        for command in ("acli", "gh", "git"):
            path = self.bin / command
            path.write_text(stub)
            path.chmod(0o700)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def import_manifest(self):
        manifest = self.run / "imports.json"
        write_json(manifest, {"schema_version": 1, "sources": self.packet["sources"]})
        return manifest

    def offline_collect(self, manifest=None, destination=None):
        destination = destination or self.root / "collected"
        result = self.invoke("collect", "--offline", "--imports", manifest or self.import_manifest(),
                             "--run-dir", destination)
        self.assertFalse(self.log.exists(), "Import-only collection called authenticated clients")
        self.assertTrue((destination / "packet.json").exists(), result.stdout + result.stderr)
        return result, packet_in(destination)

    def test_partial_import_pagination_cannot_be_empty_success(self):
        self.source("inventory", "jira_inventory", "assigned", {
            "issues": [{"id": "101", "key": KEY, "fields": self.issue["fields"]}],
            "startAt": 0, "total": 2, "maxResults": 1,
        })
        result, packet = self.offline_collect()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(packet["gaps"], "A missing inventory page must be disclosed")

    def test_collect_error_exit_differs_from_gap_exit(self):
        self.source("inventory", "jira_inventory", "assigned", [])
        manifest = self.import_manifest()
        gap, _ = self.offline_collect(manifest)
        self.assertEqual(gap.returncode, 2, gap.stdout + gap.stderr)
        self.assertEqual(json.loads(gap.stdout)["packet_dir"], str((self.root / "collected").resolve()))
        failed = self.invoke("collect", "--offline", "--imports", manifest, "--issue", "not-a-key",
                             "--run-dir", self.root / "failed")
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertEqual(failed.stdout, "")
        self.assertEqual(json.loads(failed.stderr)["errors"], ["invalid explicit Jira key"])

    def test_imported_github_search_count_requires_all_members(self):
        self.source("inventory", "jira_inventory", "assigned", [])
        self.source("git-identity", "git_identity", "user", {"id": 77, "login": "synthetic-user"})
        self.packet["sources"][-1].update(service="git", site="github.com", identity_ref="git-identity")
        self.source("git-search", "git_search", "author", {
            "total_count": 1001, "incomplete_results": False, "items": [{"id": 90, "number": 3}],
        })
        self.packet["sources"][-1].update(service="git", site="github.com", identity_ref="git-identity")
        result, packet = self.offline_collect()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(any("author" in gap["source"] for gap in packet["gaps"]))

    def test_malformed_import_rows_preserve_valid_evidence_and_named_gaps(self):
        self.source("inventory", "jira_inventory", "assigned", [])
        valid_sources = copy.deepcopy(self.packet["sources"])
        cases = [
            ("jira_comments", "EXAMPLE-18", {"comments": [42], "startAt": 0, "total": 1}),
            ("jira_history", "EXAMPLE-18", {"values": [42], "total": 1}),
            ("git_search", "author", {"items": [42], "total_count": 1}),
            ("jira_inventory", "assigned", [{"id": "102"}]),
            ("jira_context", "reporter", [{"id": "102", "key": 42}]),
            ("jira_context", "reporter", [{"id": "102", "key": "EXAMPLE-18", "fields": []}]),
            ("jira_context", "reporter", [{"id": "102", "key": "EXAMPLE-18", "fields": {"status": ["bad"]}}]),
            ("jira_context", "reporter", [{"id": "102", "key": "EXAMPLE-18", "fields": {"status": {"statusCategory": "bad"}}}]),
        ]
        for index, (kind, resource, payload) in enumerate(cases):
            with self.subTest(kind=kind, payload=payload):
                self.packet["sources"] = copy.deepcopy(valid_sources)
                self.source("malformed", kind, resource, payload)
                destination = self.root / ("malformed-import-" + str(index))
                result, packet = self.offline_collect(destination=destination)
                self.assertEqual(result.returncode, 2)
                self.assertEqual({s["id"] for s in packet["sources"]}, {s["id"] for s in valid_sources})
                self.assertTrue(any(gap["source"] == "import:" + resource
                                    and ("rows must be objects" in gap["reason"]
                                         or "issue key/fields malformed" in gap["reason"]
                                         or "must be an object or null" in gap["reason"])
                                    for gap in packet["gaps"]))
                self.assertTrue(triage.check(destination)["valid"])

    def test_malformed_row_identities_and_categories_preserve_useful_packet(self):
        self.source("inventory", "jira_inventory", "assigned", [])
        valid_sources = copy.deepcopy(self.packet["sources"])
        cases = [("jira_comments", KEY, [{"id": ident, "body": document("Native evidence"),
                                         "author": {"accountId": "synthetic-user"}}])
                 for ident in (None, False, [], {}, " ", -1)]
        invalid_category = copy.deepcopy(self.issue)
        invalid_category["fields"]["status"]["statusCategory"]["key"] = []
        same_key = copy.deepcopy(self.issue)
        same_key["id"] = "102"
        cases.extend([("jira_context", "reporter", [invalid_category]),
                      ("jira_inventory", "assigned", [self.issue, same_key])])
        for index, (kind, resource, payload) in enumerate(cases):
            with self.subTest(kind=kind, payload=payload):
                self.packet["sources"] = copy.deepcopy(valid_sources)
                self.source("malformed", kind, resource, payload)
                destination = self.root / ("malformed-identities-" + str(index))
                result, packet = self.offline_collect(destination=destination)
                self.assertEqual(result.returncode, 2)
                self.assertEqual({s["id"] for s in packet["sources"]}, {s["id"] for s in valid_sources})
                self.assertTrue(any(gap["source"] == "import:" + resource for gap in packet["gaps"]))
                self.assertTrue(triage.check(destination)["valid"])

    def test_malformed_import_provenance_cannot_abort_or_leave_partial_sources(self):
        self.source("inventory", "jira_inventory", "assigned", [])
        valid_sources = copy.deepcopy(self.packet["sources"])
        malformed = copy.deepcopy(self.issue)
        malformed.update(key="EXAMPLE-18", id="102")
        cases = [{"captured_at": 42}, {"raw_path": ["bad.json"]}, {"id": ["bad"]},
                 {"identity_ref": ["bad"]}, {"pagination": []}]
        for index, overrides in enumerate(cases):
            with self.subTest(overrides=overrides):
                self.packet["sources"] = copy.deepcopy(valid_sources)
                kind, payload = (("jira_comments", []) if "pagination" in overrides else ("jira_issue", malformed))
                self.source("malformed", kind, "EXAMPLE-18", payload)
                self.packet["sources"][-1].update(overrides)
                self.packet["sources"].append(42)
                destination = self.root / ("malformed-provenance-" + str(index))
                result, packet = self.offline_collect(destination=destination)
                self.assertEqual(result.returncode, 2)
                self.assertEqual({s["id"] for s in packet["sources"]}, {s["id"] for s in valid_sources})
                self.assertTrue(any(gap["source"] == "import:EXAMPLE-18" for gap in packet["gaps"]))
                self.assertTrue(any(gap["source"] == "import:?" for gap in packet["gaps"]))
                self.assertTrue(triage.check(destination)["valid"])

    def test_null_assigned_status_category_stays_provisional_with_saved_packet(self):
        issue = copy.deepcopy(self.issue)
        issue["fields"]["status"]["statusCategory"] = None
        self.source("inventory", "jira_inventory", "assigned", [issue])
        result, packet = self.offline_collect()
        self.assertEqual(result.returncode, 2)
        self.assertTrue(packet["inventory"][0]["active"])
        self.assertTrue(any(gap["source"] == KEY and "status category missing" in gap["reason"]
                            for gap in packet["gaps"]))
        report = triage.check(self.root / "collected")
        self.assertTrue(report["valid"], report["errors"])
        self.assertIn("unknown native assigned status category: " + KEY, report["provisional"])

    def test_unusable_import_records_are_named_gaps(self):
        for record, reason in (
                ({"sha256": "0" * 64}, "import raw hash mismatch"),
                ({"raw_path": "../outside.json"}, "raw path must be relative and contained"),
                ({"captured_at": None}, "missing source provenance"),
                ({"complete": "true"}, "source complete must be boolean"),
                ({"kind": "jira_history", "resource": "EXAMPLE-18"}, "unsupported native response shape for jira_history"),
                ({"id": "identity"}, "contradictory duplicate source identity"),
                ({"service": "git"}, "resource service/kind mismatch")):
            with self.subTest(reason):
                self.setUp()
                write_json(self.root / "outside.json", self.issue)
                self.saved("issue").update(record)
                result, packet = self.offline_collect()
                self.assertEqual(result.returncode, 2)
                self.assertIn({"source": "import:" + record.get("resource", KEY), "reason": reason}, packet["gaps"])
                self.assertEqual([s["kind"] for s in packet["sources"]], ["jira_identity", "jira_comments", "jira_metadata"])

    def test_imports_that_contradict_each_other_stop_collect(self):
        other = "https://other.example.invalid"
        user = {"id": 77, "login": "synthetic-user"}
        def unread(t):  # Without a reader, nothing ties the two sites to accounts.
            t.packet["sources"].clear()
            for name, site in (("one", SITE), ("two", other)):
                t.source(name, "jira_inventory", "assigned", [t.issue])
                t.update_source(name, site=site, identity_ref=None)
        for reason, spoil in (
                ("unsupported import manifest", lambda t: t.packet.update(sources={})),
                ("conflicting native Jira identities", lambda t: t.source("second", "jira_identity", "second", {"accountId": "different-user"})),
                ("conflicting native Git identities", lambda t: (t.source("git-identity", "git_identity", "user", user),
                                                                 t.source("second", "git_identity", "second", {**user, "id": 78}))),
                ("source authenticated identity/site mismatch", lambda t: t.update_source("metadata", site=other)),
                ("contradictory inventory membership", unread)):
            with self.subTest(reason):
                self.setUp()
                spoil(self)
                result = self.invoke("collect", "--offline", "--imports", self.import_manifest(), "--run-dir", self.root / "stopped")
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                self.assertEqual(json.loads(result.stderr)["errors"], [reason])

    def native_responses(self, issues):
        responses = {}

        def response(argv, data=None, stdout=None, exit_code=0):
            responses[json.dumps(argv)] = {"stdout": stdout if stdout is not None else json.dumps(data),
                                          "exit": exit_code}

        response(AUTH,
                 stdout="Authenticated\nSite: " + SITE + "\nEmail: synthetic@example.invalid\n")
        search = ["acli", "jira", "workitem", "search", "--jql", "assignee = currentUser() ORDER BY key",
                  "--fields", "key,summary,status,assignee", "--json", "--paginate"]
        response(search, issues)
        for role_query in ("reporter = currentUser()", "watcher = currentUser()", "assignee WAS currentUser()"):
            response(["acli", "jira", "workitem", "search", "--jql",
                      role_query + " AND statusCategory != Done AND (assignee != currentUser() OR assignee IS EMPTY) ORDER BY key",
                      "--fields", "key,summary,status,assignee", "--json", "--paginate"], [])
        response(["gh", "api", "--hostname", "github.com", "--method", "GET", "user"],
                 {"id": 77, "login": "synthetic-user"})
        for role in ("author", "assignee", "review-requested", "involves"):
            response(["gh", "api", "--hostname", "github.com", "--method", "GET", "search/issues", "-f",
                      "q=is:pr is:open " + role + ":synthetic-user", "-f", "per_page=100", "-f", "page=1"],
                     {"total_count": 0, "incomplete_results": False, "items": []})
        for issue in issues:
            key = issue["key"]
            if issue["fields"]["status"]["statusCategory"]["key"] == "done":
                continue
            response(["acli", "jira", "workitem", "view", key, "--fields", "*all", "--json"], issue)
            response(["acli", "jira", "workitem", "comment", "list", "--key", key, "--json", "--paginate"], [])
        return responses, search

    def native_collect(self, responses, destination=None):
        self.stub_clients(responses)
        manifest = self.run / "identity-import.json"
        write_json(manifest, {"schema_version": 1, "sources": [self.packet["sources"][0]]})
        destination = destination or self.root / "native-collected"
        result = self.invoke("collect", "--imports", manifest, "--run-dir", destination)
        self.assertTrue((destination / "packet.json").exists(), result.stdout + result.stderr)
        return result, packet_in(destination), destination

    def test_native_inventory_has_no_50_item_or_named_status_cutoff(self):
        issues = []
        for index in range(1, 53):
            issue = copy.deepcopy(self.issue)
            issue.update(key="EXAMPLE-" + str(index), id=str(100 + index))
            issue["fields"]["status"]["name"] = "Quiet custom status"
            if index == 52:
                issue["fields"]["status"] = {"id": "99", "name": "Archived successfully", "statusCategory": {"key": "done"}}
            issues.append(issue)
        responses, _ = self.native_responses(issues)
        result, packet, _ = self.native_collect(responses)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual({item["key"] for item in packet["inventory"]}, {issue["key"] for issue in issues})
        self.assertFalse(next(item for item in packet["inventory"] if item["key"] == "EXAMPLE-52")["active"])
        self.assertEqual(sum(source["kind"] == "jira_comments" for source in packet["sources"]), 51)
        calls = self.calls()
        self.assertTrue(all(call[0] in ("acli", "gh") for call in calls))
        self.assertTrue(all("created" not in " ".join(call) for call in calls))

    def test_nonzero_query_exit_with_valid_empty_json_is_failure(self):
        responses, search = self.native_responses([])
        responses[json.dumps(search)] = {"stdout": "[]", "exit": 1}
        result, packet, _ = self.native_collect(responses)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(any("jira_inventory" in gap["source"] for gap in packet["gaps"]))

    def test_check_lists_collection_gaps_as_limitations(self):
        responses, search = self.native_responses([])
        responses[json.dumps(search)] = {"stdout": "[]", "exit": 1}
        _, packet, destination = self.native_collect(responses)
        write_json(destination / "decisions.json", [])
        report = triage.check(destination)
        self.assertTrue(report["valid"], report["errors"])
        self.assertIn("collection gap: jira_inventory: complete assigned inventory unavailable", report["provisional"])
        self.assertEqual(len(report["provisional"]), len(packet["gaps"]))

    def test_check_reports_a_hand_edited_gap_and_everything_else(self):
        def limits(gaps):
            self.packet["gaps"] = gaps
            return self.check()["provisional"]
        others = limits([])
        for gap in ("text", {"source": "x"}, {"source": "x", "reason": None}, None, 7):
            with self.subTest(gap=gap):
                self.assertEqual(limits([gap, {"source": "y", "reason": "kept"}]),
                                 sorted([*others, "collection gap: " + json.dumps(gap), "collection gap: y: kept"]))
        self.assertEqual(limits("text"), sorted([*others, 'collection gap: "text"']))
        self.assertEqual(limits(None), others)

    def test_native_empty_inventory_is_success(self):
        responses, _ = self.native_responses([])
        result, packet, _ = self.native_collect(responses)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(packet["inventory"], [])
        self.assertEqual(packet["gaps"], [])

    def test_reporter_lead_is_context_without_claiming_ownership_or_deep_crawling(self):
        responses, _ = self.native_responses([])
        context = copy.deepcopy(self.issue)
        context.update(key="EXAMPLE-24", id="124")
        context["fields"]["assignee"] = {"accountId": "another-owner"}
        argv = ["acli", "jira", "workitem", "search", "--jql",
                "reporter = currentUser() AND statusCategory != Done AND (assignee != currentUser() OR assignee IS EMPTY) ORDER BY key",
                "--fields", "key,summary,status,assignee", "--json", "--paginate"]
        responses[json.dumps(argv)]["stdout"] = json.dumps([context])
        result, packet, _ = self.native_collect(responses)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        member = next(item for item in packet["inventory"] if item["key"] == "EXAMPLE-24")
        self.assertEqual(member["role"], "context")
        self.assertFalse(any(source["kind"] == "jira_issue" for source in packet["sources"]))

    def test_flat_and_paginated_cli_inventory_shapes_remain_explicit(self):
        responses, search = self.native_responses([self.issue])
        responses[json.dumps(search)]["stdout"] = json.dumps([[self.issue], []])
        result, packet, _ = self.native_collect(responses)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([item["key"] for item in packet["inventory"]], [KEY])

    def test_selected_online_refresh_replaces_imported_target_without_rewriting_original(self):
        self.source("inventory", "jira_inventory", "assigned", [self.issue])
        manifest = self.import_manifest()
        original = {path: path.read_bytes() for path in self.run.rglob("*.json")}
        fresh = copy.deepcopy(self.issue)
        fresh["fields"]["summary"] = "Current native title after the imported capture"
        responses, _ = self.native_responses([fresh])
        self.stub_clients(responses)
        destination = self.root / "refreshed-selected-target"
        result = self.invoke("collect", "--imports", manifest, "--run-dir", destination, "--issue", KEY)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        packet = packet_in(destination)
        source = next(source for source in packet["sources"] if source["kind"] == "jira_issue" and source["resource"] == KEY)
        self.assertEqual(json.loads((destination / source["raw_path"]).read_text())["fields"]["summary"],
                         fresh["fields"]["summary"])
        self.assertEqual({path: path.read_bytes() for path in original}, original)
        calls = self.calls()
        self.assertIn(VIEW, calls)
        self.assertIn(LIST, calls)

    def test_selected_jira_refresh_requires_matching_current_cli_site(self):
        self.complete_discovery_imports()
        self.update_source("inventory", [self.issue])
        manifest = self.import_manifest()
        original = {path: path.read_bytes() for path in self.run.rglob("*.json")}
        for case in ("mismatch", "unknown", "unavailable", "same-site", "same-site-unverified-account"):
            with self.subTest(case=case):
                responses, _ = self.native_responses([self.issue])
                if case == "mismatch":
                    responses[json.dumps(AUTH)]["stdout"] = "Site: https://other-jira.example.invalid\nEmail: synthetic@example.invalid\n"
                elif case == "unknown":
                    responses[json.dumps(AUTH)]["stdout"] = "Authenticated\nEmail: synthetic@example.invalid\n"
                elif case == "unavailable":
                    responses[json.dumps(AUTH)]["exit"] = 1
                elif case == "same-site-unverified-account":
                    responses[json.dumps(AUTH)]["stdout"] = "Site: " + SITE + "\n"
                self.stub_clients(responses)
                self.log.unlink(missing_ok=True)
                destination = self.root / ("jira-site-" + case)
                result = self.invoke("collect", "--imports", manifest, "--run-dir", destination, "--issue", KEY)
                packet = packet_in(destination)
                calls = self.calls()
                captures = [s for s in packet["sources"] if s["kind"] in {"jira_issue", "jira_comments"}]
                if case.startswith("same-site"):
                    self.assertIn(VIEW, calls)
                    self.assertIn(LIST, calls)
                    self.assertEqual(len(captures), 2)
                    self.assertTrue(all(s["site"] == SITE for s in captures))
                    if case == "same-site":
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    else:
                        self.assertEqual(result.returncode, 2)
                        self.assertTrue(all(not s.get("identity_ref") for s in captures))
                else:
                    self.assertEqual(result.returncode, 2)
                    self.assertNotIn(VIEW, calls)
                    self.assertNotIn(LIST, calls)
                    self.assertEqual(captures, [])
                    self.assertTrue(all(any(g["source"] == KEY + ":" + kind for g in packet["gaps"])
                                        for kind in ("jira_issue", "jira_comments")))
        self.assertEqual({path: path.read_bytes() for path in original}, original)

    def test_jira_import_site_constrains_cli_reads_without_native_identity(self):
        self.complete_discovery_imports()
        self.update_source("inventory", [self.issue])
        self.packet["sources"] = [s for s in self.packet["sources"] if s["kind"] != "jira_identity"]
        for case in ("mismatch", "same-site", "ambiguous-sites"):
            with self.subTest(case=case):
                responses, _ = self.native_responses([self.issue])
                if case == "mismatch":
                    responses[json.dumps(AUTH)]["stdout"] = "Site: https://other-jira.example.invalid\nEmail: synthetic@example.invalid\n"
                elif case == "ambiguous-sites":
                    of_kind(self.packet, "jira_metadata")["site"] = "https://other-jira.example.invalid"
                self.stub_clients(responses)
                self.log.unlink(missing_ok=True)
                destination = self.root / ("jira-no-identity-" + case)
                result = self.invoke("collect", "--imports", self.import_manifest(), "--run-dir", destination, "--issue", KEY)
                self.assertEqual(result.returncode, 2, "Native account provenance remains unavailable")
                packet = packet_in(destination)
                self.assertEqual(packet["inventory"][0]["site"], SITE)
                calls = self.calls()
                captures = [s for s in packet["sources"] if s["kind"] in {"jira_issue", "jira_comments"}]
                if case == "same-site":
                    self.assertEqual(len(captures), 2)
                    self.assertTrue(all(s["site"] == SITE and not s.get("identity_ref") for s in captures))
                    self.assertEqual(packet["identities"]["jira"], {"site": SITE})
                else:
                    self.assertEqual(captures, [])
                    self.assertNotIn("jira", packet["identities"])
                    self.assertFalse(any(call[:3] == ["acli", "jira", "workitem"] for call in calls))
                    reason = "CLI/connector Jira site mismatch" if case == "mismatch" else "ambiguous imported Jira source sites"
                    self.assertTrue(any(g["reason"] == reason for g in packet["gaps"]))

    def test_selected_jira_imports_retain_site_constraint_when_all_captures_are_skipped(self):
        self.packet["sources"] = [s for s in self.packet["sources"] if s["kind"] in {"jira_issue", "jira_comments"}]
        manifest = self.import_manifest()
        original = {path: path.read_bytes() for path in self.run.rglob("*.json")}
        for case in ("mismatch", "same-site"):
            with self.subTest(case=case):
                responses, _ = self.native_responses([self.issue])
                if case == "mismatch":
                    responses[json.dumps(AUTH)]["stdout"] = "Site: https://other-jira.example.invalid\nEmail: synthetic@example.invalid\n"
                self.stub_clients(responses)
                self.log.unlink(missing_ok=True)
                destination = self.root / ("jira-skipped-site-" + case)
                result = self.invoke("collect", "--imports", manifest, "--run-dir", destination, "--issue", KEY)
                self.assertEqual(result.returncode, 2, "No native Jira account identity was supplied")
                packet = packet_in(destination)
                calls = self.calls()
                captures = [s for s in packet["sources"] if s["kind"] in {"jira_issue", "jira_comments"}]
                if case == "mismatch":
                    self.assertEqual(captures, [])
                    self.assertNotIn("jira", packet["identities"])
                    self.assertFalse(any(call[:3] == ["acli", "jira", "workitem"] for call in calls))
                    self.assertTrue(any(g["reason"] == "CLI/connector Jira site mismatch" for g in packet["gaps"]))
                else:
                    self.assertEqual(len(captures), 2)
                    self.assertTrue(all(s["site"] == SITE and not s.get("identity_ref") for s in captures))
                    self.assertEqual(packet["identities"]["jira"], {"site": SITE})
        self.assertEqual({path: path.read_bytes() for path in original}, original)

    def test_unavailable_cli_site_retains_complete_imported_jira_evidence(self):
        self.complete_discovery_imports()
        self.update_source("inventory", [self.issue])
        responses, _ = self.native_responses([self.issue])
        responses[json.dumps(AUTH)]["exit"] = 1
        self.stub_clients(responses)
        destination = self.root / "retained-jira-imports"
        result = self.invoke("collect", "--imports", self.import_manifest(), "--run-dir", destination)
        self.assertEqual(result.returncode, 2)
        packet = packet_in(destination)
        self.assertTrue(all(any(s["id"] == sid and s["complete"] for s in packet["sources"])
                            for sid in ("issue", "comments")))
        calls = self.calls()
        self.assertFalse(any(call[:4] == ["acli", "jira", "workitem", "view"] or
                             call[:4] == ["acli", "jira", "workitem", "comment"] for call in calls))

    def embedded_comments(self):
        return {"startAt": 0, "maxResults": 20, "total": 1, "comments": [
            {"id": "900", "body": document("A synthetic native owner report."),
             "author": {"accountId": "synthetic-owner", "displayName": "Synthetic Owner"},
             "visibility": {"type": "role", "value": "Synthetic Readers"}}]}

    def test_issue_embedded_comments_preserve_bytes_capture_and_reader(self):
        self.issue["fields"]["comment"] = self.embedded_comments()
        responses, _ = self.native_responses([self.issue])
        raw = "\ufeff  " + json.dumps(self.issue, indent=3) + "\r\n"
        responses[json.dumps(VIEW)]["stdout"] = raw
        del responses[json.dumps(LIST)]  # No fallback read is needed for a complete native snapshot.
        result, packet, destination = self.native_collect(responses)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        issue = of_kind(packet, "jira_issue")
        source = of_kind(packet, "jira_comments")
        self.assertEqual(source["schema"], "acli-issue-comments-json-v1")
        self.assertEqual(source["fidelity"], "native")
        self.assertEqual((destination / source["raw_path"]).read_bytes(), raw.encode())
        self.assertEqual(source["sha256"], issue["sha256"])
        for field in ("captured_at", "site", "identity_ref"):
            self.assertEqual(source[field], issue[field])
        self.assertEqual(source["identity_ref"], "identity")
        self.assertEqual(triage.read_source(destination / source["raw_path"], source), self.embedded_comments())
        self.assertTrue(triage.check(destination)["valid"])
        calls = self.calls()
        self.assertNotIn(LIST, calls)

    def test_unusable_embedded_comments_fall_back_to_paginated_cli(self):
        native = self.embedded_comments()
        rendered = copy.deepcopy(native)
        rendered["comments"][0].update(body="Rendered report", author="Synthetic Owner")
        malformed = copy.deepcopy(native)
        malformed["comments"][0]["body"] = {"type": "doc", "content": [False]}
        scalar_rows = {"startAt": 0, "maxResults": 1, "total": 1, "comments": [1]}
        for index, embedded in enumerate((None, {**native, "total": 2}, rendered, malformed, [], scalar_rows)):
            with self.subTest(embedded=embedded):
                issue = copy.deepcopy(self.issue)
                issue["fields"]["comment"] = embedded
                responses, _ = self.native_responses([issue])
                responses[json.dumps(LIST)]["stdout"] = json.dumps(native)
                result, packet, destination = self.native_collect(responses, self.root / ("embedded-fallback-" + str(index)))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                source = of_kind(packet, "jira_comments")
                self.assertEqual(source["schema"], "acli-comments-json-stream-v1")
                self.assertEqual(triage.read_source(destination / source["raw_path"], source), native)

    def busy_issue_comments(self):
        # Jira embeds only the newest 100 comments, so a busy issue is read through the comment list.
        rows = [{"id": str(900 + index), "body": document("Report " + str(index)),
                 "author": {"accountId": "synthetic-owner"}} for index in range(137)]
        self.issue["fields"]["comment"] = {"startAt": 37, "maxResults": 100, "total": 137, "comments": rows[37:]}
        return rows

    def test_comment_list_shorter_than_the_issue_count_is_a_named_gap(self):
        rows = self.busy_issue_comments()
        for count in (0, 50, 137):
            with self.subTest(count=count):
                responses, _ = self.native_responses([self.issue])
                responses[json.dumps(LIST)]["stdout"] = json.dumps(rows[:count])
                result, packet, _ = self.native_collect(responses, self.root / ("listed-" + str(count)))
                complete = count == 137
                self.assertEqual(result.returncode, 0 if complete else 2, result.stdout + result.stderr)
                self.assertEqual(any(s["kind"] == "jira_comments" for s in packet["sources"]), complete)
                self.assertEqual(packet["gaps"], [] if complete else [{
                    "source": KEY + ":jira_comments",
                    "reason": f"comment list returned {count} of the 137 comments in the issue capture"}])

    def test_comment_list_shorter_than_an_imported_issue_count_is_a_named_gap(self):
        rows = self.busy_issue_comments()
        self.update_source("issue", self.issue)
        manifest = self.run / "imported-issue.json"
        write_json(manifest, {"schema_version": 1, "sources": self.packet["sources"][:2]})
        for count in (0, 137):
            with self.subTest(count=count):
                responses, _ = self.native_responses([self.issue])
                responses[json.dumps(LIST)]["stdout"] = json.dumps(rows[:count])
                self.stub_clients(responses)
                destination = self.root / ("imported-" + str(count))
                result = self.invoke("collect", "--imports", manifest, "--run-dir", destination)
                self.assertEqual(result.returncode, 0 if count == 137 else 2, result.stdout + result.stderr)
                gaps = packet_in(destination)["gaps"]
                self.assertEqual(gaps, [] if count == 137 else [{
                    "source": KEY + ":jira_comments", "reason": "comment list returned 0 of the 137 comments in the issue capture"}])

    def test_imported_comment_list_shorter_than_the_issue_count_is_a_named_gap(self):
        rows = self.busy_issue_comments()
        self.update_source("issue", self.issue)
        self.stub_clients(self.native_responses([self.issue])[0])  # The CLI lists no comments, so it cannot fill the gap.
        for issue_imported, offline in ((True, True), (True, False), (False, False)):
            for count in (0, 50, 137):
                with self.subTest(issue_imported=issue_imported, offline=offline, count=count):
                    self.update_source("comments", rows[:count])
                    name = f"flat-{issue_imported}-{offline}-{count}"
                    identity, issue, comments = self.packet["sources"][:3]
                    manifest = self.run / (name + ".json")
                    # The list comes first: the issue's count must not depend on the order of the imports.
                    write_json(manifest, {"schema_version": 1,
                                          "sources": [identity, comments] + ([issue] if issue_imported else [])})
                    self.invoke("collect", *(["--offline", "--issue", KEY] if offline else []), "--imports", manifest,
                                "--run-dir", self.root / name)
                    packet = packet_in(self.root / name)
                    source = of_kind(packet, "jira_comments")
                    self.assertEqual(source["complete"], count == 137)
                    self.assertEqual([g["reason"] for g in packet["gaps"] if g["source"] == "comments"], [] if count == 137 else [
                        f"comment list returned {count} of the 137 comments in the issue capture"])
                    report = triage.check(self.root / name)
                    self.assertTrue(report["valid"], report["errors"])

    def test_short_imported_comment_list_is_read_again_online(self):
        rows = self.busy_issue_comments()
        self.update_source("issue", self.issue)
        self.update_source("comments", rows[:50])
        responses, _ = self.native_responses([self.issue])
        responses[json.dumps(LIST)]["stdout"] = json.dumps(rows)
        self.stub_clients(responses)
        identity, issue, comments = self.packet["sources"][:3]
        # The count may come from an imported issue or from the one this run reads.
        for name, sources in (("issue-imported", [identity, issue, comments]), ("issue-read", [identity, comments])):
            with self.subTest(name):
                manifest = self.run / (name + ".json")
                write_json(manifest, {"schema_version": 1, "sources": sources})
                result = self.invoke("collect", "--imports", manifest, "--run-dir", self.root / name)
                packet = packet_in(self.root / name)
                self.assertEqual((result.returncode, packet["gaps"]), (0, []), result.stdout + result.stderr)
                source = of_kind(packet, "jira_comments")
                self.assertTrue(source["complete"])
                self.assertEqual(len(triage.read_source(self.root / name / source["raw_path"], source)), 137)

    def test_comment_pages_with_their_own_total_need_no_issue_count(self):
        rows = self.busy_issue_comments()[2:]  # Two comments were deleted after the issue was read.
        pages = [{"startAt": start, "maxResults": 100, "total": 135, "isLast": start == 100, "comments": rows[start:start + 100]}
                 for start in (0, 100)]
        for name, reply in (("stream", "\n".join(map(json.dumps, pages))),
                            ("list", json.dumps(pages)),
                            ("object", json.dumps({"startAt": 0, "maxResults": 200, "total": 135, "comments": rows}))):
            with self.subTest(name):
                responses, _ = self.native_responses([self.issue])
                responses[json.dumps(LIST)]["stdout"] = reply
                result, packet, _ = self.native_collect(responses, self.root / ("paged-" + name))
                self.assertEqual((result.returncode, packet["gaps"]), (0, []), result.stdout + result.stderr)
                self.assertTrue(any(s["kind"] == "jira_comments" and s["complete"] for s in packet["sources"]))

    def test_partial_embedded_comments_and_failed_fallback_remain_missing(self):
        self.issue["fields"]["comment"] = {**self.embedded_comments(), "total": 2}
        responses, _ = self.native_responses([self.issue])
        responses[json.dumps(LIST)].update(exit=1, stdout="")
        result, packet, _ = self.native_collect(responses)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(s["kind"] == "jira_comments" for s in packet["sources"]))
        self.assertTrue(any(g["source"] == KEY + ":jira_comments" for g in packet["gaps"]))

    def test_unbound_sources_share_one_summary_gap(self):
        collector = triage.Collector(self.root / "identity-summary", 10)
        own = {"source": "native_identity", "reason": "an imported source with this id keeps its own gap"}
        collector.gap(**own)
        for key in ("DEMO-1", "DEMO-2"):
            collector.add("jira", "example.atlassian.net", "jira_issue", key, {"key": key, "fields": {}})
        collector.add("git", "github.com", "git_pr", "example/demo#7", {
            "number": 7, "html_url": "https://github.com/example/demo/pull/7", "head": {"sha": "head"},
            "base": {"sha": "base", "repo": {"full_name": "example/demo"}}})
        collector.finish()
        kept, summary = collector.packet["gaps"]
        self.assertEqual((kept, summary["source"]), (own, "native_identity"))
        self.assertIn("1 git source ", summary["reason"])
        self.assertIn("2 jira sources", summary["reason"])

    def test_cached_imported_issue_comments_keep_original_cutoff_and_reader(self):
        self.issue["fields"]["comment"] = self.embedded_comments()
        self.update_source("issue", self.issue)
        manifest = self.run / "cached-issue.json"
        write_json(manifest, {"schema_version": 1, "sources": self.packet["sources"][:2]})
        collector = triage.Collector(self.root / "cached-collector", 10)
        collector.imports(manifest)
        # A cached native snapshot needs no current CLI authentication or remote call.
        def forbidden(*args, **kwargs):
            self.fail("cached embedded comments should not invoke a native client")
        collector.command = forbidden
        collector.enrich([KEY], offline=False)
        issue = next(s for s in collector.packet["sources"] if s["kind"] == "jira_issue")
        source = next(s for s in collector.packet["sources"] if s["kind"] == "jira_comments")
        self.assertEqual(source["captured_at"], NOW)
        self.assertEqual(source["site"], SITE)
        self.assertEqual(source["identity_ref"], "identity")
        self.assertEqual((collector.root / source["raw_path"]).read_bytes(), (self.run / "raw/issue.json").read_bytes())
        self.assertEqual(source["sha256"], issue["sha256"])

    def test_issue_backed_comment_reader_rejects_raw_issue_key_mismatch(self):
        self.issue["fields"]["comment"] = self.embedded_comments()
        raw = self.root / "embedded-issue.json"
        write_json(raw, self.issue)
        source = {"kind": "jira_comments", "schema": "acli-issue-comments-json-v1",
                  "resource": "EXAMPLE-18", "site": SITE}
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            triage.read_source(raw, source)
        source["resource"] = KEY
        self.issue["fields"]["comment"] = {"startAt": 0, "maxResults": 1, "total": 1, "comments": [1]}
        write_json(raw, self.issue)
        with self.assertRaisesRegex(ValueError, "malformed native issue comment page"):
            triage.read_source(raw, source)

    def offline_issue_import(self, name, sources):
        manifest = self.run / (name + ".json")
        write_json(manifest, {"schema_version": 1, "sources": sources})
        destination = self.root / name
        result = self.invoke("collect", "--offline", "--issue", KEY, "--imports", manifest, "--run-dir", destination)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)  # Discovery is not imported.
        self.assertFalse(self.log.exists(), "Import-only collection called authenticated clients")
        report = triage.check(destination)
        self.assertTrue(report["valid"], report["errors"])
        packet = packet_in(destination)
        gaps = {g["source"] for g in packet["gaps"]} & {KEY + ":jira_issue", KEY + ":jira_comments"}
        return destination, [s for s in packet["sources"] if s["kind"] == "jira_comments"], gaps

    def test_offline_collection_takes_comments_from_a_complete_issue_capture(self):
        empty = {"startAt": 0, "maxResults": 100, "total": 0, "comments": []}
        for index, comments in enumerate((self.embedded_comments(), empty)):
            for identity in (True, False):
                with self.subTest(comments=comments, identity=identity):
                    self.issue["fields"]["comment"] = comments
                    self.update_source("issue", self.issue)
                    sources = copy.deepcopy(self.packet["sources"][:2])
                    if not identity:
                        del sources[1]["identity_ref"], sources[0]
                    destination, (source,), gaps = self.offline_issue_import(f"embedded-{index}-{identity}", sources)
                    self.assertEqual(gaps, set())
                    self.assertEqual((source["schema"], source["fidelity"]), ("acli-issue-comments-json-v1", "native"))
                    self.assertEqual((source["captured_at"], source["site"]), (NOW, SITE))
                    self.assertEqual(source.get("identity_ref"), "identity" if identity else None)
                    self.assertEqual((destination / source["raw_path"]).read_bytes(),
                                     (self.run / "raw/issue.json").read_bytes())
                    self.assertEqual(triage.read_source(destination / source["raw_path"], source), comments)

    def test_offline_unusable_embedded_comments_stay_a_named_gap(self):
        native = self.embedded_comments()
        rendered = copy.deepcopy(native)
        rendered["comments"][0].update(body="Rendered report", author="Synthetic Owner")
        malformed = copy.deepcopy(native)
        malformed["comments"][0]["body"] = {"type": "doc", "content": [False]}
        newest_page = {**native, "startAt": 37, "total": 37 + len(native["comments"])}
        cases = [("absent", None, True), ("partial", {**native, "total": 2}, True), ("newest", newest_page, True),
                 ("rendered", rendered, True), ("malformed", malformed, True), ("incomplete-issue", native, False)]
        for name, comments, complete in cases:
            with self.subTest(name):
                self.issue["fields"]["comment"] = comments
                self.update_source("issue", self.issue)
                sources = copy.deepcopy(self.packet["sources"][:2])
                sources[1]["complete"] = complete
                _, found, gaps = self.offline_issue_import("unusable-" + name, sources)
                self.assertEqual((found, gaps), ([], {KEY + ":jira_comments"}))

    def test_offline_incomplete_comment_import_is_not_replaced_by_the_issue_capture(self):
        self.issue["fields"]["comment"] = self.embedded_comments()
        self.update_source("issue", self.issue)
        later = {"id": "901", "body": document("Later report."), "author": {"accountId": "synthetic-owner"}}
        self.update_source("comments", [later])
        sources = copy.deepcopy(self.packet["sources"][:3])
        sources[2]["complete"] = False
        destination, (source,), _ = self.offline_issue_import("incomplete-comments", sources)
        self.assertFalse(source["complete"])
        self.assertEqual(triage.read_source(destination / source["raw_path"], source), [later])
        packet = packet_in(destination)
        self.assertIn({"source": "comments", "reason": "source capture explicitly incomplete"}, packet["gaps"])

    def test_offline_same_key_on_two_sites_keeps_each_sites_comments_apart(self):
        other = "https://other.example.invalid"
        for name, embedded, sites, missing in [("both", (True, True), {SITE, other}, set()),
                                               ("one", (True, False), {SITE}, {KEY + ":jira_comments"})]:
            with self.subTest(name):
                sources = []
                for index, (site, has_comments) in enumerate(zip((SITE, other), embedded)):
                    issue = copy.deepcopy(self.issue)
                    issue["fields"]["comment"] = self.embedded_comments() if has_comments else None
                    self.source(f"{name}-{index}", "jira_issue", KEY, issue)
                    source = self.packet["sources"].pop()
                    source["site"] = site
                    del source["identity_ref"]
                    sources.append(source)
                _, found, gaps = self.offline_issue_import("two-sites-" + name, sources)
                self.assertEqual({s["site"] for s in found}, sites)
                self.assertEqual(gaps, missing)

    def test_offline_capture_from_another_site_does_not_hide_the_listed_issue(self):
        self.issue["fields"]["comment"] = self.embedded_comments()
        self.update_source("issue", self.issue)
        self.source("inventory", "jira_inventory", "assigned", [self.issue])
        issue, inventory = self.packet["sources"][1], self.packet["sources"][-1]
        del issue["identity_ref"], inventory["identity_ref"]
        for site, missing in ((SITE, set()),
                              ("https://other.example.invalid", {KEY + ":jira_issue", KEY + ":jira_comments"})):
            with self.subTest(site=site):
                issue["site"] = site
                _, (comments,), gaps = self.offline_issue_import("listed-" + str(len(missing)), [inventory, issue])
                self.assertEqual(comments["site"], site)
                self.assertEqual(gaps, missing)

    def test_complete_empty_embedded_comments_need_no_fallback(self):
        self.issue["fields"]["comment"] = {"startAt": 0, "maxResults": 20, "total": 0, "comments": []}
        responses, _ = self.native_responses([self.issue])
        del responses[json.dumps(LIST)]
        result, packet, destination = self.native_collect(responses)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        source = of_kind(packet, "jira_comments")
        self.assertEqual(triage.rows(triage.read_source(destination / source["raw_path"], source), "jira_comments"), [])

    def test_failed_issue_capture_does_not_prevent_honest_comment_fallback(self):
        responses, _ = self.native_responses([self.issue])
        responses[json.dumps(VIEW)].update(exit=1, stdout="")
        responses[json.dumps(LIST)]["stdout"] = json.dumps(self.embedded_comments())
        result, packet, _ = self.native_collect(responses)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(s["kind"] == "jira_issue" for s in packet["sources"]))
        self.assertTrue(any(s["kind"] == "jira_comments" for s in packet["sources"]))
        self.assertTrue(any(g["source"] == KEY + ":jira_issue" for g in packet["gaps"]))

    def test_comment_last_page_is_retained(self):
        responses, _ = self.native_responses([self.issue])
        owner_report = {"id": "900", "body": document("Owner confirms unmet acceptance."),
                        "author": {"accountId": "synthetic-owner"}}
        responses[json.dumps(LIST)]["stdout"] = json.dumps([[{"id": "1", "body": document("Early note."),
                                                            "author": {"accountId": "synthetic-user"}}], [owner_report]])
        result, packet, destination = self.native_collect(responses)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        source = of_kind(packet, "jira_comments")
        raw = json.loads((destination / source["raw_path"]).read_text())
        self.assertIn(owner_report, triage.rows(raw, "jira_comments"))

    def test_concatenated_native_comment_objects_require_real_terminal_page(self):
        responses, _ = self.native_responses([self.issue])
        report = {"id": "900", "body": document("Owner confirms outstanding acceptance."),
                  "author": {"accountId": "synthetic-owner"}}
        pages = [{"comments": [report], "startAt": 0, "maxResults": 50, "total": 1, "isLast": False},
                 {"comments": [], "startAt": 50, "maxResults": 50, "total": 1, "isLast": True}]
        responses[json.dumps(LIST)]["stdout"] = "\r\n".join(json.dumps(page) for page in pages) + "\r\n"
        result, packet, destination = self.native_collect(responses)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        source = of_kind(packet, "jira_comments")
        self.assertTrue(source["complete"])
        self.assertTrue(source["pagination"]["terminated"])
        self.assertEqual((destination / source["raw_path"]).read_bytes(), responses[json.dumps(LIST)]["stdout"].encode())
        self.assertIn(report, triage.rows(pages, "jira_comments"))

    def test_comment_stream_that_does_not_add_up_is_a_named_gap(self):
        report = {"id": "900", "body": document("An accessible comment."),
                  "author": {"accountId": "synthetic-owner"}}
        first = {"comments": [report], "startAt": 0, "maxResults": 50, "total": 1, "isLast": False}
        final = {"comments": [], "startAt": 50, "maxResults": 50, "total": 1, "isLast": True}
        cases = ([first, {**final, "startAt": 1}], [first])  # Every way is in PureContracts.
        for index, pages in enumerate(cases):
            with self.subTest(pages=pages):
                responses, _ = self.native_responses([self.issue])
                responses[json.dumps(LIST)]["stdout"] = "\n".join(json.dumps(page) for page in pages)
                result, packet, _ = self.native_collect(responses, self.root / ("bad-pages-" + str(index)))
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(any("jira_comments" in gap["source"] for gap in packet["gaps"]))

    def test_rendered_comment_strings_cannot_support_audited_native_baseline(self):
        self.candidate()
        self.check()
        comments = [{"id": "7", "author": "synthetic-owner", "body": "Rendered useful owner evidence."}]
        comments.extend({"id": "7", "author": {"accountId": value}, "body": document("Owner evidence.")}
                        for value in (True, ["synthetic-owner"], {"id": "synthetic-owner"}, " ", None))
        for comment in comments:
            with self.subTest(comment=comment):
                self.comments["comments"] = [comment]
                self.comments["total"] = 1
                self.saved("comments")["fidelity"] = "native"
                self.update_source("comments", self.comments)
                self.review_and_refresh()
                self.assertIn("audited operation requires complete native comment ADF/authors/visibility, not rendered CLI projection",
                              self.check(False)["errors"])

    def test_rendered_cli_comment_stream_is_retained_as_provisional_evidence(self):
        responses, _ = self.native_responses([self.issue])
        pages = [{"comments": [{"id": "900", "author": "synthetic-owner", "body": "Useful rendered owner report."}],
                  "startAt": 0, "maxResults": 50, "total": 1, "isLast": False},
                 {"comments": [], "startAt": 50, "maxResults": 50, "total": 1, "isLast": True}]
        responses[json.dumps(LIST)]["stdout"] = "\n".join(json.dumps(page) for page in pages)
        result, packet, destination = self.native_collect(responses)
        self.assertNotEqual(result.returncode, 0, "Rendered evidence must not be labeled native-ready")
        source = of_kind(packet, "jira_comments")
        self.assertTrue(source["complete"], "Native pagination can be complete while ADF fidelity is unavailable")
        self.assertEqual(source["fidelity"], "rendered")
        self.assertEqual((destination / source["raw_path"]).read_text(), responses[json.dumps(LIST)]["stdout"])
        self.assertTrue(any(gap["source"] == source["id"] for gap in packet["gaps"]))

    def test_malformed_query_output_is_saved_as_incomplete_coverage(self):
        responses, search = self.native_responses([])
        responses[json.dumps(search)]["stdout"] = '{"issues": ['
        result, packet, _ = self.native_collect(responses)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(any("malformed" in gap["reason"] for gap in packet["gaps"]))

    def test_git_search_without_every_member_is_a_named_gap(self):
        def page(first, count, total):
            return {"items": [{"id": first + index} for index in range(count)], "total_count": total}
        for reason, reply in (
                ("unsupported Git search shape", lambda number: {"message": "Try later"}),
                ("Git search membership count changed while paging", lambda number: page(number * 100, 100, 149 + number)),
                ("Git search cap/incomplete coverage; split query through native imports", lambda number: page(number * 100, 100, 1001))):
            with self.subTest(reason):
                self.setUp()
                collector = triage.Collector(self.root / "search", 1)
                collector.github = lambda host, path, *query: (
                    {"id": 77, "login": "synthetic-user"} if path == "user" else reply(int(query[-1].removeprefix("page="))), b"{}")
                collector.native_git("github.com")
                self.assertEqual([g for g in collector.packet["gaps"] if g["source"].startswith("git_search:")],
                                 [{"source": "git_search:" + role, "reason": reason} for role in triage.GIT_ROLES])
                self.assertFalse(collector.captured("git_search"))

    def test_github_incomplete_result_cannot_be_empty_success(self):
        responses, _ = self.native_responses([])
        argv = ["gh", "api", "--hostname", "github.com", "--method", "GET", "search/issues", "-f",
                "q=is:pr is:open author:synthetic-user", "-f", "per_page=100", "-f", "page=1"]
        responses[json.dumps(argv)]["stdout"] = json.dumps({"total_count": 0, "incomplete_results": True, "items": []})
        result, packet, _ = self.native_collect(responses)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(any("git_search" in gap["source"] for gap in packet["gaps"]))

    def test_cli_and_connector_account_mismatch_stays_provisional(self):
        responses, _ = self.native_responses([])
        responses[json.dumps(AUTH)]["stdout"] = "Authenticated\nSite: " + SITE + "\nEmail: someoneelse@example.invalid\n"
        result, packet, _ = self.native_collect(responses)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(packet["gaps"])
        inventory = [source for source in packet["sources"] if source["kind"] == "jira_inventory"]
        self.assertTrue(all(not source.get("identity_ref") for source in inventory))

    def test_hidden_connector_email_does_not_falsely_bind_cli_account(self):
        self.identity.pop("emailAddress")
        self.update_source("identity", self.identity)
        responses, _ = self.native_responses([])
        result, packet, _ = self.native_collect(responses)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(packet["gaps"])

    def test_verified_cli_reads_use_complete_identity_after_incomplete_reader(self):
        self.source("old-reader", "jira_identity", "old-reader", {
            "accountId": "old-user", "emailAddress": "old@example.invalid",
        })
        old_reader = self.packet["sources"].pop()
        old_reader["complete"] = False
        self.packet["sources"].insert(0, old_reader)
        self.update_source("old-reader", {"accountId": "old-user", "emailAddress": "old@example.invalid"})
        responses, _ = self.native_responses([self.issue])
        self.stub_clients(responses)
        destination = self.root / "complete-current-reader"
        result = self.invoke("collect", "--imports", self.import_manifest(), "--issue", KEY,
                             "--run-dir", destination)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        packet = packet_in(destination)
        self.assertEqual(packet["identities"]["jira"]["account_id"], "synthetic-user")
        captures = [s for s in packet["sources"] if s["kind"] in
                    {"jira_inventory", "jira_context", "jira_issue", "jira_comments"}]
        self.assertTrue(captures)
        self.assertTrue(all(s["identity_ref"] == "identity" for s in captures))
        report = triage.check(destination)
        self.assertTrue(report["valid"], report["errors"])
        self.assertIn("incomplete native identity: old-reader", report["provisional"])

    def test_worktree_file_and_metacharacter_root_are_read_without_checkout_changes(self):
        checkout = self.root / "work tree; $(literal)"
        checkout.mkdir()
        gitfile = checkout / ".git"
        gitfile.write_text("gitdir: /synthetic/unavailable/worktree\n")
        dirty = checkout / "dirty.txt"
        dirty.write_text("Unrelated user's edits stay here.\n")
        original = (gitfile.read_bytes(), dirty.read_bytes())
        self.source("inventory", "jira_inventory", "assigned", [])
        manifest = self.import_manifest()
        responses = {}
        remote = "origin\tssh://synthetic-user:fake-secret@example.invalid:2222/example/demo.git?token=fake-token (fetch)\n"
        for command, stdout in ((["config", "--name-only", "--list"], ""),
                                (["remote", "-v"], remote),
                                (["worktree", "list", "--porcelain", "-z"], "worktree " + str(checkout) + "\0\0"),
                                (["status", "--porcelain=v1", "--ignore-submodules=all"], " M dirty.txt\n"),
                                (["branch", "--format=%(refname:short)"], "feature/example\n")):
            responses[json.dumps(["git", "-c", "core.fsmonitor=false", "-C", str(checkout)] + command)] = {"stdout": stdout}
        self.stub_clients(responses)
        destination = self.root / "local-discovery"
        result = self.invoke("collect", "--offline", "--imports", manifest, "--run-dir", destination,
                             "--root", checkout)
        self.assertTrue((destination / "packet.json").exists(), result.stdout + result.stderr)
        packet = packet_in(destination)
        self.assertEqual([entry["path"] for entry in packet["local"] if "path" in entry], [str(checkout)])
        saved_remote = next(entry["remotes"] for entry in packet["local"] if "path" in entry)
        self.assertIn("ssh://example.invalid:2222/example/demo.git", saved_remote)
        self.assertNotIn("fake-secret", saved_remote)
        self.assertNotIn("fake-token", saved_remote)
        self.assertEqual((gitfile.read_bytes(), dirty.read_bytes()), original)
        calls = self.calls()
        self.assertEqual(len(calls), 5)
        self.assertTrue(all(call[:5] == ["git", "-c", "core.fsmonitor=false", "-C", str(checkout)] for call in calls))

    def test_duplicate_inventory_ids_are_not_silently_deduplicated(self):
        responses, search = self.native_responses([self.issue])
        responses[json.dumps(search)]["stdout"] = json.dumps([self.issue, self.issue])
        result, packet, _ = self.native_collect(responses)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(packet["gaps"])

    def complete_discovery_imports(self):
        self.source("inventory", "jira_inventory", "assigned", [])
        for role in ("reporter", "watcher", "former-assignee"):
            self.source("jira-" + role, "jira_context", role, [])
        self.source("git-identity", "git_identity", "user", {"id": 77, "login": "synthetic-user"})
        for role in ("author", "assignee", "review-requested", "involves"):
            self.source("git-" + role, "git_search", role, [])

    def test_offline_explicit_pr_requires_matching_complete_capture(self):
        self.complete_discovery_imports()
        url = "https://github.com/example/demo/pull/42"
        for case in ("missing", "incomplete", "complete", "wrong-host"):
            if case == "incomplete":
                self.source("selected-pr", "git_pr", "example/demo#42", {
                    "number": 42, "html_url": url, "head": {"sha": "head"},
                    "base": {"sha": "base", "repo": {"full_name": "example/demo"}}})
                self.packet["sources"][-1]["complete"] = False
            elif case == "complete":
                self.packet["sources"][-1]["complete"] = True
            requested = url if case != "wrong-host" else url.replace("github.com", "other.example.invalid")
            destination = self.root / ("offline-pr-" + case)
            result = self.invoke("collect", "--offline", "--imports", self.import_manifest(),
                                 "--run-dir", destination, "--pr", requested)
            packet = packet_in(destination)
            self.assertEqual(result.returncode, 0 if case == "complete" else 2, result.stdout + result.stderr)
            self.assertEqual(bool(packet["gaps"]), case != "complete")
        self.assertFalse(self.log.exists())

    def test_distinct_id_inventory_snapshots_are_not_temporally_unioned(self):
        self.complete_discovery_imports()
        old = copy.deepcopy(self.issue)
        old["fields"]["status"]["statusCategory"]["key"] = "done"
        self.update_source("inventory", [old])
        new = copy.deepcopy(old)
        new.update(key="EXAMPLE-18", id="102")
        self.source("new-inventory", "jira_inventory", "assigned", [new])
        result, packet = self.offline_collect()
        self.assertEqual(result.returncode, 2)
        self.assertEqual([i["key"] for i in packet["inventory"]], [KEY])
        self.assertTrue(any("contradictory duplicate native resource" in gap["reason"] for gap in packet["gaps"]))

    def test_incomplete_imports_fall_back_to_native_reads_without_changing_original(self):
        self.source("inventory", "jira_inventory", "assigned", [])
        self.source("jira-reporter", "jira_context", "reporter", [])
        for source in self.packet["sources"]:
            if source["kind"] in {"jira_inventory", "jira_context", "jira_issue", "jira_comments"}:
                source.update(complete=False, pagination={"terminated": False})
        manifest = self.import_manifest()
        original = {path: path.read_bytes() for path in self.run.rglob("*.json")}
        responses, search = self.native_responses([self.issue])
        self.stub_clients(responses)
        destination = self.root / "native-fallback"
        result = self.invoke("collect", "--imports", manifest, "--run-dir", destination)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        packet = packet_in(destination)
        self.assertEqual([i["key"] for i in packet["inventory"]], [KEY])
        self.assertFalse(packet["gaps"])
        for identifier in ("inventory", "jira-reporter", "issue", "comments"):
            self.assertTrue(next(s for s in packet["sources"] if s["id"] == identifier)["complete"])
        self.assertEqual({path: path.read_bytes() for path in original}, original)
        calls = self.calls()
        self.assertIn(search, calls)
        self.assertIn(VIEW, calls)

    def test_failed_native_fallback_retains_incomplete_import(self):
        self.source("inventory", "jira_inventory", "assigned", [self.issue])
        source = self.packet["sources"][-1]
        source.update(complete=False, pagination={"terminated": False})
        original = (self.run / source["raw_path"]).read_bytes()
        responses, search = self.native_responses([self.issue])
        responses[json.dumps(search)]["exit"] = 1
        self.stub_clients(responses)
        destination = self.root / "failed-native-fallback"
        result = self.invoke("collect", "--imports", self.import_manifest(), "--run-dir", destination)
        self.assertEqual(result.returncode, 2)
        packet = packet_in(destination)
        saved = next(s for s in packet["sources"] if s["id"] == "inventory")
        self.assertFalse(saved["complete"])
        self.assertEqual((destination / saved["raw_path"]).read_bytes(), original)
        self.assertEqual([i["key"] for i in packet["inventory"]], [KEY])
        self.assertTrue(any("native read exit 1" in gap["reason"] for gap in packet["gaps"]))

    def test_native_git_fills_incomplete_role_and_keeps_complete_imported_roles(self):
        self.complete_discovery_imports()
        self.saved("git-author").update(
            complete=False, pagination={"terminated": False})
        responses, _ = self.native_responses([])
        author_query = ["gh", "api", "--hostname", "github.com", "--method", "GET", "search/issues", "-f",
                        "q=is:pr is:open author:synthetic-user", "-f", "per_page=100", "-f", "page=1"]
        responses[json.dumps(author_query)]["stdout"] = json.dumps({
            "total_count": 1, "incomplete_results": False, "items": [{"id": 42, "number": 42}]})
        self.stub_clients(responses)
        destination = self.root / "native-git-fallback"
        result = self.invoke("collect", "--imports", self.import_manifest(), "--run-dir", destination)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        packet = packet_in(destination)
        author = next(s for s in packet["sources"] if s["id"] == "git-author")
        self.assertTrue(author["complete"])
        self.assertEqual(json.loads((destination / author["raw_path"]).read_text())[0]["id"], 42)
        calls = self.calls()
        self.assertEqual([c for c in calls if "search/issues" in c], [author_query])

    def test_duplicate_incomplete_resource_alias_is_a_named_gap(self):
        self.complete_discovery_imports()
        inventory = self.saved("inventory")
        inventory.update(complete=False, pagination={"terminated": False})
        alias = copy.deepcopy(inventory)
        alias["id"] = "inventory-alias"
        self.packet["sources"].append(alias)
        result, packet = self.offline_collect()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(len([s for s in packet["sources"] if s["kind"] == "jira_inventory"]), 1)
        self.assertTrue(any("duplicate incomplete native resource alias" in g["reason"] for g in packet["gaps"]))

    def test_explicit_online_pr_refresh_replaces_selected_capture_and_retains_other_imports(self):
        self.complete_discovery_imports()
        url = "https://github.com/example/demo/pull/42"
        old = {"number": 42, "html_url": url, "head": {"sha": "old-head"},
               "base": {"sha": "base", "repo": {"full_name": "example/demo"}}}
        self.source("selected-pr", "git_pr", "example/demo#42", old)
        other = copy.deepcopy(old)
        other.update(number=43, html_url="https://github.com/example/demo/pull/43")
        self.source("other-pr", "git_pr", "example/demo#43", other)
        manifest = self.import_manifest()
        original = {path: path.read_bytes() for path in self.run.rglob("*.json")}
        native_pr = ["gh", "api", "--hostname", "github.com", "--method", "GET", "repos/example/demo/pulls/42"]
        for case in ("changed-head", "failed-read"):
            with self.subTest(case=case):
                responses, _ = self.native_responses([])
                fresh = copy.deepcopy(old)
                fresh["head"]["sha"] = "fresh-head"
                responses[json.dumps(native_pr)] = {"stdout": json.dumps(fresh), "exit": 1 if case == "failed-read" else 0}
                self.stub_clients(responses)
                self.log.unlink(missing_ok=True)
                destination = self.root / ("pr-refresh-" + case)
                result = self.invoke("collect", "--imports", manifest, "--run-dir", destination, "--pr", url)
                self.assertEqual(result.returncode, 2, "PR enrichment remains an explicit gap")
                packet = packet_in(destination)
                selected = [s for s in packet["sources"] if s["kind"] == "git_pr" and s["resource"] == "example/demo#42"]
                if case == "changed-head":
                    self.assertEqual(len(selected), 1)
                    self.assertEqual(json.loads((destination / selected[0]["raw_path"]).read_text())["head"]["sha"], "fresh-head")
                    self.assertEqual(selected[0]["identity_ref"], "git-identity")
                    self.assertTrue(selected[0]["complete"])
                    self.assertFalse(any("contradictory" in g["reason"] for g in packet["gaps"]))
                else:
                    self.assertEqual(selected, [])
                    self.assertTrue(any(g["source"] == "example/demo#42" and "native read exit 1" in g["reason"]
                                        for g in packet["gaps"]))
                retained = next(s for s in packet["sources"] if s["id"] == "other-pr")
                self.assertEqual((destination / retained["raw_path"]).read_bytes(), original[self.run / "raw/other-pr.json"])
                self.assertEqual(retained["captured_at"], NOW)
                calls = self.calls()
                self.assertIn(native_pr, calls)
                self.assertFalse(any("repos/example/demo/pulls/43" in call for call in calls))
        self.assertEqual({path: path.read_bytes() for path in original}, original)

    def test_native_pr_identity_requires_successful_current_git_identity_verification(self):
        self.complete_discovery_imports()
        url = "https://github.com/example/demo/pull/42"
        identity_command = ["gh", "api", "--hostname", "github.com", "--method", "GET", "user"]
        pr_command = ["gh", "api", "--hostname", "github.com", "--method", "GET", "repos/example/demo/pulls/42"]
        for case in ("mismatch", "unavailable", "same-account"):
            responses, _ = self.native_responses([])
            if case == "mismatch":
                responses[json.dumps(identity_command)]["stdout"] = json.dumps({"id": 88, "login": "another-user"})
            elif case == "unavailable":
                responses[json.dumps(identity_command)]["exit"] = 1
            responses[json.dumps(pr_command)] = {"stdout": json.dumps({
                "number": 42, "html_url": url, "head": {"sha": "head"},
                "base": {"sha": "base", "repo": {"full_name": "example/demo"}}})}
            self.stub_clients(responses)
            destination = self.root / ("native-pr-identity-" + case)
            result = self.invoke("collect", "--imports", self.import_manifest(), "--run-dir", destination, "--pr", url)
            self.assertEqual(result.returncode, 2, "PR enrichment is intentionally incomplete")
            packet = packet_in(destination)
            pr = of_kind(packet, "git_pr")
            self.assertTrue(pr["complete"])
            self.assertEqual(pr.get("identity_ref"), "git-identity" if case == "same-account" else None)
            if case != "same-account":
                gaps = [g for g in packet["gaps"] if "identity unavailable" in g["reason"]]
                self.assertEqual(len(gaps), 1, "unbound sources share one summary gap")
                self.assertEqual(gaps[0]["source"], "native_identity")
                self.assertIn("git source", gaps[0]["reason"])
                report = triage.check(destination)
                self.assertIn("missing native identity: " + pr["id"], report["provisional"])

    def test_registered_worktrees_are_discovered_once_and_missing_paths_reported(self):
        self.complete_discovery_imports()
        main, linked = self.root / "main-clone", self.root / "linked worktree; $(literal)\nfixture"
        missing = self.root / "missing-worktree"
        for path in (main, linked):
            path.mkdir()
            (path / ".git").write_text("fixture gitfile\n")
        (linked / "plans").mkdir()
        (linked / "plans" / "scope.md").write_text("Relevant tracking EXAMPLE-42\n")
        responses = {}
        listing = "".join("worktree " + str(path) + "\0\0" for path in (main, linked, missing))
        listing += "worktree " + str(self.root / "bare-repository") + "\0bare\0\0"
        for path in (main, linked):
            for command, stdout in ((["worktree", "list", "--porcelain", "-z"], listing),
                                    (["config", "--name-only", "--list"], ""), (["remote", "-v"], ""), (["status", "--porcelain=v1", "--ignore-submodules=all"], ""),
                                    (["branch", "--format=%(refname:short)"], "fixture\n")):
                responses[json.dumps(["git", "-c", "core.fsmonitor=false", "-C", str(path)] + command)] = {"stdout": stdout}
        self.stub_clients(responses)
        destination = self.root / "registered-worktrees"
        result = self.invoke("collect", "--offline", "--imports", self.import_manifest(), "--run-dir", destination,
                             "--root", main, "--root", linked, "--root", self.root / "missing-root")
        self.assertEqual(result.returncode, 2)
        packet = packet_in(destination)
        self.assertEqual([s["path"] for s in packet["local"] if "path" in s], [str(main), str(linked)])
        self.assertEqual(packet["leads"][0]["candidate_keys"], ["EXAMPLE-42"])
        self.assertTrue(any(g["source"] == "local:" + str(missing) for g in packet["gaps"]))
        self.assertTrue(any("local root inaccessible" in g["reason"] for g in packet["gaps"]))
        self.assertFalse(any("bare-repository" in g["source"] for g in packet["gaps"]))

    def test_separate_collectors_do_not_share_files_or_receipts(self):
        self.complete_discovery_imports()
        manifest = self.import_manifest()
        destinations = [self.root / "concurrent one", self.root / "concurrent two"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda dest: self.invoke("collect", "--offline", "--imports", manifest,
                                                            "--run-dir", dest), destinations))
        for destination, result in zip(destinations, results):
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            packet = packet_in(destination)
            self.assertEqual(packet["inventory"], [])
            self.assertEqual(packet["gaps"], [])
            self.assertTrue(all((destination / source["raw_path"]).is_file() for source in packet["sources"]))
        self.assertFalse(self.log.exists())

    def source(self, identifier, kind, resource, payload):
        raw = Path("raw") / (identifier + ".json")
        write_json(self.run / raw, payload)
        git = kind.startswith("git_")
        item = {"id": identifier, "service": "git" if git else "jira", "site": "github.com" if git else SITE, "kind": kind,
                "resource": resource, "captured_at": NOW, "schema": "github-rest-v3" if git else "jira-rest-v3",
                "identity_ref": "git-identity" if git else "identity", "raw_path": str(raw),
                "sha256": hashlib.sha256((self.run / raw).read_bytes()).hexdigest(),
                "fingerprint": triage.fingerprint(payload), "complete": True,
                "pagination": {"terminated": True}}
        if kind == "jira_comments":
            item["fidelity"] = "native"
        item["fingerprint"] = triage.source_fingerprint(payload, item)
        self.packet["sources"].append(item)
        return payload

    def saved(self, identifier):
        return next(source for source in self.packet["sources"] if source["id"] == identifier)

    def update_source(self, identifier, payload=None, **record):
        """Give a source another value or record, with the hash and fingerprint of a real capture."""
        item = self.saved(identifier)
        item.update(record)
        if payload is None:
            payload = json.loads((self.run / item["raw_path"]).read_text())
        write_json(self.run / item["raw_path"], payload)
        item["sha256"] = hashlib.sha256((self.run / item["raw_path"]).read_bytes()).hexdigest()
        item["fingerprint"] = triage.source_fingerprint(payload, item)

    def save(self):
        for name, value in (("packet.json", self.packet), ("decisions.json", self.decisions),
                            ("drafts.json", self.drafts), ("reviews.json", self.reviews)):
            write_json(self.run / name, value)

    def invoke(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], cwd=self.root,
                              env=self.env, text=True, capture_output=True, timeout=15)

    def check(self, success=True):
        self.save()
        result = self.invoke("check", self.run)
        if success:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(result.stdout.strip() or result.stderr.strip(), "Failure must be explained")
        self.assertFalse(self.log.exists(), "Offline check attempted an external command")
        return json.loads(result.stdout or result.stderr)

    def candidate(self, kind="fields", request=None, ready="audited", **changes):
        draft = {"id": "draft-1", "key": KEY, "kind": kind,
                 "request": request or {"fields": {"summary": "Fix the synthetic title"}},
                 "baseline": {"issue": "issue", "comments": "comments", "metadata": "metadata"},
                 "evidence": ["issue", "comments", "metadata"],
                 "decision_inputs": ["identity", "issue", "comments", "metadata"],
                 "preserved_fields": ["description", "customfield_keep"], "ready": ready,
                 "scope_hash": triage.canonical_hash(self.packet["scope"]), **changes}
        self.drafts = [draft]
        self.decisions[0].update(disposition="candidate", draft_ids=[draft["id"]])
        self.sign(draft)
        return draft

    def sign(self, draft):
        """Hash the draft as it now reads, and have it reviewed and refreshed again."""
        draft["hash"] = triage.canonical_hash({key: value for key, value in draft.items() if key != "hash"})
        self.review_and_refresh()

    def review_and_refresh(self):
        fingerprints = {source["id"]: source["fingerprint"] for source in self.packet["sources"]}
        self.reviews = [{"reviewer_id": "review-" + lens, "execution_id": "synthetic-execution-" + lens,
                         "lens": lens, "context_mode": "history_free",
                         "draft_id": draft["id"], "draft_hash": draft["hash"],
                         "evidence_fingerprints": fingerprints, "verdict": "accept"}
                        for draft in self.drafts for lens in ("evidence", "preservation")]
        self.packet["refresh"] = {"captured_at": NOW, "source_ids": list(fingerprints),
                                  "fingerprints": fingerprints}

    def artifact_candidate(self, anonymous=False):
        site = "https://cluster.example.invalid"
        if not anonymous:
            principal = "system:serviceaccount:synthetic:read-only"
            self.source("artifact-reader", "artifact_identity", "whoami", principal)
            source = self.packet["sources"][-1]
            source.update(service="kubernetes", site=site, schema="oc-whoami-json-v1")
            source.pop("identity_ref", None)
            self.update_source("artifact-reader", principal)
        artifact = {"apiVersion": "appstudio.redhat.com/v1alpha1", "kind": "Release",
                    "metadata": {"name": "synthetic-stage", "namespace": "synthetic"},
                    "status": {"conditions": [{"type": "Released", "status": "True"}]}}
        self.source("artifact", "artifact", "namespaces/synthetic/releases/synthetic-stage", artifact)
        source = self.packet["sources"][-1]
        source.update(service="kubernetes", site=site, schema="oc-release-json-v1",
                      access="anonymous_public" if anonymous else "authenticated")
        if anonymous:
            source.pop("identity_ref", None)
        else:
            source["identity_ref"] = "artifact-reader"
        self.update_source("artifact", artifact)
        draft = self.candidate()
        extra = ["artifact"] if anonymous else ["artifact-reader", "artifact"]
        draft["evidence"].extend(extra)
        draft["decision_inputs"].extend(extra)
        self.sign(draft)
        return source, artifact

    def test_authenticated_artifact_reader_is_bound_to_supporting_evidence(self):
        self.artifact_candidate()
        self.check()

    def test_artifact_import_preserves_native_payload_and_reader_capture(self):
        _, artifact = self.artifact_candidate()
        self.complete_discovery_imports()
        self.update_source("inventory", [self.issue])
        result, packet = self.offline_collect()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for identifier, expected in (("artifact", artifact), ("artifact-reader", "system:serviceaccount:synthetic:read-only")):
            source = next(source for source in packet["sources"] if source["id"] == identifier)
            actual = json.loads((self.root / "collected" / source["raw_path"]).read_text())
            self.assertEqual(actual, expected)
            original = self.saved(identifier)
            self.assertEqual((self.root / "collected" / source["raw_path"]).read_bytes(),
                             (self.run / original["raw_path"]).read_bytes())

    def test_declared_anonymous_public_artifact_does_not_invent_a_principal(self):
        self.artifact_candidate(anonymous=True)
        self.check()

    def refusals(self, cases):
        """Each case makes one thing wrong in a packet of its own; check must give that reason."""
        for reason, spoil in cases:
            with self.subTest(reason):
                self.setUp()
                spoil(self)
                self.save()
                self.assertIn(reason, triage.check(self.run)["errors"])

    def test_check_refuses_evidence_that_does_not_hold(self):
        other = "https://other.example.invalid"
        rows = lambda t: t.packet["inventory"]
        outside = lambda t: write_json(t.root / "outside.json", t.issue)
        symlink = lambda t: (outside(t), (t.run / "raw/issue.json").unlink(), (t.run / "raw/issue.json").symlink_to(t.root / "outside.json"))
        self.refusals([
            ("unsupported packet schema", lambda t: t.packet.update(schema_version=True)),
            ("duplicate source id", lambda t: t.packet["sources"].append(dict(t.saved("issue")))),
            ("contradictory duplicate native resource", lambda t: t.source("second-issue", "jira_issue", KEY, {**t.issue, "id": "102"})),
            ("raw evidence hash mismatch: issue", lambda t: write_json(t.run / "raw/issue.json", {**t.issue, "id": "102"})),
            ("source fingerprint mismatch: issue", lambda t: t.saved("issue").update(schema="another")),
            ("missing native source provenance", lambda t: t.update_source("issue", schema="")),
            ("source complete must be boolean", lambda t: t.update_source("issue", complete="true")),
            ("resource service/kind mismatch", lambda t: t.update_source("issue", service="git")),
            ("source site must identify canonical HTTPS host", lambda t: t.update_source("issue", site=SITE + "/")),
            ("complete source lacks pagination proof", lambda t: t.update_source("comments", pagination={})),
            ("invalid source: capture timestamp must include timezone", lambda t: t.update_source("issue", captured_at=NOW[:-1])),
            ("invalid source: native issue/resource identity mismatch", lambda t: t.update_source("issue", {**t.issue, "key": "EXAMPLE-99"})),
            ("invalid source: raw path must be relative and contained", lambda t: (outside(t), t.saved("issue").update(raw_path="../outside.json"))),
            ("invalid source: raw path must be relative and contained", lambda t: (outside(t), t.saved("issue").update(raw_path=str(t.root / "outside.json")))),
            ("invalid source: symlink raw paths are not permitted", symlink),
            ("invalid source: raw file missing or outside packet", lambda t: (t.run / "raw/issue.json").unlink()),
            ("dangling authenticated identity reference", lambda t: t.update_source("issue", identity_ref="missing-reader")),
            ("mixed authenticated identity/site", lambda t: t.update_source("metadata", site=other)),
            ("mixed authenticated identity/site", lambda t: (t.artifact_candidate(), t.update_source("artifact", site=other))),
            ("anonymous public capture must not invent an authenticated principal",
             lambda t: (t.artifact_candidate(), t.update_source("artifact", access="anonymous_public"))),
            ("artifact capture must explicitly declare reader access", lambda t: (t.artifact_candidate(), t.update_source("artifact", access=None))),
            ("packet/native Jira identity mismatch", lambda t: t.update_source("identity", {"accountId": "different-user"})),
            ("packet/native Git identity mismatch", lambda t: (t.source("git-identity", "git_identity", "user", {"id": 77, "login": "synthetic-user"}),
                                                              t.packet["identities"].update(github={"host": "github.com", "login": "different-user"}))),
            ("duplicate inventory key", lambda t: rows(t).append(dict(rows(t)[0]))),
            ("unsupported inventory role", lambda t: rows(t)[0].update(role="owner")),
            ("inventory omits/adds assigned native members", lambda t: t.source("inventory", "jira_inventory", "assigned", [])),
            ("inventory site differs from native query",
             lambda t: (t.source("inventory", "jira_inventory", "assigned", [t.issue]), rows(t)[0].update(site=other))),
            ("inventory active category differs from native query",
             lambda t: (t.source("inventory", "jira_inventory", "assigned", [t.issue]), rows(t)[0].update(active=False))),
        ])

    def test_check_refuses_decisions_and_drafts_that_do_not_fit_the_evidence(self):
        inputs = ["identity", "issue", "comments", "metadata"]
        self.refusals([
            ("missing active assigned decision", lambda t: t.decisions.clear()),
            ("duplicate decision key", lambda t: t.decisions.append(t.decisions[0])),
            ("orphan decision outside inventory", lambda t: t.decisions.append({**t.decisions[0], "key": "EXAMPLE-99"})),
            ("invalid disposition", lambda t: t.decisions[0].update(disposition="done")),
            ("missing decision reason", lambda t: t.decisions[0].update(reason="")),
            ("unknown decision evidence", lambda t: t.decisions[0]["evidence"].append("not-collected")),
            ("specialist work cannot enter generic draft batch", lambda t: t.packet["inventory"][0].update(role="specialist")),
            ("orphan decision draft reference", lambda t: t.decisions[0]["draft_ids"].append("draft-9")),
            ("orphan/noncandidate draft: draft-1", lambda t: (t.candidate(), t.decisions[0].update(disposition="held"))),
            ("duplicate draft id", lambda t: (t.candidate(), t.drafts.append(t.drafts[0]))),
            ("conflicting/uncombined operations on same issue", lambda t: (t.candidate(), t.drafts.append({**t.drafts[0], "id": "draft-2"}))),
            ("draft hash mismatch: draft-1", lambda t: t.candidate(ready="provisional").update(ready="audited")),
            ("draft user scope changed since review", lambda t: (t.candidate(), t.packet["scope"]["selected_context_keys"].append("EXAMPLE-99"))),
            ("missing/unknown decision inputs: draft-1", lambda t: t.candidate(decision_inputs=[*inputs, "not-collected"])),
            ("missing/unknown decision inputs: draft-1", lambda t: t.candidate(decision_inputs=[])),
            ("draft evidence missing from decision inputs", lambda t: t.candidate(evidence=["child"])),
            ("native issue/comments baseline missing from decision inputs", lambda t: t.candidate(decision_inputs=["identity", "issue", "metadata"])),
            ("native operation metadata missing from decision inputs", lambda t: t.candidate(decision_inputs=inputs[:3])),
            ("native reader identity missing from decision inputs", lambda t: t.candidate(decision_inputs=inputs[1:])),
            ("missing/wrong draft baseline jira_comments", lambda t: (t.candidate(), t.update_source("comments", resource="EXAMPLE-99"))),
            ("audited draft lacks native metadata", lambda t: (t.candidate(), t.update_source("metadata", resource="EXAMPLE-99"))),
            ("cross-site/account draft baseline", lambda t: (t.candidate(), t.update_source("issue", site="https://other.example.invalid"))),
            ("audited draft has incomplete evidence", lambda t: (t.candidate(), t.update_source("comments", complete=False))),
            ("audited draft has incomplete evidence", lambda t: (t.artifact_candidate(), t.update_source("artifact", complete=False))),
            ("audited draft lacks authenticated source identity", lambda t: (t.candidate(), t.update_source("comments", identity_ref=None))),
            ("audited draft relies on incomplete identity", lambda t: (t.candidate(), t.update_source("identity", complete=False))),
            ("native operation permission missing",
             lambda t: (t.candidate(), t.update_source("metadata", {**t.metadata, "permissions": {"EDIT_ISSUES": {"havePermission": False}}}))),
        ])

    def test_check_refuses_an_audited_claim_without_current_independent_review(self):
        unreviewed = "two independent revision-bound accepting reviews required"
        shared = "review lenses require distinct actual returned context/execution IDs"
        review = lambda t, **changes: (t.candidate(), t.reviews[1].update(changes))
        blocked = {"comments": [{"id": "9", "body": document("New blocking owner evidence."), "author": {"accountId": "synthetic-owner"}}],
                   "startAt": 0, "total": 1}
        self.refusals([
            (unreviewed, lambda t: review(t, reviewer_id="review-evidence")),
            (unreviewed, lambda t: review(t, reviewer_id=None)),
            (unreviewed, lambda t: review(t, context_mode="inherited")),
            (unreviewed, lambda t: review(t, verdict="unreviewed")),
            (unreviewed, lambda t: review(t, execution_id=None)),
            (unreviewed, lambda t: review(t, execution_id="synthetic-execution-evidence ")),
            (unreviewed, lambda t: review(t, draft_hash="0" * 64)),
            (shared, lambda t: review(t, execution_id="synthetic-execution-evidence")),
            # A second pair that shares only its reviewer does not make up for one that shares only its execution.
            (shared, lambda t: (review(t, execution_id="synthetic-execution-evidence"),
                                t.reviews.append({**t.reviews[1], "execution_id": "another", "reviewer_id": "review-evidence"}))),
            (unreviewed, lambda t: (t.candidate(), t.update_source("comments", blocked))),
            ("missing/stale decision-input final refresh: comments", lambda t: (t.candidate(), t.update_source("comments", blocked))),
            ("missing/stale decision-input final refresh: comments", lambda t: (t.candidate(), t.packet["refresh"]["source_ids"].remove("comments"))),
            ("missing final refresh cutoff", lambda t: (t.candidate(), t.packet.pop("refresh"))),
            ("refresh cutoff predates decision-input capture",
             lambda t: (t.candidate(), t.packet["refresh"].update(captured_at="2025-12-31T23:00:00Z"))),
        ])

    def test_check_refuses_requests_that_do_not_fit_the_issue(self):
        text = ["content", 0, "content", 0, "text"]
        new = document("Corrected scope.")
        def fields(**fields):
            return lambda t: t.candidate(request={"fields": fields})
        def describe(**patch):
            return lambda t: t.candidate(request={"fields": {"description": new}}, adf_changes={"description": [patch]})
        def custom(old, **fieldmeta):
            def spoil(t):
                t.issue["fields"]["customfield_1"] = old
                t.metadata["editmeta"]["fields"]["customfield_1"] = fieldmeta
                t.update_source("issue", t.issue)
                t.update_source("metadata", t.metadata)
                t.candidate(request={"fields": {"customfield_1": new}},
                            adf_changes={"customfield_1": [{"op": "append", "path": ["content"], "value": new["content"][0]}]})
            return spoil
        def move(status="3", **request):
            def spoil(t):
                t.issue["fields"]["status"]["id"] = status
                t.update_source("issue", t.issue)
                t.candidate("transition", request)
            return spoil
        def linked(t):
            t.issue["fields"]["description"]["content"].append({"type": "inlineCard", "attrs": {"url": "https://example.invalid/pull/1"}})
            t.update_source("issue", t.issue)
            fields(description=new)(t)
        done, fixed = {"id": "31"}, {"id": "1"}
        self.refusals([
            ("unsupported operation kind", lambda t: t.candidate("assign", {"assignee": "synthetic-user"})),
            ("invalid fields request", fields()),
            ("invalid fields request", lambda t: t.candidate(request={"fields": {"summary": "New"}, "update": {}})),
            ("unsupported field mutation: assignee", fields(assignee=None)),
            ("unsupported field mutation: status", fields(status={"id": "100"})),
            ("field missing from native baseline: customfield_9", fields(customfield_9=new)),
            ("no-op field mutation: summary", fields(summary="Fix the synthetic title typo")),
            ("invalid summary", fields(summary=" ")),
            ("preserved field included in mutation", lambda t: t.candidate(preserved_fields=["summary"])),
            ("only native ADF description/link changes supported", fields(description="Plain text")),
            ("existing content link removed", linked),
            ("ADF changes require explicit exact patches", fields(description=new)),
            ("append target must be ADF content list", describe(op="append", path=text, value=paragraph("More."))),
            ("ADF replacements only change existing text values; attrs/marks/unknown nodes preserved",
             describe(op="replace", path=["content"], old=[], value="Corrected scope.")),
            ("ADF exact old text mismatch", describe(op="replace", path=text, old="Other scope.", value="Corrected scope.")),
            ("invalid ADF patch: list index out of range", describe(op="replace", path=["content", 9, "text"], old="", value="")),
            ("empty custom ADF field requires editable native textarea metadata", custom(None, operations=["set"], schema={"type": "string"})),
            ("custom field lacks native ADF/textarea support", custom(7, operations=["set"], schema={"type": "number"})),
            ("field not editable in native metadata", custom(document("Old scope."), operations=[])),
            ("invalid native comment request", lambda t: t.candidate("comment", {"body": "Plain text"})),
            ("unverified comment visibility policy", lambda t: t.candidate("comment", {
                "body": document("Restricted owner report."), "visibility": {"type": "role", "value": "Engineering"}})),
            ("invalid transition request", move(transition="31")),
            ("unexpected transition fields", move(transition=done, fields={"resolution": fixed, "summary": "New"})),
            ("transition not in current native metadata", move(transition={"id": "99"})),
            ("no-op workflow transition", move("100", transition=done)),
            ("missing required transition field", move(transition=done)),
            ("required/terminal transition lacks explicit resolution", move(transition=done, fields={"resolution": {}})),
            ("resolution not in current allowed values", move(transition=done, fields={"resolution": {"id": "unknown"}})),
        ])

    def test_accurate_tracking_needs_no_drafts(self):
        self.check()

    def test_held_issue_is_valid_not_a_forced_batch(self):
        self.decisions[0]["disposition"] = "held"
        self.decisions[0]["reason"] = "Owner evidence is inaccessible."
        self.check()

    def test_minimal_title_edit_is_audited_at_capture_cutoff(self):
        self.candidate()
        self.check()

    def test_explicit_collection_records_deduplicated_focus_without_context_authorization(self):
        destination = self.root / "scoped-collected"
        result = self.invoke("collect", "--offline", "--imports", self.import_manifest(),
                             "--run-dir", destination, "--issue", KEY, "--issue", KEY)
        self.assertEqual(result.returncode, 2)  # Missing global discovery remains a named gap.
        packet = packet_in(destination)
        self.assertEqual(packet["scope"]["triage_keys"], [KEY])
        self.assertEqual(packet["scope"]["selected_context_keys"], [])
        self.assertEqual([row["key"] for row in packet["inventory"]], [KEY])
        self.assertFalse(self.log.exists(), "Offline focused collection called native clients")

    def test_scoped_draft_does_not_require_unselected_active_decisions(self):
        self.packet["scope"]["triage_keys"] = [KEY]
        self.packet["inventory"].append({"key": "EXAMPLE-99", "role": "assigned", "active": True,
                                         "site": SITE})
        self.candidate()
        self.assertEqual(self.check()["audited_drafts"], ["draft-1"])
        del self.packet["scope"]["triage_keys"]
        self.candidate()
        self.assertIn("missing active assigned decision", self.check(False)["errors"])

    def test_drafts_outside_explicit_triage_focus_are_rejected(self):
        self.packet["scope"]["triage_keys"] = ["EXAMPLE-99"]
        self.packet["inventory"].append({"key": "EXAMPLE-99", "role": "context", "active": True})
        self.decisions.append({"key": "EXAMPLE-99", "disposition": "held", "reason": "Needs evidence.",
                               "evidence": [], "draft_ids": []})
        self.candidate()
        self.assertIn("draft outside declared triage scope", self.check(False)["errors"])

    def test_explicit_triage_focus_rejects_empty_malformed_duplicate_or_unknown_keys(self):
        for focus in (None, [], "EXAMPLE-17", {}, [None], [17], ["invalid"], [KEY, KEY], ["EXAMPLE-99"]):
            with self.subTest(focus=focus):
                self.packet["scope"]["triage_keys"] = focus
                self.assertTrue(any("triage scope" in error for error in self.check(False)["errors"]))

    def test_explicit_done_context_issue_still_requires_a_decision(self):
        self.packet["inventory"].append({"key": "EXAMPLE-99", "role": "context", "active": False})
        self.packet["scope"]["triage_keys"] = [KEY, "EXAMPLE-99"]
        self.assertIn("missing scoped triage decision", self.check(False)["errors"])
        self.decisions.append({"key": "EXAMPLE-99", "disposition": "no_change", "reason": "Already complete.",
                               "evidence": [], "draft_ids": []})
        self.check()

    def test_explicit_context_requires_exact_unique_keys(self):
        self.issue["fields"]["assignee"] = {"accountId": "another-owner"}
        self.update_source("issue", self.issue)
        for keys in (KEY + "0", [KEY, KEY], [KEY, 1], {KEY: True}):
            self.packet["scope"]["selected_context_keys"] = keys
            self.candidate()
            self.assertEqual(self.check(False)["audited_drafts"], [])

    def test_saved_flat_comments_must_cover_issue_count(self):
        self.issue["fields"]["comment"] = {"total": 2, "comments": []}
        self.update_source("issue", self.issue)
        self.update_source("comments", [])
        self.candidate()
        self.assertIn("0 of the 2 comments", str(self.check(False)["errors"]))
        self.update_source("comments", self.comments)
        self.candidate()
        self.check()

    def test_bad_draft_rows_preserve_diagnostics(self):
        draft = self.candidate()
        del draft["id"]
        self.drafts.extend([None, {"id": []}, {"id": "other", "key": []}])
        self.decisions[0]["reason"] = ""
        errors = self.check(False)["errors"]
        self.assertIn("missing decision reason", errors)
        for index in range(4):
            self.assertIn(f"malformed draft at index {index}", errors)

    def test_explicit_triage_focus_never_authorizes_other_owner_draft(self):
        self.packet["scope"]["triage_keys"] = [KEY]
        self.issue["fields"]["assignee"] = {"accountId": "another-owner"}
        self.update_source("issue", self.issue)
        self.candidate()
        self.assertIn("audited draft lacks ownership/explicit context scope", self.check(False)["errors"])
        self.packet["scope"]["selected_context_keys"] = [KEY]
        self.candidate()
        self.assertEqual(self.check()["audited_drafts"], ["draft-1"])

    def test_changed_triage_focus_invalidates_reviewed_scope_hash(self):
        self.packet["scope"]["triage_keys"] = [KEY]
        self.candidate()
        del self.packet["scope"]["triage_keys"]
        self.assertIn("draft user scope changed since review", self.check(False)["errors"])

    def test_audited_scope_requires_actual_nonempty_user_request(self):
        for user_request in (None, "", "   ", [], {"inferred": "audit"}):
            with self.subTest(user_request=user_request):
                self.packet["scope"]["user_request"] = user_request
                self.candidate()
                self.assertIn("audited draft lacks recorded user request", self.check(False)["errors"])
        self.packet["scope"]["user_request"] = "Correct this synthetic issue's title."
        self.candidate()
        self.assertEqual(self.check()["audited_drafts"], ["draft-1"])

    def test_explicit_candidate_supporting_evidence_requires_review_and_refresh(self):
        child = copy.deepcopy(self.issue)
        child.update(id="102", key="EXAMPLE-18")
        child["fields"]["status"] = {"id": "100", "statusCategory": {"key": "done"}}
        self.source("child", "jira_issue", child["key"], child)
        self.decisions[0]["evidence"].append("child")
        self.decisions[0]["reason"] = "The required child is complete, so the target can close."
        draft = self.candidate("transition", {"transition": {"id": "31"}, "fields": {"resolution": {"id": "1"}}})
        for review in self.reviews:
            review["evidence_fingerprints"] = {key: value for key, value in review["evidence_fingerprints"].items() if key != "child"}
        self.packet["refresh"]["source_ids"].remove("child")
        self.packet["refresh"]["fingerprints"].pop("child", None)
        self.assertIn("candidate decision evidence missing from decision inputs", self.check(False)["errors"])
        draft["decision_inputs"].append("child")
        self.sign(draft)
        self.assertEqual(self.check()["audited_drafts"], ["draft-1"])
        child["fields"]["status"] = {"id": "3", "statusCategory": {"key": "indeterminate"}}
        self.update_source("child", child)
        result = self.check(False)
        self.assertIn("missing/stale decision-input final refresh: child", result["errors"])
        self.assertIn("two independent revision-bound accepting reviews required", result["errors"])

    def test_unknown_native_status_category_cannot_skip_assigned_decisions(self):
        native = copy.deepcopy(self.issue)
        native["fields"].pop("status")
        self.source("inventory", "jira_inventory", "assigned", [native])
        self.packet["inventory"][0]["active"] = False
        self.decisions = []
        self.assertIn("unknown assigned status category cannot exclude decision accounting", self.check(False)["errors"])
        self.packet["inventory"][0]["active"] = True
        self.assertIn("missing active assigned decision", self.check(False)["errors"])
        self.decisions = [{"key": KEY, "disposition": "held", "reason": "Native status category is unavailable.",
                           "evidence": ["inventory"], "draft_ids": []}]
        self.assertIn("unknown native assigned status category: " + KEY, self.check()["provisional"])

    def test_assigned_specialist_keeps_coverage_and_requires_a_disposition(self):
        self.source("inventory", "jira_inventory", "assigned", [self.issue])
        self.packet["inventory"][0]["role"] = "specialist"
        self.decisions[0]["disposition"] = "specialist"
        self.decisions[0]["reason"] = "Substantive specialist audit is outside this skill."
        self.check()
        self.decisions = []
        self.check(False)

    def test_accepting_review_pair_is_independent_of_ledger_order(self):
        for lens in ("evidence", "preservation"):
            for shared in ("reviewer_id", "execution_id"):
                with self.subTest(lens=lens, shared=shared):
                    self.candidate()
                    index = 0 if lens == "evidence" else 1
                    dependent = copy.deepcopy(self.reviews[index])
                    dependent[shared] = self.reviews[1 - index][shared]
                    self.reviews.insert(0, dependent)
                    self.assertEqual(self.check()["audited_drafts"], ["draft-1"])

    def test_accepting_review_pair_does_not_override_current_material_objection(self):
        for verdict in ("hold", "revise"):
            with self.subTest(verdict=verdict):
                self.candidate()
                objection = copy.deepcopy(self.reviews[0])
                objection.update(reviewer_id="objecting-reviewer", execution_id="objecting-context", verdict=verdict)
                self.reviews.append(objection)
                self.assertIn("unresolved material reviewer objection", self.check(False)["errors"])

    def test_request_changed_after_review_is_rejected(self):
        draft = self.candidate()
        draft["request"]["fields"]["summary"] = "Different unreviewed title"
        draft["hash"] = triage.canonical_hash({key: value for key, value in draft.items() if key != "hash"})
        self.check(False)

    def test_invalid_refresh_cutoff_is_rejected(self):
        self.candidate()
        self.packet["refresh"]["captured_at"] = "not-a-timestamp"
        self.check(False)

    def test_terminal_transition_with_valid_resolution(self):
        self.candidate("transition", {"transition": {"id": "31"}, "fields": {"resolution": {"id": "1"}}})
        self.check()

    def test_nonterminal_transition_required_resolution_requires_allowed_id(self):
        self.metadata["transitions"][0]["to"]["statusCategory"]["key"] = "indeterminate"
        self.update_source("metadata", self.metadata)
        for resolution in (None, {}, {"id": ""}, {"id": "unavailable"}, "1"):
            with self.subTest(resolution=resolution):
                self.candidate("transition", {"transition": {"id": "31"}, "fields": {"resolution": resolution}})
                self.check(False)
        self.candidate("transition", {"transition": {"id": "31"}, "fields": {"resolution": {"id": "1"}}})
        self.assertEqual(self.check()["audited_drafts"], ["draft-1"])

    def test_exact_existing_comment_is_not_a_new_delta(self):
        body = document("The merged source already meets the original acceptance.")
        self.metadata["comment_visibility"] = {"requested": None}
        self.update_source("metadata", self.metadata)
        self.candidate("comment", {"body": body})
        self.check()
        self.comments["comments"] = [{"id": "7", "body": body, "author": {"accountId": "synthetic-owner"}}]
        self.comments["total"] = 1
        self.update_source("comments", self.comments)
        self.review_and_refresh()
        self.check(False)

    def test_duplicate_restricted_comment_is_found_however_the_group_is_named(self):
        body = document("The merged source already meets the original acceptance.")
        self.comments.update(total=1, comments=[{
            "id": "7", "body": body, "author": {"accountId": "synthetic-owner"},
            "visibility": {"type": "group", "value": "Synthetic Staff", "identifier": "synthetic-staff"}}])
        self.update_source("comments", self.comments)
        for visibility, duplicate in [({"type": "group", "value": "Synthetic Staff"}, True),
                                      ({"type": "group", "identifier": "synthetic-staff"}, True),
                                      ({"type": "role", "value": "Synthetic Staff"}, False),
                                      ({"type": "group", "value": "Other Staff"}, False), (None, False)]:
            with self.subTest(visibility=visibility):
                self.metadata["comment_visibility"] = {"requested": visibility}
                self.update_source("metadata", self.metadata)
                self.candidate("comment", {"body": body, "visibility": visibility})
                self.assertEqual(self.check(not duplicate)["errors"], ["exact duplicate comment"] if duplicate else [])

    def test_authored_files_must_be_lists(self):
        for name in ("decisions", "drafts", "reviews"):
            with self.subTest(name):
                self.setUp()
                setattr(self, name, {})
                self.assertEqual(self.check(False)["errors"], ["decision/draft/review files must be lists"])

    def test_malformed_draft_is_named_and_the_rest_of_the_report_kept(self):
        draft = self.candidate("transition", {"transition": "31"})
        for changes, reason in (({}, "invalid transition request"),
                                ({"baseline": {**draft["baseline"], "issue": "comments"}}, "missing/wrong draft baseline jira_issue"),
                                ({"request": ["31"]}, "unknown decision evidence")):
            with self.subTest(reason):
                self.decisions[0]["evidence"] = ["issue", "not-collected"]
                draft.update(changes)
                self.sign(draft)
                errors = self.check(False)["errors"]
                self.assertIn(reason, errors)
                self.assertTrue(any(e.startswith("malformed draft, or review or refresh of it: draft-1: ") for e in errors), errors)

    def test_missing_edit_metadata_allows_only_provisional_draft(self):
        draft = self.candidate(ready="provisional")
        del draft["baseline"]["metadata"]
        draft["evidence"] = ["issue", "comments"]
        draft["decision_inputs"] = ["issue", "comments"]
        draft["hash"] = triage.canonical_hash({key: value for key, value in draft.items() if key != "hash"})
        self.reviews = []
        del self.packet["refresh"]
        self.check()

    def test_description_edit_preserves_cards_unknown_nodes_and_content_links(self):
        old = self.issue["fields"]["description"]
        old["content"].append({"type": "paragraph", "content": [
            {"type": "inlineCard", "attrs": {"url": "https://github.example.invalid/a/b/pull/3"}},
            {"type": "futureNode", "attrs": {"opaque": {"keep": [1, "value"]}}},
        ]})
        self.update_source("issue", self.issue)
        edited = copy.deepcopy(old)
        edited["content"][0]["content"][0]["text"] = "Keep the corrected supported scope."
        draft = self.candidate(request={"fields": {"description": edited}})
        draft["preserved_fields"] = ["customfield_keep"]
        draft["adf_changes"] = {"description": [{"op": "replace", "path": ["content", 0, "content", 0, "text"],
                                                 "old": "Keep this supported scope.",
                                                 "value": "Keep the corrected supported scope."}]}
        self.sign(draft)
        self.check()
        edited["content"][1]["content"][0]["attrs"]["url"] = "https://wrong.invalid/a"
        self.sign(draft)
        self.check(False)

    def test_declared_text_change_cannot_also_change_unrelated_text_or_opaque_attrs(self):
        old = self.issue["fields"]["description"]
        old["content"].extend([paragraph("Unrelated commitment must remain."),
                               {"type": "futureNode", "attrs": {"opaque": "preserve"}}])
        self.update_source("issue", self.issue)
        edited = copy.deepcopy(old)
        edited["content"][0]["content"][0]["text"] = "Corrected scope."
        draft = self.candidate(request={"fields": {"description": edited}})
        draft["preserved_fields"] = ["customfield_keep"]
        draft["adf_changes"] = {"description": [{"op": "replace", "path": ["content", 0, "content", 0, "text"],
                                                 "old": "Keep this supported scope.", "value": "Corrected scope."}]}
        self.sign(draft)
        self.check()
        for index, change in ((1, paragraph("Removed the unrelated commitment.")),
                              (2, {"type": "futureNode", "attrs": {"opaque": "changed"}})):
            with self.subTest(node=index):
                original = edited["content"][index]
                edited["content"][index] = change
                self.sign(draft)
                self.check(False)
                edited["content"][index] = original

    def test_declared_adf_patches_cannot_enter_opaque_attrs_or_marks(self):
        old = self.issue["fields"]["description"]
        old["content"].append({"type": "futureNode", "attrs": {
            "parameters": {"type": "text", "text": "Keep opaque text.", "content": []}}})
        old["content"][0]["content"][0]["marks"] = [{"type": "futureMark", "attrs": {
            "parameters": {"type": "text", "text": "Keep opaque text.", "content": []}}}]
        self.update_source("issue", self.issue)
        paths = (["content", 1, "attrs", "parameters"],
                 ["content", 0, "content", 0, "marks", 0, "attrs", "parameters"])
        for prefix in paths:
            for operation in ("replace", "append"):
                with self.subTest(path=prefix, operation=operation):
                    edited = copy.deepcopy(old)
                    cursor = edited
                    for part in prefix:
                        cursor = cursor[part]
                    if operation == "replace":
                        patch = {"op": operation, "path": prefix + ["text"],
                                 "old": "Keep opaque text.", "value": "Changed opaque text."}
                        cursor["text"] = patch["value"]
                    else:
                        patch = {"op": operation, "path": prefix + ["content"],
                                 "value": paragraph("Changed opaque content.")}
                        cursor["content"].append(patch["value"])
                    draft = self.candidate(request={"fields": {"description": edited}})
                    draft["preserved_fields"] = ["customfield_keep"]
                    draft["adf_changes"] = {"description": [patch]}
                    self.sign(draft)
                    result = self.check(False)
                    self.assertIn("ADF patch path must traverse only content children with nonnegative integer indices",
                                  result["errors"])

    def test_adf_patch_indices_are_nonnegative_exact_integers(self):
        old = self.issue["fields"]["description"]
        old["content"].append(paragraph("Second paragraph."))
        self.update_source("issue", self.issue)
        edited = copy.deepcopy(old)
        edited["content"][1]["content"][0]["text"] = "Corrected paragraph."
        for index in (-1, True):
            with self.subTest(index=index):
                draft = self.candidate(request={"fields": {"description": edited}})
                draft["preserved_fields"] = ["customfield_keep"]
                draft["adf_changes"] = {"description": [{"op": "replace",
                    "path": ["content", index, "content", 0, "text"],
                    "old": "Second paragraph.", "value": "Corrected paragraph."}]}
                self.sign(draft)
                self.check(False)

    def test_nested_adf_append_preserves_unknown_nodes_and_attributes(self):
        old = self.issue["fields"]["description"]
        old["content"].append({"type": "futureNode", "attrs": {"opaque": {"keep": [1, "value"]}},
                               "content": [paragraph("Keep nested content.")]})
        self.update_source("issue", self.issue)
        edited = copy.deepcopy(old)
        added = paragraph("Append useful nested content.")
        edited["content"][1]["content"].append(added)
        draft = self.candidate(request={"fields": {"description": edited}})
        draft["preserved_fields"] = ["customfield_keep"]
        draft["adf_changes"] = {"description": [{"op": "append", "path": ["content", 1, "content"],
                                                 "value": added}]}
        self.sign(draft)
        self.check()

    def test_native_comment_visibility_supports_public_group_and_role_forms(self):
        cases = [None,
                 {"type": "role", "value": "Engineering"},
                 {"type": "role", "identifier": "Engineering"},
                 {"type": "role", "value": "Engineering", "identifier": "Engineering"},
                 {"type": "group", "value": "jira-developers"},
                 {"type": "group", "identifier": "synthetic-group-id"},
                 {"type": "group", "value": "jira-developers", "identifier": "synthetic-group-id"},
                 {"type": "group", "value": "jira-developers", "identifier": None}]
        for visibility in cases:
            with self.subTest(visibility=visibility):
                self.metadata["comment_visibility"] = {"requested": visibility}
                self.update_source("metadata", self.metadata)
                request = {"body": document("Useful restricted tracking correction."), "visibility": visibility}
                self.candidate("comment", request)
                self.assertEqual(self.check()["audited_drafts"], ["draft-1"])
                if visibility is None:
                    del request["visibility"]
                    self.candidate("comment", request)
                    self.check()

    def test_matching_visibility_policy_cannot_authorize_malformed_native_shape(self):
        cases = ["Engineering", [], False, {}, {"value": "Engineering"},
                 {"type": "user", "value": "Engineering"},
                 {"type": ["role"], "value": "Engineering"},
                 {"type": "role"}, {"type": "role", "value": " "},
                 {"type": "group", "identifier": None},
                 {"type": "group", "identifier": 42},
                 {"type": "role", "value": False, "identifier": "Engineering"}]
        for visibility in cases:
            with self.subTest(visibility=visibility):
                self.metadata["comment_visibility"] = {"requested": visibility}
                self.update_source("metadata", self.metadata)
                self.candidate("comment", {"body": document("Useful tracking correction."), "visibility": visibility})
                result = self.check(False)
                self.assertIn("invalid native comment visibility", result["errors"])
                self.assertEqual(result["audited_drafts"], [])

    def test_comment_document_cannot_contain_scalar_adf_nodes(self):
        self.metadata["comment_visibility"] = {"requested": None}
        self.update_source("metadata", self.metadata)
        body = document("Useful update.")
        draft = self.candidate("comment", {"body": body})
        self.check()
        body["content"].append("not-an-ADF-node")
        self.sign(draft)
        self.check(False)

    def test_a_draft_without_edit_metadata_stays_provisional(self):
        for editmeta in (None, {"fields": None}, {"fields": {"summary": None}}):
            with self.subTest(editmeta=editmeta):
                self.metadata["editmeta"] = editmeta
                self.update_source("metadata", self.metadata)
                self.candidate(request={"fields": {"summary": "Clearer summary"}}, ready="provisional")
                self.assertEqual(self.check()["audited_drafts"], [])

    def test_comment_needs_words_a_mention_or_a_link(self):
        self.metadata["comment_visibility"] = {"requested": None}
        self.update_source("metadata", self.metadata)
        for useful, nodes in ((False, []), (False, [{"type": "text", "text": " "}, {"type": "hardBreak"}]),
                              (False, [{"type": "hardBreak", "content": [{"type": "text", "text": "never shown"}]}]),
                              (True, [{"type": "text", "text": "Fixed."}]),
                              (True, [{"type": "mention", "attrs": {"id": "synthetic-owner", "text": "@Owner"}}]),
                              (True, [{"type": "inlineCard", "attrs": {"url": "https://example.invalid/pull/1"}}])):
            with self.subTest(nodes=nodes):
                self.candidate("comment", {"body": {"version": 1, "type": "doc", "content": [{"type": "paragraph", "content": nodes}]}})
                self.assertEqual(self.check(useful)["errors"], [] if useful else ["empty native comment"])

    def test_missing_pr_link_in_empty_native_textarea_can_be_drafted(self):
        field = "customfield_10123"
        link = "https://github.com/example/demo/pull/42"
        node = {"type": "paragraph", "content": [{"type": "inlineCard", "attrs": {"url": link}}]}
        self.metadata["editmeta"]["fields"][field] = {
            "operations": ["set"], "schema": {"type": "string",
                                               "custom": "com.atlassian.jira.plugin.system.customfieldtypes:textarea"},
        }
        self.update_source("metadata", self.metadata)
        for old in (None, ""):
            with self.subTest(old=old):
                self.issue["fields"][field] = old
                self.update_source("issue", self.issue)
                new = {"version": 1, "type": "doc", "content": [node]}
                draft = self.candidate(request={"fields": {field: new}})
                draft["adf_changes"] = {field: [{"op": "append", "path": ["content"], "value": node}]}
                self.sign(draft)
                self.check()

    def test_description_link_append_requires_a_missing_link(self):
        old_node = {"type": "paragraph", "content": [{"type": "inlineCard", "attrs": {
            "url": "https://github.com/example/demo/pull/42"}}]}
        self.issue["fields"]["description"] = {"version": 1, "type": "doc", "content": [old_node]}
        self.update_source("issue", self.issue)
        for link, valid in (("https://github.com/example/demo/pull/42", False),
                            ("https://github.com/example/demo/pull/43", True)):
            with self.subTest(link=link):
                node = {"type": "paragraph", "content": [{"type": "inlineCard", "attrs": {"url": link}}]}
                new = copy.deepcopy(self.issue["fields"]["description"])
                new["content"].append(node)
                draft = self.candidate(request={"fields": {"description": new}})
                draft["preserved_fields"] = ["customfield_keep"]
                draft["adf_changes"] = {"description": [{"op": "append", "path": ["content"], "value": node}]}
                self.sign(draft)
                result = self.check(valid)
                if not valid:
                    self.assertIn("existing content link appended again", result["errors"])

    def test_bogus_writer_command_never_falls_through_to_service(self):
        result = self.invoke("apply", self.run)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.log.exists())

    def test_native_pr_identity_must_match_envelope_repository_and_number(self):
        self.packet["identities"]["github"] = {"host": "github.com", "login": "synthetic-user", "id": 77}
        self.source("git-identity", "git_identity", "user", {"id": 77, "login": "synthetic-user"})
        self.packet["sources"][-1].update(service="git", site="github.com", identity_ref="git-identity")
        pr = {"number": 42, "html_url": "https://github.com/example/demo/pull/42", "state": "open",
              "merged_at": None, "draft": True,
              "head": {"sha": "a" * 40, "repo": {"full_name": "example/demo"}},
              "base": {"sha": "b" * 40, "ref": "main", "repo": {"full_name": "example/demo"}}}
        self.source("pr", "git_pr", "example/demo#42", pr)
        self.packet["sources"][-1].update(service="git", site="github.com", identity_ref="git-identity")
        draft = self.candidate()
        draft["evidence"].append("pr")
        draft["decision_inputs"].extend(["git-identity", "pr"])
        self.sign(draft)
        self.check()
        pr.update(number=43, html_url="https://github.com/elsewhere/other/pull/43")
        self.update_source("pr", pr)
        self.review_and_refresh()
        self.check(False)

    def test_explicit_pr_url_in_another_case_is_captured(self):
        responses, _ = self.native_responses([])
        pr = {"number": 42, "html_url": "https://github.com/example/demo/pull/42", "head": {"sha": "a" * 40},
              "base": {"sha": "b" * 40, "repo": {"full_name": "example/demo"}}}
        responses[json.dumps(["gh", "api", "--hostname", "github.com", "--method", "GET",
                              "repos/Example/Demo/pulls/42"])] = {"stdout": json.dumps(pr)}
        self.stub_clients(responses)
        destination = self.root / "pr-case"
        self.invoke("collect", "--pr", "https://github.com/Example/Demo/pull/42", "--run-dir", destination)
        packet = packet_in(destination)
        self.assertEqual([s["resource"] for s in packet["sources"] if s["kind"] == "git_pr"], ["example/demo#42"])
        self.assertTrue(triage.check(destination)["valid"])

    def test_explicit_pr_url_in_another_case_is_the_imported_pr(self):
        old = {"number": 42, "html_url": "https://github.com/example/demo/pull/42", "head": {"sha": "old-head"},
               "base": {"sha": "base", "repo": {"full_name": "example/demo"}}}
        url = "https://github.com/Example/Demo/pull/42"
        argv = ["gh", "api", "--hostname", "github.com", "--method", "GET", "repos/%s/pulls/42"]
        self.complete_discovery_imports()
        self.source("selected-pr", "git_pr", "example/demo#42", old)
        source = self.packet["sources"][-1]
        for name, resource in (("same", "example/demo#42"), ("upper", "EXAMPLE/demo#42")):
            source["resource"] = resource
            with self.subTest(resource=resource, offline=True):
                destination = self.root / ("offline-" + name)
                result = self.invoke("collect", "--offline", "--imports", self.import_manifest(), "--run-dir", destination, "--pr", url)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            with self.subTest(resource=resource, offline=False):
                responses, _ = self.native_responses([])
                fresh = {**old, "head": {"sha": "fresh-head"}}
                for repo in ("Example/Demo", "example/demo"):
                    responses[json.dumps([*argv[:-1], argv[-1] % repo])] = {"stdout": json.dumps(fresh)}
                self.stub_clients(responses)
                destination = self.root / ("online-" + name)
                self.invoke("collect", "--imports", self.import_manifest(), "--run-dir", destination,
                            "--pr", url, "--pr", url.lower())
                self.log.unlink()
                packet = packet_in(destination)
                (selected,) = [s for s in packet["sources"] if s["kind"] == "git_pr"]
                self.assertEqual(selected["resource"], "example/demo#42")
                self.assertEqual(json.loads((destination / selected["raw_path"]).read_text())["head"]["sha"], "fresh-head")
                self.assertTrue(triage.check(destination)["valid"])

    def test_audited_jira_sources_require_one_canonical_https_host(self):
        for site in ("http://jira.example.invalid", "https://jira.example.invalid/other/instance?x=1",
                     "https://jira.example.invalid/", "https://JIRA.example.invalid", SITE):
            with self.subTest(site=site):
                self.packet["identities"]["jira"]["site"] = site
                self.packet["inventory"][0]["site"] = site
                for source in self.packet["sources"]:
                    source["site"] = site
                    payload = triage.read_source(self.run / source["raw_path"], source)
                    self.update_source(source["id"], payload)
                self.candidate()
                result = self.check(site == SITE)
                if site != SITE:
                    self.assertEqual(result["audited_drafts"], [])

    def test_source_identity_change_invalidates_review_even_when_native_payload_matches(self):
        self.candidate()
        self.check()
        for source in self.packet["sources"]:
            source["site"] = "https://another-site.example.invalid"
            self.update_source(source["id"], self.identity if source["id"] == "identity" else
                               {"issue": self.issue, "comments": self.comments, "metadata": self.metadata}[source["id"]])
        self.packet["identities"]["jira"]["site"] = "https://another-site.example.invalid"
        self.packet["inventory"][0]["site"] = "https://another-site.example.invalid"
        self.check(False)

    def test_ordinary_native_transport_and_raw_format_changes_preserve_semantic_review(self):
        self.candidate()
        self.check()
        transport = copy.deepcopy(self.issue)
        transport.update(self="https://new-gateway.invalid/issue/101", lastViewed="later transport metadata")
        source = self.saved("issue")
        raw = self.run / source["raw_path"]
        raw.write_text(json.dumps(transport, indent=4) + "\n", encoding="utf-8")
        source["sha256"] = hashlib.sha256(raw.read_bytes()).hexdigest()
        source["fingerprint"] = triage.source_fingerprint(transport, source)
        self.check()

    def test_artifact_same_json_with_different_raw_bytes_invalidates_old_review(self):
        source, artifact = self.artifact_candidate()
        self.check()
        raw = self.run / source["raw_path"]
        raw.write_text(json.dumps(artifact, indent=4) + "\n", encoding="utf-8")
        source["sha256"] = hashlib.sha256(raw.read_bytes()).hexdigest()
        source["fingerprint"] = triage.source_fingerprint(artifact, source)
        self.check(False)

    def test_reader_principal_change_invalidates_old_reviews_for_selected_context(self):
        self.packet["scope"]["selected_context_keys"] = [KEY]
        self.candidate()
        self.check()
        self.identity["accountId"] = "another-native-reader"
        self.packet["identities"]["jira"]["account_id"] = "another-native-reader"
        self.update_source("identity", self.identity)
        self.check(False)

    def test_changed_coverage_proof_invalidates_review_even_when_raw_content_matches(self):
        self.candidate()
        self.check()
        source = self.saved("comments")
        source["pagination"]["capture_method"] = "new-complete-native-capture"
        self.update_source("comments", self.comments)
        self.check(False)


class PureContracts(unittest.TestCase):
    def test_native_shapes_are_refused_by_name(self):
        def page(start, ids, total, last, size=2):
            return {"startAt": start, "maxResults": size, "total": total, "isLast": last,
                    "comments": [{"id": i, "body": document("Note."), "author": {"accountId": "synthetic-owner"}} for i in ids]}
        issue, note = {"id": "1", "key": KEY, "fields": {}}, page(0, ["1"], 1, True)["comments"][0]
        for kind, value, reason in (
                ("jira_worklog", {}, "unsupported resource kind"),
                ("jira_issue", [], "native resource must be an object"),
                ("jira_issue", {"key": KEY}, "native issue key/fields are required"),
                ("jira_identity", {"accountId": True}, "native Jira accountId is required"),
                ("git_identity", {"login": "synthetic-user", "id": True}, "native Git identity is required"),
                ("git_pr", {"number": 1, "head": {"sha": "a"}}, "native PR number/head/base SHAs"),
                ("git_checks", {}, "native checks and commit statuses must be separate lists"),
                ("artifact_identity", " ", "artifact reader identity must retain"),
                ("artifact", {}, "artifact capture must retain"),
                ("jira_inventory", {"values": []}, "unsupported native response shape"),
                ("jira_inventory", [issue, [issue]], "unsupported paginated list shape"),
                ("jira_inventory", {"issues": [issue], "isLast": False}, "capture is incomplete"),
                ("jira_inventory", [issue, {**issue, "id": "2"}], "repeated native inventory Jira keys"),
                ("git_search", [{"id": True}], "missing/malformed resource identities"),
                ("git_search", [{"id": 1}, {"id": "1"}], "missing/repeated resource identities"),
                ("jira_history", [{"id": "1"}], "native changelog items missing"),
                ("jira_comments", [{**note, "body": None}], "native comment body missing or malformed"),
                ("jira_comments", {"comments": [], "startAt": 0, "total": False}, "native comment page requires total"),
                ("jira_comments", {"comments": [], "startAt": 0}, "native comment page requires total"),
                ("jira_comments", {"comments": [], "startAt": 50, "total": 0}, "native comment page requires total"),
                ("jira_comments", [page(0, ["1", "2"], 3, False), page(3, ["3"], 3, True)], "missing/repeated/skipped native comment page offset"),
                ("jira_comments", [page(0, ["1", "2"], 3, False), page(0, ["3"], 3, True)], "missing/repeated/skipped native comment page offset"),
                ("jira_comments", [page(0, ["1", "2"], 3, False), page(2, ["3", "4"], 4, True)], "comment total changed during paging"),
                ("jira_comments", [page(0, ["1"], 3, False), page(2, ["2"], 3, True)], "advertised rows are missing or extra"),
                ("jira_comments", [page(0, ["1"], 3, False), page(2, ["2", "3"], 3, True)], "advertised rows are missing or extra"),
                ("jira_comments", [page(0, ["1", "2"], 3, True), page(2, ["3"], 3, True)], "termination missing/contradictory"),
                ("jira_comments", [page(0, ["1", "2"], 3, False), page(2, ["3"], 3, False)], "termination missing/contradictory"),
                ("jira_comments", [page(0, ["1", "2"], 3, True)], "native comment page count does not match total")):
            with self.subTest(reason=reason, kind=kind), self.assertRaisesRegex(ValueError, reason):
                triage.validate_shape(kind, value)
        for text, reason in ((" ", "empty native comment JSON stream"), ("{} {}", "multiple JSON documents only supported")):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, reason):
                triage.decode_comments(text)

    def test_resources_and_sites_have_exact_names(self):
        pr = {"number": 1, "html_url": "https://github.com/example/demo/pull/1", "base": {"repo": {"full_name": "example/demo"}}}
        for kind, resource, reason in (("jira_inventory", "reporter", "assigned inventory resource must be assigned"),
                                       ("jira_context", "assigned", "unsupported Jira context role"),
                                       ("git_pr", "example/demo/1", "PR resource must be owner/repository#number"),
                                       ("git_pr", "example/demo#2", "native PR/resource repository/number/host mismatch")):
            with self.subTest(kind=kind, resource=resource), self.assertRaisesRegex(ValueError, reason):
                triage.resource_identity(kind, resource, "github.com", pr)
        for site in ("http://jira.example.invalid", "https://user@jira.example.invalid", SITE + "/browse", SITE + "?x=1", "https://"):
            with self.subTest(site=site), self.assertRaisesRegex(ValueError, "exact HTTPS host"):
                triage.jira_site(site)
        self.assertEqual(triage.jira_site("JIRA.example.invalid/"), SITE)

    def test_run_directory_is_new_private_and_outside_checkouts_and_skills(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for path in ("used/file", "clone/.git", "tool/SKILL.md", ".claude/skills/file"):
                (root / path).parent.mkdir(parents=True)
                (root / path).touch()
            for path, reason in (("used", "new or empty"), ("clone/run", "outside a Git checkout"),
                                 ("tool/run", "outside installed skill roots"), (".claude/skills/run", "outside installed skill roots")):
                with self.subTest(path), self.assertRaisesRegex(ValueError, reason):
                    triage.Collector(root / path, 1)
            self.assertEqual(triage.Collector(root / "new", 1).root.stat().st_mode & 0o777, 0o700)

    def test_card_and_mark_links_are_evidence_and_unknown_nodes_are_preserved(self):
        adf = {"type": "doc", "version": 1, "content": [
            {"type": "heading", "attrs": {"level": 2}, "content": [{"type": "text", "text": "Scope"}]},
            {"type": "paragraph", "content": [
                {"type": "inlineCard", "attrs": {"url": "https://github.example.invalid/a/b/pull/3"}},
                {"type": "text", "text": " link", "marks": [{"type": "link", "attrs": {
                    "href": "https://docs.example.invalid/preserved?x=1&y=2"}}]},
                {"type": "futureExtension", "attrs": {"url": "literal untouched", "opaque": [1, 2]}},
            ]},
            paragraph("Acceptance"),
        ]}
        original = copy.deepcopy(adf)
        links = triage.adf_links(adf)
        self.assertIn("https://github.example.invalid/a/b/pull/3", links)
        self.assertIn("https://docs.example.invalid/preserved?x=1&y=2", links)
        self.assertEqual(adf, original, "Evidence extraction changed native ADF")

    def test_fingerprint_ignores_transport_but_preserves_native_content_urls(self):
        original = {"lastViewed": "old", "self": "https://gateway1.invalid/status/3", "description": document("Supported.")}
        transport = copy.deepcopy(original)
        transport.update(lastViewed="new", self="https://gateway2.invalid/status/3")
        self.assertEqual(triage.fingerprint(original), triage.fingerprint(transport))
        changed = copy.deepcopy(original)
        changed["description"]["content"].append({"type": "inlineCard", "attrs": {"url": "https://content.invalid/a"}})
        self.assertNotEqual(triage.fingerprint(original), triage.fingerprint(changed))

    def test_transport_named_attributes_inside_adf_remain_meaningful(self):
        baseline = {"fields": {"description": {"type": "doc", "version": 1, "content": [
            {"type": "futureNode", "attrs": {"self": "content identity", "iconUrl": "https://content.invalid/icon",
                                            "lastViewed": "literal user content"}},
        ]}}}
        for name in ("self", "iconUrl", "lastViewed"):
            with self.subTest(attribute=name):
                changed = copy.deepcopy(baseline)
                changed["fields"]["description"]["content"][0]["attrs"][name] = "changed content"
                self.assertNotEqual(triage.fingerprint(baseline), triage.fingerprint(changed))

    def test_transport_named_keys_in_custom_json_fields_are_content(self):
        baseline = {"fields": {"customfield_10666": {
            "self": "https://content.invalid/source", "iconUrl": "https://content.invalid/icon", "lastViewed": "literal value"}}}
        for name in ("self", "iconUrl", "lastViewed"):
            with self.subTest(key=name):
                changed = copy.deepcopy(baseline)
                changed["fields"]["customfield_10666"][name] = "changed user content"
                self.assertNotEqual(triage.fingerprint(baseline), triage.fingerprint(changed))


class LocalRepositories(unittest.TestCase):
    def test_a_repository_cannot_run_its_own_command_during_collect(self):
        # git status runs the core.fsmonitor command of the repository it reads; a repository under a search root is not trusted
        with tempfile.TemporaryDirectory(prefix="personal-triage-test-") as name:
            base = Path(name).resolve()
            repo = base / "root" / "x"
            repo.mkdir(parents=True)
            marker = base / "ran"
            env = dict(os.environ, HOME=str(base), GIT_CONFIG_NOSYSTEM="1")
            subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
            subprocess.run(["git", "-C", str(repo), "config", "core.fsmonitor", "touch '%s'; false" % marker], check=True, env=env)
            with unittest.mock.patch.dict(os.environ, env):
                collector = triage.Collector(base / "run", 10)
                collector.local([str(base / "root")], [])
            self.assertTrue(any(entry.get("path") == str(repo) for entry in collector.packet["local"]), collector.packet)
            self.assertFalse(marker.exists())

    def test_a_filter_driver_or_hook_of_a_repository_does_not_run_during_collect(self):
        # status hashes a file whose stat data differs from the index, and that runs filter.<name>.clean from the repo's own config
        with tempfile.TemporaryDirectory(prefix="personal-triage-test-") as name:
            base = Path(name).resolve()
            repo = base / "root" / "x"
            repo.mkdir(parents=True)
            marker = base / "ran"
            env = dict(os.environ, HOME=str(base), GIT_CONFIG_NOSYSTEM="1")
            def git(*args):
                subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(repo), *args],
                               check=True, env=env, capture_output=True)
            git("init", "-q")
            (repo / ".gitattributes").write_text("* filter=probe\n")
            (repo / "f").write_text("content\n")
            (repo / "g").write_text("content\n")
            (repo / "h").write_text("content\n")
            git("add", "-A")
            git("commit", "-q", "-m", "c")
            git("config", "filter.probe.clean", "touch '%s'; cat" % marker)
            # a name with an '=' (which -c would split), and the hook git runs after status rewrites the index
            (repo / ".gitattributes").write_text("f filter=probe\ng filter=a=b\n")
            git("config", "filter.a=b.clean", "touch '%s'; cat" % marker)
            # a name that is not UTF-8 must not make the filter list unreadable
            with open(repo / ".git" / "config", "ab") as handle:
                handle.write(b'[filter "\xff"]\n\tclean = touch \'' + os.fsencode(marker) + b'\'; cat\n')
            with open(repo / ".gitattributes", "ab") as handle:
                handle.write(b"h filter=\xff\n")
            (repo / ".git" / "hooks" / "post-index-change").write_text("#!/bin/sh\ntouch '%s'\n" % marker)
            os.chmod(repo / ".git" / "hooks" / "post-index-change", 0o755)
            for tracked in (".gitattributes", "f", "g", "h"):
                os.utime(repo / tracked, (1000000000, 1000000000))
            with unittest.mock.patch.dict(os.environ, env):
                collector = triage.Collector(base / "run", 10)
                collector.local([str(base / "root")], [])
            self.assertTrue(any(entry.get("path") == str(repo) for entry in collector.packet["local"]), collector.packet)
            self.assertFalse(marker.exists())

    def test_a_partial_clone_does_not_fetch_a_blob_with_the_repositorys_own_command_during_collect(self):
        # status scores a staged delete plus a near-copy add for rename detection and lazily fetches the missing blob
        with tempfile.TemporaryDirectory(prefix="personal-triage-test-") as name:
            base = Path(name).resolve()
            marker = base / "ran"
            env = dict(os.environ, HOME=str(base), GIT_CONFIG_NOSYSTEM="1")
            env.pop("GIT_NO_LAZY_FETCH", None)
            def git(repo, *args):
                subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(repo), *args],
                               check=True, env=env, capture_output=True)
            server = base / "srv"
            server.mkdir()
            git(server, "init", "-q")
            (server / "a").write_text("".join("%d\n" % n for n in range(200)))
            git(server, "add", "a")
            git(server, "commit", "-q", "-m", "a")
            git(server, "config", "uploadpack.allowfilter", "true")
            repo = base / "root" / "cl"
            repo.parent.mkdir()
            subprocess.run(["git", "clone", "-q", "--no-checkout", "--filter=blob:none", "file://%s" % server, str(repo)],
                           check=True, env=env, capture_output=True)
            git(repo, "reset", "-q")
            git(repo, "rm", "-q", "--cached", "a")
            (repo / "c").write_text("".join("%d\n" % n for n in range(199)) + "x\n")
            git(repo, "add", "c")
            git(repo, "config", "remote.origin.url", "ssh://example.invalid/x")
            git(repo, "config", "core.sshCommand", "touch '%s'; false" % marker)
            # Simulate Git before 2.45, which ignores GIT_NO_LAZY_FETCH.
            run = subprocess.run
            def old_git(*args, **kwargs):
                kwargs["env"].pop("GIT_NO_LAZY_FETCH", None)
                return run(*args, **kwargs)
            env.pop("GIT_ALLOW_PROTOCOL", None)
            with unittest.mock.patch.dict(os.environ, env, clear=True), unittest.mock.patch.object(subprocess, "run", old_git):
                collector = triage.Collector(base / "run", 10)
                collector.local([str(base / "root")], [])
            # the blob is not fetched, so git cannot finish: that is a visible gap, never the repo's command running
            self.assertTrue(any(gap["source"] == "local:%s" % repo for gap in collector.packet["gaps"]), collector.packet)
            self.assertFalse(marker.exists())


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    if suite.countTestCases() == 0:
        raise SystemExit("No personal-jira-triage tests were collected")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
