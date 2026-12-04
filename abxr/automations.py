#!/usr/bin/env python3
#
# Copyright (c) 2024-2025 ABXR Labs, Inc.
# Released under the MIT License. See LICENSE file for details.
#

"""Automations: "when <trigger>, then <task>" rules run through the v3 API.

An automation applies to the whole organization, to groups (with their subgroups) or to single devices. Triggers
live in automation_triggers and tasks in automation_tasks; this module reads the file, decides when each automation
fires and runs the command.

Two ways to run a file:

* Long-running (`automations run file`): every interval the CLI lists the organization's devices, and an automation
  fires for each device that has newly entered an occurrence of its trigger, such as just opening an app.
* Once (`--once`), from a scheduler such as cron or CI: one check, and an automation fires for every device its
  trigger holds for right now. An automation with no `when:` fires for every targeted device, which is how
  scheduled tasks such as a nightly reboot work. Those are refused in the long-running mode, where they would only
  fire once for each device, the first time it was seen online.
"""

import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

import requests
import yaml

from abxr import automation_config
from abxr.automation_tasks import TASKS, Task
from abxr.automation_triggers import TRIGGERS, Always, Trigger
from abxr.devices import DevicesService
from abxr.groups import GroupsService


class Commands(Enum):
    RUN = "run"


DEFAULT_INTERVAL_SEC = 15
MIN_INTERVAL_SEC = 5
DEVICE_PAGE_SIZE = 100
MIN_RETRY_AFTER_SEC = 15

# A device automations have acted on this often recently is left alone, so two automations cannot chase each
# other.
DEVICE_ACTION_LIMIT = 5
DEVICE_ACTION_WINDOW_SEC = 10 * 60


@dataclass(frozen=True)
class Automation:
    name: str
    trigger: Trigger
    task: Task
    organization: bool = False
    group_ids: frozenset = frozenset()
    device_ids: frozenset = frozenset()
    retry_after: int = None

    def applies_to(self, device):
        if self.organization or device['id'] in self.device_ids:
            return True
        return not self.group_ids.isdisjoint(_group_chain(device.get('group')))

    def describe(self):
        if self.organization:
            scope = "every device in the organization"
        else:
            parts = []
            if self.group_ids:
                parts.append(_count(len(self.group_ids), "group"))
            if self.device_ids:
                parts.append(_count(len(self.device_ids), "device"))
            scope = " and ".join(parts)
        action = f"{self.task.describe()} on {scope}"
        when = self.trigger.describe()
        if not when:
            return f"{action}, every run"
        retry = f", trying again every {self.retry_after} seconds while it still holds" if self.retry_after else ""
        return f"{when}, {action}{retry}"


def _count(n, noun):
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _group_chain(group):
    """IDs of a device's group and all its ancestors: the device API nests each group's parent in it."""
    ids = set()
    while group:
        ids.add(group['id'])
        group = group.get('parent')
    return ids


# --- Configuration -----------------------------------------------------------------------------------------------

def validate_interval(value, where):
    return automation_config.whole_number(value, where, minimum=MIN_INTERVAL_SEC)


def load_config(path):
    """Read and validate an automations file.

    Returns (interval in seconds, enabled automations). Raises ValueError naming the file and the problem, so a typo
    stops the run instead of quietly matching nothing.
    """
    try:
        with open(path) as f:
            config = yaml.safe_load(f)
    except OSError as e:
        raise ValueError(f"{path}: {e.strerror}")
    except yaml.YAMLError as e:
        raise ValueError(f"{path}: not valid YAML: {e}")

    config = automation_config.mapping(config, path, required=('automations',), optional=('interval',))
    interval = validate_interval(config.get('interval', DEFAULT_INTERVAL_SEC), f"{path}: interval")

    entries = config['automations']
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{path}: automations: expected a non-empty list")

    automations = []
    names = set()
    for number, entry in enumerate(entries, start=1):
        where = f"{path}: automation {number}"
        if isinstance(entry, dict) and isinstance(entry.get('name'), str) and entry['name'].strip():
            where = f"{path}: automation '{entry['name'].strip()}'"
        entry = automation_config.mapping(entry, where, required=('name', 'then', 'targets'),
                                          optional=('enabled', 'when', 'retry_after'))
        name = automation_config.text(entry['name'], f"{where}: name")
        if name in names:
            raise ValueError(f"{where}: another automation has the same name")
        names.add(name)

        enabled = automation_config.boolean(entry.get('enabled', True), f"{where}: enabled")

        if 'when' not in entry:
            trigger = Always()
        elif entry['when'] is None:
            raise ValueError(f"{where}: when: is empty; to act on every targeted device, leave when: out")
        else:
            trigger = automation_config.one_of(entry['when'], TRIGGERS, f"{where}: when", "trigger")

        task = automation_config.one_of(entry['then'], TASKS, f"{where}: then", "task")

        retry_after = None
        if 'retry_after' in entry:
            retry_after = automation_config.whole_number(entry['retry_after'], f"{where}: retry_after",
                                                         minimum=MIN_RETRY_AFTER_SEC)
            if isinstance(trigger, Always):
                raise ValueError(f"{where}: retry_after needs a when: to know whether the task took effect")

        targets = automation_config.mapping(entry['targets'], f"{where}: targets",
                                            optional=('organization', 'groups', 'devices'))
        organization = automation_config.boolean(targets.get('organization', False),
                                                 f"{where}: targets: organization")
        group_ids = (automation_config.ids(targets['groups'], f"{where}: targets: groups")
                     if 'groups' in targets else frozenset())
        device_ids = (automation_config.ids(targets['devices'], f"{where}: targets: devices")
                      if 'devices' in targets else frozenset())
        if organization and (group_ids or device_ids):
            raise ValueError(f"{where}: targets: organization: true already covers every device; "
                             f"leave out groups and devices")
        if not (organization or group_ids or device_ids):
            raise ValueError(f"{where}: targets: give organization: true, groups or devices")

        if enabled:
            automations.append(Automation(
                name=name,
                trigger=trigger,
                task=task,
                organization=organization,
                group_ids=group_ids,
                device_ids=device_ids,
                retry_after=retry_after,
            ))

    if not automations:
        raise ValueError(f"{path}: every automation is disabled")

    return interval, automations


