"""Native LangGraph execution for validated full and downstream scopes."""

from __future__ import annotations

import operator
from collections.abc import Awaitable, Callable
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from .runner import Execution
from .spec import Agent, JsonObject


class State(TypedDict):
    """Graph outputs merged from independent upstream branches."""

    outputs: Annotated[JsonObject, operator.or_]


def node(agent: Agent, execution: Execution) -> Callable[[State], Awaitable[State]]:
    """Bind one declared agent to one native graph node."""
    async def invoke(state: State) -> State:
        return {"outputs": {agent.id: await execution.agent(agent, state["outputs"])}}

    return invoke


async def run_graph(execution: Execution, prior: JsonObject) -> JsonObject:
    """Compile a new graph per arm with explicit fan-in barriers."""
    graph = StateGraph(State)
    selected = set(execution.plan.steps)
    parents = set()
    for name in execution.plan.steps:
        agent = execution.workflow.agent_map()[name]
        graph.add_node(name, node(agent, execution))
    for name in execution.plan.steps:
        agent = execution.workflow.agent_map()[name]
        dependencies = [dependency for dependency in agent.depends_on if dependency in selected]
        if dependencies:
            graph.add_edge(dependencies, name)
            parents.update(dependencies)
        else:
            graph.add_edge(START, name)
    for name in execution.plan.steps:
        if name not in parents:
            graph.add_edge(name, END)
    compiled = graph.compile()
    with tracing_context(enabled=False):
        state = await compiled.ainvoke({"outputs": prior}, {"recursion_limit": len(selected) + 2})
    return {name: value for name, value in state["outputs"].items() if name in selected}
