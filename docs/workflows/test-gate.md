# Project test gate

Run `dev run test` for the full project gate. The repository's `rig.yaml`
passes the uv command with its dev extra and existing dependency list through
`scripts/test_runpod.py` to the installed `runpod-run` tool. Ruff, shellcheck,
yamllint, pytest and mypy execute on an actual RunPod job. The normal pre-commit
hook and its global secret, language and complexity checks remain active.

The installed RunPod runner synchronizes the current checkout, including
uncommitted files, but creates a clean Git snapshot. That snapshot has no staged
diff for the fast test selector. The launcher therefore consumes `--fast` and
runs the full remote gate. Other arguments, for example `-k registry`, reach
pytest unchanged. The launcher propagates failure and timeout exit codes and
does not fall back to running the gate on the workstation.

Cancellation is forwarded once to the runner and its child processes. The
launcher keeps draining output and waits for the runner to remove its pod;
repeated interruption does not interrupt that cleanup. Output or log failures
request the same cleanup and keep draining the pipe.

The RunPod runner owns capacity and spending checks, synchronization, bootstrap
and pod cleanup. This launcher uses its default CPU size, a 30-minute command
timeout and the same system packages as the project's CI job. An unavailable
runner, refusal or failed check blocks the commit. Existing CI workflows run
their test steps directly.

Progress remains visible in the terminal. Every launcher attempt also creates a
unique private log at `/tmp/test-runpod-<UTC timestamp>-<run id>.log`; its exact
path is printed at startup and completion. It records output, timestamps,
elapsed time and the exit code. Do not put credentials in command arguments.
These logs are temporary and may be removed after the associated work is closed.
