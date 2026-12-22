"""Scope planning and stateful agent execution with safe test-only tools."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from graphlib import TopologicalSorter
from time import monotonic
from typing import Any

import rfc8785

from ..render import digest
from .assembly import build_request
from .metering import ArmMetering, Metering
from .models import Reply, infer
from .spec import (
    Agent, ArmContext, Call, Context, JsonObject, ProposedTool, RunInput, RuntimeError, Workflow, require_schema,
)
from .tools import ToolSandbox, require_current_boundary_tools


@dataclass(frozen=True)
class Plan:
    """Validated scope with selected calls and attested external inputs."""

    steps: list[str]
    calls: dict[str, list[tuple[Call, Context]]]
    prior: JsonObject
    internal: JsonObject
    external: set[str]
    preceding: set[str]
    contexts: dict[str, dict[str, list[Context]]]

    def describe(self) -> JsonObject:
        """Report the selected steps and model call upper bound."""
        return {
            "steps": self.steps,
            "estimated_calls": sum(call.visits for calls in self.calls.values() for call, _ in calls),
        }

    def require_current_inputs(self, workflow: Workflow, run: RunInput) -> None:
        """Reauthorize pinned tool sources at each saved input boundary."""
        if run.boundary is not None and (self.external or self.preceding):
            target_call = self.calls[run.target][0][0].id if run.scope == "prompt" and run.target is not None else None
            require_current_boundary_tools(workflow, run.boundary, self.external, self.preceding, run, target_call)


def effective_contexts(workflow: Workflow, run: ArmContext) -> dict[str, list[tuple[Call, Context]]]:
    """Validate every override and preserve whole-dimension replacement semantics."""
    agents = workflow.agent_map()
    if set(run.context) - agents.keys():
        raise RuntimeError("UNKNOWN_TARGET", "context overrides reference an unknown agent")
    calls = {}
    for agent in workflow.agents:
        edits = run.context.get(agent.id, {})
        if set(edits) - {call.id for call in agent.calls}:
            raise RuntimeError("UNKNOWN_TARGET", "context overrides reference an unknown model call")
        contexts = []
        for call in agent.calls:
            raw = {**call.context.model_dump(), **edits.get(call.id, {})}
            context = Context.model_validate(raw)
            if context.model.id not in workflow.models:
                raise RuntimeError("UNKNOWN_MODEL", "context references an unregistered model")
            if set(context.upstream) - set(agent.depends_on):
                raise RuntimeError("INVALID_UPSTREAM", "upstream substitutions must name declared dependencies")
            for key, value in context.upstream.items():
                require_schema(agents[key].output_schema, value, "UPSTREAM_SCHEMA")
            contexts.append((call, context))
        calls[agent.id] = contexts
    return calls


def visit_contexts(workflow: Workflow, arm: ArmContext) -> dict[str, dict[str, list[Context]]]:
    """Resolve each occurrence without mutating the registered binding or the draft."""
    edit = arm.edit_scope
    candidate = effective_contexts(workflow, arm)
    base = effective_contexts(workflow, ArmContext(context=edit.base_context)) if edit else candidate
    result = {
        agent: {call.id: [context] * call.visits for call, context in values}
        for agent, values in base.items()
    }
    if edit:
        if edit.visit > len(result.get(edit.agent, {}).get(edit.call, [])):
            raise RuntimeError("UNKNOWN_TARGET", "unknown edit occurrence")
        changed = {
            (agent, call.id): context for agent, values in candidate.items() for call, context in values
            if digest(context.model_dump()) != digest(result[agent][call.id][0].model_dump())
        }
        if changed.keys() != {(edit.agent, edit.call)}:
            raise RuntimeError("INVALID_SCOPE", "a visit edit must change exactly the selected binding")
        result[edit.agent][edit.call][edit.visit - 1] = changed[edit.agent, edit.call]
    return result


def make_plan(workflow: Workflow, workflow_digest: str, run: RunInput) -> Plan:
    """Resolve the execution boundary and reject unverifiable upstream results."""
    require_schema(workflow.entry_schema, run.input, "ENTRY_SCHEMA")
    agents = workflow.agent_map()
    contexts = visit_contexts(workflow, run)
    calls = {agent.id: [(call, contexts[agent.id][call.id][0]) for call in agent.calls] for agent in workflow.agents}
    ordered = list(TopologicalSorter({agent.id: agent.depends_on for agent in workflow.agents}).static_order())
    selected = set(agents)
    if run.target is not None and run.target not in agents:
        raise RuntimeError("UNKNOWN_TARGET", "unknown selected agent")
    if run.scope != "workflow":
        if run.target not in agents:
            raise RuntimeError("UNKNOWN_TARGET", "select a registered target agent")
        selected = {run.target}
        if run.scope == "downstream":
            for name in ordered:
                if selected.intersection(agents[name].depends_on):
                    selected.add(name)
    if (run.call is not None or run.visit != 1) and run.scope != "prompt":
        raise RuntimeError("INVALID_SCOPE", "call selection is only valid for prompt scope")

    planned = {name: calls[name] for name in ordered if name in selected}
    preceding: set[str] = set()
    if run.scope == "prompt":
        candidates = planned[run.target]
        match = [(call, context) for call, context in candidates if call.id == run.call]
        if run.call is not None and not match:
            raise RuntimeError("UNKNOWN_TARGET", "unknown selected model call")
        call, context = (match or candidates[:1])[0]
        if run.visit > call.visits:
            raise RuntimeError("UNKNOWN_TARGET", "unknown selected model call visit")
        if run.visit > 1:
            preceding.add(call.id)
        for previous, _ in candidates:
            if previous.id == call.id:
                break
            preceding.add(previous.id)
        planned[run.target] = [(call.model_copy(update={"visits": 1}), context)]

    executing = {
        (name, binding.id, number): contexts[name][binding.id][number - 1]
        for name, values in planned.items() for binding, _ in values
        for number in ([run.visit] if run.scope == "prompt" else range(1, binding.visits + 1))
    }
    edit = run.edit_scope
    if edit and (edit.agent, edit.call, edit.visit) not in executing:
        raise RuntimeError("UNKNOWN_TARGET", "visit edit is outside the requested run")
    external = {
        key for (name, _, _), context in executing.items() for key in agents[name].depends_on
        if key not in selected and key not in context.upstream
    }
    prior = {}
    internal = {}
    if run.direct_upstream:
        if run.scope == "workflow" or run.boundary is not None or preceding:
            raise RuntimeError("INVALID_SCOPE", "direct input cannot be mixed with this execution boundary")
        if run.direct_upstream.keys() != external:
            raise RuntimeError("INVALID_UPSTREAM", "direct input must supply exactly the required external values")
        for name, value in run.direct_upstream.items():
            require_schema(agents[name].output_schema, value, "UPSTREAM_SCHEMA")
        prior.update(run.direct_upstream)
    elif external or preceding:
        boundary = run.boundary
        if boundary is None or boundary.workflow_digest != workflow_digest or boundary.entry_digest != digest(run.input):
            raise RuntimeError("BOUNDARY_REQUIRED", "verified prior outputs for this workflow and entry are required")
        if boundary.context_digest != boundary.identity():
            raise RuntimeError("BOUNDARY_REQUIRED", "prior context digest does not match boundary context")
        pinned = visit_contexts(workflow, boundary)
        def signatures(items: dict[str, list[Context]]) -> dict[str, list[str]]:
            return {key: [digest(value.model_dump()) for value in values] for key, values in items.items()}

        saved = {name: signatures(values) for name, values in pinned.items()}
        current = {name: signatures(values) for name, values in contexts.items()}
        affected = set()
        for name in ordered:
            if (current[name] != saved[name]
                or affected.intersection(agents[name].depends_on)):
                affected.add(name)
        if affected.intersection(external):
            raise RuntimeError("STALE_BOUNDARY", "prior outputs depend on edited context")
        if preceding:
            assert run.target is not None
            def prefix(values: dict[str, list[str]], key: str) -> list[str]:
                return values[key][:run.visit - 1] if key == call.id else values[key]

            if affected.intersection(agents[run.target].depends_on) or any(
                prefix(saved[run.target], key) != prefix(current[run.target], key) for key in preceding
            ):
                raise RuntimeError("STALE_BOUNDARY", "prior internal inputs depend on edited context")
            snapshots = [
                item.get("source_inputs", {}).get("internal")
                for item in boundary.calls
                if item.get("agent") == run.target and item.get("call") == call.id
                and item.get("visit") == run.visit and isinstance(item.get("source_inputs"), dict)
            ]
            if len(snapshots) != 1 or not isinstance(snapshots[0], dict):
                raise RuntimeError("BOUNDARY_REQUIRED", "verified prior call inputs are required")
            internal = snapshots[0]

        if external - boundary.outputs.keys():
            raise RuntimeError("BOUNDARY_REQUIRED", "verified prior outputs are incomplete")
        for name in external:
            value = boundary.outputs[name]
            require_schema(agents[name].output_schema, value, "UPSTREAM_SCHEMA")
            prior[name] = value

    plan = Plan(list(planned), planned, prior, internal, external, preceding, contexts)
    plan.require_current_inputs(workflow, run)
    if plan.describe()["estimated_calls"] > workflow.limits.model_calls:
        raise RuntimeError("MODEL_BUDGET", "planned model calls exceed the workflow limit")
    if not run.allow_ollama and any(
        workflow.models[context.model.id].provider == "ollama"
        for context in executing.values()
    ):
        raise RuntimeError("PROVIDER_DISABLED", "Ollama requires explicit operator authorization")
    return plan


def resolve_sources(
    run: RunInput, plan: Plan, agent: Agent, context: Context, values: JsonObject, internal: JsonObject,
) -> JsonObject:
    """Identify computed, verified, and explicitly substituted upstream values."""
    upstream = {name: values[name] for name in agent.depends_on if name in values}
    origins = {name: "graph_output" for name in upstream}
    for name in upstream.keys() & plan.prior.keys():
        origins[name] = "direct_input" if name in run.direct_upstream else "verified_boundary"
    origins.update({name: "explicit_substitution" for name in context.upstream})
    return {"entry": run.input, "upstream": {**upstream, **context.upstream},
            "internal": internal, "upstream_origins": origins}


def preview(workflow: Workflow, run: RunInput, plan: Plan) -> JsonObject:
    """Render the known entry boundaries without running models or tools."""
    requests = []
    agents = workflow.agent_map()
    for name, agent_calls in plan.calls.items():
        agent = agents[name]
        call, _ = agent_calls[0]
        context = plan.contexts[name][call.id][run.visit - 1]
        dependencies = set(agent.depends_on) - context.upstream.keys()
        if dependencies - plan.prior.keys():
            continue
        sources = resolve_sources(run, plan, agent, context, plan.prior, plan.internal)
        request = build_request(call, context, workflow.models[context.model.id], sources)
        requests.append({
            "agent": name, "call": call.id, "request": request.normalized,
            "transport": request.transport, "provenance": request.provenance,
        })
    return {**plan.describe(), "requests": requests}


class Execution:
    """Per-arm traces, staged effects, fixture occurrence and hard resource counters."""

    def __init__(
        self, workflow: Workflow, workflow_digest: str, run: RunInput, plan: Plan,
        *, metering: tuple[Metering, ArmMetering] | None = None,
    ) -> None:
        self.workflow = workflow
        self.workflow_digest = workflow_digest
        self.run = run
        self.plan = plan
        self.metering = metering
        self.graph_runner = None
        if run.scope in {"workflow", "downstream"}:
            from .graph import run_graph

            self.graph_runner = run_graph
        # Framework startup is covered by the enclosing worker deadline.
        # Arm latency begins after optional framework import.
        self.started = monotonic()
        self.trace: list[JsonObject] = []
        self.calls: list[JsonObject] = []
        self.tool_sandbox = None if run.scope == "prompt" else ToolSandbox(workflow, workflow_digest, run)
        self.counts = {"model": 0, "tool": 0, "fixture_read": 0, "write": 0}
        self.token_total = 0
        self.token_reserved = 0

    def event(self, kind: str, **details: Any) -> None:
        """Append a sequence-numbered event in execution order."""
        self.trace.append({"sequence": len(self.trace) + 1, "kind": kind, **details})

    async def model_call(
        self, agent: Agent, call: Call, context: Context, visit: int, sources: JsonObject,
    ) -> tuple[Reply, list[ProposedTool], str]:
        """Assemble and execute exactly one bounded model invocation."""
        model = self.workflow.models[context.model.id]
        self.plan.require_current_inputs(self.workflow, self.run)
        request = build_request(call, context, model, sources)
        reserve = request.estimated_tokens + context.model.max_output_tokens
        if self.token_total + self.token_reserved + reserve > self.workflow.limits.total_tokens:
            raise RuntimeError("TOKEN_BUDGET", "run token budget would be exceeded")
        if self.counts["model"] >= self.workflow.limits.model_calls:
            raise RuntimeError("MODEL_BUDGET", "model call limit reached")
        self.counts["model"] += 1
        self.token_reserved += reserve
        invocation = f"{agent.id}/{call.id}:{visit}"
        self.event("model_start", agent=agent.id, call=call.id, invocation=invocation,
                   request_digest=request.provenance["request_digest"])
        started = monotonic()
        if self.metering is None or model.provider == "offline":
            reply = await infer(call, model, request, self.run.allow_ollama, self.workflow.limits.timeout_seconds)
        else:
            meter, arm = self.metering
            reply = await infer(call, model, request, self.run.allow_ollama, self.workflow.limits.timeout_seconds,
                                guarded=(meter, arm, self.run.scope, agent.id, visit,
                                         partial(self.plan.require_current_inputs, self.workflow, self.run)))
        if call.tool_choice == "none" and reply.tools:
            raise RuntimeError("TOOL_DISABLED", "model proposed an unavailable tool")
        proposals = [ProposedTool.model_validate(tool) for tool in reply.tools]
        if context.output_schema is not None and (not reply.tools or reply.output != ""):
            require_schema(context.output_schema, reply.output, "OUTPUT_SCHEMA")
        usage = reply.usage
        if usage["source"] == "estimate":
            encoded = rfc8785.dumps({"output": reply.output, "tools": reply.tools})
            usage = {**usage, "input": request.estimated_tokens, "output": len(encoded)}
        if usage["output"] > context.model.max_output_tokens:
            raise RuntimeError("OUTPUT_LIMIT", "model output exceeds the configured limit")
        self.token_reserved -= reserve
        self.token_total += usage["input"] + usage["output"]
        if self.token_total + self.token_reserved > self.workflow.limits.total_tokens:
            raise RuntimeError("TOKEN_BUDGET", "provider usage exceeded the run token limit")
        latency = round((monotonic() - started) * 1000, 3)
        self.calls.append({
            "id": invocation, "agent": agent.id, "call": call.id, "visit": visit, "attempt": 1,
            "request": request.normalized, "transport": request.transport, "provenance": request.provenance,
            "response": {"output": reply.output, "proposed_tools": reply.tools,
                         "observed_model": reply.observed_model, "usage": usage},
            "source_inputs": deepcopy(sources), "model_reads": reply.reads, "latency_ms": latency, "status": "complete",
        })
        if self.run.edit_scope:
            self.calls[-1]["targeted"] = self.run.edit_scope.matches(agent.id, call.id, visit)
        self.event("model_end", agent=agent.id, call=call.id, invocation=invocation, latency_ms=latency)
        return reply, proposals, invocation

    async def agent(self, agent: Agent, values: JsonObject) -> Any:
        """Run the agent's configured internal call sequence in a private state."""
        self.event("agent_start", agent=agent.id)
        internal: JsonObject = deepcopy(self.plan.internal)
        output: Any = None
        for call, _ in self.plan.calls[agent.id]:
            for visit in range(1, call.visits + 1):
                number = self.run.visit if self.run.scope == "prompt" else visit
                context = self.plan.contexts[agent.id][call.id][number - 1]
                sources = resolve_sources(self.run, self.plan, agent, context, values, internal)
                reply, proposals, invocation = await self.model_call(agent, call, context, number, sources)
                output = reply.output
                if self.run.scope == "prompt":
                    self.event("agent_end", agent=agent.id, boundary="prompt")
                    return output
                assert self.tool_sandbox is not None
                tools = {}
                tool_results = []
                for index, proposed in enumerate(proposals, 1):
                    if self.counts["tool"] >= self.workflow.limits.tool_calls:
                        raise RuntimeError("TOOL_BUDGET", "tool call limit reached")
                    result, event = self.tool_sandbox.use(
                        agent.id, call, context, invocation, proposed, index,
                    )
                    self.counts["tool"] += 1
                    if event["kind"] == "fixture_read":
                        self.counts["fixture_read"] += 1
                    self.event(**event)
                    tools[proposed.name] = result
                    tool_results.append({"name": proposed.name, **result})
                if (reply.tools and reply.output == "" and visit == call.visits
                        and call == self.plan.calls[agent.id][-1][0]):
                    raise RuntimeError("MODEL_INCOMPLETE", "terminal model call returned only proposed tools")
                internal[call.id] = {"output": output, "tools": tools, "tool_results": tool_results, "visit": visit}
        require_schema(agent.output_schema, output, "AGENT_OUTPUT_SCHEMA")
        self.event("agent_end", agent=agent.id, output_digest=digest(output))
        return output

    async def execute(self) -> JsonObject:
        """Run prompt and agent scopes locally or import the graph runner on demand."""
        mapping = self.workflow.agent_map()
        async with asyncio.timeout(self.workflow.limits.timeout_seconds):
            if self.run.scope in {"prompt", "agent"}:
                agent = mapping[self.plan.steps[0]]
                outputs = {agent.id: await self.agent(agent, self.plan.prior)}
            else:
                assert self.graph_runner is not None
                outputs = await self.graph_runner(self, self.plan.prior)
        terminal = self.workflow.output_agent
        if terminal not in outputs:
            terminal = self.plan.steps[-1]
        return {
            "status": "success", "output": outputs[terminal], "outputs": outputs,
            "steps": self.plan.steps, "calls": self.calls, "trace": self.trace,
            "effects": [] if self.tool_sandbox is None else self.tool_sandbox.effects,
            "counts": self.counts, "workflow_digest": self.workflow_digest,
            "entry_digest": digest(self.run.input), "context_digest": self.run.identity(),
            **({"target_attempts": sum(item["targeted"] for item in self.calls)} if self.run.edit_scope else {}),
            "metrics": {"latency_ms": round((monotonic() - self.started) * 1000, 3),
                        "tokens": self.token_total, "cost_usd": 0.0},
        }
