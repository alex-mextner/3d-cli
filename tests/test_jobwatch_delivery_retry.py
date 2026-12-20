"""Failed delivery must not be acknowledged; retry a bounded number of times."""

from types import SimpleNamespace
from printer_ops.jobwatch import Finding, JobConfig, Observation
from printer_ops.jobwatch_run import JobWatch
from printer_ops.jobwatch_actions import Outcome


class Sender:
    def __init__(self, answers, folder):
        self.answers = iter(answers)
        self.calls = []
        self.folder = folder
        self.bound = SimpleNamespace(filename="x.gcode")

    def respond(self, action, findings, **kwargs):
        self.calls.append((action, findings, kwargs))
        out = Outcome("u1", "x.gcode", action, False, [], str(self.folder))
        out.add("message", next(self.answers, False), "test delivery")
        return out


def make(sender):
    return JobWatch(
        None,
        None,
        sender,
        JobConfig(),
        None,
        clock=lambda: 0,
        sleep=lambda _: None,
        echo=lambda _: None,
    )


def observation(t, file="x.gcode"):
    return Observation(t, "printing", file, layer=1)


def test_failed_alert_retries_and_only_then_is_marked_delivered(tmp_path):
    sender = Sender([False, True], tmp_path)
    watch = make(sender)
    watch.handle(
        [Finding("camera_unavailable", False, "camera blocked")], observation(0)
    )
    assert "camera_unavailable" not in watch.alerted
    watch.handle([], observation(20))
    assert len(sender.calls) == 1
    watch.handle([], observation(61))
    assert len(sender.calls) == 2
    assert "camera_unavailable" in watch.alerted


def test_failed_delivery_is_bounded(tmp_path):
    sender = Sender([False] * 10, tmp_path)
    watch = make(sender)
    watch.handle([Finding("quality", False, "test")], observation(0))
    for t in [61, 122, 183, 244, 305]:
        watch.handle([], observation(t))
    assert len(sender.calls) == 3
    assert "quality" not in watch.alerted


def test_retry_never_crosses_into_different_job(tmp_path):
    sender = Sender([False, True], tmp_path)
    watch = make(sender)
    watch.handle([Finding("quality", False, "test")], observation(0))
    watch.handle([], observation(61, "other.gcode"))
    assert len(sender.calls) == 1


def test_success_is_not_repeated(tmp_path):
    sender = Sender([True], tmp_path)
    watch = make(sender)
    f = Finding("quality", False, "test")
    watch.handle([f], observation(0))
    watch.handle([f], observation(61))
    assert len(sender.calls) == 1


def test_retry_never_crosses_same_filename_new_native_job(tmp_path):
    sender = Sender([False, True], tmp_path)
    sender.other_job = lambda: "native job id changed"
    watch = make(sender)
    watch.handle([Finding("quality", False, "test")], observation(0))
    watch.handle([], observation(61))
    assert len(sender.calls) == 1