def check_can_loop(automations):
    """Raise if an automation only makes sense with --once.

    One without `when:` holds for every device all the time, so in a long-running run it would act once on each
    device, the first time it was seen online, and never again. With --once from a scheduler, each run acts on every
    targeted device, which is what an automation without a trigger is for.
    """
    unscheduled = [automation.name for automation in automations if isinstance(automation.trigger, Always)]
    if unscheduled:
        names = ', '.join(f"'{name}'" for name in unscheduled)
        raise ValueError(f"automation {names} has no when:, so a long-running run would act on each device only "
                         f"once, the first time it was seen online. Run the file with --once from a scheduler "
                         f"such as cron or CI, so each run acts on every targeted device.")


def check_groups_exist(automations, groups):
    """Raise if an automation names a group the organization does not have."""
    known = {group['id'] for group in groups}
    for automation in automations:
        missing = sorted(automation.group_ids - known)
        if missing:
            raise ValueError(f"automation '{automation.name}': group(s) not found in this organization: "
                             f"{', '.join(missing)}")


# --- Engine ------------------------------------------------------------------------------------------------------

def _error_message(error):
    response = getattr(error, 'response', None)
    if response is not None:
        try:
            body = response.json()
        except ValueError:
            body = None
        message = body.get('message') if isinstance(body, dict) else None
        return f"{response.status_code} {message}" if message else f"HTTP {response.status_code}"
    return str(error)


def _describe_device(device):
    name = device.get('name') or device['id']
    serial = device.get('serialNumber')
    return f"{name} ({serial})" if serial and serial != name else name


@dataclass
class _DeviceState:
    """What the engine knows about one automation on one device."""
    occurrence: str = None      # the trigger's occurrence key at the last check, None when it didn't hold
    attempts: int = 0           # attempts at the task in this occurrence
    attempted_at: float = None  # clock time of the last attempt
    retryable: bool = False     # whether the last attempt's outcome is worth trying again

    def reset(self, occurrence=None):
        self.occurrence = occurrence
        self.attempts = 0
        self.attempted_at = None
        self.retryable = False

    def can_retry(self, retry_after, now):
        return (retry_after is not None and self.retryable and self.attempted_at is not None
                and now - self.attempted_at >= retry_after)


