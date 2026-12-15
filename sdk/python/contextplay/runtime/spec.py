"""Validated manifest and run input contracts for the isolated worker."""

from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Any, Literal

from jsonschema import Draft202012Validator, SchemaError
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from ..local import Profile
from ..render import digest

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")]
ScopeVersion = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")]
CallBinding = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}/[A-Za-z][A-Za-z0-9_-]{0,63}$")]
Expiry = Annotated[int | None, Field(ge=1, le=253402300799)]
SchemaDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
JsonObject = dict[str, Any]
DIMENSIONS = (
    "system_prompt", "user_prompt", "few_shot", "rag", "memory", "tools",
    "history", "model", "upstream", "output_schema", "context_window",
)


class RuntimeError(ValueError):
    """An expected rejection with a stable code and payload-safe description."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def schema_validator(schema: JsonObject) -> Draft202012Validator:
    """Compile a self-contained Draft 2020-12 schema without external references."""
    pending: list[Any] = [schema]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if {"$ref", "$dynamicRef", "$recursiveRef"} & item.keys():
                raise PydanticCustomError("invalid_schema", "schema references are unavailable")
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise PydanticCustomError("invalid_schema", "invalid Draft 2020-12 schema") from None
    return Draft202012Validator(schema)


def require_schema(schema: JsonObject, value: Any, code: str) -> None:
    """Reject data that violates a declared boundary without exposing values."""
    if not schema_validator(schema).is_valid(value):
        raise RuntimeError(code, "value does not satisfy its declared schema")


class Strict(BaseModel):
    """Common manifest validation rules."""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class Message(Strict):
    """One ordered chat entry with text or ordered content parts."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str | list[JsonObject]
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[JsonObject] | None = Field(default=None, max_length=32)


class Example(Strict):
    """A paired user and assistant example."""

    user: str
    assistant: str


class Chunk(Strict):
    """One approved, versioned retrieval candidate."""

    id: Identifier
    document: Identifier
    version: str = Field(min_length=1, max_length=128)
    text: str = Field(max_length=24000)


class Retrieval(Strict):
    """Deterministic lexical retrieval over a manifest-local candidate pool."""

    query: str = ""
    top_k: int = Field(default=0, ge=0, le=32)
    min_score: int = Field(default=0, ge=0)
    chunks: list[Chunk] = Field(default_factory=list, max_length=256)

    @model_validator(mode="after")
    def unique_candidates(self) -> Retrieval:
        """Prevent ambiguous chunk identities."""
        if len({chunk.id for chunk in self.chunks}) != len(self.chunks):
            raise ValueError("duplicate chunk IDs")
        return self


class Memory(Strict):
    """One explicit versioned memory item."""

    key: Identifier
    version: str = Field(min_length=1, max_length=128)
    text: str = Field(max_length=24000)


class Tool(Strict):
    """An editable function declaration with an independently bound implementation."""

    name: Identifier
    description: str
    parameters: JsonObject

    @field_validator("parameters")
    @classmethod
    def valid_parameters(cls, schema: JsonObject) -> JsonObject:
        """Validate tool schema without resolving external content."""
        schema_validator(schema)
        return schema


class ModelSelection(Strict):
    """A registered model and per-call sampling parameters."""

    id: Identifier
    temperature: float = Field(default=0, ge=0, le=2)
    top_p: float = Field(default=1, gt=0, le=1)
    seed: int = Field(default=0, ge=0, le=2**31 - 1)
    max_output_tokens: int = Field(default=128, ge=1, le=4096)


class Window(Strict):
    """Per-call token estimate limit and ordered optional-source drop policy."""

    max_tokens: int = Field(default=16384, ge=128, le=131072)
    truncate: Literal["drop", "reject"] = "drop"
    drop_order: list[Literal["rag", "memory", "history", "few_shot"]] = Field(
        default_factory=lambda: ["rag", "memory", "history", "few_shot"], max_length=4,
    )


class Context(Strict):
    """The eleven independently replaceable context dimensions."""

    system_prompt: str = Field(default="", max_length=24000)
    user_prompt: str = Field(max_length=24000)
    few_shot: list[Example] = Field(default_factory=list, max_length=32)
    rag: Retrieval = Field(default_factory=Retrieval)
    memory: list[Memory] = Field(default_factory=list, max_length=32)
    tools: list[Tool] = Field(default_factory=list, max_length=32)
    history: list[Message] = Field(default_factory=list, max_length=128)
    model: ModelSelection
    upstream: JsonObject = Field(default_factory=dict)
    output_schema: JsonObject | None = None
    context_window: Window = Field(default_factory=Window)

    @model_validator(mode="after")
    def validate_context(self) -> Context:
        """Validate identities and output schema at authoring time."""
        if len(self.tools) != len({tool.name for tool in self.tools}):
            raise ValueError("duplicate tool names")
        if len(self.memory) != len({item.key for item in self.memory}):
            raise ValueError("duplicate memory keys")
        if self.output_schema is not None:
            schema_validator(self.output_schema)
        return self


