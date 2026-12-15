"""Extract a survey time and turn it into a gate instruction."""

import logging
import re
from collections.abc import Callable
from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import BaseMessage
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langsmith import tracing_context


def extract(entry: str) -> str:
    """Read the 24-hour time from a tide board entry."""
    reading = re.fullmatch(r"[^:\n]+ low tide: ((?:[01][0-9]|2[0-3]):[0-5][0-9])\.", entry)
    if reading is None:
        raise ValueError("Expected a tide board entry such as 'North Pier low tide: 06:40.'")
    return reading.group(1)


def write(text: str, instruction: str = "Open the survey gate") -> str:
    """Turn the extracted time into a gate instruction."""
    return f"{instruction} at {text}."


class OfflineModel(FakeListChatModel):
    """Run one local provider inside a native chat model call."""

    provider: Callable[[str], str]

    def _call(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> str:
        return self.provider(messages[-1].text)


def run(entry: str = "North Pier low tide: 06:40.") -> str:
    """Pass the first model's text into the second prompt in an LCEL chain."""
    reader = OfflineModel(responses=[], provider=extract)
    writer = OfflineModel(responses=[], provider=write)
    extract_prompt = ChatPromptTemplate.from_messages([
        ("system", "Extract the low-tide time from the board."),
        ("user", "{board}"),
    ])
    instruct_prompt = ChatPromptTemplate.from_template("{time}")
    chain = extract_prompt | reader | StrOutputParser() | instruct_prompt | writer
    return chain.invoke({"board": entry}).text


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with tracing_context(enabled=False):
        logging.info("%s", run())
