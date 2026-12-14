"""Mail operations against a real IMAP server (GreenMail, local only).

conftest.py refuses to run against anything but the local test server.
Every message here is synthetic.
"""

import datetime as dt
from email.message import EmailMessage

import pytest
from conftest import requires_imap

from mail_mcp.mail import service
from mail_mcp.mail.imap import CACHE, Mailbox, MailError

pytestmark = requires_imap

FOLDERS = ("Archive", "Drafts", "Sent Messages", "Deleted Messages")


def _msg(subject, to, frm="Alice Sender <alice@sender.test>", body="Hello there.", headers=None,
         html=None, attachment=None, msgid=None, date=None):
    m = EmailMessage()
    m["From"] = frm
    m["To"] = to
    m["Subject"] = subject
    m["Date"] = (date or dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    m["Message-ID"] = msgid or f"<{abs(hash((subject, to)))}@sender.test>"
    for k, v in (headers or {}).items():
        m[k] = v
    m.set_content(body)
    if html:
        m.add_alternative(html, subtype="html")
    if attachment:
        m.add_attachment(b"%PDF-1.4 fake", maintype="application", subtype="pdf", filename=attachment)
    return m.as_bytes()


@pytest.fixture
def mb():
    """A clean mailbox for each test: every test-server folder emptied and recreated."""
    CACHE._data.clear()
    box = Mailbox()
    with box.session():
        c = box.client
        for name in FOLDERS:
            if not c.folder_exists(name):
                c.create_folder(name)
        for name in ("INBOX",) + FOLDERS:
            c.select_folder(name)
            uids = c.search(["ALL"])
            if uids:
                c.delete_messages(uids)
                c.expunge()
        box._selected = None
        box.folders(refresh=True)
    yield box
    box._drop()


def _append(box, raw, folder="INBOX", seen=False):
    box.client.append(folder, raw, flags=[b"\\Seen"] if seen else [])
    box._selected = None


def _seed(box):
    _append(box, _msg("Invoice for December", "me@example.com", body="Your invoice is attached.",
                      attachment="invoice.pdf"))
    _append(box, _msg("Weekly digest", "news@example.org", frm="Digest <digest@news.test>",
                      headers={"List-Unsubscribe": "<mailto:unsub@news.test>"},
                      body="Top stories this week."))
    _append(box, _msg("Forwarded hello", "owner.forwarded@mail.example.net",
                      headers={"Delivered-To": "fwd@example.com"}, body="From the old account."))
    _append(box, _msg("Already read", "me@example.com"), seen=True)
    _append(box, _msg("Bcc to news", "undisclosed-recipients:;", frm="Shop <shop@store.test>",
                      headers={"X-Original-To": "news@example.org", "List-Id": "<deals.store.test>"},
                      html="<p>Big <b>sale</b> today</p>", body="Big sale today"))


def test_list_messages_defaults_to_unread_newest_first_with_receiving_address(mb):
    # source: owner's ask -- triage unread mail; know which address received each one
    with mb.session():
        _seed(mb)
        out = service.find_messages(mb)
    subjects = [m["subject"] for m in out["messages"]]
    assert subjects == ["Bcc to news", "Forwarded hello", "Weekly digest", "Invoice for December"]
    by_subject = {m["subject"]: m for m in out["messages"]}
    assert by_subject["Invoice for December"]["received_by"] == "me@example.com"
    assert by_subject["Invoice for December"]["attachments"] == ["invoice.pdf"]
    assert by_subject["Forwarded hello"]["received_by"] == "owner.forwarded@mail.example.net"
    assert by_subject["Forwarded hello"]["delivered_via"] == "fwd@example.com"
    assert by_subject["Bcc to news"]["received_by"] == "news@example.org"
    assert by_subject["Bcc to news"]["bulk"] is True
    assert "bulk" not in by_subject["Invoice for December"]
    assert by_subject["Weekly digest"]["preview"] == "Top stories this week."
    assert all(m["unread"] for m in out["messages"])
    assert out["next_cursor"] is None


def test_listing_and_reading_never_mark_mail_read(mb):
    # source: design -- reads use read-only selects and BODY.PEEK
    with mb.session():
        _seed(mb)
        uids = [m["uid"] for m in service.find_messages(mb)["messages"]]
        service.read_messages(mb, "INBOX", uids, max_chars=1000)
        service.overview(mb, "INBOX", True, "received_by", 10, None)
        after = service.find_messages(mb)
    assert len(after["messages"]) == 4
    assert all(m["unread"] for m in after["messages"])


def test_filter_by_receiving_domain_and_bulk(mb):
    # source: owner's ask -- filter listings by which address received the mail
    with mb.session():
        _seed(mb)
        org = service.find_messages(mb, received_by="example.org")
        not_bulk = service.find_messages(mb, bulk=False)
    assert sorted(m["subject"] for m in org["messages"]) == ["Bcc to news", "Weekly digest"]
    assert sorted(m["subject"] for m in not_bulk["messages"]) == ["Forwarded hello", "Invoice for December"]


def test_paging_with_cursor_covers_everything_once(mb):
    # source: design -- next_cursor pages through results without repeats or gaps
    with mb.session():
        _seed(mb)
        seen, cursor = [], None
        for _ in range(10):
            page = service.find_messages(mb, limit=1, cursor=cursor, preview_chars=0)
            seen += [m["subject"] for m in page["messages"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
    assert seen == ["Bcc to news", "Forwarded hello", "Weekly digest", "Invoice for December"]


def test_overview_groups_unread_by_receiving_address(mb):
    # source: owner's ask -- triage many unread emails across many addresses
    with mb.session():
        _seed(mb)
        out = service.overview(mb, "INBOX", True, "received_by", 10, None)
    groups = {g["key"]: (g["count"], g["bulk"]) for g in out["groups"]}
    assert out["total"] == 4
    assert groups == {"news@example.org": (2, 2), "me@example.com": (1, 0),
                      "owner.forwarded@mail.example.net": (1, 0)}


def test_read_messages_returns_text_html_as_text_and_attachments(mb):
    # source: design -- full reads give plain text (HTML converted when that's all there is) and attachment names
    with mb.session():
        _append(mb, _msg("Html only", "me@example.com", body="", html="<p>Only <i>html</i> here</p>"))
        uid = service.find_messages(mb)["messages"][0]["uid"]
        _append(mb, _msg("With file", "me@example.com", attachment="notes.pdf"))
        uid2 = service.find_messages(mb, subject="With file")["messages"][0]["uid"]
        out = service.read_messages(mb, "INBOX", [uid, uid2], max_chars=1000)
    first, second = sorted(out, key=lambda e: e["uid"])
    assert (first["body"], first["body_format"]) == ("Only html here", "html")
    assert second["attachments"] == [{"filename": "notes.pdf", "content_type": "application/pdf", "size": 13}]
    assert second["received_by"] == "me@example.com"


def test_read_messages_truncates_long_bodies(mb):
    # source: read_messages docstring -- bodies over max_chars are truncated
    with mb.session():
        _append(mb, _msg("Long", "me@example.com", body="word " * 1000))
        uid = service.find_messages(mb)["messages"][0]["uid"]
        out = service.read_messages(mb, "INBOX", [uid], max_chars=200)
    assert out[0]["body_truncated"] is True
    assert len(out[0]["body"]) < 230


def test_mark_read_matching_is_a_dry_run_until_told_otherwise(mb):
    # source: design -- bulk mark-read previews what it would change before changing it
    with mb.session():
        _seed(mb)
        dry = service.mark_matching_read(mb, "INBOX", received_by="news@example.org", sender=None,
                                         subject=None, before=None, bulk=None, dry_run=True, max_messages=100)
        still = service.find_messages(mb)
        real = service.mark_matching_read(mb, "INBOX", received_by="news@example.org", sender=None,
                                          subject=None, before=None, bulk=None, dry_run=False, max_messages=100)
        after = service.find_messages(mb)
    assert dry["matched"] == 2 and "changed" not in dry
    assert len(still["messages"]) == 4
    assert real["changed"] == 2
    assert sorted(m["subject"] for m in after["messages"]) == ["Forwarded hello", "Invoice for December"]


def test_mark_read_matching_refuses_without_a_filter_or_over_the_cap(mb):
    # source: design -- no accidental "mark everything read"; max_messages caps one call
    with mb.session():
        _seed(mb)
        with pytest.raises(MailError):
            service.mark_matching_read(mb, "INBOX", received_by=None, sender=None, subject=None,
                                       before=None, bulk=None, dry_run=False, max_messages=100)
        with pytest.raises(MailError):
            service.mark_matching_read(mb, "INBOX", received_by="example.org", sender=None, subject=None,
                                       before=None, bulk=None, dry_run=False, max_messages=1)
        assert len(service.find_messages(mb)["messages"]) == 4


def test_mark_read_and_unread_by_uid(mb):
    # source: owner's ask -- mark many messages read at once
    with mb.session():
        _seed(mb)
        uids = [m["uid"] for m in service.find_messages(mb)["messages"]]
        res = service.set_flag(mb, "INBOX", uids[:3] + [99999], "\\Seen", True)
        left = service.find_messages(mb)
        service.set_flag(mb, "INBOX", uids[:1], "\\Seen", False)
        back = service.find_messages(mb)
    assert res == {"folder": "INBOX", "changed": 3, "not_found": [99999]}
    assert [m["uid"] for m in left["messages"]] == uids[3:]
    assert len(back["messages"]) == 2


def test_move_to_archive_by_role(mb):
    # source: move_messages docstring -- to_folder accepts a role; nothing is permanently deleted
    with mb.session():
        _seed(mb)
        uid = service.find_messages(mb, subject="Invoice")["messages"][0]["uid"]
        res = service.move_messages(mb, "INBOX", [uid], "archive")
        archived = service.find_messages(mb, folder="Archive", unread_only=False)
        inbox = service.find_messages(mb, unread_only=False)
    assert res["to"] == "Archive" and res["moved"] == 1
    assert [m["subject"] for m in archived["messages"]] == ["Invoice for December"]
    assert "Invoice for December" not in [m["subject"] for m in inbox["messages"]]


def test_unknown_folder_is_an_error_not_a_create(mb):
    # source: design -- a typo'd folder never creates a folder
    with mb.session():
        _seed(mb)
        uid = service.find_messages(mb)["messages"][0]["uid"]
        with pytest.raises(MailError):
            service.move_messages(mb, "INBOX", [uid], "Arcive")
        assert not mb.client.folder_exists("Arcive")


def test_reply_draft_threads_and_sends_from_the_receiving_address(mb):
    # source: owner's ask -- the receiving address matters; drafts default to replying from it
    with mb.session():
        _append(mb, _msg("Question", "owner@example.org", msgid="<q1@sender.test>"))
        uid = service.find_messages(mb)["messages"][0]["uid"]
        res = service.create_draft(mb, to=[], subject="", body="Yes, Thursday works.", cc=None, bcc=None,
                                   from_address=None, reply_to_uid=uid, reply_folder="INBOX")
        mb.select("Drafts")
        duid = mb.client.search(["ALL"])[0]
        raw = mb.client.fetch([duid], ["BODY.PEEK[]", "FLAGS"])[duid]
    text = raw[b"BODY[]"].decode()
    assert res["saved_to"] == "Drafts" and res["from"] == "owner@example.org"
    assert "In-Reply-To: <q1@sender.test>" in text
    assert "Subject: Re: Question" in text
    assert "To: alice@sender.test" in text
    assert b"\\Draft" in raw[b"FLAGS"]


def test_draft_refuses_a_from_address_that_is_not_the_owners(mb):
    # source: design -- drafts only from configured addresses
    with mb.session():
        with pytest.raises(MailError):
            service.create_draft(mb, to=["x@other.test"], subject="Hi", body="Hi", cc=None, bcc=None,
                                 from_address="someone@other.test", reply_to_uid=None, reply_folder="INBOX")


def test_thread_collects_the_conversation_across_folders(mb):
    # source: get_thread docstring -- conversation from the inbox, archive and sent folders, oldest first
    with mb.session():
        _append(mb, _msg("Plans", "me@example.com", msgid="<p1@sender.test>",
                         date=dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone.utc)))
        _append(mb, _msg("Re: Plans", "alice@sender.test", frm="me@example.com", msgid="<p2@example.com>",
                         headers={"In-Reply-To": "<p1@sender.test>", "References": "<p1@sender.test>"},
                         date=dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)), folder="Sent Messages")
        _append(mb, _msg("Re: Plans", "me@example.com", msgid="<p3@sender.test>",
                         headers={"In-Reply-To": "<p2@example.com>",
                                  "References": "<p1@sender.test> <p2@example.com>"},
                         date=dt.datetime(2026, 12, 1, 11, 0, tzinfo=dt.timezone.utc)))
        _append(mb, _msg("Plans for something else", "me@example.com", msgid="<x9@sender.test>"))
        last = service.find_messages(mb, subject="Re: Plans")["messages"][0]["uid"]
        out = service.thread(mb, "INBOX", last, 0)
    assert [(m["folder"], m["subject"]) for m in out["messages"]] == [
        ("INBOX", "Plans"), ("Sent Messages", "Re: Plans"), ("INBOX", "Re: Plans")]


def test_list_folders_reports_roles_and_counts(mb):
    # source: list_folders docstring -- roles and counts
    with mb.session():
        _seed(mb)
        out = {f["name"]: f for f in service.list_folders(mb, True)}
    assert out["INBOX"]["role"] == "inbox" and out["INBOX"]["unread"] == 4 and out["INBOX"]["messages"] == 5
    assert out["Deleted Messages"]["role"] == "trash"
    assert out["Sent Messages"]["role"] == "sent"
