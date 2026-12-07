import os
from pathlib import Path

import pytest

from radium226.vpn_passthrough.server.namespace import Namespace


@pytest.mark.asyncio
async def test_a_namespace_is_its_own_as_soon_as_it_is_made(tmp_path: Path) -> None:
    host_network = os.readlink("/proc/self/ns/net")
    host_mounts = os.readlink("/proc/self/ns/mnt")

    async with Namespace.create("tunnel", base_folder_path=tmp_path) as namespace:
        assert os.readlink(f"/proc/{namespace.pid}/ns/net") != host_network
        assert os.readlink(f"/proc/{namespace.pid}/ns/mnt") != host_mounts

    assert not (tmp_path / "tunnel").exists()