class ToolCondition(Strict):
    """An exact approved-input condition for a synthetic tool proposal."""

    source: str = Field(pattern=r"^entry(?:\.[A-Za-z][\w-]*)+$")
    one_of: list[str] = Field(min_length=1, max_length=32)


class ProposedTool(Strict):
    """A deterministic tool proposal emitted by the fixture model."""

    name: Identifier
    arguments: JsonObject


class OfflineTool(ProposedTool):
    """A synthetic tool proposal gated on approved fixture inputs."""

    when: ToolCondition | None = None


class Call(Strict):
    """A logical model invocation and its deterministic offline behavior."""

    id: Identifier
    context: Context
    offline_output: Any
    visits: int = Field(default=1, ge=1, le=8)
    offline_tools: list[OfflineTool] = Field(default_factory=list, max_length=16)
    tool_choice: Literal["none", "auto"] = "auto"


class Agent(Strict):
    """An agent with ordered internal calls and declared graph dependencies."""

    id: Identifier
    depends_on: list[Identifier] = Field(default_factory=list)
    calls: list[Call] = Field(min_length=1, max_length=16)
    output_schema: JsonObject = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_agent(self) -> Agent:
        """Check unique call and predecessor identities."""
        if len(self.calls) != len({call.id for call in self.calls}):
            raise ValueError("duplicate model call IDs")
        if len(self.depends_on) != len(set(self.depends_on)):
            raise ValueError("duplicate dependencies")
        schema_validator(self.output_schema)
        return self


class Model(Strict):
    """A named offline strategy or explicitly configured numeric-loopback model."""

    provider: Literal["offline", "ollama"]
    name: str = Field(min_length=1, max_length=128)
    style: Literal["standard", "compact", "detailed"] = "standard"

    @model_validator(mode="after")
    def validate_provider(self) -> Model:
        """Check local endpoint and tag with the existing loopback policy."""
        if self.provider == "ollama":
            Profile.local_model(self.name)
        return self


class StageSimulation(Strict):
    """A versioned synthetic response for one exact set of staged arguments."""

    version: ScopeVersion
    call: CallBinding
    schema_digest: SchemaDigest
    arguments: JsonObject
    response_schema: JsonObject
    response: Any

    @model_validator(mode="after")
    def validate_response(self) -> StageSimulation:
        """Check the synthetic response against the registered contract."""
        require_schema(self.response_schema, self.response, "SIMULATION_SCHEMA")
        return self


class ToolBinding(Strict):
    """An approved fixture source or write intent with an explicit call allowlist."""

    mode: Literal["fixture", "stage"]
    connector_version: ScopeVersion
    source_snapshot: ScopeVersion
    namespace: ScopeVersion
    argument_codec: Literal["canonical-json-v1"] = "canonical-json-v1"
    allowed_calls: list[CallBinding] = Field(min_length=1, max_length=128)
    expires_at: Expiry = None
    simulation: StageSimulation | None = None

    @model_validator(mode="after")
    def validate_policy(self) -> ToolBinding:
        """Limit simulation to staged bindings and forbid duplicate allowlist entries."""
        if len(self.allowed_calls) != len(set(self.allowed_calls)):
            raise ValueError("duplicate approved call")
        if self.mode == "fixture" and self.simulation is not None:
            raise ValueError("only staged bindings can specify a simulation")
        if self.simulation is not None and self.simulation.call not in self.allowed_calls:
            raise ValueError("stage simulation must name an approved call")
        return self


class Fixture(Strict):
    """A source snapshot keyed by declaration, canonical inputs and causal occurrence."""

    agent: Identifier
    call: Identifier
    name: Identifier
    schema_digest: SchemaDigest
    arguments: JsonObject
    occurrence: int = Field(default=1, ge=1, le=16)
    visit: int = Field(default=1, ge=1, le=8)
    connector_version: ScopeVersion = "inline-v1"
    source_snapshot: ScopeVersion = "manifest-v1"
    namespace: ScopeVersion = "synthetic"
    argument_codec: Literal["canonical-json-v1"] = "canonical-json-v1"
    expires_at: Expiry = None
    version: str = Field(min_length=1, max_length=128)
    result: Any


class Limits(Strict):
    """Run-wide cost and resource bounds."""

    model_calls: int = Field(default=32, ge=1, le=128)
    tool_calls: int = Field(default=32, ge=0, le=128)
    timeout_seconds: float = Field(default=30, gt=0, le=120)
    total_tokens: int = Field(default=262144, ge=128, le=1048576)


