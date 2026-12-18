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

import sys
import textwrap
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

import requests
import yaml

from abxr import automation_config
from abxr.automation_tasks import TASKS, TaskContext
from abxr.automation_triggers import TRIGGERS, AllOf, Always, Trigger
from abxr.devices import DevicesService
from abxr.groups import GroupsService


class Commands(Enum):
    RUN = "run"
    VALIDATE = "validate"
    REFERENCE = "reference"


DEFAULT_INTERVAL_SEC = 15
MIN_INTERVAL_SEC = 5
DEVICE_PAGE_SIZE = 100
MIN_RETRY_AFTER_SEC = 15

# A device automations have acted on this often recently is left alone, so two automations cannot chase each
# other. These are the defaults; `device_limit:` in a file changes them.
DEVICE_ACTION_LIMIT = 5
DEVICE_ACTION_WINDOW_SEC = 10 * 60


@dataclass(frozen=True)
class Automation:
    name: str
    trigger: Trigger
    tasks: tuple
    organization: bool = False
    group_ids: frozenset = frozenset()
    device_ids: frozenset = frozenset()
    retry_after: int = None

    def applies_to(self, device):
        if self.organization or device['id'] in self.device_ids:
            return True
        return not self.group_ids.isdisjoint(_group_chain(device.get('group')))

    @property
    def checks_offline_devices(self):
        """Whether offline devices are checked: when the trigger reads only what the server records and no task
        needs the headset to carry it out. Otherwise an offline device waits until it's back online."""
        return self.trigger.counts_offline and not any(task.needs_device for task in self.tasks)

    def named_group_ids(self):
        """Every group the automation names: the groups it targets and the groups its tasks name."""
        return self.group_ids.union(*(task.group_ids() for task in self.tasks))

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
        action = f"{' then '.join(task.describe() for task in self.tasks)} on {scope}"
        when = self.trigger.describe()
        if not when:
            return f"{action}, every run"
        retry = f", trying again every {self.retry_after} seconds while it still holds" if self.retry_after else ""
        return f"when {when}, {action}{retry}"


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

@dataclass(frozen=True)
class AutomationsFile:
    """An automations file, read and checked."""
    interval: int
    automations: list
    action_limit: int = DEVICE_ACTION_LIMIT
    action_window_sec: int = DEVICE_ACTION_WINDOW_SEC
    disabled: tuple = ()   # names of the automations turned off with enabled: false


def validate_interval(value, where):
    return automation_config.whole_number(value, where, minimum=MIN_INTERVAL_SEC)


class ConfigError(ValueError):
    """Every problem found in an automations file. With one, the message is that problem; with several, a list."""

    def __init__(self, path, problems):
        self.path = path
        self.problems = list(problems)
        if len(self.problems) == 1:
            message = self.problems[0]
        else:
            items = "\n".join(f"  - {self.without_path(problem)}" for problem in self.problems)
            message = f"{path}: {len(self.problems)} problems:\n{items}"
        super().__init__(message)

    def without_path(self, problem):
        prefix = f"{self.path}: "
        return problem[len(prefix):] if problem.startswith(prefix) else problem


class _Problems:
    """Collects the problems found while reading a file, so one run of a check reports all of them."""

    def __init__(self):
        self.found = []

    def check(self, read, default=None):
        """Return read(), or default after noting its ValueError."""
        try:
            return read()
        except ValueError as e:
            self.found.append(str(e))
            return default

    def add(self, problem):
        self.found.append(problem)


