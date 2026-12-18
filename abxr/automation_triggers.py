#!/usr/bin/env python3
#
# Copyright (c) 2024-2025 ABXR Labs, Inc.
# Released under the MIT License. See LICENSE file for details.
#

"""Automation triggers: what goes under `when:` in an automations file.

A trigger looks at one device, as the v3 device list returns it, and says whether the device is in an occurrence of
the trigger right now. The engine fires an automation for a device when its occurrence changes from none (or a
different one) to one, so a trigger decides what counts as a new occurrence through the key it returns. Several
triggers under one `when:` must all hold (see AllOf).

To add a trigger:

    @trigger("on_wifi")                     # the key under `when:`
    @dataclass(frozen=True)
    class OnWifi(Trigger):
        summary = "The device is on a Wi-Fi network, by name."    # for `automations reference`
        example = "on_wifi: School-WiFi"                           # checked by the tests
        ssid: str

        @classmethod
        def from_config(cls, value, options, where):
            return cls(ssid=automation_config.text(value, f"{where}: {cls.key}"))

        def occurrence(self, device):        # a key while it holds, None otherwise
            return "on" if device.get('ssid') == self.ssid else None

        def describe(self):                  # for the startup summary, after "when"
            return f"it is on the Wi-Fi network {self.ssid}"

        def explain(self, device):           # for the log line when it fires
            return f"joined {self.ssid}"

`summary` and `example` show it in `abxr-cli automations reference`; the tests load every example. Options a
trigger accepts besides its own key go in `options` and arrive in `from_config`. A trigger about a
device's connection or session, whose occurrence should end when the device goes offline, sets
`resets_when_offline = True`. A trigger that reads only what the server records, not what the device last reported,
can set `counts_offline = True` so offline devices are checked too, as enrolled_within_minutes does; the engine still
waits for the device to be online when a task needs it (see Task.needs_device). Add tests in
tests/test_automations.py and a line for it in the README's automations section.
"""

from dataclasses import dataclass
from datetime import datetime, timezone

from abxr import automation_config


TRIGGERS = {}

GIGABYTE = 1000 ** 3


def trigger(key):
    """Register a trigger class under its `when:` key."""
    def register(cls):
        cls.key = key
        TRIGGERS[key] = cls
        return cls
    return register


class Trigger:
    key = None
    options = ()
    summary = None   # one line for `automations reference`
    example = None   # the trigger as it's written under when:, for `automations reference`
    # The engine leaves offline devices out, keeping what it knew about them. A trigger whose occurrences are about
    # being connected, such as comes_online, sets this so going offline ends the occurrence instead.
    resets_when_offline = False
    # A trigger that reads only what the server records, such as when the device enrolled, sets this so the engine
    # checks offline devices too: what it reads is as current for them as for online ones. The engine only does when
    # every task works without the headset (Task.needs_device).
    counts_offline = False

    @classmethod
    def from_config(cls, value, options, where):
        """Build the trigger from its value in the file and any options, raising ValueError if they're invalid.

        `where` is the place of the `when:` mapping in the file, for error messages."""
        raise NotImplementedError

    def occurrence(self, device):
        """A key naming the occurrence the device is in right now, or None if the trigger doesn't hold for it."""
        raise NotImplementedError

    def describe(self):
        """The condition as a phrase to follow "when", such as 'com.acme.trainer is open'; None if it has nothing
        to say."""
        raise NotImplementedError

    def explain(self, device):
        """What happened to a device when it fired, for the log, such as 'opened com.acme.trainer'."""
        raise NotImplementedError


def _true_only(value, where):
    if automation_config.boolean(value, where) is not True:
        raise ValueError(f"{where}: expected true (to turn the automation off, set enabled: false)")
    return True


def _running_app(device):
    return (device.get('runningApp') or {}).get('packageName')


def _now():
    """The current time in UTC; the tests replace it."""
    return datetime.now(timezone.utc)


