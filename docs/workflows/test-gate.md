# Project test gate

`dev run test` runs the complete project gate in a genuine native CI job. The
stdlib client in `scripts/test_ci.py` captures the source, sends one immutable
patch to the released `3d-snapshot.yml` workflow, and verifies the native result.
It never starts the full suite on the workstation. Ruff, shellcheck, yamllint,
pytest and mypy remain required; existing PR coverage and release checks still
run independently.

## Prerequisites

The configured agent-tools release must contain the supported CI snapshot
adapter and match the trusted workflow/controller files on protected main.
The client resolves the release with
`rig config get agent_tools_source --global --json` and invokes its
`ci/snapshot-tests/forgejo.py` adapter. The adapter uses existing host-bound
Forgejo credentials. The client does not read tokens or source environment files.

The normal installed secret-scan hook and `gitleaks` must be available. GitHub
source transport uses existing `gh` authentication and explicitly pins
`github.com`; an ambient `GH_HOST` cannot redirect it. Missing prerequisites
block the operation before a test job is submitted.

The selected base `HEAD` must already exist in the fixed public repository.
This contract does not transport unpublished commit history. Before the next local
commit in a stack, publish its already-reviewed parent commits through the normal
workflow. The client verifies the exact public base with a GitHub GET before any
blob or dispatch POST; it never pushes commits or creates refs itself.

The prepared source patch is published as an unreferenced immutable Git blob in
the public `alex-mextner/3d-cli` repository after the secret scan. Include only
reviewable project source. New files require deliberate staging; unselected
camera evidence, local sessions and private logs are not captured automatically.
The public gate accepts UTF-8 text changes only, with at most 8 MiB of changed
blob content. Binary/control-byte content, binary or custom diff attributes,
external diff programs and unsupported file types are refused before the normal
secret hook. The transport creates no branch or commit.

## Commands and source selection

| Command | Selected source |
| --- | --- |
| `dev run test` | Current worktree versions of tracked and explicitly staged paths; other untracked files are excluded |
| `dev run test -- --staged` | Only Git's selected index, including an explicit hook index |
| `dev run test -- --fast` | The selected commit index and the complete CI gate; compatible with older installed hooks |
| `dev run test -- --staged --retry` | Explicit replacement after the prior run and every job are verified terminal |
| `python3 scripts/test_ci.py --help` | Usage and the same fixed-gate contract; no publication |

Pytest selectors such as `-k registry` and unknown arguments are rejected before
publication. The full gate is fixed by the trusted controller and cannot be
narrowed through dispatch inputs. The controller selects Python 3.11, installs
the dev extra and tool dependencies, and sets `UV_PROJECT_ENVIRONMENT=.venv`
inside its isolated CI workspace. Existing CI workflows invoke their own steps
directly; they do not recurse through this client.

Each capture uses a private index outside the source working tree. Staged mode
copies Git's selected index, including temporary indexes used by `git commit -a`
or `git commit --only`. Manual mode copies that index and updates only its selected
paths to their working versions. Stage intended new source files with an explicit
`git add path/to/file` before using either mode. Split indexes are materialized privately. The original
index, worktree, configuration, commits and refs are not rewritten. An unmerged
index, oversized patch or source change during capture is an explicit refusal.
Foreign Git repository routing is refused. Patch prefixes, color and submodule
format are fixed per command; source Git configuration is not rewritten. Git
routing variables do not reach Rig, the separate catalog adapter or `gh`.

The normal secret scanner receives that exact private index. Its repository
policy files must agree with the selected snapshot. The native controller then
fetches the fixed public base and patch blob, checks their hashes, applies the
binary patch, and verifies the resulting tree before running the gate.

## Commit hook and result verification

The normal hook invokes `--staged` when this client exists. The short
`scripts/hooks/pre-commit` entry delegates to `pre_commit.py`; the supported
installer copies the helper into the common Git hooks directory so older linked
worktrees keep their existing invocation. The hook probes whether `dev` can
resolve the repository script before selecting a runner, then executes the
selected gate exactly once. A test exit of 2 or 127 does not trigger a second
run. Global dispatcher, secret, language, complexity and review checks remain
active.

