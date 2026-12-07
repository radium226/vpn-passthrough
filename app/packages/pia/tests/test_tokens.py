import stat
from pathlib import Path

import pytest

from radium226.vpn_passthrough.pia import PIABackend, PortSignatureError
from radium226.vpn_passthrough.pia import _models as models
from radium226.vpn_passthrough.pia._tokens import TOKEN_LIFETIME_SECONDS, TokenCache
from radium226.vpn_passthrough.vpn import EnterNamespace

AUTH = models.Auth(user=models.User("p1234567"), password=models.Password("secret"))
SIGNED = models.PayloadAndSignature(payload=models.Payload("eyJwb3J0IjogNTQzMjF9"), signature=models.Signature("s"))


def test_tokens_kept_are_used_again_while_they_are_valid(tmp_path: Path) -> None:
    TokenCache(tmp_path, now=1000.0).keep(AUTH, "first")
    TokenCache(tmp_path, now=2000.0).keep(AUTH, "second")

    assert TokenCache(tmp_path, now=1000.0 + TOKEN_LIFETIME_SECONDS - 1).tokens(AUTH) == ["first", "second"]
    assert TokenCache(tmp_path, now=1000.0 + TOKEN_LIFETIME_SECONDS).tokens(AUTH) == ["second"]


def test_a_token_kept_by_the_version_which_kept_one_is_used_again(tmp_path: Path) -> None:
    tokens = TokenCache(tmp_path, now=1000.0)
    tokens.keep(AUTH, "token")
    (file_path,) = tmp_path.iterdir()
    file_path.write_text('{"token": "old", "obtained_at": 1000.0}')

    assert tokens.tokens(AUTH) == ["old"]


def test_a_token_is_kept_readable_by_its_owner_only_and_without_the_account_in_its_name(tmp_path: Path) -> None:
    TokenCache(tmp_path / "pia").keep(AUTH, "token")

    (file_path,) = (tmp_path / "pia").iterdir()
    assert stat.S_IMODE(file_path.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "pia").stat().st_mode) == 0o700
    assert AUTH.user not in file_path.name


def test_a_token_forgotten_is_no_longer_used(tmp_path: Path) -> None:
    tokens = TokenCache(tmp_path)
    tokens.keep(AUTH, "first")
    tokens.keep(AUTH, "second")

    tokens.forget(AUTH, "first")

    assert tokens.tokens(AUTH) == ["second"]


def test_a_token_which_cannot_be_kept_fails_nothing(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("")
    tokens = TokenCache(tmp_path / "file" / "pia")

    tokens.keep(AUTH, "token")

    assert tokens.tokens(AUTH) == []


class FakeBackend(PIABackend):
    """A backend whose gateway signs a port for the tokens it knows, and whose PIA gives out new tokens in order."""

    def __init__(self, valid_tokens: set[str], new_tokens: list[str]) -> None:
        self.valid_tokens = valid_tokens
        self.new_tokens = new_tokens
        self.tokens_asked = 0

    async def _get_auth_token(self, auth: models.Auth) -> str:
        self.tokens_asked += 1
        return self.new_tokens.pop(0)

    async def _get_port_signature(
        self, gateway_ip: str, token: str, enter_namespace: EnterNamespace
    ) -> models.PayloadAndSignature:
        if token not in self.valid_tokens:
            raise PortSignatureError("invalid token")
        return SIGNED

    async def _bind_port(
        self, gateway_ip: str, pas: models.PayloadAndSignature, enter_namespace: EnterNamespace
    ) -> None:
        pass


@pytest.fixture
def token_folder_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import radium226.vpn_passthrough.pia as pia

    monkeypatch.setattr(pia, "_TOKEN_CACHE_FOLDER_PATH", tmp_path)
    monkeypatch.setattr(pia, "_TOKENS_IN_USE", set())
    return tmp_path


@pytest.mark.asyncio
async def test_a_port_is_forwarded_with_the_token_kept_without_asking_pia_for_one(token_folder_path: Path) -> None:
    TokenCache(token_folder_path).keep(AUTH, "kept")
    backend = FakeBackend(valid_tokens={"kept"}, new_tokens=[])

    forwarded_port = await backend._allocate_forwarded_port("10.0.0.1", AUTH, lambda: None)

    assert forwarded_port.number == 54321
    assert backend.tokens_asked == 0


@pytest.mark.asyncio
async def test_a_kept_token_which_the_gateway_refuses_is_replaced(token_folder_path: Path) -> None:
    TokenCache(token_folder_path).keep(AUTH, "kept")
    backend = FakeBackend(valid_tokens={"new"}, new_tokens=["new"])

    await backend._allocate_forwarded_port("10.0.0.1", AUTH, lambda: None)

    assert backend.tokens_asked == 1
    assert TokenCache(token_folder_path).tokens(AUTH) == ["new"]


@pytest.mark.asyncio
async def test_a_new_token_is_kept_for_the_next_start(token_folder_path: Path) -> None:
    backend = FakeBackend(valid_tokens={"new"}, new_tokens=["new"])

    await backend._allocate_forwarded_port("10.0.0.1", AUTH, lambda: None)

    assert TokenCache(token_folder_path).tokens(AUTH) == ["new"]


@pytest.mark.asyncio
async def test_ports_forwarded_at_once_each_get_a_token_of_their_own(token_folder_path: Path) -> None:
    TokenCache(token_folder_path).keep(AUTH, "kept")
    backend = FakeBackend(valid_tokens={"kept", "new"}, new_tokens=["new"])

    first = await backend._allocate_forwarded_port("10.0.0.1", AUTH, lambda: None)
    second = await backend._allocate_forwarded_port("10.0.0.1", AUTH, lambda: None)

    assert (first.token, second.token) == ("kept", "new")
    assert TokenCache(token_folder_path).tokens(AUTH) == ["kept", "new"]


@pytest.mark.asyncio
async def test_the_tokens_kept_are_used_again_by_the_ports_of_the_next_start(token_folder_path: Path) -> None:
    import radium226.vpn_passthrough.pia as pia

    TokenCache(token_folder_path).keep(AUTH, "first")
    TokenCache(token_folder_path).keep(AUTH, "second")
    backend = FakeBackend(valid_tokens={"first", "second"}, new_tokens=[])

    first = await backend._allocate_forwarded_port("10.0.0.1", AUTH, lambda: None)
    second = await backend._allocate_forwarded_port("10.0.0.1", AUTH, lambda: None)
    pia._TOKENS_IN_USE.discard(first.token)
    third = await backend._allocate_forwarded_port("10.0.0.1", AUTH, lambda: None)

    assert (first.token, second.token, third.token) == ("first", "second", "first")
    assert backend.tokens_asked == 0
