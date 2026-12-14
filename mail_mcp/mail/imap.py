"""The IMAP connection, folder roles and the summary cache.

One connection, guarded by a lock: IMAPClient isn't thread-safe, FastMCP runs
sync tools on worker threads, and iCloud limits concurrent connections per
account anyway. Every call goes through `session()`, which reconnects once if
the server dropped an idle connection.
"""

from __future__ import annotations

import logging
import ssl
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from typing import Iterator

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError

from mail_mcp import config

logger = logging.getLogger(__name__)

# Fallback names for folders whose server doesn't advertise SPECIAL-USE flags.
# The iCloud names come first.
_ROLE_FLAGS = {
    "sent": b"\\Sent",
    "drafts": b"\\Drafts",
    "trash": b"\\Trash",
    "junk": b"\\Junk",
    "archive": b"\\Archive",
}
_ROLE_NAMES = {
    "sent": ("Sent Messages", "Sent", "Sent Items"),
    "drafts": ("Drafts",),
    "trash": ("Deleted Messages", "Trash", "Deleted Items"),
    "junk": ("Junk", "Spam", "Junk Email"),
    "archive": ("Archive", "Archives"),
}

# A connection idle longer than this is NOOPed before use; servers drop idle
# IMAP sessions without telling the client, and the first command then hangs
# until the socket timeout.
_IDLE_CHECK_SECONDS = 120


class MailError(Exception):
    """An error worth showing to the model as-is."""


class Mailbox:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._client: IMAPClient | None = None
        self._last_used = 0.0
        self._selected: tuple[str, bool] | None = None
        self._folders: list[dict] | None = None

    # -- connection -------------------------------------------------------

    def _connect(self) -> IMAPClient:
        ctx = ssl.create_default_context() if config.IMAP_SSL else None
        client = IMAPClient(
            config.IMAP_HOST, port=config.IMAP_PORT, ssl=config.IMAP_SSL,
            ssl_context=ctx, timeout=60,
        )
        client.login(config.ICLOUD_USERNAME, config.ICLOUD_APP_PASSWORD)
        logger.info("IMAP connected to %s", config.IMAP_HOST)
        self._selected = None
        return client

    def _drop(self) -> None:
        if self._client is not None:
            try:
                self._client.logout()
            except Exception:
                pass
        self._client = None
        self._selected = None

    def _ensure(self) -> IMAPClient:
        if self._client is None:
            self._client = self._connect()
        elif time.monotonic() - self._last_used > _IDLE_CHECK_SECONDS:
            try:
                self._client.noop()
            except Exception:
                logger.info("IMAP connection went stale; reconnecting")
                self._drop()
                self._client = self._connect()
        return self._client

    @contextmanager
    def session(self) -> Iterator["Mailbox"]:
        with self._lock:
            try:
                self._ensure()
                yield self
            except IMAPClientError as exc:
                # The connection may be in an unknown state; start clean next time.
                self._drop()
                raise MailError(f"IMAP error: {exc}") from exc
            except (OSError, ssl.SSLError) as exc:
                self._drop()
                raise MailError(f"Connection to the mail server failed: {exc}") from exc
            finally:
                self._last_used = time.monotonic()

    @property
    def client(self) -> IMAPClient:
        assert self._client is not None, "use within session()"
        return self._client

    def select(self, folder: str, writable: bool = False) -> dict:
        """Select a folder. Read-only selects make it impossible for a fetch
        to set \\Seen by accident."""
        folder = self.resolve_folder(folder)
        want = (folder, writable)
        if self._selected == want:
            return self._select_info
        info = self.client.select_folder(folder, readonly=not writable)
        self._selected = want
        self._select_info = info
        return info

    def uidvalidity(self) -> int:
        return int(self._select_info.get(b"UIDVALIDITY", 0))

    # -- folders ----------------------------------------------------------

    def folders(self, refresh: bool = False) -> list[dict]:
        if self._folders is None or refresh:
            out = []
            for flags, _delim, name in self.client.list_folders():
                if b"\\Noselect" in flags or b"\\NonExistent" in flags:
                    continue
                out.append({"name": name, "flags": set(flags), "role": None})
            for role, flag in _ROLE_FLAGS.items():
                hit = next((f for f in out if flag in f["flags"]), None)
                if hit is None:
                    for cand in _ROLE_NAMES[role]:
                        hit = next((f for f in out if f["name"].lower() == cand.lower()), None)
                        if hit:
                            break
                if hit and hit["role"] is None:
                    hit["role"] = role
            inbox = next((f for f in out if f["name"].upper() == "INBOX"), None)
            if inbox:
                inbox["role"] = "inbox"
            self._folders = out
        return self._folders

    def resolve_folder(self, name: str) -> str:
        """Accept a role ('archive', 'trash', 'sent', ...), or a folder name
        in any case. Unknown names are an error, never a silent create."""
        want = (name or "INBOX").strip()
        folders = self.folders()
        for f in folders:
            if f["role"] and f["role"] == want.lower():
                return f["name"]
        for f in folders:
            if f["name"] == want:
                return f["name"]
        for f in folders:
            if f["name"].lower() == want.lower():
                return f["name"]
        names = ", ".join(sorted(f["name"] for f in folders))
        raise MailError(f"No folder named {name!r}. Folders: {names}")

    def role_folder(self, role: str) -> str | None:
        return next((f["name"] for f in self.folders() if f["role"] == role), None)

    def has_capability(self, cap: bytes) -> bool:
        try:
            return self.client.has_capability(cap.decode())
        except Exception:
            return False


class SummaryCache:
    """Header summaries keyed by (folder, UIDVALIDITY, UID).

    A message's headers never change, so a cached summary is valid for as
    long as the folder's UIDVALIDITY is. Flags do change and are always
    re-fetched. Bounded LRU so a long-running server doesn't grow forever.
    """

    def __init__(self, max_items: int = 20000) -> None:
        self._data: OrderedDict[tuple, dict] = OrderedDict()
        self._max = max_items
        self._lock = threading.Lock()

    def get(self, key: tuple) -> dict | None:
        with self._lock:
            val = self._data.get(key)
            if val is not None:
                self._data.move_to_end(key)
            return val

    def put(self, key: tuple, value: dict) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._max:
                self._data.popitem(last=False)


MAILBOX = Mailbox()
CACHE = SummaryCache()
