"""Email adapter: IMAP + authorization code (no browser, no OAuth).

Config example (config.toml):

    [mail.accounts.school]
    host = "imap.exmail.qq.com"
    port = 993
    user = "you@example.edu"
    cred_file = "~/.config/msgvault/secrets/school.cred"   # line1=user, line2=auth-code
"""

from __future__ import annotations

import base64
import email
import email.policy
import hashlib
import imaplib
import re
import ssl
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from ..config import home_dir, read_secret, read_secret_lines
from ..store import (
    append_jsonl,
    iso_time,
    iter_jsonl,
    normalize_message,
    read_json,
    slug,
    touch_manifest,
    write_json,
)


# --------------------------------------------------------------------------- #
# IMAP modified UTF-7 (RFC 3501 §5.1.3) — display only, selection uses raw.
# --------------------------------------------------------------------------- #
def decode_mutf7(name: str) -> str:
    if "&" not in name:
        return name
    out: list[str] = []
    i = 0
    while i < len(name):
        ch = name[i]
        if ch != "&":
            out.append(ch)
            i += 1
            continue
        j = name.find("-", i + 1)
        if j == -1:
            out.append(name[i:])
            break
        if j == i + 1:
            out.append("&")
        else:
            chunk = name[i + 1 : j].replace(",", "/")
            pad = "=" * (-len(chunk) % 4)
            try:
                out.append(base64.b64decode(chunk + pad).decode("utf-16-be"))
            except Exception:
                out.append(name[i : j + 1])
        i = j + 1
    return "".join(out)


def _quote_mailbox(raw: str) -> str:
    escaped = raw.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _accounts(cfg: dict) -> dict:
    return cfg.get("mail", {}).get("accounts", {}) or {}


def account_names(cfg: dict) -> list[str]:
    return list(_accounts(cfg).keys())


def _account(cfg: dict, name: str | None = None) -> tuple[str, dict]:
    accounts = _accounts(cfg)
    if not accounts:
        raise RuntimeError(
            "no mail accounts configured: add [mail.accounts.<name>] to "
            "~/.config/msgvault/config.toml (see examples/config.toml)"
        )
    if name is None:
        name = next(iter(accounts))
    if name not in accounts:
        raise RuntimeError(f"unknown mail account {name!r}; configured: {sorted(accounts)}")
    return name, dict(accounts[name])


def _credentials(acc: dict, name: str) -> tuple[str, str]:
    user = acc.get("user") or ""
    password = acc.get("password") or ""
    if acc.get("cred_file"):
        lines = read_secret_lines(acc["cred_file"])
        if not user and lines:
            user = lines[0]
        if not password and len(lines) >= 2:
            password = lines[1]
        elif not password and lines:
            password = lines[0]
    if not password:
        password = read_secret(
            file_path=acc.get("password_file"),
            env=f"MSGVAULT_MAIL_{name.upper()}_PASSWORD",
        ) or ""
    if not user:
        user = read_secret(env=f"MSGVAULT_MAIL_{name.upper()}_USER") or ""
    if not user or not password:
        raise RuntimeError(
            f"mail account {name!r}: missing user/password "
            "(set user + cred_file/password_file/password, or MSGVAULT_MAIL_<NAME>_PASSWORD)"
        )
    return user, password


def connect(cfg: dict, name: str | None = None):
    """Open an authenticated IMAP4-SSL connection."""
    name, acc = _account(cfg, name)
    host = acc.get("host")
    if not host:
        raise RuntimeError(f"mail account {name!r}: missing host")
    port = int(acc.get("port", 993))
    user, password = _credentials(acc, name)
    ctx = ssl.create_default_context()
    client = imaplib.IMAP4_SSL(host, port, ssl_context=ctx)
    client.login(user, password)
    return client


def _logout(client) -> None:
    try:
        client.logout()
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _select(client, raw_folder: str, readonly: bool = True) -> None:
    typ, data = client.select(_quote_mailbox(raw_folder), readonly=readonly)
    if typ != "OK":
        raise RuntimeError(f"IMAP SELECT {raw_folder!r} failed: {typ} {data!r}")


def _search_uids(client, since: int | None = None) -> list[str]:
    if since:
        dt = datetime.fromtimestamp(int(since), tz=timezone.utc)
        typ, data = client.uid("SEARCH", None, "SINCE", dt.strftime("%d-%b-%Y"))
    else:
        typ, data = client.uid("SEARCH", None, "ALL")
    if typ != "OK" or not data or data[0] is None:
        return []
    return [u.decode() if isinstance(u, bytes) else str(u) for u in data[0].split()]


def mailid_of(raw: bytes, msg) -> str:
    """Stable id: sha1(Message-ID), fallback sha1(from|date|subject|size)."""
    mid = str(msg.get("Message-ID") or "").strip()
    if mid:
        key = "MID|" + mid
    else:
        key = "NOID|{from}|{date}|{subject}|{size}".format(
            **{
                "from": str(msg.get("From") or ""),
                "date": str(msg.get("Date") or ""),
                "subject": str(msg.get("Subject") or ""),
                "size": len(raw),
            }
        )
    return "IMAP-" + hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:20]


