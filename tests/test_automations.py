import argparse
import json
import sys
import textwrap
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from requests.adapters import Retry

from abxr import automations as automations_module
from abxr import cli
from abxr import automation_tasks as tasks_module
from abxr import automation_triggers as triggers_module
from abxr.automation_tasks import (
    TASKS,
    AddReleaseChannel,
    AddTags,
    ClearAppData,
    LaunchApp,
    MoveToGroup,
    Reboot,
    RemoveReleaseChannel,
    RemoveTags,
    Shutdown,
    TaskContext,
    Webhook,
)
from abxr.automation_triggers import (
    TRIGGERS,
    AllOf,
    Always,
    BatteryBelow,
    Charging,
    ComesOnline,
    EnrolledWithin,
    ForegroundApp,
    HasTag,
    HeadsetWorn,
    NotInApp,
    StorageBelow,
    Trigger,
)
from abxr.automations import (
    DEVICE_ACTION_LIMIT,
    DEVICE_ACTION_WINDOW_SEC,
    Automation,
    AutomationEngine,
    CommandHandler,
    ConfigError,
    check_can_loop,
    check_groups_exist,
    load_config,
    missing_groups,
    names_groups,
    reference_text,
)
from abxr.devices import DevicesService
from tests.conftest import make_response


TRAINER = "com.acme.trainer"
COMPANION = "com.acme.companion"


def write_config(tmp_path, text):
    path = tmp_path / "automations.yml"
    path.write_text(textwrap.dedent(text))
    return str(path)


def one_automation(tmp_path, body):
    """A file with one automation, given as the YAML flow mapping body, e.g. "name: A, then: {reboot: true}"."""
    return write_config(tmp_path, f"automations: [{{{body}}}]")


def device(device_id, running=None, online=True, group=None, battery=None, **fields):
    return {
        "id": device_id,
        "name": f"Headset {device_id}",
        "serialNumber": f"SN-{device_id}",
        "isOnline": online,
        "runningApp": {"packageName": running, "name": None} if running else None,
        "batteryPercentage": battery,
        "group": group,
        **fields,
    }


def group(group_id, parent=None):
    return {"id": group_id, "name": group_id, **({"parent": parent} if parent else {})}


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def engine_for(mocker, *automations, dry_run=False, clock=None):
    service = mocker.MagicMock()
    logs = []
    engine = AutomationEngine(list(automations), service, dry_run=dry_run, log=logs.append,
                              clock=clock or FakeClock())
    return engine, service, logs


def org_automation(task=None, **overrides):
    """An automation on the whole organization; `task` is a shortcut for a single-task `tasks`."""
    fields = dict(name="Companion", trigger=ForegroundApp(TRAINER), tasks=(task or LaunchApp(COMPANION),),
                  organization=True)
    fields.update(overrides)
    return Automation(**fields)


class TestLoadConfig:
    def test_reads_a_full_file(self, tmp_path):
        path = write_config(tmp_path, """
            interval: 30
            automations:
              - name: Companion for Trainer
                when:
                  foreground_app: com.acme.trainer
                then:
                  launch_app: com.acme.companion
                  quit_current_app: true
                targets:
                  groups: [g1, g2]
                  devices: [d1]
              - name: Reboot when low
                when: {battery_below: 15}
                then: {reboot: true}
                targets: {organization: true}
        """)

        config = load_config(path)

        assert config.interval == 30
        assert (config.action_limit, config.action_window_sec) == (DEVICE_ACTION_LIMIT, DEVICE_ACTION_WINDOW_SEC)
        assert config.automations == [
            Automation(name="Companion for Trainer", trigger=ForegroundApp("com.acme.trainer"),
                       tasks=(LaunchApp("com.acme.companion", quit_current_app=True),),
                       group_ids=frozenset({"g1", "g2"}), device_ids=frozenset({"d1"})),
            Automation(name="Reboot when low", trigger=BatteryBelow(15), tasks=(Reboot(),), organization=True),
        ]

    def test_interval_defaults_to_15_seconds(self, tmp_path):
        path = one_automation(tmp_path, "name: A, when: {foreground_app: x}, then: {launch_app: y}, "
                                        "targets: {organization: true}")

        assert load_config(path).interval == 15

    def test_an_automation_without_when_always_holds(self, tmp_path):
        path = one_automation(tmp_path, "name: Nightly, then: {reboot: true}, targets: {groups: [g1]}")

        assert load_config(path).automations[0].trigger == Always()

    def test_retry_after(self, tmp_path):
        path = one_automation(tmp_path, "name: A, when: {foreground_app: x}, then: {launch_app: y}, "
                                        "retry_after: 60, targets: {organization: true}")

        assert load_config(path).automations[0].retry_after == 60

    def test_disabled_automations_are_left_out(self, tmp_path):
        path = write_config(tmp_path, """
            automations:
              - {name: Running, when: {foreground_app: x}, then: {launch_app: y}, targets: {organization: true}}
              - {name: Paused, enabled: false, then: {launch_app: z}, targets: {organization: true}}
        """)

        assert [a.name for a in load_config(path).automations] == ["Running"]

    @pytest.mark.parametrize("body, message", [
        ("automations: []", "automations: expected a non-empty list"),
        ("interval: 2\nautomations: [{name: A, then: {reboot: true}, targets: {organization: true}}]",
         "interval: expected a whole number, at least 5"),
        ("just text", "expected a mapping"),
        ("automations: [{name: A, when: {foreground_ap: x}, then: {launch_app: y}, targets: {organization: true}}]",
         "automation 'A': when: expected at least one trigger out of battery_below, charging, comes_online, "
         "enrolled_within_minutes, foreground_app, has_tag, headset_worn, not_in_app, storage_below_gb; "
         "found foreground_ap"),
        ("automations: [{name: A, then: {launch_app: y, reboot: true}, targets: {organization: true}}]",
         "automation 'A': then: found launch_app and reboot; give one task per entry, as a list to do several"),
        ("automations: [{name: A, when: {foreground_app: x, quick: true}, then: {reboot: true}, "
         "targets: {organization: true}}]",
         "automation 'A': when: unknown key(s) quick"),
        ("automations: [{name: A, when: , then: {reboot: true}, targets: {organization: true}}]",
         "automation 'A': when: is empty; to act on every targeted device, leave when: out"),
        ("automations: [{name: A, when: {battery_below: 120}, then: {reboot: true}, targets: {organization: true}}]",
         "automation 'A': when: battery_below: expected a whole number from 1 to 100"),
        ("automations: [{name: A, then: {launch_app: y, quit: true}, targets: {organization: true}}]",
         "automation 'A': then: unknown key(s) quit; launch_app accepts quit_current_app"),
        ("automations: [{name: A, then: {launch_app: y, quit_current_app: 'no'}, targets: {organization: true}}]",
         "automation 'A': then: quit_current_app: expected true or false"),
        ("automations: [{name: A, then: {reboot: false}, targets: {organization: true}}]",
         "automation 'A': then: reboot: expected true"),
        ("automations: [{name: A, then: {}, targets: {organization: true}}]",
         "automation 'A': then: expected one task out of add_release_channel, add_tags, clear_app_data, launch_app, "
         "move_to_group, reboot, remove_release_channel, remove_tags, shutdown, webhook; found nothing"),
        ("automations: [{name: A, then: {reboot: true}}]", "automation 'A': missing targets"),
        ("automations: [{name: A, then: {reboot: true}, targets: {}}]",
         "automation 'A': targets: give organization: true, groups or devices"),
        ("automations: [{name: A, then: {reboot: true}, targets: {organization: true, groups: [g1]}}]",
         "organization: true already covers every device"),
        ("automations: [{name: A, then: {reboot: true}, targets: {devices: []}}]",
         "targets: devices: expected a non-empty list of IDs"),
        ("automations: [{name: A, then: {reboot: true}, targets: {organization: 'yes'}}]",
         "targets: organization: expected true or false"),
        ("automations: [{name: A, then: {reboot: true}, targets: {organization: true}},"
         " {name: A, then: {reboot: true}, targets: {organization: true}}]",
         "automation 'A': another automation has the same name"),
        ("automations: [{name: A, enabled: false, then: {reboot: true}, targets: {organization: true}}]",
         "every automation is disabled"),
        ("automations: [{name: A, enabled: false, when: {foreground_app: ''}, then: {reboot: true}, "
         "targets: {organization: true}}, {name: B, then: {reboot: true}, targets: {organization: true}}]",
         "automation 'A': when: foreground_app: expected a non-empty string"),
        ("automations: [{name: A, when: {foreground_app: x}, then: {reboot: true}, retry_after: 5, "
         "targets: {organization: true}}]",
         "automation 'A': retry_after: expected a whole number, at least 15"),
        ("automations: [{name: A, then: {reboot: true}, retry_after: 60, targets: {organization: true}}]",
         "automation 'A': retry_after needs a when: to know whether the task took effect"),
        ("automations: [{name: On, then: {reboot: true}, targets: {organization: true}}]",
         "automation 1: name: expected text, got true (YAML reads unquoted yes, no, on and off as true or false"),
    ])
    def test_rejects_invalid_files(self, tmp_path, body, message):
        path = write_config(tmp_path, body)

        with pytest.raises(ValueError, match=message.replace("(", r"\(").replace(")", r"\)")):
            load_config(path)

    def test_missing_file(self, tmp_path):
        with pytest.raises(ValueError, match="No such file"):
            load_config(str(tmp_path / "nope.yml"))

    def test_a_newly_registered_trigger_is_usable_from_the_file(self, tmp_path, monkeypatch):
        @dataclass(frozen=True)
        class HeadsetOff(Trigger):
            @classmethod
            def from_config(cls, value, options, where):
                return cls()

            def occurrence(self, device):
                return "off" if device.get("isInteractive") is False else None

        HeadsetOff.key = "headset_off"
        monkeypatch.setitem(TRIGGERS, "headset_off", HeadsetOff)
        path = one_automation(tmp_path, "name: A, when: {headset_off: true}, then: {reboot: true}, "
                                        "targets: {organization: true}")

        assert load_config(path).automations[0].trigger == HeadsetOff()


