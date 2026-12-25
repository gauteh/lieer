import json
import os
import stat
from pathlib import Path
from typing import NoReturn

import keyring
import keyring.backend
import keyring.errors
import pytest

import lieer
from lieer.remote import CredentialStore


class MockConfig:
    account = "me"
    ignore_remote_labels = []
    ignore_empty_history = False
    credential_store = CredentialStore.FILE


class MockLocal:
    loaded = True

    def __init__(self) -> None:
        self.config = MockConfig()


class MockRemoteGmi:
    dry_run = False
    verbose = False
    credentials_file = None

    def __init__(self) -> None:
        self.local = MockLocal()


class MockHistory:
    """Serves history pages by page token and counts the requests."""

    def __init__(self, pages) -> None:
        self.pages = pages
        self.requests = 0

    def list(self, userId, startHistoryId, pageToken=None):
        self.requests += 1
        assert self.requests < 10, "history pages requested in a loop"
        page = self.pages[pageToken]
        return type("Request", (), {"execute": lambda _self: page})()


class MockService:
    def __init__(self, history) -> None:
        self._history = history

    def users(self):
        return self

    def history(self):
        return self._history


def remote_with_pages(pages, ignore_empty_history):
    g = MockRemoteGmi()
    g.local.config.ignore_empty_history = ignore_empty_history
    r = lieer.Remote(g)
    r.authorized = True
    r.service = MockService(MockHistory(pages))
    return r


def test_history_follows_pages() -> None:
    pages = {
        None: {"history": [{"id": "1"}], "nextPageToken": "a"},
        "a": {"history": [{"id": "2"}]},
    }
    r = remote_with_pages(pages, False)
    assert list(r.get_history_since(1)) == [[{"id": "1"}], [{"id": "2"}]]


def test_empty_history_page_fails_by_default() -> None:
    pages = {
        None: {"history": [{"id": "1"}], "nextPageToken": "a"},
        "a": {},
    }
    r = remote_with_pages(pages, False)
    with pytest.raises(lieer.Remote.NoHistoryException):
        list(r.get_history_since(1))


def test_ignored_empty_last_page_ends() -> None:
    pages = {
        None: {"history": [{"id": "1"}], "nextPageToken": "a"},
        "a": {},
    }
    r = remote_with_pages(pages, True)
    assert list(r.get_history_since(1)) == [[{"id": "1"}]]
    assert r.service.history().requests == 2


def test_ignored_empty_page_continues_to_next() -> None:
    pages = {
        None: {"history": [{"id": "1"}], "nextPageToken": "a"},
        "a": {"nextPageToken": "b"},
        "b": {"history": [{"id": "2"}]},
    }
    r = remote_with_pages(pages, True)
    assert list(r.get_history_since(1)) == [[{"id": "1"}], [{"id": "2"}]]


def test_auth_without_client_secret_fails(monkeypatch, tmp_path) -> None:
    def flow_started(*args, **kwargs) -> None:
        pytest.fail("oauth flow started without a client secret file")

    monkeypatch.setattr(
        lieer.remote.InstalledAppFlow, "from_client_config", flow_started
    )

    g = MockRemoteGmi()
    g.local.credentials_f = str(tmp_path / ".credentials.gmailieer.json")
    r = lieer.Remote(g)
    with pytest.raises(lieer.Remote.GenericException, match="gmi auth -c"):
        r.authorize()


def test_refresh_with_deleted_client_explains(monkeypatch, tmp_path) -> None:
    def deleted(self, request) -> NoReturn:
        raise lieer.remote.RefreshError(
            "deleted_client: The OAuth client was deleted.",
            {"error": "deleted_client"},
        )

    monkeypatch.setattr(lieer.remote.Credentials, "refresh", deleted)

    credentials_f = tmp_path / ".credentials.gmailieer.json"
    credentials_f.write_text(
        '{"refresh_token": "r", "client_id": "c", "client_secret": "s", '
        '"token_uri": "https://oauth2.googleapis.com/token"}'
    )

    g = MockRemoteGmi()
    g.local.credentials_f = str(credentials_f)
    r = lieer.Remote(g)
    with pytest.raises(lieer.Remote.GenericException, match="gmi auth -f -c"):
        r.authorize()


