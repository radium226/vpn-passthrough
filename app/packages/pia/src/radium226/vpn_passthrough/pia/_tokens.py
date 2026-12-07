import hashlib
import json
import os
import time
from pathlib import Path

from loguru import logger

from ._models import Auth

# A token of PIA lasts 24 hours: one is used again for a bit less, lest it end while the tunnel starts
TOKEN_LIFETIME_SECONDS = 23 * 60 * 60


class TokenCache:
    """The tokens of PIA, one per account, kept in files readable by their owner only, so that each start of a tunnel
    doesn't ask for a new one, which PIA limits. Not being able to keep one is no reason to fail: it is logged."""

    def __init__(self, folder_path: Path, *, now: float | None = None) -> None:
        self._folder_path = folder_path
        self._now = now

    def _time(self) -> float:
        return time.time() if self._now is None else self._now

    def _file_path(self, auth: Auth) -> Path:
        # Named after the account without telling it
        return self._folder_path / f"{hashlib.sha256(auth.user.encode()).hexdigest()[:16]}.json"

    def token(self, auth: Auth) -> str | None:
        """The token kept for the account, while it is still valid."""
        try:
            kept = json.loads(self._file_path(auth).read_text())
            token, obtained_at = str(kept["token"]), float(kept["obtained_at"])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as error:
            logger.warning("Could not read the token of PIA kept: {}", error)
            return None
        if self._time() - obtained_at >= TOKEN_LIFETIME_SECONDS:
            return None
        return token

    def keep(self, auth: Auth, token: str) -> None:
        file_path = self._file_path(auth)
        try:
            self._folder_path.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary_path = file_path.with_suffix(".tmp")
            descriptor = os.open(temporary_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w") as file:
                json.dump({"token": token, "obtained_at": self._time()}, file)
            temporary_path.replace(file_path)
        except OSError as error:
            logger.warning("Could not keep the token of PIA in {}: {}", self._folder_path, error)

    def forget(self, auth: Auth) -> None:
        try:
            self._file_path(auth).unlink(missing_ok=True)
        except OSError as error:
            logger.warning("Could not forget the token of PIA kept: {}", error)
