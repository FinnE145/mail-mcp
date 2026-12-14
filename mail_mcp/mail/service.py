"""Mail operations, independent of MCP so they can be tested directly.

Reads never mark anything read: folders are selected read-only and every
fetch uses BODY.PEEK. Only the functions named mark_*/set_*/move_*/append_*
change the mailbox, and they never permanently delete anything.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from collections import Counter, defaultdict
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from typing import Iterable

from imapclient.exceptions import ProtocolError

from mail_mcp import config
from mail_mcp.mail import parse
from mail_mcp.mail.imap import CACHE, Mailbox, MailError

logger = logging.getLogger(__name__)

FETCH_BATCH = 100
PREVIEW_MAX = 500          # characters kept in the cache per message
DEFAULT_SCAN_LIMIT = 3000  # messages examined per call when filtering client-side
OVERVIEW_MAX = 10000       # messages grouped by overview per call

MINE = parse.Mine(config.MY_ADDRESSES, config.MY_DOMAINS)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _chunks(seq: list, n: int) -> Iterable[list]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _parse_date(value: str | None, name: str) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value[:10])
    except ValueError:
        raise MailError(f"{name} must be a date like 2026-12-01, got {value!r}")


def _needs_utf8(*values: str | None) -> bool:
    return any(v and not v.isascii() for v in values)


def build_criteria(
    unread_only: bool = False,
    since: str | None = None,
    before: str | None = None,
    sender: str | None = None,
    subject: str | None = None,
    text: str | None = None,
    flagged: bool | None = None,
) -> list:
    crit: list = []
    if unread_only:
        crit.append("UNSEEN")
    if (d := _parse_date(since, "since")):
        crit += ["SINCE", d]
    if (d := _parse_date(before, "before")):
        crit += ["BEFORE", d]
    if sender:
        crit += ["FROM", sender]
    if subject:
        crit += ["SUBJECT", subject]
    if text:
        crit += ["TEXT", text]
    if flagged is True:
        crit.append("FLAGGED")
    elif flagged is False:
        crit.append("UNFLAGGED")
    return crit or ["ALL"]


def search_uids(mb: Mailbox, criteria: list) -> list[int]:
    """UIDs matching the criteria, newest (highest UID) first."""
    strs = [c for c in criteria if isinstance(c, str)]
    charset = "UTF-8" if _needs_utf8(*strs) else None
    uids = mb.client.search(criteria, charset=charset)
    return sorted((int(u) for u in uids), reverse=True)


def _decode_cursor(cursor: str | None, validity: int) -> int | None:
    if not cursor:
        return None
    try:
        v, uid = cursor.split(":", 1)
        v, uid = int(v), int(uid)
    except ValueError:
        raise MailError("Malformed cursor; start again without one.")
    if v != validity:
        raise MailError("The folder changed on the server (UIDVALIDITY); start again without a cursor.")
    return uid


# ---------------------------------------------------------------------------
# Summaries
# ---------------------------------------------------------------------------

_HEADER_FETCH = "BODY.PEEK[HEADER.FIELDS ({})]".format(" ".join(parse.SUMMARY_HEADERS))


def _header_key(data: dict) -> bytes | None:
    for k in data:
        if isinstance(k, bytes) and k.startswith(b"BODY[HEADER.FIELDS"):
            return k
    return None


def _build_core(uid: int, data: dict) -> dict:
    raw = data.get(_header_key(data) or b"", b"") or b""
    msg = parse.parse_header_block(raw)
    frm = parse.addresses(parse.header_values(msg, "From"))
    to = parse.addresses(parse.header_values(msg, "To"))
    cc = parse.addresses(parse.header_values(msg, "Cc"))
    receipt = parse.received_by(msg, MINE)

    parts: list[parse.Part] = []
    bs = data.get(b"BODYSTRUCTURE")
    if bs is not None:
        try:
            parts = parse.walk_bodystructure(bs)
        except Exception:
            logger.debug("Could not walk BODYSTRUCTURE for uid %s", uid, exc_info=True)
    pv = parse.preview_part(parts)
    attachments = parse.attachment_parts(parts)

    core = {
        "uid": uid,
        "date": parse.iso_date(msg, data.get(b"INTERNALDATE")),
        "from": parse.fmt_addr(*frm[0]) if frm else parse.decode_str(msg.get("From")),
        "from_address": frm[0][1] if frm else None,
        "to": [parse.fmt_addr(n, a) for n, a in to],
        "cc": [parse.fmt_addr(n, a) for n, a in cc],
        "subject": parse.decode_str(msg.get("Subject")),
        "received_by": receipt.received_by,
        "received_by_source": receipt.source,
        "delivered_via": receipt.delivered_via,
        "my_addresses": receipt.all_mine,
        "message_id": parse.decode_str(msg.get("Message-ID")).strip() or None,
        "in_reply_to": parse.decode_str(msg.get("In-Reply-To")).strip() or None,
        "references": parse.message_ids(parse.decode_str(msg.get("References"))),
        "reply_to": [a for _, a in parse.addresses(parse.header_values(msg, "Reply-To"))],
        "is_bulk": bool(msg.get("List-Unsubscribe") or msg.get("List-Id")),
        "attachments": [p.filename or p.mime for p in attachments],
        "size": int(data.get(b"RFC822.SIZE") or 0),
        "_preview_part": pv,
        "preview": None,
    }
    return core


def _fetch_cores(mb: Mailbox, folder: str, uids: list[int]) -> dict[int, dict]:
    validity = mb.uidvalidity()
    out: dict[int, dict] = {}
    missing = []
    for uid in uids:
        hit = CACHE.get((folder, validity, uid))
        if hit is not None:
            out[uid] = hit
        else:
            missing.append(uid)
    for batch in _chunks(missing, FETCH_BATCH):
        resp = mb.client.fetch(batch, [_HEADER_FETCH, "INTERNALDATE", "RFC822.SIZE", "BODYSTRUCTURE"])
        for uid, data in resp.items():
            core = _build_core(int(uid), data)
            CACHE.put((folder, validity, int(uid)), core)
            out[int(uid)] = core
    return out


def _fill_previews(mb: Mailbox, folder: str, cores: list[dict]) -> None:
    """Fetch only the start of each message's text part, grouped by section."""
    groups: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for core in cores:
        part = core.get("_preview_part")
        if core["preview"] is not None or part is None:
            continue
        # HTML and base64 need more raw bytes to yield PREVIEW_MAX characters.
        nbytes = PREVIEW_MAX * (10 if part.mime == "text/html" else 3)
        groups[(part.section, nbytes)].append(core)
    for (section, nbytes), group in groups.items():
        by_uid = {c["uid"]: c for c in group}
        for batch in _chunks(list(by_uid), FETCH_BATCH):
            try:
                resp = mb.client.fetch(batch, [f"BODY.PEEK[{section}]<0.{nbytes}>"])
            except ProtocolError:
                # Some servers (GreenMail, at least) answer a partial fetch with
                # no space before the literal, which IMAPClient can't parse.
                # The whole part is a bigger download but always parses.
                logger.info("Partial fetch unparseable; fetching whole text parts")
                resp = mb.client.fetch(batch, [f"BODY.PEEK[{section}]"])
            prefix = f"BODY[{section}]".encode()
            for uid, data in resp.items():
                raw = next((v for k, v in data.items() if isinstance(k, bytes) and k.startswith(prefix)), b"")
                core = by_uid.get(int(uid))
                if core is not None:
                    core["preview"] = parse.make_preview(raw or b"", core["_preview_part"], PREVIEW_MAX)
    for core in cores:
        if core["preview"] is None:
            core["preview"] = ""


