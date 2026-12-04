from abxr.users import UsersService
from tests.conftest import make_response


def _service(mocker):
    svc = UsersService("https://api.xrdm.app", "tok")
    svc.client = mocker.MagicMock()
    return svc


def test_create_user_sends_the_role_as_default_role_id(mocker):
    svc = _service(mocker)
    svc.client.post.return_value = make_response({"id": "u1"}, status_code=201)

    svc.create_user("Ada", "Lovelace", "ada@example.com", "r1")

    svc.client.post.assert_called_once_with(
        "https://api.xrdm.app/api/v3/users",
        headers=svc.headers,
        json={"firstName": "Ada", "lastName": "Lovelace", "email": "ada@example.com", "defaultRoleId": "r1"},
    )


def test_update_user_leaves_out_names_not_given(mocker):
    """The API accepts a name left out, but rejects one sent as null."""
    svc = _service(mocker)
    svc.client.put.return_value = make_response({"id": "u1"})

    svc.update_user("u1", "Ada", None)

    svc.client.put.assert_called_once_with(
        "https://api.xrdm.app/api/v3/users/u1",
        headers=svc.headers,
        json={"firstName": "Ada"},
    )


def test_delete_user_handles_no_content(mocker):
    svc = _service(mocker)
    svc.client.delete.return_value = make_response(status_code=204, content=b"")

    assert svc.delete_user("u1") is None
