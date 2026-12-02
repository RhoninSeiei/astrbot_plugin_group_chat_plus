import ast
import asyncio
import copy
from pathlib import Path
from types import SimpleNamespace
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]


class RecordingLogger:
    level = 10

    def __init__(self):
        self.records = []

    def info(self, message, *args, **kwargs):
        self.records.append(("info", message, args, kwargs))

    def warning(self, message, *args, **kwargs):
        self.records.append(("warning", message, args, kwargs))

    def error(self, message, *args, **kwargs):
        self.records.append(("error", message, args, kwargs))


def _load_generate_reply(logger, *, native_catalog=False):
    tree = ast.parse(
        (REPO_ROOT / "utils" / "reply_handler.py").read_text(encoding="utf-8")
    )
    reply_handler = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "ReplyHandler"
    )
    method = next(
        copy.deepcopy(node)
        for node in reply_handler.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "generate_reply"
    )
    method.decorator_list = []
    module = ast.Module(body=[method], type_ignores=[])
    ast.fix_missing_locations(module)

    class FakeReplyHandler:
        SYSTEM_REPLY_PROMPT = "system prompt"
        SYSTEM_REPLY_PROMPT_ENDING = "system ending"

    async def resolve_session_persona(_context, event):
        return {"prompt": "persona", "_begin_dialogs_processed": []}

    namespace = {
        "AstrMessageEvent": object,
        "Context": object,
        "ProviderRequest": object,
        "ReplyHandler": FakeReplyHandler,
        "build_reply_mode_instruction": lambda mode: f"mode-guidance:{mode}",
        "ToolPolicy": SimpleNamespace(clone_tool_container=lambda value: value),
        "STATIC_INSTRUCTIONS": "static_instructions",
        "enabled_for": lambda event, config, key: bool(config and event.unified_msg_origin in config.get(key, [])),
        "resolve_session_persona": resolve_session_persona,
        "core_owns_tool_catalog": lambda: native_catalog,
        "request_policy_options": lambda _request: {} if native_catalog else {
            "oauth_web_search": "disabled",
            "retry_rate_limits": False,
            "fallback_on_rate_limit": False,
        },
        "_expand_event_plugins_name_for_tool_access": lambda *_args: None,
        "format_ai_error": lambda exc, _stage: type(exc).__name__,
        "PLUGIN_MAIN_MODEL_FINAL_GATE_DECLINED": "gate_declined",
        "PLUGIN_REQUEST_MARKER": "request_marker",
        "PLUGIN_CUSTOM_CONTEXTS": "contexts",
        "PLUGIN_CUSTOM_SYSTEM_PROMPT": "system_prompt",
        "PLUGIN_CUSTOM_PROMPT": "prompt",
        "PLUGIN_IMAGE_URLS": "image_urls",
        "PLUGIN_FUNC_TOOL": "func_tool",
        "PLUGIN_FALLBACK_PAYLOAD": "fallback_payload",
        "PLUGIN_CURRENT_MESSAGE": "current_message",
        "PLUGIN_DIRECT_REPLY_MODE": "direct_reply",
        "DEBUG_MODE": True,
        "logger": logger,
    }
    exec(compile(module, "reply_handler.py", "exec"), namespace)
    FakeReplyHandler.generate_reply = staticmethod(namespace["generate_reply"])
    return FakeReplyHandler


class FakeEvent:
    def __init__(self):
        self.extras = {}
        self.session_id = "session-1"
        self.request = None

    def set_extra(self, key, value):
        self.extras[key] = value

    def get_sender_id(self):
        return "sender-1"

    def get_sender_name(self):
        return "sender"

    def get_message_str(self):
        return "引用正文"

    def request_llm(self, **kwargs):
        self.request = kwargs
        return kwargs

    def plain_result(self, value):
        return value


class FormalRequestLogPrivacyTest(unittest.TestCase):
    def test_native_catalog_is_left_to_the_agent_runtime(self):
        handler = _load_generate_reply(RecordingLogger(), native_catalog=True)
        event = FakeEvent()

        def forbidden_registry():
            self.fail("The 4.30 request must not seed a catalog from the global registry")

        context = SimpleNamespace(get_llm_tool_manager=forbidden_registry)
        request = asyncio.run(handler.generate_reply(event, context, "problem", "", reply_mode="brief"))
        self.assertIsNone(request["tool_set"])
        self.assertIsNone(event.extras["func_tool"])
        self.assertNotIn("fallback_on_rate_limit", request)

    def test_preselected_modes_keep_persona_tools_and_skip_second_judgment(self):
        for mode in ("brief", "full"):
            with self.subTest(mode=mode):
                handler = _load_generate_reply(RecordingLogger())
                async def unexpected_gate(**kwargs):
                    self.fail("A selected reply must not be judged again")
                handler._run_final_decision_gate = unexpected_gate
                event = FakeEvent()
                tool = SimpleNamespace(name="grok_usage_status")
                tools = SimpleNamespace(tools=[tool])
                context = SimpleNamespace(get_llm_tool_manager=lambda: tools)
                result = asyncio.run(handler.generate_reply(
                    event, context, "当前消息及追加消息", "自定义回复要求", image_urls=["reference.png"],
                    reply_mode=mode, enable_final_decision_gate=True,
                ))
                self.assertIsInstance(result, dict)
                self.assertIn("当前消息及追加消息", event.extras["prompt"])
                self.assertIn("自定义回复要求", event.extras["prompt"])
                self.assertIn(f"mode-guidance:{mode}", event.extras["prompt"])
                self.assertEqual(result["prompt"], event.get_message_str())
                self.assertEqual(result["system_prompt"], "persona")
                self.assertEqual(result["image_urls"], ["reference.png"])
                self.assertIn(tool, result["tool_set"].tools)

    def test_formal_request_passes_images_without_logging_addresses(self):
        logger = RecordingLogger()
        reply_handler = _load_generate_reply(logger)
        secret_url = "https://private.example/image.png?token=SECRET-TOKEN"
        secret_base64 = "data:image/png;base64,SECRETBASE64"
        event = FakeEvent()
        context = SimpleNamespace(get_llm_tool_manager=lambda: SimpleNamespace(tools=[]))

        result = asyncio.run(
            reply_handler.generate_reply(
                event,
                context,
                "引用正文",
                "",
                image_urls=[secret_url, secret_base64],
                include_sender_info=False,
            )
        )

        self.assertEqual(result["image_urls"], [secret_url, secret_base64])
        self.assertEqual(result["oauth_web_search"], "disabled")
        self.assertIs(result["retry_rate_limits"], False)
        self.assertIs(result["fallback_on_rate_limit"], False)
        self.assertNotIn("tool_choice", result)
        self.assertEqual(event.extras["image_urls"], [secret_url, secret_base64])
        rendered = repr(logger.records)
        self.assertNotIn("private.example", rendered)
        self.assertNotIn("SECRET-TOKEN", rendered)
        self.assertNotIn("SECRETBASE64", rendered)


if __name__ == "__main__":
    unittest.main()
