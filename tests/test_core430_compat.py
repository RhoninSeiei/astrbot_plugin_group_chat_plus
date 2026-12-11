"""Release-preflight checks against AstrBot's migration and tool contracts."""

from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock

import astrbot
import pytest
from astrbot.core.platform.astr_message_event import AstrMessageEvent

from astrbot_plugin_group_chat_plus.main import ChatPlus
from astrbot_plugin_group_chat_plus.utils.context_manager import ContextManager
from astrbot_plugin_group_chat_plus.utils.core_compat import (
    core_owns_tool_catalog,
    request_policy_options,
)
from astrbot_plugin_group_chat_plus.utils.request_lifecycle import RequestLifecycle
from astrbot_plugin_group_chat_plus.utils.session_preferences import resolve_session_selection


ROOM = "fixture:GroupMessage:one"
OTHER = "fixture:GroupMessage:two"
PLUGIN = "astrbot_plugin_group_chat_plus"
NATIVE_CATALOG = core_owns_tool_catalog()
CREATE_REQUEST = AstrMessageEvent.request_llm
modern = pytest.mark.skipif(not astrbot.__version__.startswith("4.30"), reason="4.30 contract")


@pytest.mark.asyncio
async def test_private_turn_skips_unleased_request_processing():
    plugin = object.__new__(ChatPlus)
    plugin._on_llm_request_impl = AsyncMock()
    event = SimpleNamespace(is_private_chat=lambda: True, get_extra={}.get)
    request = object()
    # Older hosts do not expose a turn protection flag.
    await plugin.on_llm_request(event, request)
    plugin._on_llm_request_impl.assert_awaited_once_with(event, request)
    plugin._on_llm_request_impl.reset_mock()
    event.private_turn = True
    await plugin.on_llm_request(event, request)
    plugin._on_llm_request_impl.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("private, protected", [(True, True), (True, False), (False, False)])
async def test_callback_forwarding_respects_private_turn(private, protected):
    extras = {}
    event = SimpleNamespace(
        unified_msg_origin="fixture:FriendMessage:one" if private else ROOM,
        private_turn=protected, is_private_chat=lambda: private,
        get_extra=extras.get, set_extra=extras.__setitem__,
    )
    hooks = {
        "on_llm_request": (object(),),
        "on_llm_response": (object(),),
        "on_decorating_result": (),
        "after_message_sent": (),
    }
    owner = SimpleNamespace(**{name: AsyncMock() for name in hooks})
    lifecycle = RequestLifecycle(owner, object())
    lease = lifecycle.acquire(event)
    replacement = object.__new__(ChatPlus)
    try:
        for name, args in hooks.items():
            await getattr(replacement, name)(event, *args)
            callback = getattr(owner, name)
            if protected:
                callback.assert_not_awaited()
            else:
                callback.assert_awaited_once_with(event, *args)
    finally:
        assert lifecycle.release(event, lease)


def test_event_request_options_match_the_real_core_contract():
    options = request_policy_options(CREATE_REQUEST)
    req = CREATE_REQUEST(SimpleNamespace(), prompt="fixture", **options)
    assert req.prompt == "fixture"
    if NATIVE_CATALOG:
        assert req.func_tool is None
        assert options == {}
    else:
        assert options == {
            "oauth_web_search": "disabled",
            "retry_rate_limits": False,
            "fallback_on_rate_limit": False,
        }


@modern
@pytest.mark.asyncio
async def test_current_persona_can_revoke_an_already_selected_tool():
    snapshot = ContextVar("fixture_persona", default=None)
    current = {"tools": ["existing_read_tool"]}

    class Persona:
        async def resolve_selected_persona(self, *, umo, platform_name):
            assert (umo, platform_name) == (ROOM, "fixture")
            return "same-persona", snapshot.get() or current, False

    context = SimpleNamespace(persona_manager=Persona())
    token = snapshot.set({"tools": ["existing_read_tool"]})
    try:
        _, selected = await resolve_session_selection(context, umo=ROOM, platform_name="fixture")
        assert selected["tools"] == ["existing_read_tool"]
        current["tools"] = []
        with pytest.raises(ValueError, match="persona changed"):
            await resolve_session_selection(context, umo=ROOM, platform_name="fixture")
    finally:
        snapshot.reset(token)


@modern
@pytest.mark.asyncio
async def test_append_uses_conversation_revision_and_room(tmp_path):
    from astrbot.core.db.sqlite import SQLiteDatabase

    db = SQLiteDatabase(str(tmp_path / "fixture.db"))
    try:
        await db.initialize()
        store = db.conversation_store
        original = {"role": "user", "content": "existing user message"}
        conf = await store.create(umo=ROOM, platform_id="fixture", content=[original])
        cid = conf.conversation_id

        class Conversation:
            async def get_curr_conversation_id(self, umo):
                assert umo == ROOM
                return cid

        manager = Conversation()
        manager.db = db
        history, snapshot = await ContextManager._official_history_for_append(manager, ROOM, cid)
        assert history == [original]
        with pytest.raises(ValueError, match="unavailable"):
            await ContextManager._official_history_for_append(manager, OTHER, cid)

        sent = {"role": "assistant", "content": "final adapter reply"}
        assert await ContextManager._try_official_save(
            manager, ROOM, cid, [sent], snapshot=snapshot, new_messages=[sent],
        )
        assert (await store.read(cid)).messages == [original, sent]
        assert not await ContextManager._try_official_save(
            manager, ROOM, cid, [sent], snapshot=snapshot, new_messages=[sent],
        )
        assert (await store.read(cid)).messages == [original, sent]
    finally:
        await db.engine.dispose()
