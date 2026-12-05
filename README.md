# 3d-cli: archived Odroid worktrees

Private recovery snapshots captured on 2026-12-05. Archival refs do not indicate merge, release, or deployment.

Original project: https://github.com/alex-mextner/3d-cli

## Restore

Each `sources/<id>/payload/source-NNN.tar.gz` is a standard gzip-compressed POSIX tar. Extract all numbered parts into a new empty directory. `worktree/` contains the exact available noncredential working files, symlinks and modes. `original-gitfiles/` contains inert original Git pointer bytes; do not activate old absolute pointers. `git-metadata/` contains available raw copied worktree metadata. The JSON manifest records all index stages, deletions, source identities and hashes.

Opaque credential/local-data files are excluded from Git and, where applicable, retained separately by same-filesystem atomic rename. Any generated-directory exclusion or originally missing Git metadata is explicit in the source manifest. Original state and index trees are pinned under `refs/wip/odroid-backup-20261205/` as listed in `index.json`.

| Source | Original branch | Original HEAD |
|---|---|---|
| [bda078f2b6ef](sources/bda078f2b6ef/manifest.json) | `roadmap/backlog-ai-20261002` | `262e3f9aa103ecf59b6be6b95cf3b41e1b21db64` |
| [ea9930ccdea3](sources/ea9930ccdea3/manifest.json) | `chore/anti-slop-prepush-20261002` | `d7cbe4ee6631e510e9b13f209ac5daf21923d140` |
| [d416ed252abc](sources/d416ed252abc/manifest.json) | `roadmap/backend-hardening` | `dba73e4ee54b637d1e898eb91dd1e95b2eedec56` |
| [da27210b961e](sources/da27210b961e/manifest.json) | `roadmap/appearance-repair-20261002` | `262e3f9aa103ecf59b6be6b95cf3b41e1b21db64` |
| [0feda609e37d](sources/0feda609e37d/manifest.json) | `fix-github-urls` | `504a4f0341c253130d0e310108a373621f6fdd67` |
| [34bf1fbe8efe](sources/34bf1fbe8efe/manifest.json) | `gitignore-ds-store` | `d24b3dd0db57a1e747609b0eea861a0dfa821421` |
