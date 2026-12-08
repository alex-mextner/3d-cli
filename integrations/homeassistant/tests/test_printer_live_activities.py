# Copyright 2026 Alex Mextner
"""Lifecycle regressions for the declarative observer; no network or device calls."""

from __future__ import annotations

import ast
import datetime as dt
import hashlib
import json
import math
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import jinja2
import yaml

if TYPE_CHECKING:
    from collections.abc import Iterator

NOW = 1_796_670_000


class States:
    """Minimal state registry for the real package templates."""

    def __init__(self) -> None:
        self.values = {}

    def set(self, entity, value, age=0, **attributes: Any) -> None:
        self.values[entity] = SimpleNamespace(
            state=str(value),
            last_changed=dt.datetime.fromtimestamp(NOW - age, dt.timezone.utc),
            attributes=attributes,
        )

    def __call__(self, entity) -> str:
        item = self[entity]
        return item.state if item else "unknown"

    def __getitem__(self, entity) -> SimpleNamespace | None:
        """Return an HA-like state object or None."""
        return self.values.get(entity)


def from_json(value, default=None) -> Any:
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def is_number(value) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


class Runner:
    """Render the real package templates and execute only their declarative branches."""

    def __init__(self, states) -> None:
        self.states = states
        self.now = NOW
        self.calls = []
        self.notify_failures = 0
        self.env = jinja2.Environment(
            undefined=jinja2.StrictUndefined,
            autoescape=False,  # noqa: S701 - HA native templates, not HTML
        )
        self.env.filters["sha256"] = lambda value: hashlib.sha256(
            value.encode()
        ).hexdigest()
        self.env.filters["from_json"] = from_json
        self.env.filters["to_json"] = lambda value: json.dumps(
            value, ensure_ascii=False
        )
        self.env.globals.update(
            states=states,
            is_state=lambda entity, value: states(entity) == value,
            has_value=lambda entity: states(entity) not in ("unknown", "unavailable"),
            state_attr=lambda entity, key: (
                states[entity].attributes.get(key) if states[entity] else None
            ),
            now=lambda: dt.datetime.fromtimestamp(self.now, dt.timezone.utc),
            as_timestamp=lambda value, _default=None: (
                value.timestamp() if isinstance(value, dt.datetime) else float(value)
            ),
            is_number=is_number,
        )

    def render(self, value, variables) -> Any:
        if isinstance(value, dict):
            return {k: self.render(v, variables) for k, v in value.items()}
        if isinstance(value, list):
            return [self.render(v, variables) for v in value]
        if not isinstance(value, str) or not any(s in value for s in ("{{", "{%")):
            return value
        rendered = self.env.from_string(value).render(**variables).strip()
        try:
            return ast.literal_eval(rendered)
        except (ValueError, SyntaxError):
            return rendered

    def run(self, sequence, variables=None) -> None:
        variables = dict(variables or {})
        for step in sequence:
            if not self.run_step(step, variables):
                return

    def run_step(self, step, variables) -> bool:
        if "variables" in step:
            for key, value in step["variables"].items():
                variables[key] = self.render(value, variables)
        elif "condition" in step:
            return bool(self.render(step["value_template"], variables))
        elif "choose" in step:
            self.choose(step["choose"], variables)
        else:
            self.call(step, variables)
        return True

    def choose(self, choices, variables) -> None:
        for choice in choices:
            if self.render(choice["conditions"], variables):
                self.run(choice["sequence"], variables)
                return

    def call(self, step, variables) -> None:
        action = step["action"]
        data = self.render(step.get("data", {}), variables)
        self.calls.append((action, data))
        if action.startswith("notify.") and self.notify_failures:
            self.notify_failures -= 1
            message = "Synthetic notification transport failure"
            raise RuntimeError(message)
        if action == "input_text.set_value":
            entity = self.render(step["target"]["entity_id"], variables)
            self.states.set(entity, data["value"])
        elif action == "input_datetime.set_datetime":
            entity = self.render(step["target"]["entity_id"], variables)
            self.states.set(entity, data["timestamp"])

    @property
    def notifications(self) -> list[dict[str, Any]]:
        return [data for action, data in self.calls if action.startswith("notify.")]


