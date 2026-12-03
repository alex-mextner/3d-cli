"""Real public CLI with a recording native-JSON OMP fake; no printer configuration exists."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from .workflow_helper import agent_spawns, run_cli

NATIVE = """
import base64, hashlib, json, pathlib, sys
args = sys.argv[1:]
assert "--no-tools" in args and "--tools" not in args
assert "--no-extensions" in args and "--no-context-files" in args
assert "--no-session" in args and "--auto-approve" not in args
policy = pathlib.Path(args[args.index("--config") + 1]).read_text()
assert "enableProjectConfig: false" in policy and "modelFallback: false" in policy
request = json.loads(args[-1])
paths = [pathlib.Path(value[1:]) for value in args if value.startswith("@")]
hashes = [hashlib.sha256(path.read_bytes()).hexdigest() for path in paths]
answer = {"request_id": request["request_id"], "printer": request["printer"], "frame_sha256": hashes,
          "verdict": "CONFIRMED_FAILURE", "failure_type": "spaghetti", "reason": "Synthetic test response only"}
rows = [
    {"type": "message_end", "message": {"role": "user", "content": [
        {"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(path.read_bytes()).decode()}
        for path in paths]}},
    {"type": "message_end", "message": {"role": "assistant", "provider": "anthropic",
     "model": "claude-sonnet-5-5", "stopReason": "stop",
     "content": [{"type": "text", "text": json.dumps(answer)}]}},
    {"type": "agent_end", "isTerminal": True},
]
for row in rows:
    print(json.dumps(row))
"""


def test_saved_annotated_review_via_public_cli_never_creates_live_control(tmp_path: Path) -> None:
    """An operator reviews a saved image and receives an archived assessment without opening live control."""
    fake = tmp_path / "native-omp"
    fake.write_text(f"#!{sys.executable}\n" + NATIVE)
    fake.chmod(0o755)
    frame = tmp_path / "k1se-20261117T225644Z-vision_spaghetti_vetoed.jpg"
    frame.write_bytes(b"synthetic historical evidence")
    result = run_cli(tmp_path, "printer", "vision", "review", "--annotated-frame", str(frame),
                     "--printer", "k1se", "--model", "anthropic/claude-sonnet-5-5", "--json",
                     env_extra={"THREED_OMP": str(fake), "XDG_RUNTIME_DIR": str(tmp_path / "runtime")})
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    request = json.loads(Path(report["request"]).read_text())
    receipt = json.loads(Path(report["result"]).read_text())
    assert request["mode"] == "historical" and request["job"] is None
    assert request["frames"][0]["kind"] == "annotated_only"
    assert receipt["decision"]["verdict"] == "CONFIRMED_FAILURE"
    assert receipt["hardware_commands_sent"] is False
    assert not agent_spawns(tmp_path)
    assert "vision review log:" in result.stderr


def test_review_help_is_public_and_explains_historical_scope(tmp_path: Path) -> None:
    """An operator discovers the saved-image command and learns that it does not connect to a printer."""
    result = run_cli(tmp_path, "printer", "vision", "review", "--help")
    assert result.returncode == 0
    assert "--annotated-frame" in result.stdout and "Historical" in result.stdout
    assert "no printer adapter" in result.stdout
