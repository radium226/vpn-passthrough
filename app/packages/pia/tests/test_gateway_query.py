import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from radium226.vpn_passthrough.pia import curl_query
from radium226.vpn_passthrough.pia._run import run

# As the gateway gives them: hexadecimal, and base64 with its + / and =
TOKEN = "dd7d57b48e4a1f43e88c51f30d8a232c"
PAYLOAD = "eyJwb3J0IjogNTQzMjF9+/=="


@pytest.fixture
def queries() -> Iterator[tuple[str, list[dict[str, list[str]]]]]:
    """A server which answers OK and keeps the queries it gets, and its URL."""
    received: list[dict[str, list[str]]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append(parse_qs(urlparse(self.path).query))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status": "OK"}')

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/getSignature", received
    finally:
        server.shutdown()


@pytest.mark.asyncio
async def test_curl_sends_the_values_it_reads_from_its_standard_input(
    queries: tuple[str, list[dict[str, list[str]]]],
) -> None:
    url, received = queries
    command = ["curl", "--silent", "--config", "-", "-G", url]

    _, stdout = await run(command, check=True, input=curl_query({"token": TOKEN, "payload": PAYLOAD}))

    assert stdout == b'{"status": "OK"}'
    assert received == [{"token": [TOKEN], "payload": [PAYLOAD]}]
    assert not any(TOKEN in argument or PAYLOAD in argument for argument in command)


def test_a_value_which_could_break_out_of_its_quotes_is_refused() -> None:
    with pytest.raises(ValueError):
        curl_query({"token": 'abc"\nurl = "https://elsewhere'})


@pytest.mark.asyncio
async def test_the_token_goes_to_the_gateway_on_the_standard_input_of_curl(monkeypatch: pytest.MonkeyPatch) -> None:
    import radium226.vpn_passthrough.pia as pia

    calls: list[tuple[list[str], bytes | None]] = []

    async def fake_run(command: list[str], *, input: bytes | None = None, **arguments: object) -> tuple[int, bytes]:
        calls.append((command, input))
        return 0, b'{"status": "OK", "payload": "p", "signature": "s"}'

    monkeypatch.setattr(pia, "run", fake_run)

    await pia.PIABackend()._get_port_signature("10.0.0.1", TOKEN, lambda: None)

    ((command, input),) = calls
    assert not any(TOKEN in argument for argument in command)
    assert input == curl_query({"token": TOKEN})
