# Private data

This repository is public. A skill's personal data, such as career-advocate's
store, can travel between computers through it only as ciphertext. Each data
directory becomes one opaque archive, `<name>.tar.gz.age`, on the orphan
branch `private-data`. That keeps it out of `main`'s history and out of every
plugin install. Every archive is sealed to all the YubiKeys listed in
[`recipients`](recipients), and any one of them opens it. This directory holds
only the tool, its tests and that list.

## Everyday use

Run these from a checkout of this repository on `main`, with `age` and
`age-plugin-yubikey` installed and a YubiKey plugged in. Touch the key when it
blinks, and enter its PIN first if asked.

```sh
make private-status                    # every archive: up to date, or what sync would do
make private-sync NAME=career-advocate # the everyday command, on any computer
```

`sync` fetches the branch, then does one of the following:

- opens a newer archive pushed from another computer;
- seals and pushes local changes;
- does nothing when both sides match;
- stops on a conflict without changing anything.

A data directory defaults to `${XDG_DATA_HOME:-~/.local/share}/<name>`, or to
the directory last used for that name on this computer; `DIR=<dir>` picks
another. A new computer needs only a clone, the tools and `make private-sync
NAME=<name>`.

Each computer remembers, in its own git directory and never pushed, which
archive and which files it last sealed or opened. That memory makes the
following guarantees:

- `seal` refuses to replace an archive this computer has not seen.
- `open` refuses to replace local changes that were never sealed.
- When both sides changed, `sync` lists the changed files and stops. Run
  `make private-open NAME=<name> DIR=<new dir>` to get the other version,
  merge it by hand, then `make private-seal NAME=<name> FORCE=1`.
- `open` with `FORCE=1` sets local changes aside as
  `<dir>.replaced-<time>`; nothing is deleted.

When a data directory is a git work tree, its own `.gitignore` decides what is
sealed: tracked and untracked files plus `.git`, without ignored files.
Ignored files stay in place when a newer version is opened over the directory.
A sealed archive is limited to 50 MB; ignore the bulky files that can be
regenerated. Symlinks, special files and names with line breaks are refused.

## Adopting it in a skill

Keep the skill's data in `${XDG_DATA_HOME:-~/.local/share}/<skill>`. A git
repository there is a good way to keep its history. Never put the data under
`skills/`, which ships to every plugin user. Then add one line to the skill's
`SKILL.md`:

```markdown
Sync this skill's data between computers with `make private-sync NAME=<skill>`
in the claude-skills checkout (private/README.md); never commit it elsewhere.
```

No other setup is needed: the first `sync` seals and pushes the archive.

## Checking an archive

`make private-verify NAME=<name>` decrypts the archive in memory and checks
every file against the `MANIFEST.sha256` sealed inside it. It writes nothing.
`seal`, `open` and `verify` print the archive's and the manifest's SHA-256;
compare them across computers. `make private-check` runs offline as part of
`make test`. It confirms two things:

- `private/` holds nothing but the tool, its docs and `recipients`;
- every fetched archive is sealed to exactly the listed keys.

It also prints the list's fingerprint, computed as in the Health repository.
The note kept with the spare keys should match it.

## Keys

To add a YubiKey, enroll it the way the Health repository does
(`age-plugin-yubikey --generate`). Add the line that `age-plugin-yubikey
--list` prints for it to `recipients`, then run `make private-rekey`. To drop
a key, delete its line, then run `make private-rekey`. `rekey` re-encrypts
every archive that is not sealed to exactly the listed keys, using any key
that can still open it, and pushes the result. Commit and push `recipients`
on `main`, and update the fingerprint on the spare keys' note. Keep at least
two keys; the tool refuses fewer.

If a key is lost or stolen, drop it and rekey from another key, then run
`make private-squash`. That replaces the branch's history with a single
commit, so new clones no longer carry the old archives. Old archives stay
readable by that key: GitHub may keep unreachable objects for a while, and
existing clones, forks and mirrors keep them for good. The key's PIN and its
touch requirement are what protect them after that.

If every key is lost, the archives cannot be opened by anyone. The plaintext
directories on each computer are then the only copies, so keep the spare keys
in separate places.

## Limits

- Anyone who can push here can replace an archive or the list. Before trusting
  an archive you did not seal, check the fingerprint and the checksums.
- An archive's name, its total size and when it changed are public. The names
  and sizes of the files inside it are not.
- Every version pushed may stay public for good, and a future quantum computer
  could break the YubiKeys' P-256 keys. Keep nothing here that must stay
  secret for a decade.
- Each seal adds the archive's full size to the branch's history, since
  ciphertext never compresses against an earlier version. `status` shows the
  total; `squash` drops old versions.
- Data commits are unsigned and carry `Signed-off-by`. The tool needs a
  Python with safe tar extraction (3.12+, or 3.10.12+ or 3.11.4+). macOS's
  `/usr/bin/python3` 3.9 lacks it; use Homebrew's.
