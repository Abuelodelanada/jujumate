from copy import copy
from http.cookiejar import CookieJar
from typing import Any, cast
from urllib.parse import urlsplit
from urllib.request import Request

from juju.client.gocookies import GoCookieJar
from juju.client.jujudata import API_ENDPOINTS_KEY, FileJujuData
from juju.controller import Controller
from juju.errors import JujuAuthError


class _ControllerCookieJar(GoCookieJar):
    def __init__(self, cookies: GoCookieJar, uuid: str, endpoints: list[str]) -> None:
        super().__init__(cookies.filename)
        self._endpoints = set(endpoints)
        self._uuid_host = f"{uuid}.local"
        # Keep UUID aliases out of jar iteration. The bakery HTTP client copies
        # this jar for discharge requests without preserving cookie policies.
        self._api_cookies = CookieJar()
        for cookie in cookies:
            self.set_cookie(cookie)
            if (
                cookie.domain == uuid
                and not cookie.domain_specified
                and cookie.name.startswith("macaroon-")
            ):
                alias = copy(cookie)
                alias.domain = self._uuid_host
                alias.secure = True
                self._api_cookies.set_cookie(alias)

    def add_cookie_header(self, request: Any) -> None:
        super().add_cookie_header(request)
        if (
            not isinstance(request, Request)
            or request.type != "https"
            or request.host not in self._endpoints
        ):
            return

        # The CLI scopes API macaroons to the controller UUID across HA
        # members, while libjuju looks up cookies using the API endpoint.
        path = urlsplit(request.full_url).path
        api_request = Request(f"https://{self._uuid_host}{path}")
        self._api_cookies.add_cookie_header(api_request)
        if header := api_request.get_header("Cookie"):
            existing = request.get_header("Cookie")
            request.add_unredirected_header(
                "Cookie", f"{header}; {existing}" if existing else header
            )


class _JujuData(FileJujuData):
    def cookies_for_controller(self, controller_name: str) -> GoCookieJar:
        try:
            jar = super().cookies_for_controller(controller_name)
        except FileNotFoundError:
            return GoCookieJar()

        controller = self.controllers()[controller_name]
        return _ControllerCookieJar(jar, controller["uuid"], controller[API_ENDPOINTS_KEY])


class JujuController(Controller):
    def __init__(self) -> None:
        self._data = _JujuData()
        super().__init__(jujudata=self._data)

    async def connect_from_cli(self, controller_name: str | None) -> None:
        self._data.refresh()
        name = controller_name or self._data.current_controller()
        account = self._data.accounts().get(name, {})
        if account.get("password"):
            await self.connect(name)
            return

        # Libjuju requires both keyword arguments even when its transport will
        # authenticate with the bakery client and the Juju CLI's cookie jar.
        try:
            await self.connect(name, username=None, password=None)
        except KeyError as exc:
            if exc.args != ("server-version",):
                raise
            info = cast("dict[str, Any]", self.connection().info)
            if "bakery-discharge-required" not in info:
                raise
            await self.disconnect()
            raise JujuAuthError(
                f"Run 'juju login -c {name}' to refresh the Juju CLI session"
            ) from exc

    def get_current_username(self) -> str | None:
        # The login RPC authenticates the user, but libjuju's connection
        # leaves its username unset when using macaroons.
        connection = self.connection()
        info = cast("dict[str, Any]", connection.info)
        return connection.username or info.get("user-info", {}).get("identity")
