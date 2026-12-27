"""The shape of a chat request. Only checks what the gateway itself relies on; providers check the rest."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


INT = 2**31 - 1  # the largest number an int column in Postgres holds


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")  # unknown fields are fine, clients send many


class Function(Loose):
    name: str
    arguments: str = ""


class ToolCall(Loose):
    function: Function


class Message(Loose):
    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | list[dict] | None = None
    tool_calls: list[ToolCall] | None = None


class JsonSchema(Loose):
    schema_: dict = Field(alias="schema")


class ResponseFormat(Loose):
    type: Literal["text", "json_object", "json_schema"]
    json_schema: JsonSchema | None = None


class PromptRef(Loose):
    name: str
    version: int | None = Field(None, ge=1, le=INT)
    variables: dict = {}


class StreamOptions(Loose):
    include_usage: bool | None = None


class ChatRequest(Loose):
    model: str = "auto"
    messages: list[Message] = Field(min_length=1)
    stream: bool | None = None
    stream_options: StreamOptions | None = None
    tools: list[dict] | None = None
    response_format: ResponseFormat | None = None
    max_tokens: int | None = Field(None, ge=1, le=INT)
    max_completion_tokens: int | None = Field(None, ge=1, le=INT)
    n: Literal[1] | None = None
    prompt: PromptRef | None = None  # our extension: a prompt from the registry
