#!/usr/bin/env python3
#
# Copyright (c) 2024-2025 ABXR Labs, Inc.
# Released under the MIT License. See LICENSE file for details.
#

"""Automation triggers: what goes under `when:` in an automations file.

A trigger looks at one device, as the v3 device list returns it, and says whether the device is in an occurrence of
the trigger right now. The engine fires an automation for a device when its occurrence changes from none (or a
different one) to one, so a trigger decides what counts as a new occurrence through the key it returns.

To add a trigger:

    @trigger("storage_below_gb")            # the key under `when:`
    @dataclass(frozen=True)
    class StorageBelow(Trigger):
        gigabytes: int

        @classmethod
        def from_config(cls, value, options, where):
            return cls(gigabytes=automation_config.whole_number(value, f"{where}: {cls.key}", minimum=1))

        def occurrence(self, device):        # a key while it holds, None otherwise
            free = device.get('storageSpaceFreeBytes')
            return "low" if free is not None and free < self.gigabytes * 1024 ** 3 else None

        def describe(self):                  # for the startup summary
            return f"when free storage is below {self.gigabytes} GB"

        def explain(self, device):           # for the log line when it fires
            return "is low on storage"

Options a trigger accepts besides its own key go in `options` and arrive in `from_config`. Add tests in
tests/test_automations.py and a line for it in the README's automations section.
"""

from dataclasses import dataclass

from abxr import automation_config


TRIGGERS = {}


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

    @classmethod
    def from_config(cls, value, options, where):
        """Build the trigger from its value in the file and any options, raising ValueError if they're invalid.

        `where` is the place of the `when:` mapping in the file, for error messages."""
        raise NotImplementedError

    def occurrence(self, device):
        """A key naming the occurrence the device is in right now, or None if the trigger doesn't hold for it."""
        raise NotImplementedError

    def describe(self):
        """The trigger as a phrase for the startup summary, such as 'when com.acme.trainer is open'; None if it
        has nothing to say."""
        raise NotImplementedError

    def explain(self, device):
        """What happened to a device when it fired, for the log, such as 'opened com.acme.trainer'."""
        raise NotImplementedError


@trigger("foreground_app")
@dataclass(frozen=True)
class ForegroundApp(Trigger):
    """Holds while the app, by package name, is in the foreground. Each stay in the app is one occurrence."""
    package: str

    @classmethod
    def from_config(cls, value, options, where):
        return cls(package=automation_config.text(value, f"{where}: {cls.key}"))

    def occurrence(self, device):
        running = (device.get('runningApp') or {}).get('packageName')
        return "open" if running == self.package else None

    def describe(self):
        return f"when {self.package} is open"

    def explain(self, device):
        return f"opened {self.package}"


@trigger("battery_below")
@dataclass(frozen=True)
class BatteryBelow(Trigger):
    """Holds while the battery is below a percentage. Each dip below it is one occurrence."""
    percent: int

    @classmethod
    def from_config(cls, value, options, where):
        return cls(percent=automation_config.whole_number(value, f"{where}: {cls.key}", minimum=1, maximum=100))

    def occurrence(self, device):
        level = device.get('batteryPercentage')
        return "low" if level is not None and level < self.percent else None

    def describe(self):
        return f"when the battery is below {self.percent}%"

    def explain(self, device):
        return f"battery at {device.get('batteryPercentage')}%"


@dataclass(frozen=True)
class Always(Trigger):
    """Used when an automation has no `when:`: it holds for every device, so the task runs on every targeted
    device once per run. Only allowed with --once, where a scheduler decides when each run happens."""

    def occurrence(self, device):
        return "always"

    def describe(self):
        return None

    def explain(self, device):
        return None
