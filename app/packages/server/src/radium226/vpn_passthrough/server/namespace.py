import asyncio
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from loguru import logger

_TUNNEL_NAME_RE = re.compile(r'^[a-zA-Z0-9_-]{1,64}$')

# What the process of the namespace prints once unshare has made the namespaces, before it waits forever, and how long
# it may take, on a machine where everything starts at once
_READY_LINE = b"ready\n"
_READY_TIMEOUT = 30.0


class NamespaceNotReadyError(RuntimeError):
    pass


class Namespace:
    def __init__(self, name: str, base_folder_path: Path) -> None:
        self._name = name
        self._base_folder_path = base_folder_path
        self._pid: int | None = None

    @property
    def name(self) -> str:
        return self._name

    @property
    def pid(self) -> int:
        if self._pid is None:
            self._pid = int((self._base_folder_path / self._name / "pid").read_text().strip())
        return self._pid

    @property
    def directory(self) -> Path:
        return self._base_folder_path / self._name

    def enter(self) -> None:
        """Enter mount + net namespaces. Safe to use as preexec_fn."""
        for ns_type, flag in [("mnt", os.CLONE_NEWNS), ("net", os.CLONE_NEWNET)]:
            fd = os.open(f"/proc/{self.pid}/ns/{ns_type}", os.O_RDONLY | os.O_CLOEXEC)
            os.setns(fd, flag)
            os.close(fd)

    @staticmethod
    async def _wait_until_ready(proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=_READY_TIMEOUT)
        except TimeoutError:
            raise NamespaceNotReadyError(f"The namespace wasn't made within {_READY_TIMEOUT}s") from None
        if line != _READY_LINE:
            raise NamespaceNotReadyError(f"unshare failed to make the namespace (exit code {await proc.wait()})")

    @staticmethod
    @asynccontextmanager
    async def create(name: str, *, base_folder_path: Path, client_pid: int | None = None) -> AsyncIterator["Namespace"]:
        if not _TUNNEL_NAME_RE.match(name):
            raise ValueError(f"Invalid tunnel name: {name!r} (must match {_TUNNEL_NAME_RE.pattern})")
        ns_dir = base_folder_path / name
        ns_dir.mkdir(parents=True, exist_ok=True)

        cmd = [
            "unshare",
                "--net",
                "--mount",
                "--user",
                "--map-user=1000",
                "--map-group=1000",
                # Mounts of the host, made after the tunnel starts too, show up in the tunnel, while its own (its
                # resolv.conf) stay inside
                "--propagation", "slave",
            # unshare makes the namespaces before it runs this, which says so, then waits forever as the same process
            "sh", "-c", "echo ready && exec tail -f /dev/null",
        ]

        if client_pid is not None:
            cmd = ["nsenter", f"--mount=/proc/{client_pid}/ns/mnt", "--"] + cmd

        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE)

        try:
            # Until the process says so, its namespaces are still those of the host, which a tunnel set up then would
            # get its interfaces and default route put into
            await Namespace._wait_until_ready(proc)
            (ns_dir / "pid").write_text(str(proc.pid))
            yield Namespace(name, base_folder_path)
        finally:
            if proc.returncode is None:
                proc.terminate()
            await proc.wait()
            (ns_dir / "pid").unlink(missing_ok=True)
            try:
                ns_dir.rmdir()
            except OSError:
                logger.warning("Failed to remove namespace directory {}", ns_dir)
