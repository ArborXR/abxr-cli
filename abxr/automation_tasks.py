#!/usr/bin/env python3
#
# Copyright (c) 2024-2025 ABXR Labs, Inc.
# Released under the MIT License. See LICENSE file for details.
#

"""Automation tasks: what goes under `then:` in an automations file.

A task does one thing to one device through the v3 API. It raises the requests exception when the API refuses or
the request fails; the engine logs it and moves on.

To add a task:

    @task("clear_app_data")                 # the key under `then:`
    @dataclass(frozen=True)
    class ClearAppData(Task):
        package: str

        @classmethod
        def from_config(cls, value, options, where):
            return cls(package=automation_config.text(value, f"{where}: {cls.key}"))

        def run(self, devices_service, device):
            devices_service.clear_package_data(device['id'], self.package)   # a DevicesService method

        def describe(self):                  # for the startup summary and the log
            return f"clear the data of {self.package}"

Options a task accepts besides its own key go in `options` and arrive in `from_config`, as `quit_current_app` does
for `launch_app`. Add tests in tests/test_automations.py and a line for it in the README's automations section.
"""

from dataclasses import dataclass

from abxr import automation_config


TASKS = {}


def task(key):
    """Register a task class under its `then:` key."""
    def register(cls):
        cls.key = key
        TASKS[key] = cls
        return cls
    return register


class Task:
    key = None
    options = ()

    @classmethod
    def from_config(cls, value, options, where):
        """Build the task from its value in the file and any options, raising ValueError if they're invalid.

        `where` is the place of the `then:` mapping in the file, for error messages."""
        raise NotImplementedError

    def run(self, devices_service, device):
        """Do the task on the device, raising the requests exception if the API refuses or the request fails."""
        raise NotImplementedError

    def describe(self):
        """The task as a phrase, such as 'launch com.acme.companion'."""
        raise NotImplementedError


@task("launch_app")
@dataclass(frozen=True)
class LaunchApp(Task):
    """Launches an app by package name. The API refuses in ArborXR Kiosk Mode."""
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

    def run(self, devices_service, device):
        devices_service.launch_package(device['id'], self.package, self.quit_current_app)

    def describe(self):
        return f"launch {self.package}" + (", closing the current app" if self.quit_current_app else "")


@task("reboot")
@dataclass(frozen=True)
class Reboot(Task):
    """Reboots the device. Written `reboot: true`."""

    @classmethod
    def from_config(cls, value, options, where):
        if automation_config.boolean(value, f"{where}: {cls.key}") is not True:
            raise ValueError(f"{where}: {cls.key}: expected true (to turn the automation off, set enabled: false)")
        return cls()

    def run(self, devices_service, device):
        devices_service.reboot_device(device['id'])

    def describe(self):
        return "reboot"