class Workflow(Strict):
    """A portable manifest for an offline registered workflow."""

    format: Literal[1] = 1
    id: Identifier
    entry_schema: JsonObject
    agents: list[Agent] = Field(min_length=1, max_length=32)
    output_agent: Identifier
    models: dict[Identifier, Model] = Field(min_length=1, max_length=32)
    tool_bindings: dict[Identifier, Literal["fixture", "stage"] | ToolBinding] = Field(default_factory=dict)
    fixtures: list[Fixture] = Field(default_factory=list, max_length=256)
    limits: Limits = Field(default_factory=Limits)

    @model_validator(mode="after")
    def validate_graph(self) -> Workflow:
        """Reject dangling graph, model and fixture references and cycles."""
        schema_validator(self.entry_schema)
        mapping = self.agent_map()
        if len(mapping) != len(self.agents) or self.output_agent not in mapping:
            raise ValueError("duplicate or missing output agent")
        if any(item in {"entry", "internal", "upstream", "context"} for item in mapping):
            raise ValueError("agent identity conflicts with template namespace")
        for agent in self.agents:
            if set(agent.depends_on) - mapping.keys():
                raise ValueError("unknown agent dependency")
            for call in agent.calls:
                if call.context.model.id not in self.models:
                    raise ValueError("unknown model reference")
        try:
            tuple(TopologicalSorter({a.id: a.depends_on for a in self.agents}).static_order())
        except CycleError:
            raise ValueError("workflow must be acyclic") from None
        calls = {f"{agent.id}/{call.id}": call for agent in self.agents for call in agent.calls}
        for policy in self.tool_bindings.values():
            if isinstance(policy, ToolBinding) and set(policy.allowed_calls) - calls.keys():
                raise ValueError("tool binding authorizes an unknown call")
        fixtures = set()
        for fixture in self.fixtures:
            key = (fixture.agent, fixture.call, fixture.name, fixture.schema_digest,
                   fixture.connector_version, fixture.source_snapshot, fixture.namespace,
                   fixture.argument_codec, digest(fixture.arguments), fixture.visit, fixture.occurrence)
            if key in fixtures:
                raise PydanticCustomError("ambiguous_fixture", "ambiguous tool fixture")
            fixtures.add(key)
            call = calls.get(f"{fixture.agent}/{fixture.call}")
            policy = self.tool_bindings.get(fixture.name)
            mode = policy.mode if isinstance(policy, ToolBinding) else policy
            if call is None or fixture.visit > call.visits or mode != "fixture":
                raise ValueError("unknown fixture reference")
        return self

    def agent_map(self) -> dict[str, Agent]:
        """Return agents by stable manifest identity."""
        return {agent.id: agent for agent in self.agents}

    def discover(self, workflow_digest: str) -> JsonObject:
        """Describe graph, editable call contexts and the entry contract."""
        return {
            "workflow_id": self.id, "workflow_digest": workflow_digest,
            "entry_schema": self.entry_schema, "output_agent": self.output_agent,
            "agents": [
                {"id": agent.id, "depends_on": agent.depends_on,
                 "calls": [{"id": call.id, "visits": call.visits, "context": call.context.model_dump()} for call in agent.calls]}
                for agent in self.agents
            ],
            "edges": [{"from": edge, "to": agent.id} for agent in self.agents for edge in agent.depends_on],
            "models": {name: model.model_dump() for name, model in self.models.items()},
            "dimensions": list(DIMENSIONS),
        }


class VisitEdit(Strict):
    """One occurrence uses the candidate, with all others pinned to the base."""

    agent: Identifier
    call: Identifier
    visit: int = Field(ge=1, le=8)
    base_context: dict[Identifier, dict[Identifier, JsonObject]]

    def matches(self, agent: str, call: str, visit: int) -> bool:
        """Match a logical visit independently of inference attempts."""
        return (self.agent, self.call, self.visit) == (agent, call, visit)


class ArmContext(Strict):
    """An immutable draft and optional run-local visit selector."""

    context: dict[Identifier, dict[Identifier, JsonObject]] = Field(default_factory=dict)
    edit_scope: VisitEdit | None = None

    def identity(self) -> str:
        """Bind source and effect evidence to the exact applied edit."""
        if self.edit_scope is None:
            return digest(self.context)
        return digest({"context": self.context, "edit_scope": self.edit_scope.model_dump()})


class Boundary(ArmContext):
    """Version-linked prior outputs verified by the orchestration service."""

    workflow_digest: str
    entry_digest: str
    outputs: JsonObject
    context_digest: str
    calls: list[JsonObject] = Field(default_factory=list, max_length=128)
    tool_evidence: list[JsonObject] | None = Field(default=None, max_length=128)


class RunInput(ArmContext):
    """One immutable version and its independently selected operation scope."""

    scope: Literal["prompt", "agent", "downstream", "workflow"] = "workflow"
    target: Identifier | None = None
    call: Identifier | None = None
    visit: int = Field(default=1, ge=1, le=8)
    input: JsonObject = Field(default_factory=dict)
    boundary: Boundary | None = None
    direct_upstream: JsonObject = Field(default_factory=dict)
    allow_ollama: bool = False
    probe: bool = False


class Job(RunInput):
    """Rust-to-worker JSON envelope with a registered workflow and version."""

    op: Literal["validate", "plan", "execute", "batch"]
    workflow: JsonObject
    runs: list[RunInput] = Field(default_factory=list, max_length=64)
    batch_evidence: bool = Field(default=False, strict=True)
