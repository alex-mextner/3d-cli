# ADR: the vision supervisor loads its models only while a print runs (#715)

Date: 2026-11-03. Status: accepted. Ticket: [#715](https://github.com/alex-mextner/3d-cli/issues/715) (relates to
[#639](https://github.com/alex-mextner/3d-cli/issues/639), [#640](https://github.com/alex-mextner/3d-cli/issues/640),
[#641](https://github.com/alex-mextner/3d-cli/issues/641)).

## Problem

`3d-printer-vision@k1se` and `3d-printer-vision@u1` ran for 69 h on the owner's workstation. Neither printed anything:
the K1 SE had been off for 39 h, the U1 idle since 2026-11-01. Each process held about 25 MB resident and **1.2 GB in
swap** (cgroup peak 1.6 GB), together 7.5 points of the host's 32 GB swap; the memory guard of other projects' review and
commit gates refused to run at 74 %. Cause: `run_live` built the whole scorer (Obico ONNX session, CLIP verifier, tier (b)
model) once at process start and never released it; the unit had no memory cap, no `SIGTERM` handler, no exit reason and
no one-per-printer lock.

The owner's words: do not stop the printer monitoring; fix it so that it does not occupy memory and does not run when no
print is going on; it must start and stop by itself.

## Constraints

1. A print can start from the touchscreen, Fluidd, a slicer upload, Home Assistant or a macro; nothing may miss it
   (the owner's requirement of 2026-10-24, #641). Something must therefore watch the printer's state all the time.
2. While no print runs there must be no models in memory, neither resident nor in swap.
3. A restart of the machine or the unit during a print must resume supervision; a lost printer must not spin on an error.

## Options

* **(a) A tiny watcher starts and stops `3d-printer-vision@NAME`** (path / socket activation or `systemctl --user
  start` from `3d-printer-watch@NAME`). Two state machines (the watcher's and the vision loop's) must agree on "a print
  runs"; a start race loses the first frames; the vision unit needs `Restart=on-failure`, a grace logic to exit after the
  print and a start trigger that survives a reboot in mid-print; the `watch` unit would gain the right to start units.
* **(b1) One poller process that spawns a scorer child per print.** Frees everything, but needs frame IPC and a second
  lifecycle (child crash, orphan on `SIGTERM`).
* **(b2) One poller process that builds the scorer in-process on the printing edge and releases it after the print.**
  Chosen. The poller already exists (`VisionCycle`), already tracks the job, and is restart-safe by construction: after
  a reboot in mid-print the first poll says `printing` and builds the scorer. No new process, unit or IPC. Its one risk
  is that freed memory is not returned to the OS, which was measured instead of assumed.

## Decision

`printer_ops/vision_scorer_slot.py` (`ScorerSlot`, stdlib only) owns the scorer. `VisionCycle` tells it once per cycle
what the printer does (`active` = printing or paused, `printing`); it builds before the poll's frame is grabbed, holds
while the print runs or is paused, and releases after `--scorer-grace` seconds (default 300) with no print or no
answer. A release drops the references, runs `gc.collect()` and `malloc_trim(0)`.

Around it, in `vision_detect.run_live`: a preflight that validates `watch.vision` and fetches missing weights at process
start without loading a model (so a bad config fails at start, not at the first print); `SIGTERM` finishes the cycle in
progress, releases the scorer and exits 0 with one `vision exit reason=…` line; an exclusive `flock` per printer
(`printer_ops/vision_lock.py`); one line per printer state change; a settled outage polled every 30 s; a throttled
`--verbose` line. The shipped unit gets `MemoryHigh=2G`, `MemoryMax=3G`, `MemorySwapMax=256M`, `TimeoutStopSec=20`.
`supervise status` and the doctor read the memory of each vision unit from `/proc` and WARN above 150 MB while idle.

## Measurements (2026-11-03, this workstation, Obico + CLIP verifier, tier (b) weights not cached)

| Moment | VmRSS | VmSwap |
|---|---|---|
| process started, nothing imported | 28 MB | 0 |
| scorer built (7.8 s) | 738 MB | 0 |
| 3 frames scored | 756 MB | 0 |
| scorer released | 92 MB | 0 |

The same measured end to end, with the real live loop (`vision run u1 --scorer-grace 6`) against the loopback fake
Moonraker: idle 39 MB, print started 244 then 761 MB (scorer loaded in 2.0 s once the weights were in the page cache),
print complete, 6 s later 92 MB; 0 swap throughout; `SIGTERM` exit status 0.

The 92 MB left is the numpy / OpenCV / onnxruntime libraries; the 150 MB ceiling has room. The live units before the
change: 26 MB RSS and 1,220 MB VmSwap each.

## Consequences

* The always-on guarantee is unchanged: the poller never stops; the first scored frame of a print arrives within one
  cycle of the printing edge plus the model load (~8 s).
* A scorer that is built mid-print (reboot, grace expired during a long outage) has an empty detached-part baseline, as
  a process restart always had.
* The vision unit's memory is bounded; a runaway scorer is stopped by the cgroup and `Restart=always` brings the poller
  back (`ExecStopPost` sends the owner one line when this happens during a print).
* On the owner's workstation the unit files live in the dotfiles repository, not in `~/.config/systemd/user`; that
  copy must carry the shipped template (see `docs/commands/printer.md#the-idle-footprint-and-the-lazy-scorer-715`).
