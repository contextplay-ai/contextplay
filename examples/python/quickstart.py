"""Use ContextPlay directly. Run with python -m examples.python.quickstart."""

from copy import deepcopy
import logging
from pathlib import Path
from typing import Any

import yaml

from contextplay import Edit, Experiment
from contextplay.experiment import Invoke
from examples.shared import Exhibit


def main() -> None:
    """Edit only the second prompt and replay it both before and after a workflow."""
    config = Exhibit.model_validate(yaml.safe_load(Path(__file__).with_name("config.yaml").read_text()))
    release = {"research": {"prefix": ""}, "answer": {"prefix": config.prefix}}

    def render(step: str, recipe: dict[str, str], text: str) -> dict[str, str]:
        return {"instruction": recipe["prefix"], "text": text}

    def infer(step: str, request: dict[str, str]) -> str:
        # An offline provider makes the effect of the edit easy to see.
        return request["instruction"] + request["text"]

    def workflow(entry: str, invoke: Invoke) -> str:
        fact = invoke("research", entry)
        return invoke("answer", fact)

    lab = Experiment(release, render, infer, workflow)
    edit = Edit("answer", "prefix", config.draft)

    # 1. You already know the answer's input. No previous run is required.
    explicit = {"step": "answer", "inputs": config.fact}
    first = lab.run("prompt", edit, snapshot=explicit)["candidate"]

    # 2. Reuse the edit and explicitly request a comparison.
    pair = lab.run("workflow", edit, entry=config.fact, compare=True)
    baseline = pair["baseline"]
    candidate = pair["candidate"]

    # 3. A saved baseline call also carries a request and release digest.
    # ContextPlay verifies the original request before applying the new edit.
    saved: dict[str, Any] = baseline["calls"][-1]
    replay = lab.run("prompt", edit, snapshot=saved)["candidate"]
    assert [call["step"] for call in first["calls"]] == ["answer"]
    assert [call["step"] for call in candidate["calls"]] == ["research", "answer"]
    assert first["calls"][0]["request"] == candidate["calls"][-1]["request"] == replay["calls"][0]["request"]
    assert lab.release == release
    logging.info("Released answer    %s", baseline["result"])
    logging.info("One prompt         %s", first["result"])
    logging.info("Full workflow      %s", candidate["result"])
    logging.info("Saved input        %s", replay["result"])

    changed = deepcopy(saved)
    changed["inputs"] += " unapproved change"
    try:
        lab.run("prompt", edit, snapshot=changed)
    except ValueError as error:
        if "cannot be reconstructed" not in str(error):
            raise
        logging.info("Changed input      rejected before inference")
    else:
        raise RuntimeError("A mismatched saved call was accepted")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    main()
