"""CLI and optional local API. Each demonstration runs in a disposable process."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any, Iterator, Literal

from pydantic import BaseModel, ConfigDict

from examples.shared import LESSONS, ROOT, TRACKS, Scope, execute


class Request(BaseModel):
    """Fixed lesson choices. File paths, endpoints and credentials are never API inputs."""

    model_config = ConfigDict(extra="forbid", strict=True)
    lesson: Literal["prompt", "chain", "tools", "team"]
    scope: Scope = "workflow"
    compare: bool = False


@contextmanager
def isolated() -> Iterator[None]:
    """Use a fresh home for native caches and reject outbound socket attempts."""
    original = Path.cwd()
    with TemporaryDirectory(prefix="museum-") as folder:
        home = Path(folder)
        # Keep the CLI as narrow as the HTTP worker. This process exits after one lesson.
        for key in tuple(os.environ):
            if key not in {"PATH", "PYTHONPATH", "SYSTEMROOT"}:
                del os.environ[key]
        os.environ.update(HOME=folder, CREWAI_STORAGE_DIR=str(home / "crew"), OTEL_SDK_DISABLED="true",
                          CREWAI_DISABLE_TELEMETRY="true", CREWAI_TRACING_ENABLED="false",
                          LANGCHAIN_TRACING_V2="false", LANGSMITH_TRACING="false", XDG_CACHE_HOME=folder)

        def offline(event: str, args: tuple[Any, ...]) -> None:
            if event in {"socket.connect", "socket.sendto", "socket.getaddrinfo"}:
                raise PermissionError("The lesson runs offline")

        # CLI worker only. This hook lasts for the lifetime of this short process.
        sys.addaudithook(offline)
        try:
            os.chdir(home)
            yield
        finally:
            os.chdir(original)


def main(track: str) -> None:
    """Run the selected lesson from the repository root."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lesson", choices=LESSONS)
    parser.add_argument("--scope", choices=("prompt", "workflow"), default="workflow")
    parser.add_argument("--compare", action="store_true")
    args = parser.parse_args()
    with isolated():
        result = execute(track, args.lesson, args.scope, compare=args.compare)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(message)s", force=True)
    logging.info("%s", json.dumps(result, ensure_ascii=False, sort_keys=True))


def application(track: str) -> Any:
    """Create an optional FastAPI app that accepts only predefined fixture runs."""
    from fastapi import FastAPI, HTTPException

    if track not in TRACKS:
        raise ValueError("Unknown framework")
    app = FastAPI(title=f"ContextPlay museum · {track}")

    @app.post("/execute")
    def run(request: Request) -> dict[str, Any]:
        """Return the offline lesson report from a new process."""
        command = [sys.executable, "-m", f"examples.{track}.api", request.lesson, "--scope", request.scope]
        if request.compare:
            command.append("--compare")
        env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH", "SYSTEMROOT") if k in os.environ}
        try:
            child = subprocess.run(command, cwd=ROOT.parent, capture_output=True, text=True, timeout=60,
                                   env=env, check=True)
            return json.loads(child.stdout.strip().splitlines()[-1])
        except (subprocess.SubprocessError, OSError, ValueError, IndexError) as exc:
            raise HTTPException(500, "Run the lesson from the CLI to check its installation.") from exc

    return app
