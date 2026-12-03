"""Public, historical-only OMP analysis of preserved printer evidence."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cli.paths import data_dir
from errors import UsageError
from printer_ops.vision_review_contract import read_json
from printer_ops.vision_review_decision import Backend, perform_review
from printer_ops.vision_review_inputs import create_request, select_historical_frames, settings


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.description = "Re-analyse saved captures with native OMP. Historical only; no printer adapter or action."
    parser.add_argument("source", nargs="?", help="archived replay directory, meta.jsonl or indexed capture manifest")
    parser.add_argument("--annotated-frame", action="append", default=[], metavar="JPEG",
                        help="legacy annotated-only image; repeat up to three times (missing raw stays explicit)")
    parser.add_argument("--printer", help="required for legacy annotated-only images")
    parser.add_argument("--filename", help="known historical G-code filename (context only)")
    parser.add_argument("--context", type=Path, help="optional JSON capture/job/expected-geometry context; treated as data")
    parser.add_argument("--model", required=True, help="explicit configured vision-capable provider/model")
    parser.add_argument("--timeout", type=float, default=60.0, help="bounded native timeout, 10-120 seconds")
    parser.add_argument("--output", type=Path, help="private durable review directory; original captures are preserved")
    parser.add_argument("--json", action="store_true")


def _legacy_frame(value: str, filename: str | None) -> dict[str, Any]:
    path = Path(value).expanduser().absolute()
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("legacy evidence must be a regular JPEG no larger than 4 MiB")
    match = re.search(r"-(\d{8}T\d{6}Z)-", path.name)
    captured = datetime.strptime(match[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp() if match else None
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "captured_at": captured, "source_modified": None, "kind": "annotated_only",
            "context": {"file": filename, "raw_unavailable": True, "capture_time_from_filename": bool(match),
                        "visibility_note": "Historical detector overlay present; judge underlying pixels independently."}}


def _inputs(args: argparse.Namespace) -> tuple[str, list[dict[str, Any]], Path]:
    if bool(args.source) == bool(args.annotated_frame):
        raise ValueError("choose an indexed archive source OR --annotated-frame inputs")
    if args.annotated_frame:
        if not args.printer or not 1 <= len(args.annotated_frame) <= 3:
            raise ValueError("annotated-only review requires --printer and one to three images")
        frames = [_legacy_frame(value, args.filename) for value in args.annotated_frame]
        return args.printer, frames, data_dir() / "vision" / "reviews" / "historical"
    source = Path(args.source).expanduser().absolute()
    printer, frames, _ = select_historical_frames(source)
    if args.printer and args.printer != printer:
        raise ValueError("--printer does not match the archived evidence")
    directory = source if source.is_dir() else source.parent
    return printer, frames, directory / "reviews"


def _review(args: argparse.Namespace, backend: Backend | None) -> dict[str, Any]:
    from ai.backends import OmpBackend

    configuration = settings({"enabled": True, "model": args.model, "timeout_seconds": args.timeout})
    printer, frames, default_output = _inputs(args)
    context = read_json(args.context.expanduser().absolute()) if args.context else None
    request = create_request((args.output or default_output).expanduser().absolute(),
                             printer=printer, model=configuration["model"], mode="historical", frames=frames,
                             job=None, manifest=str(Path(args.source).expanduser().absolute()) if args.source else None,
                             additional_context=context)
    result = perform_review(request, backend if backend is not None else OmpBackend(thinking="low"),
                            timeout=configuration["timeout_seconds"])
    return {"mode": "historical", "hardware_commands_sent": False, "request": str(request),
            "result": str(request.parent / "result.json"), "native_events": str(request.parent / "native-events.jsonl"),
            "status": result["status"], "decision": result.get("decision"), "error": result.get("error")}


def run(argv: list[str], *, backend: Backend | None = None) -> int:
    parser = argparse.ArgumentParser(prog="3d printer vision review")
    add_arguments(parser)
    args = parser.parse_args(argv)
    descriptor, log_name = tempfile.mkstemp(prefix="3d-vision-review-", suffix=".log")
    print(f"vision review log: {log_name}", file=sys.stderr, flush=True)
    with os.fdopen(descriptor, "w") as log:
        try:
            report = _review(args, backend)
        except (OSError, ValueError) as exc:
            log.write(f"{type(exc).__name__}: {exc}\n")
            raise UsageError(str(exc), command="printer vision review") from exc
        log.write(json.dumps(report, ensure_ascii=False) + "\n")
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        verdict = (report["decision"] or {}).get("verdict", "UNRESOLVED")
        print(f"Historical visual review: {verdict} ({report['status']}). No printer command sent.")
        print(f"Request: {report['request']}\nResult: {report['result']}\nNative events: {report['native_events']}")
        if report["decision"]:
            print(report["decision"]["reason"])
        if report["error"]:
            print(report["error"])
    return 0 if report["status"] == "reviewed" else 1