class TestTargets:
    def test_organization_applies_to_every_device(self):
        assert org_automation().applies_to(device("d1"))

    def test_device_ids(self):
        automation = org_automation(organization=False, device_ids=frozenset({"d1"}))

        assert automation.applies_to(device("d1"))
        assert not automation.applies_to(device("d2"))

    def test_groups_include_their_subgroups(self):
        automation = org_automation(organization=False, group_ids=frozenset({"parent"}))

        assert automation.applies_to(device("d1", group=group("parent")))
        assert automation.applies_to(device("d2", group=group("child", parent=group("parent"))))
        assert automation.applies_to(device("d3", group=group("grandchild", parent=group("child", parent=group("parent")))))
        assert not automation.applies_to(device("d4", group=group("other")))
        assert not automation.applies_to(device("d5", group=None))

    def test_check_groups_exist(self):
        automation = org_automation(organization=False, group_ids=frozenset({"g1", "missing"}))

        with pytest.raises(ValueError, match="group\\(s\\) not found in this organization: missing"):
            check_groups_exist([automation], [{"id": "g1"}])

    def test_describe(self):
        assert org_automation(organization=False, group_ids=frozenset({"g1"}), device_ids=frozenset({"d1", "d2"})) \
            .describe() == "when com.acme.trainer is open, launch com.acme.companion on 1 group and 2 devices"
        assert org_automation(trigger=Always(), task=Reboot()).describe() == \
            "reboot on every device in the organization, every run"
        assert org_automation(retry_after=60).describe() == \
            "when com.acme.trainer is open, launch com.acme.companion on every device in the organization, " \
            "trying again every 60 seconds while it still holds"


class TestTriggers:
    def test_registered_triggers_and_tasks(self):
        assert set(TRIGGERS) == {"foreground_app", "not_in_app", "battery_below", "charging", "storage_below_gb",
                                 "has_tag", "comes_online", "headset_worn", "enrolled_within_minutes"}
        assert set(TASKS) == {"launch_app", "clear_app_data", "reboot", "shutdown", "add_tags", "remove_tags",
                              "add_release_channel", "remove_release_channel", "webhook", "move_to_group"}

    def test_battery_below(self):
        trigger = BatteryBelow(20)

        assert trigger.occurrence(device("d1", battery=19)) == "low"
        assert trigger.occurrence(device("d1", battery=20)) is None
        assert trigger.occurrence(device("d1", battery=None)) is None


class TestFiring:
    def test_fires_for_a_device_already_in_the_app_at_the_first_check(self, mocker):
        engine, service, logs = engine_for(mocker, org_automation(task=LaunchApp(COMPANION, quit_current_app=True)))

        assert engine.check([device("d1", running=TRAINER), device("d2", running="com.other")]) == 1

        service.launch_package.assert_called_once_with("d1", COMPANION, True)
        assert logs == ["[Companion] Headset d1 (SN-d1) opened com.acme.trainer; "
                        "launch com.acme.companion, closing the current app: done"]

    def test_fires_once_per_stay_in_the_app(self, mocker):
        engine, service, _ = engine_for(mocker, org_automation())

        engine.check([device("d1", running="com.home")])
        engine.check([device("d1", running=TRAINER)])
        engine.check([device("d1", running=TRAINER)])
        assert service.launch_package.call_count == 1

        engine.check([device("d1", running=COMPANION)])
        engine.check([device("d1", running=TRAINER)])
        assert service.launch_package.call_count == 2

    def test_battery_trigger_fires_once_per_dip(self, mocker):
        engine, service, logs = engine_for(mocker, org_automation(trigger=BatteryBelow(20), task=Reboot()))

        for level in (50, 15, 10, 30, 12):
            engine.check([device("d1", battery=level)])

        assert service.reboot_device.call_count == 2
        assert logs[0] == "[Companion] Headset d1 (SN-d1) battery at 15%; reboot: done"

    def test_offline_devices_are_skipped_and_keep_their_state(self, mocker):
        engine, service, _ = engine_for(mocker, org_automation())

        engine.check([device("d1", running=TRAINER, online=False)])
        service.launch_package.assert_not_called()

        engine.check([device("d1", running=TRAINER)])
        engine.check([device("d1", running=TRAINER, online=False)])
        engine.check([device("d1", running=TRAINER)])
        assert service.launch_package.call_count == 1

    def test_untargeted_devices_are_ignored(self, mocker):
        engine, service, _ = engine_for(mocker, org_automation(organization=False, device_ids=frozenset({"d1"})))

        engine.check([device("d1"), device("d2", running=TRAINER)])

        service.launch_package.assert_not_called()

    def test_each_automation_fires_on_its_own(self, mocker):
        other = org_automation(name="Logger", task=LaunchApp("com.acme.logger"))
        engine, service, _ = engine_for(mocker, org_automation(), other)

        assert engine.check([device("d1", running=TRAINER)]) == 2

        assert [c.args[1] for c in service.launch_package.call_args_list] == [COMPANION, "com.acme.logger"]

    def test_without_when_acts_on_every_targeted_online_device(self, mocker):
        automation = org_automation(organization=False, group_ids=frozenset({"g1"}), trigger=Always(), task=Reboot())
        engine, service, logs = engine_for(mocker, automation)

        assert engine.check([device("d1", group=group("g1")), device("d2", group=group("g1"), online=False),
                             device("d3", group=group("g2"))]) == 1

        service.reboot_device.assert_called_once_with("d1")
        assert logs == ["[Companion] Headset d1 (SN-d1); reboot: done"]

    def test_dry_run_logs_without_acting(self, mocker):
        engine, service, logs = engine_for(mocker, org_automation(), dry_run=True)

        assert engine.check([device("d1", running=TRAINER)]) == 0

        service.launch_package.assert_not_called()
        assert logs == ["[Companion] Headset d1 (SN-d1) opened com.acme.trainer; "
                        "launch com.acme.companion: skipped (dry run)"]

    def test_a_refused_task_is_logged_and_not_retried_in_the_same_occurrence(self, mocker):
        engine, service, logs = engine_for(mocker, org_automation())
        refused = make_response({"message": "Cannot remote launch while in ArborXR Kiosk Mode."}, status_code=422)
        service.launch_package.side_effect = requests.HTTPError(response=refused)

        assert engine.check([device("d1", running=TRAINER)]) == 0
        engine.check([device("d1", running=TRAINER)])

        assert service.launch_package.call_count == 1
        assert logs == ["[Companion] Headset d1 (SN-d1) opened com.acme.trainer; launch com.acme.companion: "
                        "refused: 422 Cannot remote launch while in ArborXR Kiosk Mode."]

    def test_a_connection_failure_is_logged(self, mocker):
        engine, service, logs = engine_for(mocker, org_automation())
        service.launch_package.side_effect = requests.ConnectionError("connection reset")

        assert engine.check([device("d1", running=TRAINER)]) == 0

        assert logs[-1].endswith("launch com.acme.companion: failed: connection reset")

    def test_warns_once_about_device_ids_not_in_the_organization(self, mocker):
        automation = org_automation(organization=False, device_ids=frozenset({"d1", "ghost"}))
        engine, _, logs = engine_for(mocker, automation)

        engine.check([device("d1")])
        engine.check([device("d1")])

        assert logs == ["[Companion] Warning: not among the organization's active devices, so never matched: ghost"]


class TestRetryAfter:
    STILL_THERE = [device("d1", running=TRAINER)]

    def test_tries_again_while_the_trigger_still_holds(self, mocker):
        clock = FakeClock()
        engine, service, logs = engine_for(mocker, org_automation(retry_after=60), clock=clock)

        engine.check(self.STILL_THERE)
        clock.now += 30
        engine.check(self.STILL_THERE)
        assert service.launch_package.call_count == 1

        clock.now += 30
        engine.check(self.STILL_THERE)
        assert service.launch_package.call_count == 2
        assert logs[-1] == ("[Companion] Headset d1 (SN-d1) opened com.acme.trainer; "
                            "launch com.acme.companion (attempt 2): done")

    def test_leaving_the_trigger_starts_a_new_occurrence(self, mocker):
        clock = FakeClock()
        engine, service, logs = engine_for(mocker, org_automation(retry_after=60), clock=clock)

        engine.check(self.STILL_THERE)
        clock.now += 60
        engine.check([device("d1", running=COMPANION)])
        clock.now += 60
        engine.check(self.STILL_THERE)

        assert service.launch_package.call_count == 2
        assert "attempt" not in logs[-1]

    def test_without_retry_after_it_does_not_try_again(self, mocker):
        clock = FakeClock()
        engine, service, _ = engine_for(mocker, org_automation(), clock=clock)

        engine.check(self.STILL_THERE)
        clock.now += 600
        engine.check(self.STILL_THERE)

        assert service.launch_package.call_count == 1

    def test_a_refused_task_is_not_retried(self, mocker):
        clock = FakeClock()
        engine, service, _ = engine_for(mocker, org_automation(retry_after=60), clock=clock)
        refused = make_response({"message": "Cannot remote launch while in ArborXR Kiosk Mode."}, status_code=422)
        service.launch_package.side_effect = requests.HTTPError(response=refused)

        engine.check(self.STILL_THERE)
        clock.now += 600
        engine.check(self.STILL_THERE)

        assert service.launch_package.call_count == 1

    def test_a_failed_task_is_retried(self, mocker):
        clock = FakeClock()
        engine, service, logs = engine_for(mocker, org_automation(retry_after=60), clock=clock)
        server_error = make_response({"message": "Server Error"}, status_code=503)
        service.launch_package.side_effect = [
            requests.ConnectionError("connection reset"),
            requests.HTTPError(response=server_error),
            None,
        ]

        for _ in range(3):
            engine.check(self.STILL_THERE)
            clock.now += 60

        assert service.launch_package.call_count == 3
        assert logs[1].endswith("launch com.acme.companion (attempt 2): failed: 503 Server Error")
        assert logs[2].endswith("launch com.acme.companion (attempt 3): done")

    def test_retries_stay_within_the_per_device_limit(self, mocker):
        clock = FakeClock()
        engine, service, _ = engine_for(mocker, org_automation(retry_after=60), clock=clock)

        for _ in range(20):                        # a device stuck in the trigger for 20 minutes
            engine.check(self.STILL_THERE)
            clock.now += 60

        # 5 in the first 10 minutes, then 5 more as those age out of the window: limited, but never abandoned
        assert service.launch_package.call_count == 2 * DEVICE_ACTION_LIMIT

    def test_a_headset_that_reboots_back_into_the_trigger_is_tried_again(self, mocker):
        """The launch was accepted while the headset was going down; it comes back still in the trigger app."""
        clock = FakeClock()
        engine, service, logs = engine_for(mocker, org_automation(retry_after=60), clock=clock)

        engine.check(self.STILL_THERE)
        clock.now += 30
        engine.check([device("d1", running=TRAINER, online=False)])
        clock.now += 40
        engine.check(self.STILL_THERE)

        assert service.launch_package.call_count == 2
        assert logs[-1].endswith("launch com.acme.companion (attempt 2): done")

    def test_without_retry_after_a_reboot_back_into_the_trigger_does_not_fire_again(self, mocker):
        clock = FakeClock()
        engine, service, _ = engine_for(mocker, org_automation(), clock=clock)

        engine.check(self.STILL_THERE)
        clock.now += 30
        engine.check([device("d1", running=TRAINER, online=False)])
        clock.now += 40
        engine.check(self.STILL_THERE)

        assert service.launch_package.call_count == 1

    def test_a_reboot_into_another_app_ends_the_occurrence(self, mocker):
        clock = FakeClock()
        engine, service, logs = engine_for(mocker, org_automation(retry_after=60), clock=clock)

        engine.check(self.STILL_THERE)
        engine.check([device("d1", running=TRAINER, online=False)])
        engine.check([device("d1", running=COMPANION)])
        clock.now += 5
        engine.check(self.STILL_THERE)

        assert service.launch_package.call_count == 2
        assert "attempt" not in logs[-1]

    def test_dry_run_shows_the_retries(self, mocker):
        clock = FakeClock()
        engine, _, logs = engine_for(mocker, org_automation(retry_after=60), dry_run=True, clock=clock)

        engine.check(self.STILL_THERE)
        clock.now += 60
        engine.check(self.STILL_THERE)

        assert logs[-1] == ("[Companion] Headset d1 (SN-d1) opened com.acme.trainer; "
                            "launch com.acme.companion (attempt 2): skipped (dry run)")


