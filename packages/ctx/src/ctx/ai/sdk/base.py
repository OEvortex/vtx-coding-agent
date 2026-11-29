"""Base SDK class for LLM providers."""

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any


@dataclass
class Message:
    role: str
    content: str
    metadata: dict[str, Any] | None = None
    image_parts: list[str] | None = None


@dataclass
class GenerationConfig:
    model: str
    temperature: float = 0.7
    max_tokens: int | None = None
    top_p: float | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    stop_sequences: list[str] | None = None
    tool_choice: str | dict | bool | None = None
    # User-selected thinking level: "none" | "minimal" | "low" | "medium" | "high" | "xhigh".
    # None means "provider default" (the model decides). The SDK layer is responsible
    # for translating this into the right wire parameter per provider family.
    thinking_level: str | None = None
    # Per-model effort map (models.dev reasoning_options -> canonical levels).
    # When set, it authorizes and translates reasoning_effort on any
    # OpenAI-compatible provider; mapped-to-None levels are omitted.
    thinking_level_map: dict[str, str | None] | None = None


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class GenerationResponse:
    content: str
    model: str
    finish_reason: str | None = None
    tool_calls: list[ToolCall] | None = None
    usage: dict[str, int] | None = None
    reasoning_content: str = ""


#: Metadata keys that are legal on the Chat Completions wire, per role.
#:
#: ``Message.metadata`` is an internal carrier: it also holds replay payloads
#: (``reasoning_items``, ``thinking_blocks``) and flags (``is_error``) that have
#: no meaning in a chat message. Splatting all of it into the JSON body made
#: strict providers reject the whole request with "unrecognized field", so the
#: wire copy is filtered through this allow-list.
_WIRE_METADATA: dict[str, frozenset[str]] = {
    "assistant": frozenset({"tool_calls", "reasoning_content", "name", "refusal"}),
    "tool": frozenset({"tool_call_id", "name"}),
    "function": frozenset({"name"}),
    "system": frozenset({"name"}),
    "user": frozenset({"name"}),
}


def _wire_metadata(role: str, metadata: dict[str, Any] | None) -> dict[str, Any]:
    if not metadata:
        return {}
    allowed = _WIRE_METADATA.get((role or "").lower(), frozenset({"name"}))
    return {k: v for k, v in metadata.items() if k in allowed and v is not None}


class BaseLLMSDK(ABC):
    def __init__(self, api_key: str, base_url: str | None = None):
        self.api_key = api_key
        self.base_url = base_url

    @property
    @abstractmethod
    def client(self): ...

    @abstractmethod
    async def generate(
        self, messages: list[Message], config: GenerationConfig, stream: bool = False
    ) -> GenerationResponse | AsyncGenerator: ...

    @abstractmethod
    async def generate_with_tools(
        self,
        messages: list[Message],
        tools: list[dict],
        config: GenerationConfig,
        stream: bool = False,
    ) -> GenerationResponse | AsyncGenerator: ...

    @abstractmethod
    def get_available_models(self) -> list[str]: ...

    def convert_messages_to_dict(self, messages: list[Message]) -> list[dict]:
        result: list[dict] = []
        for msg in messages:
            extra = _wire_metadata(msg.role, msg.metadata)
            if msg.image_parts:
                parts: list[dict[str, Any]] = []
                if msg.content:
                    parts.append({"type": "text", "text": msg.content})
                for image_url in msg.image_parts:
                    parts.append({"type": "image_url", "image_url": {"url": image_url}})
                result.append({"role": msg.role, "content": parts, **extra})
            else:
                result.append({"role": msg.role, "content": msg.content, **extra})
        return result
