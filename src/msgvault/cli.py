"""msgvault command line interface."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .config import home_dir, load_config
from .store import iter_jsonl


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def parse_since(value: str | None) -> int | None:
    if not value:
        return None
    v = str(value).strip()
    if v.lstrip("-").isdigit():
        return int(v)
    try:
        from datetime import datetime, timezone

        dt = datetime.strptime(v, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        raise SystemExit(f"invalid --since value: {value!r} (use unix seconds or YYYY-MM-DD)")


def emit(args, payload, human: str | list[str] | None = None) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if isinstance(human, str):
            print(human)
        elif isinstance(human, list):
            print("\n".join(human))
        else:
            print(json.dumps(payload, ensure_ascii=False, indent=2))


def _archive(args):
    return home_dir(getattr(args, "out", None))


# --------------------------------------------------------------------------- #
# Channel handlers
# --------------------------------------------------------------------------- #
def cmd_channels(args) -> int:
    cfg = load_config(args.config)
    from .adapters import mail, qq, wechat

    mail_info = mail.status(cfg)
    qq_info = qq.status(cfg)
    wx_info = wechat.status(cfg)

    payload = {"channels": {"mail": mail_info, "qq": qq_info, "wechat": wx_info}}
    lines = [
        f"mail    accounts={len(mail_info['accounts'])} "
        + ", ".join(a["name"] for a in mail_info["accounts"]),
        f"qq      reachable={qq_info['reachable']} token={qq_info['token_present']} base={qq_info['base_url']}",
        f"wechat  decrypted_dir={wx_info.get('decrypted_dir')} deps={wx_info['deps']}",
    ]
    emit(args, payload, lines)
    return 0


def cmd_mail(args) -> int:
    cfg = load_config(args.config)
    from .adapters import mail

    if args.mail_cmd == "status":
        payload = mail.status(cfg, args.account)
        emit(args, payload, json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if args.mail_cmd == "folders":
        rows = mail.folders(cfg, args.account)
        emit(
            args,
            rows,
            [f"{r['name']}\t({r['raw']})\t{r['flags']}" for r in rows],
        )
        return 0
    if args.mail_cmd == "list":
        rows = mail.list_messages(
            cfg,
            name=args.account,
            folder=args.folder,
            limit=args.limit,
            since=parse_since(args.since),
        )
        emit(
            args,
            rows,
            [f"{r['time'] or '-'}  {r['from']['name'] or r['from']['addr']}  {r['subject']}" for r in rows],
        )
        return 0
    if args.mail_cmd == "export":
        res = mail.export(
            cfg,
            name=args.account,
            folder=args.folder,
            out=args.out,
            since=parse_since(args.since),
            refresh=args.refresh,
            limit=args.limit,
        )
        emit(
            args,
            res,
            f"mail[{res['account']}:{res['folder']}] matched={res['matched']} new={res['new']} "
            f"dup={res['duplicates']} failed={res['failed']} total={res['total']} -> {res['out']}",
        )
        return 0
    raise SystemExit(f"unknown mail command: {args.mail_cmd}")


def cmd_qq(args) -> int:
    cfg = load_config(args.config)
    from .adapters import qq

    if args.qq_cmd == "status":
        payload = qq.status(cfg)
        emit(args, payload, json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if args.qq_cmd == "sessions":
        rows = qq.sessions(cfg)
        emit(args, rows, [f"{r['chatType']}\t{r['peerUid']}\t{r['name']}" for r in rows])
        return 0
    if args.qq_cmd == "export":
        res = qq.export(
            cfg,
            out=args.out,
            session=args.session,
            sessions_file=args.sessions_file,
            since=parse_since(args.since),
            incremental=args.incremental,
            timeout=args.timeout,
        )
        emit(
            args,
            res,
            f"qq queued={res['queued']} completed={res['completed']} new={res['new_messages']} "
            f"errors={len(res['errors'])}",
        )
        return 0
    raise SystemExit(f"unknown qq command: {args.qq_cmd}")


def cmd_wechat(args) -> int:
    cfg = load_config(args.config)
    from .adapters import wechat

    if args.wechat_cmd == "status":
        payload = wechat.status(cfg, decrypted=args.decrypted)
        emit(args, payload, json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if args.wechat_cmd == "sessions":
        rows = wechat.list_sessions(cfg, decrypted=args.decrypted)
        emit(
            args,
            rows,
            [f"{r['last_ts']}\t{r['type']}\t{r['name']}\t{r['username']}" for r in rows],
        )
        return 0
    if args.wechat_cmd == "decrypt":
        res = wechat.decrypt_all(args.src, args.keys, args.decrypted_out)
        ok = sum(1 for r in res if r.get("ok"))
        summary = {"total": len(res), "ok": ok, "failed": len(res) - ok, "results": res}
        emit(
            args,
            summary,
            [f"{'OK ' if r.get('ok') else 'ERR'} {r['db']} {r.get('error', '')}" for r in res],
        )
        return 0 if ok else 1
    if args.wechat_cmd == "export":
        res = wechat.export(
            cfg,
            out=args.out,
            decrypted=args.decrypted,
            chat=args.chat,
            since=parse_since(args.since),
            limit=args.limit,
            self_id=args.self_id,
        )
        emit(
            args,
            res,
            f"wechat chats={res['chats']} new={res['new_messages']} errors={len(res['errors'])} -> {res['out']}",
        )
        return 0
    raise SystemExit(f"unknown wechat command: {args.wechat_cmd}")


def cmd_search(args) -> int:
    archive = _archive(args)
    q = args.query.lower()
    channels = [args.channel] if args.channel else ["mail", "qq", "wechat"]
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
                    if len(hits) >= args.limit:
                        break
            if len(hits) >= args.limit:
                break
        if len(hits) >= args.limit:
            break
    payload = {"query": args.query, "count": len(hits), "hits": hits}
    emit(
        args,
        payload,
        [f"[{h['channel']}] {h['time'] or '-'} {h['conversation']} | {h['sender']}: {h['text'][:120]}" for h in hits],
    )
    return 0


def cmd_mcp(args) -> int:
    from .mcp_server import serve

    serve(load_config(args.config))
    return 0


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #
def _with_json(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
    # SUPPRESS keeps a top-level --json from being overwritten when unused here
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="machine-readable JSON output")
    return p


def _with_out(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
    # SUPPRESS keeps a top-level --out from being overwritten when unused here
    p.add_argument("--out", default=argparse.SUPPRESS, help="archive root (default ~/.local/share/msgvault)")
    return p


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="msgvault",
        description="Agent-friendly unified archive CLI for email (IMAP), QQ (qce) and WeChat (local DB)",
    )
    parser.add_argument("--version", action="version", version=f"msgvault {__version__}")
    parser.add_argument("-c", "--config", help="config.toml path (default ~/.config/msgvault/config.toml)")
    parser.add_argument("--json", action="store_true", help="machine-readable JSON output")
    parser.add_argument("--out", help="archive root (default $MSGVAULT_HOME or ~/.local/share/msgvault)")

    sub = parser.add_subparsers(dest="cmd", required=True)

    # channels
    p = sub.add_parser("channels", help="show configured channels and readiness")
    _with_json(p)
    p.set_defaults(func=cmd_channels)

    # mail
    p = sub.add_parser("mail", help="IMAP mail adapter")
    _with_json(p)
    m = p.add_subparsers(dest="mail_cmd", required=True)

    q = m.add_parser("status", help="show configured accounts")
    _with_json(q)
    q.add_argument("--account")

    q = m.add_parser("folders", help="list IMAP folders")
    _with_json(q)
    q.add_argument("--account")

    q = m.add_parser("list", help="list recent messages (headers only)")
    _with_json(q)
    q.add_argument("--account")
    q.add_argument("--folder", default="INBOX")
    q.add_argument("-n", "--limit", type=int, default=20)
    q.add_argument("--since", help="unix seconds or YYYY-MM-DD")

    q = m.add_parser("export", help="batch export a folder (incremental, idempotent)")
    _with_json(q)
    _with_out(q)
    q.add_argument("--account")
    q.add_argument("--folder", default="INBOX")
    q.add_argument("--since", help="unix seconds or YYYY-MM-DD")
    q.add_argument("--limit", type=int, help="only the last N messages")
    q.add_argument("--refresh", action="store_true", help="re-fetch already archived UIDs")

    # qq
    p = sub.add_parser("qq", help="QQ Chat Exporter (qce) adapter")
    _with_json(p)
    m = p.add_subparsers(dest="qq_cmd", required=True)

    q = m.add_parser("status", help="check qce reachability and token")
    _with_json(q)

    q = m.add_parser("sessions", help="list friends and groups from qce")
    _with_json(q)

    q = m.add_parser("export", help="queue qce exports and normalize the results")
    _with_json(q)
    _with_out(q)
    q.add_argument("--session", help="substring filter on session name / peerUid")
    q.add_argument("--sessions-file", help="sessions.json (list of {chatType,peerUid,peerUin,name})")
    q.add_argument("--since", help="unix seconds or YYYY-MM-DD")
    q.add_argument("--incremental", action="store_true", help="use per-session cursor as startTime")
    q.add_argument("--timeout", type=int, default=1200)

    # wechat
    p = sub.add_parser("wechat", help="WeChat local DB adapter")
    _with_json(p)
    m = p.add_subparsers(dest="wechat_cmd", required=True)

    q = m.add_parser("status", help="show decrypted dir and optional dependencies")
    _with_json(q)
    q.add_argument("--decrypted")

    q = m.add_parser("sessions", help="list sessions from the decrypted DB")
    _with_json(q)
    q.add_argument("--decrypted")

    q = m.add_parser("decrypt", help="decrypt *.db from a WeChat db_storage dir using all_keys.json")
    _with_json(q)
    q.add_argument("--src", required=True, help="WeChat db_storage directory")
    q.add_argument("--keys", required=True, help="all_keys.json produced by your key extractor")
    q.add_argument("--decrypted-out", required=True, help="output directory for decrypted DBs")

    q = m.add_parser("export", help="export chats from decrypted DBs to normalized JSONL")
    _with_json(q)
    _with_out(q)
    q.add_argument("--decrypted", help="decrypted DB directory")
    q.add_argument("--chat", help="substring filter on chat name / username")
    q.add_argument("--since", help="unix seconds or YYYY-MM-DD")
    q.add_argument("--limit", type=int, help="last N messages per chat")
    q.add_argument("--self-id", help="your wxid (for direction=out)")

    # search
    p = sub.add_parser("search", help="search normalized archive")
    _with_json(p)
    _with_out(p)
    p.add_argument("query")
    p.add_argument("--channel", choices=["mail", "qq", "wechat"])
    p.add_argument("--limit", type=int, default=50)

    # mcp
    p = sub.add_parser("mcp", help="run the MCP stdio server")
    p.set_defaults(func=cmd_mcp)

    return parser


SUBCOMMANDS = {
    "channels": cmd_channels,
    "mail": cmd_mail,
    "qq": cmd_qq,
    "wechat": cmd_wechat,
    "search": cmd_search,
    "mcp": cmd_mcp,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None) or SUBCOMMANDS.get(getattr(args, "cmd", ""))
    if func is None:
        parser.print_help()
        return 2
    try:
        return int(func(args) or 0)
    except KeyboardInterrupt:
        return 130
    except (RuntimeError, FileNotFoundError, ValueError) as e:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(e)}, ensure_ascii=False))
        else:
            print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