class TestRateLimit:
    def _bounce(self, engine, times):
        for _ in range(times):
            engine.check([device("d1", running=TRAINER)])
            engine.check([device("d1", running=COMPANION)])

    def test_stops_acting_on_a_device_after_the_limit(self, mocker):
        engine, service, logs = engine_for(mocker, org_automation())

        self._bounce(engine, DEVICE_ACTION_LIMIT + 1)

        assert service.launch_package.call_count == DEVICE_ACTION_LIMIT
        assert logs[-1] == ("[Companion] Headset d1 (SN-d1) opened com.acme.trainer; launch com.acme.companion: "
                            "skipped, automations already acted on this device 5 times in the last 10 minutes")

    def test_acts_again_once_the_window_has_passed(self, mocker):
        clock = FakeClock()
        engine, service, _ = engine_for(mocker, org_automation(), clock=clock)

        self._bounce(engine, DEVICE_ACTION_LIMIT + 1)
        clock.now += DEVICE_ACTION_WINDOW_SEC
        self._bounce(engine, 1)

        assert service.launch_package.call_count == DEVICE_ACTION_LIMIT + 1

    def test_counts_tasks_from_every_automation(self, mocker):
        """Two automations that launch each other's trigger app are stopped by the shared per-device limit."""
        ping = org_automation(name="Ping", trigger=ForegroundApp("com.a"), task=LaunchApp("com.b"))
        pong = org_automation(name="Pong", trigger=ForegroundApp("com.b"), task=LaunchApp("com.a"))
        engine, service, _ = engine_for(mocker, ping, pong)

        for _ in range(10):
            engine.check([device("d1", running="com.a")])
            engine.check([device("d1", running="com.b")])

        assert service.launch_package.call_count == DEVICE_ACTION_LIMIT


class TestRun:
    def test_once_checks_a_single_time(self, mocker):
        engine, service, _ = engine_for(mocker, org_automation())
        service.get_all_devices.return_value = [device("d1", running=TRAINER)]
        sleep = mocker.MagicMock()

        engine.run(15, once=True, sleep=sleep)

        service.get_all_devices.assert_called_once_with(per_page=100)
        service.launch_package.assert_called_once()
        sleep.assert_not_called()

    def test_automations_without_when_run_with_once(self, mocker):
        engine, service, _ = engine_for(mocker, org_automation(trigger=Always(), task=Reboot()))
        service.get_all_devices.return_value = [device("d1"), device("d2")]

        engine.run(15, once=True, sleep=mocker.MagicMock())

        assert service.reboot_device.call_count == 2

    def test_automations_without_when_are_refused_in_a_long_running_run(self, mocker):
        engine, service, _ = engine_for(mocker, org_automation(name="Nightly", trigger=Always(), task=Reboot()))

        with pytest.raises(ValueError, match="automation 'Nightly' has no when:, so a long-running run would act "
                                             "on each device only once"):
            engine.run(15, sleep=mocker.MagicMock())

        service.get_all_devices.assert_not_called()

    def test_check_can_loop_allows_automations_with_triggers(self):
        check_can_loop([org_automation()])

    def test_keeps_going_when_listing_devices_fails(self, mocker):
        engine, service, logs = engine_for(mocker, org_automation())
        service.get_all_devices.side_effect = [
            requests.HTTPError(response=make_response({"message": "Server Error"}, status_code=500)),
            [device("d1", running=TRAINER)],
            KeyboardInterrupt,
        ]

        with pytest.raises(KeyboardInterrupt):
            engine.run(15, sleep=mocker.MagicMock())

        assert logs[0] == "Could not list devices, trying again at the next check: 500 Server Error"
        service.launch_package.assert_called_once()

    def test_a_rejected_token_stops_the_run(self, mocker):
        engine, service, _ = engine_for(mocker, org_automation())
        service.get_all_devices.side_effect = requests.HTTPError(response=make_response(status_code=401))

        with pytest.raises(requests.HTTPError):
            engine.run(15, sleep=mocker.MagicMock())

    def test_sleeps_for_what_is_left_of_the_interval(self, mocker):
        clock = FakeClock()
        engine, service, _ = engine_for(mocker, org_automation(), clock=clock)

        def slow_list(per_page):
            clock.now += 4
            return []

        service.get_all_devices.side_effect = slow_list
        sleep = mocker.MagicMock(side_effect=[None, KeyboardInterrupt])

        with pytest.raises(KeyboardInterrupt):
            engine.run(15, sleep=sleep)

        sleep.assert_called_with(11)


# --- The `automations run` command ---------------------------------------------------------------------------------

LAUNCH_ON_DEVICE = "name: A, when: {foreground_app: x}, then: {launch_app: y}, targets: {devices: [d1]}"
LAUNCH_ON_GROUP = "name: A, when: {foreground_app: x}, then: {launch_app: y}, targets: {groups: [g1]}"
REBOOT_EVERY_RUN = "name: Nightly, then: {reboot: true}, targets: {devices: [d1]}"


def run_args(config, **overrides):
    args = dict(automations_command="run", config=config, interval=None, once=False, dry_run=False,
                silent=True, url="https://api.xrdm.app", token="tok")
    args.update(overrides)
    return argparse.Namespace(**args)


@pytest.fixture
def no_api(mocker):
    """Replace the API services and the engine's loop, so the command runs without a network."""
    groups = mocker.patch.object(automations_module, "GroupsService")
    groups.return_value.get_all_groups.return_value = [{"id": "g1"}]
    devices = mocker.patch.object(automations_module, "DevicesService")
    run = mocker.patch.object(AutomationEngine, "run", autospec=True)
    return SimpleNamespace(groups=groups, devices=devices, run=run)


class TestRunCommand:
    def test_runs_the_file_at_its_interval(self, tmp_path, no_api):
        path = write_config(tmp_path, f"interval: 30\nautomations: [{{{LAUNCH_ON_DEVICE}}}]")

        CommandHandler(run_args(path)).run()

        engine, interval = no_api.run.call_args.args
        assert interval == 30
        assert no_api.run.call_args.kwargs == {"once": False}
        assert engine.dry_run is False

    def test_interval_flag_overrides_the_file(self, tmp_path, no_api):
        path = write_config(tmp_path, f"interval: 30\nautomations: [{{{LAUNCH_ON_DEVICE}}}]")

        CommandHandler(run_args(path, interval=20)).run()

        assert no_api.run.call_args.args[1] == 20

    def test_interval_flag_is_validated(self, tmp_path, no_api):
        path = one_automation(tmp_path, LAUNCH_ON_DEVICE)

        with pytest.raises(ValueError, match="--interval: expected a whole number, at least 5"):
            CommandHandler(run_args(path, interval=2)).run()

        no_api.run.assert_not_called()

    def test_without_when_is_refused_before_any_api_call(self, tmp_path, no_api):
        path = one_automation(tmp_path, REBOOT_EVERY_RUN)

        with pytest.raises(ValueError, match="automation 'Nightly' has no when:"):
            CommandHandler(run_args(path)).run()

        no_api.groups.assert_not_called()
        no_api.devices.assert_not_called()
        no_api.run.assert_not_called()

    def test_without_when_runs_with_once(self, tmp_path, no_api):
        path = one_automation(tmp_path, REBOOT_EVERY_RUN)

        CommandHandler(run_args(path, once=True)).run()

        assert no_api.run.call_args.kwargs == {"once": True}

    def test_groups_are_checked_only_when_an_automation_targets_them(self, tmp_path, no_api):
        CommandHandler(run_args(one_automation(tmp_path, LAUNCH_ON_DEVICE))).run()
        no_api.groups.assert_not_called()

        CommandHandler(run_args(one_automation(tmp_path, LAUNCH_ON_GROUP))).run()
        no_api.groups.return_value.get_all_groups.assert_called_once_with()

    def test_an_unknown_group_stops_the_run(self, tmp_path, no_api):
        no_api.groups.return_value.get_all_groups.return_value = [{"id": "other"}]
        path = one_automation(tmp_path, LAUNCH_ON_GROUP)

        with pytest.raises(ValueError, match=r"group\(s\) not found in this organization: g1"):
            CommandHandler(run_args(path)).run()

        no_api.run.assert_not_called()

    def test_ctrl_c_stops_cleanly(self, tmp_path, no_api, capsys):
        no_api.run.side_effect = KeyboardInterrupt
        path = one_automation(tmp_path, LAUNCH_ON_DEVICE)

        CommandHandler(run_args(path)).run()

        assert capsys.readouterr().out.rstrip().endswith("Stopped.")

    def test_prints_a_summary_unless_silent(self, tmp_path, no_api, capsys):
        path = one_automation(tmp_path, LAUNCH_ON_DEVICE)

        CommandHandler(run_args(path, silent=True)).run()
        assert capsys.readouterr().out == ""

        CommandHandler(run_args(path, silent=False, dry_run=True)).run()
        out = capsys.readouterr().out
        assert ("Running 1 automation, checking every 15 seconds until stopped with Ctrl+C "
                "(dry run: nothing is done)") in out
        assert "A: when x is open, launch y on 1 device" in out


