import asyncio

import pytest

from radium226.vpn_passthrough.pia._openvpn import ConnectionInfo, _follow_reconnections, _read_connection_info


def _reader(*reports: str) -> asyncio.StreamReader:
    """The pipe of the --up script, as OpenVPN leaves it after the reports: closed."""
    reader = asyncio.StreamReader()
    for report in reports:
        reader.feed_data(report.encode())
    reader.feed_eof()
    return reader


@pytest.mark.asyncio
async def test_a_report_of_the_up_script_is_read() -> None:
    connection_info = await _read_connection_info(_reader("10.174.0.1\n10.174.9.81\n10.0.0.243\n\n"))

    assert connection_info == ConnectionInfo(gateway_ip="10.174.0.1", tun_ip="10.174.9.81", dns_servers=["10.0.0.243"])


@pytest.mark.asyncio
async def test_without_dns_pushed_the_gateway_resolves() -> None:
    connection_info = await _read_connection_info(_reader("10.174.0.1\n10.174.9.81\n\n"))

    assert connection_info is not None and connection_info.dns_servers == ["10.174.0.1"]


@pytest.mark.asyncio
async def test_each_connection_after_the_first_is_told() -> None:
    reader = _reader("10.174.0.1\n10.174.9.81\n\n", "10.174.0.1\n10.174.0.5\n10.0.0.243\n\n")
    reconnections: list[ConnectionInfo] = []

    assert await _read_connection_info(reader) is not None
    await _follow_reconnections(reader, "piracy", reconnections.append)

    assert reconnections == [ConnectionInfo(gateway_ip="10.174.0.1", tun_ip="10.174.0.5", dns_servers=["10.0.0.243"])]
