"""Observe a trusted, unchanged Python script once using the ContextPlay SDK."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from http.client import HTTPException
from importlib.metadata import PackageNotFoundError, distribution
import json
import logging
import os
from pathlib import Path
import runpy
import sys
from threading import Lock
from types import CodeType
from typing import Any, Iterator
from urllib.parse import urlsplit
from uuid import uuid4

import yaml

from contextplay.capture import http_sink
from contextplay.integrations import Observer
from contextplay.integrations.core import Kind

# Keep diagnostics off the application's root logger and any configured handlers.
LOG = logging.Logger("contextplay.observe", level=logging.INFO)
LOG.addHandler(logging.StreamHandler())
KINDS = {"graph", "agent", "task", "model", "tool", "read"}
PROFILES = ("python", "langchain", "langgraph", "deepagents", "adk", "crewai")
Target = dict[tuple[str, str], Kind]


def targets(profile: str, script: Path, config: Path) -> Target:
    """Resolve static method locations without importing any workflow or framework."""
    rules: Target = {}

    def register(path: Path, names: dict[str, Kind]) -> None:
        if not path.is_file() or not isinstance(names, dict):
            raise ValueError(f"Missing observation target or incorrect mapping for {path.name}")
        for name, kind in names.items():
            if not isinstance(name, str) or kind not in KINDS:
                raise ValueError("Invalid qualified name or observation kind")
            rules[str(path.absolute()), name] = kind

    for package, spec in yaml.safe_load(config.read_text(encoding="utf-8"))[profile].items():
        if package == "script":
            register(script, spec)
            continue
        installed = distribution(package)
        if installed.version != spec["version"]:
            raise ValueError(f"{package} {installed.version} differs from the profile pin {spec['version']}")
        for relative, methods in spec["files"].items():
            path = Path(relative)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("Package filenames must be relative")
            register(Path(installed.locate_file(relative)), methods)
    if not rules:
        raise ValueError("No observation rules for this profile")
    return rules


class Recording:
    """Keep one bounded, metadata-only batch across threads in this invocation."""

    def __init__(self, profile: str, rules: Target) -> None:
        self.framework = "google-adk" if profile == "adk" else profile
        self.rules = rules
        self.run_id = str(uuid4())
        self.events: list[dict[str, Any]] = []
        self.dropped = 0
        self._lock = Lock()
        self.observer = Observer(self)

    def offer(self, event: dict[str, Any]) -> bool:
        """Limit retained entries to one collector batch."""
        with self._lock:
            if len(self.events) >= 128:
                self.dropped += 1
                return False
            # Method entry has no measured completion or invocation duration.
            event.pop("duration_ms", None)
            self.events.append(event)
            return True

    def entered(self, code: CodeType, offset: int) -> Any:
        """Recognize an exact function entry, excluding coroutine resumptions."""
        kind = self.rules.get((code.co_filename, code.co_qualname))
        if kind is None:
            return sys.monitoring.DISABLE
        span = self.observer.new(kind, kind, run_id=self.run_id)
        self.observer.emit(span, self.framework, "framework_hook", "attempted")
        return None

    @contextmanager
    def active(self) -> Iterator[None]:
        """Use a free interpreter monitoring slot only for the script lifetime."""
        monitor = sys.monitoring
        slot = next((n for n in (3, 4) if monitor.get_tool(n) is None), None)
        if slot is None:
            raise RuntimeError("Both Python monitoring slots are busy")
        monitor.use_tool_id(slot, "ContextPlay")
        try:
            monitor.register_callback(slot, monitor.events.PY_START, self.entered)
            monitor.set_events(slot, monitor.events.PY_START)
            yield
        finally:
            monitor.set_events(slot, 0)
            monitor.register_callback(slot, monitor.events.PY_START, None)
            monitor.free_tool_id(slot)


def main() -> None:
    """Forward command arguments and preserve the script's own exit and output."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", type=Path, default=Path(__file__).with_suffix(".yaml"))
    cli.add_argument("--out", type=Path, help="Create a new local JSON report")
    cli.add_argument("--collector", help="Optional loopback ContextPlay observations URL")
    cli.add_argument("framework", choices=PROFILES)
    cli.add_argument("script", type=Path)
    cli.add_argument("arguments", nargs=argparse.REMAINDER)
    args = cli.parse_args()
    if not hasattr(sys, "monitoring"):
        cli.error("Use CPython 3.12 or later for script observation")
    path = args.script.absolute()
    if not path.is_file() or path.suffix != ".py":
        cli.error("Provide an existing Python script")
    send = None
    try:
        recording = Recording(args.framework, targets(args.framework, path, args.config))
        if args.collector:
            url = urlsplit(args.collector)
            if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1")
                    or url.port == 0 or not url.path.endswith("/observations")):
                raise ValueError("Use a numeric loopback HTTP observations endpoint")
            send = http_sink(args.collector)
        report = None
        if args.out:
            report = open(args.out, "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600))
    except (OSError, ValueError, PackageNotFoundError, KeyError, AttributeError, TypeError, yaml.YAMLError) as exc:
        cli.error(f"Observation setup failed before execution: {exc}")
    sys.argv = [str(path), *args.arguments]
    if not sys.flags.safe_path:
        sys.path[0] = str(path.parent)
    status = "error"
    try:
        with recording.active():
            runpy.run_path(str(path), run_name="__main__")
        status = "complete"
    except SystemExit as exc:
        if exc.code is None or exc.code == 0:
            status = "complete"
        raise
    except KeyboardInterrupt:
        status = "cancelled"
        raise
    finally:
        counts = dict(Counter(e["kind"] for e in recording.events))
        data = {"run_id": recording.run_id, "framework": recording.framework, "script_status": status,
                "entries": counts, "dropped": recording.dropped, "events": recording.events}
        if report is not None:
            try:
                with report:
                    json.dump(data, report, indent=2)
                    report.write("\n")
            except OSError:
                LOG.warning("ContextPlay could not write the local report")
        if send and recording.events:
            try:
                send(recording.events)
            except (HTTPException, OSError, ValueError):
                LOG.warning("ContextPlay collector unavailable. No workflow retry was attempted.")
        summary = ", ".join(f"{k}={n}" for k, n in sorted(counts.items())) or "no matching entries"
        LOG.info("ContextPlay %s · %s · %s · dropped=%d · run %s", recording.framework, status,
                    summary, recording.dropped, recording.run_id)


if __name__ == "__main__":
    main()
