import httpx
import pytest

from radium226.vpn_passthrough.pia import _requested


def _transport(*answers: httpx.Response | Exception) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    """A transport which gives the answers in order, raising those which are errors, and keeps the requests."""
    requests: list[httpx.Request] = []
    remaining = list(answers)

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        answer = remaining.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return httpx.MockTransport(handle), requests


@pytest.mark.asyncio
async def test_a_request_which_fails_to_connect_is_tried_again() -> None:
    transport, requests = _transport(
        httpx.ConnectError("All connection attempts failed"),
        httpx.ConnectTimeout("timed out"),
        httpx.Response(200, text="servers"),
    )

    response = await _requested("GET", "https://pia.example/servers", first_delay=0.01, transport=transport)

    assert response.text == "servers"
    assert len(requests) == 3


@pytest.mark.asyncio
async def test_a_request_which_keeps_failing_fails_once_the_time_has_passed() -> None:
    transport, requests = _transport(*[httpx.ConnectError("All connection attempts failed")] * 10)

    with pytest.raises(httpx.ConnectError):
        await _requested(
            "GET", "https://pia.example/servers", retry_duration=0.05, first_delay=0.01, transport=transport
        )

    assert 1 < len(requests) < 10


@pytest.mark.asyncio
async def test_an_answer_which_is_an_error_is_not_tried_again() -> None:
    transport, requests = _transport(httpx.Response(401), httpx.Response(200))

    with pytest.raises(httpx.HTTPStatusError):
        await _requested("POST", "https://pia.example/token", first_delay=0.01, transport=transport)

    assert len(requests) == 1


@pytest.mark.asyncio
async def test_a_request_answered_that_too_many_came_is_tried_again_as_late_as_asked() -> None:
    transport, requests = _transport(
        httpx.Response(429, headers={"Retry-After": "0.02"}), httpx.Response(200, text="token")
    )

    response = await _requested("POST", "https://pia.example/token", first_delay=10.0, transport=transport)

    assert response.text == "token"
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_a_request_asked_to_wait_past_the_time_left_fails_at_once() -> None:
    transport, requests = _transport(httpx.Response(429, headers={"Retry-After": "3600"}), httpx.Response(200))

    with pytest.raises(httpx.HTTPStatusError):
        await _requested("POST", "https://pia.example/token", retry_duration=1.0, transport=transport)

    assert len(requests) == 1
