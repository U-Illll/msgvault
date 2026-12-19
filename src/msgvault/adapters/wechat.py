"""WeChat adapter: SQLCipher page decrypt + local DB reader.

Operates on local WeChat 4.x data only (your own account). Secrets never leave
the machine. Requires optional deps for message export / decrypt:

    pip install "msgvault[wechat]"     # zstandard + pycryptodome

Config example:

    [wechat]
    decrypted_dir = "~/msgvault-data/wechat/decrypted"
    # self_id = "wxid_xxxxxxxxxxxx"
"""

from __future__ import annotations

import hashlib
import hmac as hmac_mod
import io
import json
import re
import sqlite3
import struct
from pathlib import Path

from ..config import expand_path, home_dir
from ..store import append_jsonl, iter_jsonl, normalize_message, slug, touch_manifest

PAGE_SZ = 4096
SALT_SZ = 16
IV_SZ = 16
HMAC_SZ = 64
RESERVE_SZ = 80
SQLITE_HDR = b"SQLite format 3\x00"
WAL_HDR_SZ = 32
WAL_FRAME_HDR_SZ = 24

_TYPE_NAMES = {
    1: "text",
    3: "image",
    34: "voice",
    43: "video",
    47: "sticker",
    48: "location",
    49: "app",
    10000: "system",
}


# --------------------------------------------------------------------------- #
# SQLCipher 4 page decryption (AES-256-CBC, reserve=80)
# --------------------------------------------------------------------------- #
def _derive_mac_key(enc_key: bytes, salt: bytes) -> bytes:
    mac_salt = bytes(b ^ 0x3A for b in salt)
    return hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=32)


def verify_page1(enc_key: bytes, page1: bytes) -> bool:
    salt = page1[:SALT_SZ]
    mac_key = _derive_mac_key(enc_key, salt)
    hmac_data = page1[SALT_SZ : PAGE_SZ - RESERVE_SZ + IV_SZ]
    stored = page1[PAGE_SZ - HMAC_SZ : PAGE_SZ]
    hh = hmac_mod.new(mac_key, hmac_data, hashlib.sha512)
    hh.update(struct.pack("<I", 1))
    return hh.digest() == stored


def _aes():
    try:
        from Crypto.Cipher import AES
    except ImportError as e:  # pragma: no cover
        raise RuntimeError(
            "pycryptodome is required for WeChat decrypt: pip install 'msgvault[wechat]'"
        ) from e
    return AES


def decrypt_page(enc_key: bytes, page_data: bytes, pgno: int, salted: bool = True) -> bytes:
    AES = _aes()
    if len(page_data) < PAGE_SZ:
        page_data = page_data + b"\x00" * (PAGE_SZ - len(page_data))
    iv = page_data[PAGE_SZ - RESERVE_SZ : PAGE_SZ - RESERVE_SZ + IV_SZ]
    if pgno == 1 and salted:
        encrypted = page_data[SALT_SZ : PAGE_SZ - RESERVE_SZ]
        body = AES.new(enc_key, AES.MODE_CBC, iv).decrypt(encrypted)
        return SQLITE_HDR + body + b"\x00" * RESERVE_SZ
    encrypted = page_data[: PAGE_SZ - RESERVE_SZ]
    body = AES.new(enc_key, AES.MODE_CBC, iv).decrypt(encrypted)
    return body + b"\x00" * RESERVE_SZ


def decrypt_db_file(db_path: Path, out_path: Path, enc_key: bytes) -> int:
    size = db_path.stat().st_size
    pages = (size + PAGE_SZ - 1) // PAGE_SZ
    with open(db_path, "rb") as fin:
        first = fin.read(PAGE_SZ)
    if len(first) < PAGE_SZ:
        raise RuntimeError(f"{db_path.name}: file too small ({size} bytes)")
    if not verify_page1(enc_key, first):
        raise RuntimeError(f"{db_path.name}: page1 HMAC verification failed (wrong key?)")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(db_path, "rb") as fin, open(out_path, "wb") as fout:
        for pgno in range(1, pages + 1):
            page = fin.read(PAGE_SZ)
            if not page:
                break
            fout.write(decrypt_page(enc_key, page, pgno))
    return pages


