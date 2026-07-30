"""Provision a tenant and a synthetic corpus for the load test.

Prints the API key on stdout so it can be captured directly:

    KEY=$(python loadtest/seed.py --url http://127.0.0.1:8080)
    locust -f loadtest/locustfile.py --headless --users 20 \
        --spawn-rate 5 --run-time 60s --host http://127.0.0.1:8080 \
        --api-key "$KEY"

The tenant is given a very large quota. The router's cost gate is worth
measuring, but the rate limiter is not: a benchmark that spends half its run
returning 429 measures the quota constant, not the service.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import urllib.request

TOPICS = {
    "incident-response": (
        "severity one incident escalation on-call engineer paging service "
        "owner postmortem blameless review mitigation rollback"
    ),
    "expenses": (
        "expense reimbursement contractors purchase order approval finance "
        "policy per diem travel receipts"
    ),
    "churn": (
        "quarterly report customer churn drivers pricing onboarding friction "
        "retention cohort analysis renewal"
    ),
    "failover": (
        "regional failover primary standby cluster replication lag promotion "
        "runbook disaster recovery drill"
    ),
    "security": (
        "vendor security questionnaire review evidence access control least "
        "privilege audit logging"
    ),
    "onboarding": (
        "new staff onboarding handbook laptop provisioning accounts training "
        "buddy first week checklist"
    ),
    "billing": (
        "invoice generation dunning payment retry ERR_CONN_REFUSED gateway "
        "timeout reconciliation"
    ),
    "api": (
        "connect_timeout retry backoff idempotency key rate limit pagination "
        "cursor versioning deprecation"
    ),
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--slug", default="loadtest")
    parser.add_argument("--documents-per-topic", type=int, default=3)
    parser.add_argument("--words", type=int, default=400)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    from rag_tenant.db import admin_connection
    from rag_tenant.security import generate_api_key

    full_key, prefix, key_hash = generate_api_key()
    with admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM tenants WHERE slug = %s", (args.slug,))
            cur.execute(
                "INSERT INTO tenants (slug, name, quota_requests_per_window,"
                " quota_embed_tokens_per_window) VALUES (%s, %s, %s, %s)"
                " RETURNING tenant_id",
                (args.slug, args.slug, 10_000_000, 1_000_000_000),
            )
            (tenant_id,) = cur.fetchone()
            cur.execute(
                "INSERT INTO api_keys (tenant_id, key_hash, key_prefix, name)"
                " VALUES (%s, %s, %s, %s)",
                (tenant_id, key_hash, prefix, "loadtest"),
            )
    print(f"tenant {args.slug} -> {tenant_id}", file=sys.stderr)

    rng = random.Random(args.seed)
    indexed = 0
    for topic, seed_words in TOPICS.items():
        words = seed_words.split()
        for i in range(args.documents_per_topic):
            body = " ".join(rng.choice(words) for _ in range(args.words))
            payload = json.dumps(
                {
                    "external_id": f"{topic}-{i}",
                    "title": topic,
                    "content": f"{seed_words}. {body}",
                }
            ).encode()
            request = urllib.request.Request(
                f"{args.url}/v1/documents",
                data=payload,
                method="POST",
                headers={
                    "Authorization": f"Bearer {full_key}",
                    "Content-Type": "application/json",
                },
            )
            with urllib.request.urlopen(request, timeout=300) as response:
                if response.status != 201:
                    raise RuntimeError(f"ingest failed: HTTP {response.status}")
            indexed += 1

    print(f"indexed {indexed} documents", file=sys.stderr)
    print(full_key)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
