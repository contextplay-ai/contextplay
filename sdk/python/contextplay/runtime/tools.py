"""Authorize inline fixture reads and stage mutations without a tool transport."""

from __future__ import annotations

import hmac
from secrets import token_bytes
from time import time

import rfc8785

from ..render import digest
from .spec import (
    Boundary, Call, Context, Fixture, JsonObject, ProposedTool, RunInput, RuntimeError, ToolBinding, Workflow, require_schema,
)


def fixture_key(key: bytes, details: JsonObject, arguments: JsonObject) -> bytes:
    """Index approved reads privately by their exact causal and source scope."""
    identity = {
        "tool_id": details["tool"],
        "schema_digest": details["schema_digest"],
        "connector_version": details["connector_version"],
        "argument_codec": details["argument_codec"],
        "normalized_arguments": arguments,
        "source_snapshot": details["source_snapshot"],
        "namespace": details["namespace"],
        "occurrence": details["occurrence"],
        "causal_parent": details["causal_parent"],
    }
    return hmac.digest(key, rfc8785.dumps(identity), "sha256")


def fixture_identity(fixture: Fixture) -> JsonObject:
    """Read the pinned fixture dimensions used by the private lookup."""
    return {
        "tool": fixture.name, "schema_digest": fixture.schema_digest,
        "connector_version": fixture.connector_version, "argument_codec": fixture.argument_codec,
        "source_snapshot": fixture.source_snapshot, "namespace": fixture.namespace,
        "occurrence": fixture.occurrence, "causal_parent": f"{fixture.agent}/{fixture.call}:{fixture.visit}",
    }


def require_current_boundary_tools(
    workflow: Workflow, boundary: Boundary, external: set[str], preceding: set[str], run: RunInput, target_call: str | None,
) -> None:
    """Recheck time-limited material carried by the selected saved dependency boundary."""
    expiring_bindings = {
        name: binding.expires_at for name, binding in workflow.tool_bindings.items()
        if isinstance(binding, ToolBinding) and binding.expires_at is not None
    }
    expiring_fixtures = [fixture for fixture in workflow.fixtures if fixture.expires_at is not None]
    if not expiring_bindings and not expiring_fixtures:
        return
    if boundary.tool_evidence is None:
        raise RuntimeError("BOUNDARY_REQUIRED", "verified tool evidence is required for time-limited sources")
    agents = workflow.agent_map()
    needed = set(external)
    if preceding and run.target is not None:
        needed.update(agents[run.target].depends_on)
    pending = list(needed)
    while pending:
        for dependency in agents[pending.pop()].depends_on:
            if dependency not in needed:
                needed.add(dependency)
                pending.append(dependency)
    now = time()
    for event in boundary.tool_evidence:
        agent, call, tool = event.get("agent"), event.get("call"), event.get("tool")
        if not isinstance(agent, str) or not isinstance(call, str) or not isinstance(tool, str):
            raise RuntimeError("BOUNDARY_REQUIRED", "saved tool evidence has invalid identities")
        if agent not in needed:
            if not preceding or agent != run.target or call not in preceding:
                continue
            if call == target_call and event.get("invocation") not in {
                f"{agent}/{call}:{visit}" for visit in range(1, run.visit)
            }:
                continue
        expiry = expiring_bindings.get(tool)
        if expiry is not None and now >= expiry:
            raise RuntimeError("POLICY_DENIED", "a saved tool source is no longer authorized")
        if event.get("kind") == "fixture_read":
            for fixture in expiring_fixtures:
                if (fixture.expires_at is not None and now >= fixture.expires_at
                    and all(event.get(field) == value for field, value in fixture_identity(fixture).items())
                    and event.get("arguments_digest") == digest(fixture.arguments)):
                    raise RuntimeError("FIXTURE_EXPIRED", "a fixture in the saved input has expired")


