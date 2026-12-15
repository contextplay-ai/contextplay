"""Hermetic fixture inference and explicit operator-enabled Ollama chat."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from time import time
from typing import Any

import httpx
import rfc8785

from ..dispatch import DispatchPermit, _unique_object
from ..local import Profile
from .assembly import Request, template
from .metering import ArmMetering, Metering, Scope
from .spec import Call, JsonObject, Model, RuntimeError

MAX_PROVIDER_BYTES = 262144


@dataclass(frozen=True)
class Reply:
    """One logical inference response; proposed tools stay data."""

    output: Any
    tools: list[JsonObject]
    observed_model: str
    usage: JsonObject
    reads: list[JsonObject]


async def infer(
    call: Call, model: Model, request: Request, allow_ollama: bool, timeout: float,
    *, guarded: tuple[Metering, ArmMetering, Scope, str, int, Callable[[], None]] | None = None,
) -> Reply:
    """Send one request through a registered offline or local provider."""
    if model.provider == "offline":
        reads: list[JsonObject] = []
        output = template(call.offline_output, request.sources, reads)
        tools = []
        if call.tool_choice == "auto":
            for tool in call.offline_tools:
                condition = tool.when
                if condition is not None:
                    expression = "{{ " + condition.source + " }}"
                    if template(expression, request.sources, reads) not in condition.one_of:
                        continue
                tools.append(template(tool.model_dump(exclude={"when"}), request.sources, reads))

        return Reply(output, tools, model.name, {"source": "estimate"}, reads)
    if not allow_ollama:
        raise RuntimeError("PROVIDER_DISABLED", "Ollama requires explicit operator authorization")
    endpoint = guarded[0].endpoint if guarded is not None else os.environ.get(
        "CONTEXTPLAY_OLLAMA_ENDPOINT", "http://127.0.0.1:11434/api/chat",
    )
    try:
        Profile.local_endpoint(endpoint)
    except ValueError:
        raise RuntimeError("PROVIDER_URL", "Ollama endpoint must be a numeric loopback chat URL") from None
    if any(not isinstance(message["content"], str) for message in request.transport["messages"]):
        raise RuntimeError("PROVIDER_UNSUPPORTED", "Ollama transport requires text messages")

    if guarded is not None:
        metering, arm, scope, agent, visit, revalidate = guarded

        async def send(remaining: float, permit: DispatchPermit) -> tuple[Reply, int, int]:
            reply = await _ollama(request, endpoint, remaining, permit, metering.policy.parent_pid)
            return reply, reply.usage["input"], reply.usage["output"]

        return await metering.send(arm, scope, agent, call.id, visit, request.transport, timeout, revalidate, send)

    return await _ollama(request, endpoint, timeout)


async def _ollama(
    request: Request, endpoint: str, timeout: float,
    permit: DispatchPermit | None = None, parent_pid: int | None = None,
) -> Reply:
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            body_arguments = {"json": request.transport} if permit is None else {
                "content": rfc8785.dumps(request.transport),
                "headers": {"Content-Type": "application/json", "X-ContextPlay-Intent": permit.intent},
            }
            if permit is not None and time() >= permit.expires_at:
                raise TimeoutError
            if parent_pid is not None and os.getppid() != parent_pid:
                raise RuntimeError("POLICY_DENIED", "registered dispatch parent is no longer active")
            async with client.stream("POST", endpoint, **body_arguments) as response:
                response.raise_for_status()
                payload = bytearray()
                async for chunk in response.aiter_bytes():
                    payload.extend(chunk)
                    if len(payload) > MAX_PROVIDER_BYTES:
                        raise RuntimeError("PROVIDER_LIMIT", "Ollama response exceeds worker limit")
        body = json.loads(payload, object_pairs_hook=_unique_object if permit else None)
        if body["done"] is not True or body.get("done_reason") == "length":
            raise RuntimeError("PROVIDER_INCOMPLETE", "Ollama response did not finish")
        message = body["message"]
        content = message["content"]
        raw_calls = message.get("tool_calls", [])
        tools = [{"name": item["function"]["name"], "arguments": item["function"]["arguments"]}
                 for item in raw_calls]
        if not isinstance(body["model"], str) or not isinstance(content, str):
            raise ValueError("invalid Ollama response")
        output = json.loads(content, object_pairs_hook=_unique_object if permit else None) if (
            "format" in request.transport and (content or not tools)
        ) else content
        usage = {
            "source": "provider", "input": body["prompt_eval_count"], "output": body["eval_count"],
        }
        if any(type(usage[key]) is not int or usage[key] < 0 for key in ("input", "output")):
            raise ValueError("invalid provider usage")
        if permit is not None:
            if body["model"] != request.transport["model"]:
                raise ValueError("Ollama reported a different model")
            rfc8785.dumps({"output": output, "tools": tools, "reply": body})
        return Reply(output, tools, body["model"], usage, [])
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as error:
        if isinstance(error, RuntimeError):
            raise
        raise RuntimeError("PROVIDER_ERROR", "Ollama request or response failed validation") from None
