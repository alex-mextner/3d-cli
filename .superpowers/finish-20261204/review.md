## Sol-correctness [correctness] [ok]

`omp -p --no-session --tools read,grep,glob --model openai-codex/gpt-6.1-sol @<payloadfile>`

- **[P2] Wrong Z coordinate system shifts reconstructed surfaces** — `lib/commands/vision_inspect_analyze.py:27`. Heights come from `toolhead.position`, but `CameraModel` defines its projection using **G-code Z** (`vision_geometry.py:86–96`). With a nonzero homing/G-code offset, reconstruction silently shifts surface heights while retaining low reprojection error; valid points can also fail the volume gate. Read `state["gcode_move"]["gcode_position"][2]`. Existing synthetic tests omit differing toolhead/G-code coordinates.

- **[P2] Malformed inputs escape structured CLI errors** — `lib/commands/vision_inspect_analyze.py:107–108`. The exception handler misses ordinary malformed-input failures: an empty calibration produces `AttributeError` at `raw.get(...)`, invalid YAML raises `yaml.YAMLError`, and a short position array raises `IndexError`. These bypass `UsageError` and produce tracebacks. Validate document/position shapes and translate YAML parsing errors; the CLI test covers only an empty frames list.

Read-only inspection; no execution or edits. No cleanup/reset regression identified in the V4L2 extraction.

stderr:
Warning: MCP server "paper" failed to connect: ECONNREFUSED: Unable to connect. Is the computer able to access the url?; its tools are unavailable for this run.
Working...

---

## Sol-consistency [consistency] [ok]

`omp -p --no-session --tools read,grep,glob --model openai-codex/gpt-6.1-sol @<payloadfile>`

- **P1 — Wrong coordinate system for metric reconstruction.** `lib/commands/vision_inspect_analyze.py:27` reads `toolhead.position[2]`, but `CameraModel.world()` (`lib/vision_geometry.py:87–94`) expects **G-code Z**. Journals contain both coordinates, which differ with homing/G-code offsets. Feeding toolhead Z silently shifts reconstructed surface heights; reprojection can remain perfect, so quality gates cannot detect it. Read `state["gcode_move"]["gcode_position"][2]`. Existing synthetic tests omit nonzero coordinate offsets.

- **P2 — Saved journals depend on the capture working directory.** `lib/commands/vision_inspect_analyze.py:23` opens frame paths relative to the analyser’s current directory. The producer (`lib/commands/vision_inspect.py:137–139`) records relative paths when `--out` is relative. Running analysis elsewhere therefore rejects valid saved inspections. Define a shared path contract: absolute capture paths, or journal-relative paths written and resolved consistently. Current e2e tests use absolute paths exclusively.

- **P2 — Invalid saved inputs escape structured CLI errors.** `lib/commands/vision_inspect_analyze.py:108` does not catch `yaml.YAMLError` from calibration parsing at line 38. Malformed YAML consequently produces a traceback; likewise, a JSON list instead of a journal object raises uncaught `AttributeError` at line 17, and a short position array raises uncaught `IndexError` at line 27. Validate input structure and translate parser failures into `UsageError`; the dispatcher catches only structured application errors.

Read-only review; no execution, edits, or printer access. No behavioral regression identified in the V4L2 helper extraction.

stderr:
Warning: MCP server "paper" failed to connect: ECONNREFUSED: Unable to connect. Is the computer able to access the url?; its tools are unavailable for this run.
Working...

---

## Sol-quality [quality] [ok]

`omp -p --no-session --tools read,grep,glob --model openai-codex/gpt-6.1-sol @<payloadfile>`

- **[P2] Incomplete input-validation boundary leaks tracebacks.** `lib/commands/vision_inspect_analyze.py:16–27,38–39,108`: valid JSON such as `[]` raises `AttributeError`; a short `position` raises `IndexError`; malformed calibration YAML raises `yaml.YAMLError`. None becomes the intended structured `UsageError`. Validate journal/calibration mappings and position dimensions explicitly; translate YAML parser errors locally. Add CLI refusal cases for these inputs—the existing empty-frames test misses them.

- **[P2] Repeated file reads can associate evidence hashes with different inputs.** `lib/commands/vision_inspect_analyze.py:45,92–95`: calibration, journal and images are hashed after independently reading/decoding them. If a source changes during analysis, the report fingerprints bytes that did not produce its results. Read each input once, compute its hash from that buffer, and parse/decode the same buffer. This also removes duplicated I/O and keeps provenance ownership in the input-loading helpers.

Static review only; no execution or edits. No cleanup/dequeue/reset behavior regression identified in the V4L2 extraction.

stderr:
Warning: MCP server "paper" failed to connect: ECONNREFUSED: Unable to connect. Is the computer able to access the url?; its tools are unavailable for this run.
Working...
