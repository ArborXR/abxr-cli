#!/usr/bin/env python3
#
# Copyright (c) 2024-2025 ABXR Labs, Inc.
# Released under the MIT License. See LICENSE file for details.
#

"""Automation tasks: what goes under `then:` in an automations file.

A task does one thing for one device, usually through the v3 API. It raises the requests exception when the
request is refused or fails; the engine logs it and moves on. `then:` can also be a list of tasks, done in order.

To add a task:

    @task("launch_video")                   # the key under `then:`
    @dataclass(frozen=True)
    class LaunchVideo(Task):
        summary = "Launches a video, by ID."                       # for `automations reference`
        example = "launch_video: <video id>"                       # checked by the tests
        video_id: str

        @classmethod
        def from_config(cls, value, options, where):
            return cls(video_id=automation_config.text(value, f"{where}: {cls.key}"))

        def run(self, context):
            context.devices_service.launch_video(context.device['id'], self.video_id)   # a DevicesService method

        def describe(self):                  # for the startup summary and the log
            return f"launch video {self.video_id}"

`summary` and `example` show it in `abxr-cli automations reference`; the tests load every example. Options a
task accepts besides its own key go in `options` and arrive in `from_config`, as `quit_current_app` does
for `launch_app`. A task that finds nothing to do for a device returns a short reason instead of None, which the log
shows in place of "done", as `move_to_group` does for a device already in the group. A task that names groups
returns their IDs from `group_ids()`, so the command checks them before it runs. A task that only changes what the
server holds about the device (its group, tags, release channels), or doesn't touch it at all, sets
`needs_device = False`, so triggers that count offline devices can use it on them. Add tests in
tests/test_automations.py and a line for it in the README's automations section.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlparse

from abxr import automation_config
from abxr.api_service import _build_client


TASKS = {}

WEBHOOK_TIMEOUT_SEC = 10


def task(key):
    """Register a task class under its `then:` key."""
    def register(cls):
        cls.key = key
        TASKS[key] = cls
        return cls
    return register


@dataclass(frozen=True)
class TaskContext:
    """What a task gets to work with: the API, the device (as the device list returns it), the automation's name
    and what happened to the device, as its trigger explains it (None without a `when:`)."""
    devices_service: object
    device: dict
    automation_name: str
    what_happened: str = None


class Task:
    key = None
    options = ()
    summary = None   # one line for `automations reference`
    example = None   # the task as it's written under then:, for `automations reference`
    # Whether the headset has to carry the task out, as it does a launch or a reboot. The portal sends those as
    # commands that expire within minutes (a reboot after 2), so they're only sent to online devices.
    needs_device = True

    @classmethod
    def from_config(cls, value, options, where):
        """Build the task from its value in the file and any options, raising ValueError if they're invalid.

        `where` is the place of the `then:` mapping in the file, for error messages."""
        raise NotImplementedError

    def run(self, context):
        """Do the task for context.device, raising the requests exception if it's refused or fails.

        Returns None when the task was done, or a short reason when there was nothing to do, such as
        'already in the group'."""
        raise NotImplementedError

    def describe(self):
        """The task as a phrase, such as 'launch com.acme.companion'."""
        raise NotImplementedError

    def group_ids(self):
        """IDs of the groups the task names, which the command checks against the organization before running."""
        return frozenset()


def _true_only(value, where):
    if automation_config.boolean(value, where) is not True:
        raise ValueError(f"{where}: expected true (to turn the automation off, set enabled: false)")
    return True


def _names(value, where):
    """One name, or a non-empty list of them."""
    if isinstance(value, list):
        if not value:
            raise ValueError(f"{where}: expected a name or a non-empty list of names")
        return tuple(automation_config.text(v, where) for v in value)
    return (automation_config.text(value, where),)


@task("launch_app")
@dataclass(frozen=True)
class LaunchApp(Task):
    """Launches an app by package name. The API refuses in ArborXR Kiosk Mode."""
    summary = ("Launches an app by package name. quit_current_app: true closes the current app first. Refused in "
               "ArborXR Kiosk Mode.")
    example = "launch_app: com.acme.companion, quit_current_app: true"
    options = ("quit_current_app",)

    package: str
    quit_current_app: bool = False

    @classmethod
    def from_config(cls, value, options, where):
        return cls(
            package=automation_config.text(value, f"{where}: {cls.key}"),
            quit_current_app=automation_config.boolean(
                options.get("quit_current_app", False), f"{where}: quit_current_app"),
        )

    def run(self, context):
        context.devices_service.launch_package(context.device['id'], self.package, self.quit_current_app)

    def describe(self):
        return f"launch {self.package}" + (", closing the current app" if self.quit_current_app else "")


@task("clear_app_data")
@dataclass(frozen=True)
class ClearAppData(Task):
    """Clears an app's data, by package name. Needs the organization's Wipe App Data feature."""
    summary = "Clears an app's data, by package name. Needs the organization's Wipe App Data feature."
    example = "clear_app_data: com.acme.trainer"
    package: str

    @classmethod
    def from_config(cls, value, options, where):
        return cls(package=automation_config.text(value, f"{where}: {cls.key}"))

    def run(self, context):
        context.devices_service.clear_package_data(context.device['id'], self.package)

    def describe(self):
        return f"clear the data of {self.package}"


@task("reboot")
@dataclass(frozen=True)
class Reboot(Task):
    """Reboots the device. Written `reboot: true`."""
    summary = "Reboots the device."
    example = "reboot: true"

    @classmethod
    def from_config(cls, value, options, where):
        _true_only(value, f"{where}: {cls.key}")
        return cls()

    def run(self, context):
        context.devices_service.reboot_device(context.device['id'])

    def describe(self):
        return "reboot"


@task("shutdown")
@dataclass(frozen=True)
class Shutdown(Task):
    """Shuts the device down. Written `shutdown: true`."""
    summary = "Shuts the device down."
    example = "shutdown: true"

    @classmethod
    def from_config(cls, value, options, where):
        _true_only(value, f"{where}: {cls.key}")
        return cls()

    def run(self, context):
        context.devices_service.shutdown_device(context.device['id'])

    def describe(self):
        return "shut down"


@task("add_tags")
@dataclass(frozen=True)
class AddTags(Task):
    """Adds tags, by name, to the device. Written `add_tags: name` or `add_tags: [name, ...]`."""
    summary = "Adds tags, by name: one, or a list."
    example = "add_tags: [Room 4, Checked]"
    needs_device = False
    tags: tuple

    @classmethod
    def from_config(cls, value, options, where):
        return cls(tags=_names(value, f"{where}: {cls.key}"))

    def run(self, context):
        context.devices_service.attach_tags_to_device(context.device['id'], list(self.tags))

    def describe(self):
        return f"add the tag{'s' if len(self.tags) > 1 else ''} {', '.join(self.tags)}"


@task("remove_tags")
@dataclass(frozen=True)
class RemoveTags(Task):
    """Removes tags, by name, from the device. Written `remove_tags: name` or `remove_tags: [name, ...]`."""
    summary = "Removes tags, by name: one, or a list."
    example = "remove_tags: Needs reboot"
    needs_device = False
    tags: tuple

    @classmethod
    def from_config(cls, value, options, where):
        return cls(tags=_names(value, f"{where}: {cls.key}"))

    def run(self, context):
        context.devices_service.detach_tags_from_device(context.device['id'], list(self.tags))

    def describe(self):
        return f"remove the tag{'s' if len(self.tags) > 1 else ''} {', '.join(self.tags)}"


@task("add_release_channel")
@dataclass(frozen=True)
class AddReleaseChannel(Task):
    """Adds a release channel, by ID, to the device, so its app version is installed."""
    summary = "Adds a release channel, by ID, so its app version is installed."
    example = "add_release_channel: 9451f229-1833-4327-a708-e8a2a5c8d377"
    needs_device = False
    release_channel_id: str

    @classmethod
    def from_config(cls, value, options, where):
        return cls(release_channel_id=automation_config.text(value, f"{where}: {cls.key}"))

    def run(self, context):
        context.devices_service.add_release_channel_to_device(context.device['id'], self.release_channel_id)

    def describe(self):
        return f"add release channel {self.release_channel_id}"


@task("remove_release_channel")
@dataclass(frozen=True)
class RemoveReleaseChannel(Task):
    """Removes a release channel, by ID, from the device."""
    summary = "Removes a release channel, by ID."
    example = "remove_release_channel: 9451f229-1833-4327-a708-e8a2a5c8d377"
    needs_device = False
    release_channel_id: str

    @classmethod
    def from_config(cls, value, options, where):
        return cls(release_channel_id=automation_config.text(value, f"{where}: {cls.key}"))

    def run(self, context):
        context.devices_service.remove_release_channel_from_device(context.device['id'], self.release_channel_id)

    def describe(self):
        return f"remove release channel {self.release_channel_id}"


@task("move_to_group")
@dataclass(frozen=True)
class MoveToGroup(Task):
    """Moves the device to a group, by ID. Only the group is changed: the device keeps its name and tags, and gets
    the new group's configuration. A device already in the group is left alone.

    The API only moves devices into a configured group of the same organization; the command checks both before it
    runs.
    """
    summary = ("Moves the device to a group, by ID. The device keeps its name and tags; one already in the group is "
               "left alone. The group must be configured.")
    example = "move_to_group: 3f2c1a8e-5b7d-4e19-9c60-2a8d4f1b7e35"
    needs_device = False
    group_id: str

    @classmethod
    def from_config(cls, value, options, where):
        return cls(group_id=automation_config.text(value, f"{where}: {cls.key}"))

    def run(self, context):
        current = context.device.get('group') or {}
        if current.get('id') == self.group_id:
            return f"already in {current.get('name') or 'the group'}"
        context.devices_service.move_device_to_group(context.device['id'], self.group_id)
        return None

    def describe(self):
        return f"move to group {self.group_id}"

    def group_ids(self):
        return frozenset((self.group_id,))


_webhook_session = None


def _webhook_client():
    """An HTTP session for webhooks, with the same retries as API calls but none of their headers: the ArborXR
    token must never be sent to a webhook."""
    global _webhook_session
    if _webhook_session is None:
        _webhook_session = _build_client()
    return _webhook_session


@task("webhook")
@dataclass(frozen=True)
class Webhook(Task):
    """POSTs JSON about the device and what happened to a URL, such as a Slack incoming webhook.

    The JSON has a one-line `text` summary (the field Slack displays), plus `automation`, `event`, `device` (id,
    name, serialNumber and group) and `occurredAt`. Webhook URLs usually contain a secret, so only the host is
    ever logged.
    """
    summary = ("POSTs JSON about the device and what happened to a URL, such as a Slack incoming webhook. The ArborXR "
               "token is never sent, and only the host is logged.")
    example = "webhook: 'https://hooks.slack.com/services/T000/B000/XXXX'"
    needs_device = False
    url: str

    @classmethod
    def from_config(cls, value, options, where):
        url = automation_config.text(value, f"{where}: {cls.key}")
        parsed = urlparse(url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            raise ValueError(f"{where}: {cls.key}: expected a URL starting with https://")
        return cls(url=url)

    def payload(self, context):
        device = context.device
        group = device.get('group') or {}
        name = device.get('name') or device['id']
        serial = device.get('serialNumber')
        who = f"{name} ({serial})" if serial and serial != name else name
        text = f"[{context.automation_name}] {who}"
        if context.what_happened:
            text += f" {context.what_happened}"
        return {
            "text": text,
            "automation": context.automation_name,
            "event": context.what_happened,
            "device": {
                "id": device['id'],
                "name": device.get('name'),
                "serialNumber": serial,
                "group": {"id": group['id'], "name": group.get('name')} if group.get('id') else None,
            },
            "occurredAt": datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z'),
        }

    def run(self, context):
        response = _webhook_client().post(self.url, json=self.payload(context), timeout=WEBHOOK_TIMEOUT_SEC)
        response.raise_for_status()

    def describe(self):
        return f"post to the webhook at {urlparse(self.url).hostname}"

    def __repr__(self):
        return f"Webhook(host={urlparse(self.url).hostname!r})"
