# Copyright © 2020  Gaute Hope <eg@gaute.vetsj.com>
#
# This file is part of Lieer.
#
# Lieer is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

from __future__ import annotations

import contextlib
import functools
import json
import os
import time
from enum import Enum
from typing import TYPE_CHECKING

import googleapiclient
import googleapiclient.errors
import keyring
import keyring.errors
from apiclient import discovery
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
    from typing import Any

    import notmuch2
    from googleapiclient.http import HttpRequest
    from typing_extensions import Concatenate, ParamSpec, TypeVar

    from .gmailieer import Gmailieer

    P = ParamSpec("P")
    R = TypeVar("R")


class CredentialStore(Enum):
    """Where the OAuth token is kept."""

    FILE = "file"
    KEYRING = "keyring"

    def __str__(self) -> str:
        return str(self.value)


def __require_auth__(
    func: Callable[Concatenate[Remote, P], R],
) -> Callable[Concatenate[Remote, P], R]:
    @functools.wraps(func)
    def func_wrap(self: Remote, *args: P.args, **kwargs: P.kwargs) -> R:
        if not self.authorized:
            self.authorize()
        return func(self, *args, **kwargs)

    return func_wrap


class Remote:
    SCOPES = [
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.labels",
        "https://www.googleapis.com/auth/gmail.modify",
    ]
    APPLICATION_NAME = "Lieer"
    CLIENT_SECRET_FILE = None

    # Keyring services; both entries are stored under the account name.
    KEYRING_CLIENT_SERVICE = "lieer"
    KEYRING_TOKEN_SERVICE = "lieer-token"  # noqa: S105
    authorized = False

    # Not used, here for documentation purposes
    special_labels = [
        "INBOX",
        "SPAM",
        "TRASH",
        "UNREAD",
        "STARRED",
        "IMPORTANT",
        "SENT",
        "DRAFT",
        "CHAT",
        "CATEGORY_PERSONAL",
        "CATEGORY_SOCIAL",
        "CATEGORY_PROMOTIONS",
        "CATEGORY_UPDATES",
        "CATEGORY_FORUMS",
    ]

    # these cannot be changed manually
    read_only_labels = {"SENT", "DRAFT"}
    read_only_tags = {"sent", "draft"}

    DEFAULT_IGNORE_LABELS = [
        "CATEGORY_PERSONAL",
        "CATEGORY_SOCIAL",
        "CATEGORY_PROMOTIONS",
        "CATEGORY_UPDATES",
        "CATEGORY_FORUMS",
    ]

    ignore_labels = set()

    # query to use
    query = "-in:chats"

    not_sync = {"CHAT"}

    # used to indicate whether all messages that should be updated where updated
    all_updated = True

    # Handle exponential back-offs in non-batch requests.
    _delay = 0
    _delay_ok = 0
    MAX_DELAY = 100
    MAX_CONNECTION_ERRORS = 20

    ## Batch requests should generally be of size 50, and at most 100. Best overall
    ## performance is likely to be at 50 since we will not be throttled.
    ##
    ## * https://developers.google.com/gmail/api/guides/batch
    ## * https://developers.google.com/gmail/api/v1/reference/quota
    BATCH_REQUEST_SIZE = 50
    MIN_BATCH_REQUEST_SIZE = 1

    class BatchException(Exception):
        pass

    class UserRateException(Exception):
        pass

    class GenericException(Exception):
        pass

    class NoHistoryException(Exception):
        pass

    def __init__(self, g: Gmailieer) -> None:
        self.gmailieer = g

        assert g.local.loaded, "local repository must be loaded!"

        self.CLIENT_SECRET_FILE = g.credentials_file
        self.account = g.local.config.account
        self.dry_run = g.dry_run
        self.verbose = g.verbose

        self.ignore_labels = self.gmailieer.local.config.ignore_remote_labels

    def __wait_delay__(self) -> None:
        if self._delay:
            time.sleep(self._delay)

    def __request_done__(self, success: bool) -> None:
        if success:
            if self._delay:
                if self._delay_ok > 10:
                    # after 10 good requests, reduce request delay
                    self._delay = self._delay // 2
                    self._delay_ok = 0
                else:
                    self._delay_ok += 1
        else:
            self._delay = self._delay * 2 + 1
            self._delay_ok = 0
            if self._delay <= self.MAX_DELAY:
                print(
                    f"remote: request failed, increasing delay between requests to: {self._delay} s"
                )
            else:
                print(
                    f"remote: increased delay to more than maximum of {self.MAX_DELAY} s."
                )
                raise Remote.GenericException(
                    f"cannot increase delay more to more than maximum {self.MAX_DELAY} s"
                )

    @__require_auth__
    def get_labels(self) -> dict[str, str]:
        results = self.service.users().labels().list(userId=self.account).execute()
        labels = results.get("labels", [])

        self.labels = {}
        self.invlabels = {}
        for l in labels:
            self.labels[l["id"]] = l["name"]
            self.invlabels[l["name"]] = l["id"]

        return self.labels

    @__require_auth__
    def get_current_history_id(self, start: int) -> int:
        """
        Get the current history id of the mailbox
        """
        try:
            results = (
                self.service.users()
                .history()
                .list(userId=self.account, startHistoryId=start)
                .execute()
            )
            if "historyId" in results:
                return int(results["historyId"])
            else:
                raise Remote.GenericException("no historyId field returned")

        except googleapiclient.errors.HttpError:
            # this happens if the original historyId is too old,
            # try to get last message and the historyId from it.
            for mset in self.all_messages(1):
                (total, mset) = mset
                m = mset[0]
                msg = self.get_message(m["id"])
                return int(msg["historyId"])

            raise Remote.GenericException(
                "no messages in mailbox to determine the current historyId from"
            ) from None

    @__require_auth__
    def is_history_id_valid(self, historyId: int) -> bool | None:
        """
        Check if the historyId is valid or too old.
        """
        try:
            results = (
                self.service.users()
                .history()
                .list(userId=self.account, startHistoryId=historyId)
                .execute()
            )
            if "historyId" in results:
                return True
            else:
                raise Remote.GenericException("no historyId field returned")

        except googleapiclient.errors.HttpError:
            return False

    @__require_auth__
    def get_history_since(self, start: int) -> Iterator[list[dict[str, Any]]]:
        """
        Get all changes since start historyId
        """
        self.__wait_delay__()
        results = (
            self.service.users()
            .history()
            .list(userId=self.account, startHistoryId=start)
            .execute()
        )
        if "history" in results:
            self.__request_done__(True)
            yield results["history"]

        # no history field means that there is no history

        while "nextPageToken" in results:
            pt = results["nextPageToken"]

            self.__wait_delay__()
            _results = (
                self.service.users()
                .history()
                .list(userId=self.account, startHistoryId=start, pageToken=pt)
                .execute()
            )

            # Follow the page token of the page we just got, also when it is
            # empty. Otherwise an ignored empty page is requested forever.
            results = _results

            if "history" in results:
                self.__request_done__(True)
                yield results["history"]
            else:
                print("remote: no 'history' when more pages were indicated.")
                if not self.gmailieer.local.config.ignore_empty_history:
                    self.__request_done__(False)
                    print(
                        "You can ignore this error with: gmi set --ignore-empty-history (https://github.com/gauteh/lieer/issues/120)"
                    )
                    raise Remote.NoHistoryException()
                else:
                    self.__request_done__(True)

    @__require_auth__
    def all_messages(
        self, limit: int | None = None
    ) -> Iterator[tuple[int, list[dict[str, Any]]]]:
        """
        Get a list of all messages
        """

        self.__wait_delay__()
        results = (
            self.service.users()
            .messages()
            .list(
                userId=self.account,
                q=self.query,
                maxResults=limit,
                includeSpamTrash=True,
            )
            .execute()
        )

        if "messages" in results:
            self.__request_done__(True)
            yield (results["resultSizeEstimate"], results["messages"])

        # no messages field presumably means no messages

        while "nextPageToken" in results:
            pt = results["nextPageToken"]
            _results = (
                self.service.users()
                .messages()
                .list(
                    userId=self.account,
                    pageToken=pt,
                    q=self.query,
                    maxResults=limit,
                    includeSpamTrash=True,
                )
                .execute()
            )

            if "messages" in _results:
                self.__request_done__(True)
                results = _results
                yield (results["resultSizeEstimate"], results["messages"])
            else:
                self.__request_done__(True)
                print("remote: warning: no messages when several pages were indicated.")
                break

    @__require_auth__
    def get_messages(
        self,
        gids: Sequence[str],
        cb: Callable[[list[dict[str, Any]]], None],
        format: str,
    ) -> None:
        """
        Get the messages
        """

        max_req = self.BATCH_REQUEST_SIZE
        req_ok = 0
        N = len(gids)
        i = 0
        j = 0

        # How much to wait before contacting the remote.
        user_rate_delay = 0
        # How many requests with the current delay returned ok.
        user_rate_ok = 0

        conn_errors = 0

        msg_batch = []  # queue up received batch and send in one go to content / db routine

        def _cb(rid: str, resp: dict[str, Any], excep: Exception | None) -> None:
            nonlocal j, msg_batch
            if excep is not None:
                if (
                    type(excep) is googleapiclient.errors.HttpError
                    and excep.resp.status == 404
                ):
                    # message could not be found this is probably a deleted message, spam or draft
                    # message since these are not included in the messages.get() query by default.
                    print(f"remote: could not find remote message: {gids[j]}!")
                    j += 1
                    return

                elif (
                    type(excep) is googleapiclient.errors.HttpError
                    and excep.resp.status == 400
                ):
                    # message id invalid, probably caused by stray files in the mail repo
                    print(
                        f"remote: message id: {gids[j]} is invalid! are there any non-lieer files created in the lieer repository?"
                    )
                    j += 1
                    return

                elif type(
                    excep
                ) is googleapiclient.errors.HttpError and excep.resp.status in (
                    403,
                    429,
                ):
                    raise Remote.UserRateException(excep)

                else:
                    raise Remote.BatchException(excep)
            else:
                j += 1

            msg_batch.append(resp)

        while i < N:
            n = 0
            j = i
            batch = self.service.new_batch_http_request(callback=_cb)

            while n < max_req and i < N:
                gid = gids[i]
                batch.add(
                    self.service.users()
                    .messages()
                    .get(userId=self.account, id=gid, format=format)
                )
                n += 1
                i += 1

            # we wait if there is a user_rate_delay
            if user_rate_delay:
                print(f"remote: waiting {user_rate_delay:.1f} seconds..")
                time.sleep(user_rate_delay)

            try:
                batch.execute()

                # gradually reduce user delay upon every ok batch
                user_rate_ok += 1
                if user_rate_delay > 0 and user_rate_ok > 0:
                    user_rate_delay = user_rate_delay // 2
                    print(f"remote: decreasing delay to {user_rate_delay}")
                    user_rate_ok = 0

                # gradually increase batch request size upon every ok request
                req_ok += 1
                if max_req < self.BATCH_REQUEST_SIZE and req_ok > 0:
                    max_req = min(max_req * 2, self.BATCH_REQUEST_SIZE)
                    print(f"remote: increasing batch request size to: {max_req}")
                    req_ok = 0

                conn_errors = 0

            except Remote.UserRateException:
                user_rate_delay = user_rate_delay * 2 + 1
                print(f"remote: user rate error, increasing delay to {user_rate_delay}")
                user_rate_ok = 0

                # Reduce batch size to decrease concurrency
                max_req = max(max_req // 2, self.MIN_BATCH_REQUEST_SIZE)
                print(f"remote: reducing batch request size to: {max_req}")
                req_ok = 0

                i = j  # reset

            except Remote.BatchException:
                max_req = max_req // 2
                req_ok = 0

                if max_req >= self.MIN_BATCH_REQUEST_SIZE:
                    i = j  # reset
                    print(f"remote: reducing batch request size to: {max_req}")
                else:
                    max_req = self.MIN_BATCH_REQUEST_SIZE
                    raise Remote.BatchException("cannot reduce request any further")

            except ConnectionError as ex:
                print("connection failed, re-trying:", ex)
                i = j  # reset
                conn_errors += 1

                if conn_errors > self.MAX_CONNECTION_ERRORS:
                    print("too many connection errors")
                    raise

                time.sleep(1)

            finally:
                # handle batch
                if len(msg_batch) > 0:
                    cb(msg_batch)
                    msg_batch.clear()

    @__require_auth__
    def get_message(self, gid: str, format: str = "minimal") -> dict[str, Any]:
        """
        Get a single message
        """
        self.__wait_delay__()
        try:
            result = (
                self.service.users()
                .messages()
                .get(userId=self.account, id=gid, format=format)
                .execute()
            )

        except googleapiclient.errors.HttpError as excep:
            if excep.resp.status in (403, 429, 500):
                self.__request_done__(False)
                return self.get_message(gid, format)
            else:
                raise

        self.__request_done__(True)

        return result

    @staticmethod
    @contextlib.contextmanager
    def __keyring_errors__(action: str) -> Generator[None]:
        try:
            yield
        except keyring.errors.KeyringError as e:
            raise Remote.GenericException(
                f"error: keyring: could not {action}: {e}"
            ) from e

    def __read_stored__(self, store: CredentialStore) -> str | None:
        """Raw JSON of the stored credentials in `store`, or None."""
        if store is CredentialStore.KEYRING:
            with self.__keyring_errors__("read credentials"):
                return keyring.get_password(self.KEYRING_TOKEN_SERVICE, self.account)

        path = self.gmailieer.local.credentials_f
        if os.path.exists(path):
            with open(path) as f:
                return f.read()
        return None

    def __write_stored__(self, store: CredentialStore, data: str) -> None:
        if store is CredentialStore.KEYRING:
            with self.__keyring_errors__("write credentials"):
                keyring.set_password(self.KEYRING_TOKEN_SERVICE, self.account, data)
            return

        path = self.gmailieer.local.credentials_f
        # Create with restrictive permissions: this holds a refresh token.
        fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)  # os.open() ignores the mode for an existing file
        with os.fdopen(fd, "w") as storage:
            storage.write(data)
        os.rename(path + ".new", path)

    def __delete_stored__(self, store: CredentialStore) -> None:
        if store is CredentialStore.KEYRING:
            # PasswordDeleteError means nothing was stored, which is fine.
            nothing_stored = contextlib.suppress(keyring.errors.PasswordDeleteError)
            with self.__keyring_errors__("remove credentials"), nothing_stored:
                keyring.delete_password(self.KEYRING_TOKEN_SERVICE, self.account)
            return

        path = self.gmailieer.local.credentials_f
        if os.path.exists(path):
            os.unlink(path)

    def migrate_credential_store(self, new: CredentialStore) -> None:
        """
        Switch the configured credential store, moving any stored credentials
        from the old store to the new one.
        """
        config = self.gmailieer.local.config
        old = config.credential_store
        if old is new:
            return

        # Copy, switch the config, then delete.
        # A failure at any step leaves the configured store holding the credentials.
        data = self.__read_stored__(old)
        if data is not None:
            self.__write_stored__(new, data)
        config.set_credential_store(new)
        if data is not None:
            self.__delete_stored__(old)
            print(f"moved credentials from {old} to {new}")

    def authorize(self, reauth: bool = False) -> None:
        if reauth:
            store = self.gmailieer.local.config.credential_store
            if self.__read_stored__(store) is not None:
                print("reauthorizing..")
                self.__delete_stored__(store)

        self.credentials = self.__get_credentials__()

        timeout = self.gmailieer.local.config.timeout
        if timeout == 0:
            timeout = None

        self.service = discovery.build("gmail", "v1", credentials=self.credentials)
        self.authorized = True

    def __store_credentials__(self, credentials: Credentials) -> None:
        """
        Store valid credentials in json format
        """
        try:
            data = credentials.to_json()
        except AttributeError:
            data = json.dumps(
                {
                    "token": credentials.token,
                    "refresh_token": credentials.refresh_token,
                    "token_uri": credentials.token_uri,
                    "client_id": credentials.client_id,
                    "client_secret": credentials.client_secret,
                    "scopes": credentials.scopes,
                }
            )
        self.__write_stored__(self.gmailieer.local.config.credential_store, data)

    @staticmethod
    def __client_config_from_json__(raw: str) -> dict[str, Any]:
        """
        Parse an OAuth 2 client config, as downloaded from Google Cloud or
        without its top-level "installed" key, into the form InstalledAppFlow
        expects.
        """
        try:
            config = json.loads(raw)
        except json.JSONDecodeError as e:
            raise Remote.GenericException(
                f"error: client secret is not valid JSON: {e}"
            ) from e
        if not isinstance(config, dict):
            raise Remote.GenericException("error: client secret must be a JSON object")
        if "installed" in config or "web" in config:
            return config
        return {"installed": config}

    def __get_client_config__(self, store: CredentialStore) -> dict[str, Any]:
        """
        OAuth 2 client config from the file given with -c, else (with the
        keyring store) from the keyring. A file given with -c is also saved to
        the keyring when using that store.
        """
        if self.CLIENT_SECRET_FILE is not None:
            print("auth: using user-provided api id and secret")
            if not os.path.exists(self.CLIENT_SECRET_FILE):
                raise Remote.GenericException(
                    f"error: no secret client API key file found for authentication at: {self.CLIENT_SECRET_FILE}"
                )
            with open(self.CLIENT_SECRET_FILE) as f:
                config = self.__client_config_from_json__(f.read())
            if store is CredentialStore.KEYRING:
                with self.__keyring_errors__("write client secret"):
                    keyring.set_password(
                        self.KEYRING_CLIENT_SERVICE,
                        self.account,
                        json.dumps(config),
                    )
            return config

        if store is CredentialStore.KEYRING:
            with self.__keyring_errors__("read client secret"):
                raw = keyring.get_password(self.KEYRING_CLIENT_SERVICE, self.account)
            if raw is not None:
                print("auth: using client secret from the keyring")
                return self.__client_config_from_json__(raw)

        raise Remote.GenericException(
            "error: no client secret file given, create your own OAuth 2 "
            "client and pass it with 'gmi auth -c client_secret.json', see: "
            "https://github.com/gauteh/lieer#using-your-own-oauth-2-client"
        )

    def __get_credentials__(self) -> Credentials:
        """
        Gets valid user credentials from storage.

        If nothing has been stored, or if the stored credentials are invalid,
        the OAuth2 flow is completed to obtain the new credentials.

        Returns:
            Credentials, the obtained credential.
        """
        credentials = None
        store = self.gmailieer.local.config.credential_store

        stored = self.__read_stored__(store)
        if stored is not None:
            try:
                credentials = Credentials.from_authorized_user_info(
                    json.loads(stored), self.SCOPES
                )
            except ValueError as e:  # includes json.JSONDecodeError
                where = (
                    f"keyring entry '{self.account}' (service '{self.KEYRING_TOKEN_SERVICE}')"
                    if store is CredentialStore.KEYRING
                    else self.gmailieer.local.credentials_f
                )
                raise Remote.GenericException(
                    f"error: stored credentials in {where} are invalid ({e}). "
                    "Run 'gmi auth -f' to replace them"
                ) from e

        if not credentials or not credentials.valid:
            if (
                credentials
                and (credentials.expired or not credentials.token)
                and credentials.refresh_token
            ):
                try:
                    credentials.refresh(Request())
                except RefreshError as e:
                    if "deleted_client" not in str(e):
                        raise
                    raise Remote.GenericException(
                        "error: the OAuth 2 client these credentials were issued "
                        "for has been deleted. This is expected if this repository "
                        "was authorized with the default client that older versions "
                        "of lieer shipped with. Create your own OAuth 2 client and "
                        "re-authorize with 'gmi auth -f -c client_secret.json', see: "
                        "https://github.com/gauteh/lieer#using-your-own-oauth-2-client"
                    ) from None

            else:
                client_config = self.__get_client_config__(store)
                flow = InstalledAppFlow.from_client_config(client_config, self.SCOPES)
                # Google only issues a refresh token on a fresh consent; without
                # one the stored credentials stop working once the token expires.
                credentials = flow.run_local_server(prompt="consent")
                self.__store_credentials__(credentials)

        return credentials

    @__require_auth__
    def update(
        self, gmsg: dict[str, Any], nmsg: notmuch2.Message, last_hist: int, force: bool
    ) -> HttpRequest | None:
        """
        Gets a message and checks which labels it should add and which to delete, returns a
        operation which can be submitted in a batch.
        """

        # DUPLICATES:
        #
        # there might be duplicate messages across gmail accounts with the same
        # message id, messages outside the repository are skipped. if there are
        # duplicate messages in the same account they are all updated. if one of
        # them is changed remotely it will not be updated, any changes on it will
        # then be pulled back on next pull overwriting the changes that might have
        # been pushed on another duplicate. this will again trigger a change on the
        # next push for the other duplicates. after the 2nd pull things should
        # settle unless there's been any local changes.
        #

        gid = gmsg["id"]

        found = False
        for f in nmsg.filenames():
            if gid in str(f):
                found = True

        # this can happen if a draft is edited remotely and is synced before it is sent. we'll
        # just skip it and it should be resolved on the next pull.
        if not found:
            print(
                f"update: gid does not match any file name of message, probably a draft, skipping: {gid}"
            )
            return None

        glabels = gmsg.get("labelIds", [])

        # translate labels. Remote.get_labels () must have been called first
        labels = []
        for l in glabels:
            ll = self.labels.get(l, None)

            if ll is None and not self.gmailieer.local.config.drop_non_existing_label:
                err = "error: GMail supplied a label that there exists no record for! You can `gmi set --drop-non-existing-labels` to work around the issue (https://github.com/gauteh/lieer/issues/48)"
                print(err)
                raise Remote.GenericException(err)
            elif ll is None:
                pass  # drop
            else:
                labels.append(ll)

        # remove ignored labels
        labels = set(labels)
        labels = labels - self.ignore_labels

        # translate to notmuch tags
        labels = [self.gmailieer.local.translate_labels.get(l, l) for l in labels]

        # this is my weirdness
        if self.gmailieer.local.config.replace_slash_with_dot:
            labels = [l.replace("/", ".") for l in labels]

        labels = set(labels)

        # current tags
        tags = nmsg.tags

        # remove special notmuch tags
        tags = tags - self.gmailieer.local.ignore_labels

        add = list((tags - labels) - self.read_only_tags)
        rem = list((labels - tags) - self.read_only_tags)

        # translate back to gmail labels
        add = [self.gmailieer.local.labels_translate.get(k, k) for k in add]
        rem = [self.gmailieer.local.labels_translate.get(k, k) for k in rem]

        if self.gmailieer.local.config.replace_slash_with_dot:
            add = [a.replace(".", "/") for a in add]
            rem = [r.replace(".", "/") for r in rem]

        if len(add) > 0 or len(rem) > 0:
            # check if this message has been changed remotely since last pull
            hist_id = int(gmsg["historyId"])
            if hist_id > last_hist and not force:
                print(
                    f"update: remote has changed, will not update: {gid} (add: {add}, rem: {rem}) ({hist_id} > {last_hist})"
                )
                self.all_updated = False
                return None

            if "TRASH" in add:
                if "SPAM" in add:
                    print(
                        f"update: {gid}: Trying to add both TRASH and SPAM, dropping SPAM (add: {add}, rem: {rem})"
                    )
                    add.remove("SPAM")
                if "INBOX" in add:
                    print(
                        f"update: {gid}: Trying to add both TRASH and INBOX, dropping INBOX (add: {add}, rem: {rem})"
                    )
                    add.remove("INBOX")
            elif "SPAM" in add and "INBOX" in add:
                print(
                    f"update: {gid}: Trying to add both SPAM and INBOX, dropping INBOX (add: {add}, rem: {rem})"
                )
                add.remove("INBOX")

            self.print_changes(f"gid: {gid}: add: {str(add)}, remove: {str(rem)}")
            if self.dry_run:
                return None
            else:
                return self.__push_tags__(gid, add, rem)

        else:
            return None

    @__require_auth__
    def __push_tags__(
        self, gid: str, add: Iterable[str], rem: Iterable[str]
    ) -> HttpRequest:
        """
        Push message changes
        """

        _add = []
        for a in add:
            _a = self.invlabels.get(a, None)
            if _a is None:
                # label does not exist
                (lid, ll) = self.__create_label__(a)
                self.labels[lid] = ll
                self.invlabels[ll] = lid
                _add.append(lid)
            else:
                _add.append(_a)

        _rem = [self.invlabels[r] for r in rem]

        body = {"addLabelIds": _add, "removeLabelIds": _rem}

        return (
            self.service.users()
            .messages()
            .modify(userId=self.account, id=gid, body=body)
        )

    @__require_auth__
    def push_changes(
        self,
        actions: Sequence[HttpRequest],
        cb: Callable[[dict[str, Any]], None],
    ) -> None:
        """
        Push label changes
        """
        max_req = self.BATCH_REQUEST_SIZE
        N = len(actions)
        i = 0
        j = 0

        # How much to wait before contacting the remote.
        user_rate_delay = 0
        # How many requests with the current delay returned ok.
        user_rate_ok = 0

        def _cb(rid: str, resp: dict[str, Any], excep: Exception | None) -> None:
            nonlocal j
            if excep is not None:
                if (
                    type(excep) is googleapiclient.errors.HttpError
                    and excep.resp.status == 404
                ):
                    # message could not be found this is probably a deleted message, spam or draft
                    # message since these are not included in the messages.get() query by default.
                    print(f"remote: could not find remote message: {resp}!")
                    j += 1
                    return

                elif (
                    type(excep) is googleapiclient.errors.HttpError
                    and excep.resp.status == 400
                ):
                    # message id invalid, probably caused by stray files in the mail repo
                    print(
                        f"remote: message id is invalid! are there any non-lieer files created in the lieer repository? {resp}"
                    )
                    j += 1
                    return

                elif type(
                    excep
                ) is googleapiclient.errors.HttpError and excep.resp.status in (
                    403,
                    429,
                ):
                    raise Remote.UserRateException(excep)

                else:
                    raise Remote.BatchException(excep)
            else:
                j += 1

            cb(resp)

        while i < N:
            n = 0
            j = i
            batch = self.service.new_batch_http_request(callback=_cb)

            while n < max_req and i < N:
                a = actions[i]
                batch.add(a)
                n += 1
                i += 1

            # we wait if there is a user_rate_delay
            if user_rate_delay:
                print(f"remote: waiting {user_rate_delay:.1f} seconds..")
                time.sleep(user_rate_delay)

            try:
                batch.execute()

                # gradually reduce if we had 10 ok batches
                user_rate_ok += 1
                if user_rate_ok > 10:
                    user_rate_delay = user_rate_delay // 2
                    user_rate_ok = 0

            except Remote.UserRateException:
                user_rate_delay = user_rate_delay * 2 + 1
                print(f"remote: user rate error, increasing delay to {user_rate_delay}")
                user_rate_ok = 0

                # Reduce batch size to decrease concurrency
                max_req = max(max_req // 2, self.MIN_BATCH_REQUEST_SIZE)
                print(f"remote: reducing batch request size to: {max_req}")

                i = j  # reset

            except Remote.BatchException:
                if max_req > self.MIN_BATCH_REQUEST_SIZE:
                    max_req = max_req // 2
                    i = j  # reset
                    print(f"reducing batch request size to: {max_req}")
                else:
                    raise Remote.BatchException("cannot reduce request any further")

    @__require_auth__
    def __create_label__(self, l: str) -> tuple[str | None, str | None]:
        """
        Creates a new label

        Returns:

          (labelId, label)

        """

        print(f"push: creating label: {l}..")

        label = {
            "messageListVisibility": "show",
            "name": l,
            "labelListVisibility": "labelShow",
        }

        if not self.dry_run:
            self.__wait_delay__()
            try:
                lr = (
                    self.service.users()
                    .labels()
                    .create(userId=self.account, body=label)
                    .execute()
                )

                return (lr["id"], l)

            except googleapiclient.errors.HttpError as excep:
                if excep.resp.status in (403, 429, 500):
                    self.__request_done__(False)
                    return self.__create_label__(l)
                else:
                    raise

            self.__request_done__(True)

        else:
            return (None, None)

    @__require_auth__
    def send(self, message: bytes, threadId: str | None = None) -> dict[str, Any]:
        """
        Send message

        message: MIME message as bytes

        Returns:

          Message
        """
        import base64

        body = {"raw": base64.urlsafe_b64encode(message).decode()}

        if threadId is not None:
            body["threadId"] = threadId

        return (
            self.service.users()
            .messages()
            .send(userId=self.account, body=body)
            .execute()
        )

    def print_changes(self, changes: str) -> None:
        if self.dry_run:
            print("(dry-run) " + changes)
        elif self.verbose:
            print(changes)
