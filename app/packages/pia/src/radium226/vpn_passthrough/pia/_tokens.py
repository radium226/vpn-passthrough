import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from loguru import logger

from ._models import Auth

# A token of PIA lasts 24 hours: one is used again for a bit less, lest it end while the tunnel starts
TOKEN_LIFETIME_SECONDS = 23 * 60 * 60


class TokenCache:
    """The tokens of PIA, several per account, as PIA keeps one forwarded port per token, kept in files readable by
    their owner only, so that each start of a tunnel doesn't ask for new ones, which PIA limits. Not being able to keep
    them is no reason to fail: it is logged."""

    def __init__(self, folder_path: Path, *, now: float | None = None) -> None:
        self._folder_path = folder_path
        self._now = now

    def _time(self) -> float:
        return time.time() if self._now is None else self._now

    def _file_path(self, auth: Auth) -> Path:
        # Named after the account without telling it
        return self._folder_path / f"{hashlib.sha256(auth.user.encode()).hexdigest()[:16]}.json"

    def _kept(self, auth: Auth) -> list[tuple[str, float]]:
        """The tokens kept for the account, still valid, from the first obtained."""
        try:
            content: Any = json.loads(self._file_path(auth).read_text())
            entries = content["tokens"] if "tokens" in content else [content]
            kept = [(str(entry["token"]), float(entry["obtained_at"])) for entry in entries]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError) as error:
            logger.warning("Could not read the tokens of PIA kept: {}", error)
            return []
        return [(token, obtained_at) for token, obtained_at in kept if self._time() - obtained_at < TOKEN_LIFETIME_SECONDS]

    def _write(self, auth: Auth, kept: list[tuple[str, float]]) -> None:
        file_path = self._file_path(auth)
        try:
            self._folder_path.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary_path = file_path.with_suffix(".tmp")
            descriptor = os.open(temporary_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w") as file:
                json.dump({"tokens": [{"token": token, "obtained_at": at} for token, at in kept]}, file)
            temporary_path.replace(file_path)
        except OSError as error:
            logger.warning("Could not keep the tokens of PIA in {}: {}", self._folder_path, error)

    def tokens(self, auth: Auth) -> list[str]:
        """The tokens kept for the account, while they are still valid."""
        return [token for token, _ in self._kept(auth)]

    def keep(self, auth: Auth, token: str) -> None:
        self._write(auth, [*self._kept(auth), (token, self._time())])

    def forget(self, auth: Auth, token: str) -> None:
        self._write(auth, [(kept, at) for kept, at in self._kept(auth) if kept != token])