def _public(core: dict, flags: Iterable[bytes], folder: str | None,
            preview_chars: int, verbose: bool = False) -> dict:
    """The model-facing shape. Compact by default: empty fields dropped."""
    flags = set(flags)
    out = {
        "uid": core["uid"],
        "date": core["date"],
        "from": core["from"],
        "subject": core["subject"],
        "received_by": core["received_by"],
        "unread": b"\\Seen" not in flags,
    }
    if folder:
        out["folder"] = folder
    if b"\\Flagged" in flags:
        out["flagged"] = True
    if b"\\Answered" in flags:
        out["answered"] = True
    if core["delivered_via"]:
        out["delivered_via"] = core["delivered_via"]
    if core["is_bulk"]:
        out["bulk"] = True
    if core["attachments"]:
        out["attachments"] = core["attachments"]
    if preview_chars > 0 and core.get("preview"):
        p = core["preview"]
        out["preview"] = p if len(p) <= preview_chars else p[:preview_chars].rstrip() + "…"
    if verbose:
        out.update({
            "from_address": core["from_address"],
            "to": core["to"],
            "cc": core["cc"],
            "received_by_source": core["received_by_source"],
            "my_addresses": core["my_addresses"],
            "message_id": core["message_id"],
            "size": core["size"],
        })
    return out