def _addr_field(val) -> dict:
    try:
        addrs = getattr(val, "addresses", None)
        if addrs:
            a = addrs[0]
            return {"name": a.display_name or "", "addr": a.addr_spec or ""}
    except Exception:
        pass
    return {"name": "", "addr": str(val or "")}


def _decode_part(part) -> str:
    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, "replace")
    except LookupError:
        return payload.decode("utf-8", "replace")


_HTML_TAG = re.compile(r"<[^>]+>")
_HTML_WS = re.compile(r"[ \t\r\f\v]+")


def html_to_text(html: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", text)
    text = _HTML_TAG.sub("", text)
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
    )
    text = _HTML_WS.sub(" ", text)
    return "\n".join(ln.strip() for ln in text.splitlines() if ln.strip())


def _safe_filename(name: str, maxlen: int = 120) -> str:
    base = Path(str(name).replace("\\", "/")).name or "attachment.bin"
    base = re.sub(r'[\x00-\x1f<>:"|?*]', "_", base)
    return base[:maxlen] or "attachment.bin"


def parse_message(raw: bytes) -> dict:
    """Parse a raw RFC822 message into headers / text / attachments."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    subject = str(msg.get("Subject") or "")
    date = str(msg.get("Date") or "")
    ts = None
    if date:
        try:
            dt = parsedate_to_datetime(date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = int(dt.timestamp())
        except Exception:
            ts = None

    plain: list[str] = []
    html: list[str] = []
    attachments: list[dict] = []
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disp = part.get_content_disposition() or ""
        filename = part.get_filename()
        if disp == "attachment" or (filename and ctype not in ("text/plain", "text/html")):
            payload = part.get_payload(decode=True) or b""
            attachments.append(
                {
                    "filename": filename or "attachment.bin",
                    "size": len(payload),
                    "content_type": ctype,
                    "data": payload,
                }
            )
        elif ctype == "text/plain":
            plain.append(_decode_part(part))
        elif ctype == "text/html":
            h = _decode_part(part)
            html.append(h)

    text = "\n".join(p.strip() for p in plain if p and p.strip())
    if not text and html:
        text = html_to_text("\n".join(html))
    return {
        "subject": subject,
        "date": date,
        "ts": ts,
        "from": _addr_field(msg.get("From")),
        "to": _addr_field(msg.get("To")),
        "message_id": str(msg.get("Message-ID") or "").strip(),
        "text": text,
        "attachments": attachments,
    }


# --------------------------------------------------------------------------- #
# Public commands
# --------------------------------------------------------------------------- #
def status(cfg: dict, name: str | None = None) -> dict:
    accounts = []
    for acc_name, acc in _accounts(cfg).items():
        accounts.append(
            {
                "name": acc_name,
                "host": acc.get("host"),
                "port": int(acc.get("port", 993)),
                "user": acc.get("user") or ("(from cred_file)" if acc.get("cred_file") else None),
                "configured": bool(acc.get("host")),
            }
        )
    return {"channel": "mail", "accounts": accounts}


def folders(cfg: dict, name: str | None = None) -> list[dict]:
    client = connect(cfg, name)
    try:
        typ, data = client.list()
        if typ != "OK":
            raise RuntimeError(f"IMAP LIST failed: {typ} {data!r}")
        out: list[dict] = []
        for raw in data or []:
            if raw is None:
                continue
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            m = re.match(r'^\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)\s+(?P<name>.*)$', line)
            if not m:
                continue
            raw_name = m.group("name").strip()
            if raw_name.startswith('"') and raw_name.endswith('"'):
                raw_name = raw_name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            out.append({"raw": raw_name, "name": decode_mutf7(raw_name), "flags": m.group("flags")})
        return out
    finally:
        _logout(client)


def list_messages(
    cfg: dict,
    name: str | None = None,
    folder: str = "INBOX",
    limit: int = 20,
    since: int | None = None,
) -> list[dict]:
    client = connect(cfg, name)
    try:
        _select(client, folder)
        uids = _search_uids(client, since)
        uids = uids[-limit:] if limit else uids
        if not uids:
            return []
        typ, data = client.uid(
            "FETCH",
            ",".join(uids),
            "(BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)])",
        )
        if typ != "OK":
            raise RuntimeError(f"IMAP FETCH failed: {typ} {data!r}")
        rows: list[dict] = []
        for item in data or []:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            meta, raw = item[0], item[1]
            m = re.search(rb"UID (\d+)", meta or b"")
            uid = m.group(1).decode() if m else ""
            msg = email.message_from_bytes(raw or b"", policy=email.policy.default)
            ts = None
            date = str(msg.get("Date") or "")
            if date:
                try:
                    dt = parsedate_to_datetime(date)
                    ts = int(dt.timestamp()) if dt else None
                except Exception:
                    ts = None
            rows.append(
                {
                    "uid": uid,
                    "subject": str(msg.get("Subject") or ""),
                    "from": _addr_field(msg.get("From")),
                    "to": _addr_field(msg.get("To")),
                    "ts": ts,
                    "time": iso_time(ts),
                    "message_id": str(msg.get("Message-ID") or "").strip(),
                }
            )
        return rows
    finally:
        _logout(client)


def export(
    cfg: dict,
    name: str | None = None,
    folder: str = "INBOX",
    out: str | None = None,
    since: int | None = None,
    refresh: bool = False,
    limit: int | None = None,
    batch_size: int = 25,
) -> dict:
    """Batch export a folder to <archive>/mail/<account>/<folder>/ (idempotent)."""
    account, acc = _account(cfg, name)
    archive = home_dir(out)
    client = connect(cfg, account)
    try:
        _select(client, folder)
        uids = _search_uids(client, since)
        if limit:
            uids = uids[-limit:]

        # raw IMAP names are modified UTF-7; display uses decoded unicode
        folder_display = decode_mutf7(folder) or folder

        acc_slug = slug(account)
        folder_slug = slug(folder_display)
        base = archive / "mail" / acc_slug / folder_slug
        jsonl_path = base / "messages.jsonl"
        raw_dir = base / "raw"
        att_dir = base / "attachments"
        statefile = archive / "state" / f"mail-{acc_slug}-{folder_slug}-uidmap.json"
        uidmap: dict[str, str] = read_json(statefile, {}) or {}

        seen_ids = {row.get("id") for row in iter_jsonl(jsonl_path)}
        todo = [u for u in uids if refresh or u not in uidmap]
        before_ids = set(seen_ids)
        user_addr = (_credentials(acc, account)[0] or "").lower()

        added = 0
        skipped_dup = 0
        failed = 0
        for start in range(0, len(todo), batch_size):
            batch = todo[start : start + batch_size]
            typ, data = client.uid("FETCH", ",".join(batch), "(BODY.PEEK[])")
            if typ != "OK":
                raise RuntimeError(f"IMAP FETCH failed: {typ} {data!r}")
            got: dict[str, bytes] = {}
            for item in data or []:
                if isinstance(item, tuple) and len(item) >= 2:
                    meta, raw = item[0], item[1]
                    m = re.search(rb"UID (\d+)", meta or b"")
                    if m and isinstance(raw, (bytes, bytearray)):
                        got[m.group(1).decode()] = bytes(raw)
            for uid in batch:
                raw = got.get(uid)
                if raw is None:
                    failed += 1
                    continue
                try:
                    parsed = parse_message(raw)
                    mid_id = mailid_of(raw, email.message_from_bytes(raw, policy=email.policy.default))
                    uidmap[uid] = mid_id

                    raw_dir.mkdir(parents=True, exist_ok=True)
                    (raw_dir / f"{mid_id}.eml").write_bytes(raw)

                    saved_atts = []
                    for att in parsed["attachments"]:
                        fname = _safe_filename(att["filename"])
                        d = att_dir / mid_id
                        d.mkdir(parents=True, exist_ok=True)
                        fp = d / fname
                        i = 1
                        while fp.exists() and fp.read_bytes() != att["data"]:
                            fp = d / f"{Path(fname).stem}-{i}{Path(fname).suffix}"
                            i += 1
                        fp.write_bytes(att["data"])
                        saved_atts.append(
                            {
                                "filename": fname,
                                "size": att["size"],
                                "content_type": att["content_type"],
                                "path": str(fp.relative_to(archive)),
                            }
                        )

                    if mid_id in before_ids:
                        skipped_dup += 1
                        continue
                    sender_addr = (parsed["from"].get("addr") or "").lower()
                    direction = "out" if user_addr and sender_addr == user_addr else "in"
                    row = normalize_message(
                        channel="mail",
                        conversation=folder_display,
                        conversation_id=f"{account}:{folder_display}",
                        msg_id=mid_id,
                        ts=parsed["ts"],
                        sender=parsed["from"].get("name") or parsed["from"].get("addr") or "",
                        sender_id=parsed["from"].get("addr") or "",
                        direction=direction,
                        mtype="email",
                        text=parsed["text"],
                        subject=parsed["subject"],
                        to=parsed["to"],
                        attachments=saved_atts,
                        meta={"account": account, "folder": folder_display, "message_id": parsed["message_id"]},
                    )
                    append_jsonl(jsonl_path, [row])
                    before_ids.add(mid_id)
                    added += 1
                except Exception:
                    failed += 1
            write_json(statefile, uidmap)

        total_in_file = sum(1 for _ in iter_jsonl(jsonl_path))
        touch_manifest(archive, "mail", f"{account}:{folder_display}", total_in_file)
        return {
            "channel": "mail",
            "account": account,
            "folder": folder_display,
            "out": str(base),
            "matched": len(uids),
            "new": added,
            "duplicates": skipped_dup,
            "failed": failed,
            "total": total_in_file,
        }
    finally:
        _logout(client)