def actions(value) -> Iterator[str]:
    if isinstance(value, dict):
        if "action" in value:
            yield value["action"]
        for child in value.values():
            yield from actions(child)
    elif isinstance(value, list):
        for child in value:
            yield from actions(child)


PACKAGE = yaml.safe_load(
    (
        Path(__file__).resolve().parents[1] / "packages/printer_live_activities.yaml"
    ).read_text()
)
SEQUENCE = PACKAGE["script"]["printer_publish_live_activity"]["sequence"]


class PrinterLiveActivityTests(unittest.TestCase):
    """Exercise real print transitions through the YAML observer."""

    def setUp(self) -> None:
        self.states = States()
        self.runner = Runner(self.states)
        self.states.set(
            "sensor.printer_u1_raw", "printing", display_status={"progress": 0.57}
        )
        self.states.set("sensor.printer_u1_status", "printing")
        self.states.set("sensor.printer_u1_progress", "57")
        self.states.set("sensor.printer_u1_remaining", "349")
        self.states.set("sensor.printer_u1_file", "long-print.gcode")

    def publish(self, printer="u1") -> list[dict[str, Any]]:
        self.runner.run(SEQUENCE, {"printer": printer})
        return self.runner.notifications

    def test_running_job_uses_canonical_progress_and_safe_payload(self) -> None:
        message = self.publish()[0]
        self.assertEqual(message["title"], "Snapmaker U1")
        self.assertIn("5 ч 49 мин", message["message"])
        self.assertEqual(message["data"]["progress"], 57)
        self.assertEqual(message["data"]["critical_text"], "57%")
        self.assertTrue(message["data"]["silent"])
        self.assertTrue(message["data"]["live_update"])
        self.assertEqual(message["data"]["url"], "/3d-printers/overview")
        self.assertNotIn("long-print", str(message))

    def test_duplicate_progress_bucket_and_heartbeat(self) -> None:
        self.publish()
        self.states.set("sensor.printer_u1_progress", "59")
        self.publish()
        self.assertEqual(len(self.runner.notifications), 1)
        self.states.set("sensor.printer_u1_progress", "61")
        self.publish()
        self.assertEqual(len(self.runner.notifications), 2)
        self.runner.now += 899
        self.publish()
        self.assertEqual(len(self.runner.notifications), 2)
        self.runner.now += 1
        self.publish()
        self.assertEqual(len(self.runner.notifications), 3)

    def test_pause_resume_error_and_finish_are_immediate(self) -> None:
        self.publish()
        for state, label in [
            ("paused", "Пауза"),
            ("printing", "57%"),
            ("error", "Ошибка"),
        ]:
            self.states.set(
                "sensor.printer_u1_raw", state, display_status={"progress": 0.57}
            )
            self.assertEqual(self.publish()[-1]["data"]["critical_text"], label)
        self.states.set("sensor.printer_u1_raw", "complete")
        self.assertEqual(
            self.publish()[-1],
            {"message": "clear_notification", "data": {"tag": "home-snapmaker-u1"}},
        )
        count = len(self.runner.notifications)
        self.publish()
        self.assertEqual(len(self.runner.notifications), count)

    def test_idle_error_does_not_create_an_activity(self) -> None:
        for state in [
            "idle",
            "error",
            "shutdown",
            "complete",
            "cancelled",
            "unknown",
            "unavailable",
        ]:
            with self.subTest(state=state):
                self.states.set("sensor.printer_u1_raw", state)
                self.publish()
                self.assertFalse(self.runner.notifications)

    def test_raw_offline_overrides_stale_canonical_printing(self) -> None:
        self.publish()
        self.states.set("sensor.printer_u1_raw", "unavailable", age=5)
        message = self.publish()[-1]
        self.assertEqual(message["data"]["critical_text"], "Офлайн")
        self.assertNotIn("progress", message["data"])
        self.runner.now += 300
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")
        self.states.set(
            "sensor.printer_u1_raw", "printing", display_status={"progress": 0.57}
        )
        self.assertTrue(self.publish()[-1]["data"]["live_update"])

    def test_invalid_progress_is_not_reported_as_zero_or_complete(self) -> None:
        for value in ["unknown", "unavailable", "nan", "inf", "-1", "101"]:
            with self.subTest(value=value):
                self.setUp()
                self.states.set("sensor.printer_u1_progress", value)
                message = self.publish()[0]
                self.assertNotIn("progress", message["data"])
                self.assertEqual(message["data"]["critical_text"], "Печать")

    def test_restart_restores_dedup_and_new_filename_updates(self) -> None:
        self.publish()
        self.runner = Runner(self.states)
        self.publish()
        self.assertFalse(self.runner.notifications)
        self.states.set("sensor.printer_u1_file", "another-print.gcode")
        self.assertEqual(len(self.publish()), 1)

    def test_k1_uses_its_own_tag_and_printer_allowlist(self):
        self.publish("arbitrary")
        self.assertFalse(self.runner.notifications)
        self.states.set("sensor.k1se_85b6_print_status", "paused")
        self.states.set("binary_sensor.printer_k1_se_online", "on")
        self.states.set("sensor.k1se_85b6_print_progress", "25")
        self.states.set("sensor.printer_k1_se_progress", "25")
        self.states.set("sensor.printer_k1_se_file", "sample.gcode")
        message = self.publish("k1_se")[0]
        self.assertEqual(message["title"], "Creality K1 SE")
        self.assertEqual(message["data"]["tag"], "home-creality-k1-se")

    def test_fractional_source_timestamp_clears_at_exact_five_minutes(self) -> None:
        self.publish()
        self.runner.now = NOW + 0.75
        self.states.set("sensor.printer_u1_raw", "unavailable", age=-0.75)
        self.publish()
        self.runner.now += 300
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")

    def test_off_grid_send_refreshes_at_the_next_heartbeat_boundary(self) -> None:
        self.runner.now = NOW + 10
        self.publish()
        self.runner.now = NOW + 900
        self.publish()
        self.assertEqual(len(self.runner.notifications), 2)
        self.publish()
        self.assertEqual(len(self.runner.notifications), 2)

    def test_outage_transition_and_restart_keep_the_original_deadline(self) -> None:
        self.publish()
        self.runner.now = NOW + 0.75
        self.states.set("sensor.printer_u1_raw", "unavailable")
        self.publish()
        first = json.loads(self.states("input_text.printer_u1_live_activity_state"))[
            "offline_since"
        ]
        scheduled = float(
            self.states("input_datetime.printer_u1_live_activity_deadline")
        )
        self.assertEqual(scheduled, NOW + 301)
        self.runner.now = NOW + 240.75
        self.states.set("sensor.printer_u1_raw", "unknown")
        self.publish()
        self.assertEqual(
            json.loads(self.states("input_text.printer_u1_live_activity_state"))[
                "offline_since"
            ],
            first,
        )
        self.assertEqual(
            float(self.states("input_datetime.printer_u1_live_activity_deadline")),
            scheduled,
        )
        self.runner = Runner(self.states)
        self.runner.now = scheduled
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")

    def test_clear_retries_are_bounded_even_when_a_service_raises(self) -> None:
        self.publish()
        self.states.set("sensor.printer_u1_raw", "complete")
        self.runner.notify_failures = 1
        with self.assertRaises(RuntimeError):
            self.publish()
        pending = json.loads(self.states("input_text.printer_u1_live_activity_state"))
        self.assertTrue(pending["pending_clear"])
        self.assertEqual(pending["clear_attempts"], 1)
        self.publish()
        self.assertEqual(len(self.runner.notifications), 2)
        for attempt in [2, 3]:
            self.runner.now += 60
            self.publish()
            self.assertEqual(
                json.loads(self.states("input_text.printer_u1_live_activity_state"))[
                    "clear_attempts"
                ],
                attempt,
            )
        exhausted = json.loads(self.states("input_text.printer_u1_live_activity_state"))
        self.assertFalse(exhausted["pending_clear"])
        self.assertTrue(exhausted["clear_exhausted"])
        self.runner.now += 3600
        self.publish()
        clears = [
            m for m in self.runner.notifications if m["message"] == "clear_notification"
        ]
        self.assertEqual(len(clears), 3)

    def test_an_old_clear_deadline_cannot_clear_a_new_active_job(self) -> None:
        self.publish()
        self.states.set("sensor.printer_u1_raw", "complete")
        self.publish()
        self.states.set("sensor.printer_u1_raw", "printing")
        self.publish()
        self.runner.now += 60
        self.publish()
        clears = [
            m for m in self.runner.notifications if m["message"] == "clear_notification"
        ]
        self.assertEqual(len(clears), 1)
        self.assertTrue(
            json.loads(self.states("input_text.printer_u1_live_activity_state"))[
                "active"
            ]
        )

    def test_static_paused_state_is_not_republished_by_heartbeats(self) -> None:
        self.publish()
        self.states.set("sensor.printer_u1_raw", "paused")
        self.publish()
        before = len(self.runner.notifications)
        self.runner.now += 3600
        self.publish()
        self.assertEqual(len(self.runner.notifications), before)

    def test_deadline_trigger_is_persistent_and_reload_reconciles(self) -> None:
        triggers = PACKAGE["automation"][0]["triggers"]
        deadlines = []
        for trigger in triggers:
            if trigger["trigger"] == "time":
                value = trigger["at"]
                deadlines.extend(value if isinstance(value, list) else [value])
        self.assertIn("input_datetime.printer_u1_live_activity_deadline", deadlines)
        self.assertTrue(
            any(t.get("event_type") == "automation_reloaded" for t in triggers)
        )
        for helper in PACKAGE["input_datetime"].values():
            self.assertTrue(helper["has_date"])
            self.assertTrue(helper["has_time"])
            self.assertNotIn("initial", helper)

    def test_k1_cached_printing_uses_the_live_connectivity_sensor(self) -> None:
        self.states.set("sensor.k1se_85b6_print_status", "printing")
        self.states.set("binary_sensor.printer_k1_se_online", "on")
        self.states.set("sensor.k1se_85b6_print_progress", "40")
        self.states.set("sensor.printer_k1_se_progress", "40")
        self.publish("k1_se")
        self.states.set("binary_sensor.printer_k1_se_online", "off")
        message = self.publish("k1_se")[-1]
        self.assertEqual(message["data"]["critical_text"], "Офлайн")
        self.assertNotIn("progress", message["data"])

    def test_missing_upstream_progress_does_not_publish_the_template_zero(self) -> None:
        self.states.set("sensor.printer_u1_progress", "0")
        self.states.set(
            "sensor.printer_u1_raw", "printing", display_status={}, virtual_sdcard={}
        )
        self.assertNotIn("progress", self.publish()[0]["data"])
        self.states.set("sensor.k1se_85b6_print_status", "printing")
        self.states.set("binary_sensor.printer_k1_se_online", "on")
        self.states.set("sensor.printer_k1_se_progress", "0")
        self.states.set("sensor.k1se_85b6_print_progress", "unknown")
        before = len(self.runner.notifications)
        message = self.publish("k1_se")[-1]
        self.assertEqual(len(self.runner.notifications), before + 1)
        self.assertEqual(message["data"]["tag"], "home-creality-k1-se")
        self.assertNotIn("progress", message["data"])

    def test_recovery_resets_outage_clock_after_failed_offline_notify(self) -> None:
        self.publish()
        self.runner.now = NOW + 10
        self.states.set("sensor.printer_u1_raw", "unavailable")
        self.runner.notify_failures = 1
        with self.assertRaises(RuntimeError):
            self.publish()
        self.runner.now = NOW + 70
        self.states.set(
            "sensor.printer_u1_raw", "printing", display_status={"progress": 0.57}
        )
        before = len(self.runner.notifications)
        self.publish()
        self.assertEqual(len(self.runner.notifications), before)
        self.assertNotIn(
            "offline_since",
            json.loads(self.states("input_text.printer_u1_live_activity_state")),
        )
        self.runner.now = NOW + 250
        self.states.set("sensor.printer_u1_raw", "unavailable")
        self.assertEqual(self.publish()[-1]["data"]["critical_text"], "Офлайн")
        self.runner.now = NOW + 310
        self.assertNotEqual(self.publish()[-1]["message"], "clear_notification")
        self.runner.now = NOW + 550
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")

    def test_u1_validates_the_same_fallback_as_the_canonical_producer(self) -> None:
        canonical = yaml.safe_load(
            (
                Path(__file__).resolve().parents[1] / "packages/3d_printers.yaml"
            ).read_text()
        )
        producer = next(
            sensor["state"]
            for block in canonical["template"]
            for sensor in block.get("sensor", [])
            if sensor.get("unique_id") == "printer_u1_progress"
        )
        self.states.set(
            "sensor.printer_u1_raw",
            "printing",
            display_status={"progress": None},
            virtual_sdcard={"progress": 0.57},
        )
        value = self.runner.render(producer, {})
        self.assertEqual(value, 0)
        self.states.set("sensor.printer_u1_progress", value)
        self.assertNotIn("progress", self.publish()[0]["data"])
        self.states.set(
            "sensor.printer_u1_raw",
            "printing",
            display_status={},
            virtual_sdcard={"progress": 0.57},
        )
        value = self.runner.render(producer, {})
        self.states.set("sensor.printer_u1_progress", value)
        self.assertEqual(self.publish()[-1]["data"]["progress"], 57)

    def test_k1_job_identity_uses_file_not_the_current_object(self) -> None:
        self.states.set("sensor.k1se_85b6_print_status", "printing", file="job.gcode")
        self.states.set("binary_sensor.printer_k1_se_online", "on")
        self.states.set("sensor.k1se_85b6_print_progress", "25")
        self.states.set("sensor.printer_k1_se_progress", "25")
        self.states.set("sensor.printer_k1_se_file", "object_1")
        self.publish("k1_se")
        self.states.set("sensor.printer_k1_se_file", "object_2")
        self.publish("k1_se")
        self.assertEqual(len(self.runner.notifications), 1)
        self.states.set("sensor.k1se_85b6_print_status", "printing", file="next.gcode")
        self.publish("k1_se")
        self.assertEqual(len(self.runner.notifications), 2)
        self.assertTrue(
            any(
                trigger.get("entity_id") == "sensor.k1se_85b6_print_status"
                and trigger.get("attribute") == "file"
                for trigger in PACKAGE["automation"][0]["triggers"]
            )
        )

    def test_expired_outage_cannot_retain_an_old_error_after_downtime(self) -> None:
        self.publish()
        self.states.set("sensor.printer_u1_raw", "unavailable")
        self.publish()
        self.runner = Runner(self.states)
        self.runner.now = NOW + 600
        self.states.set("sensor.printer_u1_raw", "error")
        self.assertEqual(self.publish()[-1]["message"], "clear_notification")
        self.states.set("sensor.printer_u1_raw", "paused")
        self.assertEqual(self.publish()[-1]["data"]["critical_text"], "Пауза")

    def test_only_notify_and_helper_actions_no_control(self) -> None:
        self.assertEqual(
            set(actions(PACKAGE)),
            {
                "notify.mobile_app_echowhiskey536",
                "input_text.set_value",
                "input_datetime.set_datetime",
                "script.printer_publish_live_activity",
            },
        )
        for action in PACKAGE["automation"][0]["actions"]:
            if action.get("action") == "script.printer_publish_live_activity":
                self.assertTrue(action["continue_on_error"])
        for helper in PACKAGE["input_text"].values():
            self.assertNotIn("initial", helper)
        self.states.set("sensor.printer_u1_file", "Ж" * 300)
        self.publish()
        saved = self.states("input_text.printer_u1_live_activity_state")
        self.assertLessEqual(len(saved), 255)
        self.assertTrue(json.loads(saved)["active"])


if __name__ == "__main__":
    unittest.main()