def _flags(mb: Mailbox, uids: list[int]) -> dict[int, tuple]:
    out: dict[int, tuple] = {}
    for batch in _chunks(uids, 500):
        for uid, data in mb.client.fetch(batch, ["FLAGS"]).items():
            out[int(uid)] = data.get(b"FLAGS", ())
    return out


def _matches(core: dict, received_by: str | None, sender: str | None, bulk: bool | None) -> bool:
    if received_by:
        cands = list(core["my_addresses"]) + [core["received_by"] or "", core["delivered_via"] or ""]
        if not parse.address_matches(received_by, cands):
            return False
    if sender and not parse.sender_matches(sender, f"{core['from']} {core['from_address'] or ''}"):
        return False
    if bulk is not None and core["is_bulk"] != bulk:
        return False
    return True


# ---------------------------------------------------------------------------
# Public operations
# ---------------------------------------------------------------------------

def list_folders(mb: Mailbox, include_counts: bool) -> list[dict]:
    out = []
    for f in mb.folders(refresh=True):
        entry = {"name": f["name"]}
        if f["role"]:
            entry["role"] = f["role"]
        if include_counts:
            st = mb.client.folder_status(f["name"], ["MESSAGES", "UNSEEN"])
            entry["messages"] = int(st.get(b"MESSAGES", 0))
            entry["unread"] = int(st.get(b"UNSEEN", 0))
        out.append(entry)
    return out


def find_messages(
    mb: Mailbox,
    folder: str = "INBOX",
    *,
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
    scan_limit: int = DEFAULT_SCAN_LIMIT,
) -> dict:
    limit = max(1, min(int(limit), 200))
    preview_chars = max(0, min(int(preview_chars), PREVIEW_MAX))
    name = mb.resolve_folder(folder)
    mb.select(name)
    validity = mb.uidvalidity()
    after = _decode_cursor(cursor, validity)

    crit = build_criteria(unread_only, since, before, sender, subject, text, flagged)
    uids = search_uids(mb, crit)
    if after is not None:
        uids = [u for u in uids if u < after]
    total_candidates = len(uids)

    client_side = bool(received_by or bulk is not None)
    picked: list[dict] = []
    examined = 0
    last_examined: int | None = None
    for batch in _chunks(uids, FETCH_BATCH):
        if examined >= scan_limit or len(picked) >= limit:
            break
        cores = _fetch_cores(mb, name, batch)
        for uid in batch:
            if examined >= scan_limit or len(picked) >= limit:
                break
            examined += 1
            last_examined = uid
            core = cores.get(uid)
            if core and (not client_side or _matches(core, received_by, sender, bulk)):
                picked.append(core)

    if preview_chars:
        _fill_previews(mb, name, picked)
    flags = _flags(mb, [c["uid"] for c in picked])
    more = last_examined is not None and examined < total_candidates
    return {
        "folder": name,
        "matched_on_server": total_candidates,
        "returned": len(picked),
        "messages": [_public(c, flags.get(c["uid"], ()), None, preview_chars) for c in picked],
        "next_cursor": f"{validity}:{last_examined}" if more else None,
        **({"note": f"Stopped after examining {examined} messages; pass next_cursor to continue."}
           if more and examined >= scan_limit else {}),
    }