def load_config(path):
    """Read and check an automations file.

    Returns an AutomationsFile with the enabled automations. Raises ConfigError listing every problem found, each
    naming its place in the file, so a typo stops the run instead of quietly matching nothing.
    """
    try:
        with open(path) as f:
            config = yaml.safe_load(f)
    except OSError as e:
        raise ConfigError(path, [f"{path}: {e.strerror}"])
    except yaml.YAMLError as e:
        raise ConfigError(path, [f"{path}: not valid YAML: {e}"])

    problems = _Problems()
    if not isinstance(config, dict):
        raise ConfigError(path, [f"{path}: expected a mapping"])
    problems.check(lambda: automation_config.mapping(config, path, required=('automations',),
                                                     optional=('interval', 'device_limit')))

    interval = problems.check(lambda: validate_interval(config.get('interval', DEFAULT_INTERVAL_SEC),
                                                        f"{path}: interval"), DEFAULT_INTERVAL_SEC)
    device_limit = problems.check(lambda: automation_config.mapping(config.get('device_limit', {}),
                                                                    f"{path}: device_limit",
                                                                    optional=('actions', 'minutes')), {})
    action_limit = problems.check(lambda: automation_config.whole_number(
        device_limit.get('actions', DEVICE_ACTION_LIMIT), f"{path}: device_limit: actions", minimum=1),
        DEVICE_ACTION_LIMIT)
    window_minutes = problems.check(lambda: automation_config.whole_number(
        device_limit.get('minutes', DEVICE_ACTION_WINDOW_SEC // 60), f"{path}: device_limit: minutes", minimum=1),
        DEVICE_ACTION_WINDOW_SEC // 60)

    entries = config.get('automations')
    if not isinstance(entries, list) or not entries:
        if 'automations' in config:
            problems.add(f"{path}: automations: expected a non-empty list")
        raise ConfigError(path, problems.found)

    automations = []
    disabled = []
    names = set()
    for number, entry in enumerate(entries, start=1):
        automation, enabled = _load_automation(entry, number, path, names, problems)
        if automation is not None:
            (automations if enabled else disabled).append(automation)

    if not problems.found and not automations:
        problems.add(f"{path}: every automation is disabled")
    if problems.found:
        raise ConfigError(path, problems.found)

    return AutomationsFile(interval=interval, automations=automations, action_limit=action_limit,
                           action_window_sec=window_minutes * 60,
                           disabled=tuple(automation.name for automation in disabled))


def _load_automation(entry, number, path, names, problems):
    """Check one automation, noting every problem with it. Returns (the Automation or None, whether enabled)."""
    where = f"{path}: automation {number}"
    if not isinstance(entry, dict):
        problems.add(f"{where}: expected a mapping")
        return None, False
    if isinstance(entry.get('name'), str) and entry['name'].strip():
        where = f"{path}: automation '{entry['name'].strip()}'"

    found_before = len(problems.found)
    problems.check(lambda: automation_config.mapping(entry, where, required=('name', 'then', 'targets'),
                                                     optional=('enabled', 'when', 'retry_after')))

    name = None
    if 'name' in entry:
        name = problems.check(lambda: automation_config.text(entry['name'], f"{where}: name"))
        if name is not None:
            if name in names:
                problems.add(f"{where}: another automation has the same name")
            names.add(name)

    enabled = problems.check(lambda: automation_config.boolean(entry.get('enabled', True), f"{where}: enabled"), True)

    trigger = None
    if 'when' not in entry:
        trigger = Always()
    elif entry['when'] is None:
        problems.add(f"{where}: when: is empty; to act on every targeted device, leave when: out")
    else:
        triggers = problems.check(lambda: automation_config.all_of(entry['when'], TRIGGERS, f"{where}: when",
                                                                   "trigger"))
        if triggers:
            trigger = triggers[0] if len(triggers) == 1 else AllOf(tuple(triggers))

    tasks = problems.check(lambda: _load_tasks(entry['then'], f"{where}: then")) if 'then' in entry else None

    retry_after = None
    if 'retry_after' in entry:
        retry_after = problems.check(lambda: automation_config.whole_number(
            entry['retry_after'], f"{where}: retry_after", minimum=MIN_RETRY_AFTER_SEC))
        if isinstance(trigger, Always):
            problems.add(f"{where}: retry_after needs a when: to know whether the task took effect")

    targets = problems.check(lambda: _load_targets(entry['targets'], f"{where}: targets")) \
        if 'targets' in entry else None

    if len(problems.found) > found_before:
        return None, enabled
    organization, group_ids, device_ids = targets
    return Automation(name=name, trigger=trigger, tasks=tasks, organization=organization, group_ids=group_ids,
                      device_ids=device_ids, retry_after=retry_after), enabled


def _load_tasks(then, where):
    if isinstance(then, list):
        if not then:
            raise ValueError(f"{where}: expected a task, or a list of tasks")
        return tuple(automation_config.one_of(item, TASKS, f"{where}: task {number}", "task")
                     for number, item in enumerate(then, start=1))
    return (automation_config.one_of(then, TASKS, where, "task"),)


def _load_targets(targets, where):
    """Returns (organization, group IDs, device IDs)."""
    targets = automation_config.mapping(targets, where, optional=('organization', 'groups', 'devices'))
    organization = automation_config.boolean(targets.get('organization', False), f"{where}: organization")
    group_ids = automation_config.ids(targets['groups'], f"{where}: groups") if 'groups' in targets else frozenset()
    device_ids = automation_config.ids(targets['devices'], f"{where}: devices") if 'devices' in targets else frozenset()
    if organization and (group_ids or device_ids):
        raise ValueError(f"{where}: organization: true already covers every device; leave out groups and devices")
    if not (organization or group_ids or device_ids):
        raise ValueError(f"{where}: give organization: true, groups or devices")
    return organization, group_ids, device_ids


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


def missing_groups(automations, groups):
    """A problem for each automation that targets groups the organization doesn't have, and for each task that names
    a group the organization doesn't have or hasn't configured (the API only puts devices in configured groups)."""
    known = {group['id']: group for group in groups}
    problems = []
    for automation in automations:
        missing = sorted(automation.group_ids - set(known))
        if missing:
            problems.append(f"automation '{automation.name}': group(s) not found in this organization: "
                            f"{', '.join(missing)}")
        for task in automation.tasks:
            for group_id in sorted(task.group_ids()):
                group = known.get(group_id)
                if group is None:
                    problems.append(f"automation '{automation.name}': {task.key}: group not found in this "
                                    f"organization: {group_id}")
                elif group.get('isConfigured') is False:
                    name = f" ({group['name']})" if group.get('name') else ""
                    problems.append(f"automation '{automation.name}': {task.key}: group {group_id}{name} isn't "
                                    f"configured yet, and the API only puts devices in configured groups; configure "
                                    f"it in the portal first")
    return problems


def names_groups(automations):
    """Whether any automation names a group, as a target or in a task, so the groups need checking."""
    return any(automation.named_group_ids() for automation in automations)


def check_groups_exist(automations, groups):
    """Raise if an automation names a group the organization does not have, or one a task can't use."""
    problems = missing_groups(automations, groups)
    if problems:
        raise ValueError("\n".join(problems))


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

    An automation's tasks are done in order, stopping at the first that is refused or fails; the device's limit
    counts each firing that did anything once.

    Offline devices are left out and keep their state: everything the device list says about them is whatever they
    last reported. Triggers about being connected (resets_when_offline, such as comes_online) are the exception:
    going offline ends their occurrence. Triggers that read only what the server records (counts_offline, such as
    enrolled_within_minutes) check offline devices like online ones, as long as no task needs the headset to carry
    it out (needs_device, such as a reboot, whose command would expire before a sleeping headset saw it).
    """

    def __init__(self, automations, devices_service, dry_run=False, log=print, clock=time.monotonic,
                 action_limit=DEVICE_ACTION_LIMIT, action_window_sec=DEVICE_ACTION_WINDOW_SEC):
        self.automations = automations
        self.devices_service = devices_service
        self.dry_run = dry_run
        self.action_limit = action_limit
        self.action_window_sec = action_window_sec
        self._log = log
        self._clock = clock
        self._states = {}                     # (automation name, device ID) -> _DeviceState
        self._actions = defaultdict(deque)    # device ID -> clock times of firings that did something on it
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
        """Evaluate every automation against one device list. Returns how many firings did something."""
        if not self._checked_device_ids:
            self._warn_about_missing_devices(devices)
            self._checked_device_ids = True

        done = 0
        for automation in self.automations:
            for device in devices:
                if not automation.applies_to(device):
                    continue
                if not device.get('isOnline') and not automation.checks_offline_devices:
                    if automation.trigger.resets_when_offline and (automation.name, device['id']) in self._states:
                        self._states[(automation.name, device['id'])].reset()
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
        """Do the automation's tasks on the device and record the attempt in its state. Returns 1 if any was done."""
        state.attempts += 1
        state.attempted_at = self._clock()
        done, state.retryable = self._fire(automation, device, state.attempts)
        return done

    def _fire(self, automation, device, attempt=1):
        """Do the automation's tasks in order, stopping at the first that is refused or fails.

        Returns (1 if any task was done else 0, whether trying again could help). When every task had nothing to do,
        such as moving a device to the group it's already in, trying again can't help either.
        """
        what_happened = automation.trigger.explain(device)
        prefix = f"[{automation.name}] {_describe_device(device)}"
        if what_happened:
            prefix += f" {what_happened}"
        suffix = f" (attempt {attempt})" if attempt > 1 else ""

        if self._is_rate_limited(device['id']):
            tasks = " then ".join(task.describe() for task in automation.tasks)
            self._log(f"{prefix}; {tasks}{suffix}: skipped, automations already acted on this device "
                      f"{_count(self.action_limit, 'time')} in the last "
                      f"{_count(self.action_window_sec // 60, 'minute')}")
            return 0, True

        context = TaskContext(self.devices_service, device, automation.name, what_happened)
        done = 0
        nothing_to_do_count = 0
        for index, task in enumerate(automation.tasks):
            label = f"{prefix}; {task.describe()}{suffix}"
            if self.dry_run:
                self._log(f"{label}: skipped (dry run)")
                continue

            try:
                nothing_to_do = task.run(context)
            except requests.RequestException as e:
                status = getattr(getattr(e, 'response', None), 'status_code', None)
                refused = isinstance(e, requests.HTTPError) and status is not None and status < 500
                message = _error_message(e) if isinstance(e, requests.HTTPError) else str(e)
                self._log(f"{label}: {'refused' if refused else 'failed'}: {message}")
                for later in automation.tasks[index + 1:]:
                    self._log(f"{prefix}; {later.describe()}{suffix}: not done, a task before it didn't succeed")
                return self._record(device, done), not refused

            if nothing_to_do:
                nothing_to_do_count += 1
                self._log(f"{label}: nothing to do, {nothing_to_do}")
                continue
            done += 1
            self._log(f"{label}: done")

        return self._record(device, done), nothing_to_do_count < len(automation.tasks)

    def _record(self, device, done):
        """Count a firing that did anything toward the device's limit. Returns 1 if it did."""
        if not done:
            return 0
        self._actions[device['id']].append(self._clock())
        return 1

    def _is_rate_limited(self, device_id):
        actions = self._actions[device_id]
        window_start = self._clock() - self.action_window_sec
        while actions and actions[0] <= window_start:
            actions.popleft()
        return len(actions) >= self.action_limit

    def _warn_about_missing_devices(self, devices):
        known = {device['id'] for device in devices}
        for automation in self.automations:
            missing = sorted(automation.device_ids - known)
            if missing:
                self._log(f"[{automation.name}] Warning: not among the organization's active devices, "
                          f"so never matched: {', '.join(missing)}")


# --- Reference -----------------------------------------------------------------------------------------------------

_FILE_REFERENCE = [
    ("interval: 15", "Seconds between checks in a long-running run. Default 15, at least 5."),
    ("device_limit: {actions: 5, minutes: 10}",
     "Act on any one device at most this often; a firing counts once however many tasks it does. "
     "Default 5 in 10 minutes."),
    ("automations:", "The list of automations. Each one has:"),
    ("  - name: Battery alert", "Unique; shown in the log."),
    ("    enabled: false", "Optional. Turns the automation off."),
    ("    when: {battery_below: 20}",
     "Optional. One or more triggers (below), which must all hold. Without when:, the tasks are done on every "
     "targeted device each run, which needs --once."),
    ("    then: {reboot: true}", "One task (below), or a list of them done in order: [{...}, {...}]."),
    ("    retry_after: 60",
     "Optional. Do the tasks again if the trigger still holds this many seconds later (at least 15)."),
    ("    targets: {groups: [<group id>]}",
     "organization: true, or groups (each with its subgroups) and/or devices, by ID."),
]


def _reference_rows(rows, key_width, width=110):
    lines = []
    for key, text in rows:
        wrapped = textwrap.wrap(text, width=width - key_width - 4)
        if len(key) > key_width:
            lines.append(f"  {key}")
            lines.extend(f"  {'':{key_width}}  {line}" for line in wrapped)
        else:
            lines.append(f"  {key:{key_width}}  {wrapped[0]}")
            lines.extend(f"  {'':{key_width}}  {line}" for line in wrapped[1:])
    return lines


def reference_text():
    """What an automations file can contain, built from the registered triggers and tasks."""
    lines = ["An automations file is YAML. Check one with: abxr-cli automations validate <file>", "", "FILE"]
    lines += _reference_rows(_FILE_REFERENCE, key_width=35)
    key_width = max(len(key) for key in list(TRIGGERS) + list(TASKS))
    for title, part, registry in (("TRIGGERS (when:)", "when", TRIGGERS), ("TASKS (then:)", "then", TASKS)):
        lines += ["", title]
        for key in sorted(registry):
            cls = registry[key]
            lines += _reference_rows([(key, cls.summary)], key_width=key_width)
            lines.append(f"  {'':{key_width}}  {part}: {{{cls.example}}}")
    return "\n".join(lines)


# --- Command -----------------------------------------------------------------------------------------------------

def _log(message):
    print(f"{datetime.now().astimezone():%Y-%m-%d %H:%M:%S}  {message}", flush=True)


class CommandHandler:
    def __init__(self, args):
        self.args = args

    def run(self):
        if self.args.automations_command == Commands.RUN.value:
            config = load_config(self.args.config)
            interval, automations = config.interval, config.automations
            if self.args.interval is not None:
                interval = validate_interval(self.args.interval, "--interval")
            if not self.args.once:
                check_can_loop(automations)

            if names_groups(automations):
                check_groups_exist(automations, GroupsService(self.args.url, self.args.token).get_all_groups())

            engine = AutomationEngine(
                automations,
                DevicesService(self.args.url, self.args.token),
                dry_run=self.args.dry_run,
                log=_log,
                action_limit=config.action_limit,
                action_window_sec=config.action_window_sec,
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

        elif self.args.automations_command == Commands.VALIDATE.value:
            self.validate()

        elif self.args.automations_command == Commands.REFERENCE.value:
            print(reference_text())

    def validate(self):
        """Check a file without running it: print every problem and exit 1, or summarize what it will do."""
        path = self.args.config
        try:
            config = load_config(path)
        except ConfigError as e:
            print(f"{path}: {_count(len(e.problems), 'problem')}")
            for problem in e.problems:
                print(f"  - {e.without_path(problem)}")
            sys.exit(1)

        checks_groups = names_groups(config.automations)
        if self.args.check_groups and checks_groups:
            groups = GroupsService(self.args.url, self.args.token).get_all_groups()
            problems = missing_groups(config.automations, groups)
            if problems:
                print(f"{path}: {_count(len(problems), 'problem')}")
                for problem in problems:
                    print(f"  - {problem}")
                sys.exit(1)

        print(f"{path} is valid: {_count(len(config.automations), 'automation')}, checked every "
              f"{config.interval} seconds when running long")
        for automation in config.automations:
            note = " (only with --once)" if isinstance(automation.trigger, Always) else ""
            print(f"  {automation.name}: {automation.describe()}{note}")
        if config.disabled:
            print(f"Turned off with enabled: false: {', '.join(config.disabled)}")
        if (config.action_limit, config.action_window_sec) != (DEVICE_ACTION_LIMIT, DEVICE_ACTION_WINDOW_SEC):
            print(f"Device limit: {_count(config.action_limit, 'action')} per device in "
                  f"{_count(config.action_window_sec // 60, 'minute')}")
        if checks_groups and not self.args.check_groups:
            print("Group IDs weren't checked against your organization; add --check-groups (needs an API token).")