class ToolSandbox:
    """One arm's authorized tool index, occurrences and staged effects."""

    def __init__(self, workflow: Workflow, workflow_digest: str, run: RunInput) -> None:
        self.workflow = workflow
        self.arm_identity = (workflow_digest, digest(run.input), run.identity())
        self.effects: list[JsonObject] = []
        self.occurrences: dict[tuple[str, str, str], int] = {}
        self.key = token_bytes(32)
        self.fixtures: dict[bytes, list[Fixture]] | None = None

    def policy(self, agent: str, call: Call, tool: str) -> ToolBinding:
        """Authorize this binding and current source before consulting its fixtures."""
        binding = self.workflow.tool_bindings.get(tool)
        target = f"{agent}/{call.id}"
        if binding is None:
            raise RuntimeError("FIXTURE_MISS", "no registered tool binding for the proposed call")
        if isinstance(binding, str):
            if not any(item.name == tool for item in call.context.tools):
                raise RuntimeError("FIXTURE_MISS", "no registered tool binding for the selected model call")
            binding = ToolBinding(
                mode=binding, connector_version="inline-v1", source_snapshot="manifest-v1",
                namespace="synthetic", allowed_calls=[target],
            )
        if target not in binding.allowed_calls or (binding.expires_at is not None and time() >= binding.expires_at):
            raise RuntimeError("POLICY_DENIED", "the tool source is not currently authorized for this call")
        return binding

    def read(self, details: JsonObject, arguments: JsonObject) -> Fixture:
        """Materialize only one unexpired match from the authorized scope."""
        if self.fixtures is None:
            self.fixtures = {}
            for fixture in self.workflow.fixtures:
                key = fixture_key(self.key, fixture_identity(fixture), fixture.arguments)
                self.fixtures.setdefault(key, []).append(fixture)
        candidates = self.fixtures.get(fixture_key(self.key, details, arguments), [])
        if not candidates:
            raise RuntimeError(
                "FIXTURE_MISS",
                f"no approved {details['tool']} fixture for {details['causal_parent']}, occurrence {details['occurrence']}, in the pinned source scope",
            )
        if len(candidates) != 1:
            raise RuntimeError("FIXTURE_AMBIGUOUS", "multiple approved fixtures match the proposed read")
        fixture = candidates[0]
        if fixture.expires_at is not None and time() >= fixture.expires_at:
            raise RuntimeError("FIXTURE_EXPIRED", "the matching fixture has expired")
        return fixture

    def stage(
        self, details: JsonObject, arguments: JsonObject, policy: ToolBinding,
    ) -> tuple[JsonObject, JsonObject]:
        """Keep a typed effect and return a simulated response only for an exact contract match."""
        simulation = policy.simulation
        response: JsonObject = {"status": "staged"}
        if (
            simulation is not None
            and simulation.call == f"{details['agent']}/{details['call']}"
            and simulation.schema_digest == details["schema_digest"]
            and digest(simulation.arguments) == details["arguments_digest"]
        ):
            details |= {"simulation_version": simulation.version, "simulation_response_digest": digest(simulation.response)}
            response["simulated"] = {"version": simulation.version, "response": simulation.response}
        effect_id = digest(["staged-tool-v1", *self.arm_identity, details])
        self.effects.append({
            **details, "status": "staged", "kind": "tool_mutation", "id": effect_id, "arguments": arguments,
        })
        return {"effect_id": effect_id, **response}, {"kind": "tool_staged", "effect_id": effect_id, **details}

    def use(
        self, agent: str, call: Call, context: Context, invocation: str, proposed: ProposedTool, proposal_index: int,
    ) -> tuple[JsonObject, JsonObject]:
        """Apply only declarative tool policies and return safe evidence for the arm."""
        policy = self.policy(agent, call, proposed.name)
        schema = next((item.parameters for item in context.tools if item.name == proposed.name), None)
        if schema is None:
            raise RuntimeError("FIXTURE_MISS", "the proposed tool is absent from the selected declaration")
        require_schema(schema, proposed.arguments, "TOOL_ARGUMENTS")
        arguments_digest = digest(proposed.arguments)
        key = (invocation, proposed.name, arguments_digest)
        occurrence = self.occurrences.get(key, 0) + 1
        self.occurrences[key] = occurrence
        details: JsonObject = {
            "invocation": invocation, "agent": agent, "call": call.id, "causal_parent": invocation,
            "tool": proposed.name, "schema_digest": digest(schema), "arguments_digest": arguments_digest,
            "proposal_index": proposal_index, "occurrence": occurrence, "namespace": policy.namespace,
            "connector_version": policy.connector_version, "source_snapshot": policy.source_snapshot,
            "argument_codec": policy.argument_codec,
        }
        if policy.mode == "stage":
            return self.stage(details, proposed.arguments, policy)
        fixture = self.read(details, proposed.arguments)
        return (
            {"status": "fixture", "version": fixture.version, "result": fixture.result},
            {"kind": "fixture_read", **details, "version": fixture.version, "result_digest": digest(fixture.result)},
        )
