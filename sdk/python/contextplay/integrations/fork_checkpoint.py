"""Bounded, data-only restart records for trusted, isolated native LangGraph runs."""

from __future__ import annotations

import math
from collections.abc import Sequence
from importlib.metadata import version
from typing import Any

import rfc8785
from langchain_core.messages import AIMessage, ChatMessage, HumanMessage, RemoveMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Interrupt, Overwrite, Send

_FORMAT = "contextplay.native-checkpoint.v1"
_MAX_RECORDS = 4096
_MAX_BYTES = 16 * 1024 * 1024
_MAX_DEPTH = 64
_MESSAGES = {
    "ai": AIMessage, "chat": ChatMessage, "human": HumanMessage,
    "remove": RemoveMessage, "system": SystemMessage, "tool": ToolMessage,
}


class ForkMemorySaver(MemorySaver):
    """Retain task paths omitted from the checkpointer's public pending-write tuples."""

    def __init__(self) -> None:
        """Track paths alongside the native saver for the lifetime of this fork."""
        super().__init__()
        self._paths: dict[tuple[str, str, str, str], str] = {}

    def put_writes(
        self, config: RunnableConfig, writes: Sequence[tuple[str, Any]], task_id: str, task_path: str = "",
    ) -> None:
        """Keep the native sibling ordering key even when tasks finish out of order."""
        fields = config["configurable"]
        key = (fields["thread_id"], fields.get("checkpoint_ns", ""), fields["checkpoint_id"], task_id)
        if self._paths.setdefault(key, task_path) != task_path:
            raise ValueError("native checkpoint task changed its path")
        super().put_writes(config, writes, task_id, task_path)

    def task_path(self, thread: str, namespace: str, checkpoint: str, task: str) -> str:
        """Return the path supplied by the runtime for this task's writes."""
        return self._paths[thread, namespace, checkpoint, task]

    def delete_thread(self, thread_id: str) -> None:
        """Forget ordering keys whenever native thread storage is cleared."""
        super().delete_thread(thread_id)
        for key in list(self._paths):
            if key[0] == thread_id:
                del self._paths[key]


def _runtime() -> dict[str, str]:
    return {name: version(name) for name in ("langgraph", "langgraph-checkpoint", "langchain-core")}


def _encode(value: Any, depth: int = 0) -> Any:
    """Use explicit structural tags. Never resolve a runtime class named by data."""
    if depth > _MAX_DEPTH:
        raise ValueError("checkpoint exceeds nesting limit")
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        # Canonical JSON would otherwise merge 1.0 and 1 and lose negative zero.
        return ["float", value.hex()]
    if type(value) is dict and all(type(key) is str for key in value):
        return ["map", [[key, _encode(item, depth + 1)] for key, item in value.items()]]
    if type(value) in (list, tuple, set, frozenset):
        items = [_encode(item, depth + 1) for item in value]
        if type(value) in (set, frozenset):
            items.sort(key=rfc8785.dumps)
        return [type(value).__name__, items]
    if type(value) in _MESSAGES.values() and _MESSAGES.get(value.type) is type(value):
        return ["message", value.type, _encode(value.model_dump(mode="python"), depth + 1)]
    if type(value) is Interrupt:
        schema = getattr(value, "response_schema", None)
        if schema is None or type(schema) is dict:
            return ["interrupt", value.id, _encode(value.value, depth + 1), _encode(schema, depth + 1)]
    if type(value) is Send and getattr(value, "timeout", None) is None:
        return ["send", value.node, _encode(value.arg, depth + 1)]
    if type(value) is Overwrite:
        return ["overwrite", _encode(value.value, depth + 1)]
    raise ValueError("unsupported value in durable native checkpoint")


def _decode(value: Any, depth: int = 0) -> Any:
    if depth > _MAX_DEPTH:
        raise ValueError("checkpoint exceeds nesting limit")
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is not list:
        raise ValueError("invalid checkpoint data")
    match value:
        case ["map", list(items)]:
            fields: dict[str, Any] = {}
            for pair in items:
                if type(pair) is not list or len(pair) != 2 or type(pair[0]) is not str or pair[0] in fields:
                    raise ValueError("invalid native checkpoint mapping")
                fields[pair[0]] = _decode(pair[1], depth + 1)
            return fields
        case ["float", str(text)] if len(text) <= 32:
            number = float.fromhex(text)
            if math.isfinite(number) and number.hex() == text:
                return number
        case ["list" | "tuple" | "set" | "frozenset" as tag, list(items)]:
            collection = {"list": list, "tuple": tuple, "set": set, "frozenset": frozenset}[tag]
            return collection(_decode(item, depth + 1) for item in items)
        case ["message", str(kind), data] if kind in _MESSAGES:
            fields = _decode(data, depth + 1)
            if type(fields) is dict and fields.get("type") == kind:
                return _MESSAGES[kind].model_validate(fields, strict=True)
        case ["interrupt", str(identity), data, schema]:
            contract = _decode(schema, depth + 1)
            if contract is None or type(contract) is dict:
                return Interrupt(value=_decode(data, depth + 1), id=identity, response_schema=contract)
        case ["send", str(node), arg]:
            return Send(node, _decode(arg, depth + 1))
        case ["overwrite", data]:
            return Overwrite(_decode(data, depth + 1))
    raise ValueError("unknown native checkpoint value")


