import asyncio
import os
import stat
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from collections.abc import Callable
from pathlib import Path
from typing import AsyncIterator

from loguru import logger

from radium226.vpn_passthrough.vpn import EnterNamespace

_CONNECT_TIMEOUT = 60.0


@dataclass(frozen=True)
class ConnectionInfo:
    gateway_ip: str
    tun_ip: str
    dns_servers: list[str]


type OnReconnected = Callable[[ConnectionInfo], None]


async def _read_connection_info(reader: asyncio.StreamReader) -> ConnectionInfo | None:
    """What the --up script reports, or None once OpenVPN closed the pipe. Without DNS pushed, the gateway resolves."""
    data = await reader.readline()
    if not data:
        return None
    gateway_ip = data.decode().strip()
    tun_ip = (await reader.readline()).decode().strip()
    dns_servers: list[str] = []
    while True:
        line = (await reader.readline()).decode().strip()
        if not line:
            break
        dns_servers.append(line)
    return ConnectionInfo(gateway_ip=gateway_ip, tun_ip=tun_ip, dns_servers=dns_servers or [gateway_ip])


async def _follow_reconnections(
    reader: asyncio.StreamReader, netns_name: str, on_reconnected: OnReconnected | None
) -> None:
    """OpenVPN connects again on its own (--resolv-retry, ping-restart), and runs the --up script again when the server
    pushes other options, such as another address: the pipe stays open for these reports, which would otherwise fail
    with a broken pipe and leave the address known of the tunnel stale."""
    while (connection_info := await _read_connection_info(reader)) is not None:
        logger.info(
            "OpenVPN connected again in netns {} (gateway {}, tun_ip {}, dns {})",
            netns_name, connection_info.gateway_ip, connection_info.tun_ip, connection_info.dns_servers,
        )
        if on_reconnected is not None:
            on_reconnected(connection_info)


async def _log_stream(stream: asyncio.StreamReader, label: str) -> None:
    while True:
        line = await stream.readline()
        if not line:
            break
        logger.debug("[openvpn {}] {}", label, line.decode().rstrip())


class OpenVPN:
    @classmethod
    @asynccontextmanager
    async def connect(
        cls,
        netns_name: str,
        server_ip: str,
        server_port: int,
        credentials_path: Path,
        *,
        enter_namespace: EnterNamespace,
        ca_cert_path: Path,
        on_reconnected: OnReconnected | None = None,
    ) -> AsyncIterator[ConnectionInfo]:
        """Start OpenVPN inside the namespace and yield a :class:`ConnectionInfo` once connected.

        The ``--up`` script pipes the gateway IP then the DNS IPs (one per line,
        terminated by an empty line) so Python can write resolv.conf directly. It
        runs again each time OpenVPN connects again with other options, which
        ``on_reconnected`` is then told.
        """
        read_fd, write_fd = os.pipe()

        # The --up script:
        #   1. Writes $route_vpn_gateway as the first line.
        #   2. Writes $ifconfig_local (tun IP) as the second line.
        #   3. Iterates foreign_option_N env vars and emits each "dhcp-option DNS <ip>"
        #      value as a bare IP line.
        #   4. Writes an empty line to signal end-of-DNS.
        # Python reads all of this, then yields to the caller.
        up_script_fd, up_script_path = tempfile.mkstemp(prefix="openvpn-up-", suffix=".sh")
        os.write(up_script_fd, (
            "#!/bin/sh\n"
            f'printf "%s\\n" "$route_vpn_gateway" >&{write_fd}\n'
            f'printf "%s\\n" "$ifconfig_local" >&{write_fd}\n'
            "i=1\n"
            "while true; do\n"
            '    eval "val=\\$foreign_option_$i"\n'
            '    [ -z "$val" ] && break\n'
            '    case "$val" in\n'
            f'        "dhcp-option DNS "*) printf "%s\\n" "${{val#dhcp-option DNS }}" >&{write_fd} ;;\n'
            "    esac\n"
            "    i=$((i + 1))\n"
            "done\n"
            f'printf "\\n" >&{write_fd}\n'
            f"exec {write_fd}>&-\n"
        ).encode())
        os.fchmod(up_script_fd, stat.S_IRWXU)
        os.close(up_script_fd)

        cmd = [
            "openvpn",
            "--client",
            "--dev", "tun0",
            "--proto", "udp",
            "--remote", server_ip, str(server_port),
            "--cipher", "AES-256-CBC",
            "--data-ciphers-fallback", "AES-256-CBC",
            "--auth", "sha256",
            "--tls-client",
            "--remote-cert-tls", "server",
            "--ca", str(ca_cert_path),
            "--auth-user-pass", str(credentials_path),
            "--auth-nocache",
            # No --compress: PIA's servers send what OpenVPN 2.7 can't decompress with its stub, and every packet in is
            # dropped ("Bad compression stub (swap) decompression header byte")
            "--reneg-sec", "0",
            "--resolv-retry", "infinite",
            "--nobind",
            "--persist-key",
            "--persist-tun",
            "--disable-occ",
            "--errors-to-stderr",
            "--pull-filter", "ignore", "route-ipv6",
            "--pull-filter", "ignore", "ifconfig-ipv6",
            "--script-security", "2",
            "--up", up_script_path,
        ]

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            preexec_fn=enter_namespace,
            pass_fds=(write_fd,),
        )

        os.close(write_fd)

        log_tasks: list[asyncio.Task[None]] = []
        transport: asyncio.ReadTransport | None = None
        assert process.stdout is not None
        assert process.stderr is not None
        log_tasks.append(asyncio.create_task(_log_stream(process.stdout, "stdout")))
        log_tasks.append(asyncio.create_task(_log_stream(process.stderr, "stderr")))

        try:
            loop = asyncio.get_running_loop()
            reader = asyncio.StreamReader()
            transport, _ = await loop.connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader),
                os.fdopen(read_fd, "rb", closefd=False),
            )

            try:
                connection_info = await asyncio.wait_for(
                    _read_connection_info(reader), timeout=_CONNECT_TIMEOUT
                )
            except TimeoutError:
                raise TimeoutError(
                    f"OpenVPN did not connect within {_CONNECT_TIMEOUT}s"
                )
            if connection_info is None:
                raise RuntimeError("OpenVPN exited before connecting")
            log_tasks.append(asyncio.create_task(_follow_reconnections(reader, netns_name, on_reconnected)))

            logger.info(
                "OpenVPN connected in netns {} (gateway {}, tun_ip {}, dns {})",
                netns_name, connection_info.gateway_ip, connection_info.tun_ip, connection_info.dns_servers,
            )
            yield connection_info

        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5.0)
                except TimeoutError:
                    process.kill()
                    await process.wait()
            for task in log_tasks:
                task.cancel()
            await asyncio.gather(*log_tasks, return_exceptions=True)
            if transport is not None:
                transport.close()
            os.close(read_fd)
            os.unlink(up_script_path)
            logger.info("OpenVPN disconnected from netns {}", netns_name)
