"""Every CLI command, run end to end against a fake API checked against the v3 contract.

Each command runs through cli.main (argument parsing, its handler and its service) with FakeApi standing in for the
HTTP session. A row says which API operations the command must call, in order. Every request is also checked
against the v3 contract built from the public OpenAPI spec (tests/fixtures/v3_api_contract.json): the method and
path must be a v3 operation, query parameters and body fields must be ones it accepts, and the fake API answers with
the operation's documented status, so code that parses a 204 as JSON fails here too.

test_every_command_has_a_row fails when a command is added without a row here.
"""

import argparse
import hashlib

import pytest

from abxr import cli
from tests.conftest import APK, run_cli as run


def upload_replies(api, collection, id_field, path_param):
    """Canned answers for an initiate / pre-sign / complete upload of one part."""
    api.reply(f"POST /{collection}", {"uploadId": "u1", "key": "k1", id_field: "new-1"})
    api.reply(f"POST /{collection}/{{{path_param}}}/pre-sign",
              [{"partNumber": 1, "presignedUrl": "https://uploads.example/part-1"}])
    api.reply(f"POST /{collection}/{{{path_param}}}/complete", {"id": "new-1"})


def app_upload_replies(api, **initiate):
    api.reply("POST /apps/{appId}/versions", {"uploadId": "u1", "key": "k1", "versionId": "v1", **initiate})
    api.reply("POST /apps/{appId}/versions/{versionId}/pre-sign",
              [{"partNumber": 1, "presignedUrl": "https://uploads.example/part-1"}])
    api.reply("POST /apps/{appId}/versions/{versionId}/complete", {"id": "v1", "status": "uploaded"})


def no_setup(api):
    pass


def bundle_file_replies(api):
    upload_replies(api, "files", "fileId", "fileId")


def fresh_bundle_replies(api):
    """A bundle whose build isn't uploaded yet: the build upload creates the bundle."""
    app_upload_replies(api, appBundleId="b1")
    bundle_file_replies(api)


def zip_bundle_replies(api):
    api.reply("GET /apps/{appId}", {"id": "a1", "packageName": "com.acme.trainer"})
    fresh_bundle_replies(api)


def resume_replies(api):
    bundle_file_replies(api)
    api.reply("GET /app-bundles/{appBundleId}", {"id": "b1", "status": "pending",
                                                  "appBuild": {"id": "v1", "checksum": {
                                                      "value": hashlib.sha256(APK).hexdigest()}}})


def reuse_replies(api):
    """The build and the bundle's file are already uploaded: the bundle is made from them, with no uploads."""
    api.reply("GET /apps/{appId}/versions", {"data": [{"id": "v9", "status": "available"}], "links": {"next": None}})
    api.reply("GET /apps/{appId}/files", {"data": [{"id": "f9", "filename": "level1.dat", "location": "/sdcard/content",
                                                    "checksum": {"value": hashlib.sha512(b"level one").hexdigest()}}],
                                          "links": {"next": None}})
    api.reply("POST /app-bundles", {"id": "b1"})


def create_from_build_replies(api):
    api.reply("POST /app-bundles", {"id": "b1"})
    bundle_file_replies(api)


def current_video_reply(api):
    api.reply("GET /videos/{videoId}", {"id": "v1", "name": "Orientation", "description": None, "tags": [],
                                        "details": {"videoType": "TwoDimensional", "audioEncoding": "STEREO"}})


def group_g1_reply(api):
    api.reply("GET /groups", {"data": [{"id": "g1", "name": "Room 4"}], "links": {"next": None}})


APP_UPLOAD = ["POST /apps/{appId}/versions", "POST /apps/{appId}/versions/{versionId}/pre-sign",
              "POST /apps/{appId}/versions/{versionId}/complete"]
BUNDLE_FILE_UPLOAD = ["POST /files", "POST /files/{fileId}/pre-sign", "POST /files/{fileId}/complete"]