def _canonical(value: Any) -> bytes:
    try:
        data = rfc8785.dumps(value)
    except (ValueError, TypeError, RecursionError):
        raise ValueError("invalid checkpoint encoding") from None
    if len(data) > _MAX_BYTES:
        raise ValueError("checkpoint exceeds native restart limit")
    return data


async def dump_checkpoint(saver: ForkMemorySaver, thread_id: str) -> dict[str, Any]:
    """Capture every namespace and pending native write for one quiescent isolated thread."""
    if not thread_id or not isinstance(saver, ForkMemorySaver):
        raise ValueError("a tracked native fork saver and thread are required")
    rows = []
    size = 0
    async for item in saver.alist({"configurable": {"thread_id": thread_id}}):
        namespace = item.config["configurable"]["checkpoint_ns"]
        checkpoint_id = item.checkpoint["id"]
        parent = (item.parent_config or {}).get("configurable", {}).get("checkpoint_id")
        tasks: dict[str, list[tuple[str, Any]]] = {}
        for task, channel, value in item.pending_writes or ():
            tasks.setdefault(task, []).append((channel, value))
        writes = [
            (task, saver.task_path(thread_id, namespace, checkpoint_id, task), updates)
            for task, updates in tasks.items()
        ]
        row = {
            "namespace": namespace, "id": checkpoint_id, "parent": parent,
            "checkpoint": _encode(item.checkpoint), "metadata": _encode(item.metadata), "writes": _encode(writes),
        }
        size += len(_canonical(row))
        if len(rows) >= _MAX_RECORDS or size > _MAX_BYTES:
            raise ValueError("checkpoint exceeds native restart limit")
        rows.append(row)
    if not any(row["namespace"] == "" for row in rows):
        raise ValueError("missing root native checkpoint")
    rows.sort(key=lambda row: (row["namespace"], row["id"]))
    packet = {"format": _FORMAT, "runtime": _runtime(), "thread": thread_id, "rows": rows}
    _canonical(packet)
    return packet


async def _hydrate(saver: ForkMemorySaver, thread_id: str, rows: list[dict[str, Any]]) -> None:
    seen: set[tuple[str, str]] = set()
    for row in rows:
        namespace, identity, parent = row["namespace"], row["id"], row["parent"]
        if (type(namespace) is not str or type(identity) is not str or not identity
                or (namespace, identity) in seen or (parent is not None and (namespace, parent) not in seen)):
            raise ValueError("invalid checkpoint lineage")
        seen.add((namespace, identity))
        checkpoint, metadata, writes = (_decode(row[field]) for field in ("checkpoint", "metadata", "writes"))
        if (type(checkpoint) is not dict or checkpoint["id"] != identity or type(metadata) is not dict
                or type(checkpoint["channel_versions"]) is not dict or type(checkpoint["channel_values"]) is not dict
                or type(writes) is not list):
            raise ValueError("invalid native checkpoint")
        fields = {"thread_id": thread_id, "checkpoint_ns": namespace}
        if parent is not None:
            fields["checkpoint_id"] = parent
        saved = await saver.aput({"configurable": fields}, checkpoint, metadata, checkpoint["channel_versions"])
        for task, path, updates in writes:
            if (type(task) is not str or type(path) is not str or type(updates) is not list
                    or any(type(channel) is not str for channel, _ in updates)):
                raise ValueError("invalid checkpoint write")
            await saver.aput_writes(saved, updates, task, path)


async def load_checkpoint(saver: ForkMemorySaver, thread_id: str, payload: dict[str, Any]) -> None:
    """Load authenticated data into a fresh saver and verify the complete native round trip."""
    if not isinstance(saver, ForkMemorySaver) or not thread_id or next(saver.list(None), None) is not None:
        raise ValueError("restore requires a fresh isolated native saver")
    if (type(payload) is not dict or payload.get("thread") != thread_id or payload.get("format") != _FORMAT
            or payload.get("runtime") != _runtime() or type(payload.get("rows")) is not list
            or not 1 <= len(payload["rows"]) <= _MAX_RECORDS):
        raise ValueError("native checkpoint format, runtime or thread changed")
    expected = _canonical(payload)
    complete = False
    try:
        await _hydrate(saver, thread_id, payload["rows"])
        if expected != _canonical(await dump_checkpoint(saver, thread_id)):
            raise ValueError("native saver reconstruction mismatch")
        complete = True
    except (KeyError, TypeError, IndexError, AttributeError, OverflowError, ValueError, RecursionError):
        raise ValueError("cannot reconstruct the approved native checkpoint") from None
    finally:
        if not complete:
            await saver.adelete_thread(thread_id)
