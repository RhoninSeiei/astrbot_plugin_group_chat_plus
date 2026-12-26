"""Replay the real OneBot conversion and Core's image localization without a CDN."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from astrbot.core.message.components import Image, MediaResolver
from astrbot.core.pipeline.preprocess_stage.stage import PreProcessStage
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import AiocqhttpAdapter, Event

SOURCE = "https://multimedia.nt.qq.com.cn/download?fixture=onebot"


async def normalized(path, *, sender=451, bot=452, group=453, mid=454, source=SOURCE, sticker=True):
    raw = Event.from_payload(dict(
        time=1, post_type="message", sub_type="normal", message_type="group", group_id=group,
        user_id=sender, self_id=bot, sender={"user_id": sender}, message_id=mid,
        message=[{"type":"image", "data":{"file":"sample.png", "url":source, "sub_type":int(sticker)}}],
    ))
    adapter = object.__new__(AiocqhttpAdapter)
    adapter.bot = None
    abm = await adapter._convert_handle_message_event(raw)
    event = AiocqhttpMessageEvent("", abm, PlatformMetadata("aiocqhttp", "fixture", "qq2"), str(group), None)
    image, = event.get_messages()
    assert isinstance(image, Image) and image.url == source
    pre = PreProcessStage()
    await pre.initialize(SimpleNamespace(astrbot_config={}, plugin_manager=SimpleNamespace(
        context=SimpleNamespace(get_config=lambda **_: {})
    )))
    with patch.object(MediaResolver, "to_path", AsyncMock(return_value=str(path))) as materialize:
        await pre.process(event)
        materialize.assert_awaited_once()
    assert image.url == image.file == image.path == str(path)
    assert event.message_obj.raw_message["message"][0]["data"]["url"] == source
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("sticker", [True, False])
async def test_onebot_after_preprocessing(tmp_path, sticker):
    from PIL import Image as Pixels
    from utils import recent_group_image

    path = tmp_path / "onebot.png"
    Pixels.new("RGB", (24, 24), (27, 175, 100)).save(path)
    event = await normalized(path, sticker=sticker)
    recent = {}
    recent_group_image.observe(event, recent, received_at=1, permitted=True)
    group, = recent.values()
    assert group.latest.url == SOURCE
    assert str(path) not in repr(group) and SOURCE not in repr(group)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "sender", "bot", "origin", "room", "sender_header", "wrong_type", "mixed", "missing",
    "reply", "forward", "merged", "extra_image", "missing_image", "all", "untrusted",
    "path", "http", "nonce", "bad_segment", "disallowed", "rejected", "wrong_chain",
])
async def test_reject_conflicting_source(tmp_path, case):
    from PIL import Image as Pixels
    from utils import recent_group_image

    path = tmp_path / "onebot.png"
    Pixels.new("RGB", (12, 12)).save(path)
    event = await normalized(path)
    body = event.message_obj
    raw = body.raw_message
    chain = raw["message"]
    if case == "sender":
        raw["user_id"] = 99
    elif case == "bot":
        raw["self_id"] = 99
    elif case == "origin":
        raw["message_id"] = 99
    elif case == "room":
        raw["group_id"] = 99
    elif case == "sender_header":
        raw["sender"]["user_id"] = 99
    elif case == "wrong_type":
        raw["message_type"] = "private"
    elif case == "mixed":
        chain.append({"type": "video", "data": {}})
    elif case == "missing":
        body.raw_message = {}
    elif case in ("reply", "forward", "merged"):
        chain.insert(0, {"type": case, "data": {"id": 3}})
    elif case == "extra_image":
        chain.append(chain[0])
    elif case == "missing_image":
        chain.clear()
    elif case == "all":
        chain.append({"type": "at", "data": {"qq": "all"}})
    elif case == "untrusted":
        chain[0]["data"]["url"] = "https://gchat.qpic.cn.other.example/object"
    elif case == "path":
        chain[0]["data"]["url"] = str(path)
    elif case == "http":
        chain[0]["data"]["url"] = SOURCE.replace("https:", "http:")
    elif case == "nonce":
        body.message[0].path = "/different.png"
    elif case == "bad_segment":
        chain[0] = None
    elif case == "wrong_chain":
        body.message.append(Image(file="other.jpg"))
    elif case == "rejected":
        body.quote_origin_rejected = True
    recent = {}
    recent_group_image.observe(event, recent, received_at=1, permitted=case != "disallowed")
    group, = recent.values()
    assert group.latest.url is None