# (argv, setup(api), the v3 operations the command must call, in order)
COMMANDS = [
    (["org", "info"], no_setup, ["GET /current-organization"]),

    (["apps", "list"], no_setup, ["GET /apps"]),
    (["apps", "details", "a1"], no_setup, ["GET /apps/{appId}"]),
    (["apps", "versions", "a1"], no_setup, ["GET /apps/{appId}/versions"]),
    (["apps", "release_channels", "a1"], no_setup, ["GET /apps/{appId}/release-channels"]),
    (["apps", "release_channel_details", "a1", "--release_channel_id", "rc1"], no_setup,
     ["GET /apps/{appId}/release-channels/{releaseChannelId}"]),
    (["apps", "release_channel_set_version", "a1", "--release_channel_id", "rc1", "--version_id", "v1"], no_setup,
     ["PUT /apps/{appId}/release-channels/{releaseChannelId}"]),
    (["apps", "release_channel_set_version", "a1", "--release_channel_id", "rc1", "--bundle_id", "b1"], no_setup,
     ["PUT /apps/{appId}/release-channels/{releaseChannelId}"]),
    (["apps", "upload", "a1", "app.apk", "--version_number", "1.2.3", "-n", "Notes", "--release-channel-id", "rc1"],
     app_upload_replies, APP_UPLOAD),
    (["apps", "upload", "a1", "apk-only.zip"], app_upload_replies, APP_UPLOAD),
    (["apps", "upload", "a1", "with-obb.zip"], zip_bundle_replies,
     ["GET /apps/{appId}", "GET /apps/{appId}/versions", "GET /apps/{appId}/files", *APP_UPLOAD, *BUNDLE_FILE_UPLOAD,
      "POST /app-bundles/{appBundleId}/finalize"]),
    (["apps", "share", "a1", "--release_channel_id", "rc1", "--organization_slug", "school"], no_setup,
     ["POST /apps/{appId}/release-channels/{releaseChannelId}/share"]),
    (["apps", "revoke", "a1", "--release_channel_id", "rc1", "--organization_slug", "school"], no_setup,
     ["POST /apps/{appId}/release-channels/{releaseChannelId}/unshare"]),

    (["audit_logs", "list", "--search", "reboot", "--start_time", "2026-12-01T00:00:00Z",
      "--end_time", "2026-12-04T00:00:00Z"], no_setup, ["GET /audit-logs"]),

    (["groups", "list"], no_setup, ["GET /groups"]),
    (["groups", "add", "Room 4", "--parent_group_id", "g0"], no_setup, ["POST /groups"]),
    (["groups", "details", "g1"], no_setup, ["GET /groups/{groupId}"]),
    (["groups", "update", "g1", "--name", "Room 5", "--parent_group_id", "g0"], no_setup, ["PUT /groups/{groupId}"]),
    (["groups", "delete", "g1", "--replacement_group_id", "g2"], no_setup, ["DELETE /groups/{groupId}"]),
    (["groups", "configure", "g1"], no_setup, ["PATCH /groups/{groupId}/configure"]),
    (["groups", "duplicate", "g1", "--name", "Room 4 copy"], no_setup, ["POST /groups/{groupId}/duplicate"]),
    (["groups", "release_channels", "g1"], no_setup, ["GET /groups/{groupId}/release-channels"]),
    (["groups", "add_release_channel", "g1", "--release_channel_id", "rc1"], no_setup,
     ["POST /groups/{groupId}/release-channels"]),
    (["groups", "remove_release_channel", "g1", "--release_channel_id", "rc1"], no_setup,
     ["DELETE /groups/{groupId}/release-channels/{releaseChannelId}"]),
    (["groups", "add_file", "g1", "--file_id", "f1"], no_setup, ["POST /groups/{groupId}/files"]),
    (["groups", "remove_file", "g1", "--file_id", "f1"], no_setup, ["DELETE /groups/{groupId}/files/{fileId}"]),
    (["groups", "add_video", "g1", "--video_id", "v1"], no_setup, ["POST /groups/{groupId}/videos"]),
    (["groups", "remove_video", "g1", "--video_id", "v1"], no_setup, ["DELETE /groups/{groupId}/videos/{videoId}"]),
    (["groups", "tree"], no_setup, ["GET /group-hierarchy"]),

    (["files", "list"], no_setup, ["GET /files"]),
    (["files", "details", "f1"], no_setup, ["GET /files/{fileId}"]),
    (["files", "upload", "config.json", "--device-path", "Download"],
     lambda api: upload_replies(api, "files", "fileId", "fileId"),
     ["POST /files", "POST /files/{fileId}/pre-sign", "POST /files/{fileId}/complete"]),
    (["files", "list_for_device", "d1"], no_setup, ["GET /devices/{deviceId}/files"]),
    (["files", "assign_to_device", "d1", "--file_id", "f1"], no_setup, ["POST /devices/{deviceId}/files"]),
    (["files", "remove_from_device", "d1", "--file_id", "f1"], no_setup,
     ["DELETE /devices/{deviceId}/files/{fileId}"]),
    (["files", "assign_to_group", "g1", "--file_id", "f1"], no_setup, ["POST /groups/{groupId}/files"]),
    (["files", "remove_from_group", "g1", "--file_id", "f1"], no_setup, ["DELETE /groups/{groupId}/files/{fileId}"]),

    (["devices", "list"], no_setup, ["GET /devices"]),
    (["devices", "details", "d1"], no_setup, ["GET /devices/{deviceId}"]),
    (["devices", "launch", "d1", "--app_id", "a1"], no_setup, ["POST /devices/{deviceId}/launch/apps/{appId}"]),
    (["devices", "reboot", "d1"], no_setup, ["POST /devices/{deviceId}/reboot"]),

    (["tags", "list"], no_setup, ["GET /tags"]),
    (["tags", "create", "--name", "Room 4"], no_setup, ["POST /tags"]),
    (["tags", "detail", "t1"], no_setup, ["GET /tags/{tagId}"]),
    (["tags", "update", "t1", "--name", "Room 5"], no_setup, ["PUT /tags/{tagId}"]),
    (["tags", "delete", "t1"], no_setup, ["DELETE /tags/{tagId}"]),

    (["users", "list"], no_setup, ["GET /users"]),
    (["users", "create", "--first_name", "Ada", "--last_name", "Lovelace", "--email", "ada@example.com",
      "--org_role_id", "r1"], no_setup, ["POST /users"]),
    (["users", "details", "u1"], no_setup, ["GET /users/{userId}"]),
    (["users", "update", "u1", "--first_name", "Ada", "--last_name", "King"], no_setup, ["PUT /users/{userId}"]),
    (["users", "delete", "u1"], no_setup, ["DELETE /users/{userId}"]),

    (["videos", "list"], no_setup, ["GET /videos"]),
    (["videos", "details", "v1"], no_setup, ["GET /videos/{videoId}"]),
    (["videos", "update", "v1", "--name", "Welcome"], current_video_reply,
     ["GET /videos/{videoId}", "PUT /videos/{videoId}"]),
    (["videos", "upload", "video.mp4", "--video_type", "TwoDimensional", "--audio_encoding", "STEREO"],
     lambda api: upload_replies(api, "videos", "videoId", "videoId"),
     ["POST /videos", "POST /videos/{videoId}/pre-sign", "POST /videos/{videoId}/complete"]),
    (["videos", "attach_tags", "v1", "--tags", "Room 4", "Checked"], no_setup, ["PATCH /videos/{videoId}/tags/attach"]),
    (["videos", "detach_tags", "v1", "--tags", "Room 4"], no_setup, ["PATCH /videos/{videoId}/tags/detach"]),

    (["app_bundles", "list", "a1"], no_setup, ["GET /apps/{appId}/app-bundles"]),
    (["app_bundles", "details", "b1"], no_setup, ["GET /app-bundles/{appBundleId}"]),
    (["app_bundles", "update_label", "b1", "--label", "Spring term"], no_setup, ["PATCH /app-bundles/{appBundleId}"]),
    (["app_bundles", "update_label", "b1", "--clear"], no_setup, ["PATCH /app-bundles/{appBundleId}"]),
    (["app_bundles", "upload", "a1", "app.apk", "bundle", "-s"], fresh_bundle_replies,
     ["GET /apps/{appId}/versions", "GET /apps/{appId}/files", *APP_UPLOAD, *BUNDLE_FILE_UPLOAD,
      "POST /app-bundles/{appBundleId}/finalize"]),
    (["app_bundles", "upload", "a1", "app.apk", "bundle", "-s"], reuse_replies,
     ["GET /apps/{appId}/versions", "GET /apps/{appId}/files", "POST /app-bundles",
      "POST /app-bundles/{appBundleId}/finalize"]),
    (["app_bundles", "resume", "b1", "app.apk", "bundle", "-s"], resume_replies,
     ["GET /app-bundles/{appBundleId}", "GET /app-bundles/{appBundleId}/files", *BUNDLE_FILE_UPLOAD,
      "POST /app-bundles/{appBundleId}/finalize"]),
    (["app_bundles", "create_from_build", "v1", "bundle", "a1", "-s"], create_from_build_replies,
     ["GET /apps/{appId}/files", "POST /app-bundles", *BUNDLE_FILE_UPLOAD, "POST /app-bundles/{appBundleId}/finalize"]),

    (["automations", "run", "automations.yml", "--once", "--dry-run"], group_g1_reply, ["GET /groups", "GET /devices"]),
    (["automations", "validate", "automations.yml"], no_setup, []),
    (["automations", "reference"], no_setup, []),
]