class TestCommandLine:
    def test_flags_reach_the_engine(self, tmp_path, no_api, monkeypatch):
        path = one_automation(tmp_path, LAUNCH_ON_DEVICE)
        monkeypatch.setattr(sys, "argv", ["abxr-cli", "-t", "tok", "-s", "automations", "run", path,
                                          "--interval", "20", "--once", "--dry-run"])

        cli.main()

        engine, interval = no_api.run.call_args.args
        assert (interval, no_api.run.call_args.kwargs, engine.dry_run) == (20, {"once": True}, True)

    def test_dry_run_also_accepts_an_underscore(self, tmp_path, no_api, monkeypatch):
        path = one_automation(tmp_path, LAUNCH_ON_DEVICE)
        monkeypatch.setattr(sys, "argv", ["abxr-cli", "-t", "tok", "-s", "automations", "run", path, "--dry_run"])

        cli.main()

        assert no_api.run.call_args.args[0].dry_run is True

    def test_a_bad_file_is_reported_with_exit_code_1(self, tmp_path, no_api, monkeypatch, capsys):
        path = one_automation(tmp_path, "name: A, when: {foreground_ap: x}, then: {launch_app: y}, "
                                        "targets: {organization: true}")
        monkeypatch.setattr(sys, "argv", ["abxr-cli", "-t", "tok", "automations", "run", path])

        with pytest.raises(SystemExit) as exit_info:
            cli.main()

        assert exit_info.value.code == 1
        assert "Error: " in capsys.readouterr().out
        no_api.run.assert_not_called()


# --- Through the real HTTP layer -----------------------------------------------------------------------------------

class FakeV3Handler(BaseHTTPRequestHandler):
    """Just enough of the v3 API for a check: the device list, two devices a page, and launches.

    server.devices_statuses scripts the device list's status codes, one per request (200 once it runs out), and
    server.launch_replies maps a launch path to the (status, body) to answer with (204 otherwise).
    """

    def do_GET(self):
        url = urlparse(self.path)
        self.server.requests.append(("GET", self.path, None, self.headers.get("Authorization")))
        if url.path != "/api/v3/devices":
            return self._reply(404, {"message": "Not Found"})

        status = self.server.devices_statuses.pop(0) if self.server.devices_statuses else 200
        if status != 200:
            return self._reply(status, {"message": "Unauthenticated." if status == 401 else "Service Unavailable"})

        page = int(parse_qs(url.query).get("page", ["1"])[0])
        devices = self.server.devices
        more = page * 2 < len(devices)
        self._reply(200, {
            "data": devices[(page - 1) * 2: page * 2],
            "links": {"next": f"{self.server.url}/api/v3/devices?per_page=2&page={page + 1}" if more else None},
        })

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        self.server.requests.append(("POST", self.path, body, self.headers.get("Authorization")))
        self._reply(*self.server.launch_replies.get(self.path, (204, None)))

    def do_PUT(self):
        """Device updates: server.put_replies maps a path to the (status, body) to answer with (200 otherwise)."""
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        self.server.requests.append(("PUT", self.path, body, self.headers.get("Authorization")))
        self._reply(*self.server.put_replies.get(self.path, (200, {"data": {"id": "updated"}})))

    def _reply(self, status, payload):
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def fake_api(mocker):
    mocker.patch.object(Retry, "sleep")
    server = HTTPServer(("127.0.0.1", 0), FakeV3Handler)
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    server.requests, server.devices, server.devices_statuses, server.launch_replies = [], [], [], {}
    server.put_replies = {}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def launch_path(device_id, package):
    return f"/api/v3/devices/{device_id}/launch/packages/{package}"


class TestThroughHttp:
    def test_a_check_pages_through_devices_and_launches(self, fake_api):
        fake_api.devices = [device("d1", running=TRAINER), device("d2", running=TRAINER),
                            device("d3", running="com.home")]
        fake_api.launch_replies = {
            launch_path("d2", COMPANION): (422, {"message": "Cannot remote launch while in ArborXR Kiosk Mode."}),
        }
        logs = []
        automation = org_automation(task=LaunchApp(COMPANION, quit_current_app=True))
        engine = AutomationEngine([automation], DevicesService(fake_api.url, "tok"), log=logs.append)

        engine.run(15, once=True)

        assert [path for method, path, _, _ in fake_api.requests if method == "GET"] == [
            "/api/v3/devices?per_page=100",
            "/api/v3/devices?per_page=2&page=2",
        ]
        assert [(path, body) for method, path, body, _ in fake_api.requests if method == "POST"] == [
            (launch_path("d1", COMPANION), {"shouldQuitCurrentApp": True}),
            (launch_path("d2", COMPANION), {"shouldQuitCurrentApp": True}),
        ]
        assert {auth for _, _, _, auth in fake_api.requests} == {"Bearer tok"}
        assert logs == [
            "[Companion] Headset d1 (SN-d1) opened com.acme.trainer; "
            "launch com.acme.companion, closing the current app: done",
            "[Companion] Headset d2 (SN-d2) opened com.acme.trainer; "
            "launch com.acme.companion, closing the current app: refused: 422 Cannot remote launch while in "
            "ArborXR Kiosk Mode.",
        ]

    def test_a_transient_error_listing_devices_is_retried_by_the_http_layer(self, fake_api):
        fake_api.devices = [device("d1", running=TRAINER)]
        fake_api.devices_statuses = [503]
        logs = []
        engine = AutomationEngine([org_automation()], DevicesService(fake_api.url, "tok"), log=logs.append)

        engine.run(15, once=True)

        assert [path for method, path, _, _ in fake_api.requests if method == "GET"] == [
            "/api/v3/devices?per_page=100",
            "/api/v3/devices?per_page=100",
        ]
        assert [path for method, path, _, _ in fake_api.requests if method == "POST"] == [launch_path("d1", COMPANION)]
        assert logs[-1].endswith(": done")

    def test_a_rejected_token_stops_the_run(self, fake_api):
        fake_api.devices_statuses = [401]
        engine = AutomationEngine([org_automation()], DevicesService(fake_api.url, "tok"), log=[].append)

        with pytest.raises(requests.HTTPError) as error:
            engine.run(15, sleep=lambda seconds: None)

        assert error.value.response.status_code == 401


# --- More triggers and tasks, several conditions, task lists and the device limit ----------------------------------

class TestMoreConfig:
    def test_several_conditions_must_all_hold(self, tmp_path):
        path = one_automation(tmp_path, "name: A, when: {foreground_app: com.oculus.vrshell, battery_below: 20}, "
                                        "then: {launch_app: y}, targets: {organization: true}")

        automation = load_config(path).automations[0]

        assert automation.trigger == AllOf((ForegroundApp("com.oculus.vrshell"), BatteryBelow(20)))
        assert automation.describe() == ("when com.oculus.vrshell is open and the battery is below 20%, "
                                         "launch y on every device in the organization")

    def test_a_list_of_tasks(self, tmp_path):
        path = one_automation(tmp_path, "name: A, when: {has_tag: reboot-me}, "
                                        "then: [{reboot: true}, {remove_tags: reboot-me}], "
                                        "targets: {organization: true}")

        automation = load_config(path).automations[0]

        assert automation.tasks == (Reboot(), RemoveTags(("reboot-me",)))
        assert automation.describe() == ("when it has the tag reboot-me, reboot then remove the tag reboot-me "
                                         "on every device in the organization")

    def test_device_limit(self, tmp_path):
        path = write_config(tmp_path, "device_limit: {actions: 3, minutes: 5}\n"
                                      "automations: [{name: A, then: {reboot: true}, targets: {organization: true}}]")

        config = load_config(path)

        assert (config.action_limit, config.action_window_sec) == (3, 300)

    @pytest.mark.parametrize("when, expected", [
        ("{not_in_app: com.acme.app}", NotInApp("com.acme.app")),
        ("{charging: true}", Charging(True)),
        ("{charging: false}", Charging(False)),
        ("{storage_below_gb: 5}", StorageBelow(5)),
        ("{has_tag: Needs reboot}", HasTag("Needs reboot")),
        ("{comes_online: true}", ComesOnline()),
        ("{headset_worn: true}", HeadsetWorn(True)),
        ("{headset_worn: false}", HeadsetWorn(False)),
    ])
    def test_new_triggers(self, tmp_path, when, expected):
        path = one_automation(tmp_path, f"name: A, when: {when}, then: {{reboot: true}}, "
                                        f"targets: {{organization: true}}")

        assert load_config(path).automations[0].trigger == expected

    @pytest.mark.parametrize("then, expected", [
        ("{shutdown: true}", Shutdown()),
        ("{clear_app_data: com.acme.app}", ClearAppData("com.acme.app")),
        ("{add_tags: one}", AddTags(("one",))),
        ("{add_tags: [one, two]}", AddTags(("one", "two"))),
        ("{remove_tags: [one]}", RemoveTags(("one",))),
        ("{add_release_channel: rc1}", AddReleaseChannel("rc1")),
        ("{remove_release_channel: rc1}", RemoveReleaseChannel("rc1")),
        ("{webhook: 'https://hooks.example.com/services/T0/B0/secret'}",
         Webhook("https://hooks.example.com/services/T0/B0/secret")),
    ])
    def test_new_tasks(self, tmp_path, then, expected):
        path = one_automation(tmp_path, f"name: A, then: {then}, targets: {{organization: true}}")

        assert load_config(path).automations[0].tasks == (expected,)

    @pytest.mark.parametrize("body, message", [
        ("then: [], targets: {organization: true}", "automation 'A': then: expected a task, or a list of tasks"),
        ("then: [{reboot: true}, {reboot: false}], targets: {organization: true}",
         "automation 'A': then: task 2: reboot: expected true"),
        ("when: {comes_online: false}, then: {reboot: true}, targets: {organization: true}",
         "automation 'A': when: comes_online: expected true"),
        ("when: {headset_worn: 'yes'}, then: {reboot: true}, targets: {organization: true}",
         "automation 'A': when: headset_worn: expected true or false"),
        ("when: {storage_below_gb: 0}, then: {reboot: true}, targets: {organization: true}",
         "automation 'A': when: storage_below_gb: expected a whole number, at least 1"),
        ("then: {add_tags: []}, targets: {organization: true}",
         "automation 'A': then: add_tags: expected a name or a non-empty list of names"),
        ("then: {shutdown: false}, targets: {organization: true}", "automation 'A': then: shutdown: expected true"),
        ("then: {webhook: 'ftp://example.com/x'}, targets: {organization: true}",
         "automation 'A': then: webhook: expected a URL starting with https://"),
    ])
    def test_rejects_invalid_new_entries(self, tmp_path, body, message):
        path = one_automation(tmp_path, f"name: A, {body}")

        with pytest.raises(ValueError, match=message):
            load_config(path)

    @pytest.mark.parametrize("limit, message", [
        ("{actions: 0}", "device_limit: actions: expected a whole number, at least 1"),
        ("{minutes: 0}", "device_limit: minutes: expected a whole number, at least 1"),
        ("{action: 3}", "device_limit: unknown key\\(s\\) action"),
    ])
    def test_rejects_an_invalid_device_limit(self, tmp_path, limit, message):
        path = write_config(tmp_path, f"device_limit: {limit}\n"
                                      "automations: [{name: A, then: {reboot: true}, targets: {organization: true}}]")

        with pytest.raises(ValueError, match=message):
            load_config(path)