class MemoryKeyring(keyring.backend.KeyringBackend):
    priority = 1  # ty: ignore[invalid-assignment]

    def __init__(self) -> None:
        super().__init__()
        self.entries: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.entries.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.entries[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        try:
            del self.entries[(service, username)]
        except KeyError:
            raise keyring.errors.PasswordDeleteError("not found") from None


@pytest.fixture
def memory_keyring():
    """Install an empty in-memory keyring for the test, then restore the original."""
    original = keyring.get_keyring()
    kr = MemoryKeyring()
    keyring.set_keyring(kr)
    yield kr
    keyring.set_keyring(original)


def test_keyring_credential_store_roundtrip(memory_keyring, tmp_path) -> None:
    g = MockRemoteGmi()
    g.local.credentials_f = str(tmp_path / ".credentials.gmailieer.json")
    r = lieer.Remote(g)

    assert r.__read_stored__(CredentialStore.KEYRING) is None
    r.__write_stored__(CredentialStore.KEYRING, '{"a": 1}')
    assert r.__read_stored__(CredentialStore.KEYRING) == '{"a": 1}'
    assert memory_keyring.entries == {("lieer-token", "me"): '{"a": 1}'}
    assert not (tmp_path / ".credentials.gmailieer.json").exists()

    r.__delete_stored__(CredentialStore.KEYRING)
    assert r.__read_stored__(CredentialStore.KEYRING) is None
    r.__delete_stored__(CredentialStore.KEYRING)  # deleting nothing is fine


@pytest.mark.parametrize("stale", [False, True])
def test_file_credential_store_is_private(tmp_path, stale: bool) -> None:
    g = MockRemoteGmi()
    g.local.credentials_f = str(tmp_path / ".credentials.gmailieer.json")
    r = lieer.Remote(g)

    old_umask = os.umask(0o022)
    try:
        if stale:
            # left behind by an interrupted run
            with open(g.local.credentials_f + ".new", "w"):
                pass
            os.chmod(g.local.credentials_f + ".new", 0o644)
        r.__write_stored__(CredentialStore.FILE, '{"a": 1}')
    finally:
        os.umask(old_umask)
    assert r.__read_stored__(CredentialStore.FILE) == '{"a": 1}'
    assert stat.S_IMODE(os.stat(g.local.credentials_f).st_mode) == 0o600


def test_migrate_credential_store(memory_keyring, tmp_path) -> None:
    class Config(MockConfig):
        def set_credential_store(self, store: CredentialStore) -> None:
            self.credential_store = store

    credentials_f = tmp_path / ".credentials.gmailieer.json"
    credentials_f.write_text('{"a": 1}')
    g = MockRemoteGmi()
    g.local.config = Config()
    g.local.credentials_f = str(credentials_f)
    r = lieer.Remote(g)

    r.migrate_credential_store(CredentialStore.KEYRING)
    assert g.local.config.credential_store is CredentialStore.KEYRING
    assert memory_keyring.entries == {("lieer-token", "me"): '{"a": 1}'}
    assert not credentials_f.exists()

    r.migrate_credential_store(CredentialStore.FILE)
    assert g.local.config.credential_store is CredentialStore.FILE
    assert memory_keyring.entries == {}
    assert credentials_f.read_text() == '{"a": 1}'


CLIENT_SECRET_F = Path(__file__).parent / "client_secret.json"


@pytest.mark.parametrize("nested", [True, False], ids=["installed", "bare"])
def test_client_secret_saved_to_and_read_from_keyring(
    memory_keyring, tmp_path, nested
) -> None:
    expected = json.loads(CLIENT_SECRET_F.read_text())
    secret = tmp_path / "client_secret.json"
    secret.write_text(json.dumps(expected if nested else expected["installed"]))

    g = MockRemoteGmi()
    g.credentials_file = str(secret)
    r = lieer.Remote(g)
    assert r.__get_client_config__(CredentialStore.KEYRING) == expected
    assert json.loads(memory_keyring.entries[("lieer", "me")]) == expected

    g.credentials_file = None
    r = lieer.Remote(g)
    assert r.__get_client_config__(CredentialStore.KEYRING) == expected
    with pytest.raises(lieer.Remote.GenericException, match="gmi auth -c"):
        r.__get_client_config__(CredentialStore.FILE)


def test_bare_client_secret_starts_flow(monkeypatch, tmp_path) -> None:
    expected = json.loads(CLIENT_SECRET_F.read_text())
    secret = tmp_path / "client_secret.json"
    secret.write_text(json.dumps(expected["installed"]))

    class Started(Exception):
        pass

    real = lieer.remote.InstalledAppFlow.from_client_config

    def from_client_config(config, scopes) -> NoReturn:
        real(config, scopes)  # raises ValueError without "installed" or "web"
        raise Started

    monkeypatch.setattr(
        lieer.remote.InstalledAppFlow, "from_client_config", from_client_config
    )

    g = MockRemoteGmi()
    g.credentials_file = str(secret)
    g.local.credentials_f = str(tmp_path / ".credentials.gmailieer.json")
    with pytest.raises(Started):
        lieer.Remote(g).authorize()


def test_client_secret_must_be_json_object() -> None:
    with pytest.raises(lieer.Remote.GenericException, match="JSON object"):
        lieer.Remote.__client_config_from_json__("[]")
    with pytest.raises(lieer.Remote.GenericException, match="not valid JSON"):
        lieer.Remote.__client_config_from_json__("{")


def test_invalid_stored_credentials_explains(memory_keyring) -> None:
    memory_keyring.entries[("lieer-token", "me")] = '{"client_id": "c"}'

    g = MockRemoteGmi()
    g.local.config.credential_store = CredentialStore.KEYRING
    r = lieer.Remote(g)
    with pytest.raises(lieer.Remote.GenericException, match="gmi auth -f"):
        r.authorize()