def _row_id(row):
    argv, setup = row[0], row[1]
    row_id = " ".join(argv[:2]) + (" " + argv[-1] if argv[-1].startswith("--") else "")
    return row_id + (f" ({setup.__name__})" if setup.__name__ not in ("no_setup", "<lambda>") else "")


@pytest.mark.parametrize("argv, setup, expected", COMMANDS, ids=[_row_id(row) for row in COMMANDS])
def test_command(api, workdir, capsys, argv, setup, expected):
    setup(api)

    code = run(argv)

    out = capsys.readouterr().out
    assert code == 0, out
    assert api.problems == [], "\n".join(api.problems)
    assert api.v3_operations == expected


def _registered_commands():
    """Every (group, command) the CLI parser registers."""
    class Captured(Exception):
        pass

    def capture(self, *args, **kwargs):
        raise Captured(self)

    original = argparse.ArgumentParser.parse_args
    argparse.ArgumentParser.parse_args = capture
    try:
        cli.main()
    except Captured as captured:
        parser = captured.args[0]
    finally:
        argparse.ArgumentParser.parse_args = original

    def choices(p):
        return next(a.choices for a in p._actions if isinstance(a, argparse._SubParsersAction))

    return {(group, command) for group, group_parser in choices(parser).items()
            for command in choices(group_parser)}