def replay_wal(db_path: Path, wal_path: Path, out_path: Path, enc_key: bytes) -> tuple[int, int]:
    """Replay WAL frames onto the decrypted main DB (returns applied, bad)."""
    if not wal_path.exists() or wal_path.stat().st_size < WAL_HDR_SZ:
        return 0, 0
    db = bytearray(db_path.read_bytes())
    wal = wal_path.read_bytes()
    magic, _ver, pgsz, _ckpt, _s1, _s2, _c1, _c2 = struct.unpack(">IIIIIIII", wal[:32])
    if magic not in (0x377F0682, 0x377F0683) or pgsz != PAGE_SZ:
        raise RuntimeError(f"{wal_path.name}: unexpected WAL header (magic={magic:#x}, page={pgsz})")
    frame = WAL_FRAME_HDR_SZ + PAGE_SZ
    off = WAL_HDR_SZ
    applied = bad = 0
    last_db_size = 0
    while off + frame <= len(wal):
        pgno, dbsz, _fs1, _fs2, _fc1, _fc2 = struct.unpack(">IIIIII", wal[off : off + WAL_FRAME_HDR_SZ])
        if pgno == 0:
            break
        page = wal[off + WAL_FRAME_HDR_SZ : off + WAL_FRAME_HDR_SZ + PAGE_SZ]
        off += frame
        try:
            plain = decrypt_page(enc_key, page, pgno, salted=(pgno == 1))
        except Exception:
            bad += 1
            continue
        pos = (pgno - 1) * PAGE_SZ
        if pos + PAGE_SZ > len(db):
            db.extend(b"\x00" * (pos + PAGE_SZ - len(db)))
        db[pos : pos + PAGE_SZ] = plain
        applied += 1
        if dbsz:
            last_db_size = dbsz
    if last_db_size and last_db_size * PAGE_SZ < len(db):
        db = db[: last_db_size * PAGE_SZ]
    out_path.write_bytes(bytes(db))
    return applied, bad


def load_keys(keys_file: str | Path) -> tuple[dict[str, bytes], dict[str, str]]:
    """Return (by_path enc_key bytes, legacy salt->enc_key hex)."""
    raw = json.loads(Path(keys_file).read_text(encoding="utf-8"))
    by_path: dict[str, bytes] = {}
    legacy: dict[str, str] = {}
    for k, v in raw.items():
        if isinstance(v, dict) and v.get("enc_key"):
            by_path[k.replace("/", "\\")] = bytes.fromhex(v["enc_key"])
        elif isinstance(v, str) and len(v) in (64, 66):
            legacy[k.replace("/", "\\")] = v
    return by_path, legacy


def _lookup_key(rel: str, page1: bytes, by_path: dict[str, bytes], legacy: dict[str, str]) -> bytes | None:
    for key in (rel.replace("/", "\\"), rel.replace("\\", "/")):
        if key in by_path:
            return by_path[key]
        if key in legacy:
            return bytes.fromhex(legacy[key])
    salt = page1[:SALT_SZ].hex()
    if salt in by_path:
        return by_path[salt]
    if salt in legacy:
        return bytes.fromhex(legacy[salt])
    return None


def decrypt_all(src_dir: str | Path, keys_file: str | Path, out_dir: str | Path) -> list[dict]:
    """Decrypt every ``*.db`` under src_dir (and replay its ``-wal``)."""
    src = expand_path(src_dir)
    out = expand_path(out_dir)
    if not src.is_dir():
        raise RuntimeError(f"source dir not found: {src}")
    by_path, legacy = load_keys(keys_file)
    results: list[dict] = []
    for db in sorted(src.rglob("*.db")):
        if db.name.endswith(("-wal", "-shm")):
            continue
        rel = str(db.relative_to(src)).replace("/", "\\")
        page1 = db.open("rb").read(PAGE_SZ)
        enc_key = _lookup_key(rel, page1, by_path, legacy)
        if not enc_key:
            results.append({"db": rel, "ok": False, "error": "no key"})
            continue
        out_path = out / rel.replace("\\", "/")
        try:
            pages = decrypt_db_file(db, out_path, enc_key)
            wal_applied, wal_bad = 0, 0
            wal = db.with_name(db.name + "-wal")
            if wal.exists() and wal.stat().st_size > WAL_HDR_SZ:
                tmp = out_path.with_suffix(out_path.suffix + ".walout")
                wal_applied, wal_bad = replay_wal(out_path, wal, tmp, enc_key)
                tmp.replace(out_path)
            results.append(
                {"db": rel, "ok": True, "pages": pages, "wal_applied": wal_applied, "wal_bad": wal_bad, "out": str(out_path)}
            )
        except Exception as e:
            results.append({"db": rel, "ok": False, "error": str(e)})
    return results


