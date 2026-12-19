"""Channel adapters registry."""

from __future__ import annotations

CHANNELS = ("mail", "qq", "wechat")


def get_adapter(channel: str):
    if channel == "mail":
        from . import mail

        return mail
    if channel == "qq":
        from . import qq

        return qq
    if channel == "wechat":
        from . import wechat

        return wechat
    raise ValueError(f"unknown channel: {channel}")
