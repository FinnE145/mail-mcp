"""Unit tests for the pure parsing helpers. No network."""

import base64

from mail_mcp.mail import parse

MINE = parse.Mine(frozenset({"owner.forwarded@mail.example.net"}), frozenset({"example.com", "example.org"}))


def _hdr(text: str):
    return parse.parse_header_block(text.replace("\n", "\r\n").encode())


def test_received_by_prefers_the_visible_to_address():
    # source: owner's ask -- "which account received the email is generally important"; To is the address the sender used
    msg = _hdr("From: a@sender.test\nTo: Someone <someone@else.test>, me@example.org\nDelivered-To: me@example.org\n\n")
    r = parse.received_by(msg, MINE)
    assert (r.received_by, r.source, r.delivered_via) == ("me@example.org", "to", None)


def test_forwarded_mail_reports_the_original_address_and_the_forward_target():
    # source: design -- a forwarded account's mail is To: the forwarded address, delivered to a forwarding address
    msg = _hdr("From: a@sender.test\nTo: owner.forwarded@mail.example.net\nDelivered-To: fwd@example.com\n\n")
    r = parse.received_by(msg, MINE)
    assert r.received_by == "owner.forwarded@mail.example.net"
    assert r.delivered_via == "fwd@example.com"
    assert r.all_mine == ["owner.forwarded@mail.example.net", "fwd@example.com"]


def test_bcc_falls_back_to_the_envelope_header():
    # source: design -- with none of the owner's addresses visible (Bcc), the envelope header answers
    msg = _hdr("From: a@sender.test\nTo: list@lists.test\nX-Original-To: news@example.com\n\n")
    r = parse.received_by(msg, MINE)
    assert (r.received_by, r.source) == ("news@example.com", "x-original-to")


def test_cc_is_used_when_to_has_none_of_the_owners_addresses():
    # source: design -- visible recipients win, To before Cc
    msg = _hdr("From: a@sender.test\nTo: x@other.test\nCc: me@example.com\n\n")
    assert parse.received_by(msg, MINE).source == "cc"


def test_no_owner_address_anywhere_is_unknown():
    # source: design -- received_by is None with source "unknown" rather than a guess
    msg = _hdr("From: a@sender.test\nTo: x@other.test\nDelivered-To: y@other.test\n\n")
    r = parse.received_by(msg, MINE)
    assert (r.received_by, r.source) == (None, "unknown")


def test_subdomains_do_not_count_as_the_owners_domain():
    # source: design -- MY_DOMAINS matches the exact domain only
    assert MINE.is_mine("me@example.com")
    assert not MINE.is_mine("me@evil-example.com")
    assert not MINE.is_mine("me@sub.example.com")


def test_address_filter_forms():
    # source: list_messages docstring -- received_by takes a full address, a domain, "@domain" or a local part "news@"
    cands = ["news@example.com"]
    assert parse.address_matches("news@example.com", cands)
    assert not parse.address_matches("me@example.com", cands)
    assert parse.address_matches("example.com", cands)
    assert parse.address_matches("@example.com", cands)
    assert not parse.address_matches("example.org", cands)
    assert parse.address_matches("news@", cands)
    assert not parse.address_matches("new@", cands)


def test_encoded_subject_is_decoded():
    # source: RFC 2047 -- encoded-words decode to the text
    assert parse.decode_str("=?utf-8?q?Caf=C3=A9_menu?=") == "Café menu"


def test_normalize_subject_strips_reply_prefixes():
    # source: design -- threads match on the subject without Re:/Fwd: prefixes
    assert parse.normalize_subject("Re: Fwd: RE: Lunch plans") == "Lunch plans"


def test_truncated_base64_still_decodes():
    # source: design -- previews fetch only the first bytes of a part, which can cut base64 mid-quantum
    raw = base64.b64encode("Hello there, this is the body.".encode())[:22]
    assert parse.decode_partial(raw, "base64", "utf-8").startswith("Hello there")


def test_truncated_quoted_printable_drops_a_cut_escape():
    # source: design -- a cut "=C3" escape must not raise or leave garbage
    assert parse.decode_partial(b"Caf=C3=A9 and =C", "quoted-printable", "utf-8") == "Café and "


def test_walk_bodystructure_numbers_sections_and_finds_attachments():
    # source: RFC 3501 §7.4.2 -- multipart children are numbered 1, 2, ... and nested as 1.1, 1.2
    alt = ([(b"text", b"plain", (b"charset", b"utf-8"), None, None, b"quoted-printable", 120, 4, None, None, None, None),
            (b"text", b"html", (b"charset", b"utf-8"), None, None, b"base64", 900, 12, None, None, None, None)],
           b"alternative")
    pdf = (b"application", b"pdf", (b"name", b"invoice.pdf"), None, None, b"base64", 5000, None,
           (b"attachment", (b"filename", b"invoice.pdf")), None, None)
    parts = parse.walk_bodystructure(([alt, pdf], b"mixed"))
    assert [(p.section, p.mime) for p in parts] == [("1.1", "text/plain"), ("1.2", "text/html"), ("2", "application/pdf")]
    assert parse.preview_part(parts).section == "1.1"
    assert [p.filename for p in parse.attachment_parts(parts)] == ["invoice.pdf"]


def test_preview_drops_quoted_lines_and_collapses_whitespace():
    # source: design -- previews are compact: quoted reply lines and line breaks removed
    part = parse.Part("1", "text/plain", {"charset": "utf-8"}, "7bit", 0, None, None)
    out = parse.make_preview(b"Sounds good.\n\n> earlier message\nSee you   then", part, 100)
    assert out == "Sounds good. See you then"


def test_preview_of_html_has_no_tags():
    # source: design -- HTML-only mail previews as text
    part = parse.Part("1", "text/html", {}, "7bit", 0, None, None)
    out = parse.make_preview(b"<html><body><p>Your <b>order</b> shipped</p></body></html>", part, 100)
    assert out == "Your order shipped"
