"""Canonical identities and the registered offline slide renderer."""

from __future__ import annotations

from hashlib import sha256
from typing import Any, Literal, Mapping, TypedDict

import rfc8785
from pydantic import BaseModel, ConfigDict, Field, field_validator

BINDING = "slides/title"
TARGET = BINDING + "#title.instruction"
TITLE_SHORT = "Write a short title."
TITLE_LONG = "Write a descriptive title."
TITLE_QUESTION = "Write a question."
OUTLINE = "Extract the topic."
Bundle = dict[str, dict[str, Any]]


class OutlineRecipe(BaseModel):
    """Configuration for the registered outline binding."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    instruction: Literal["Extract the topic."]


class TitleRecipe(BaseModel):
    """Configuration for the registered title binding."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    instruction: Literal["Write a descriptive title.", "Write a short title.", "Write a question."]
    include_audience: bool


class SlidesBundle(BaseModel):
    """Bundle subset supported by the registered offline application."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    outline: OutlineRecipe
    title: TitleRecipe


class Sources(BaseModel):
    """Inputs bound to the title provider request."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    topic: str = Field(min_length=1, max_length=256)
    audience: str = Field(min_length=1, max_length=128)

    @field_validator("topic", "audience")
    @classmethod
    def validate_text(cls, value: str) -> str:
        """Reject blank input while retaining the original user text."""
        if not value.strip():
            raise ValueError("nonblank source required")
        return value


class Message(TypedDict):
    """One ordered provider message."""

    role: Literal["system", "user"]
    content: str


class Request(TypedDict):
    """Provider payload emitted by the offline slide renderer."""

    model: Literal["offline"]
    messages: list[Message]


def digest(value: object) -> str:
    """Hash an RFC 8785 JSON value with SHA-256."""
    return sha256(rfc8785.dumps(value)).hexdigest()


def render(step: str, recipe: Mapping[str, Any], sources: Mapping[str, Any]) -> Request:
    """Render typed slide sources as ordered system and user messages."""
    messages: list[Message] = [{"role": "system", "content": recipe["instruction"]}]
    if step == "outline":
        text = sources["brief"]
        if not isinstance(text, str) or not text.strip() or len(text) > 512:
            raise ValueError("nonblank brief of at most 512 characters required")
    elif step == "title":
        bound = Sources.model_validate(dict(sources))
        if recipe["include_audience"]:
            messages.append({"role": "user", "content": f"Audience: {bound.audience}"})
        text = bound.topic
    else:
        raise ValueError("unknown registered slide step")
    messages.append({"role": "user", "content": text})
    return {"model": "offline", "messages": messages}


def scripted(step: str, request: Request) -> str:
    """Return the registered deterministic model fixture for the request."""
    messages = request["messages"]
    text = messages[-1]["content"]
    instruction = messages[0]["content"]
    if step == "outline" and instruction == OUTLINE:
        return text.split(":", 1)[0]
    if step != "title":
        raise ValueError("unsupported offline model step")
    suffix = " for " + messages[1]["content"].removeprefix("Audience: ") if len(messages) == 3 else ""
    if instruction == TITLE_SHORT:
        return text + suffix
    if instruction == TITLE_LONG:
        return "A practical introduction to " + text.lower() + suffix
    if instruction == TITLE_QUESTION:
        return "How do you use " + text.lower() + suffix + "?"
    raise ValueError("unsupported offline model instruction")