def overview(mb: Mailbox, folder: str, unread_only: bool, group_by: str, top: int,
             since: str | None) -> dict:
    """Counts grouped by receiving address, sender or sender domain."""
    keyfns = {
        "received_by": lambda c: c["received_by"] or "(not one of your addresses)",
        "sender": lambda c: c["from_address"] or c["from"],
        "sender_domain": lambda c: (c["from_address"] or "@?").rsplit("@", 1)[-1],
    }
    if group_by not in keyfns:
        raise MailError(f"group_by must be one of {', '.join(keyfns)}")
    name = mb.resolve_folder(folder)
    mb.select(name)
    all_uids = search_uids(mb, build_criteria(unread_only=unread_only, since=since))
    uids = all_uids[:OVERVIEW_MAX]
    cores = _fetch_cores(mb, name, uids)
    groups: dict[str, list[dict]] = defaultdict(list)
    for uid in uids:
        if uid in cores:
            groups[keyfns[group_by](cores[uid])].append(cores[uid])
    ranked = sorted(groups.items(), key=lambda kv: len(kv[1]), reverse=True)
    out_groups = []
    for key, items in ranked[: max(1, min(top, 100))]:
        dates = sorted(c["date"] for c in items if c["date"])
        out_groups.append({
            "key": key,
            "count": len(items),
            "bulk": sum(1 for c in items if c["is_bulk"]),
            "oldest": dates[0][:10] if dates else None,
            "newest": dates[-1][:10] if dates else None,
            "sample_subjects": [c["subject"] for c in items[:3]],
        })
    return {
        "folder": name,
        "unread_only": unread_only,
        "total": len(all_uids),
        **({"note": f"Grouped the newest {OVERVIEW_MAX} only; pass since to narrow."}
           if len(all_uids) > OVERVIEW_MAX else {}),
        "group_by": group_by,
        "groups": out_groups,
        "other_groups": max(0, len(ranked) - len(out_groups)),
    }


def read_messages(mb: Mailbox, folder: str, uids: list[int], *, max_chars: int,
                  include_html: bool = False) -> list[dict]:
    uids = _clean_uids(uids, cap=50)
    name = mb.resolve_folder(folder)
    mb.select(name)
    cores = _fetch_cores(mb, name, uids)
    flags = _flags(mb, uids)
    out = []
    for batch in _chunks(uids, 20):
        resp = mb.client.fetch(batch, ["BODY.PEEK[]"])
        for uid in batch:
            data = resp.get(uid)
            if data is None or uid not in cores:
                out.append({"uid": uid, "error": "not found in this folder"})
                continue
            msg = parse.parse_full(data.get(b"BODY[]") or b"")
            text, kind = parse.body_text(msg)
            entry = _public(cores[uid], flags.get(uid, ()), None, 0, verbose=True)
            entry["body_format"] = kind
            entry["body"] = text if len(text) <= max_chars else text[:max_chars].rstrip() + "\n…[truncated]"
            entry["body_truncated"] = len(text) > max_chars
            entry["attachments"] = parse.list_attachments(msg)
            if include_html:
                entry["html"] = parse.html_body(msg)
            out.append(entry)
    return out


def _clean_uids(uids: Iterable, cap: int) -> list[int]:
    try:
        clean = sorted({int(u) for u in uids})
    except (TypeError, ValueError):
        raise MailError("uids must be a list of integers from a listing.")
    if not clean:
        raise MailError("No uids given.")
    if len(clean) > cap:
        raise MailError(f"At most {cap} uids per call; got {len(clean)}.")
    return clean


