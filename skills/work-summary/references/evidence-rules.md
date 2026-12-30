# Evidence and attribution rules

The collector applies these rules; when it runs you do not need to repeat them.
Read this file when collecting by hand or through connectors (see
[reduced access](reduced-access.md)), when auditing a surprising claim, or when
changing the collector. SKILL.md's credit rules are the short version.

## Local Git

- Scan home and the current directory by default; explicit roots replace them.
  Find ordinary clones, bare backups and registered worktrees, following symlinks
  without loops. Skip dependency and tool-state caches, test fixtures and
  directories owned by other accounts: by user ID, readable or not, including a
  repository reached as a scan root, a registered worktree or through a symlink,
  so recursive discovery does not find a user-owned clone inside a root-owned directory
  (name it as a scan root to read it). The check
  does not apply to root or where the platform has no user IDs. A directory the user
  owns but cannot read is a stated gap; never bypass its permissions.
- Credit commits only to configured or account-verified author emails. Names are
  leads. Committer time places a commit in the window; an older author time marks
  a rebase or cherry-pick, not new implementation.
- Read commits on every ref, including backup refs, detached HEADs and the HEAD
  reflog a stale worktree's administration files keep. Never fetch, repair
  worktrees or change refs.
- A shallow clone holds nothing before the point where it was cut. If that point is
  inside or after the window, it is a stated gap when the user has a commit in it or
  in another clone of its remote, or an own GitHub PR there in the window, and no
  other clone holds what was cut off. Otherwise nothing shows that work is missing:
  commits pushed without a PR to a repository found only as a shallow clone whose
  remaining commits are other people's are not detected.
- Clones, scratch copies and generated test repositories repeat or fabricate
  history; deduplicate and check purpose before turning them into accomplishments.

## GitHub

- Use the authenticated account on `GH_HOST`. Discover candidates with authored,
  reviewed, commented, involved, assigned and review-requested searches. Search
  dates only select candidates; native event times decide the window.
- Credit only the user's own events with actor and time inside the window:
  opening, merging (a `merged` timeline event whose actor is the user), reviews and
  review comments, issue comments, force-pushes and state changes. `merged_at` on an
  authored PR or MR in the window credits it as merged work, not the act of merging:
  without a `merged` event by the user, write "landed" or "was merged", never "I merged". Plain pushes and comment edits are not
  credited. Mentions, subscriptions, assignments, review requests and
  cross-references are context.
- Events are read for authored, reviewed and commented PRs and for all issues.
  PRs found only through involvement, assignment or review requests are context;
  their timelines are not read.
- Keep other people's comments and review bodies as reference evidence, never as
  the user's work. A current comment body may have been edited since; do not quote
  it as what was said at a particular time.
- Search caps, failed pages and count drift are coverage gaps, not empty results.

## Jira

- Use the authenticated site and account. Confirm the account through the
  assigned inventory. `updatedBy()` and a role search limited to tickets updated
  in the window (assignee, reporter, creator, watcher, former assignee) find
  active tickets; all-time inventories other than assignment are not searched.
- Credit a comment only when its native author account ID is the user's and its
  creation time is in the window; comment edits are not credited. Day-level
  `updatedBy()` hits are leads whose exact change is unverified. acli exposes no
  changelog; public history for publicly visible tickets can confirm individual
  field changes.
- Keep restricted titles out of the update. A "does not exist or no permission"
  response proves neither.

## Links between work items

- Pair a PR and a ticket only through an explicit Jira URL on the active site, a
  conventional uppercase key (`ACM-123`) in the PR title, body or a comment, or
  the ticket's own PR fields. Lowercase tokens and version strings
  such as `release-4.20` are not keys, and text such as `SHA-256` that matches no
  tenant project is not a ticket.
- Follow references from the user's own work: the tickets its PRs name and the
  PRs and MRs those tickets list. A reference never credits its author to the
  user or turns old discussion into new work.

## GitLab

- Read MR details anonymously only from gitlab.com, configured remote
  hosts, the user's own PR descriptions and Jira review fields identified
  by native field names (`Code Review` or `Merge Request URL`). Other Jira
  links, including text in linked issues, are context only.
  Credit a GitLab account only when its public email matches an already verified
  alias.
