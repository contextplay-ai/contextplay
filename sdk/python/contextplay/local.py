"""Explicit loopback Ollama experiments with synthetic slide data."""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import re
import sys
from functools import partial
from pathlib import Path
from time import monotonic, time
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
import rfc8785
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .dispatch import DispatchConfig, DispatchError, DispatchLedger, DispatchPermit, _unique_object
from .experiment import Edit, Experiment
from .render import Bundle, Sources, digest, render

LOG = logging.getLogger(__name__)
MAX_RESPONSE_BYTES = 65_536
PROVIDER = "ollama-loopback"
Scope = Literal["prompt", "workflow"]
Arm = Literal["baseline", "candidate"]


class Profile(BaseModel):
    """Configuration for an explicitly selected local-only experiment."""

    model_config = ConfigDict(strict=True, extra="forbid")
    endpoint: str
    model: str
    max_calls: int = Field(ge=1, le=4)
    max_output_tokens: int = Field(ge=1, le=256)
    context_tokens: int = Field(ge=1024, le=4096)
    timeout_seconds: float = Field(gt=0, le=120)
    layout_limit: int = Field(ge=1, le=1000)
    brief: str = Field(min_length=1, max_length=512)
    audience: str = Field(min_length=1, max_length=128)
    title_instruction: str = Field(min_length=1, max_length=1024)
    draft_instruction: str = Field(min_length=1, max_length=1024)
    dispatch: DispatchConfig | None = None

    @field_validator("endpoint")
    @classmethod
    def local_endpoint(cls, endpoint: str) -> str:
        """Require a direct numeric loopback HTTP chat URL."""
        url = urlsplit(endpoint)
        if (url.scheme != "http" or url.path != "/api/chat" or url.query or url.fragment
            or url.username is not None or url.password is not None or not url.port
            or url.hostname not in {"127.0.0.1", "::1"} or not ipaddress.ip_address(url.hostname).is_loopback):
            raise ValueError("use a numeric loopback HTTP endpoint ending in /api/chat")
        return endpoint

    @field_validator("model")
    @classmethod
    def local_model(cls, model: str) -> str:
        """Require a local tag without cloud routing or registry qualifiers."""
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*:[a-zA-Z0-9][a-zA-Z0-9._-]*", model) or "cloud" in model.lower():
            raise ValueError("supply a local Ollama model tag such as qwen2.5:0.5b")
        return model


class ProviderTimeout(TimeoutError):
    """The deadline elapsed and the outcome of the last submitted call is unknown."""

    def __init__(self, step: str, attempts: int) -> None:
        """Record bounded diagnostic metadata without retaining provider input."""
        super().__init__("Provider deadline exceeded. Check the last call before retrying.")
        self.step = step
        self.attempts = attempts


class _ProfileLoader(yaml.SafeLoader):
    def get_single_data(self) -> Any:
        """Reject settings that could shadow dispatch opt-in."""
        node = self.get_single_node()
        if node is None:
            return None
        if isinstance(node, yaml.MappingNode):
            self.flatten_mapping(node)
            if sum(isinstance(key, yaml.ScalarNode) and key.value == "dispatch" for key, _ in node.value) > 1:
                raise DispatchError("DISPATCH_CONFIG_INVALID")
        return self.construct_document(node)


def _invalid_constant(_value: str) -> Any:
    raise ValueError("local Ollama reply contains a non-JSON number")


