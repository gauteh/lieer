import os
import stat
from typing import NoReturn

import pytest
from google.oauth2.credentials import Credentials

import lieer


class MockConfig:
    account = "me"
    ignore_remote_labels = []
    ignore_empty_history = False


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


@pytest.mark.parametrize("stale", [False, True])
def test_credentials_file_is_private(tmp_path, stale: bool) -> None:
    g = MockRemoteGmi()
    r = lieer.Remote(g)
    path = str(tmp_path / ".credentials.gmailieer.json")

    old_umask = os.umask(0o022)
    try:
        if stale:
            # left behind by an interrupted run
            with open(path + ".new", "w"):
                pass
            os.chmod(path + ".new", 0o644)
        r.__store_credentials__(path, Credentials(token=None))
    finally:
        os.umask(old_umask)

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
