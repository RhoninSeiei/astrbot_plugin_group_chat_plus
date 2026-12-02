import asyncio
from contextvars import Context
from inspect import Parameter, signature
from typing import Any


EMPTY_PERSONA = {
    "name": "[%None]",
    "prompt": "",
    "begin_dialogs": [],
    "_begin_dialogs_processed": [],
    "tools": None,
    "skills": None,
    "custom_error_message": None,
}


def _event_umo(event: Any | None) -> str | None:
    if event is None:
        return None
    umo = getattr(event, "unified_msg_origin", None)
    return str(umo) if umo else None


def _event_platform_name(event: Any | None) -> str:
    if event is None:
        return ""
    getter = getattr(event, "get_platform_name", None)
    if callable(getter):
        try:
            return str(getter() or "")
        except Exception:
            return ""
    return ""


def _provider_settings_for(context: Any, umo: str | None) -> dict:
    getter = getattr(context, "get_config", None)
    if not callable(getter):
        return {}
    try:
        config = getter(umo)
    except TypeError:
        config = getter()
    except Exception:
        return {}
    if not config:
        return {}
    try:
        provider_settings = config.get("provider_settings", {})
    except Exception:
        return {}
    return provider_settings if isinstance(provider_settings, dict) else {}


async def resolve_session_persona(
    context: Any,
    *,
    event: Any | None = None,
    umo: str | None = None,
    platform_name: str | None = None,
    conversation_persona_id: str | None = None,
) -> dict:
    actual_umo = umo or _event_umo(event)
    actual_platform_name = (
        platform_name if platform_name is not None else _event_platform_name(event)
    )
    persona_manager = getattr(context, "persona_manager", None)
    if persona_manager is None:
        return dict(EMPTY_PERSONA)

    resolver = getattr(persona_manager, "resolve_selected_persona", None)
    if callable(resolver) and actual_umo:
        try:
            _persona_id, persona = await resolve_session_selection(
                context, umo=actual_umo,
                conversation_persona_id=conversation_persona_id,
                platform_name=actual_platform_name or "",
            )
            if persona:
                return persona
            if _persona_id == "[%None]":
                return dict(EMPTY_PERSONA)
        except Exception:
            pass

    default_getter = getattr(persona_manager, "get_default_persona_v3", None)
    if callable(default_getter):
        try:
            return await default_getter(actual_umo)
        except Exception:
            return dict(EMPTY_PERSONA)

    return dict(EMPTY_PERSONA)


async def resolve_session_selection(
    context, *, umo, platform_name, conversation_id=None, conversation_persona_id=None,
):
    """Resolve the same persona as the host without reading its conversation body."""
    resolver = context.persona_manager.resolve_selected_persona
    parameters = signature(resolver).parameters
    legacy = ("conversation_persona_id" in parameters
              or any(p.kind is Parameter.VAR_KEYWORD for p in parameters.values()))
    if not legacy:
        kwargs = {"umo": umo, "platform_name": platform_name}
        persona_id, persona, _ = await resolver(**kwargs)
        current_id, current, _ = await asyncio.create_task(resolver(**kwargs), context=Context())
        if current_id != persona_id or (current or {}).get("tools") != (persona or {}).get("tools"):
            raise ValueError("Session persona changed while handling the request")
        return persona_id, persona

    if conversation_id:
        conversation_persona_id = await selected_persona_hint(
            context.conversation_manager, umo, conversation_id,
        )
    persona_id, persona, _, _ = await resolver(
        umo=umo, platform_name=platform_name, conversation_persona_id=conversation_persona_id,
        provider_settings=_provider_settings_for(context, umo),
    )
    return persona_id, persona


def get_session_provider(
    context: Any,
    *,
    event: Any | None = None,
    umo: str | None = None,
):
    actual_umo = umo or _event_umo(event)
    getter = getattr(context, "get_using_provider", None)
    if not callable(getter):
        return None

    if actual_umo:
        try:
            return getter(umo=actual_umo)
        except TypeError:
            try:
                return getter(actual_umo)
            except TypeError:
                pass

    return getter()


async def selected_persona_hint(manager, room, cid):
    """Read just the selected persona for this exact room and conversation."""
    if not callable(getattr(getattr(manager, "db", None), "get_db", None)):
        conversation = await manager.get_conversation(room, cid)
        return getattr(conversation, "persona_id", None)

    from astrbot.core.db.po import ConversationV2
    from sqlalchemy import select

    async with manager.db.get_db() as session:
        result = await session.execute(select(ConversationV2.persona_id).where(
            ConversationV2.conversation_id == cid, ConversationV2.user_id == room,
        ))
        return result.one()[0]