class _Ollama:
    def __init__(self, profile: Profile, scope: Scope, run_id: str, run_digest: str) -> None:
        self.profile = profile
        self.scope = scope
        self.run_id = run_id
        self.run_digest = run_digest
        self.ledger = DispatchLedger(profile.dispatch) if profile.dispatch else None
        self.deadline = monotonic() + profile.timeout_seconds
        self.attempts = 0
        self.visits: dict[tuple[Arm, str], int] = {}

    async def _request(
        self, request: dict[str, Any], remaining: float, permit: DispatchPermit | None,
    ) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=remaining, follow_redirects=False, trust_env=False) as client:
            body_arguments = {"json": request} if permit is None else {
                "content": rfc8785.dumps(request),
                "headers": {"Content-Type": "application/json", "X-ContextPlay-Intent": permit.intent},
            }
            if permit is not None and time() >= permit.expires_at:
                raise DispatchError("STALE_FENCE")
            async with client.stream("POST", self.profile.endpoint, **body_arguments) as response:
                if response.status_code != 200:
                    raise ValueError(f"local Ollama returned HTTP {response.status_code}")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise ValueError("local Ollama response exceeds the byte limit")
        data = json.loads(body, object_pairs_hook=_unique_object, parse_constant=_invalid_constant) if permit else json.loads(body)
        if not isinstance(data, dict):
            raise ValueError("local Ollama returned a malformed reply")
        if permit is not None and data.get("model") != request["model"]:
            raise ValueError("local Ollama did not report the requested model")
        return data

    def _text(self, data: dict[str, Any]) -> str:
        message = data.get("message")
        if data.get("done") is not True or data.get("done_reason") == "length" or not isinstance(message, dict):
            raise ValueError("local Ollama response was incomplete")
        text = message.get("content")
        if message.get("tool_calls") or not isinstance(text, str) or not text.strip():
            raise ValueError("local Ollama must return a nonempty text response")
        return text.strip()

    def infer(self, step: str, request: dict[str, Any], *, arm: Arm) -> str:
        """Submit the bounded request and count every attempted call."""
        if self.attempts >= self.profile.max_calls or monotonic() >= self.deadline:
            raise ValueError("local experiment exceeded its call or time budget")
        permit = None
        if self.ledger is not None:
            identity = (arm, step)
            visit = self.visits.get(identity, 0) + 1
            self.visits[identity] = visit
            permit = self.ledger.reserve(
                run_id=self.run_id, scope=self.scope, arm=arm, step=step, visit=visit,
                run_digest=self.run_digest, request_digest=digest(request), provider=PROVIDER,
                request_bytes=len(rfc8785.dumps(request)),
                model=self.profile.model, endpoint=self.profile.endpoint,
                max_input_tokens=self.profile.context_tokens, max_output_tokens=self.profile.max_output_tokens,
            )

        remaining = self.deadline - monotonic()
        if permit is not None:
            remaining = min(remaining, permit.expires_at - time() - 0.1)

        if remaining <= 0:
            self._hold(permit)
            raise ValueError("local experiment exceeded its call or time budget")

        self.attempts += 1
        try:
            data = asyncio.run(asyncio.wait_for(self._request(request, remaining, permit), timeout=remaining))
        except (TimeoutError, httpx.TimeoutException) as error:
            self._hold(permit)
            raise ProviderTimeout(step, self.attempts) from error
        except (asyncio.CancelledError, KeyboardInterrupt) as error:
            self._hold(permit)
            if permit is not None:
                raise DispatchError("PROVIDER_CANCELLED", uncertain=True) from error
            raise
        except (ValueError, httpx.HTTPError, DispatchError) as error:
            self._hold(permit)
            if permit is not None:
                raise DispatchError("PROVIDER_OUTCOME_UNKNOWN", uncertain=True) from error
            raise

        if self.ledger is not None and permit is not None:
            input_tokens, output_tokens = data.get("prompt_eval_count"), data.get("eval_count")
            if (data.get("done") is not True or type(input_tokens) is not int or type(output_tokens) is not int
                or not 0 <= input_tokens <= 2**53 - 1 or not 0 <= output_tokens <= 2**53 - 1):
                self._hold(permit)
                raise DispatchError("PROVIDER_USAGE_UNKNOWN", uncertain=True)
            try:
                self.ledger.complete(permit, input_tokens=input_tokens, output_tokens=output_tokens)
            except DispatchError as error:
                raise DispatchError(error.code, uncertain=True) from error

        return self._text(data)

    def _hold(self, permit: DispatchPermit | None) -> None:
        if self.ledger is not None and permit is not None:
            try:
                self.ledger.uncertain(permit)
            except DispatchError as error:
                raise DispatchError(error.code, uncertain=True) from error