class TestNewTriggers:
    def test_not_in_app(self):
        trigger = NotInApp("com.acme.app")

        assert trigger.occurrence(device("d1", running="com.other")) == "away"
        assert trigger.occurrence(device("d1", running="com.acme.app")) is None
        assert trigger.occurrence(device("d1", running=None)) is None
        assert trigger.explain(device("d1", running="com.other")) == "is in com.other instead of com.acme.app"

    def test_charging(self):
        assert Charging(True).occurrence(device("d1", batteryCharging=True)) == "match"
        assert Charging(True).occurrence(device("d1", batteryCharging=False)) is None
        assert Charging(False).occurrence(device("d1", batteryCharging=False)) == "match"
        assert Charging(False).occurrence(device("d1", batteryCharging=None)) is None

    def test_storage_below(self):
        trigger = StorageBelow(5)

        assert trigger.occurrence(device("d1", storageSpaceFreeBytes=4_200_000_000)) == "low"
        assert trigger.occurrence(device("d1", storageSpaceFreeBytes=5_000_000_000)) is None
        assert trigger.occurrence(device("d1", storageSpaceFreeBytes=None)) is None
        assert trigger.explain(device("d1", storageSpaceFreeBytes=4_200_000_000)) == "has 4.2 GB free"

    def test_has_tag_matches_exactly(self):
        trigger = HasTag("Needs reboot")

        assert trigger.occurrence(device("d1", tags=["Needs reboot", "Room 4"])) == "tagged"
        assert trigger.occurrence(device("d1", tags=["needs reboot"])) is None
        assert trigger.occurrence(device("d1", tags=[])) is None

    def test_headset_worn(self):
        assert HeadsetWorn(True).occurrence(device("d1", isInteractive=True)) == "match"
        assert HeadsetWorn(True).occurrence(device("d1", isInteractive=False)) is None
        assert HeadsetWorn(False).occurrence(device("d1", isInteractive=False)) == "match"
        assert HeadsetWorn(False).occurrence(device("d1", isInteractive=None)) is None

    def test_all_of(self):
        trigger = AllOf((ForegroundApp(TRAINER), BatteryBelow(20)))

        assert trigger.occurrence(device("d1", running=TRAINER, battery=15)) == ("open", "low")
        assert trigger.occurrence(device("d1", running=TRAINER, battery=50)) is None
        assert trigger.explain(device("d1", running=TRAINER, battery=15)) == "opened com.acme.trainer, battery at 15%"
        assert not trigger.resets_when_offline
        assert AllOf((ForegroundApp(TRAINER), ComesOnline())).resets_when_offline


class TestNewTriggersFiring:
    def test_comes_online_fires_each_time_a_device_connects(self, mocker):
        engine, service, logs = engine_for(mocker, org_automation(trigger=ComesOnline(), task=Reboot()))

        engine.check([device("d1")])
        engine.check([device("d1")])
        engine.check([device("d1", online=False)])
        engine.check([device("d1")])

        assert service.reboot_device.call_count == 2
        assert logs[0] == "[Companion] Headset d1 (SN-d1) came online; reboot: done"

    def test_headset_worn_fires_each_time_it_is_put_on(self, mocker):
        engine, service, _ = engine_for(mocker, org_automation(trigger=HeadsetWorn(True)))

        for interactive in (False, True, True, False, True):
            engine.check([device("d1", isInteractive=interactive)])

        assert service.launch_package.call_count == 2

    def test_several_conditions_fire_when_they_all_start_to_hold(self, mocker):
        trigger = AllOf((ForegroundApp(TRAINER), BatteryBelow(20)))
        engine, service, _ = engine_for(mocker, org_automation(trigger=trigger))

        for battery in (50, 15, 10, 30, 12):
            engine.check([device("d1", running=TRAINER, battery=battery)])
        engine.check([device("d1", running="com.home", battery=12)])

        assert service.launch_package.call_count == 2

    def test_tag_then_untag(self, mocker):
        """has_tag with remove_tags runs once per tagging: tag a device in the portal to reboot it."""
        automation = org_automation(trigger=HasTag("reboot-me"), tasks=(Reboot(), RemoveTags(("reboot-me",))))
        engine, service, logs = engine_for(mocker, automation)

        engine.check([device("d1", tags=["reboot-me"])])
        engine.check([device("d1", tags=[])])
        engine.check([device("d1", tags=["reboot-me"])])

        assert service.method_calls == [
            mocker.call.reboot_device("d1"),
            mocker.call.detach_tags_from_device("d1", ["reboot-me"]),
            mocker.call.reboot_device("d1"),
            mocker.call.detach_tags_from_device("d1", ["reboot-me"]),
        ]
        assert logs[:2] == ["[Companion] Headset d1 (SN-d1) has the tag reboot-me; reboot: done",
                            "[Companion] Headset d1 (SN-d1) has the tag reboot-me; remove the tag reboot-me: done"]


class TestTaskLists:
    TWO_TASKS = (LaunchApp(COMPANION), AddTags(("relaunched",)))

    def test_tasks_run_in_order(self, mocker):
        engine, service, logs = engine_for(mocker, org_automation(tasks=self.TWO_TASKS))

        assert engine.check([device("d1", running=TRAINER)]) == 1

        assert service.method_calls == [mocker.call.launch_package("d1", COMPANION, False),
                                        mocker.call.attach_tags_to_device("d1", ["relaunched"])]
        assert [line.rsplit("; ", 1)[1] for line in logs] == ["launch com.acme.companion: done",
                                                              "add the tag relaunched: done"]

    def test_a_refused_task_stops_the_rest_and_is_not_retried(self, mocker):
        clock = FakeClock()
        engine, service, logs = engine_for(mocker, org_automation(tasks=self.TWO_TASKS, retry_after=60), clock=clock)
        refused = make_response({"message": "Cannot remote launch while in ArborXR Kiosk Mode."}, status_code=422)
        service.launch_package.side_effect = requests.HTTPError(response=refused)

        assert engine.check([device("d1", running=TRAINER)]) == 0
        clock.now += 600
        engine.check([device("d1", running=TRAINER)])

        service.attach_tags_to_device.assert_not_called()
        assert service.launch_package.call_count == 1
        assert logs[1].endswith("add the tag relaunched: not done, a task before it didn't succeed")

    def test_a_failure_after_a_done_task_counts_and_is_retried(self, mocker):
        clock = FakeClock()
        engine, service, logs = engine_for(mocker, org_automation(tasks=self.TWO_TASKS, retry_after=60), clock=clock)
        service.attach_tags_to_device.side_effect = [
            requests.HTTPError(response=make_response({"message": "Server Error"}, status_code=503)),
            None,
        ]

        assert engine.check([device("d1", running=TRAINER)]) == 1
        clock.now += 60
        engine.check([device("d1", running=TRAINER)])

        assert service.launch_package.call_count == 2
        assert logs[1].endswith("add the tag relaunched: failed: 503 Server Error")
        assert logs[-1].endswith("add the tag relaunched (attempt 2): done")

    def test_dry_run_logs_every_task(self, mocker):
        engine, service, logs = engine_for(mocker, org_automation(tasks=self.TWO_TASKS), dry_run=True)

        assert engine.check([device("d1", running=TRAINER)]) == 0

        assert service.method_calls == []
        assert [line.endswith(": skipped (dry run)") for line in logs] == [True, True]


class TestConfigurableLimit:
    def test_a_custom_limit_and_window(self, mocker):
        clock = FakeClock()
        service = mocker.MagicMock()
        logs = []
        engine = AutomationEngine([org_automation()], service, log=logs.append, clock=clock,
                                  action_limit=2, action_window_sec=60)

        for _ in range(3):
            engine.check([device("d1", running=TRAINER)])
            engine.check([device("d1", running=COMPANION)])
        clock.now += 60
        engine.check([device("d1", running=TRAINER)])

        assert service.launch_package.call_count == 3
        assert logs[2].endswith("skipped, automations already acted on this device 2 times in the last 1 minute")

    def test_a_firing_with_several_tasks_counts_once(self, mocker):
        service = mocker.MagicMock()
        engine = AutomationEngine([org_automation(tasks=TestTaskLists.TWO_TASKS)], service, log=[].append,
                                  clock=FakeClock(), action_limit=2)

        for _ in range(3):
            engine.check([device("d1", running=TRAINER)])
            engine.check([device("d1", running=COMPANION)])

        assert service.launch_package.call_count == 2
        assert service.attach_tags_to_device.call_count == 2

    def test_the_command_passes_the_file_limit_to_the_engine(self, tmp_path, no_api):
        path = write_config(tmp_path, "device_limit: {actions: 3, minutes: 5}\n"
                                      f"automations: [{{{LAUNCH_ON_DEVICE}}}]")

        CommandHandler(run_args(path)).run()

        engine = no_api.run.call_args.args[0]
        assert (engine.action_limit, engine.action_window_sec) == (3, 300)


