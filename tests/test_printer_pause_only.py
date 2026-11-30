"""Monitoring never cancels a print: it pauses (critical) or alerts (warning) (Refs #789).

The owner's order (2026-11-30): "remove print cancellations from our monitoring, only pauses". Three layers,
each pinned here against the loopback fakes (nothing touches a real printer):

  policy    `jobwatch.decide` never answers `cancel`, whatever `on_fail` says and whatever the finding;
  actuator  `Responder("cancel")`, a bare `adapter.cancel()` and a cancelling G-code/macro never reach the
            printer; the one cancel left is the owner's `3d printer cancel`, which needs a consent object
            made from the typed printer name and the typed job file (printer_ops/cancel_guard.py);
  identity  a monitor bound to a job never pauses ANOTHER native job that has the same file name.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from errors import InvalidArgument
from printer_fakes import FakeCreality, FakeMoonraker, k1_state, u1_status
from printer_fault_proxy import FaultProxy
from printer_ops import cancel_guard
from printer_ops import jobwatch as J
from printer_ops import jobwatch_actions as A
from printer_ops.base import PAUSED, PRINTING, PrinterRefused
from printer_ops.creality import CrealityStockAdapter
from printer_ops.moonraker import MoonrakerAdapter

LIB = Path(__file__).resolve().parent.parent / "lib"

GONE = J.Finding(J.PART_GONE, True, "the part is gone")
SPAGHETTI = J.Finding(J.SPAGHETTI, True, "spaghetti")
NOODLE = J.Finding(J.NOODLE, True, "the printer's own noodle verdict")
RUNOUT = J.Finding("signal_filament", True, "filament runout")
HEATER = J.Finding("signal_heater", True, "heater lost")
WARNING = J.Finding(J.PART_MOVED, False, "part moved")


# ---- policy -------------------------------------------------------------------------------------


@pytest.mark.parametrize("finding", [GONE, SPAGHETTI, NOODLE, RUNOUT, HEATER])
def test_decide_never_cancels_a_critical_finding_it_pauses(finding: J.Finding) -> None:
    assert J.decide([finding]) == "pause"
    assert J.decide([WARNING, finding]) == "pause"


def test_decide_a_warning_only_alerts() -> None:
    assert J.decide([WARNING]) == "alert"
    assert J.decide([]) == "alert"


@pytest.mark.parametrize("on_fail", ["auto", "pause", "cancel"])
def test_every_on_fail_setting_ends_as_a_pause(on_fail: str) -> None:
    """The whole chain for a lost part: the config value (legacy `cancel` included) is read by job_config, the
    decision is `pause`."""
    from printer_ops import jobwatch_run as R

    cfg = R.job_config(
        R.parse_args(["u1", "--job"]), {"on_fail": on_fail}, Path("runs")
    )
    assert cfg.on_fail == "pause"
    assert J.decide([GONE]) == "pause"


def test_cancel_is_not_an_on_fail_choice_any_more() -> None:
    assert "cancel" not in J.ON_FAIL


# ---- the actuator: Responder ----------------------------------------------------------------------


def moon(
    state: str = "printing", name: str = "part.gcode", job_id: str = "000042"
) -> FakeMoonraker:
    m = FakeMoonraker(status=u1_status(state, name, 0.3))
    m.history = [
        {"job_id": job_id, "filename": name, "status": "in_progress", "start_time": 1.0}
    ]
    return m


def responder(adapter: MoonrakerAdapter, tmp_path: Path) -> A.Responder:
    return A.Responder(
        adapter,
        A.bind(adapter),
        out_dir=tmp_path / "runs",
        tg_dry_run=True,
        sleep=lambda s: None,
        verify_s=0.0,
        echo=lambda s: None,
        evidence_fn=lambda p, j, d: "fake",
    )


def test_a_responder_told_to_cancel_pauses_instead_and_never_posts_cancel(
    tmp_path: Path,
) -> None:
    m = moon()
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        r = responder(adapter, tmp_path)
        out = r.respond("cancel", [GONE], layer=20, files={}, extra={})
    assert [w.path for w in m.writes()] == ["/printer/print/pause"]
    assert out.action == "pause"
    steps = {s.name: s for s in out.steps}
    assert steps["cancel"].ok is False and "never cancels" in steps["cancel"].detail
    assert steps["pause"].ok is True


def test_a_responder_that_cannot_pause_still_never_cancels(tmp_path: Path) -> None:
    m = moon(
        "paused"
    )  # already paused by the printer: nothing to send, and certainly no cancel
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        r = responder(adapter, tmp_path)
        r.respond("cancel", [GONE], layer=1, files={}, extra={})
    assert m.writes() == []


def test_the_responder_send_step_has_no_cancel_route(tmp_path: Path) -> None:
    m = moon()
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        r = responder(adapter, tmp_path)
        out = A.Outcome("u1", "part.gcode", "cancel", False, [], str(tmp_path))
        r.send("cancel", out)
    assert m.writes() == []
    assert out.steps and out.steps[0].ok is False


# ---- the actuator: adapters -----------------------------------------------------------------------


def test_a_bare_moonraker_cancel_is_refused_before_the_wire() -> None:
    m = moon()
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        with pytest.raises(PrinterRefused, match="owner"):
            adapter.cancel()
    assert m.writes() == []


def test_a_bare_creality_cancel_is_refused_before_the_wire() -> None:
    k1 = FakeCreality(state=k1_state(1, 0, "part.gcode"))
    with k1.serve():
        adapter = CrealityStockAdapter(
            "k1se",
            "127.0.0.1",
            k1.http_port,
            ws_port=k1.ws_port,
            listen_s=0.4,
            confirm_s=1.0,
        )
        with pytest.raises(PrinterRefused, match="owner"):
            adapter.cancel()
    assert not [c for c in k1.ws_commands() if c.get("method") == "set"]


def test_a_consent_for_another_printer_does_not_open_the_adapter() -> None:
    m = moon()
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        other = cancel_guard.confirm_owner_cancel(
            "k1se", "part.gcode", "k1se", "part.gcode"
        )
        with pytest.raises(PrinterRefused, match="another printer|k1se"):
            adapter.cancel(other)
    assert m.writes() == []


def test_the_owner_consent_opens_the_moonraker_adapter() -> None:
    m = moon()
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        adapter.cancel(
            cancel_guard.confirm_owner_cancel("u1", "part.gcode", "u1", "part.gcode")
        )
    assert [w.path for w in m.writes()] == ["/printer/print/cancel"]


@pytest.mark.parametrize(
    "script",
    [
        "CANCEL_PRINT",
        "cancel_print",
        "  CANCEL_PRINT  REASON=x",
        "G28\nCANCEL_PRINT",
        "M117 hi\n; note\nSDCARD_RESET_FILE",
        "N123 CANCEL_PRINT",
        "n7 cancel_print*71",
        "N9CANCEL_PRINT",
        "SET_PAUSE_NEXT_LAYER ENABLE=1 MACRO=CANCEL_PRINT",
        'N4 SET_PAUSE_AT_LAYER LAYER=5 MACRO="sdcard_reset_file"',
        "SET_PAUSE_NEXT_LAYER ENABLE=1 MACRO=CANCEL_PRINT#comment",
        "SET_PAUSE_NEXT_LAYER ENABLE=1 MACRO='cancel_print.'",
        "SET_PAUSE_NEXT_LAYER ENABLE=1 MACRO=N123CANCEL_PRINT",
        'SET_PAUSE_NEXT_LAYER ENABLE=1 MACRO="N1 CANCEL_PRINT"',
        "SET_PAUSE_NEXT_LAYER MACRO=n42sdcard_reset_file",
        "SET_PAUSE_NEXT_LAYER ENABLE=1 MACRO= N7 CANCEL_PRINT",
        "CANCEL_PRINT#x",
    ],
)
def test_a_cancelling_script_never_reaches_the_printer(script: str) -> None:
    m = moon()
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        with pytest.raises(PrinterRefused, match="cancel"):
            adapter.run_gcode(script)
        with pytest.raises(PrinterRefused, match="cancel"):
            adapter.gcode_request(script)
    assert m.writes() == [] and m.scripts == []


def test_a_harmless_script_still_runs() -> None:
    m = moon("standby", "")
    with m.serve():
        MoonrakerAdapter("u1", "127.0.0.1", m.port).run_gcode("M117 hello\nG28")
    assert m.scripts == ["M117 hello\nG28"]


def test_a_callback_that_is_not_a_cancel_still_runs() -> None:
    m = moon("standby", "")
    with m.serve():
        MoonrakerAdapter("u1", "127.0.0.1", m.port).run_gcode(
            "SET_PAUSE_NEXT_LAYER ENABLE=1 MACRO=PAUSE"
        )
    assert m.scripts == ["SET_PAUSE_NEXT_LAYER ENABLE=1 MACRO=PAUSE"]


def test_a_consent_for_one_job_does_not_cancel_the_job_that_took_its_place() -> None:
    m = moon(name="a.gcode")
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        consent = cancel_guard.confirm_owner_cancel("u1", "a.gcode", "u1", "a.gcode")
        m.status = u1_status(
            "printing", "b.gcode", 0.1
        )  # a ended, b was queued behind it
        with pytest.raises(PrinterRefused, match="a.gcode.*b.gcode"):
            adapter.cancel(consent)
        m.status = u1_status("standby", "", 0.0)  # or nothing runs any more
        with pytest.raises(PrinterRefused, match=r"\(none\)"):
            adapter.cancel(consent)
    assert m.writes() == []


def test_a_creality_consent_for_another_job_sends_no_stop() -> None:
    k1 = FakeCreality(state=k1_state(1, 0, "b.gcode"))
    with k1.serve():
        adapter = CrealityStockAdapter(
            "k1se",
            "127.0.0.1",
            k1.http_port,
            ws_port=k1.ws_port,
            listen_s=0.4,
            confirm_s=1.0,
        )
        consent = cancel_guard.confirm_owner_cancel(
            "k1se", "a.gcode", "k1se", "a.gcode"
        )
        with pytest.raises(PrinterRefused, match="a.gcode"):
            adapter.cancel(consent)
    assert not [c for c in k1.ws_commands() if c.get("method") == "set"]


def test_the_consent_needs_both_typed_names_to_match() -> None:
    with pytest.raises(PrinterRefused, match="printer"):
        cancel_guard.confirm_owner_cancel("u1", "part.gcode", "k1se", "part.gcode")
    with pytest.raises(PrinterRefused, match="job"):
        cancel_guard.confirm_owner_cancel("u1", "part.gcode", "u1", "other.gcode")
    with pytest.raises(PrinterRefused, match="printer"):
        cancel_guard.confirm_owner_cancel("u1", "part.gcode", None, "part.gcode")
    with pytest.raises(PrinterRefused, match="job"):
        cancel_guard.confirm_owner_cancel("u1", None, "u1", "part.gcode")


def test_a_consent_cannot_be_forged_by_hand() -> None:
    with pytest.raises(PrinterRefused):
        cancel_guard.OwnerCancel("u1", "part.gcode")


# ---- identity: the same file name is not the same job -----------------------------------------------


def test_a_monitor_never_pauses_a_new_native_job_that_has_the_same_file_name(
    tmp_path: Path,
) -> None:
    m = moon(job_id="000042")
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        r = responder(adapter, tmp_path)
        assert r.bound == A.Bound("u1", "part.gcode", "000042", True)
        # the watched job ended and the owner started the same file again: a new job, same name
        m.history = [
            {
                "job_id": "000043",
                "filename": "part.gcode",
                "status": "in_progress",
                "start_time": 9.0,
            }
        ]
        out = r.respond("pause", [GONE], layer=2, files={}, extra={})
    assert m.writes() == []
    assert out.action == "alert"
    detail = [s for s in out.steps if s.name == "pause"][0].detail
    assert "000043" in detail and "000042" in detail and "different job" in detail


def test_a_history_that_lagged_at_the_start_never_lets_a_replacement_job_be_paused(
    tmp_path: Path,
) -> None:
    """The history answered `[]` when the watch was bound (it had not recorded the job yet): no native id was
    established. A later history that names a job cannot prove that job is the watched one."""
    m = moon(job_id="000042")
    with m.serve():
        m.history = []
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        r = responder(adapter, tmp_path)
        assert r.bound == A.Bound("u1", "part.gcode", None, True)
        m.history = [
            {
                "job_id": "000043",
                "filename": "part.gcode",
                "status": "in_progress",
                "start_time": 9.0,
            }
        ]
        out = r.respond("pause", [GONE], layer=2, files={}, extra={})
    assert m.writes() == [] and out.action == "alert"
    detail = [s for s in out.steps if s.name == "pause"][0].detail
    assert "never established" in detail and "000043" in detail


@pytest.mark.parametrize(
    "history",
    [
        [],
        [
            {
                "job_id": "000042",
                "filename": "part.gcode",
                "status": "completed",
                "start_time": 1.0,
            }
        ],
        [
            {
                "job_id": "000043",
                "filename": "part.gcode",
                "status": "completed",
                "start_time": 9.0,
            }
        ],
    ],
    ids=["no records", "bound job already finished", "another finished job"],
)
def test_a_history_that_does_not_show_the_watched_job_running_pauses_nothing(
    tmp_path: Path, history: list[dict[str, Any]]
) -> None:
    m = moon(job_id="000042")
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        r = responder(adapter, tmp_path)
        m.history = history  # the printer shows the file printing; its history cannot say it is job 42
        out = r.respond("pause", [GONE], layer=2, files={}, extra={})
    assert m.writes() == []
    assert out.action == "alert"
    assert "cannot confirm" in [s for s in out.steps if s.name == "pause"][0].detail


def test_the_bound_job_itself_is_still_paused(tmp_path: Path) -> None:
    m = moon(job_id="000042")
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        out = responder(adapter, tmp_path).respond(
            "pause", [GONE], layer=2, files={}, extra={}
        )
    assert [w.path for w in m.writes()] == ["/printer/print/pause"]
    assert out.action == "pause"
    assert PAUSED and PRINTING


def test_a_history_that_cannot_be_read_at_all_falls_back_to_the_documented_pause(
    tmp_path: Path,
) -> None:
    """Only an UNREADABLE history (no [history] component, a dead endpoint) cannot tell the jobs apart: the pause, which
    the owner resumes with one click, still goes out. A history that answers is a different case (above)."""
    m = moon(job_id="000042")
    with m.serve(), FaultProxy(m.port).serve() as wire:
        adapter = MoonrakerAdapter("u1", "127.0.0.1", wire.port)
        r = responder(adapter, tmp_path)
        assert r.bound.job_id == "000042"
        wire.faults["/server/history/list"] = 503
        out = r.respond("pause", [GONE], layer=2, files={}, extra={})
    assert wire.writes() == ["/printer/print/pause"]
    assert out.action == "pause"


def test_a_printer_without_history_is_bound_by_file_and_still_paused(
    tmp_path: Path,
) -> None:
    from printer_ops.base import UnsupportedOperation

    class NoHistory(MoonrakerAdapter):
        def history(self, limit: int) -> list[Any]:
            raise UnsupportedOperation("no history", command="history")

    m = moon(job_id="000042")
    with m.serve():
        adapter = NoHistory("u1", "127.0.0.1", m.port)
        r = responder(adapter, tmp_path)
        assert r.bound == A.Bound("u1", "part.gcode", None)
        out = r.respond("pause", [GONE], layer=2, files={}, extra={})
    assert [w.path for w in m.writes()] == ["/printer/print/pause"]
    assert out.action == "pause"


def test_a_pause_the_printer_refuses_is_an_alert_and_never_a_cancel(
    tmp_path: Path,
) -> None:
    m = moon()
    with m.serve(), FaultProxy(m.port, {"/printer/print/pause": 500}).serve() as wire:
        adapter = MoonrakerAdapter("u1", "127.0.0.1", wire.port)
        r = responder(adapter, tmp_path)
        out = r.respond("cancel", [GONE], layer=2, files={}, extra={})
    assert wire.writes() == ["/printer/print/pause"]  # tried once, no fallback
    assert m.writes() == []
    steps = {s.name: s for s in out.steps}
    assert steps["pause"].ok is False and "did not accept" in steps["pause"].detail


# ---- the consent is bound to the native job, not only to the file name ----------------------------


def test_a_consent_made_for_a_native_job_does_not_cancel_the_same_file_started_again() -> (
    None
):
    """The owner agreed to cancel job 000042 of part.gcode; it ended and the same file runs again as job 000043: the
    file name matches, the native job does not: nothing is sent."""
    m = moon(job_id="000042")
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        consent = cancel_guard.confirm_owner_cancel(
            "u1", "part.gcode", "u1", "part.gcode", job_id="000042"
        )
        m.history = [
            {
                "job_id": "000043",
                "filename": "part.gcode",
                "status": "in_progress",
                "start_time": 9.0,
            }
        ]
        with pytest.raises(PrinterRefused, match="000042.*000043"):
            adapter.cancel(consent)
    assert m.writes() == []


@pytest.mark.parametrize(
    "history",
    [
        [],
        [
            {
                "job_id": "000042",
                "filename": "part.gcode",
                "status": "completed",
                "start_time": 1.0,
            }
        ],
    ],
    ids=["no records", "the job already finished"],
)
def test_a_consent_with_a_native_job_needs_that_job_running_in_the_history(
    history: list[dict[str, Any]],
) -> None:
    m = moon(job_id="000042")
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        consent = cancel_guard.confirm_owner_cancel(
            "u1", "part.gcode", "u1", "part.gcode", job_id="000042"
        )
        m.history = history
        with pytest.raises(PrinterRefused, match="history"):
            adapter.cancel(consent)
    assert m.writes() == []


def test_a_consent_with_a_native_job_is_not_acted_on_when_the_history_cannot_be_read() -> (
    None
):
    m = moon(job_id="000042")
    with m.serve(), FaultProxy(m.port).serve() as wire:
        adapter = MoonrakerAdapter("u1", "127.0.0.1", wire.port)
        consent = cancel_guard.confirm_owner_cancel(
            "u1", "part.gcode", "u1", "part.gcode", job_id="000042"
        )
        wire.faults["/server/history/list"] = 503
        with pytest.raises(PrinterRefused, match="history"):
            adapter.cancel(consent)
    assert wire.writes() == []


def test_a_consent_for_the_native_job_that_still_runs_cancels_it() -> None:
    m = moon(job_id="000042")
    with m.serve():
        adapter = MoonrakerAdapter("u1", "127.0.0.1", m.port)
        adapter.cancel(
            cancel_guard.confirm_owner_cancel(
                "u1", "part.gcode", "u1", "part.gcode", job_id="000042"
            )
        )
    assert [w.path for w in m.writes()] == ["/printer/print/cancel"]


def test_native_job_id_is_read_only_from_a_running_record_of_the_same_file() -> None:
    m = moon(job_id="000042")
    with m.serve(), FaultProxy(m.port).serve() as wire:
        adapter = MoonrakerAdapter("u1", "127.0.0.1", wire.port)
        assert cancel_guard.native_job_id(adapter, "part.gcode") == "000042"
        with pytest.raises(
            PrinterRefused, match="cannot confirm"
        ):  # another file is running
            cancel_guard.native_job_id(adapter, "other.gcode")
        m.history = []
        with pytest.raises(
            PrinterRefused, match="cannot confirm"
        ):  # an answering history without the job
            cancel_guard.native_job_id(adapter, "part.gcode")
        m.history = [
            {
                "job_id": "000042",
                "filename": "part.gcode",
                "status": "completed",
                "start_time": 1.0,
            }
        ]
        with pytest.raises(
            PrinterRefused, match="completed"
        ):  # it lags: the job is not shown running
            cancel_guard.native_job_id(adapter, "part.gcode")
        m.history = [
            {
                "job_id": "000042",
                "filename": "part.gcode",
                "status": "in_progress",
                "start_time": 1.0,
            }
        ]
        wire.faults["/server/history/list"] = (
            404  # no [history] component: the file name is all there is
        )
        assert cancel_guard.native_job_id(adapter, "part.gcode") is None
    assert wire.writes() == []


# ---- the command line: `--on-fail cancel` and legacy config ------------------------------------------


def test_on_fail_cancel_on_the_command_line_is_rejected_with_the_way_out() -> None:
    from printer_ops import jobwatch_run as R

    with pytest.raises(InvalidArgument) as info:
        R.parse_args(["u1", "--job", "--on-fail", "cancel"])
    text = info.value.render(color=False)
    assert "pause" in text and "owner" in text and "3d printer cancel" in text


def test_on_fail_other_values_still_parse() -> None:
    from printer_ops import jobwatch_run as R

    assert R.parse_args(["u1", "--job", "--on-fail", "pause"]).on_fail == "pause"
    assert R.parse_args(["u1", "--job", "--on-fail", "auto"]).on_fail == "auto"
    with pytest.raises(InvalidArgument):
        R.parse_args(["u1", "--job", "--on-fail", "nonsense"])


def test_a_legacy_config_on_fail_cancel_becomes_pause_and_says_so(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from printer_ops import jobwatch_run as R

    cfg = R.job_config(
        R.parse_args(["u1", "--job"]), {"on_fail": "cancel"}, Path("runs")
    )
    assert cfg.on_fail == "pause"
    err = capsys.readouterr().err
    assert "on_fail: cancel" in err and "pause" in err


def test_a_legacy_first_layer_max_is_dropped_with_a_warning_not_an_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`first_layer_max` only chose when to cancel; an old config that still has it must start the watch (a
    watcher that dies at start leaves the print unwatched)."""
    from printer_ops import jobwatch_run as R

    cfg = R.job_config(
        R.parse_args(["u1", "--job"]),
        {"first_layer_max": 3, "interval_s": 30},
        Path("runs"),
    )
    assert cfg.interval_s == 30 and cfg.on_fail == "pause"
    assert "first_layer_max is ignored" in capsys.readouterr().err


