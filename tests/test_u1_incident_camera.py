"""Regression tests for U1 first-layer silence and intermittent low-overlap pause."""

from pathlib import Path
from printer_ops import jobwatch as J
from printer_ops.jobwatch_quality import QualityWatch
from printer_ops.quality import QualityConfig


def obs(t, layer=1, status="ok", overlap=None, state="printing"):
    nums = {"status": status, "changed": 0.18, "blob_px": 1800, "outside": 0.02}
    if overlap is not None:
        nums["overlap"] = overlap
    if status == "blind":
        nums["reason"] = "toolhead hides the target"
    return J.Observation(
        t,
        state,
        "current.gcode",
        0.01,
        layer,
        400,
        0.2,
        part=J.PartReading(status, nums),
    )


def armed():
    j = J.JobJudge(J.JobConfig(coverage_alert_s=60))
    j.armed = True
    return j


def test_first_layer_is_learning_not_broken_camera():
    v = J.JobJudge(J.JobConfig(coverage_alert_s=60)).step(obs(0))
    assert v.label == "learning"
    assert not any("no camera reading" in s for s in v.notes)


def test_first_layer_unverified_reports_once_without_pause():
    j = J.JobJudge(J.JobConfig(coverage_alert_s=60))
    j.step(obs(0))
    v = j.step(obs(61))
    assert any(f.kind == "first_layer_unverified" for f in v.findings)
    assert J.decide(v.findings) == "alert"
    assert not any(
        f.kind == "first_layer_unverified" for f in j.step(obs(120)).findings
    )


def test_blind_camera_warns_but_never_reports_disappearance():
    j = armed()
    j.step(obs(0, 10, status="blind"))
    v = j.step(obs(61, 10, status="blind"))
    assert any(f.kind == "camera_unavailable" for f in v.findings)
    assert not any(f.critical for f in v.findings)


def test_real_false_pause_overlap_sequence_not_confirmed():
    j = armed()
    findings = []
    for i, p in enumerate([0.2447, 0.2544, 0.3274, 0.2407]):
        findings += j.step(obs(i * 12, 124, overlap=p)).findings
    assert not any(f.kind == J.PART_GONE for f in findings)
    assert any(f.kind == J.PART_MOVED for f in findings)


def test_two_consecutive_absence_readings_still_pause():
    j = armed()
    j.step(obs(0, 10, overlap=0.01))
    assert any(
        f.kind == J.PART_GONE and f.critical
        for f in j.step(obs(12, 10, overlap=0.01)).findings
    )


def test_blind_frame_breaks_absence_votes():
    j = armed()
    j.step(obs(0, 10, overlap=0.01))
    j.step(obs(12, 10, status="blind"))
    assert not any(
        f.kind == J.PART_GONE for f in j.step(obs(24, 10, overlap=0.01)).findings
    )


def test_startup_does_not_report_first_layer_failure():
    j = J.JobJudge(J.JobConfig(coverage_alert_s=60))
    j.step(obs(0, 0))
    v = j.step(obs(600, 0))
    assert not v.findings


def test_quality_does_not_train_on_layer_zero(tmp_path: Path):
    calls = []
    q = QualityWatch(
        "u1",
        tmp_path,
        lambda args: calls.append(args) or {"status": "ok"},
        QualityConfig(),
        J.JobConfig(coverage_alert_s=60),
        "current.gcode",
    )
    assert not q.check(b"not-a-real-photo", obs(0, 0))
    assert not calls
    assert q.judge.report.readings == 0


def test_quality_does_not_train_on_paused_frame(tmp_path: Path):
    calls = []
    q = QualityWatch(
        "u1",
        tmp_path,
        lambda args: calls.append(args) or {"status": "ok"},
        QualityConfig(),
        J.JobConfig(coverage_alert_s=60),
        "current.gcode",
    )
    assert not q.check(b"not-a-real-photo", obs(0, 5, state="paused"))
    assert not calls
