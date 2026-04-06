#!/bin/bash
set -euo pipefail

# Prepare work data for AI analysis
# Groups PRs/issues/commits by topic and extracts metadata
# Usage: prepare-analysis.sh

RAW_DATA="/tmp/work-summary-data.json"
OUTPUT="/tmp/work-summary-topics.json"

if [[ ! -f "$RAW_DATA" ]]; then
  echo "Error: $RAW_DATA not found" >&2
  exit 1
fi

# Group PRs by topic and extract metadata
jq '
  .github.prs as $prs |
  .github.issues as $issues |
  .commits as $commits |
  .metadata as $meta |

  # Helper: filter PRs by pattern
  def prs_matching(pattern): $prs | map(select(.title | test(pattern; "i")));

  # Helper: extract versions from titles
  def extract_versions:
    [.[] | .title | scan("0\\.[0-9]{2}\\.[0-9]")] | unique;

  # Helper: extract CVE/GHSA IDs
  def extract_cves:
    [.[] | .title | scan("GHSA-[a-z0-9-]+")] | unique;

  # Build topic groups
  {
    metadata: $meta,
    topics: [
      # Releases
      (prs_matching("release|FBC|bundle|component.*release|stage.*release") |
        if length > 0 then {
          category: "releases",
          count: length,
          versions: extract_versions,
          prs: map({number, title, url, repo, state}),
          summary: "Release work for versions: \(extract_versions | join(", "))"
        } else empty end),

      # Security/CVEs
      (prs_matching("CVE|GHSA|security|bump.*grpc|bump.*go-git") |
        if length > 0 then {
          category: "security",
          count: length,
          cves: extract_cves,
          prs: map({number, title, url, repo, state}),
          summary: "Security fixes: \(extract_cves | join(", "))"
        } else empty end),

      # Infrastructure/Automation
      (prs_matching("Konflux|CI|automation|pipeline|skill|infrastructure|executable.*permission|hermetic|SBOM") |
        if length > 0 then {
          category: "infrastructure",
          count: length,
          prs: map({number, title, url, repo, state}),
          summary: "Infrastructure and automation improvements"
        } else empty end),

      # RHEL/OS work
      (prs_matching("RHEL|upgrade|revert|libreswan|RPM.*lockfile") |
        if length > 0 then {
          category: "rhel_work",
          count: length,
          prs: map({number, title, url, repo, state}),
          summary: "RHEL/OS upgrade work"
        } else empty end),

      # Documentation
      (prs_matching("doc|README|skill.*add|SKILLS\\.md") |
        if length > 0 then {
          category: "documentation",
          count: length,
          prs: map({number, title, url, repo, state}),
          summary: "Documentation and tooling updates"
        } else empty end),

      # Bug fixes (excluding CVEs)
      (prs_matching("fix|bug") | map(select(.title | test("CVE|GHSA") | not)) |
        if length > 0 then {
          category: "bugs",
          count: length,
          prs: map({number, title, url, repo, state}),
          summary: "Bug fixes"
        } else empty end),

      # Features
      (prs_matching("add|new|feature|implement") | map(select(.title | test("release|FBC|CVE") | not)) |
        if length > 0 then {
          category: "features",
          count: length,
          prs: map({number, title, url, repo, state}),
          summary: "New features and capabilities"
        } else empty end)
    ],

    # Add issues grouped similarly
    issues: {
      open: ($issues | map(select(.state == "open")) | map({number, title, url, repo})),
      count: ($issues | length)
    },

    # Add commit summary
    commits: {
      repos_with_commits: ($commits | keys | length),
      total_commits: ([$commits | to_entries[] | .value | length] | add // 0)
    }
  }
' "$RAW_DATA" > "$OUTPUT"

echo "Analysis prepared: $OUTPUT"