def _require_writes() -> None:
    if config.READ_ONLY:
        raise MailError("This server is in read-only mode (READ_ONLY=true).")


def set_flag(mb: Mailbox, folder: str, uids: list[int], flag: str, on: bool) -> dict:
    _require_writes()
    uids = _clean_uids(uids, cap=5000)
    name = mb.resolve_folder(folder)
    mb.select(name, writable=True)
    existing = set(mb.client.search(["UID", ",".join(map(str, uids))])) if uids else set()
    target = [u for u in uids if u in existing]
    for batch in _chunks(target, 500):
        if on:
            mb.client.add_flags(batch, [flag.encode()])
        else:
            mb.client.remove_flags(batch, [flag.encode()])
    missing = sorted(set(uids) - set(target))
    return {"folder": name, "changed": len(target), **({"not_found": missing} if missing else {})}


def mark_matching_read(mb: Mailbox, folder: str, *, received_by: str | None, sender: str | None,
                       subject: str | None, before: str | None, bulk: bool | None,
                       dry_run: bool, max_messages: int) -> dict:
    """Mark every unread message matching the filters as read (dry run by default)."""
    if not any([received_by, sender, subject, before, bulk is not None]):
        raise MailError("Give at least one filter (received_by, sender, subject, before or bulk); "
                        "use mark_read with uids to mark specific messages.")
    name = mb.resolve_folder(folder)
    mb.select(name)
    uids = search_uids(mb, build_criteria(unread_only=True, before=before, sender=sender, subject=subject))
    cores = _fetch_cores(mb, name, uids)
    hits = [cores[u] for u in uids if u in cores and _matches(cores[u], received_by, sender, bulk)]
    if len(hits) > max_messages:
        raise MailError(f"{len(hits)} messages match, more than max_messages={max_messages}. "
                        "Narrow the filters or raise max_messages.")
    senders = Counter(c["from_address"] or c["from"] for c in hits)
    result = {
        "folder": name,
        "matched": len(hits),
        "top_senders": [{"sender": s, "count": n} for s, n in senders.most_common(10)],
        "sample": [{"uid": c["uid"], "from": c["from"], "subject": c["subject"],
                    "received_by": c["received_by"]} for c in hits[:10]],
        "dry_run": dry_run,
    }
    if not dry_run and hits:
        result["changed"] = set_flag(mb, name, [c["uid"] for c in hits], "\\Seen", True)["changed"]
    return result


def move_messages(mb: Mailbox, folder: str, uids: list[int], to_folder: str) -> dict:
    """Move messages. Never expunges anything but the moved copies."""
    _require_writes()
    uids = _clean_uids(uids, cap=1000)
    src = mb.resolve_folder(folder)
    dest = mb.resolve_folder(to_folder)
    if src == dest:
        raise MailError("Source and destination are the same folder.")
    mb.select(src, writable=True)
    existing = set(mb.client.search(["UID", ",".join(map(str, uids))]))
    target = [u for u in uids if u in existing]
    if target:
        if mb.has_capability(b"MOVE"):
            mb.client.move(target, dest)
        elif mb.has_capability(b"UIDPLUS"):
            mb.client.copy(target, dest)
            mb.client.add_flags(target, [b"\\Deleted"])
            mb.client.uid_expunge(target)
        else:
            # A plain EXPUNGE would also remove anything else flagged \Deleted.
            raise MailError("The server supports neither MOVE nor UIDPLUS; refusing to move.")
    missing = sorted(set(uids) - set(target))
    return {"from": src, "to": dest, "moved": len(target), **({"not_found": missing} if missing else {})}


