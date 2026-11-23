"""A process-level shared broker fixture for the normal printer CLI.

This fixture returns explicit v1 receipts and retains its small spool across CLI
process exits. It never launches a model, registers a real endpoint, sends a
message, or contacts a printer. Native lifecycle proof belongs to agent-tools.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any


SCRIPT = """#!{python}
import hashlib,json,os,signal,sys
from pathlib import Path
root=Path({root!r})
config=json.loads((root/'fixture.json').read_text())
args=sys.argv[1:]
name=Path(sys.argv[0]).name
def record(file,value):
    with (root/file).open('a') as stream:
        stream.write(json.dumps(value)+'\\n')
if name=='tg-ctl':
    if args[:2]!=['omp-live','status']:
        sys.exit('Native delivery is forbidden in this fixture.')
    print(json.dumps(config['sessions']))
    sys.exit(0)
if name!='agent-sub':
    record('forbidden.jsonl',{{'tool':name,'argv':args}})
    sys.exit('The printer caller must not launch or message directly.')
command=args[0]
source=args[args.index('--source')+1]
record('requests.jsonl',{{'command':command,'source':source,'argv':args}})
base={{'protocol_version':1,'source':source}}
def receipt_path(event_id):
    return root/(hashlib.sha256((source+':'+event_id).encode()).hexdigest()+'.json')
if command=='watch':
    print(json.dumps({{**base,'type':'ready','native_state':'unknown','loss_pending':False,
                       'observed_at':'2026-11-23T12:00:00+00:00','revision':'fixture'}}),flush=True)
    signal.pause()
elif command=='status':
    if '--event-id' in args:
        path=receipt_path(args[args.index('--event-id')+1])
        print(path.read_text() if path.exists() else json.dumps({{**base,'status':'missing','durable':False}}))
    else:
        print(json.dumps({{**base,'owned':{{'state':'absent','owned':False}},'native':{{'state':'vacant'}}}}))
elif command in ('deliver','publish'):
    packet=json.loads(Path(args[args.index('--event-file')+1]).read_text())
    recipients=[args[i+1] for i,arg in enumerate(args) if arg=='--recipient']
    path=receipt_path(packet['event_id'])
    if path.exists():
        print(path.read_text())
        sys.exit(0)
    known={{session['sessionId'] for session in config['sessions']}}
    status=config['repair_status'] if command=='publish' else ('delivered' if set(recipients)<=known else 'pending')
    if not recipients and command=='deliver': status='recorded'
    if packet.get('launch_if_vacant') is False and command=='publish': status='recorded'
    digest=hashlib.sha256(json.dumps([packet,recipients],sort_keys=True).encode()).hexdigest()
    reply={{**base,'status':status,'durable':True,'event_id':packet['event_id'],'digest':digest,
           'received_at':'2026-11-23T12:00:00+00:00','subscriber_ids':recipients,'receipt_id':'fixture-'+digest[:16]}}
    record('events.jsonl',{{'packet':packet,'recipients':recipients,'reply':reply}})
    path.write_text(json.dumps(reply))
    if config.get('lose_first_reply'): sys.exit(7)
    print(json.dumps(reply))
elif command=='retire':
    print(json.dumps({{**base,'status':'held','reason':'fixture_no_owned_worker'}}))
else:
    sys.exit('Unsupported fixture command.')
"""


def install(
    tmp_path: Path,
    sessions: list[dict[str, Any]],
    *,
    repair_status: str = "pending",
    lose_first_reply: bool = False,
) -> tuple[dict[str, str], Path]:
    """Make every external transport/tool explicit and private to this test."""
    root = tmp_path / "shared-broker-fixture"
    root.mkdir(parents=True, exist_ok=True)
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    (root / "fixture.json").write_text(
        json.dumps(
            {
                "sessions": sessions,
                "repair_status": repair_status,
                "lose_first_reply": lose_first_reply,
            }
        )
    )
    for name in ("agent-sub", "tg-ctl", "omp", "tmux", "tg", "systemd-run"):
        path = bindir / name
        path.write_text(SCRIPT.format(python=sys.executable, root=str(root)))
        path.chmod(0o700)
    return {
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "THREED_TEST_REAL_PRINTER_AGENT": "1",
        "TG_CTL_CONFIG_DIR": str(root / "native-authority"),
    }, root


def rows(root: Path, file: str = "events.jsonl") -> list[dict[str, Any]]:
    path = root / file
    return (
        [json.loads(line) for line in path.read_text().splitlines()]
        if path.exists()
        else []
    )
