"""Recover a single QQ CDN reference after Core has localized a group image."""
from __future__ import annotations

from collections.abc import Mapping
import re

from astrbot.core.message.components import Image, Plain


def _number(value, *, signed=False):
    if type(value) not in (int, str):
        return None
    text = str(value)
    pattern = r"-?[1-9][0-9]{0,23}" if signed else r"[1-9][0-9]{0,23}"
    return text if re.fullmatch(pattern, text) else None


def recover_qq_image_url(event, image, trusted_url):
    """Use the original envelope only for a verified localized image.

    Never open a path, resolve an attachment ID, follow a URL from a text
    segment or use the URL as a new editing source. The caller owns expiry,
    authorization and the usual bounded CDN download.
    """
    try:
        if event.get_platform_name() != "aiocqhttp" or event.is_private_chat():
            return None
        body = event.message_obj
        if getattr(body, "quote_origin_rejected", False):
            return None
        # This is the exact shape produced by PreProcessStage. The path
        # itself is never retained, tested for existence or dereferenced.
        if not (isinstance(image.path, str) and image.path.startswith("/")
                and image.path == image.url == image.file):
            return None
        if not isinstance(image, Image) or sum(part is image for part in body.message) != 1:
            return None
        if any(part is not image and not isinstance(part, Plain) for part in body.message):
            return None
        raw = body.raw_message
        if not isinstance(raw, Mapping) or raw.get("message_type") != "group":
            return None
        sender, bot = _number(event.get_sender_id()), _number(event.get_self_id())
        group, mid = _number(event.get_group_id()), _number(body.message_id, signed=True)
        if not (sender and bot and group and mid) or bot == sender:
            return None
        if (_number(raw.get("self_id")) != bot or _number(raw.get("group_id")) != group
                or _number(raw.get("message_id"), signed=True) != mid
                or _number(raw.get("user_id")) != sender
                or _number(raw["sender"]["user_id"]) != sender):
            return None
        segments = raw.get("message")
        if not isinstance(segments, list) or len(segments) > 64:
            return None
        original = None
        for part in segments:
            if part["type"] == "text" and isinstance(part["data"]["text"], str):
                continue
            if part["type"] != "image" or original is not None:
                return None
            original = part["data"]
            if not isinstance(original, Mapping):
                return None
        if original is None:
            return None
        return trusted_url(original.get("url") or original.get("file"))
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