def _parse_time(value):
    """An ISO 8601 time from the API, such as 2026-12-18T15:02:03.123Z, as an aware datetime; None if it's missing
    or can't be read. Python before 3.11 doesn't read the Z suffix, hence the replace."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@trigger("foreground_app")
@dataclass(frozen=True)
class ForegroundApp(Trigger):
    """Holds while the app, by package name, is in the foreground. Each stay in the app is one occurrence."""
    summary = "An app is in the foreground, by package name. Fires each time a device opens it."
    example = "foreground_app: com.acme.trainer"
    package: str

    @classmethod
    def from_config(cls, value, options, where):
        return cls(package=automation_config.text(value, f"{where}: {cls.key}"))

    def occurrence(self, device):
        return "open" if _running_app(device) == self.package else None

    def describe(self):
        return f"{self.package} is open"

    def explain(self, device):
        return f"opened {self.package}"


@trigger("not_in_app")
@dataclass(frozen=True)
class NotInApp(Trigger):
    """Holds while a device's foreground app is known and isn't this one. Each time away from it is one
    occurrence, so pairing it with launch_app for the same package keeps devices in that app."""
    summary = ("The foreground app is known and isn't this one. With launch_app for the same package, keeps "
               "devices in an app.")
    example = "not_in_app: com.acme.trainer"
    package: str

    @classmethod
    def from_config(cls, value, options, where):
        return cls(package=automation_config.text(value, f"{where}: {cls.key}"))

    def occurrence(self, device):
        running = _running_app(device)
        return "away" if running is not None and running != self.package else None

    def describe(self):
        return f"{self.package} is not in the foreground"

    def explain(self, device):
        return f"is in {_running_app(device)} instead of {self.package}"


@trigger("battery_below")
@dataclass(frozen=True)
class BatteryBelow(Trigger):
    """Holds while the battery is below a percentage. Each dip below it is one occurrence."""
    summary = "The battery is below a percentage (1 to 100)."
    example = "battery_below: 20"
    percent: int

    @classmethod
    def from_config(cls, value, options, where):
        return cls(percent=automation_config.whole_number(value, f"{where}: {cls.key}", minimum=1, maximum=100))

    def occurrence(self, device):
        level = device.get('batteryPercentage')
        return "low" if level is not None and level < self.percent else None

    def describe(self):
        return f"the battery is below {self.percent}%"

    def explain(self, device):
        return f"battery at {device.get('batteryPercentage')}%"


@trigger("charging")
@dataclass(frozen=True)
class Charging(Trigger):
    """`charging: true` holds while the device is charging, `charging: false` while it isn't. Each time it's put on
    (or taken off) charge is one occurrence."""
    summary = "The device is charging (true) or isn't (false)."
    example = "charging: true"
    charging: bool

    @classmethod
    def from_config(cls, value, options, where):
        return cls(charging=automation_config.boolean(value, f"{where}: {cls.key}"))

    def occurrence(self, device):
        return "match" if device.get('batteryCharging') is self.charging else None

    def describe(self):
        return "it is put on charge" if self.charging else "it is taken off charge"

    def explain(self, device):
        return "started charging" if self.charging else "stopped charging"


@trigger("storage_below_gb")
@dataclass(frozen=True)
class StorageBelow(Trigger):
    """Holds while free storage is below a number of gigabytes (1,000,000,000 bytes each)."""
    summary = "Free storage is below a number of gigabytes (1,000,000,000 bytes each)."
    example = "storage_below_gb: 5"
    gigabytes: int

    @classmethod
    def from_config(cls, value, options, where):
        return cls(gigabytes=automation_config.whole_number(value, f"{where}: {cls.key}", minimum=1))

    def occurrence(self, device):
        free = device.get('storageSpaceFreeBytes')
        return "low" if free is not None and free < self.gigabytes * GIGABYTE else None

    def describe(self):
        return f"free storage is below {self.gigabytes} GB"

    def explain(self, device):
        return f"has {device.get('storageSpaceFreeBytes', 0) / GIGABYTE:.1f} GB free"


@trigger("has_tag")
@dataclass(frozen=True)
class HasTag(Trigger):
    """Holds while the device has the tag (matched exactly). Tagging a device in the portal can start an
    automation; pair it with remove_tags so it runs once per tagging."""
    summary = "The device has a tag, matched exactly. With remove_tags, acts once each time someone tags a device."
    example = "has_tag: Needs reboot"
    tag: str

    @classmethod
    def from_config(cls, value, options, where):
        return cls(tag=automation_config.text(value, f"{where}: {cls.key}"))

    def occurrence(self, device):
        return "tagged" if self.tag in (device.get('tags') or []) else None

    def describe(self):
        return f"it has the tag {self.tag}"

    def explain(self, device):
        return f"has the tag {self.tag}"


@trigger("comes_online")
@dataclass(frozen=True)
class ComesOnline(Trigger):
    """Holds while the device is online; each time it connects is one occurrence. Written `comes_online: true`.

    Devices already online at the first check count as coming online."""
    summary = "The device is online. Fires each time it connects, including devices already online at the first check."
    example = "comes_online: true"
    resets_when_offline = True

    @classmethod
    def from_config(cls, value, options, where):
        _true_only(value, f"{where}: {cls.key}")
        return cls()

    def occurrence(self, device):
        return "online"

    def describe(self):
        return "it comes online"

    def explain(self, device):
        return "came online"


@trigger("headset_worn")
@dataclass(frozen=True)
class HeadsetWorn(Trigger):
    """`headset_worn: true` holds while the display is on, which on a Quest means someone is wearing it, and
    `headset_worn: false` while it's off. Each time it's put on (or taken off) is one occurrence, and going offline
    ends one."""
    summary = "The display is on (true; on a Quest, someone is wearing it) or off (false)."
    example = "headset_worn: true"
    worn: bool
    resets_when_offline = True

    @classmethod
    def from_config(cls, value, options, where):
        return cls(worn=automation_config.boolean(value, f"{where}: {cls.key}"))

    def occurrence(self, device):
        return "match" if device.get('isInteractive') is self.worn else None

    def describe(self):
        return "the headset is put on" if self.worn else "the headset is taken off"

    def explain(self, device):
        return "was put on" if self.worn else "was taken off"


@trigger("enrolled_within_minutes")
@dataclass(frozen=True)
class EnrolledWithin(Trigger):
    """Holds while the device enrolled within the last number of minutes, by its enrollment date (the last
    enrollment, so re-enrolling counts). Each enrollment is one occurrence, so a long-running run fires once for it;
    anything that sees the device again within the window (a --once run, a restart, retry_after) fires again.

    The server records the enrollment, so offline devices count too: a headset that enrolled and went to sleep
    before the check still fires, as long as every task works without the headset (moving it to a group, tags,
    release channels, a webhook). With a task it has to carry out, such as a reboot, it fires once the device is
    back online within the window. When a run starts, devices that enrolled within the window count as new, which is
    how a restarted run catches up on enrollments it missed."""
    summary = ("The device enrolled (or re-enrolled) within the last number of minutes. A long-running run fires "
               "once per enrollment; --once runs and restarts fire again within the window. Offline devices count "
               "when no task needs the headset, such as move_to_group or tags.")
    example = "enrolled_within_minutes: 60"
    minutes: int
    counts_offline = True

    @classmethod
    def from_config(cls, value, options, where):
        return cls(minutes=automation_config.whole_number(value, f"{where}: {cls.key}", minimum=1))

    def occurrence(self, device):
        enrolled = _parse_time(device.get('enrollmentDate'))
        if enrolled is None or (_now() - enrolled).total_seconds() >= self.minutes * 60:
            return None
        # The enrollment date names the occurrence, so a re-enrollment is a new one.
        return device['enrollmentDate']

    def describe(self):
        return f"it enrolled in the last {self.minutes} minute{'s' if self.minutes != 1 else ''}"

    def explain(self, device):
        minutes = int(max(0.0, (_now() - _parse_time(device['enrollmentDate'])).total_seconds()) // 60)
        if minutes == 0:
            return "enrolled less than a minute ago"
        return f"enrolled {minutes} minute{'s' if minutes != 1 else ''} ago"


@dataclass(frozen=True)
class AllOf(Trigger):
    """Several triggers under one `when:`: holds while all of them do, and its occurrence changes when any of
    theirs does."""
    triggers: tuple

    @property
    def resets_when_offline(self):
        return any(t.resets_when_offline for t in self.triggers)

    @property
    def counts_offline(self):
        # Only when every condition can be checked on an offline device: the others read what it last reported.
        return all(t.counts_offline for t in self.triggers)

    def occurrence(self, device):
        keys = tuple(t.occurrence(device) for t in self.triggers)
        return None if None in keys else keys

    def describe(self):
        return " and ".join(t.describe() for t in self.triggers)

    def explain(self, device):
        return ", ".join(t.explain(device) for t in self.triggers)


@dataclass(frozen=True)
class Always(Trigger):
    """Used when an automation has no `when:`: it holds for every device, so the tasks run on every targeted
    device once per run. Only allowed with --once, where a scheduler decides when each run happens."""

    def occurrence(self, device):
        return "always"

    def describe(self):
        return None

    def explain(self, device):
        return None
