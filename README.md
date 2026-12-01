# AllTheThings DB releases

Download the Windows-built developer database for an exact [AllTheThings](https://github.com/ATTWoWAddon/AllTheThings) commit from [Releases](https://github.com/ATTWoWAddon/AllTheThings-DB/releases).
Each Release title is the full **source repository commit SHA**. Its tag is
`db-<SHA>`, and its notes identify the upstream commit and Parser Distribution run.

## Download a database

From an AllTheThings checkout, run `.contrib/db-sync/sync-db.sh --source release`
on macOS or Linux, or `.contrib\db-sync\sync-db.cmd --source release` on Windows.
Use `--source repo` to restore the Git version or `--source actions` to use the
upstream Actions artifact. The [sync guide](https://github.com/ATTWoWAddon/AllTheThings/blob/CI-test/.contrib/db-sync/README.md)
explains old checkouts, local edits and source selection during the Phase 1 trial.

For a manual download, open the release matching your full SHA. The two assets
have these names.

- `db-sha1-<SHA>.zip` contains the files for the source checkout's `db/` directory.
- `db-sha1-<SHA>.sha256` lists the SHA-256 digest of each extracted file.

GitHub also lists automatic source archives of this publisher repository. The
Windows-built databases are the assets whose names begin with `db-sha1-`.

## How publication works

The source project's **Parser Distribution** workflow rebuilds eight game
versions on Windows, includes the tracked PTR and beta snapshots, and verifies
that the full distribution matches the source commit's `db/` files. Trusted
builds publish checksums for the ZIP and manifest in their Actions metadata.

This repository's **Publish DB** workflow discovers those builds. Its read-only
preparation job retrieves the Actions bundle. If GitHub restricts cross-repository
artifact downloads, the job reproduces the files from the exact tracked snapshot
and requires both digests to match the Windows build. The publisher verifies the
release assets and their public download URLs. CI-test builds use prereleases.

To publish a ready build immediately, run [Publish DB](https://github.com/ATTWoWAddon/AllTheThings-DB/actions/workflows/publish.yml)
on `main` with `source_sha` set to the full upstream commit and `run_id` set to
its trusted Parser Distribution run ID. A retry can complete an interrupted
draft or verify an existing release with the same assets.