def test_the_shipped_defaults_pause() -> None:
    from printer_ops import jobwatch_run as R

    cfg = R.job_config(R.parse_args(["u1", "--job"]), {}, Path("runs"))
    assert J.decide([GONE]) == "pause" and cfg.on_fail == "pause"


# ---- audit: no monitoring module can reach a cancel --------------------------------------------------


def _py(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py"))


def test_only_the_owner_command_calls_adapter_cancel() -> None:
    """Every `.cancel(...)` call in the printer code is a bug here: the monitors, the guard, vision, auto-pause,
    subscriptions and the agent have no cancel to call. The owner's command is the one place (commands/printer.py)."""
    hits = [
        f"{path.relative_to(LIB)}:{node.lineno}"
        for path in _py(LIB / "printer_ops")
        + _py(LIB / "printer_doctor")
        + _py(LIB / "printers_cli")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "cancel"
    ]
    assert hits == []


def test_the_consent_is_made_only_by_the_owner_command() -> None:
    makers: list[str] = []
    for path in _py(LIB):
        if path.name == "cancel_guard.py":
            continue
        if re.search(
            r"\bconfirm_owner_cancel\b|\bOwnerCancel\(",
            path.read_text(encoding="utf-8"),
        ):
            makers.append(str(path.relative_to(LIB)))
    assert makers == ["commands/printer.py"]


def test_the_cancel_endpoint_and_macro_appear_only_behind_the_guard() -> None:
    allowed = {
        "printer_ops/moonraker.py",
        "printer_ops/cancel_guard.py",
        "printer_ops/macros.py",
    }
    seen: list[str] = []
    for path in _py(LIB / "printer_ops"):
        rel = str(path.relative_to(LIB))
        text = path.read_text(encoding="utf-8")
        code_hit: Any = re.search(r"print/cancel|[\"']CANCEL_PRINT[\"']", text)
        if code_hit and rel not in allowed:
            seen.append(rel)
    assert seen == []


def test_the_agent_prompts_never_tell_an_agent_to_cancel() -> None:
    """The prompts of the temporary agent and the subscription alerts say what to do with a lost print: pause it and ask.
    None of them hands over the cancel command."""
    for name in (
        "printer_agent.py",
        "subscriptions.py",
        "watch_sinks.py",
        "auto_pause.py",
        "guard.py",
    ):
        text = (LIB / "printer_ops" / name).read_text(encoding="utf-8")
        assert not re.search(
            r"printer cancel|printer .* cancel .*--yes|CANCEL_PRINT\b(?!/)",
            text.replace("END_PRINT / CANCEL_PRINT", ""),
        ), name


def test_every_agent_prompt_route_carries_the_one_cancel_policy() -> None:
    """The rule is ONE text (`agent_policy`) in every prompt an agent of any harness can receive: the temporary agent's
    role file, the alert text of subscriptions and `--steer` (info and warning alike), the bed-free answer."""
    from printer_ops import printer_agent, subscriptions
    from printer_ops.agent_policy import OWNER_CANCEL_POLICY
    from printer_ops.watch import INFO, Event
    from printer_ops.watch import WARNING as WARN

    role = printer_agent.ROLE.format(
        printer="u1", events="e", fresh="f", cancel_policy=OWNER_CANCEL_POLICY
    )
    assert OWNER_CANCEL_POLICY in role
    for severity in (INFO, WARN):
        event = Event("u1", "noodle", severity, "x", {}, key="k", ts=1.0)
        assert OWNER_CANCEL_POLICY in subscriptions.alert_text([event], "[h]", [])
        assert OWNER_CANCEL_POLICY in printer_agent.agent_alert([event], "u1")
    bed_free = Event("u1", "bed_free", INFO, "free", {}, key="k", ts=1.0)
    sub = subscriptions.Subscription(id="s1", session="abc")
    assert OWNER_CANCEL_POLICY in subscriptions.bed_free_message(bed_free, sub)
    assert "PAUSED" in OWNER_CANCEL_POLICY and "NEVER cancel" in OWNER_CANCEL_POLICY
