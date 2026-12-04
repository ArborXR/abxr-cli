import pytest

from abxr.videos import VideosService
from tests.conftest import make_response


def _service(mocker):
    svc = VideosService("https://api.xrdm.app", "tok")
    svc.client = mocker.MagicMock()
    return svc


def _current(video_type, display=None, packing=None, mapping=None):
    return {
        "id": "v1", "name": "Orientation", "description": "Day one", "tags": ["Room 4"],
        "details": {"videoType": video_type, "videoMapping": mapping, "videoDisplay": display,
                    "videoPacking": packing, "audioEncoding": "STEREO"},
    }


def _update(mocker, current, **given):
    svc = _service(mocker)
    svc.client.get.return_value = make_response(current)
    svc.client.put.return_value = make_response(current)
    args = dict(name=None, description=None, video_type=None, video_mapping=None, video_display=None,
                video_package=None, audio_encoding=None, tags=None)
    args.update(given)

    svc.update_video("v1", **args)

    url = svc.client.put.call_args.args[0]
    assert url == "https://api.xrdm.app/api/v3/videos/v1"
    return svc.client.put.call_args.kwargs["json"]


class TestUpdate:
    def test_keeps_current_values_not_given(self, mocker):
        payload = _update(mocker, _current("TwoDimensional"), name="Welcome")

        assert payload == {"name": "Welcome", "description": "Day one", "videoType": "TwoDimensional",
                           "audioEncoding": "STEREO", "tags": ["Room 4"]}

    def test_a_360_stereoscopic_video_keeps_mapping_display_and_packing(self, mocker):
        current = _current("ThreeSixty", display="Stereoscopic", packing="TOP_BOTTOM", mapping="EQUIRECTANGULAR")

        payload = _update(mocker, current, video_package="LEFT_RIGHT")

        assert (payload["videoMapping"], payload["videoDisplay"], payload["videoPacking"]) == \
               ("EQUIRECTANGULAR", "Stereoscopic", "LEFT_RIGHT")

    def test_monoscopic_videos_send_no_packing(self, mocker):
        payload = _update(mocker, _current("ThreeSixty", display="Monoscopic", mapping="CUBEMAP"))

        assert "videoPacking" not in payload
        assert payload["videoDisplay"] == "Monoscopic"

    def test_changing_to_2d_drops_mapping_and_display(self, mocker):
        current = _current("ThreeSixty", display="Stereoscopic", packing="TOP_BOTTOM", mapping="EQUIRECTANGULAR")

        payload = _update(mocker, current, video_type="TwoDimensional")

        assert not {"videoMapping", "videoDisplay", "videoPacking"} & set(payload)

    def test_tags_given_replace_the_current_ones(self, mocker):
        assert _update(mocker, _current("TwoDimensional"), tags=[])["tags"] == []
        assert _update(mocker, _current("TwoDimensional"), tags=["A", "B"])["tags"] == ["A", "B"]


def test_upload_sends_only_the_fields_given(mocker):
    svc = _service(mocker)
    svc.client.post.return_value = make_response({"uploadId": "u1", "key": "k1", "videoId": "v1"})

    svc._initiate_upload("video.mp4", "TwoDimensional", None, None, None, "STEREO")

    assert svc.client.post.call_args.kwargs["json"] == {"filename": "video.mp4", "videoType": "TwoDimensional",
                                                       "audioEncoding": "STEREO"}


@pytest.mark.parametrize("method, action", [("add_tags_to_video", "attach"), ("remove_tags_to_video", "detach")])
def test_tags_handle_no_content(mocker, method, action):
    svc = _service(mocker)
    svc.client.patch.return_value = make_response(status_code=204, content=b"")

    assert getattr(svc, method)("v1", ["Room 4"]) is None

    svc.client.patch.assert_called_once_with(f"https://api.xrdm.app/api/v3/videos/v1/tags/{action}",
                                             headers=svc.headers, json={"tags": ["Room 4"]})
