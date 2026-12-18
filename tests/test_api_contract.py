"""Service methods and automation tasks checked against the v3 contract, and tests of the contract check itself.

tests/test_cli_commands.py runs every command; this covers the service methods no command reaches (yet) and every
automation task, so a URL, method or body field the API doesn't have fails here instead of in production.
"""

import pytest
import yaml

from abxr.automation_tasks import TASKS, TaskContext
from abxr.devices import DevicesService
from tests.fake_api import CONTRACT, contract_problems, find_operation


# (method, args, the v3 operation it must call)
DEVICE_CALLS = [
    ("get_all_devices", (), "GET /devices"),
    ("get_device_detail", ("d1",), "GET /devices/{deviceId}"),
    ("launch_app", ("d1", "a1"), "POST /devices/{deviceId}/launch/apps/{appId}"),
    ("launch_package", ("d1", "com.acme.app", True), "POST /devices/{deviceId}/launch/packages/{packageName}"),
    ("reboot_device", ("d1",), "POST /devices/{deviceId}/reboot"),
    ("shutdown_device", ("d1",), "POST /devices/{deviceId}/shut-down"),
    ("factory_reset_device", ("d1",), "POST /devices/{deviceId}/factory-reset"),
    ("list_release_channels_for_device", ("d1",), "GET /devices/{deviceId}/release-channels"),
    ("add_release_channel_to_device", ("d1", "rc1"), "POST /devices/{deviceId}/release-channels"),
    ("remove_release_channel_from_device", ("d1", "rc1"),
     "DELETE /devices/{deviceId}/release-channels/{releaseChannelId}"),
    ("list_files_for_device", ("d1",), "GET /devices/{deviceId}/files"),
    ("add_file_to_device", ("d1", "f1"), "POST /devices/{deviceId}/files"),
    ("remove_file_from_device", ("d1", "f1"), "DELETE /devices/{deviceId}/files/{fileId}"),
    ("list_videos_for_device", ("d1",), "GET /devices/{deviceId}/videos"),
    ("add_video_to_device", ("d1", "v1"), "POST /devices/{deviceId}/videos"),
    ("remove_video_from_device", ("d1", "v1"), "DELETE /devices/{deviceId}/videos/{videoId}"),
    ("migrate_device_to_org", ("d1", "other-org", "g1"),
     "POST /devices/{deviceId}/migrate/{organizationSlug}"),
    ("attach_tags_to_device", ("d1", ["Room 4"]), "PATCH /devices/{deviceId}/tags/attach"),
    ("detach_tags_from_device", ("d1", ["Room 4"]), "PATCH /devices/{deviceId}/tags/detach"),
    ("clear_package_data", ("d1", "com.acme.app"), "POST /devices/{deviceId}/clear-data/packages/{packageName}"),
    ("move_device_to_group", ("d1", "g1"), "PUT /devices/{deviceId}"),
]


def test_every_device_method_is_listed():
    methods = {name for name in vars(DevicesService) if not name.startswith("_")}
    assert methods == {name for name, _, _ in DEVICE_CALLS}


@pytest.mark.parametrize("method, args, operation", DEVICE_CALLS, ids=[call[0] for call in DEVICE_CALLS])
def test_device_methods_match_the_contract(api, method, args, operation):
    getattr(DevicesService("https://api.xrdm.app", "tok"), method)(*args)

    assert api.problems == []
    assert api.v3_operations == [operation]


TASK_OPERATIONS = {
    "launch_app": "POST /devices/{deviceId}/launch/packages/{packageName}",
    "clear_app_data": "POST /devices/{deviceId}/clear-data/packages/{packageName}",
    "reboot": "POST /devices/{deviceId}/reboot",
    "shutdown": "POST /devices/{deviceId}/shut-down",
    "add_tags": "PATCH /devices/{deviceId}/tags/attach",
    "remove_tags": "PATCH /devices/{deviceId}/tags/detach",
    "add_release_channel": "POST /devices/{deviceId}/release-channels",
    "remove_release_channel": "DELETE /devices/{deviceId}/release-channels/{releaseChannelId}",
    "move_to_group": "PUT /devices/{deviceId}",
}


def test_every_api_task_is_listed():
    """Every automation task but the webhook (which isn't an ArborXR API call) is checked below."""
    assert set(TASKS) - {"webhook"} == set(TASK_OPERATIONS)


@pytest.mark.parametrize("key", sorted(TASK_OPERATIONS))
def test_automation_tasks_match_the_contract(api, key):
    task_class = TASKS[key]
    mapping = yaml.safe_load("{" + task_class.example + "}")
    options = {k: v for k, v in mapping.items() if k != key}
    task = task_class.from_config(mapping[key], options, "test")

    task.run(TaskContext(DevicesService("https://api.xrdm.app", "tok"), {"id": "d1"}, "Test"))

    assert api.problems == []
    assert api.v3_operations == [TASK_OPERATIONS[key]]


class TestTheContractCheck:
    """The checks above are only as good as the contract check; these make sure it catches what it should."""

    def test_the_contract_is_loaded(self):
        assert CONTRACT["base_path"] == "/api/v3"
        assert len(CONTRACT["operations"]) > 100

    def test_finds_the_most_specific_operation(self):
        assert find_operation("POST", "/devices/launch/apps/a1") == "POST /devices/launch/apps/{appId}"
        assert find_operation("POST", "/devices/d1/launch/apps/a1") == "POST /devices/{deviceId}/launch/apps/{appId}"

    @pytest.mark.parametrize("method, path, query, body, problem", [
        ("POST", "/devices/d1/launch/a1", [], None, "is not a v3 operation"),
        ("DELETE", "/devices/d1/files", [], {"fileId": "f1"}, "(the path exists for GET /devices/{deviceId}/files"),
        ("GET", "/groups", ["per_page", "sort"], None, "query parameter(s) not in the spec: sort"),
        ("POST", "/users", [], {"firstName": "A", "lastName": "B", "email": "a@b.c", "organizationRoleId": "r"},
         "body field(s) not in the spec: organizationRoleId"),
        ("POST", "/users", [], {"firstName": "A", "lastName": "B", "email": "a@b.c"},
         "required body field(s) missing: defaultRoleId"),
        ("POST", "/devices/d1/release-channels", [], None, "required body field(s) missing: releaseChannelId"),
    ])
    def test_catches(self, method, path, query, body, problem):
        problems = contract_problems(method, path, query, body)

        assert any(problem in found for found in problems), problems

    def test_accepts_a_valid_request(self):
        assert contract_problems("POST", "/devices/d1/release-channels", [], {"releaseChannelId": "rc1"}) == []

    def test_answers_with_the_documented_status(self, api):
        """A 204 operation answers with no body, so code that parses it as JSON fails in tests too."""
        response = api.post("https://api.xrdm.app/api/v3/devices/d1/reboot", headers={"Authorization": "Bearer x"})

        assert response.status_code == 204
        with pytest.raises(ValueError):
            response.json()
