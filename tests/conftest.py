import sys
import zipfile
from unittest.mock import MagicMock

import pytest


BASE_URL = "https://api.xrdm.app"
TOKEN = "test-token"


@pytest.fixture
def base_url():
    return BASE_URL


@pytest.fixture
def token():
    return TOKEN


def make_response(json_data=None, status_code=200, content=b'{}', headers=None):
    response = MagicMock()
    response.status_code = status_code
    response.ok = 200 <= status_code < 300
    response.content = content
    response.headers = headers or {}
    response.json.return_value = json_data if json_data is not None else {}
    response.raise_for_status = MagicMock()
    if status_code >= 400:
        from requests import HTTPError
        response.raise_for_status.side_effect = HTTPError(response=response)
    return response


@pytest.fixture
def mock_client(mocker):
    """Patch the `client` attribute on every ApiService subclass instance."""
    return mocker.MagicMock()


@pytest.fixture
def patched_requests(mocker):
    """Replace the module-level `requests` import used by ApiService."""
    return mocker.patch("abxr.api_service.requests")


# --- Running the CLI against the fake API (tests/fake_api.py) -------------------------------------------------------

APK = b"PK\x03\x04 a tiny apk"
VIDEO = b"\x00\x00\x00\x18ftypmp42 a tiny video"


@pytest.fixture
def api(monkeypatch):
    """A FakeApi in place of every ApiService's HTTP session."""
    from abxr import api_service
    from tests.fake_api import FakeApi

    fake = FakeApi()
    monkeypatch.setattr(api_service, "_build_client", lambda: fake)
    return fake


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    """The current folder, holding the files the upload and automations commands need."""
    (tmp_path / "app.apk").write_bytes(APK)
    (tmp_path / "video.mp4").write_bytes(VIDEO)
    (tmp_path / "config.json").write_text('{"level": 1}')
    with zipfile.ZipFile(tmp_path / "apk-only.zip", "w") as z:
        z.writestr("app.apk", APK)
    with zipfile.ZipFile(tmp_path / "with-obb.zip", "w") as z:
        z.writestr("app.apk", APK)
        z.writestr("main.1.com.acme.trainer.obb", b"obb data")
    bundle = tmp_path / "bundle"
    (bundle / "content").mkdir(parents=True)
    (bundle / "content" / "level1.dat").write_bytes(b"level one")
    (tmp_path / "automations.yml").write_text(
        "automations:\n"
        "  - {name: Relaunch, when: {foreground_app: com.oculus.vrshell}, then: {launch_app: app.xrdm.launcher},\n"
        "     targets: {groups: [g1]}}\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def run_cli(argv):
    """Run the CLI with argv (after -t tok -f json); returns its exit code, 0 when it returned normally."""
    from abxr import cli

    sys.argv = ["abxr-cli", "-t", "tok", "-f", "json", *argv]
    try:
        cli.main()
    except SystemExit as exit_:
        return exit_.code or 0
    return 0
