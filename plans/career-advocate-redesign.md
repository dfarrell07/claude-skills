# career-advocate: what is left of the redesign

The skill is a thin layer over work-summary and works by hand, as its `SKILL.md`
describes. This file lists only what is not built; the full design of November 10,
2026 is in git history (`git log -- plans/career-advocate-redesign.md`).

Build each item only when a real run shows it is needed, with tests. Never add a
second collector to career-advocate, and use work-summary only through its scripts.

## Changes to work-summary

- **Earlier email addresses.** `collect_local` takes `author_emails`, but no option
  sets it. Commits under an address that is neither a repository's `user.email` nor
  verified on the account are not credited, which loses much of the local evidence
  of a long career. Add a repeatable `--author-email`.
- **Jira window.** GitHub's `recent_*` searches stop at `--until`; the Jira `recent`
  query has no such bound, so a window years back sweeps every issue since. Add
  `created <= until`: an issue created later cannot hold activity in the window.
- **Commit links.** Store a commit's web URL while collecting, and only when a
  remote-tracking ref of a GitHub or GitLab remote contains it: the checkout may be
  gone years later. Any other commit stays `repo@hash`.
- **Required sources.** A `--require <sources>` that makes a failed source end the
  run with nothing written, while known permanent limits, such as the result cap,
  stay stated limits.

## Once a second packet needs it

- **Evidence layer:** one digest over several captures, as JSON. It credits each
  capture against its own window and joins items that share a link, or one fix and
  its backports, into units of facts. Rebases and volume must not inflate it.
- **Mapping layer:** split each criterion into clauses with a rated argument each,
  check that every reference resolves and that an "exceeds" cites checkable
  evidence, and render the packet only from reviewed clauses.

## Qualification still needed

Compare the packet with an earlier hand-written draft, watching for others' work
credited as authored, such as a rebase. It passes when every claim is traceable and
every clause is argued or its gap named with a next step.