def run(
    profile: Profile, scope: Scope, *,
    compare: bool = False, instruction: str | None = None, dry_run: bool = False, run_id: str | None = None,
) -> dict[str, Any]:
    """Preview or execute the synthetic example against an installed local model."""
    if scope not in ("prompt", "workflow"):
        raise ValueError("choose prompt or workflow")
    calls = (1 if scope == "prompt" else 2) * (2 if compare else 1)
    if calls > profile.max_calls:
        raise ValueError("requested scope exceeds the local inference budget")
    draft = instruction if instruction is not None else profile.draft_instruction
    if not draft.strip() or len(draft) > 1024:
        raise ValueError("nonblank instruction of at most 1024 characters required")

    topic = profile.brief.split(":", 1)[0]
    inputs = Sources(topic=topic, audience=profile.audience).model_dump()
    baseline: Bundle = {
        "outline": {"instruction": "Return only the topic before the first colon. Keep its original wording."},
        "title": {"instruction": profile.title_instruction, "include_audience": True},
    }
    candidate = {**baseline, "title": {**baseline["title"], "instruction": draft}}
    output: dict[str, Any] = {
        "scope": scope, "compare": compare, "provider": PROVIDER,
        "endpoint": profile.endpoint, "model": profile.model, "model_call_ceiling": calls,
        "output_token_ceiling": calls * profile.max_output_tokens, "timeout_seconds": profile.timeout_seconds,
        "release": digest(baseline), "effective": digest(candidate),
    }

    def request(step: str, recipe: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
        return {
            "model": profile.model, "messages": render(step, recipe, values)["messages"],
            "stream": False, "options": {
                "temperature": 0, "num_predict": profile.max_output_tokens, "num_ctx": profile.context_tokens,
            },
        }

    if dry_run:
        output.update(status="preview", model_calls=0)
        if scope == "prompt":
            output["preview_request"] = request("title", candidate["title"], inputs)
        return output

    def workflow(entry: dict[str, str], invoke: Any) -> dict[str, Any]:
        inferred = invoke("outline", {"brief": entry["brief"]})
        title = invoke("title", {"topic": inferred, "audience": entry["audience"]})
        return {
            "title": title, "characters": len(title),
            "layout": "single line" if len(title) <= profile.layout_limit else "wrap",
        }

    if profile.dispatch is not None and (not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", run_id)):
        raise DispatchError("DISPATCH_RUN_ID_REQUIRED")
    if run_id is not None and profile.dispatch is None:
        raise DispatchError("DISPATCH_CONFIG_REQUIRED")
    run_digest = digest({
        "scope": scope, "compare": compare, "release": output["release"], "effective": output["effective"],
        "brief": profile.brief, "audience": profile.audience, "layout_limit": profile.layout_limit,
        "provider": PROVIDER, "model": profile.model, "endpoint": profile.endpoint,
        "context_tokens": profile.context_tokens, "max_output_tokens": profile.max_output_tokens,
        "timeout_seconds": profile.timeout_seconds, "max_calls": profile.max_calls,
    })
    provider = _Ollama(profile, scope, run_id or "", run_digest)
    arms: tuple[Arm, ...] = ("baseline", "candidate") if compare else ("candidate",)
    lanes = {}
    for arm in arms:
        lab = Experiment(baseline, request, partial(provider.infer, arm=arm), workflow)
        revision_instruction = draft if arm == "candidate" else profile.title_instruction
        lanes[arm] = lab.run(
            scope, Edit("title", "instruction", revision_instruction),
            snapshot={"step": "title", "inputs": inputs}, entry={"brief": profile.brief, "audience": profile.audience},
        )["candidate"]
    for lane in lanes.values():
        result = lane["result"]
        title = result if scope == "prompt" else result["title"]
        normalized = title.casefold()
        lane["checks"] = {
            "topic_retained": topic.strip().casefold() in normalized,
            "audience_retained": profile.audience.strip().casefold() in normalized,
            "fits_layout": len(title) <= profile.layout_limit,
        }
    return {**output, **lanes, "status": "completed", "model_calls": provider.attempts}


def main() -> int:
    """Run the local-only CLI and emit a machine-readable success or error."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", required=True, type=Path)
    cli.add_argument("scope", choices=("prompt", "workflow"))
    cli.add_argument("--compare", action="store_true")
    cli.add_argument("--instruction")
    cli.add_argument("--dry-run", action="store_true")
    cli.add_argument("--run-id", help="Stable identifier for an experiment using the dispatch ledger")
    args = cli.parse_args()
    try:
        profile = Profile.model_validate(yaml.load(args.config.read_text(encoding="utf-8"), Loader=_ProfileLoader))
        result = run(profile, args.scope, compare=args.compare, instruction=args.instruction,
                     dry_run=args.dry_run, run_id=args.run_id)
    except ProviderTimeout as error:
        result = {"status": "uncertain", "code": "PROVIDER_TIMEOUT", "attempts": error.attempts,
                  "step": error.step, "retry_allowed": False, "message": str(error)}
    except DispatchError as error:
        result = {"status": "uncertain" if error.uncertain else "error", "code": error.code, "retry_allowed": False}
    except ValidationError as error:
        result = {"status": "error", "code": "PROFILE_OR_INPUT_INVALID", "fields": [field["loc"] for field in error.errors()]}
    except (OSError, ValueError, yaml.YAMLError, httpx.HTTPError) as error:
        LOG.error("local experiment failed (%s)", type(error).__name__)
        result = {"status": "error", "code": "LOCAL_EXPERIMENT_FAILED", "message": str(error)}
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 2 if result["status"] in {"error", "uncertain"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
