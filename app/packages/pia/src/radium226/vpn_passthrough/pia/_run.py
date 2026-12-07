import asyncio
from collections.abc import Callable
from typing import Any

from loguru import logger


async def run(
    command: list[str],
    *,
    check: bool = False,
    preexec_fn: Callable[[], Any] | None = None,
    input: bytes | None = None,
) -> tuple[int, bytes]:
    """Run the command, handing it input on its standard input: what is secret goes there, as the command line is
    logged, put in the error of a command which fails, and readable by any process while it runs."""
    logger.debug("Running: {}", " ".join(command))
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.DEVNULL if input is None else asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        preexec_fn=preexec_fn,
    )
    stdout, stderr = await process.communicate(input)
    for line in stderr.decode().splitlines():
        logger.debug("[stderr] {}", line)
    if check and process.returncode != 0:
        raise RuntimeError(
            f"Command {command!r} failed with exit code {process.returncode}"
        )
    return process.returncode or 0, stdout
