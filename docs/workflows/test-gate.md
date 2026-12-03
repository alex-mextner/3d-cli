# Project test gate

`dev run test` executes the complete project gate through the installed native
`runpod-run` command. The Python adapter captures the selected source with a private
Git index and materializes an immutable checkout. It does not run the heavy suite on
the workstation. Required review hooks and independent GitHub PR CI remain active.

## Prerequisites

Install the `runpod-offload` skill through the normal Rig workflow. Its documented
RunPod credentials, budget and pod-slot policy must already be configured. The adapter
uses the installed `runpod-run` outside this repository; it never copies credentials
into the source snapshot or changes the native budget, eligibility or account settings.

The default CPU pod is `cpu3g-4`. The native runner checks the current price and budget
before creating a pod. It installs the system packages needed by the full gate,
including OpenSCAD, ImageMagick, shellcheck, Tesseract, mtools, xz, Node, Xvfb and xauth.
Python dependencies are installed as the unprivileged runner with `uv run --frozen
--python 3.11 --extra dev`; the native `--no-python` option only disables its earlier
base-only dependency bootstrap. It does not skip any test or type check.

Set `THREED_RUNPOD_CACHE_DIR` to an existing scratch disk when the default
`$XDG_CACHE_HOME/3d-cli/runpod-gate` would be unsuitable. Source exports must be outside
the repository. Each export is private and removed after the native process finishes;
per-source locks prevent two local invocations from changing the same export.

## Source selection

| Command | Source checked |
| --- | --- |
| `dev run test` | Working versions of tracked and deliberately staged paths |
| `dev run test -- --staged` | Git's selected commit index, including a transaction index |
| `dev run test -- --fast` | Compatibility alias for `--staged`; still the complete gate |
| `dev run test -- --staged --rerun` | Same staged source with an explicit fresh native run |
| `python3 scripts/test_runpod.py --help` | Offline help; no RunPod operation |

New files must be staged deliberately. Other untracked files are not sent. The adapter
never changes the real index, creates a source commit or pushes a source ref. It records
the source base, Git tree and binary-diff SHA-256. An existing snapshot export is never
overwritten. Tracked paths excluded by the native runner's ignore rules are rejected
before a run, rather than silently testing a reduced tree.

On the pod, the normal native runner creates its disposable Git snapshot. The gate
compares that actual tree with the captured tree before testing and checks it again
afterward. The local adapter also compares the current selected source before accepting
the result. Source drift, a missing completion record, failed logging or uncertain
cleanup blocks success. These transcripts are execution evidence, not review stamps.

## Full checks and result reuse

The pod runs `tests/run_gate.py` with no pytest selectors: Ruff, shellcheck, yamllint,
the complete project and Home Assistant integration test suites, then mypy. `--fast`
never reduces those checks. Unknown arguments and selectors such as `-k` are rejected.
The pod command has an 85-minute timeout; the local native-process deadline also allows
20 minutes for preparation. GitHub PR CI retains its independent coverage requirement
and platform jobs, and `gh ship` still requires those checks to pass.

The installed native runner may reuse its own identical-source result within its
existing cache window. The adapter still requires a matching recorded remote finish,
the same selected source and verified pod absence. It creates no separate PASS cache.
`--rerun` requests actual execution through the native runner when investigation needs it.

## Cancellation and cleanup

Every invocation uses a unique owned pod name and retains it in the transcript. Signals
stop only the invocation's native process group. The adapter then uses the documented
`runpod-run --stop <exact-owned-name>` and reads native status to verify that name is
absent. It never uses `--stop all` or stops another job's pod. A timeout, missing result,
failed cancellation or unreadable cleanup status remains a failure with the name and
log available for reconciliation. The independent cancellation defect in the underlying
runner is not claimed fixed by this adapter's additional cleanup.

## Logs

Every invocation automatically prints and writes a unique private UTF-8 transcript at
`/tmp/test-ci-<UTC timestamp>-<random suffix>.log`. It contains the source identity,
progress, native transcript, return code and scoped cleanup result. The native runner
also retains its own run log and ledger under its configured state directory. Preserve
these exact records until the task is verified and closed, then remove only owned scratch.
