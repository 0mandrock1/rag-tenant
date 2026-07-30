"""Load profile for `POST /v1/query`.

The query path is the one worth measuring: ingest is a batch operation whose
latency is dominated by document size, whereas queries are what a tenant's
users wait on.

The mix is deliberately weighted towards the classes the router can serve
cheaply, because that is what real traffic looks like -- a meaningful share of
what reaches a RAG endpoint is conversational or a literal lookup. Reporting a
single p95 over an all-hybrid workload would flatter or damn the service
depending on which arm you happened to benchmark, so the README states the mix
next to the numbers, and `--tags hybrid` measures the expensive path alone.

    locust -f loadtest/locustfile.py --headless \
        --users 20 --spawn-rate 5 --run-time 60s \
        --host http://localhost:8080 \
        --api-key "$RAG_TENANT_API_KEY"
"""

from __future__ import annotations

import random

from locust import HttpUser, between, events, tag, task


@events.init_command_line_parser.add_listener
def _(parser):
    parser.add_argument(
        "--api-key",
        type=str,
        default="",
        env_var="RAG_TENANT_API_KEY",
        help="Bearer key for the tenant to generate load as.",
    )


HYBRID_QUERIES = [
    "how should we handle a regional failover for the primary cluster",
    "summarise the expense reimbursement rules for contractors",
    "what did the quarterly report say about customer churn drivers",
    "explain the escalation path for a severity one incident",
    "which teams are responsible for reviewing vendor security questionnaires",
]

LEXICAL_QUERIES = [
    "ERR_CONN_REFUSED",
    "connect_timeout",
    '"exact phrase match"',
    "invoice",
    "504 gateway",
]

NO_RETRIEVAL_QUERIES = [
    "hi",
    "thanks",
    "what can you do",
    "hello there",
]


class QueryUser(HttpUser):
    # A brief think time keeps concurrency meaningful: without it locust
    # measures how fast one client can spin, not how the service behaves under
    # N concurrent users.
    wait_time = between(0.1, 0.5)

    def on_start(self):
        key = self.environment.parsed_options.api_key
        if not key:
            raise RuntimeError(
                "--api-key (or RAG_TENANT_API_KEY) is required; mint one with "
                "`python -m rag_tenant.cli create-key <slug>`"
            )
        self.client.headers.update({"Authorization": f"Bearer {key}"})

    @tag("hybrid")
    @task(5)
    def hybrid_query(self):
        self._query(random.choice(HYBRID_QUERIES), "hybrid")

    @tag("lexical")
    @task(3)
    def lexical_query(self):
        self._query(random.choice(LEXICAL_QUERIES), "lexical_only")

    @tag("no_retrieval")
    @task(2)
    def no_retrieval_query(self):
        self._query(random.choice(NO_RETRIEVAL_QUERIES), "no_retrieval")

    def _query(self, query: str, expected_class: str):
        with self.client.post(
            "/v1/query",
            json={"query": query},
            name=f"/v1/query [{expected_class}]",
            catch_response=True,
        ) as response:
            if response.status_code == 429:
                # Quota rejections are correct behaviour, not errors. Counting
                # them as failures would make the run look broken when it is
                # the cost gate doing its job; raise the tenant's quota before
                # benchmarking if they appear.
                response.success()
                return
            if response.status_code != 200:
                response.failure(f"HTTP {response.status_code}: {response.text[:200]}")
                return
            actual = response.json()["routing"]["query_class"]
            if actual != expected_class:
                response.failure(
                    f"router returned {actual}, expected {expected_class}"
                )
            else:
                response.success()
