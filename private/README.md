# Private data

This repository is public. Skills that keep personal data, such as
career-advocate's store, can carry it between computers here only as
ciphertext. Each `<name>.tar.gz.age` is one opaque archive, so the names and
sizes of the files inside it stay private. Every archive is sealed to all the
YubiKeys listed in [`recipients`](recipients), and any one of them opens it.

```sh
make private-seal NAME=career-advocate SRC=~/.local/share/career-advocate   # FORCE=1 replaces
make private-open NAME=career-advocate DEST=~/.local/share/career-advocate  # DEST must not exist
make private-check                                                          # also run by make test
```

`seal` packs `SRC` into a gzip'd tar with a `MANIFEST.sha256` of every file,
then encrypts it with `age`. It checks that the archive's header names exactly
the listed keys and prints the archive's and the manifest's SHA-256. Only
regular files and directories are sealed. `open` reads identity stubs from the
plugged-in YubiKey (touch it when it blinks), so no private key is ever
stored. It then checks every file against the manifest before it creates
`DEST` with mode 700, and refuses a `DEST` that git would track.

To add or drop a key, edit `recipients` (`age-plugin-yubikey --list` prints a
plugged-in key's line) and reseal every archive with `FORCE=1`. `make
private-check` prints the list's fingerprint, which is computed as in the
Health repository; compare it with the note kept with the spare keys.

Reading the ciphertext needs a listed YubiKey. Anyone who can push to this
repository can still replace an archive or the list, so check the fingerprint
and the printed SHA-256 before trusting a new archive.
