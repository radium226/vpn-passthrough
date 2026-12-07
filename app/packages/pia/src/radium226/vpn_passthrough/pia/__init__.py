import asyncio
import base64
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from loguru import logger

from radium226.vpn_passthrough.vpn import Region, Session, EnterNamespace

from ._credentials import credentials_file
from ._tokens import TokenCache
from ._models import Auth, ForwardedPort, Password, Payload, PayloadAndSignature, Signature, User
from ._run import run

__all__ = [
    "Auth",
    "ForwardedPort",
    "Password",
    "Payload",
    "PayloadAndSignature",
    "PIABackend",
    "PIASession",
    "PortSignatureError",
    "Signature",
    "User",
    "connect",
    "curl_query",
    "fetch_regions",
    "Region",
]
from ._openvpn import ConnectionInfo, OpenVPN

# The API of the gateway answers in a second: one which doesn't is a tunnel letting nothing through
_CURL_TIMEOUT_SECONDS = 30

_DEFAULT_CA_CERT_PATH = Path(__file__).parent / "ca.rsa.4096.crt"
_SERVER_LIST_URL = "https://serverlist.piaservers.net/vpninfo/servers/v6"
# Where the tokens of PIA are kept between the starts of the tunnels, and of the daemon, readable by root only
_TOKEN_CACHE_FOLDER_PATH = Path("/var/lib/vpn-passthrough/pia")
# The tokens of the ports the daemon forwards, by all its tunnels: as PIA keeps one port per token, a port forwarded
# with the token of another would end that one
_TOKENS_IN_USE: set[str] = set()


class PortSignatureError(RuntimeError):
    pass


def curl_query(values: dict[str, str]) -> bytes:
    """A config of curl, read from its standard input by --config -, which adds the values to the query of its URL: the
    token, or what binds a port, is so neither on its command line nor in the logs."""
    lines = []
    for name, value in values.items():
        if any(character in value for character in '"\\\n\r'):
            raise ValueError(f"The value of {name} can't be quoted in a config of curl")
        lines.append(f'data-urlencode = "{name}={value}"\n')
    return "".join(lines).encode()


def _gateway_command(gateway_ip: str, endpoint: str) -> list[str]:
    # The gateway is only reachable from inside the namespace and uses a self-signed certificate, so it is reached by
    # curl run inside the namespace, which reads the query, secret, from its standard input
    return [
        "curl", "--silent", "--insecure", "--max-time", str(_CURL_TIMEOUT_SECONDS), "--config", "-", "-G",
        f"https://{gateway_ip}:19999/{endpoint}",
    ]


# How long a request to PIA is tried again while it fails to connect, times out, or is answered that too many came, and
# the longest it waits between two tries but for what PIA asks
_REQUEST_RETRY_DURATION = 60.0
_REQUEST_RETRY_MAX_DELAY = 10.0
_TOO_MANY_REQUESTS = 429

_TOKEN_URL = "https://privateinternetaccess.com/api/client/v2/token"


def _asked_delay(response: httpx.Response) -> float | None:
    """The seconds PIA asks to wait before trying again, when it says so as a number."""
    try:
        return float(response.headers["Retry-After"])
    except (KeyError, ValueError):
        return None


