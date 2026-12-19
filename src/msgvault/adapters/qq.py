"""QQ adapter: QQ Chat Exporter (qce) HTTP API.

Requires qce WebUI running locally (usually http://127.0.0.1:40653/qce) with a
token in ``~/.qq-chat-exporter/security.json`` (``accessToken``).

Config example:

    [qq]
    base_url = "http://127.0.0.1:40653"
    token_file = "~/.qq-chat-exporter/security.json"
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from ..config import expand_path, home_dir, read_secret
from ..store import append_jsonl, iter_jsonl, normalize_message, read_json, slug, touch_manifest, write_json

DEFAULT_BASE = "http://127.0.0.1:40653"
DEFAULT_TOKEN_FILE = "~/.qq-chat-exporter/security.json"


# --------------------------------------------------------------------------- #
# Config / token
# --------------------------------------------------------------------------- #
def _cfg(cfg: dict) -> dict:
    return cfg.get("qq", {}) or {}


def base_url(cfg: dict) -> str:
    return str(_cfg(cfg).get("base_url") or DEFAULT_BASE).rstrip("/")


def get_token(cfg: dict) -> str:
    q = _cfg(cfg)
    tok = q.get("token")
    if tok:
        return tok
    env = read_secret(env="MSGVAULT_QQ_TOKEN")
    if env:
        return env
    tf = expand_path(q.get("token_file") or DEFAULT_TOKEN_FILE)
    if tf.exists():
        raw = tf.read_text(encoding="utf-8", errors="replace").strip()
        if raw.startswith("{"):
            try:
                data = json.loads(raw)
                tok = data.get("accessToken") or data.get("token") or ""
                if tok:
                    return str(tok)
            except json.JSONDecodeError:
                pass
        elif raw:
            return raw.splitlines()[0].strip()
    raise RuntimeError(
        "QQ token not found: set [qq].token / token_file, MSGVAULT_QQ_TOKEN, "
        f"or make sure {DEFAULT_TOKEN_FILE} contains accessToken"
    )


def _redact(text: str, token: str) -> str:
    return text.replace(token, "***") if token else text


# --------------------------------------------------------------------------- #
# HTTP client
# --------------------------------------------------------------------------- #
class QceClient:
    def __init__(self, base: str, token: str, timeout: float = 60.0):
        self.base = base.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _headers(self) -> dict:
        h = {"Accept": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
            h["X-Access-Token"] = self.token
        return h

    def request(self, method: str, path: str, body: dict | None = None, timeout: float | None = None):
        url = path if path.startswith("http") else self.base + path
        data = None
        headers = self._headers()
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            detail = e.read()[:500].decode("utf-8", "replace")
            raise RuntimeError(_redact(f"qce HTTP {e.code} {path}: {detail}", self.token)) from None
        except urllib.error.URLError as e:
            raise RuntimeError(f"qce unreachable at {self.base}: {e.reason}") from None
        if raw[:1] in (b"{", b"["):
            return json.loads(raw.decode("utf-8", "replace"))
        return raw

    def get_json(self, path: str):
        out = self.request("GET", path)
        return out if isinstance(out, (dict, list)) else {"raw": out.decode("utf-8", "replace")}

    def post_json(self, path: str, body: dict):
        return self.request("POST", path, body=body)

    def get_bytes(self, path: str) -> bytes:
        out = self.request("GET", path)
        return out if isinstance(out, (bytes, bytearray)) else json.dumps(out).encode()


def client(cfg: dict) -> QceClient:
    return QceClient(base_url(cfg), get_token(cfg))


# --------------------------------------------------------------------------- #
# Paths / normalization
# --------------------------------------------------------------------------- #
def win_path_to_posix(p: str) -> str:
    """Convert ``\\\\?\\C:\\...`` Windows paths to ``/mnt/c/...`` for WSL use."""
    p = str(p or "").strip()
    if p.startswith("\\\\?\\"):
        p = p[4:]
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", p)
    if m:
        return f"/mnt/{m.group(1).lower()}/" + m.group(2).replace("\\", "/")
    return p


def _unwrap_envelope(resp) -> dict:
    """qce responses are ``{"success": bool, "data": ...}``."""
    if isinstance(resp, dict) and "data" in resp and ("success" in resp or "code" in resp):
        if resp.get("success") is False:
            err = resp.get("error") or resp.get("message") or resp
            raise RuntimeError(f"qce API error: {err}")
        d = resp.get("data")
        return d if isinstance(d, dict) else {"data": d}
    return resp if isinstance(resp, dict) else {"data": resp}


def normalize_export(data: dict, fallback_name: str = "") -> tuple[str, list[dict]]:
    """Turn a qce JSON export (chatInfo + messages) into normalized rows."""
    chat = data.get("chatInfo") or {}
    conv_id = str(chat.get("peerUid") or chat.get("peerUin") or fallback_name)
    conv_name = str(chat.get("name") or fallback_name or conv_id)
    self_uid = str(chat.get("selfUid") or "")
    rows: list[dict] = []
    for m in data.get("messages") or []:
        if not isinstance(m, dict):
            continue
        sender = m.get("sender") or {}
        content = m.get("content") or {}
        if isinstance(content, dict):
            text = content.get("text") or ""
        else:
            text = str(content)
        ts_ms = m.get("timestamp")
        ts = int(ts_ms) // 1000 if isinstance(ts_ms, (int, float)) and ts_ms else None
        s_uid = str(sender.get("uid") or sender.get("uin") or "")
        rows.append(
            normalize_message(
                channel="qq",
                conversation=conv_name,
                conversation_id=conv_id,
                msg_id=str(m.get("id") or m.get("seq") or ""),
                ts=ts,
                sender=str(sender.get("name") or sender.get("groupCard") or ""),
                sender_id=s_uid,
                direction="out" if self_uid and s_uid == self_uid else "in",
                mtype=str(m.get("type") or "text"),
                text=str(text),
                meta={"chatType": chat.get("type"), "seq": m.get("seq")},
            )
        )
    return conv_name, rows


# --------------------------------------------------------------------------- #
# API commands
# --------------------------------------------------------------------------- #
def status(cfg: dict, timeout: float = 1.5) -> dict:
    base = base_url(cfg)
    info = {"channel": "qq", "base_url": base, "token_present": False, "reachable": False}
    try:
        get_token(cfg)
        info["token_present"] = True
    except RuntimeError as e:
        info["token_error"] = str(e)
    try:
        req = urllib.request.Request(base + "/qce", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            info["reachable"] = resp.status == 200
            info["http_status"] = resp.status
    except Exception as e:
        info["reachable"] = False
        info["error"] = str(e)
    return info


def _paged_items(cli: QceClient, path: str, key: str, limit: int = 200, max_pages: int = 20) -> list[dict]:
    items: list[dict] = []
    for page in range(1, max_pages + 1):
        resp = cli.get_json(f"{path}?page={page}&limit={limit}")
        data = _unwrap_envelope(resp)
        batch = data.get(key) or []
        if not isinstance(batch, list):
            break
        items.extend(x for x in batch if isinstance(x, dict))
        if not data.get("hasNext") or not batch:
            break
    return items


def sessions(cfg: dict) -> list[dict]:
    """List friends + groups from qce, normalized to export request entries."""
    cli = client(cfg)
    out: list[dict] = []

    try:
        friends = _paged_items(cli, "/api/friends", "friends")
    except Exception:
        friends = []
    for f in friends:
        uid = str(f.get("uid") or f.get("userUid") or f.get("peerUid") or "")
        uin = str(f.get("uin") or f.get("peerUin") or "")
        name = str(f.get("remark") or f.get("nick") or f.get("nickname") or f.get("name") or uid)
        out.append(
            {
                "chatType": int(f.get("chatType") or 1),
                "peerUid": uid or uin,
                "peerUin": uin,
                "name": name,
            }
        )

    try:
        groups = _paged_items(cli, "/api/groups", "groups")
    except Exception:
        groups = []
    for g in groups:
        code = str(g.get("groupCode") or g.get("groupUid") or g.get("peerUid") or g.get("code") or "")
        name = str(g.get("groupName") or g.get("name") or g.get("remark") or code)
        out.append({"chatType": 2, "peerUid": code, "peerUin": "", "name": name})

    # de-dup by (chatType, peerUid)
    seen = set()
    uniq = []
    for s in out:
        k = (s["chatType"], s["peerUid"])
        if k in seen or not s["peerUid"]:
            continue
        seen.add(k)
        uniq.append(s)
    return uniq


def _session_matches(s: dict, needle: str) -> bool:
    needle = needle.lower()
    return needle in str(s.get("name", "")).lower() or needle in str(s.get("peerUid", "")).lower() or needle == str(s.get("peerUin", ""))


def _task_status(t: dict) -> str:
    st = t.get("status")
    if st:
        return str(st)
    cfg_raw = t.get("state") or t.get("config") or {}
    if isinstance(cfg_raw, str):
        try:
            cfg_raw = json.loads(cfg_raw)
        except json.JSONDecodeError:
            cfg_raw = {}
    if isinstance(cfg_raw, dict):
        return str(cfg_raw.get("status") or "")
    return ""


def _task_details(t: dict) -> dict:
    """Flatten task fields that may live in a JSON-string ``state``/``config``."""
    out = dict(t)
    for key in ("state", "config"):
        raw = t.get(key)
        if isinstance(raw, str) and raw.strip().startswith("{"):
            try:
                out.update(json.loads(raw))
            except json.JSONDecodeError:
                pass
        elif isinstance(raw, dict):
            out.update(raw)
    return out


def _download_result(cli: QceClient, task: dict, raw_dir: Path) -> Path:
    d = _task_details(task)
    fp = d.get("filePath")
    if fp:
        candidates = [str(fp), win_path_to_posix(str(fp))]
        for c in candidates:
            p = Path(c)
            if p.exists() and p.is_file():
                raw_dir.mkdir(parents=True, exist_ok=True)
                dest = raw_dir / (d.get("fileName") or p.name)
                if not dest.exists() or dest.stat().st_size != p.stat().st_size:
                    dest.write_bytes(p.read_bytes())
                return dest
    url = d.get("downloadUrl")
    if not url:
        raise RuntimeError(f"task {d.get('taskId') or d.get('id')}: no filePath / downloadUrl")
    if not str(url).startswith("http"):
        url = base_url_from_client(cli) + str(url)
    raw = cli.get_bytes(str(url))
    raw_dir.mkdir(parents=True, exist_ok=True)
    dest = raw_dir / (d.get("fileName") or f"{d.get('taskId') or 'export'}.json")
    dest.write_bytes(bytes(raw))
    return dest


def base_url_from_client(cli: QceClient) -> str:
    return cli.base.rstrip("/")


def export(
    cfg: dict,
    out: str | None = None,
    session: str | None = None,
    sessions_file: str | None = None,
    since: int | None = None,
    incremental: bool = False,
    timeout: int = 1200,
    poll: float = 3.0,
) -> dict:
    """Queue qce exports for selected sessions, wait, normalize into archive."""
    archive = home_dir(out)
    cli = client(cfg)

    if sessions_file:
        raw = json.loads(expand_path(sessions_file).read_text(encoding="utf-8"))
        sess = [
            {
                "chatType": int(s.get("chatType") or (2 if str(s.get("peerUid", "")).isdigit() else 1)),
                "peerUid": str(s.get("peerUid") or ""),
                "peerUin": str(s.get("peerUin") or ""),
                "name": str(s.get("name") or s.get("sessionName") or s.get("peerUid") or ""),
            }
            for s in (raw if isinstance(raw, list) else raw.get("sessions") or [])
            if isinstance(s, dict)
        ]
    else:
        sess = sessions(cfg)

    if session:
        sess = [s for s in sess if _session_matches(s, session)]
    if not sess:
        raise RuntimeError("no QQ sessions selected (check qce login / --session / --sessions-file)")

    cursor_path = archive / "state" / "qq-cursor.json"
    cursor: dict = read_json(cursor_path, {}) or {}

    queued: dict[str, dict] = {}
    errors: list[str] = []
    for s in sess:
        peer = {"chatType": s["chatType"], "peerUid": s["peerUid"]}
        if s.get("peerUin"):
            peer["peerUin"] = s["peerUin"]
        start_ts = since
        if incremental and not start_ts:
            start_ts = cursor.get(s["peerUid"])
        body = {
            "peer": peer,
            "sessionName": s.get("name") or s["peerUid"],
            "format": "JSON",
            "options": {
                "batchSize": 5000,
                "includeSystemMessages": False,
                "filterPureImageMessages": False,
                "prettyFormat": True,
                "preferGroupMemberName": True,
            },
        }
        if start_ts:
            body["filter"] = {"startTime": int(start_ts), "includeRecalled": False}
        try:
            resp = cli.post_json("/api/messages/export", body)
            data = _unwrap_envelope(resp)
            tid = str(data.get("taskId") or data.get("id") or "")
            if not tid:
                raise RuntimeError(f"no taskId in response: {resp}")
            queued[tid] = s
        except Exception as e:
            errors.append(f"{s.get('name')}: {e}")

    if not queued:
        raise RuntimeError("qce queued 0 tasks: " + "; ".join(errors[:5]))

    # poll until all tasks reach a terminal state
    deadline = time.time() + timeout
    tasks_by_key: dict[str, dict] = {}
    while time.time() < deadline:
        try:
            resp = cli.get_json("/api/tasks")
            data = _unwrap_envelope(resp)
            tasks = data.get("tasks") or []
            tasks_by_key = {str(t.get("id") or t.get("taskId")): t for t in tasks if isinstance(t, dict)}
            # qce can key by numeric id or taskId string; index both
            for t in tasks:
                if isinstance(t, dict):
                    tasks_by_key[str(t.get("taskId") or t.get("id"))] = t
            pending = []
            for tid in queued:
                t = tasks_by_key.get(tid)
                st = _task_status(t) if t else "queued"
                if st in ("queued", "running", "pending", ""):
                    pending.append(tid)
            if not pending:
                break
        except Exception as e:
            errors.append(f"poll: {e}")
        time.sleep(poll)

    raw_dir = archive / "qq" / "raw"
    out_dir = archive / "qq"
    added_total = 0
    tasks_done = []
    for tid, s in queued.items():
        t = tasks_by_key.get(tid)
        d = _task_details(t or {"taskId": tid, "status": "unknown"})
        st = _task_status(t or {})
        if st != "completed":
            errors.append(f"{s.get('name')}: task {tid} status={st or 'unknown'}")
            continue
        try:
            raw_path = _download_result(cli, t, raw_dir)
            data = json.loads(raw_path.read_text(encoding="utf-8"))
            conv_name, rows = normalize_export(data, fallback_name=s.get("name") or s["peerUid"])
            conv_dir = out_dir / slug(conv_name or s["peerUid"])
            jl = conv_dir / "messages.jsonl"
            existing_ids = {r.get("id") for r in iter_jsonl(jl)}
            fresh = [r for r in rows if r.get("id") not in existing_ids]
            if fresh:
                append_jsonl(jl, fresh)
            added_total += len(fresh)
            touch_manifest(archive, "qq", f"{s.get('name') or conv_name}", len(rows))
            # advance cursor to the newest timestamp seen
            max_ts = max((r["ts"] for r in rows if r.get("ts")), default=None)
            if max_ts:
                prev = cursor.get(s["peerUid"]) or 0
                cursor[s["peerUid"]] = max(int(prev), int(max_ts))
            tasks_done.append({"task": tid, "session": s.get("name"), "messages": len(rows), "new": len(fresh), "raw": str(raw_path)})
        except Exception as e:
            errors.append(f"{s.get('name')}: {e}")

    write_json(cursor_path, cursor)
    return {
        "channel": "qq",
        "queued": len(queued),
        "completed": len(tasks_done),
        "new_messages": added_total,
        "tasks": tasks_done,
        "errors": errors,
    }
