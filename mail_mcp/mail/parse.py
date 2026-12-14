"""Pure parsing helpers: headers, receiving address, bodies, previews.

Nothing here touches the network, so it is all unit-testable.
"""

from __future__ import annotations

import base64
import email
import email.policy
import quopri
import re
from dataclasses import dataclass, field
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import getaddresses, parsedate_to_datetime
from typing import Any, Iterable

import html2text

# Headers fetched for every summary. Order doesn't matter.
SUMMARY_HEADERS = (
    "FROM", "TO", "CC", "REPLY-TO", "SUBJECT", "DATE", "MESSAGE-ID",
    "IN-REPLY-TO", "REFERENCES", "DELIVERED-TO", "X-ORIGINAL-TO",
    "ENVELOPE-TO", "X-FORWARDED-TO", "LIST-ID", "LIST-UNSUBSCRIBE",
)

# Headers that record the envelope recipient, most specific first.
_ENVELOPE_HEADERS = ("delivered-to", "x-original-to", "envelope-to", "x-forwarded-to")


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def decode_str(value: Any) -> str:
    """Decode bytes / RFC 2047 encoded-words into a clean str."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def parse_header_block(raw: bytes) -> EmailMessage:
    return email.message_from_bytes(raw, policy=email.policy.compat32)  # type: ignore[return-value]


def header_values(msg, name: str) -> list[str]:
    return [decode_str(v) for v in (msg.get_all(name) or [])]


def addresses(values: Iterable[str]) -> list[tuple[str, str]]:
    """[(display name, lowercased address)] from header values."""
    out = []
    for name, addr in getaddresses(list(values)):
        addr = addr.strip().strip("<>").lower()
        if addr and "@" in addr:
            out.append((decode_str(name).strip(), addr))
    return out


def fmt_addr(name: str, addr: str) -> str:
    return f"{name} <{addr}>" if name else addr


def iso_date(msg, internaldate=None) -> str | None:
    raw = msg.get("Date")
    if raw:
        try:
            return parsedate_to_datetime(decode_str(raw)).isoformat()
        except Exception:
            pass
    if internaldate is not None:
        try:
            return internaldate.isoformat()
        except Exception:
            pass
    return None


def normalize_subject(subject: str) -> str:
    s = subject or ""
    while True:
        new = re.sub(r"^\s*(re|fwd?|aw|sv|tr)\s*(\[\d+\])?\s*:\s*", "", s, flags=re.I)
        if new == s:
            return s.strip()
        s = new


def message_ids(value: str) -> list[str]:
    return re.findall(r"<[^<>\s]+>", value or "")


# ---------------------------------------------------------------------------
# "Which of my addresses received this?"
# ---------------------------------------------------------------------------

@dataclass
class Mine:
    addresses: frozenset[str]
    domains: frozenset[str]

    def is_mine(self, addr: str) -> bool:
        addr = addr.lower()
        if addr in self.addresses:
            return True
        return addr.rsplit("@", 1)[-1] in self.domains


@dataclass
class Receipt:
    received_by: str | None          # best single answer
    source: str                      # which header it came from, or "unknown"
    delivered_via: str | None        # envelope address if it differs (e.g. a forward)
    all_mine: list[str] = field(default_factory=list)


def received_by(msg, mine: Mine) -> Receipt:
    """Work out which of the user's addresses this email was received on.

    Visible recipients (To, then Cc) win, because that is the address the
    sender wrote to: for a Gmail account forwarded into iCloud it is the Gmail
    address, not the forwarding target. If none of the user's addresses is
    visible (Bcc, mailing lists), fall back to the envelope headers. The
    envelope address is also reported as delivered_via when it differs.
    """
    to = [a for _, a in addresses(header_values(msg, "To"))]
    cc = [a for _, a in addresses(header_values(msg, "Cc"))]
    env: list[tuple[str, str]] = []
    for h in _ENVELOPE_HEADERS:
        for _, a in addresses(header_values(msg, h)):
            env.append((h, a))

    ordered: list[str] = []
    for a in to + cc + [a for _, a in env]:
        if mine.is_mine(a) and a not in ordered:
            ordered.append(a)

    best, source = None, "unknown"
    for hdr, pool in (("to", to), ("cc", cc)):
        hit = next((a for a in pool if mine.is_mine(a)), None)
        if hit:
            best, source = hit, hdr
            break
    env_mine = next(((h, a) for h, a in env if mine.is_mine(a)), None)
    if best is None and env_mine:
        best, source = env_mine[1], env_mine[0]

    via = env_mine[1] if env_mine and env_mine[1] != best else None
    return Receipt(received_by=best, source=source, delivered_via=via, all_mine=ordered)


def address_matches(filter_value: str, candidates: Iterable[str]) -> bool:
    """Filter by a full address, a domain ('example.com' or '@example.com'), or a local part ('news@')."""
    f = filter_value.strip().lower()
    if not f:
        return True
    for c in candidates:
        if not c:
            continue
        if "@" in f and not f.startswith("@") and not f.endswith("@"):
            if c == f:
                return True
        elif f.endswith("@"):
            if c.startswith(f):
                return True
        else:
            dom = f.lstrip("@")
            if c.rsplit("@", 1)[-1] == dom or c.endswith("." + dom):
                return True
    return False


def sender_matches(filter_value: str, from_display: str) -> bool:
    return filter_value.strip().lower() in from_display.lower()


# ---------------------------------------------------------------------------
# BODYSTRUCTURE walking (for previews without downloading whole messages)
# ---------------------------------------------------------------------------

@dataclass
class Part:
    section: str
    mime: str
    params: dict[str, str]
    encoding: str
    size: int
    disposition: str | None
    filename: str | None


def _b(v) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    return "" if v is None else str(v)


def _params(raw) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(raw, (list, tuple)):
        it = list(raw)
        for i in range(0, len(it) - 1, 2):
            out[_b(it[i]).lower()] = decode_str(_b(it[i + 1]))
    return out


def walk_bodystructure(bs, prefix: str = "") -> list[Part]:
    """Flatten an IMAPClient BODYSTRUCTURE into leaf parts with section numbers."""
    parts: list[Part] = []
    is_multi = getattr(bs, "is_multipart", None)
    if is_multi is None:
        is_multi = isinstance(bs[0], (list, tuple))
    if is_multi:
        children = bs[0]
        for i, child in enumerate(children, start=1):
            sec = f"{prefix}.{i}" if prefix else str(i)
            parts.extend(walk_bodystructure(child, sec))
        return parts

    mtype, subtype = _b(bs[0]).lower(), _b(bs[1]).lower()
    params = _params(bs[2])
    encoding = _b(bs[5]).lower() if len(bs) > 5 else ""
    try:
        size = int(bs[6]) if len(bs) > 6 and bs[6] is not None else 0
    except (TypeError, ValueError):
        size = 0
    # Extension data position depends on the body type.
    if mtype == "text":
        disp_idx = 9
    elif mtype == "message" and subtype == "rfc822":
        disp_idx = 11
    else:
        disp_idx = 8
    disposition, filename = None, params.get("name")
    if len(bs) > disp_idx and isinstance(bs[disp_idx], (list, tuple)) and bs[disp_idx]:
        disposition = _b(bs[disp_idx][0]).lower()
        if len(bs[disp_idx]) > 1:
            dparams = _params(bs[disp_idx][1])
            filename = dparams.get("filename") or filename
    parts.append(Part(prefix or "1", f"{mtype}/{subtype}", params, encoding, size, disposition, filename))
    return parts


def preview_part(parts: list[Part]) -> Part | None:
    """The part to preview: first non-attachment text/plain, else text/html."""
    for want in ("text/plain", "text/html"):
        for p in parts:
            if p.mime == want and p.disposition != "attachment":
                return p
    return None


def attachment_parts(parts: list[Part]) -> list[Part]:
    return [
        p for p in parts
        if p.disposition == "attachment"
        or (p.filename and not p.mime.startswith("text/"))
        or (p.filename and p.disposition != "inline")
    ]


def decode_partial(raw: bytes, encoding: str, charset: str | None) -> str:
    """Decode a possibly truncated transfer-encoded chunk."""
    data = raw or b""
    try:
        if encoding == "base64":
            cleaned = re.sub(rb"[^A-Za-z0-9+/=]", b"", data)
            cleaned = cleaned[: len(cleaned) - (len(cleaned) % 4)]
            data = base64.b64decode(cleaned, validate=False)
        elif encoding == "quoted-printable":
            data = re.sub(rb"=[0-9A-Fa-f]?$", b"", data)  # drop a cut escape
            data = quopri.decodestring(data)
    except Exception:
        pass
    for cs in (charset, "utf-8", "latin-1"):
        if not cs:
            continue
        try:
            return data.decode(cs, errors="replace")
        except LookupError:
            continue
    return data.decode("utf-8", errors="replace")


_h2t = html2text.HTML2Text()
_h2t.ignore_images = True
_h2t.ignore_emphasis = True
_h2t.body_width = 0
_h2t.ignore_tables = True


def html_to_text(html: str) -> str:
    try:
        return _h2t.handle(html)
    except Exception:
        return re.sub(r"<[^>]+>", " ", html)


def squash(text: str) -> str:
    """Collapse whitespace and drop quoted reply lines for compact previews."""
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith(">")]
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def make_preview(raw: bytes, part: Part, chars: int) -> str:
    text = decode_partial(raw, part.encoding, part.params.get("charset"))
    if part.mime == "text/html":
        text = html_to_text(text)
    text = squash(text)
    return text[:chars] + ("…" if len(text) > chars else "")


# ---------------------------------------------------------------------------
# Full message parsing (read_message)
# ---------------------------------------------------------------------------

def parse_full(raw: bytes) -> EmailMessage:
    return email.message_from_bytes(raw, policy=email.policy.default)  # type: ignore[return-value]


def _content(part) -> str:
    try:
        return part.get_content()
    except Exception:
        payload = part.get_payload(decode=True) or b""
        return payload.decode("utf-8", errors="replace")


def body_text(msg: EmailMessage) -> tuple[str, str]:
    """(text, kind) where kind is 'plain', 'html' or 'none'. An empty plain
    alternative (common in HTML-first mail) falls through to the HTML."""
    for pref in ("plain", "html"):
        try:
            part = msg.get_body(preferencelist=(pref,))
        except Exception:
            part = None
        if part is None:
            continue
        content = _content(part)
        text = html_to_text(content).strip() if pref == "html" else content.strip()
        if text:
            return text, pref
    return "", "none"


def html_body(msg: EmailMessage) -> str | None:
    try:
        part = msg.get_body(preferencelist=("html",))
        return part.get_content() if part is not None else None
    except Exception:
        return None


def list_attachments(msg: EmailMessage) -> list[dict]:
    out = []
    for part in msg.iter_attachments():
        payload = part.get_payload(decode=True) or b""
        out.append({
            "filename": part.get_filename() or None,
            "content_type": part.get_content_type(),
            "size": len(payload),
        })
    return out