class TestNewTasks:
    @pytest.mark.parametrize("task, call", [
        (ClearAppData("com.acme.app"), ("clear_package_data", ("d1", "com.acme.app"))),
        (Shutdown(), ("shutdown_device", ("d1",))),
        (AddTags(("a", "b")), ("attach_tags_to_device", ("d1", ["a", "b"]))),
        (RemoveTags(("a",)), ("detach_tags_from_device", ("d1", ["a"]))),
        (AddReleaseChannel("rc1"), ("add_release_channel_to_device", ("d1", "rc1"))),
        (RemoveReleaseChannel("rc1"), ("remove_release_channel_from_device", ("d1", "rc1"))),
    ])
    def test_device_tasks_call_the_api(self, mocker, task, call):
        service = mocker.MagicMock()

        task.run(TaskContext(service, device("d1"), "A"))

        method, args = call
        getattr(service, method).assert_called_once_with(*args)

    def test_webhook_payload(self):
        webhook = Webhook("https://hooks.example.com/services/T0/B0/secret")
        context = TaskContext(None, device("d1", group={"id": "g1", "name": "Room 4"}), "Battery low", "battery at 9%")

        payload = webhook.payload(context)

        assert payload["text"] == "[Battery low] Headset d1 (SN-d1) battery at 9%"
        assert payload["automation"] == "Battery low"
        assert payload["event"] == "battery at 9%"
        assert payload["device"] == {"id": "d1", "name": "Headset d1", "serialNumber": "SN-d1",
                                     "group": {"id": "g1", "name": "Room 4"}}
        assert payload["occurredAt"].endswith("Z")

    def test_webhook_never_shows_its_url(self):
        webhook = Webhook("https://hooks.example.com/services/T0/B0/secret")

        assert webhook.describe() == "post to the webhook at hooks.example.com"
        assert "secret" not in repr(webhook)
        assert "secret" not in repr(org_automation(task=webhook))

    def test_webhook_posts_without_the_api_token(self, mocker):
        session = mocker.MagicMock()
        mocker.patch.object(tasks_module, "_webhook_session", session)
        webhook = Webhook("https://hooks.example.com/x")

        webhook.run(TaskContext(mocker.MagicMock(), device("d1"), "A", "came online"))

        url = session.post.call_args.args[0]
        kwargs = session.post.call_args.kwargs
        assert url == "https://hooks.example.com/x"
        assert kwargs["json"]["text"] == "[A] Headset d1 (SN-d1) came online"
        assert kwargs["timeout"] == tasks_module.WEBHOOK_TIMEOUT_SEC
        assert "headers" not in kwargs


class TestWebhookThroughHttp:
    def test_the_webhook_gets_json_and_no_token(self, fake_api):
        fake_api.devices = [device("d1", running=TRAINER)]
        logs = []
        automation = org_automation(task=Webhook(f"{fake_api.url}/hooks/T0/B0/secret"))
        engine = AutomationEngine([automation], DevicesService(fake_api.url, "tok"), log=logs.append)

        engine.run(15, once=True)

        (method, path, body, auth), = [r for r in fake_api.requests if r[1].startswith("/hooks/")]
        assert (method, path, auth) == ("POST", "/hooks/T0/B0/secret", None)
        assert body["text"] == "[Companion] Headset d1 (SN-d1) opened com.acme.trainer"
        assert logs == ["[Companion] Headset d1 (SN-d1) opened com.acme.trainer; "
                        "post to the webhook at 127.0.0.1: done"]
        assert all("secret" not in line for line in logs)

    def test_a_webhook_that_answers_404_is_refused(self, fake_api):
        fake_api.devices = [device("d1", running=TRAINER)]
        fake_api.launch_replies = {"/hooks/gone": (404, {"message": "no_service"})}
        logs = []
        automation = org_automation(task=Webhook(f"{fake_api.url}/hooks/gone"))
        engine = AutomationEngine([automation], DevicesService(fake_api.url, "tok"), log=logs.append)

        engine.run(15, once=True)

        assert logs[-1].endswith("post to the webhook at 127.0.0.1: refused: 404 no_service")


# --- Every problem at once, `automations validate` and `automations reference` -------------------------------------


BROKEN_FILE = """
interval: 3
automations:
  - name: Battery alert
    when: {battery_bellow: 20}
    then: {webhok: "https://hooks.example.com/x"}
    targets: {organization: true}
  - name: Battery alert
    then: [{reboot: true}, {remove_tags: []}]
    targets: {groups: [g1], organization: true}
"""

VALID_FILE = """
device_limit: {actions: 3, minutes: 5}
automations:
  - name: Battery alert
    when: {battery_below: 15, charging: false}
    then: {webhook: "https://hooks.example.com/services/T0/B0/secret"}
    targets: {organization: true}
  - name: Nightly reboot
    then: [{reboot: true}, {remove_tags: Needs reboot}]
    targets: {groups: [g1]}
  - name: Old one
    enabled: false
    when: {comes_online: true}
    then: {reboot: true}
    targets: {organization: true}
"""


class TestEveryProblemAtOnce:
    def test_reports_every_problem(self, tmp_path):
        path = write_config(tmp_path, BROKEN_FILE)

        with pytest.raises(ConfigError) as error:
            load_config(path)

        assert [error.value.without_path(problem) for problem in error.value.problems] == [
            "interval: expected a whole number, at least 5",
            "automation 'Battery alert': when: expected at least one trigger out of battery_below, charging, "
            "comes_online, enrolled_within_minutes, foreground_app, has_tag, headset_worn, not_in_app, "
            "storage_below_gb; found battery_bellow",
            "automation 'Battery alert': then: expected one task out of add_release_channel, add_tags, "
            "clear_app_data, launch_app, move_to_group, reboot, remove_release_channel, remove_tags, shutdown, "
            "webhook; found webhok",
            "automation 'Battery alert': another automation has the same name",
            "automation 'Battery alert': then: task 2: remove_tags: expected a name or a non-empty list of names",
            "automation 'Battery alert': targets: organization: true already covers every device; "
            "leave out groups and devices",
        ]
        assert str(error.value).startswith(f"{path}: 6 problems:\n  - interval: expected")

    def test_one_problem_keeps_its_own_message(self, tmp_path):
        path = one_automation(tmp_path, "name: A, then: {reboot: true}")

        with pytest.raises(ConfigError) as error:
            load_config(path)

        assert str(error.value) == f"{path}: automation 'A': missing targets"

    def test_disabled_automations_are_named(self, tmp_path):
        assert load_config(write_config(tmp_path, VALID_FILE)).disabled == ("Old one",)


def validate_args(config, check_groups=False):
    return argparse.Namespace(automations_command="validate", config=config, check_groups=check_groups,
                              url="https://api.xrdm.app", token="tok", silent=False)


class TestValidateCommand:
    def test_a_valid_file_is_summarized(self, tmp_path, no_api, capsys):
        path = write_config(tmp_path, VALID_FILE)

        CommandHandler(validate_args(path)).run()

        assert capsys.readouterr().out.splitlines() == [
            f"{path} is valid: 2 automations, checked every 15 seconds when running long",
            "  Battery alert: when the battery is below 15% and it is taken off charge, post to the webhook at "
            "hooks.example.com on every device in the organization",
            "  Nightly reboot: reboot then remove the tag Needs reboot on 1 group, every run (only with --once)",
            "Turned off with enabled: false: Old one",
            "Device limit: 3 actions per device in 5 minutes",
            "Group IDs weren't checked against your organization; add --check-groups (needs an API token).",
        ]
        no_api.groups.assert_not_called()
        no_api.devices.assert_not_called()

    def test_a_broken_file_lists_every_problem_and_exits_1(self, tmp_path, no_api, capsys):
        path = write_config(tmp_path, BROKEN_FILE)

        with pytest.raises(SystemExit) as exit_info:
            CommandHandler(validate_args(path)).run()

        out = capsys.readouterr().out.splitlines()
        assert exit_info.value.code == 1
        assert out[0] == f"{path}: 6 problems"
        assert out[1] == "  - interval: expected a whole number, at least 5"
        assert len(out) == 7

    def test_check_groups_reports_groups_not_in_the_organization(self, tmp_path, no_api, capsys):
        no_api.groups.return_value.get_all_groups.return_value = [{"id": "other"}]
        path = write_config(tmp_path, VALID_FILE)

        with pytest.raises(SystemExit) as exit_info:
            CommandHandler(validate_args(path, check_groups=True)).run()

        assert exit_info.value.code == 1
        assert capsys.readouterr().out.splitlines() == [
            f"{path}: 1 problem",
            "  - automation 'Nightly reboot': group(s) not found in this organization: g1",
        ]

    def test_check_groups_passes_when_the_groups_exist(self, tmp_path, no_api, capsys):
        path = write_config(tmp_path, VALID_FILE)

        CommandHandler(validate_args(path, check_groups=True)).run()

        out = capsys.readouterr().out
        assert "is valid" in out and "weren't checked" not in out
        no_api.groups.return_value.get_all_groups.assert_called_once_with()

    def test_needs_no_token(self, tmp_path, no_api, monkeypatch, capsys):
        monkeypatch.setattr(cli, "ABXR_API_TOKEN", None)
        monkeypatch.setattr(sys, "argv", ["abxr-cli", "automations", "validate", write_config(tmp_path, VALID_FILE)])

        cli.main()

        assert "is valid" in capsys.readouterr().out

    def test_check_groups_needs_a_token(self, tmp_path, no_api, monkeypatch, capsys):
        monkeypatch.setattr(cli, "ABXR_API_TOKEN", None)
        monkeypatch.setattr(sys, "argv", ["abxr-cli", "automations", "validate", write_config(tmp_path, VALID_FILE),
                                          "--check-groups"])

        with pytest.raises(SystemExit) as exit_info:
            cli.main()

        assert exit_info.value.code == 1
        assert "API Token is required" in capsys.readouterr().out
        no_api.groups.assert_not_called()

    def test_run_still_needs_a_token(self, tmp_path, no_api, monkeypatch, capsys):
        monkeypatch.setattr(cli, "ABXR_API_TOKEN", None)
        monkeypatch.setattr(sys, "argv", ["abxr-cli", "automations", "run", write_config(tmp_path, VALID_FILE)])

        with pytest.raises(SystemExit):
            cli.main()

        assert "API Token is required" in capsys.readouterr().out