class AutomationEngine:
    """Decides from successive device lists when each automation fires, and fires it.

    For each automation and device the engine remembers the trigger's occurrence key from the last check, and fires
    when a check finds an occurrence different from it: a device that has just opened the app, say, or one already in
    it at the first check. Without retry_after it does not fire again for the same occurrence.

    With retry_after, a device still in the same occurrence that long after the last attempt gets the task again:
    the API can accept a launch that a headset still booting never acts on. Retries follow a task that was done,
    failed (a connection error or a 5xx) or skipped for the per-device limit. A task the API refused (a 4xx, such as
    a launch in ArborXR Kiosk Mode) is not retried, since it would be refused again.

    Offline devices are left out and keep their state: everything the device list says about them is whatever they
    last reported.
    """

    def __init__(self, automations, devices_service, dry_run=False, log=print, clock=time.monotonic):
        self.automations = automations
        self.devices_service = devices_service
        self.dry_run = dry_run
        self._log = log
        self._clock = clock
        self._states = {}                     # (automation name, device ID) -> _DeviceState
        self._actions = defaultdict(deque)    # device ID -> clock times of tasks done on it
        self._checked_device_ids = False

    def run(self, interval_sec, once=False, sleep=time.sleep):
        """Check every interval until interrupted, or once.

        A failure to list devices is logged and the next check tries again; only a rejected token (401) or a
        token without permission to view devices (403) stops the run.
        """
        if not once:
            check_can_loop(self.automations)

        while True:
            started = self._clock()
            try:
                devices = self.devices_service.get_all_devices(per_page=DEVICE_PAGE_SIZE)
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code in (401, 403):
                    raise
                self._log(f"Could not list devices, trying again at the next check: {_error_message(e)}")
            except requests.RequestException as e:
                self._log(f"Could not list devices, trying again at the next check: {e}")
            else:
                self.check(devices)

            if once:
                return
            sleep(max(0.0, interval_sec - (self._clock() - started)))

    def check(self, devices):
        """Evaluate every automation against one device list. Returns the number of tasks done."""
        if not self._checked_device_ids:
            self._warn_about_missing_devices(devices)
            self._checked_device_ids = True

        done = 0
        for automation in self.automations:
            for device in devices:
                if not device.get('isOnline') or not automation.applies_to(device):
                    continue

                state = self._states.setdefault((automation.name, device['id']), _DeviceState())
                current = automation.trigger.occurrence(device)

                if current is None:
                    state.reset()
                elif current != state.occurrence:
                    state.reset(occurrence=current)
                    done += self._attempt(automation, device, state)
                elif state.can_retry(automation.retry_after, self._clock()):
                    done += self._attempt(automation, device, state)

        return done

    def _attempt(self, automation, device, state):
        """Do the automation's task on the device and record the attempt in its state. Returns 1 if it was done."""
        state.attempts += 1
        state.attempted_at = self._clock()
        done, state.retryable = self._fire(automation, device, state.attempts)
        return done

    def _fire(self, automation, device, attempt=1):
        """Returns (1 if the task was done else 0, whether trying again could help)."""
        what_happened = automation.trigger.explain(device)
        label = f"[{automation.name}] {_describe_device(device)}"
        if what_happened:
            label += f" {what_happened}"
        label += f"; {automation.task.describe()}"
        if attempt > 1:
            label += f" (attempt {attempt})"

        if self._is_rate_limited(device['id']):
            self._log(f"{label}: skipped, automations already acted on this device {DEVICE_ACTION_LIMIT} times "
                      f"in the last {DEVICE_ACTION_WINDOW_SEC // 60} minutes")
            return 0, True

        if self.dry_run:
            self._log(f"{label}: skipped (dry run)")
            return 0, True

        try:
            automation.task.run(self.devices_service, device)
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status is not None and status < 500:
                self._log(f"{label}: refused: {_error_message(e)}")
                return 0, False
            self._log(f"{label}: failed: {_error_message(e)}")
            return 0, True
        except requests.RequestException as e:
            self._log(f"{label}: failed: {e}")
            return 0, True

        self._actions[device['id']].append(self._clock())
        self._log(f"{label}: done")
        return 1, True

    def _is_rate_limited(self, device_id):
        actions = self._actions[device_id]
        window_start = self._clock() - DEVICE_ACTION_WINDOW_SEC
        while actions and actions[0] <= window_start:
            actions.popleft()
        return len(actions) >= DEVICE_ACTION_LIMIT

    def _warn_about_missing_devices(self, devices):
        known = {device['id'] for device in devices}
        for automation in self.automations:
            missing = sorted(automation.device_ids - known)
            if missing:
                self._log(f"[{automation.name}] Warning: not among the organization's active devices, "
                          f"so never matched: {', '.join(missing)}")


# --- Command -----------------------------------------------------------------------------------------------------

def _log(message):
    print(f"{datetime.now().astimezone():%Y-%m-%d %H:%M:%S}  {message}", flush=True)


class CommandHandler:
    def __init__(self, args):
        self.args = args

    def run(self):
        if self.args.automations_command == Commands.RUN.value:
            interval, automations = load_config(self.args.config)
            if self.args.interval is not None:
                interval = validate_interval(self.args.interval, "--interval")
            if not self.args.once:
                check_can_loop(automations)

            if any(automation.group_ids for automation in automations):
                check_groups_exist(automations, GroupsService(self.args.url, self.args.token).get_all_groups())

            engine = AutomationEngine(
                automations,
                DevicesService(self.args.url, self.args.token),
                dry_run=self.args.dry_run,
                log=_log,
            )

            if not self.args.silent:
                mode = " (dry run: nothing is done)" if self.args.dry_run else ""
                when = "once" if self.args.once else f"every {interval} seconds until stopped with Ctrl+C"
                _log(f"Running {_count(len(automations), 'automation')}, checking {when}{mode}")
                for automation in automations:
                    _log(f"  {automation.name}: {automation.describe()}")

            try:
                engine.run(interval, once=self.args.once)
            except KeyboardInterrupt:
                _log("Stopped.")
