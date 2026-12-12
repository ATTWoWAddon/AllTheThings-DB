# AllTheThings DB releases

Download the Windows-built developer database for a specific
[AllTheThings](https://github.com/ATTWoWAddon/AllTheThings) commit.
New builds are added to one Release per week as soon as they are ready.
[Weekly and historical Releases](https://github.com/ATTWoWAddon/AllTheThings-DB/releases)

## Download the DB for your checkout

From an AllTheThings checkout, run `.contrib/db-sync/sync-db.sh --source release`
on macOS or Linux, or `.contrib\db-sync\sync-db.cmd --source release` on Windows.
Use `--source repo` to restore the files in Git or `--source actions` to use
the upstream Actions artifact. If your clone already uses the checkout hook,
run `--install-hook` once from the updated sync client to enable weekly lookup.
[Sync guide](https://github.com/ATTWoWAddon/AllTheThings/blob/CI-test/.contrib/db-sync/README.md)

For a manual download, use the source commit's committer date in UTC.
For example, a commit made on 10 December 2026 belongs to `db-2026-W50`.
All builds in that ISO week share the tag. Each commit has its own pair of
assets. The format and ID belong to the AllTheThings source commit.

| Asset | Contents |
| --- | --- |
| `db-<object-format>-<full-commit-ID>.zip` | Files to install in `db/` |
| `db-<object-format>-<full-commit-ID>.sha256` | SHA-256 checksum for each file in the ZIP |

The object format is `sha1` for 40-digit hexadecimal Git IDs or `sha256` for
64-digit IDs. File verification uses SHA-256 in both cases. The client can
also read older `db-<full-commit-ID>` Releases while they are available.

## How publication works

The source project's **Parser Distribution** workflow rebuilds eight game
versions on Windows, includes the tracked PTR and beta snapshots, and compares
each file with the tracked DB. Trusted builds publish the ZIP and manifest
digests in their Actions metadata. The receipt name has the form
`db-proof-<object-format>-<commit-ID>-<file-hash>-<zip-digest>-<manifest-digest>`.
The `<file-hash>` field identifies the algorithm for files inside the ZIP,
matching the manifest extension. Only `sha256` is supported today. Older
receipts omit that field and always mean `sha256`. Unknown algorithms are
rejected. The two asset digests remain SHA-256 independently of Git IDs and
per-file hashes.

For a future migration, use one canonical token for the manifest extension,
receipt and client record. For example, `sha3-256` and `sha384` would mean
SHA3-256 and SHA-384. SHA3-256 and SHA-256 have the same digest width.
The publisher validates the token against its supported algorithms before
checking any file. These examples are exercised only in migration tests.

This repository's **Publish DB** workflow discovers those builds. Its read-only
preparation job retrieves the Actions bundle. If GitHub restricts cross-repository
artifact downloads, the job reproduces the files from the exact tracked snapshot
and requires both digests to match the Windows build.

Scheduled publication checks that a missing push build still belongs to its
original branch, both during discovery and before writing. A normal push keeps
earlier commits eligible. After a rebase or force-push, the scheduler skips
removed commits even while their seven-day Actions receipts are available.
This check leaves published assets in place. Maintainers can explicitly
publish a trusted run or request a supported historical rebuild on `master`.

A weekly Release contains verified developer builds from `master` and `CI-test`.
Each asset's label identifies the source branch and build run. The publisher
verifies existing assets before adding missing files and checks the public
downloads against the expected hashes. Retrying a build keeps matching assets
in place. A manual rebuild uses the original source commit's week.

To publish a ready build immediately, run **Publish DB** on `main` with
`source_sha` set to the full upstream commit ID and `run_id` set to its
trusted Parser Distribution run ID. [Publish DB](https://github.com/ATTWoWAddon/AllTheThings-DB/actions/workflows/publish.yml)
