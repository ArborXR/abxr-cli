"""What the CLI prints, and its exit code, when a command fails."""

import hashlib
import sys

import pytest

from abxr import cli
from tests.conftest import APK, run_cli as run


def test_a_rejected_token(api, capsys):
    api.reply("GET /devices", {"message": "Unauthenticated."}, status=401)

    assert run(["devices", "list"]) == 1
    assert capsys.readouterr().out.strip() == "Unauthorized: Invalid API Token."


def test_a_validation_error_lists_each_field(api, capsys):
    api.reply("POST /tags", {"message": "The name has already been taken.",
                             "errors": {"name": ["The name has already been taken."]}}, status=422)

    assert run(["tags", "create", "--name", "Room 4"]) == 1
    assert capsys.readouterr().out.splitlines() == ["Validation Error: The name has already been taken.",
                                                    "  name: The name has already been taken."]


def test_a_validation_error_without_a_json_body(api, capsys):
    api.reply("POST /tags", None, status=422)

    assert run(["tags", "create", "--name", "Room 4"]) == 1
    assert capsys.readouterr().out.startswith("HTTP Error: 422")


def test_other_http_errors(api, capsys):
    api.reply("GET /devices/{deviceId}", {"message": "Not Found"}, status=404)

    assert run(["devices", "details", "missing"]) == 1
    assert capsys.readouterr().out.startswith("HTTP Error: 404")


def test_other_errors(api, workdir, capsys):
    assert run(["files", "upload", "no-such-file.txt", "--device-path", "Download"]) == 1
    assert capsys.readouterr().out.startswith("Error: ")


def test_a_refused_file_upload_explains_why(api, workdir, capsys):
    api.reply("POST /files", {"message": "The path is invalid.", "errors": {"path": ["The path is invalid."]}},
              status=422)

    assert run(["files", "upload", "config.json", "--device-path", "../etc"]) == 1
    out = capsys.readouterr().out
    assert "File upload initiation failed: The path is invalid." in out
    assert "'path': ['The path is invalid.']" in out


def test_no_token(api, monkeypatch, capsys):
    monkeypatch.setattr(cli, "ABXR_API_TOKEN", None)
    monkeypatch.setattr(sys, "argv", ["abxr-cli", "devices", "list"])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 1
    assert "API Token is required" in capsys.readouterr().out
    assert api.requests == []


def test_a_v2_api_url_is_refused(api, capsys):
    assert run(["-u", "https://api.xrdm.app/api/v2", "devices", "list"]) == 1
    assert "points at v2" in capsys.readouterr().out


class TestBundleResumeRefusals:
    def test_a_bundle_that_is_not_pending(self, api, workdir, capsys):
        api.reply("GET /app-bundles/{appBundleId}", {"id": "b1", "status": "finalized", "appBuild": {}})

        assert run(["app_bundles", "resume", "b1", "app.apk", "bundle", "-s"]) == 1
        assert "Only 'pending' bundles can be resumed" in capsys.readouterr().out
        assert api.v3_operations == ["GET /app-bundles/{appBundleId}"]

    def test_a_different_build_file(self, api, workdir, capsys):
        api.reply("GET /app-bundles/{appBundleId}", {"id": "b1", "status": "pending",
                                                      "appBuild": {"checksum": {"value": "0" * 64}}})

        assert run(["app_bundles", "resume", "b1", "app.apk", "bundle", "-s"]) == 1
        assert "build file mismatch" in capsys.readouterr().out

    def test_the_right_build_file_is_accepted(self, api, workdir, capsys):
        api.reply("GET /app-bundles/{appBundleId}", {"id": "b1", "status": "pending",
                                                      "appBuild": {"checksum": {"value": hashlib.sha256(APK).hexdigest()}}})
        api.reply("POST /files", {"uploadId": "u1", "key": "k1", "fileId": "f1"})
        api.reply("POST /files/{fileId}/pre-sign", [{"partNumber": 1, "presignedUrl": "https://uploads.example/1"}])

        assert run(["app_bundles", "resume", "b1", "app.apk", "bundle", "-s"]) == 0
