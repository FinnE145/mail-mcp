"""MCP tools for mail. Thin wrappers over service.py, registered in server.py."""

from __future__ import annotations

import functools
import logging
from typing import Literal

from fastmcp.exceptions import ToolError

from mail_mcp import config
from mail_mcp.mail import service
from mail_mcp.mail.imap import MAILBOX, MailError

logger = logging.getLogger(__name__)

READ = {"readOnlyHint": True, "openWorldHint": False}
# Changes flags only: reversible, and repeating it changes nothing more.
FLAGS = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
MOVE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}


def _run(fn):
    """Run inside the IMAP session and turn MailError into a ToolError the model sees."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            with MAILBOX.session():
                return fn(*args, **kwargs)
        except MailError as exc:
            raise ToolError(str(exc)) from exc
    return wrapper


def register_tools(mcp) -> None:

    @mcp.tool(annotations=READ)
    @_run
    def list_folders(include_counts: bool = True) -> list[dict]:
        """List mail folders with their role (inbox, sent, drafts, trash, junk,
        archive) and, by default, total and unread counts. Start here when
        triaging: mail rules may file unread mail outside the inbox."""
        return service.list_folders(MAILBOX, include_counts)

    @mcp.tool(annotations=READ)
    def list_my_addresses() -> dict:
        """The addresses and domains this server counts as the owner's. These
        decide each message's received_by and what a draft may be sent from."""
        return {"addresses": sorted(config.MY_ADDRESSES), "domains": sorted(config.MY_DOMAINS),
                "read_only": config.READ_ONLY}

    @mcp.tool(annotations=READ)
    @_run
    def unread_overview(
        folder: str = "INBOX",
        group_by: Literal["received_by", "sender", "sender_domain"] = "received_by",
        top: int = 25,
        unread_only: bool = True,
        since: str | None = None,
    ) -> dict:
        """Counts unread mail in one folder grouped by which of the owner's
        addresses received it (default), by sender, or by sender domain,
        with how many look like bulk/newsletter mail, the date range and sample
        subjects per group. Cheap: reads headers only, never marks anything read.

        since: optional YYYY-MM-DD to only count mail on or after that date.
        """
        return service.overview(MAILBOX, folder, unread_only, group_by, top, since)

    @mcp.tool(annotations=READ)
    @_run
    def list_messages(
        folder: str = "INBOX",
        unread_only: bool = True,
        received_by: str | None = None,
        sender: str | None = None,
        subject: str | None = None,
        text: str | None = None,
        since: str | None = None,
        before: str | None = None,
        flagged: bool | None = None,
        bulk: bool | None = None,
        limit: int = 50,
        cursor: str | None = None,
        preview_chars: int = 200,
    ) -> dict:
        """List or search messages as compact summaries, newest first. Defaults
        to unread mail in the inbox. Never marks anything read.

        Each summary has uid, date, from, subject, received_by (which of the
        owner's addresses it was sent to), delivered_via (the address it was
        delivered to when different, e.g. a forward), unread, flagged, bulk
        (has List-Unsubscribe/List-Id), attachments, and a short text preview.

        folder: a folder name or a role: inbox, archive, sent, drafts, trash, junk.
        received_by: a full address, a domain ("example.com"), or a local part ("news@").
        sender: substring of the sender's name or address.
        subject / text: server-side substring search of the subject / whole message.
        since / before: YYYY-MM-DD (before is exclusive).
        bulk: true for only newsletter/list mail, false to exclude it.
        limit: up to 200 per page. Pass next_cursor back as cursor for the next page.
        preview_chars: 0 to 500; 0 skips previews and is fastest.
        """
        return service.find_messages(
            MAILBOX, folder, unread_only=unread_only, received_by=received_by, sender=sender,
            subject=subject, text=text, since=since, before=before, flagged=flagged, bulk=bulk,
            limit=limit, cursor=cursor, preview_chars=preview_chars,
        )

    @mcp.tool(annotations=READ)
    @_run
    def read_messages(
        uids: list[int],
        folder: str = "INBOX",
        max_chars: int = 4000,
        include_html: bool = False,
    ) -> list[dict]:
        """Read up to 50 messages in full (plain text, HTML converted to text),
        with headers, recipients and attachment names. Use for one message or
        a batch during triage. Never marks them read; call mark_read after.

        max_chars: body length cap per message (bodies over it are truncated).
        """
        return service.read_messages(MAILBOX, folder, uids, max_chars=max(200, min(max_chars, 100000)),
                                     include_html=include_html)

    @mcp.tool(annotations=READ)
    @_run
    def get_thread(uid: int, folder: str = "INBOX", preview_chars: int = 300) -> dict:
        """The conversation a message belongs to, gathered from the inbox,
        archive and sent folders and ordered oldest first. Each entry names its
        folder; read any of them in full with read_messages."""
        return service.thread(MAILBOX, folder, uid, max(0, min(preview_chars, 500)))

    if config.READ_ONLY:
        logger.info("READ_ONLY: write tools not registered")
        return

    @mcp.tool(annotations=FLAGS)
    @_run
    def mark_read(uids: list[int], folder: str = "INBOX") -> dict:
        """Mark messages read (up to 5000 uids per call)."""
        return service.set_flag(MAILBOX, folder, uids, "\\Seen", True)

    @mcp.tool(annotations=FLAGS)
    @_run
    def mark_unread(uids: list[int], folder: str = "INBOX") -> dict:
        """Mark messages unread again."""
        return service.set_flag(MAILBOX, folder, uids, "\\Seen", False)

    @mcp.tool(annotations=FLAGS)
    @_run
    def mark_read_matching(
        folder: str = "INBOX",
        received_by: str | None = None,
        sender: str | None = None,
        subject: str | None = None,
        before: str | None = None,
        bulk: bool | None = None,
        dry_run: bool = True,
        max_messages: int = 2000,
    ) -> dict:
        """Mark every unread message that matches the filters as read, e.g. all
        unread newsletters to one address, or everything unread before a date.
        At least one filter is required.

        Dry run by default: returns how many match, the top senders and a
        sample, and changes nothing. Show that to the owner, then call again
        with dry_run=false to apply. Refuses if more than max_messages match.
        Filters work as in list_messages.
        """
        return service.mark_matching_read(
            MAILBOX, folder, received_by=received_by, sender=sender, subject=subject,
            before=before, bulk=bulk, dry_run=dry_run, max_messages=max(1, max_messages),
        )

    @mcp.tool(annotations=FLAGS)
    @_run
    def set_flagged(uids: list[int], flagged: bool = True, folder: str = "INBOX") -> dict:
        """Flag (star) or unflag messages."""
        return service.set_flag(MAILBOX, folder, uids, "\\Flagged", flagged)

    @mcp.tool(annotations=MOVE)
    @_run
    def move_messages(uids: list[int], to_folder: str, folder: str = "INBOX") -> dict:
        """Move messages to another folder. to_folder may be a role:
        archive, trash, junk, inbox. Moving to trash is how to delete;
        nothing is ever permanently deleted by this server."""
        return service.move_messages(MAILBOX, folder, uids, to_folder)

    @mcp.tool(annotations=MOVE)
    @_run
    def create_draft(
        body: str,
        to: list[str] | None = None,
        subject: str | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        from_address: str | None = None,
        reply_to_uid: int | None = None,
        reply_folder: str = "INBOX",
    ) -> dict:
        """Save a draft in the Drafts folder. Never sends: the owner reviews and
        sends it from their mail app.

        For a reply, pass reply_to_uid (and reply_folder if not the inbox): the
        draft threads correctly, and to, subject and from_address default to the
        original's sender, "Re: <subject>" and the address it was received on.
        from_address must be one of the owner's addresses (see list_my_addresses).
        """
        return service.create_draft(
            MAILBOX, to=list(to or []), subject=subject or "", body=body, cc=cc, bcc=bcc,
            from_address=from_address, reply_to_uid=reply_to_uid, reply_folder=reply_folder,
        )
