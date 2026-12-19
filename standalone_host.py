"""The small set of host operations used by the memory plugin."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from types import SimpleNamespace

logger = logging.getLogger("cyrene_memory")
NAMESPACE = "cyrene-local"


@dataclass(eq=False)
class AstrMessageEvent:
    message_str: str
    sender_id: str
    session_id: str
    message_obj: SimpleNamespace = field(
        default_factory=lambda: SimpleNamespace(timestamp=time.time())
    )
    direct_reply: str | None = None
    namespace: str = NAMESPACE

    @property
    def unified_msg_origin(self):
        return f"{self.namespace}:FriendMessage:{self.session_id}"

    def get_sender_id(self):
        return self.sender_id

    def get_sender_name(self):
        return ""

    def get_platform_id(self):
        return self.namespace

    def get_platform_name(self):
        return self.namespace

    def get_session_id(self):
        return self.session_id

    def get_message_type(self):
        return "FriendMessage"

    def plain_result(self, text):
        return text


@dataclass
class ProviderRequest:
    prompt: str


@dataclass
class LLMResponse:
    completion_text: str


class Context:
    """Provided by the local application."""


class Star:
    def __init__(self, context):
        self.context = context

    async def terminate(self):
        pass


def register(*args):
    return lambda cls: cls


class _Filter:
    @staticmethod
    def command(name):
        def decorate(handler):
            handler.local_command = name
            return handler

        return decorate

    @staticmethod
    def llm_tool(*, name):
        def decorate(handler):
            handler.local_tool = name
            return handler

        return decorate

    @staticmethod
    def on_llm_request():
        return lambda handler: handler

    on_llm_response = on_llm_request
    on_llm_tool_respond = on_llm_request

    @staticmethod
    def on_decorating_result():
        return lambda handler: handler

    @staticmethod
    def after_message_sent():
        return lambda handler: handler


filter = _Filter()
