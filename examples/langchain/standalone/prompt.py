"""Draft a reminder for the North Pier low-tide survey."""

import logging

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.prompts import ChatPromptTemplate
from langsmith import tracing_context


def run() -> str:
    """Render the prompt and return the model's reminder."""
    model = FakeListChatModel(responses=["Check the tide board before opening North Pier."])
    prompt = ChatPromptTemplate.from_template("Draft a reminder for {station}.")
    return (prompt | model).invoke({"station": "North Pier"}).text


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with tracing_context(enabled=False):
        logging.info("%s", run())