def thread(mb: Mailbox, folder: str, uid: int, preview_chars: int) -> dict:
    """The conversation around a message, across the inbox, archive and sent folders."""
    name = mb.resolve_folder(folder)
    mb.select(name)
    core = _fetch_cores(mb, name, [int(uid)]).get(int(uid))
    if core is None:
        raise MailError(f"uid {uid} not found in {name}.")
    ids = set(core["references"])
    if core["in_reply_to"]:
        ids.update(parse.message_ids(core["in_reply_to"]))
    if core["message_id"]:
        ids.add(core["message_id"])
    base_subject = parse.normalize_subject(core["subject"])

    folders = [f for f in (mb.role_folder("inbox") or "INBOX", mb.role_folder("archive"),
                           mb.role_folder("sent")) if f]
    if name not in folders:
        folders.insert(0, name)
    found: list[tuple[str, dict, tuple]] = []
    for fname in folders:
        mb.select(fname)
        try:
            uids = search_uids(mb, ["SUBJECT", base_subject]) if base_subject else []
        except Exception:
            uids = []
        uids = uids[:200]
        cores = _fetch_cores(mb, fname, uids)
        keep = []
        for c in cores.values():
            related = (c["message_id"] in ids) or bool(ids & set(c["references"])) or \
                      (c["in_reply_to"] and bool(ids & set(parse.message_ids(c["in_reply_to"]))))
            if related or (not ids and parse.normalize_subject(c["subject"]) == base_subject):
                keep.append(c)
        if preview_chars:
            _fill_previews(mb, fname, keep)
        flags = _flags(mb, [c["uid"] for c in keep])
        found += [(fname, c, flags.get(c["uid"], ())) for c in keep]
    seen_ids: set[str] = set()
    msgs = []
    for fname, c, fl in sorted(found, key=lambda t: t[1]["date"] or ""):
        mid = c["message_id"] or f"{fname}:{c['uid']}"
        if mid in seen_ids:
            continue
        seen_ids.add(mid)
        msgs.append(_public(c, fl, fname, preview_chars))
    return {"subject": base_subject, "messages": msgs}


def create_draft(mb: Mailbox, *, to: list[str], subject: str, body: str,
                 cc: list[str] | None, bcc: list[str] | None, from_address: str | None,
                 reply_to_uid: int | None, reply_folder: str) -> dict:
    """Save a draft (never sends). Replies thread correctly and default to
    sending from the address the original was received on."""
    _require_writes()
    original = None
    if reply_to_uid is not None:
        name = mb.resolve_folder(reply_folder)
        mb.select(name)
        original = _fetch_cores(mb, name, [int(reply_to_uid)]).get(int(reply_to_uid))
        if original is None:
            raise MailError(f"uid {reply_to_uid} not found in {name}.")
        if not to:
            to = original["reply_to"] or ([original["from_address"]] if original["from_address"] else [])
        if not subject:
            subject = original["subject"] if re.match(r"(?i)^\s*re:", original["subject"]) \
                else f"Re: {original['subject']}"
        if not from_address:
            from_address = original["received_by"]
    if not to:
        raise MailError("A draft needs at least one recipient.")
    if not from_address:
        raise MailError("Give from_address (one of your addresses).")
    if not MINE.is_mine(from_address):
        raise MailError(f"{from_address} is not one of your configured addresses.")

    msg = EmailMessage()
    msg["From"] = from_address
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    msg["Subject"] = subject or ""
    msg["Date"] = format_datetime(dt.datetime.now(dt.timezone.utc))
    msg["Message-ID"] = make_msgid(domain=from_address.rsplit("@", 1)[-1])
    if original and original["message_id"]:
        msg["In-Reply-To"] = original["message_id"]
        msg["References"] = " ".join(original["references"] + [original["message_id"]])
    msg.set_content(body or "")

    drafts = mb.role_folder("drafts")
    if not drafts:
        raise MailError("Couldn't find a Drafts folder.")
    mb.client.append(drafts, msg.as_bytes(), flags=[b"\\Draft", b"\\Seen"])
    return {"saved_to": drafts, "from": from_address, "to": to, "subject": msg["Subject"],
            "note": "Saved as a draft only. Open it in your mail app to review and send."}
