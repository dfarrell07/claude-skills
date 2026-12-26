# Private data

This repository is public. A skill's personal data can travel between
computers through it only as ciphertext. Each data directory becomes one
opaque archive, `<name>.tar.gz.age`, on the orphan branch `private-data`. That
keeps it out of `main`'s history and out of every plugin install. Every
archive is sealed to all the YubiKeys listed in [`recipients`](recipients),
and any one of them opens it. This directory holds only the tool
(`private.py`), its tests and that list.

## Everyday use

Run these from an up-to-date checkout of this repository on `main`, with
`age` and `age-plugin-yubikey` installed and a YubiKey plugged in. Touch the
key when it blinks, and enter its PIN first if asked.

```sh
make private-status           # every archive: up to date, or what sync would do
make private-sync NAME=<name> # the everyday command, on any computer
```

`sync` fetches `main` and the data branch, then does one of the following:

- opens a newer archive pushed from another computer;
- seals and pushes local changes;
- does nothing when both sides match;
- stops on a conflict without changing anything.

A data directory defaults to `${XDG_DATA_HOME:-~/.local/share}/<name>`. Once a
computer has synced a name, it keeps using that directory. A new computer
needs only a clone, the tools and `make private-sync NAME=<name>`. An empty
directory there counts as absent.

Each computer remembers, in its own git directory and never pushed, which
archive and which files it last sealed or opened. That memory gives these
guarantees:

- `seal` and `sync` refuse to seal unless a key you hold (a plugged-in
  YubiKey, or `IDENTITY=<file>`) is in `recipients`. That stops a fork that
  kept someone else's list; adding your key to their list does not (see
  Keys).
- `seal` refuses to replace an archive this computer has not seen.
- `sync` refuses to bring back an archive that is gone from the branch, since
  this computer's copy may be an old one. If nobody removed it on purpose, run
  `make private-seal NAME=<name>` on the computer with the newest copy. If
  someone did, delete the file that `sync` names, on each computer: it then
  forgets the name, `status` no longer lists it, and a later `sync` of that
  name would seal it anew.
- `open` refuses to replace data that was never sealed.
- When both sides changed, `sync` lists the changed files and stops. To
  resolve it, run `make private-open NAME=<name> DIR=<new dir>` to get the
  other version; that only looks, and changes nothing about what this
  computer syncs. Merge by hand into your directory, then run `make
  private-seal NAME=<name> FORCE=1`. If the pushed archive changed meanwhile,
  that says so once instead of replacing it: open and merge again.
- `open` with `FORCE=1` keeps the old directory as
  `<dir>.replaced-*/previous`. So does any open that finds the directory
  changed during the YubiKey touch, or a branch rewritten by `squash`. Nothing
  is deleted unless it matches a version still on the branch.
- After an `open` or `sync` that was interrupted (Ctrl-C, a crash) while it
  replaced the directory, `status` and `sync` name what it left behind until
  you delete it. That may be the only copy of edits that were never sealed and
  of ignored files, so compare before you delete. If the new copy was not in
  place yet, nothing is sealed until you do.
- Plaintext never opens where a git repository would track it. Inside another
  work tree, `open` and `sync` need its `.gitignore` to cover the directory
  and the copies they keep beside it (`<name>.replaced-*`), and name the lines
  to add.
- A rejected push changes nothing, and says what to run again.

## Data directories that are git repositories

When a data directory is a git work tree, its own `.gitignore` decides what is
sealed: tracked and untracked files plus the repository's history. Ignored
files stay in place when a newer version is opened over the directory, and
they are never sealed. A file that one computer starts to ignore stays on the
others too, ignored from then on, and their next `sync` names it. So does a
file that git tracked against an ignore rule (`git add -f`) and that was then
really deleted with `git rm`: delete it on each computer. Global ignore files
don't count, case does even on a Mac (`*.pdf` does not ignore `Scan.PDF`), and
an accented name matches however the disk stores it. Type accented ignore rules
yourself: one pasted from a Mac's file list, or one behind `!`, can count on a
Mac and not on Linux. The computers then seal different sets, each keeping its
own copy.

From `.git`, only history travels:

- `objects`, `refs` and `logs`;
- `packed-refs`, `index` and `info/exclude`;
- `HEAD`, `ORIG_HEAD`, `FETCH_HEAD`, `COMMIT_EDITMSG` and `description`.

Everything else stays on each computer, including `config`, `hooks`,
`commondir` and alternates. An archive is refused if it carries any of the
following:

- anything else under a `.git`, in any letter case;
- a `.git` below the top;
- a folder laid out as a bare repository.

So an archive cannot make `git` run code there. A new copy gets a minimal
config, and running `git status` or similar there is not counted as a change.

Some repositories would not survive the trip, so they are refused: nested
repositories, and repositories using reftable refs, SHA-256 objects, a split
index, a shallow history or borrowed objects. So are a `.git` that is empty or
broken, symlinks, special files, names with line breaks and anything else that
`open` would refuse.