class TestReference:
    def test_lists_every_trigger_and_task(self):
        text = reference_text()

        for key, cls in list(TRIGGERS.items()) + list(TASKS.items()):
            assert f"\n  {key} " in text
            assert cls.example in text

    @pytest.mark.parametrize("key", sorted(TRIGGERS))
    def test_every_trigger_example_is_valid(self, tmp_path, key):
        path = one_automation(tmp_path, f"name: A, when: {{{TRIGGERS[key].example}}}, then: {{reboot: true}}, "
                                        "targets: {organization: true}")

        assert load_config(path).automations[0].trigger.key == key

    @pytest.mark.parametrize("key", sorted(TASKS))
    def test_every_task_example_is_valid(self, tmp_path, key):
        path = one_automation(tmp_path, f"name: A, then: {{{TASKS[key].example}}}, targets: {{organization: true}}")

        assert load_config(path).automations[0].tasks[0].key == key

    def test_file_examples_are_valid(self, tmp_path):
        """The FILE section's examples, put together, make a valid file."""
        path = write_config(tmp_path, """
            interval: 15
            device_limit: {actions: 5, minutes: 10}
            automations:
              - name: Battery alert
                enabled: false
                when: {battery_below: 20}
                then: {reboot: true}
                retry_after: 60
                targets: {groups: [<group id>]}
              - {name: B, then: {reboot: true}, targets: {organization: true}}
        """)

        assert load_config(path).disabled == ("Battery alert",)

    def test_needs_no_token(self, monkeypatch, capsys):
        monkeypatch.setattr(cli, "ABXR_API_TOKEN", None)
        monkeypatch.setattr(sys, "argv", ["abxr-cli", "automations", "reference"])

        cli.main()

        assert capsys.readouterr().out.startswith("An automations file is YAML.")


# --- Newly enrolled devices and moving a device to a group -----------------------------------------------------------

NOW = datetime(2026, 12, 18, 15, 0, 0, tzinfo=timezone.utc)
TRAINING = "3f2c1a8e-5b7d-4e19-9c60-2a8d4f1b7e35"


def enrolled(minutes_ago):
    """An enrollmentDate as the v3 API writes it: UTC, milliseconds, Z."""
    when = NOW - timedelta(minutes=minutes_ago)
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
def now(monkeypatch):
    """Fix the triggers' clock at NOW; move it with now.set(datetime)."""
    clock = SimpleNamespace(value=NOW)
    monkeypatch.setattr(triggers_module, "_now", lambda: clock.value)
    clock.set = lambda value: setattr(clock, "value", value)
    return clock


def new_devices_automation(minutes=60, task=None, **overrides):
    fields = dict(name="New headsets", trigger=EnrolledWithin(minutes), tasks=(task or MoveToGroup(TRAINING),),
                  organization=True)
    fields.update(overrides)
    return Automation(**fields)


class TestEnrolledWithin:
    def test_holds_within_the_window(self, now):
        trigger = EnrolledWithin(60)

        assert trigger.occurrence(device("d1", enrollmentDate=enrolled(0))) == enrolled(0)
        assert trigger.occurrence(device("d1", enrollmentDate=enrolled(59.9))) == enrolled(59.9)
        assert trigger.occurrence(device("d1", enrollmentDate=enrolled(60))) is None
        assert trigger.occurrence(device("d1", enrollmentDate=enrolled(60 * 24))) is None

    def test_a_date_slightly_ahead_of_this_clock_still_holds(self, now):
        """The server's clock can be a little ahead of the machine running the CLI."""
        assert EnrolledWithin(60).occurrence(device("d1", enrollmentDate=enrolled(-0.5))) is not None

    @pytest.mark.parametrize("value", [None, "", "yesterday", 12345])
    def test_a_missing_or_unreadable_date_never_holds(self, now, value):
        assert EnrolledWithin(60).occurrence(device("d1", enrollmentDate=value)) is None

    def test_reads_dates_without_milliseconds_or_zone(self, now):
        trigger = EnrolledWithin(60)

        assert trigger.occurrence(device("d1", enrollmentDate="2026-12-18T14:30:00Z")) is not None
        assert trigger.occurrence(device("d1", enrollmentDate="2026-12-18T14:30:00+00:00")) is not None
        assert trigger.occurrence(device("d1", enrollmentDate="2026-12-18T14:30:00")) is not None
        assert trigger.occurrence(device("d1", enrollmentDate="2026-12-18T16:30:00+02:00")) is not None
        assert trigger.occurrence(device("d1", enrollmentDate="2026-12-18T13:30:00Z")) is None

    def test_each_enrollment_is_its_own_occurrence(self, now):
        trigger = EnrolledWithin(60)

        first = trigger.occurrence(device("d1", enrollmentDate=enrolled(30)))
        again = trigger.occurrence(device("d1", enrollmentDate=enrolled(2)))

        assert first and again and first != again

    def test_explains_how_long_ago(self, now):
        trigger = EnrolledWithin(60)

        assert trigger.explain(device("d1", enrollmentDate=enrolled(0.5))) == "enrolled less than a minute ago"
        assert trigger.explain(device("d1", enrollmentDate=enrolled(-0.5))) == "enrolled less than a minute ago"
        assert trigger.explain(device("d1", enrollmentDate=enrolled(1))) == "enrolled 1 minute ago"
        assert trigger.explain(device("d1", enrollmentDate=enrolled(12.7))) == "enrolled 12 minutes ago"

    def test_describes_the_window(self):
        assert EnrolledWithin(60).describe() == "it enrolled in the last 60 minutes"
        assert EnrolledWithin(1).describe() == "it enrolled in the last 1 minute"

    def test_counts_offline_devices_only_when_every_condition_can(self):
        assert EnrolledWithin(60).counts_offline
        assert AllOf((EnrolledWithin(60), EnrolledWithin(5))).counts_offline
        assert not AllOf((EnrolledWithin(60), ForegroundApp(TRAINER))).counts_offline
        assert not ForegroundApp(TRAINER).counts_offline

    def test_config(self, tmp_path):
        path = one_automation(tmp_path, f"name: A, when: {{enrolled_within_minutes: 30}}, "
                                        f"then: {{move_to_group: {TRAINING}}}, targets: {{organization: true}}")

        automation = load_config(path).automations[0]

        assert automation.trigger == EnrolledWithin(30)
        assert automation.tasks == (MoveToGroup(TRAINING),)
        assert automation.describe() == (f"when it enrolled in the last 30 minutes, move to group {TRAINING} on every "
                                         f"device in the organization")

    @pytest.mark.parametrize("value", ["0", "-5", "1.5", "an hour", "true"])
    def test_config_needs_a_whole_number_of_minutes(self, tmp_path, value):
        path = one_automation(tmp_path, f"name: A, when: {{enrolled_within_minutes: {value}}}, "
                                        f"then: {{reboot: true}}, targets: {{organization: true}}")

        with pytest.raises(ConfigError, match="when: enrolled_within_minutes: expected a whole number, at least 1"):
            load_config(path)


class TestNewlyEnrolledFiring:
    def test_fires_once_per_enrollment(self, mocker, now):
        engine, service, logs = engine_for(mocker, new_devices_automation())

        engine.check([device("d1", enrollmentDate=enrolled(1))])
        engine.check([device("d1", enrollmentDate=enrolled(1))])
        now.set(NOW + timedelta(minutes=90))
        engine.check([device("d1", enrollmentDate=enrolled(1))])

        service.move_device_to_group.assert_called_once_with("d1", TRAINING)
        assert logs == [f"[New headsets] Headset d1 (SN-d1) enrolled 1 minute ago; move to group {TRAINING}: done"]

    def test_re_enrolling_fires_again(self, mocker, now):
        engine, service, _ = engine_for(mocker, new_devices_automation())

        engine.check([device("d1", enrollmentDate=enrolled(20))])
        engine.check([device("d1", enrollmentDate=enrolled(0))])

        assert service.move_device_to_group.call_count == 2

    def test_devices_enrolled_before_the_window_are_left_alone(self, mocker, now):
        engine, service, logs = engine_for(mocker, new_devices_automation(minutes=30))

        engine.check([device("old", enrollmentDate=enrolled(31)), device("never", enrollmentDate=None),
                      device("new", enrollmentDate=enrolled(29))])

        service.move_device_to_group.assert_called_once_with("new", TRAINING)
        assert len(logs) == 1

    def test_a_device_that_went_offline_after_enrolling_still_counts(self, mocker, now):
        engine, service, _ = engine_for(mocker, new_devices_automation())

        engine.check([device("d1", online=False, enrollmentDate=enrolled(3)),
                      device("d2", online=None, enrollmentDate=enrolled(3))])

        assert service.method_calls == [mocker.call.move_device_to_group("d1", TRAINING),
                                        mocker.call.move_device_to_group("d2", TRAINING)]

    def test_a_task_the_headset_must_carry_out_waits_for_it_to_come_online(self, mocker, now):
        """A reboot sent to a sleeping headset expires before it wakes, so the automation waits for the device."""
        engine, service, logs = engine_for(mocker, new_devices_automation(task=Reboot()))

        engine.check([device("d1", online=False, enrollmentDate=enrolled(3))])
        service.reboot_device.assert_not_called()
        assert logs == []

        now.set(NOW + timedelta(minutes=10))
        engine.check([device("d1", enrollmentDate=enrolled(3))])
        service.reboot_device.assert_called_once_with("d1")

    def test_one_task_that_needs_the_headset_holds_the_whole_list(self, mocker, now):
        automation = new_devices_automation(tasks=(MoveToGroup(TRAINING), LaunchApp(COMPANION)))
        engine, service, _ = engine_for(mocker, automation)

        engine.check([device("d1", online=False, enrollmentDate=enrolled(3))])
        assert service.method_calls == []

        engine.check([device("d1", enrollmentDate=enrolled(3))])
        assert service.method_calls == [mocker.call.move_device_to_group("d1", TRAINING),
                                        mocker.call.launch_package("d1", COMPANION, False)]

    def test_a_device_offline_until_the_window_ends_is_missed(self, mocker, now):
        engine, service, _ = engine_for(mocker, new_devices_automation(task=Reboot()))

        engine.check([device("d1", online=False, enrollmentDate=enrolled(3))])
        now.set(NOW + timedelta(minutes=90))
        engine.check([device("d1", enrollmentDate=enrolled(3))])

        service.reboot_device.assert_not_called()

    def test_which_tasks_need_the_headset(self):
        assert {key for key, cls in TASKS.items() if not cls.needs_device} == {
            "move_to_group", "add_tags", "remove_tags", "add_release_channel", "remove_release_channel", "webhook"}

    def test_checks_offline_devices_only_for_server_side_tasks(self):
        assert new_devices_automation().checks_offline_devices
        assert new_devices_automation(tasks=(MoveToGroup(TRAINING), Webhook("https://hooks.example.com/x"))) \
            .checks_offline_devices
        assert not new_devices_automation(tasks=(MoveToGroup(TRAINING), Reboot())).checks_offline_devices
        assert not org_automation(task=AddTags(("x",))).checks_offline_devices

    def test_offline_devices_are_still_skipped_when_another_condition_reads_the_device(self, mocker, now):
        trigger = AllOf((EnrolledWithin(60), ForegroundApp(TRAINER)))
        engine, service, _ = engine_for(mocker, new_devices_automation(trigger=trigger))

        engine.check([device("d1", online=False, running=TRAINER, enrollmentDate=enrolled(3))])
        service.move_device_to_group.assert_not_called()

        engine.check([device("d1", running=TRAINER, enrollmentDate=enrolled(3))])
        service.move_device_to_group.assert_called_once_with("d1", TRAINING)

    def test_once_fires_for_every_device_still_in_the_window(self, mocker, now):
        """From a scheduler, each run fires for every device enrolled within the window, moved or not."""
        engine, service, logs = engine_for(mocker, new_devices_automation())
        service.get_all_devices.return_value = [device("d1", enrollmentDate=enrolled(5), group=group(TRAINING))]

        engine.run(15, once=True)

        service.move_device_to_group.assert_not_called()
        assert logs == [f"[New headsets] Headset d1 (SN-d1) enrolled 5 minutes ago; move to group {TRAINING}: "
                        f"nothing to do, already in {TRAINING}"]

    def test_the_webhook_says_what_happened(self, now):
        context = TaskContext(None, device("d1", enrollmentDate=enrolled(2)), "New headsets",
                              EnrolledWithin(60).explain(device("d1", enrollmentDate=enrolled(2))))

        assert Webhook("https://hooks.example.com/x").payload(context)["text"] == \
            "[New headsets] Headset d1 (SN-d1) enrolled 2 minutes ago"


