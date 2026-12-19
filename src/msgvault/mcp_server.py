"""Minimal MCP stdio server (newline-delimited JSON-RPC 2.0, stdlib only)."""

from __future__ import annotations

import json
import sys

from . import __version__


def _ts(value) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    v = str(value).strip()
    if v.lstrip("-").isdigit():
        return int(v)
    from datetime import datetime, timezone

    return int(datetime.strptime(v, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


TOOLS = [
    {
        "name": "msgvault_status",
        "description": "Show which channels (mail/qq/wechat) are configured and whether their backends are reachable.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "msgvault_list",
        "description": "List conversations: mail folders, QQ sessions (qce), or WeChat sessions (decrypted DB).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": ["mail", "qq", "wechat"]},
                "account": {"type": "string", "description": "mail account name"},
                "decrypted": {"type": "string", "description": "WeChat decrypted DB dir (optional)"},
            },
            "required": ["channel"],
        },
    },
    {
        "name": "msgvault_export",
        "description": "Export messages from a channel into the normalized JSONL archive (idempotent).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": ["mail", "qq", "wechat"]},
                "out": {"type": "string", "description": "archive root (optional)"},
                "account": {"type": "string"},
                "folder": {"type": "string", "default": "INBOX"},
                "session": {"type": "string", "description": "QQ session substring filter"},
                "chat": {"type": "string", "description": "WeChat chat substring filter"},
                "decrypted": {"type": "string"},
                "since": {"type": "string", "description": "unix seconds or YYYY-MM-DD"},
                "limit": {"type": "integer"},
            },
            "required": ["channel"],
        },
    },
    {
        "name": "msgvault_search",
        "description": "Search the normalized archive (text, subject, sender, conversation).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "channel": {"type": "string", "enum": ["mail", "qq", "wechat"]},
                "limit": {"type": "integer", "default": 20},
            },
            "required": ["query"],
        },
    },
]


def _search(args: dict) -> dict:
    from .config import home_dir
    from .store import iter_jsonl

    archive = home_dir(args.get("out"))
    q = str(args.get("query", "")).lower()
    channels = [args["channel"]] if args.get("channel") else ["mail", "qq", "wechat"]
    limit = int(args.get("limit") or 20)
    hits = []
    for ch in channels:
        base = archive / ch
        if not base.exists():
            continue
        for jl in sorted(base.rglob("*.jsonl")):
            for row in iter_jsonl(jl):
                hay = " ".join(str(row.get(k, "")) for k in ("text", "subject", "sender", "conversation"))
                if q in hay.lower():
                    hits.append(row)
                    if len(hits) >= limit:
                        break
            if len(hits) >= limit:
                break
        if len(hits) >= limit:
            break
    return {"query": q, "count": len(hits), "hits": hits}


def call_tool(cfg: dict, name: str, args: dict) -> dict:
    from .adapters import mail, qq, wechat

    if name == "msgvault_status":
        return {"mail": mail.status(cfg), "qq": qq.status(cfg), "wechat": wechat.status(cfg, args.get("decrypted"))}
    if name == "msgvault_list":
        ch = args.get("channel")
        if ch == "mail":
            return {"channel": "mail", "folders": mail.folders(cfg, args.get("account"))}
        if ch == "qq":
            return {"channel": "qq", "sessions": qq.sessions(cfg)}
        if ch == "wechat":
            return {"channel": "wechat", "sessions": wechat.list_sessions(cfg, args.get("decrypted"))}
        raise ValueError(f"unknown channel: {ch!r}")
    if name == "msgvault_export":
        ch = args.get("channel")
        if ch == "mail":
            return mail.export(
                cfg,
                name=args.get("account"),
                folder=args.get("folder", "INBOX"),
                out=args.get("out"),
                since=_ts(args.get("since")),
                limit=args.get("limit"),
            )
        if ch == "qq":
            return qq.export(
                cfg,
                out=args.get("out"),
                session=args.get("session"),
                since=_ts(args.get("since")),
            )
        if ch == "wechat":
            return wechat.export(
                cfg,
                out=args.get("out"),
                decrypted=args.get("decrypted"),
                chat=args.get("chat"),
                since=_ts(args.get("since")),
                limit=args.get("limit"),
            )
        raise ValueError(f"unknown channel: {ch!r}")
    if name == "msgvault_search":
        return _search(args)
    raise ValueError(f"unknown tool: {name}")


def _response(req_id, result=None, error=None) -> dict:
    if error is not None:
        return {"jsonrpc": "2.0", "id": req_id, "error": error}
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def handle_message(cfg: dict, msg: dict) -> dict | None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}
    if req_id is None and str(method or "").startswith("notifications/"):
        return None
    if method == "initialize":
        return _response(
            req_id,
            {
                "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "msgvault", "version": __version__},
            },
        )
    if method == "ping":
        return _response(req_id, {})
    if method == "tools/list":
        return _response(req_id, {"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            result = call_tool(cfg, name, args)
            return _response(
                req_id,
                {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}], "isError": False},
            )
        except Exception as e:
            return _response(
                req_id,
                {"content": [{"type": "text", "text": f"error: {e}"}], "isError": True},
            )
    return _response(req_id, error={"code": -32601, "message": f"Method not found: {method}"})


def serve(cfg: dict) -> None:
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle_message(cfg, msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