An archive is limited to 50 MB; ignore the bulky files that can be
regenerated.

## Adopting it in a skill

Keep the skill's data in `${XDG_DATA_HOME:-~/.local/share}/<skill>`. A git
repository there is a good way to keep its history. Never put it under
`skills/`, which ships to every plugin user. Add one line to the skill's
`SKILL.md`:

```markdown
Sync this skill's data between computers with `make private-sync NAME=<skill>`
in your own claude-skills clone, not the plugin's copy (private/README.md).
```

No other setup is needed: the first `sync` seals and pushes it.

## Checking an archive

`make private-verify NAME=<name>` decrypts the archive in memory and checks
every file against the `MANIFEST.sha256` sealed inside it. It writes nothing.
`seal`, `open` and `verify` print the archive's and the manifest's SHA-256.
`make private-check` runs offline as part of `make test` and checks two
things:

- `private/` holds only the tool, its docs and `recipients`;
- every fetched archive is sealed to exactly the listed keys.

It also prints the list's fingerprint, which is computed as in the Health
repository. The note kept with the spare keys should match it.

## Getting an older version back

The data branch keeps every version of an archive until a `squash`. To look at
one, run these from the top of this repository, with your own values for
`NAME`, `COMMIT` and `OLD`, a new directory outside any git repository:

```sh
make private-status  # fetches the branch
git log --date=iso origin/private-data -- NAME.tar.gz.age
mkdir -m 700 OLD
age-plugin-yubikey --identity >OLD/key.txt
git show COMMIT:NAME.tar.gz.age >OLD/version.age
age --decrypt -i OLD/key.txt OLD/version.age | tar -xzf - -C OLD
```

`OLD/data` then holds that version. Copy what you need into your data
directory, delete `OLD` and `sync`.

## Keys

In a fork, `recipients` still lists the upstream owner's keys, and an archive
opens with any listed key. Before your first seal, replace every line with
your own keys (at least two), and fork `main` only (or delete the
`private-data` branch).

Change keys in this order, so no computer seals to a stale list. Both `seal`
and `rekey` refuse a `recipients` that differs from `origin/main`'s.

1. Edit `recipients`:
   - To add a key, enroll it the way the Health repository does
     (`age-plugin-yubikey --generate`) and add the line that
     `age-plugin-yubikey --list` prints for it.
   - For a key without a YubiKey, make one with `age-keygen -pq=false`. Newer
     versions of age make a post-quantum key (`age1pq1...`) without that
     option, and age never seals to one of those and a YubiKey at once. A list
     of only post-quantum keys works where every computer has age 1.3 or
     later.
   - To drop a key, delete its line. Keep at least two keys; the tool refuses
     fewer.
2. Commit and push `recipients` on `main`.
3. Run `make private-rekey`. It re-encrypts every archive whose header does
   not list exactly these keys, using any key that can still open it, and
   pushes the result. A header does not say which plain age key (not on a
   YubiKey) it lists, so with one in `recipients` it re-encrypts them all.
4. Update the fingerprint on the spare keys' note.

`IDENTITY=<file>` uses an age identity file instead of a plugged-in YubiKey.

If a key is lost or stolen, treat everything ever sealed to it as exposed if
the key can be used: a touch-only key has no PIN, and a thief may know the
PIN. Drop the key and rekey, then run `make private-squash`. Squash replaces
the branch's history with one commit, so new clones get no old versions. It
prints the command that undoes it, which works for about 30 days in that clone.
GitHub keeps unreachable objects until it collects them (GitHub Support can
purge them), and existing clones, forks and mirrors keep them for good.

If every key is lost, no archive can be opened again. The plaintext
directories on each computer are then the only copies, so keep the spare keys
in separate places. To recover, enroll new keys and list them in
`recipients`. Push that to `main`, then run `make private-seal NAME=<name>
FORCE=1` from a computer that still has the data.

## Limits

- Archives are not authenticated. Anyone can encrypt to the public keys, so
  anyone who can push here can replace an archive, and `sync` opens it. Only
  the owner can push, but that includes every agent session holding the
  owner's GitHub token. A planted archive cannot make `git` run code, but it
  can plant content that a skill then trusts.
- An archive's name, its total size and when it changed are public, and so is
  the committer named in each data commit. The names and sizes of the files
  inside it are not.
- Every version pushed may stay public for good, and a future quantum computer
  could break the YubiKeys' P-256 keys. Keep nothing here that must stay
  secret for a decade.
- Each seal adds the archive's full size to the branch's history, since
  ciphertext never compresses against an earlier version. `status` shows the
  total, and `squash` drops old versions.
- `sync` and `open` replace the directory with a new copy. What a program that
  still has an old file open writes to it afterwards, such as a log or a
  database, is lost: stop it first.
- Data commits are unsigned and carry `Signed-off-by`.
- The tool needs a Python with safe tar extraction: 3.12+, or 3.10.12+ or
  3.11.4+. macOS's `/usr/bin/python3` 3.9 lacks it; use Homebrew's.
