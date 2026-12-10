import base64
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.request import Request

import pytest
import requests
import yaml
from macaroonbakery import bakery, httpbakery
from pymacaroons import Macaroon

from jujumate.client.juju_client import JujuClient, JujuClientError

CONTROLLER_UUID = "12345678-0000-0000-0000-000000000000"
ENDPOINTS = ["controller.example:17070", "192.0.2.1:17070"]


@pytest.fixture
def juju_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("JUJU_DATA", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    config = {
        "current-controller": "test",
        "controllers": {"test": {"uuid": CONTROLLER_UUID, "api-endpoints": ENDPOINTS}},
    }
    (tmp_path / "controllers.yaml").write_text(yaml.safe_dump(config))
    (tmp_path / "cookies").mkdir()
    return tmp_path


def _write_account(juju_data: Path, **account: str) -> None:
    (juju_data / "accounts.yaml").write_text(yaml.safe_dump({"controllers": {"test": account}}))


def _connection() -> MagicMock:
    connection = MagicMock(endpoint=ENDPOINTS[0], close=AsyncMock(), username=None)
    connection.info = {
        "server-version": "3.6.1",
        "user-info": {"identity": "person@external"},
    }
    return connection


@pytest.mark.asyncio
@pytest.mark.parametrize("controller_name", ["test", None])
async def test_connect_uses_cached_macaroon(juju_data: Path, controller_name: str | None):
    # GIVEN a Juju CLI external account with cookies scoped to the controller UUID
    _write_account(juju_data, user="person@external")
    macaroon = Macaroon(identifier="test-login", key="test-key")
    value = base64.b64encode(json.dumps([bakery.macaroon_to_dict(macaroon)]).encode()).decode()
    cookies = [
        {
            "Domain": domain,
            "Name": name,
            "Path": "/",
            "Value": cookie_value,
            "Secure": False,
            "HostOnly": True,
        }
        for domain, name, cookie_value in [
            (CONTROLLER_UUID, "macaroon-test", value),
            (CONTROLLER_UUID, "unrelated", "example"),
            ("id.example", "identity", "example"),
        ]
    ]
    (juju_data / "cookies/test.json").write_text(json.dumps(cookies))

    # WHEN JujuMate connects through libjuju
    with (
        patch("juju.client.connection.Connection.connect", new_callable=AsyncMock) as connect,
        patch("juju.controller.Controller.update_endpoints", new_callable=AsyncMock),
    ):
        connect.return_value = _connection()
        async with JujuClient(controller_name):
            pass

    # THEN the login uses the UUID cookie only at the configured API hosts
    kwargs = connect.call_args.kwargs
    assert kwargs["username"] is None
    assert kwargs["password"] is None
    jar = kwargs["bakery_client"].cookies
    for endpoint in ENDPOINTS:
        request = Request(f"https://{endpoint}/")
        jar.add_cookie_header(request)
        assert request.get_header("Cookie") == f"macaroon-test={value}"
        assert httpbakery.extract_macaroons(request)[0][0].identifier == macaroon.identifier
    for url in [
        "https://sub.controller.example:17070/",
        "https://controller.example:17071/",
        "http://controller.example:17070/",
    ]:
        request = Request(url)
        jar.add_cookie_header(request)
        assert request.get_header("Cookie") is None

    # Bakery's HTTP client copies the jar. The aliases are only for API login.
    with requests.Session() as session:
        request = requests.Request("POST", f"https://{ENDPOINTS[0]}/", cookies=jar)
        assert "Cookie" not in session.prepare_request(request).headers


@pytest.mark.asyncio
async def test_controller_uses_authenticated_username_for_model_listing(juju_data: Path):
    # GIVEN an external identity returned by the controller at login
    _write_account(juju_data, user="person@external")
    connection = _connection()
    list_models = AsyncMock(return_value=MagicMock(results=[]))

    # WHEN connecting and listing models
    with (
        patch("juju.client.connection.Connection.connect", return_value=connection),
        patch("juju.controller.Controller.update_endpoints", new_callable=AsyncMock),
        patch("juju.controller.client.ModelManagerFacade.from_connection") as from_connection,
    ):
        from_connection.return_value.ListModelSummaries = list_models
        async with JujuClient("test") as client:
            await client.list_model_names()

    # THEN the list call uses the server-authenticated identity
    list_models.assert_awaited_once_with(user_tag="user-person@external", all_=False)


@pytest.mark.asyncio
async def test_connect_retains_password_login(juju_data: Path):
    # GIVEN a local account with a password
    _write_account(juju_data, user="admin", password="example")
    connection = _connection()
    connection.username = "admin"

    # WHEN JujuMate connects
    with (
        patch("juju.client.connection.Connection.connect", return_value=connection) as connect,
        patch("juju.controller.Controller.update_endpoints", new_callable=AsyncMock),
    ):
        async with JujuClient("test"):
            pass

    # THEN libjuju receives the stored credentials
    assert connect.call_args.kwargs["username"] == "admin"
    assert connect.call_args.kwargs["password"] == "example"


@pytest.mark.asyncio
async def test_connect_reports_when_cached_login_needs_refresh(juju_data: Path):
    # GIVEN a controller requesting a new macaroon discharge
    _write_account(juju_data, user="person@external")
    connection = _connection()
    connection.info = {"bakery-discharge-required": {}}

    # WHEN JujuMate connects
    with (
        patch("juju.client.connection.Connection.connect", return_value=connection),
        pytest.raises(JujuClientError, match="juju login -c test"),
    ):
        await JujuClient("test").connect()

    # THEN the failed connection is closed
    connection.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("info", [{}, {"server-version": "3.6.1"}])
async def test_connect_does_not_hide_unrelated_key_errors(juju_data: Path, info: dict):
    # GIVEN a malformed login response or a failure resolving the endpoint
    _write_account(juju_data, user="person@external")
    connection = _connection()
    connection.info = info

    # WHEN JujuMate connects
    with (
        patch("juju.client.connection.Connection.connect", return_value=connection),
        patch(
            "juju.controller.Controller.update_endpoints",
            side_effect=KeyError("addresses"),
        ),
        pytest.raises(KeyError),
    ):
        client = JujuClient("test")
        try:
            await client.connect()
        finally:
            await client.disconnect()
