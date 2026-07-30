"""The retrieval router: a cost gate in front of the expensive path.

Most RAG services embed every incoming query and run a vector search, whatever
the query is. That is wasteful in a way that shows up on the bill: "hi", "what
can you do?", and "ERR_CONN_REFUSED" do not need a 384-dimensional nearest
neighbour search, and two of them do not need retrieval at all.

Each query is sorted into one of three classes:

    no_retrieval    Conversational or meta. No index touched, nothing embedded.
    lexical_only    The query is dominated by rare literal tokens -- an error
                    code, an identifier, a quoted phrase, a version string.
                    Full-text search is both cheaper and *better* here:
                    embeddings blur exact tokens, which is the opposite of what
                    a user searching for `ERR_CONN_REFUSED` wants. Nothing is
                    embedded.
    hybrid          Everything else. Embed the query, run vector and full-text
                    search, fuse with reciprocal rank fusion.

The rules are deterministic string inspection -- no model, no network, no
latency. Classifying with an LLM would cost more than the embedding it avoids.

Every decision is written to `usage_events`, including the tokens that were not
embedded, so `GET /v1/usage` can show what the gate is actually worth rather
than asserting it.

The rules are heuristics and will misclassify. The failure is bounded in one
direction by design: a query wrongly sent to `lexical_only` returns worse
results, a query wrongly sent to `hybrid` costs a fraction of a cent. Neither
can return another tenant's rows, because routing happens above the database
and the database does not care which arm asked.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from .chunking import estimate_tokens

NO_RETRIEVAL = "no_retrieval"
LEXICAL_ONLY = "lexical_only"
HYBRID = "hybrid"


class QueryClass(StrEnum):
    NO_RETRIEVAL = NO_RETRIEVAL
    LEXICAL_ONLY = LEXICAL_ONLY
    HYBRID = HYBRID


@dataclass(frozen=True)
class RouteDecision:
    query_class: QueryClass
    reason: str

    @property
    def embeds_query(self) -> bool:
        return self.query_class is QueryClass.HYBRID

    @property
    def uses_lexical(self) -> bool:
        return self.query_class in (QueryClass.LEXICAL_ONLY, QueryClass.HYBRID)

    @property
    def uses_retrieval(self) -> bool:
        return self.query_class is not QueryClass.NO_RETRIEVAL


_WORD_RE = re.compile(r"[\w'-]+")

# Openers and meta-questions that are about the assistant, not the corpus.
_CHITCHAT = {
    "hi", "hello", "hey", "yo", "thanks", "thank", "thankyou", "ok", "okay",
    "cool", "nice", "bye", "goodbye", "morning", "afternoon", "evening",
    "sup", "greetings", "please", "test", "ping",
}
_META_PHRASES = (
    "who are you",
    "what are you",
    "what can you do",
    "what do you do",
    "how do you work",
    "are you a bot",
    "are you an ai",
    "what is your name",
    "help me",
)

# Tokens that survive a full-text index intact but that an embedding model
# smears into its nearest lexical neighbours.
_IDENTIFIER_RE = re.compile(
    r"""
      \b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b     # ERR_CONN_REFUSED, HTTP_502
    | \b[a-z]+(?:_[a-z0-9]+)+\b             # snake_case_identifier
    | \b[a-z]+(?:[A-Z][a-z0-9]+)+\b         # camelCaseIdentifier
    | \b[\w.-]+\.(?:py|sql|ts|js|go|rs|java|yaml|yml|json|toml|md|log)\b
    | \bv?\d+\.\d+(?:\.\d+)?\b              # 1.2.3, v0.5
    | \b[0-9a-f]{7,40}\b                    # commit sha
    | \b(?:[45]\d{2})\b                     # HTTP status codes
    | \berror\s+code\b
    """,
    re.VERBOSE,
)
_QUOTED_RE = re.compile(r'"[^"]{2,}"|“[^”]{2,}”')

# Words that carry no retrieval signal on their own.
_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "do", "does", "did", "of", "to", "in", "on", "for", "with", "and", "or",
    "as", "at", "by", "from", "it", "its", "this", "that", "these", "those",
    "i", "you", "we", "they", "me", "my", "your", "our", "their",
    "what", "which", "who", "whom", "how", "why", "when", "where",
    "can", "could", "should", "would", "will", "shall", "may", "might",
    "please", "just", "about", "there", "here", "any", "some",
}

# Below this, a query is too thin to justify a dense search: there is not
# enough context for a semantic match to beat an exact one.
_MIN_CONTENT_WORDS_FOR_HYBRID = 3


def _content_words(query: str) -> list[str]:
    return [
        w for w in (t.lower() for t in _WORD_RE.findall(query))
        if w not in _STOPWORDS
    ]


def classify(query: str) -> RouteDecision:
    text = query.strip()
    if not text:
        return RouteDecision(
            QueryClass.NO_RETRIEVAL, "empty query"
        )

    lowered = text.lower()
    words = [t.lower() for t in _WORD_RE.findall(text)]
    content = _content_words(text)

    # --- no_retrieval ----------------------------------------------------
    if not words:
        return RouteDecision(
            QueryClass.NO_RETRIEVAL, "no word characters in query"
        )

    if not content:
        return RouteDecision(
            QueryClass.NO_RETRIEVAL, "query contains only stopwords"
        )

    # Stopwords are permitted alongside the greeting so that "hello there" and
    # "thanks a lot" classify the same way "hello" does.
    if all(w in _CHITCHAT or w in _STOPWORDS for w in words):
        return RouteDecision(
            QueryClass.NO_RETRIEVAL, "greeting or acknowledgement only"
        )

    if any(phrase in lowered for phrase in _META_PHRASES) and len(words) <= 8:
        return RouteDecision(
            QueryClass.NO_RETRIEVAL,
            "question about the assistant rather than the corpus",
        )

    # --- lexical_only ----------------------------------------------------
    if _QUOTED_RE.search(text):
        return RouteDecision(
            QueryClass.LEXICAL_ONLY,
            "quoted phrase implies the user wants an exact match",
        )

    if _IDENTIFIER_RE.search(text):
        return RouteDecision(
            QueryClass.LEXICAL_ONLY,
            "contains an identifier, code or version literal that full-text "
            "search matches exactly and embeddings blur",
        )

    if len(content) < _MIN_CONTENT_WORDS_FOR_HYBRID:
        return RouteDecision(
            QueryClass.LEXICAL_ONLY,
            f"only {len(content)} content word(s); too little context for a "
            "dense search to beat an exact one",
        )

    # --- hybrid ----------------------------------------------------------
    return RouteDecision(
        QueryClass.HYBRID,
        "natural-language query with enough context to warrant dense "
        "retrieval fused with full-text",
    )


def embed_tokens_for(decision: RouteDecision, query: str) -> tuple[int, int]:
    """Return `(tokens_embedded, tokens_saved)` for one routed query.

    A pipeline with no router embeds every query, so the counterfactual cost is
    the whole query either way; the router turns it into spend or savings.
    """
    total = estimate_tokens(query)
    if decision.embeds_query:
        return total, 0
    return 0, total