class TestMoveToGroup:
    def test_moves_the_device(self, mocker):
        service = mocker.MagicMock()

        result = MoveToGroup(TRAINING).run(TaskContext(service, device("d1", group=group("staging")), "A"))

        assert result is None
        service.move_device_to_group.assert_called_once_with("d1", TRAINING)

    def test_a_device_already_in_the_group_is_left_alone(self, mocker):
        service = mocker.MagicMock()
        in_training = device("d1", group={"id": TRAINING, "name": "Training"})

        assert MoveToGroup(TRAINING).run(TaskContext(service, in_training, "A")) == "already in Training"
        service.move_device_to_group.assert_not_called()

    def test_a_subgroup_of_the_group_is_not_the_group(self, mocker):
        service = mocker.MagicMock()

        MoveToGroup(TRAINING).run(TaskContext(service, device("d1", group=group("sub", parent=group(TRAINING))), "A"))

        service.move_device_to_group.assert_called_once_with("d1", TRAINING)

    def test_names_its_group(self):
        assert MoveToGroup(TRAINING).group_ids() == frozenset({TRAINING})
        assert Reboot().group_ids() == frozenset()
        assert MoveToGroup(TRAINING).describe() == f"move to group {TRAINING}"

    def test_nothing_to_do_does_not_count_toward_the_device_limit(self, mocker, now):
        engine, service, logs = engine_for(mocker, new_devices_automation(),
                                           org_automation(name="Reboot", trigger=HasTag("x"), task=Reboot()))
        engine.action_limit = 1
        in_training = dict(group={"id": TRAINING, "name": "Training"}, tags=["x"], enrollmentDate=enrolled(1))

        engine.check([device("d1", **in_training)])

        service.reboot_device.assert_called_once_with("d1")
        assert logs == [
            f"[New headsets] Headset d1 (SN-d1) enrolled 1 minute ago; move to group {TRAINING}: nothing to do, "
            "already in Training",
            "[Reboot] Headset d1 (SN-d1) has the tag x; reboot: done",
        ]

    def test_nothing_to_do_is_not_retried(self, mocker, now):
        clock = FakeClock()
        engine, service, logs = engine_for(mocker, new_devices_automation(retry_after=60), clock=clock)
        in_training = device("d1", group={"id": TRAINING, "name": "Training"}, enrollmentDate=enrolled(1))

        engine.check([in_training])
        clock.now += 120
        engine.check([in_training])

        assert len(logs) == 1

    def test_a_move_is_retried_like_any_task(self, mocker, now):
        """With retry_after, a move that was done is tried again while the trigger holds; it then finds nothing to do
        and stops."""
        clock = FakeClock()
        engine, service, logs = engine_for(mocker, new_devices_automation(retry_after=60), clock=clock)

        engine.check([device("d1", group=group("staging"), enrollmentDate=enrolled(1))])
        for _ in range(3):
            clock.now += 60
            engine.check([device("d1", group={"id": TRAINING, "name": "Training"}, enrollmentDate=enrolled(1))])

        service.move_device_to_group.assert_called_once_with("d1", TRAINING)
        assert logs[1] == (f"[New headsets] Headset d1 (SN-d1) enrolled 1 minute ago; move to group {TRAINING} "
                           f"(attempt 2): nothing to do, already in Training")
        assert len(logs) == 2

    def test_a_task_list_goes_on_after_nothing_to_do(self, mocker, now):
        automation = new_devices_automation(tasks=(MoveToGroup(TRAINING), AddTags(("New",))))
        engine, service, logs = engine_for(mocker, automation)

        engine.check([device("d1", group={"id": TRAINING, "name": "Training"}, enrollmentDate=enrolled(1))])

        assert service.method_calls == [mocker.call.attach_tags_to_device("d1", ["New"])]
        assert logs[-1].endswith("add the tag New: done")

    def test_dry_run_moves_nothing(self, mocker, now):
        engine, service, logs = engine_for(mocker, new_devices_automation(), dry_run=True)

        engine.check([device("d1", enrollmentDate=enrolled(1))])

        service.move_device_to_group.assert_not_called()
        assert logs[0].endswith(f"move to group {TRAINING}: skipped (dry run)")


class TestMoveToGroupThroughHttp:
    def test_sends_only_the_group_and_reports_a_refusal(self, fake_api, now):
        fake_api.devices = [device("d1", enrollmentDate=enrolled(2)), device("d2", enrollmentDate=enrolled(2))]
        fake_api.put_replies = {"/api/v3/devices/d2": (422, {
            "message": "The selected group must be configured and must belong to the same organization as the "
                       "device."})}
        logs = []
        engine = AutomationEngine([new_devices_automation()], DevicesService(fake_api.url, "tok"), log=logs.append)

        engine.run(15, once=True)

        assert [(path, body, auth) for method, path, body, auth in fake_api.requests if method == "PUT"] == [
            ("/api/v3/devices/d1", {"groupId": TRAINING}, "Bearer tok"),
            ("/api/v3/devices/d2", {"groupId": TRAINING}, "Bearer tok"),
        ]
        assert logs == [
            f"[New headsets] Headset d1 (SN-d1) enrolled 2 minutes ago; move to group {TRAINING}: done",
            f"[New headsets] Headset d2 (SN-d2) enrolled 2 minutes ago; move to group {TRAINING}: refused: 422 The "
            "selected group must be configured and must belong to the same organization as the device.",
        ]


MOVE_ON_DEVICE = (f"name: Move, when: {{enrolled_within_minutes: 60}}, then: {{move_to_group: {TRAINING}}}, "
                  "targets: {devices: [d1]}")


class TestGroupsTasksName:
    def test_names_groups_counts_targets_and_tasks(self):
        assert not names_groups([org_automation()])
        assert names_groups([org_automation(organization=False, group_ids=frozenset({"g1"}))])
        assert names_groups([new_devices_automation()])

    def test_a_task_group_must_exist_and_be_configured(self):
        groups = [{"id": TRAINING, "name": "Training", "isConfigured": True},
                  {"id": "pending", "name": "From HMS", "isConfigured": False}]

        assert missing_groups([new_devices_automation()], groups) == []
        assert missing_groups([new_devices_automation(task=MoveToGroup("pending"))], groups) == [
            "automation 'New headsets': move_to_group: group pending (From HMS) isn't configured yet, and the API "
            "only puts devices in configured groups; configure it in the portal first"]
        assert missing_groups([new_devices_automation(task=MoveToGroup("gone"))], groups) == [
            "automation 'New headsets': move_to_group: group not found in this organization: gone"]

    def test_a_group_list_without_isconfigured_is_not_held_against_the_task(self):
        assert missing_groups([new_devices_automation()], [{"id": TRAINING}]) == []

    def test_run_checks_a_task_group_even_without_group_targets(self, tmp_path, no_api):
        no_api.groups.return_value.get_all_groups.return_value = [
            {"id": TRAINING, "name": "Training", "isConfigured": False}]
        path = one_automation(tmp_path, MOVE_ON_DEVICE)

        with pytest.raises(ValueError, match="move_to_group: group .* isn't configured yet"):
            CommandHandler(run_args(path)).run()

        no_api.run.assert_not_called()

    def test_run_goes_ahead_when_the_task_group_is_fine(self, tmp_path, no_api):
        no_api.groups.return_value.get_all_groups.return_value = [{"id": TRAINING, "isConfigured": True}]

        CommandHandler(run_args(one_automation(tmp_path, MOVE_ON_DEVICE))).run()

        no_api.run.assert_called_once()

    def test_validate_check_groups_reports_the_task_group(self, tmp_path, no_api, capsys):
        no_api.groups.return_value.get_all_groups.return_value = [{"id": "other"}]
        path = one_automation(tmp_path, MOVE_ON_DEVICE)

        with pytest.raises(SystemExit) as exit_info:
            CommandHandler(validate_args(path, check_groups=True)).run()

        assert exit_info.value.code == 1
        assert capsys.readouterr().out.splitlines() == [
            f"{path}: 1 problem",
            f"  - automation 'Move': move_to_group: group not found in this organization: {TRAINING}",
        ]

    def test_validate_without_check_groups_says_the_task_group_was_not_checked(self, tmp_path, no_api, capsys):
        CommandHandler(validate_args(one_automation(tmp_path, MOVE_ON_DEVICE))).run()

        out = capsys.readouterr().out
        assert f"Move: when it enrolled in the last 60 minutes, move to group {TRAINING} on 1 device" in out
        assert "Group IDs weren't checked" in out
        no_api.groups.assert_not_called()