def system_app_upload_replies(api):
    api.reply("GET /apps/os/app-compatibilities", {"data": [{"id": "ac1", "name": "PICO 4 Enterprise"}],
                                                   "links": {"next": None}})
    api.reply("POST /apps/os/versions", {"uploadId": "u1", "key": "k1", "versionId": "v1"})
    api.reply("POST /apps/os/versions/v1/pre-sign", [{"partNumber": 1, "presignedUrl": "https://uploads.example/1"}])
    api.reply("POST /apps/os/versions/v1/complete", {"id": "v1"})


# system_apps uses ArborXR's internal API, which the public spec doesn't cover: these rows check its requests by
# method and path instead.
INTERNAL_COMMANDS = [
    (["system_apps", "list", "os"], no_setup, ["GET /apps/os/versions"]),
    (["system_apps", "upload", "os", "app.apk", "--version_number", "1.2.3", "--version_code", "123", "-n", "Notes",
      "--app_compatibility_name", "PICO 4 Enterprise"], system_app_upload_replies,
     ["GET /apps/os/app-compatibilities", "POST /apps/os/versions", "POST /apps/os/versions/v1/pre-sign",
      "POST /apps/os/versions/v1/complete"]),
    (["system_apps", "release_channels", "os"], no_setup, ["GET /apps/os/release-channels"]),
    (["system_apps", "release_channel_details", "os", "--release_channel_id", "rc1"], no_setup,
     ["GET /apps/os/release-channels/rc1"]),
    (["system_apps", "app_compatibilities", "os"], no_setup, ["GET /apps/os/app-compatibilities"]),
    (["system_apps", "app_compatibility_details", "os", "--app_compatibility_id", "ac1"], no_setup,
     ["GET /apps/os/app-compatibilities/ac1"]),
]


@pytest.mark.parametrize("argv, setup, expected", INTERNAL_COMMANDS, ids=[_row_id(row) for row in INTERNAL_COMMANDS])
def test_internal_api_command(api, workdir, capsys, argv, setup, expected):
    setup(api)

    code = run(argv)

    assert code == 0, capsys.readouterr().out
    assert api.v3_operations == []
    assert [f"{r.method} {r.path}" for r in api.requests if r.kind == "internal"] == expected


def test_every_command_has_a_row():
    covered = {tuple(argv[:2]) for argv, *_ in COMMANDS + INTERNAL_COMMANDS}
    assert sorted(_registered_commands() - covered) == []
