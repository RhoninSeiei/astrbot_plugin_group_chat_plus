"""Provide one recent group image to an otherwise text-only visual follow-up."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import re
import threading
from time import monotonic
from urllib.parse import urlsplit

import aiohttp
from astrbot.core.message.components import At, Image, Plain, Reply

from .qq_image_checks import InvalidImage, verify_image
from .qq_image_origin import recover_qq_image_url


FOLLOWUP = "_gcp_recent_group_image"
_MAX_AGE = 180
_FOLLOWUP_AGE = 45
_MAX_GROUPS = 128
_MAX_BYTES = 8 * 1024 * 1024
_QQ_IMAGE_HOSTS = frozenset({
    "multimedia.nt.qq.com.cn", "gchat.qpic.cn", "gchatpic.qpic.cn",
})
_VISUAL_QUESTION = re.compile(
    r"(?:这(?:个|张图|是)?(?:谁|哪位|什么角色|哪个角色)(?:啊|呀|吗|呢)?"
    r"|(?:这(?:个|张图)?(?:里|上)?(?:是|是不是|不是|像)|图(?:里|中)是)[^。.!！?？,，\n]{1,20}(?:吗|么|[?？])"
    r"|(?:这张图(?:里|上)?|图(?:里|中))(?:是|有)?(?:谁|什么|哪个角色)(?:啊|呀|吗|呢)?)"
    r"[?？]*"
)
_POSITION_QUESTION = re.compile(
    r"(?:(?:哦|噢|嗯)[,，]\s*)?(?:(?:我)?是问|我问的是)?"
    r"(?:(?:这张图[里上]?|图[里中])的?)?"
    r"(?:[左右上下][边侧面]|[左右][上下]角|中间)"
    r"的?(?:(?:这|那)[只个位]|人物|角色)?的?"
    r"(?:(?:是|有)?(?:谁|哪位|什么角色|哪个角色)(?:啊|呀|呢|吗)?"
    r"|(?:是不是|像不像)[^。.!！?？,，\n]{1,20}"
    r"|(?:是|像)[^。.!！?？,，\n]{1,20}(?:吗|么|[?？]))[?？]*"
)
_SHORT_FOLLOWUP = re.compile(
    r"(?:是|是的|对|对的|没错|[\w·・ ]{1,20}里(?:面)?的(?:那[只个位])?)[。.!！?？]*"
)
_LABEL = "这是本群前文可能指向的图片。请根据已有画面直接回答，身份无法确认时说明不确定。"


@dataclass(frozen=True)
class RecentImage:
    received_at: float
    url: str | None = field(repr=False)


@dataclass(frozen=True)
class VisualQuestion:
    image: RecentImage
    sender: str = field(repr=False)
    asked_at: float


@dataclass
class GroupImages:
    latest: RecentImage
    question: VisualQuestion | None = None
    question_attached: bool = False


def _group(event):
    if event.get_platform_name() != "aiocqhttp" or event.is_private_chat():
        return None
    scope = (event.get_platform_id(), event.get_group_id(), event.unified_msg_origin, event.get_self_id())
    return scope if all(scope) else None


def _trusted_url(value):
    if not isinstance(value, str) or len(value) > 4096 or any(c.isspace() or not c.isprintable() for c in value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.netloc.lower() in _QQ_IMAGE_HOSTS
                and parsed.path.startswith("/") and not parsed.fragment):
            return value
    except ValueError:
        pass
    return None


def _question_text(event, components):
    if any(not isinstance(part, Plain) and not (
        isinstance(part, At) and str(part.qq) == event.get_self_id()
    ) for part in components):
        return ""
    text = "".join(part.text for part in components if isinstance(part, Plain)).strip()
    return text if len(text) <= 48 else ""


def observe(event, recent, *, received_at, permitted):
    event.set_extra(FOLLOWUP, None)
    scope = _group(event)
    if scope is None:
        return

    group = recent.get(scope)
    if (getattr(event, "quote_origin_rejected", False)
            or getattr(event.message_obj, "quote_origin_rejected", False)):
        permitted = False
    components = event.get_messages()
    images = [part for part in components if isinstance(part, Image)]
    if images:
        if group is not None and group.latest.received_at >= received_at:
            return
        url = None
        if len(images) == 1 and permitted and not any(isinstance(part, Reply) for part in components):
            image = images[0]
            url = (_trusted_url(image.url) or _trusted_url(image.file)
                   or recover_qq_image_url(event, image, _trusted_url))
        # An ambiguous or unusable newer image must not select an older photo.
        for key in [key for key, entry in recent.items() if received_at - entry.latest.received_at > _MAX_AGE]:
            del recent[key]
        image = RecentImage(received_at, url)
        group = recent.get(scope)
        if group is not None:
            # Requests that already selected a photo retain it when another photo arrives.
            group.latest = image
        else:
            recent[scope] = GroupImages(image)
        if len(recent) > _MAX_GROUPS:
            del recent[min(recent, key=lambda key: recent[key].latest.received_at)]
        return

    if not permitted or group is None:
        return
    sender = event.get_sender_id()
    if not sender:
        return
    text = _question_text(event, components)
    question = group.question
    if _VISUAL_QUESTION.fullmatch(text) or _POSITION_QUESTION.fullmatch(text):
        image = group.latest
        if image.url and 0 <= received_at - image.received_at <= _MAX_AGE:
            selected = VisualQuestion(image, sender, received_at)
            if question is None or received_at >= question.asked_at:
                group.question = selected
                group.question_attached = False
            event.set_extra(FOLLOWUP, (scope, group, selected))
        elif question is not None and question.sender == sender and received_at >= question.asked_at:
            group.question = None
        return
    if question is None or sender != question.sender:
        return
    age = received_at - question.asked_at
    if 0 <= age <= _FOLLOWUP_AGE and _SHORT_FOLLOWUP.fullmatch(text):
        if group.question_attached and received_at - question.image.received_at <= _MAX_AGE:
            event.set_extra(FOLLOWUP, (scope, group, question))
    elif age >= 0:
        group.question = None


async def _download(url):
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=3), trust_env=False, auto_decompress=False,
    ) as session:
        async with session.get(url, allow_redirects=False) as response:
            if response.status != 200:
                return None
            if response.content_length is not None and response.content_length > _MAX_BYTES:
                return None
            data = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                if len(data) + len(chunk) > _MAX_BYTES:
                    return None
                data.extend(chunk)
    cancel = threading.Event()
    try:
        mime = await asyncio.to_thread(verify_image, bytes(data), cancel)
    finally:
        cancel.set()
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


async def attach(event, req, recent, *, allowed):
    from astrbot.core.agent.message import ImageURLPart, TextPart

    selection = event.get_extra(FOLLOWUP)
    event.set_extra(FOLLOWUP, None)
    if selection is None or not allowed() or req.image_urls or any(
        (part.get("type") if isinstance(part, dict) else part.type) == "image_url"
        for part in (req.extra_user_content_parts or ())
    ):
        return "skipped"
    scope, group, question = selection
    image = question.image
    if scope != _group(event) or recent.get(scope) is not group or question.sender != event.get_sender_id():
        return "scope_changed"
    if not image.url or monotonic() - image.received_at > _MAX_AGE:
        return "expired"
    try:
        url = await asyncio.wait_for(_download(image.url), timeout=4)
    except (aiohttp.ClientError, TimeoutError, InvalidImage):
        return "unavailable"
    if not url:
        return "unavailable"
    if not allowed() or recent.get(scope) is not group or _group(event) != scope or question.sender != event.get_sender_id():
        return "scope_changed"
    if monotonic() - image.received_at > _MAX_AGE:
        return "expired"
    req.extra_user_content_parts = [
        *(req.extra_user_content_parts or ()),
        TextPart(text=_LABEL).mark_as_temp(),
        ImageURLPart(image_url=ImageURLPart.ImageURL(url=url)).mark_as_temp(),
    ]
    if group.question is question:
        group.question_attached = True
    return "attached"
