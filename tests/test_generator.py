from __future__ import annotations

from rag_tenant.config import Settings
from rag_tenant.generator import Citation, EchoGenerator, Generator, build_generator


def _citation(index: int, text: str) -> Citation:
    return Citation(
        index=index,
        document_external_id=f"doc{index}",
        document_title=f"Document {index}",
        chunk_ordinal=0,
        content=text,
        score=0.5,
    )


def test_echo_generator_satisfies_the_protocol():
    assert isinstance(EchoGenerator(), Generator)


def test_echo_generator_is_deterministic():
    generator = EchoGenerator()
    citations = [_citation(1, "alpha content"), _citation(2, "beta content")]
    first = generator.generate("a question", citations)
    assert all(
        generator.generate("a question", citations) == first for _ in range(5)
    )


def test_echo_generator_output_is_a_function_of_its_citations_only():
    """The answer must not invent content, so isolation tests can assert on it."""
    generator = EchoGenerator()
    answer = generator.generate("q", [_citation(1, "the visible passage")])
    assert "the visible passage" in answer
    assert "invisible" not in answer


def test_echo_generator_says_so_when_nothing_was_retrieved():
    answer = EchoGenerator().generate("q", [])
    assert "No indexed content" in answer


def test_long_passages_are_truncated_rather_than_dropped():
    answer = EchoGenerator().generate("q", [_citation(1, "word " * 500)])
    assert "..." in answer
    assert len(answer) < 1000


def test_build_generator_defaults_to_echo_without_a_key():
    generator = build_generator(Settings(anthropic_api_key=""))
    assert isinstance(generator, EchoGenerator)
    assert generator.name == "echo"
