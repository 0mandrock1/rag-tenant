"""Answer generation.

The service has to produce an answer without necessarily having an LLM behind
it, so generation sits behind a protocol with a deterministic default.

`EchoGenerator` does not pretend to be a model. It states what was retrieved
and quotes it with citations. That makes the whole service testable end to end
with no API key, no network, and no non-determinism -- the isolation suite can
assert on exact answer text, which matters, because "tenant A's answer must not
contain tenant B's content" is only checkable if the answer is a function of
the retrieved rows and nothing else.

`AnthropicGenerator` is constructed only when a key is configured. There is no
partially-initialised client, no lazy retry, and no code path where a missing
key turns into a runtime error halfway through a request.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from .config import Settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Citation:
    index: int
    document_external_id: str
    document_title: str
    chunk_ordinal: int
    content: str
    score: float


@runtime_checkable
class Generator(Protocol):
    name: str

    def generate(self, query: str, citations: list[Citation]) -> str: ...


class EchoGenerator:
    """Deterministic, offline, and honest about being extractive."""

    name = "echo"

    def generate(self, query: str, citations: list[Citation]) -> str:
        if not citations:
            return (
                "No indexed content matched this query. "
                "Answering without retrieved context is out of scope for the "
                "stub generator."
            )
        lines = [f"Answering '{query}' from {len(citations)} retrieved passage(s):"]
        for citation in citations:
            snippet = " ".join(citation.content.split())
            if len(snippet) > 400:
                snippet = snippet[:397] + "..."
            lines.append(
                f"[{citation.index}] {citation.document_title or citation.document_external_id}"
                f" (chunk {citation.chunk_ordinal}): {snippet}"
            )
        return "\n".join(lines)


_PROMPT = """You are answering a question using only the passages supplied.
If the passages do not contain the answer, say so. Cite passages by their
bracketed number.

Question: {query}

Passages:
{passages}
"""


class AnthropicGenerator:
    """Grounded generation via the Anthropic API."""

    name = "anthropic"

    def __init__(self, api_key: str, model: str) -> None:
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "ANTHROPIC_API_KEY is set but the `anthropic` package is not "
                "installed. Run `pip install anthropic` or unset the key to "
                "fall back to EchoGenerator."
            ) from exc
        self._client = anthropic.Anthropic(api_key=api_key)
        self._model = model

    def generate(self, query: str, citations: list[Citation]) -> str:
        if not citations:
            return "No indexed content matched this query."
        passages = "\n\n".join(
            f"[{c.index}] {c.document_title or c.document_external_id}"
            f" (chunk {c.chunk_ordinal})\n{c.content}"
            for c in citations
        )
        message = self._client.messages.create(
            model=self._model,
            max_tokens=1024,
            messages=[
                {
                    "role": "user",
                    "content": _PROMPT.format(query=query, passages=passages),
                }
            ],
        )
        return "".join(
            block.text for block in message.content if block.type == "text"
        )


def build_generator(settings: Settings) -> Generator:
    if settings.anthropic_api_key:
        log.info("using AnthropicGenerator (model=%s)", settings.anthropic_model)
        return AnthropicGenerator(
            settings.anthropic_api_key, settings.anthropic_model
        )
    log.info("no ANTHROPIC_API_KEY configured; using EchoGenerator")
    return EchoGenerator()