# --------------------------------------------------------------------------- #
# Reading decrypted DBs
# --------------------------------------------------------------------------- #
def _require_zstd():
    try:
        import zstandard
    except ImportError as e:  # pragma: no cover
        raise RuntimeError(
            "zstandard is required to decode WeChat message content: pip install 'msgvault[wechat]'"
        ) from e
    return zstandard


def decode_content(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    b = bytes(value)
    if b[:4] == b"\x28\xb5\x2f\xfd":
        zstd = _require_zstd()
        dctx = zstd.ZstdDecompressor()
        with dctx.stream_reader(io.BytesIO(b)) as reader:
            return reader.read().decode("utf-8", "replace")
    return b.decode("utf-8", "replace")


def _ro(path: Path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _decode_mutf7_placeholder(name: str) -> str:  # pragma: no cover - shared helper kept small
    return name


def _dec_dir(cfg: dict, decrypted: str | None) -> Path:
    d = decrypted or cfg.get("wechat", {}).get("decrypted_dir")
    if not d:
        raise RuntimeError("wechat.decrypted_dir is not configured (pass --decrypted or set config)")
    p = expand_path(d)
    if not p.is_dir():
        raise RuntimeError(f"wechat decrypted_dir not found: {p}")
    return p


def load_contacts(dec_dir: Path) -> dict[str, str]:
    p = dec_dir / "contact" / "contact.db"
    if not p.exists():
        return {}
    names: dict[str, str] = {}
    try:
        conn = _ro(p)
        for username, remark, nick, alias in conn.execute(
            "SELECT username, remark, nick_name, alias FROM contact"
        ):
            names[str(username)] = str(remark or nick or alias or username)
        conn.close()
    except sqlite3.Error:
        pass
    return names


def list_sessions(cfg: dict, decrypted: str | None = None) -> list[dict]:
    dec_dir = _dec_dir(cfg, decrypted)
    contacts = load_contacts(dec_dir)
    db = dec_dir / "session" / "session.db"
    if not db.exists():
        raise RuntimeError(f"session db not found: {db}")
    rows = []
    conn = _ro(db)
    try:
        for username, typ, summary, last_ts in conn.execute(
            "SELECT username, type, summary, last_timestamp FROM SessionTable ORDER BY sort_timestamp DESC"
        ):
            username = str(username)
            rows.append(
                {
                    "username": username,
                    "name": contacts.get(username, username),
                    "type": typ,
                    "summary": summary or "",
                    "last_ts": last_ts,
                }
            )
    except sqlite3.Error as e:
        raise RuntimeError(f"cannot read SessionTable: {e}") from None
    finally:
        conn.close()
    return rows


def _msg_databases(dec_dir: Path) -> dict[str, sqlite3.Connection]:
    """Map Msg_<md5(username)> table name -> sqlite connection."""
    out: dict[str, sqlite3.Connection] = {}
    for db in sorted(dec_dir.glob("message/message_*.db")) + sorted(dec_dir.glob("message_message_*.db")):
        try:
            conn = _ro(db)
            for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"):
                out.setdefault(str(name), conn)
        except sqlite3.Error:
            continue
    return out


def _name2id(conns) -> dict[int, str]:
    for conn in conns:
        try:
            return {int(rowid): str(user) for rowid, user in conn.execute("SELECT rowid, user_name FROM Name2Id")}
        except sqlite3.Error:
            continue
    return {}


def export(
    cfg: dict,
    out: str | None = None,
    decrypted: str | None = None,
    chat: str | None = None,
    since: int | None = None,
    limit: int | None = None,
    self_id: str | None = None,
) -> dict:
    """Export decrypted WeChat chats into normalized JSONL."""
    dec_dir = _dec_dir(cfg, decrypted)
    archive = home_dir(out)
    self_id = self_id or cfg.get("wechat", {}).get("self_id") or ""

    contacts = load_contacts(dec_dir)
    sess = list_sessions(cfg, decrypted)
    if chat:
        c = chat.lower()
        sess = [s for s in sess if c in s["name"].lower() or c in s["username"].lower()]

    tables = _msg_databases(dec_dir)
    if not tables:
        raise RuntimeError("no message DB found (expected message/message_0.db next to session/session.db)")
    conns = list({id(c): c for c in tables.values()}.values())
    n2i = _name2id(conns)

    out_dir = archive / "wechat"
    done = []
    errors: list[str] = []
    for s in sess:
        username = s["username"]
        table = "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()
        conn = tables.get(table)
        if conn is None:
            continue
        q = f"SELECT local_id, local_type, real_sender_id, create_time, message_content FROM {table}"
        if since:
            q += f" WHERE create_time >= {int(since)}"
        q += " ORDER BY create_time"
        try:
            rows = list(conn.execute(q))
        except sqlite3.Error as e:
            errors.append(f"{username}: {e}")
            continue
        if limit:
            rows = rows[-limit:]

        conv = s["name"] or username
        jl = out_dir / f"{slug(conv)}.jsonl"
        existing = {r.get("id") for r in iter_jsonl(jl)}
        fresh = []
        for local_id, local_type, real_sender_id, create_time, content in rows:
            lt = int(local_type or 0) & 0xFFFF
            sender_user = n2i.get(int(real_sender_id) if real_sender_id is not None else -1, "")
            sender_name = contacts.get(sender_user, sender_user)
            text = decode_content(content) if lt == 1 else ""
            # group messages carry a "<sender wxid>:\n" prefix in raw content
            if isinstance(text, str) and username.endswith("@chatroom") and sender_user:
                prefix = sender_user + ":\n"
                if text.startswith(prefix):
                    text = text[len(prefix) :]
            mid = f"{username}:{local_id}"
            if mid in existing:
                continue
            fresh.append(
                normalize_message(
                    channel="wechat",
                    conversation=conv,
                    conversation_id=username,
                    msg_id=mid,
                    ts=int(create_time) if create_time else None,
                    sender=sender_name,
                    sender_id=sender_user,
                    direction="out" if self_id and sender_user == self_id else "in",
                    mtype=_TYPE_NAMES.get(lt, f"type_{lt}"),
                    text=text if isinstance(text, str) else str(text),
                    meta={"local_id": local_id, "local_type": lt},
                )
            )
        if fresh:
            append_jsonl(jl, fresh)
        total = sum(1 for _ in iter_jsonl(jl))
        touch_manifest(archive, "wechat", conv, total)
        done.append({"chat": conv, "username": username, "messages": len(rows), "new": len(fresh), "total": total})

    return {
        "channel": "wechat",
        "out": str(out_dir),
        "chats": len(done),
        "new_messages": sum(d["new"] for d in done),
        "details": done,
        "errors": errors,
    }


def status(cfg: dict, decrypted: str | None = None) -> dict:
    import importlib.util

    info = {
        "channel": "wechat",
        "decrypted_dir": None,
        "decrypted_exists": False,
        "deps": {
            "zstandard": importlib.util.find_spec("zstandard") is not None,
            "pycryptodome": importlib.util.find_spec("Crypto") is not None,
        },
    }
    try:
        d = _dec_dir(cfg, decrypted)
        info["decrypted_dir"] = str(d)
        info["decrypted_exists"] = True
        info["dbs"] = len(list(d.rglob("*.db")))
    except Exception as e:
        info["error"] = str(e)
    return info
