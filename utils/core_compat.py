"""Request-time adapters for the AstrBot 4.29 and 4.30 plugin boundaries."""

from importlib.util import find_spec
from inspect import Parameter, signature


OWN_SHORTLIST = "_gcp_native_runtime_shortlist"


def core_owns_tool_catalog():
    return find_spec("astrbot.core.agent_service") is not None


def request_policy_options(request_llm):
    """Keep local provider policy flags on hosts whose event API supports them."""
    flags = {
        "oauth_web_search": "disabled",
        "retry_rate_limits": False,
        "fallback_on_rate_limit": False,
    }
    parameters = signature(request_llm).parameters
    if any(parameter.kind is Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return flags
    return {name: value for name, value in flags.items() if name in parameters}
