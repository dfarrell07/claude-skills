# Plan: career-advocate on top of work-summary

Status: proposed November 10, 2026; partly built. `SKILL.md` runs step 1
manually, with a Git store. Step 2 is partly done. Of step 3, only the removal
of the old collector, lenses and modes is done. The automated evidence and
mapping layers (sections 2–3) are deferred until a second packet shows a need.

Goal: a bulletproof "already operating at the target level" case for every
criterion of the target level, drawn from the user's whole career. The skill is an
advocate. It makes the strongest case the evidence supports, and every claim traces
to real evidence; that traceability is what makes the case bulletproof. The only
criteria are the target level document. There is no nomination form and no
assessment against the current level. The skill becomes a thin layer over `work-summary`, in three
layers.

## Layers

Each layer reads only the one below it, through the interface named here.

### 1. Collection (work-summary)

career-advocate uses work-summary only through its scripts, never by importing its
modules:

- `work-summary.sh --since … --until … --author-email … --root … --output data.json`
  collects a window and writes the capture atomically.
- `render-report.sh --candidates --json p1.json p2.json …` is the only reader of
  captures. It is the existing digest, extended to accept several captures and
  print JSON.
  - It decides credit for each capture separately, against that capture's own
    window, and keeps only the small credited sets.
  - It groups those sets into units.
  - It returns each capture's window, roots and coverage limits, plus the units.

Scripts resolve at `$SKILL_DIR/../work-summary/scripts/`, because both skills ship
in one plugin.

Five work-summary changes come first.

**1. Bound searches by when the work happened.** In explicit-window mode:

- **GitHub `recent_*` searches:** put `created:<=until` in the root query. If that
  overflows, partition the base query by `created:a..b` over epoch to `until`
  (`github_sources.py` `search`), so the partition totals match the root. Sort by
  `created`, which never changes, so paging stays stable while old items are still
  being updated.
- **Jira `recent` query:** add `created <= until`.
- **Local commits:** the git call (`local_sources.py`) selects by commit time from
  the window start with no end bound, so commits amended or rebased later are
  found.
  - `--no-merges` keeps out merge-button commits, which carry the user's email but
    record someone else's work.
  - The post-filter (`work_summary.py` after local collection) applies the
    credit rule's author-time test, so each commit lands in exactly one period's
    capture.

Today a window starting years back sweeps every item from then to now,
exhausting caps and rate limits. An item created after a window cannot hold activity in it.

**2. `--author-email` (repeatable).** Sets the existing but unwired `author_emails`
in `collect_local`. Today only each repository's current `user.email` and the
GitHub profile count. Commits under the user's earlier addresses become mere name
matches, so most career-long local evidence is lost.

**3. Commit web URLs at collection time.** For each remote, run
`git rev-list --remotes=<name>` once. Store a commit's web URL only when a remote
whose set contains the commit is on GitHub or GitLab, whose URL format is known.
Any other commit is referenced as `repo@hash`, which resolves but is not
verifiable. Captures drop refs today (`work_summary.py` after local collection),
and the checkout may be gone years later, so this can only be decided while
collecting.

**4. One credit rule and one grouping.** Extract them from the digest's filters
(`Digest` events and merged PRs, `jira()` and `commits()` in `candidates.py`) into
`credited()` and `units()`. Both the markdown and JSON digests render from them.
`references.active_items` and `active_tickets` stay as they are: they set the
collector's deliberately wider crawl, not credit.

**5. `--require <sources>`.** Only the known permanent problems are tagged `limit`:
the request budget, the 10,000-row cap, count mismatches and private tickets. Every
other problem of a required source counts as a failure. That includes exceptions
caught by `phase()` and read failures reported only through `warn()`, such as Jira
change history. `work-summary.sh` exits non-zero and writes nothing on a failure.
A `limit` is recorded as a coverage limit. When Jira is required, an unconfirmed
Jira identity is a failure, because without it no field-change credit is found.

**Credited work:**

- **GitHub or GitLab:** an item with a substantive event by the user in the window
  (`candidates.SUBSTANTIVE`), or an authored PR merged in the window.
  - Mentions, subscriptions and labels do not count.
  - Neither does a comment that `note()` empties out, such as `/retest`.
- **Jira:** a ticket with the user's own comment or field change
  (`public_field_events`) inside the window. `updatedBy()` only finds candidates.
- **Local commits:** a commit by one of the user's emails, *authored* in the
  window.

**Units** are connected components over the credited work of all given captures.
Two items join when:

- they share a member link, or
- they are the user's authored PRs in one repository, with the same `family()`
  title key, created within 90 days of the group's earliest PR. That covers a fix
  and its backports, never a chain of monthly releases.

A repository's local commits in one period form one unit that never joins
anything. It is the evidence for work that has no PR, such as direct pushes or
Gerrit-era changes. Where the same work also has a PR, arguments cite the PR.

A credited ticket is its own unit. So is a credited review or comment on someone
else's PR. Neither ever joins authored work. Review and coordination are cited this
way.

**Unit contents.** A unit holds facts only:

- member links,
- title,
- for authored PRs, the description line (`summary_line`) and the outcome at
  collection: merged with its date, closed unmerged, or open,
- the user's actions, each with its date and either its `note()` excerpt or the Jira
  field names it changed.

A sensitive Jira ticket keeps only its key, URL, action kinds and dates, never a
title or an excerpt.

### 2–3. Evidence and mapping (deferred)

The first packet was built by hand from the digests, with the small tools in
`SKILL.md`, and needed nothing more. Deferred until a second packet shows a need:

- **Evidence layer** (`config.json`, `store.py`, `units.json`): close periods
  automatically and fold captures and `recorded.md` entries into one snapshot of
  units, so every later step reads one file.
- **Mapping layer** (`mapping.json`, `packet.py`): split each criterion into
  clauses, keep a rated argument per clause, check that every reference resolves
  and that an "exceeds" cites checkable evidence, and render the packet only from
  reviewed clauses.

Until then the store is the one in `SKILL.md`.

## Steps

1. **Collect and draft now, with today's work-summary.** Collect real quarterly and
   yearly windows into the store with the existing explicit-window collector.
   Validate each one against known work: PRs, reviews, Jira and commits that should
   appear. Write a manual draft packet from the digests, organized by the level
   document's sections, and keep improving it as periods arrive. `interview.py`
   turns the draft's gaps, "meets" items and unconfirmed leads into a standing list
   of questions; answers are kept in its state file and folded into the draft.
2. **Fix collection where real runs fail.** Make only the work-summary changes
   above that the real runs show are needed, each with tests. The window bound and
   `--author-email` are expected first. Never add a second collector here.
   Done so far: the window bound (GitHub only), and a digest fix that counts a
   commit once across clones and amended copies.
3. **Automate.** Build `store.py` and `packet.py` once the manual draft shows which
   parts are worth automating, then remove the old collector, lenses and modes, and
   update the docs. Done so far: the old collector, lenses and modes are gone, and
   `SKILL.md` describes the manual workflow. The real packet needed only small
   tools: `interview.py`, `workflow-authorship.sh`, and the review-panel and
   evidence-source guides. `store.py` and `packet.py` wait until a second packet
   shows a need for them.
4. **Qualification.** Compare the packet with an earlier hand-written draft,
   watching for others' work credited as authored, such as a rebase. It passes when every claim is traceable,
   nothing is inflated by rebases or volume, and every clause is argued or its gap
   is named with a next step.
