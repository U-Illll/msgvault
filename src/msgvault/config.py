"""Configuration and path helpers.

Config resolution order:
  1. --config PATH
  2. $MSGVAULT_CONFIG
  3. ~/.config/msgvault/config.toml

Archive root resolution order:
  1. --out DIR
  2. $MSGVAULT_HOME
  3. ~/.local/share/msgvault
"""

from __future__ import annotations

import os
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    tomllib = None  # type: ignore[assignment]

DEFAULT_CONFIG_PATH = "~/.config/msgvault/config.toml"
DEFAULT_HOME = "~/.local/share/msgvault"


def expand_path(value: str | os.PathLike) -> Path:
    return Path(os.path.expandvars(str(value))).expanduser()


def load_config(path: str | None = None) -> dict:
    """Load the TOML config; return {} if the file does not exist."""
    cfg_path = path or os.environ.get("MSGVAULT_CONFIG") or DEFAULT_CONFIG_PATH
    p = expand_path(cfg_path)
    if not p.exists():
        return {}
    if tomllib is None:
        raise RuntimeError("msgvault requires Python 3.11+ (tomllib unavailable)")
    with open(p, "rb") as fh:
        return tomllib.load(fh)


def home_dir(out: str | None = None) -> Path:
    """Archive root (also holds local state such as IMAP UID maps)."""
    p = expand_path(out or os.environ.get("MSGVAULT_HOME") or DEFAULT_HOME)
    p.mkdir(parents=True, exist_ok=True)
    return p


def read_secret(
    value: str | None = None,
    file_path: str | None = None,
    env: str | None = None,
) -> str | None:
    """Resolve a credential from literal / file / environment, in that order.

    Secret files keep one secret on the first non-empty, non-comment line
    (extra lines are ignored so an address + auth-code pair still works:
    callers that need the second line pass ``line=2``).
    """
    if value:
        return value
    if file_path:
        f = expand_path(file_path)
        if not f.exists():
            raise FileNotFoundError(f"secret file not found: {f}")
        lines = [
            ln.strip()
            for ln in f.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        if lines:
            return lines[0]
    if env and os.environ.get(env):
        return os.environ[env]
    return None


def read_secret_lines(file_path: str) -> list[str]:
    f = expand_path(file_path)
    if not f.exists():
        raise FileNotFoundError(f"secret file not found: {f}")
    return [
        ln.strip()
        for ln in f.read_text(encoding="utf-8", errors="replace").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