async def _requested(
    method: str,
    url: str,
    *,
    retry_duration: float = _REQUEST_RETRY_DURATION,
    first_delay: float = 1.0,
    transport: httpx.AsyncBaseTransport | None = None,
    **arguments: Any,
) -> httpx.Response:
    """The answer of PIA to a request, tried again, waiting twice as long each time, or as long as PIA asks, while it
    fails to connect, times out, or is answered that too many came, until retry_duration has passed. An answer which
    is another error is raised at once."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + retry_duration
    delay = first_delay
    while True:
        try:
            async with httpx.AsyncClient(transport=transport) as http:
                response = await http.request(method, url, timeout=10.0, **arguments)
        except httpx.TransportError as error:
            failure: Exception = error
            wait = delay
        else:
            if response.status_code != _TOO_MANY_REQUESTS:
                response.raise_for_status()
                return response
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as error:
                failure = error
            wait = _asked_delay(response) or delay
        if loop.time() + wait > deadline:
            raise failure
        logger.warning("Request to {} failed ({!r}), trying again in {}s", url, failure, wait)
        await asyncio.sleep(wait)
        delay = min(delay * 2, _REQUEST_RETRY_MAX_DELAY)


def _auth_from_credentials(credentials: dict[str, str]) -> Auth:
    return Auth(user=User(credentials["username"]), password=Password(credentials["password"]))


class PIABackend:

    _REBIND_INTERVAL = 30.0

    @staticmethod
    async def _fetch_regions() -> list[Region]:
        response = await _requested("GET", _SERVER_LIST_URL)
        data = json.loads(response.text.split("\n", 1)[0])
        return [
            Region(
                id=region["id"],
                name=region["name"],
                country=region["country"],
                port_forward=region.get("port_forward", False),
            )
            for region in data.get("regions", [])
        ]

    @staticmethod
    async def _fetch_server(region_id: str) -> tuple[str, int]:
        response = await _requested("GET", _SERVER_LIST_URL)
        data = json.loads(response.text.split("\n", 1)[0])
        ports: list[int] = data.get("groups", {}).get("ovpnudp", [{}])[0].get("ports", [1198])
        for region in data.get("regions", []):
            if region["id"] == region_id:
                servers = region["servers"].get("ovpnudp", [])
                if not servers:
                    raise ValueError(f"No OpenVPN UDP servers for region {region_id!r}")
                ip: str = servers[0]["ip"]
                port: int = ports[0]
                logger.debug("PIA server for region {}: {}:{}", region_id, ip, port)
                return ip, port
        raise ValueError(f"Region {region_id!r} not found in PIA server list")

    async def _get_auth_token(self, auth: Auth) -> str:
        response = await _requested(
            "POST", _TOKEN_URL, data={"username": auth.user, "password": auth.password}
        )
        return response.json()["token"]

    async def _get_port_signature(
        self,
        gateway_ip: str, 
        token: 
        str, 
        enter_namespace: EnterNamespace,
    ) -> PayloadAndSignature:
        _, stdout = await run(
            _gateway_command(gateway_ip, "getSignature"),
            check=True,
            preexec_fn=enter_namespace,
            input=curl_query({"token": token}),
        )
        data = json.loads(stdout)
        if data.get("status") != "OK":
            raise PortSignatureError(f"The gateway refused to sign a port: {data.get('message', data)}")
        return PayloadAndSignature(
            payload=Payload(data["payload"]),
            signature=Signature(data["signature"]),
        )

    def _decode_port(self, payload: Payload) -> int:
        return json.loads(base64.b64decode(payload))["port"]

    async def _bind_port(
        self,
        gateway_ip: str,
        pas: PayloadAndSignature,
        enter_namespace: EnterNamespace,
    ) -> None:
        _, stdout = await run(
            _gateway_command(gateway_ip, "bindPort"),
            check=True,
            preexec_fn=enter_namespace,
            input=curl_query({"payload": pas.payload, "signature": pas.signature}),
        )
        data = json.loads(stdout)
        if data.get("status") != "OK":
            logger.warning("Unexpected bindPort response: {}", data)

    async def _allocate_forwarded_port(
        self,
        gateway_ip: str, auth: Auth, enter_namespace: EnterNamespace
    ) -> ForwardedPort:
        tokens = TokenCache(_TOKEN_CACHE_FOLDER_PATH)
        # Taken at once, before anything is awaited, so that two ports forwarded together don't take the same
        token = next((kept for kept in tokens.tokens(auth) if kept not in _TOKENS_IN_USE), None)
        if token is not None:
            _TOKENS_IN_USE.add(token)
            try:
                pas = await self._get_port_signature(gateway_ip, token, enter_namespace)
            except PortSignatureError as error:
                logger.info("A token kept was refused ({}): getting a new one", error)
                _TOKENS_IN_USE.discard(token)
                tokens.forget(auth, token)
                token = None
            except BaseException:
                _TOKENS_IN_USE.discard(token)
                raise
        if token is None:
            token = await self._get_auth_token(auth)
            _TOKENS_IN_USE.add(token)
            tokens.keep(auth, token)
            try:
                pas = await self._get_port_signature(gateway_ip, token, enter_namespace)
            except BaseException:
                _TOKENS_IN_USE.discard(token)
                raise
        port = self._decode_port(pas.payload)
        try:
            await self._bind_port(gateway_ip, pas, enter_namespace)
        except BaseException:
            _TOKENS_IN_USE.discard(token)
            raise
        logger.info("Forwarded port {} allocated", port)
        return ForwardedPort(number=port, payload_and_signature=pas, token=token)

    async def _rebind_loop(
        self,
        gateway_ip: str,
        forwarded_port: ForwardedPort,
        enter_namespace: EnterNamespace,
        interval: float = _REBIND_INTERVAL,
    ) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await self._bind_port(gateway_ip, forwarded_port.payload_and_signature, enter_namespace)
                logger.debug("Port {} rebound", forwarded_port.number)
            except Exception:
                logger.warning(
                    "Failed to rebind port {}, will retry in {}s",
                    forwarded_port.number,
                    interval,
                )

    @asynccontextmanager
    async def connect(
        self,
        netns_name: str,
        *,
        enter_namespace: EnterNamespace,
        credentials: dict[str, str],
        region_id: str,
    ) -> AsyncIterator[Session]:
        auth = _auth_from_credentials(credentials)
        server_ip, server_port = await self._fetch_server(region_id)
        logger.info("Connecting to PIA region {} via {}:{}", region_id, server_ip, server_port)

        sessions: list[Session] = []

        def _reconnected(connection_info: ConnectionInfo) -> None:
            for session in sessions:
                session.gateway_ip = connection_info.gateway_ip
                session.tun_ip = connection_info.tun_ip
                session.dns_servers = connection_info.dns_servers

        async with credentials_file(auth) as credentials_file_path:
            async with OpenVPN.connect(
                netns_name,
                server_ip,
                server_port,
                credentials_file_path,
                enter_namespace=enter_namespace,
                ca_cert_path=_DEFAULT_CA_CERT_PATH,
                on_reconnected=_reconnected,
            ) as connection_info:
                @asynccontextmanager
                async def _forward_port() -> AsyncIterator[int]:
                    fp = await self._allocate_forwarded_port(connection_info.gateway_ip, auth, enter_namespace)
                    task = asyncio.create_task(self._rebind_loop(connection_info.gateway_ip, fp, enter_namespace))
                    try:
                        yield fp.number
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        _TOKENS_IN_USE.discard(fp.token)

                session = Session(
                    gateway_ip=connection_info.gateway_ip,
                    tun_ip=connection_info.tun_ip,
                    dns_servers=connection_info.dns_servers,
                    forward_port=_forward_port,
                    server_ip=server_ip,
                )
                sessions.append(session)
                yield session

    async def list_regions(self) -> list[Region]:
        return await self._fetch_regions()


async def fetch_regions() -> list[Region]:
    return await PIABackend._fetch_regions()
