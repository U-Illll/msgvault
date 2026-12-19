"""Archive store helpers: normalized JSONL messages + manifest + state files."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator


def slug(text: str, maxlen: int = 60) -> str:
    """Filesystem-safe stable name (keeps unicode word chars)."""
    s = re.sub(r"[^\w.\-]+", "_", str(text), flags=re.UNICODE).strip("_")
    return (s[:maxlen] or "unnamed")


def iso_time(ts: float | int | None) -> str | None:
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def write_json(path: Path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def append_jsonl(path: Path, rows: Iterable[dict]) -> int:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with open(path, "a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            n += 1
    return n


def iter_jsonl(path: Path) -> Iterator[dict]:
    path = Path(path)
    if not path.exists():
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def manifest_path(root: Path) -> Path:
    return Path(root) / "manifest.json"


def touch_manifest(root: Path, channel: str, conversation: str, count: int) -> None:
    """Record per-conversation totals in <archive>/manifest.json."""
    p = manifest_path(root)
    data = read_json(p, {}) or {}
    channels = data.setdefault("channels", {})
    ch = channels.setdefault(channel, {"conversations": {}})
    convs = ch.setdefault("conversations", {})
    convs[conversation] = {"count": int(count), "updated": iso_time(datetime.now(tz=timezone.utc).timestamp())}
    ch["total"] = sum(int(v.get("count", 0)) for v in convs.values())
    data["updated"] = iso_time(datetime.now(tz=timezone.utc).timestamp())
    write_json(p, data)


def normalize_message(
    *,
    channel: str,
    conversation: str,
    conversation_id: str,
    msg_id: str,
    ts: int | None,
    sender: str,
    sender_id: str,
    direction: str,
    mtype: str,
    text: str,
    **extra,
) -> dict:
    """Common message shape shared by every channel adapter."""
    row = {
        "channel": channel,
        "conversation": conversation,
        "conversation_id": conversation_id,
        "id": msg_id,
        "ts": int(ts) if ts else None,
        "time": iso_time(ts),
        "sender": sender or "",
        "sender_id": sender_id or "",
        "direction": direction,
        "type": mtype,
        "text": text or "",
    }
    if extra:
        row.update(extra)
    return row
