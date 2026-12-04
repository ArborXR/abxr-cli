import argparse
import json
import sys
import textwrap
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from requests.adapters import Retry

from abxr import automations as automations_module
from abxr import cli
from abxr.automation_tasks import TASKS, LaunchApp, Reboot
from abxr.automation_triggers import TRIGGERS, Always, BatteryBelow, ForegroundApp, Trigger
from abxr.automations import (
    DEVICE_ACTION_LIMIT,
    DEVICE_ACTION_WINDOW_SEC,
    Automation,
    AutomationEngine,
    CommandHandler,
    check_can_loop,
    check_groups_exist,
    load_config,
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


def device(device_id, running=None, online=True, group=None, battery=None):
    return {
        "id": device_id,
        "name": f"Headset {device_id}",
        "serialNumber": f"SN-{device_id}",
        "isOnline": online,
        "runningApp": {"packageName": running, "name": None} if running else None,
        "batteryPercentage": battery,
        "group": group,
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


def org_automation(**overrides):
    fields = dict(name="Companion", trigger=ForegroundApp(TRAINER), task=LaunchApp(COMPANION), organization=True)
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

        interval, automations = load_config(path)

        assert interval == 30
        assert automations == [
            Automation(name="Companion for Trainer", trigger=ForegroundApp("com.acme.trainer"),
                       task=LaunchApp("com.acme.companion", quit_current_app=True),
                       group_ids=frozenset({"g1", "g2"}), device_ids=frozenset({"d1"})),
            Automation(name="Reboot when low", trigger=BatteryBelow(15), task=Reboot(), organization=True),
        ]

    def test_interval_defaults_to_15_seconds(self, tmp_path):
        path = one_automation(tmp_path, "name: A, when: {foreground_app: x}, then: {launch_app: y}, "
                                        "targets: {organization: true}")

        assert load_config(path)[0] == 15

    def test_an_automation_without_when_always_holds(self, tmp_path):
        path = one_automation(tmp_path, "name: Nightly, then: {reboot: true}, targets: {groups: [g1]}")

        assert load_config(path)[1][0].trigger == Always()

    def test_retry_after(self, tmp_path):
        path = one_automation(tmp_path, "name: A, when: {foreground_app: x}, then: {launch_app: y}, "
                                        "retry_after: 60, targets: {organization: true}")

        assert load_config(path)[1][0].retry_after == 60

    def test_disabled_automations_are_left_out(self, tmp_path):
        path = write_config(tmp_path, """
            automations:
              - {name: Running, when: {foreground_app: x}, then: {launch_app: y}, targets: {organization: true}}
              - {name: Paused, enabled: false, then: {launch_app: z}, targets: {organization: true}}
        """)

        assert [a.name for a in load_config(path)[1]] == ["Running"]

    @pytest.mark.parametrize("body, message", [
        ("automations: []", "automations: expected a non-empty list"),
        ("interval: 2\nautomations: [{name: A, then: {reboot: true}, targets: {organization: true}}]",
         "interval: expected a whole number, at least 5"),
        ("just text", "expected a mapping"),
        ("automations: [{name: A, when: {foreground_ap: x}, then: {launch_app: y}, targets: {organization: true}}]",
         "automation 'A': when: expected one trigger out of battery_below, foreground_app; found foreground_ap"),
        ("automations: [{name: A, when: {foreground_app: x, battery_below: 20}, then: {reboot: true}, "
         "targets: {organization: true}}]",
         "automation 'A': when: one trigger per automation; found battery_below and foreground_app"),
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
         "automation 'A': then: expected one task out of launch_app, reboot; found nothing"),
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

        assert load_config(path)[1][0].trigger == HeadsetOff()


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
        assert set(TRIGGERS) == {"foreground_app", "battery_below"}
        assert set(TASKS) == {"launch_app", "reboot"}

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
