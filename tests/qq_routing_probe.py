"""Focused QQ routing checks for an AstrBot test environment."""
from types import SimpleNamespace

import pytest
from astrbot_plugin_group_chat_plus.main import ChatPlus


def sample():
    chain = []
    return SimpleNamespace(
        get_platform_name=lambda: "aiocqhttp", get_sender_id=lambda: "555",
        get_self_id=lambda: "789", get_group_id=lambda: "321",
        is_private_chat=lambda: False,
        message_obj=SimpleNamespace(message=chain),
        get_messages=lambda: chain,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["normal", "expired", "revoked", "different_bot", "reset", "current_image"])
async def test_temporary_image_requires_same_room_and_live_permission(monkeypatch, case):
    from unittest.mock import AsyncMock

    from astrbot.core.message.components import Image, Plain
    from astrbot_plugin_group_chat_plus.utils import recent_group_image as images

    event = sample()
    event.get_platform_id = lambda: "adapter"
    event.unified_msg_origin = "adapter:GroupMessage:321"
    event.extras = {}
    event.set_extra = event.extras.__setitem__
    event.get_extra = event.extras.get
    recent = {}
    event.get_messages()[:] = [Image(file="fixture", url="https://gchat.qpic.cn/test")]
    images.observe(event, recent, received_at=1, permitted=True)
    event.get_messages()[:] = [Plain("这是谁？")]
    images.observe(event, recent, received_at=6, permitted=True)
    allowed = [True]
    async def download(url):
        assert url == "https://gchat.qpic.cn/test"
        if case == "revoked":
            allowed[0] = False
        return "data:image/png;base64,AAAA"
    fetch = AsyncMock(side_effect=download)
    monkeypatch.setattr(images, "_download", fetch)
    monkeypatch.setattr(images, "monotonic", lambda: 182 if case == "expired" else 6)
    if case == "different_bot":
        event.get_self_id = lambda: "999"
    if case == "reset":
        recent.clear()
    req = SimpleNamespace(image_urls=["current"] if case == "current_image" else [],
                          extra_user_content_parts=[])
    outcome = await images.attach(event, req, recent, allowed=lambda: allowed[0])
    assert (outcome == "attached") == (case == "normal")
    assert len(req.extra_user_content_parts) == (2 if case == "normal" else 0)
    assert all(p._no_save for p in req.extra_user_content_parts)
    assert fetch.await_count == int(case in ("normal", "revoked"))
    assert not event.get_extra(images.FOLLOWUP)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin_group", [321, 456])
async def test_quoted_author_mention_does_not_authorize_image_reuse(origin_group):
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter, Event,
    )
    from astrbot_plugin_group_chat_plus.utils import recent_group_image as images

    event = sample()
    current = dict(
        message_type="group", group_id=321, self_id=789, user_id=555, time=1,
        message_id=909, sender={"user_id": 555}, post_type="message", sub_type="normal",
        message=[
            {"type": "reply", "data": {"id": "-123"}},
            {"type": "at", "data": {"qq": "111"}},
            {"type": "text", "data": {"text": " 机器人看看这是谁？"}},
        ],
    )

    async def call_action(*, action, **kw):
        if action == "get_msg":
            assert kw["message_id"] == -123
            return dict(
                current, message_id=-123, group_id=origin_group,
                sender={"user_id": 111}, user_id=111,
                message=[{"type": "image", "data": {"file": "test.jpg", "url": "https://gchat.qpic.cn/test"}}],
            )
        assert action == "get_group_member_info"
        return {"card": "fixture"}

    adapter = object.__new__(AiocqhttpAdapter)
    adapter.bot = SimpleNamespace(call_action=call_action)
    event.message_obj = await adapter._convert_handle_message_event(Event.from_payload(current))
    event.get_messages = lambda: event.message_obj.message
    event.get_platform_id = lambda: "adapter"
    event.unified_msg_origin = "adapter:GroupMessage:321"
    event.set_extra = {}.__setitem__
    owner = object.__new__(ChatPlus)
    owner.enable_ignore_at_others = True
    owner.ignore_at_others_mode = "allow_with_bot"
    owner.debug_mode = False
    owner.trigger_keywords = ["机器人"]
    assert owner._should_ignore_at_others(event)
    recent = {}
    images.observe(event, recent, received_at=1, permitted=True)
    assert not recent
