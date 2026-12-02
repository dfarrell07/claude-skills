# Private data

This repository is public. A skill's personal data, such as career-advocate's
store, can travel between computers here only as ciphertext. Each
`<name>.tar.gz.age` is one opaque archive, sealed to every YubiKey listed in
[`recipients`](recipients); any one of them opens it. The names and sizes of
the files inside stay private. The archive's name, its total size and when it
changed do not.

```sh
make private-seal NAME=<name> SRC=<dir>    # FORCE=1 replaces an archive from another computer
make private-open NAME=<name> DEST=<dir>   # DEST must not exist, outside this repository
make private-check                         # also run by make test
```

`seal` packs `SRC` into a gzip'd tar with a `MANIFEST.sha256` of every file,
encrypts it with `age`, and checks that the archive's header has exactly one
stanza per listed key (a YubiKey's by its tag). It refuses symlinks and
special files. It prints the archive's and the manifest's SHA-256.

`open` reads identity stubs from the plugged-in YubiKey (touch it when it
blinks), so no private key is ever stored. It checks every file against the
manifest before it creates `DEST` with mode 700, and prints the same two
checksums to compare with the ones `seal` printed.

Each computer records the archive it last opened or sealed in its own git
directory. `seal` refuses to replace any other archive, such as one pulled
from another computer, unless `FORCE=1`: open that one and merge first.

To add or drop a key, edit `recipients` (`age-plugin-yubikey --list` prints a
plugged-in key's line) and reseal every archive with `FORCE=1`. `make
private-check` prints the list's fingerprint, which is computed as in the
Health repository; compare it with the note kept with the spare keys.

Limits:

- Anyone who can push here can replace an archive or the list, so check the
  fingerprint and the checksums before trusting an archive you did not seal.
- Every version ever pushed stays public for good (forks, mirrors, archives),
  and a future quantum computer could break the YubiKeys' P-256 keys. Keep
  nothing here that must stay secret for a decade.
- Every seal adds the archive's full size to the history, and the plugin
  copies the current archive to every install. Seal to move data between
  computers, not as a routine backup.