The client requires a matching native workflow SHA, request inputs, completed
run and exact job attempt. A successful result additionally requires the
controller's single matching receipt and a new comparison with the selected
local source. Native success without the receipt, a receipt from another
attempt, or changed source cannot approve a commit. Actual stalled-child and stalled-pipe
integration probes run only in ordinary PR Actions. The managed snapshot child does
not receive a fabricated Actions identity, so its full gate does not claim those
host-process probes were executed.

An identical manual run may be reused by pre-commit. Reuse performs the same
fresh provider and source checks; the private cache contains only request and
run identifiers, never a locally asserted PASS. A dispatch whose response was
lost remains pending and is reconciled by its request identifier. It is never
blindly retried. Do not remove a pending locator to force another submission;
first reconcile the existing native request. Each invocation performs one such
reconciliation and exits nonzero if it cannot identify a unique matching run.
Resolve authentication or provider availability errors shown in the retained adapter
log, then rerun the same command. Zero visible runs do not prove that the original
POST could never create a run. If that state persists, this release has no supported
force-reset or proof-of-no-submission operation: preserve the request identifier and
logs for provider investigation. Do not delete the locator or alter source just to
force a second submission. That recovery limitation is intentional until the adapter
can provide an authoritative, reviewed no-submission contract.

Use `dev run test -- --staged --retry` to repeat a failed or cancelled gate, or
to replace a completed run whose transcript has expired. Fresh native run and job
metadata must prove the previous request is terminal. A new pending request is
atomically persisted before the replacement dispatch. Active, unknown or ambiguous
requests cannot be replaced by this flag; the saved locator is retained. A successful
run is reused by default; `--retry` deliberately requests another full gate.

## Timing, cancellation and logs

The native job has a 90-minute timeout. The client allows up to 30 additional
minutes for scheduling; the full suite may take about an hour. Progress reports
show native state and actual elapsed time. A temporary status-query failure is
logged and retried within the existing deadline; it does not cancel the native job.
When a run is terminal, a provider failure during job, transcript or final metadata
retrieval is retried at most twice for that same run. Invalid or mismatched evidence
is rejected immediately. Persistently unavailable evidence retains the request and
names the explicit terminal-run retry command.

Git diff collection has one 30-second deadline covering output and process completion,
a capped patch buffer and cooperative interrupt checks. Cleanup of an unfinished diff
signals its original process group before reaping the leader, including when that
leader has exited but a helper still holds stdout. The scope is that process group;
descendants that create another group or session are not contained by this client.
Cleanup errors report termination as unverified, and a recorded interrupt retains
its exit code even when cleanup fails. A completed, reaped leader's old group ID is
never signalled.
Console pipe backpressure is bounded to five seconds per write; failure disables that
destination while the private transcript remains available for cancellation records.
Regular-file logging retains the operating system's storage semantics.

The first interrupt, output failure or client deadline requests cancellation
once. An HTTP acknowledgement only confirms that cancellation was requested.
The client polls fresh run and job metadata for terminal state. If termination
cannot be verified within the bounded follow-up, it exits nonzero, reports the
outcome as unknown and retains the request identity. The managed timeout is a
lifetime limit, not evidence that cancellation has completed.

Every invocation creates a unique private UTF-8 log at
`/tmp/test-ci-<UTC timestamp>-<random suffix>.log`. Startup and completion print its
exact path. It records safe stages, provider log paths, the returned CI
transcript, elapsed time and the exit code. Unencodable console characters are
escaped while the log keeps UTF-8. Broken output prevents a false success and
uses the same cancellation/reconciliation path.

Private request locators and temporary indexes use
`$XDG_CACHE_HOME/3d-cli/test-ci` (default `~/.cache/3d-cli/test-ci`).
Set `THREED_CI_CACHE_DIR=/path/to/private/3d-ci-cache` when the workspace needs
a different scratch disk. Temporary capture/scan indexes are removed on exit.
Keep the exact per-invocation logs and request identity until the work is closed;
then remove only those owned paths, including the adapter logs listed in the
main log. These temporary logs are not permanent storage or CI approval records.
