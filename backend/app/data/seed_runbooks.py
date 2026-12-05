"""Seed organizational runbooks and post-mortems into PostgreSQL + pgvector.

Seeding is idempotent by document title: running ``python -m app.data.seed_runbooks``
inserts only missing runbooks, chunking each document via ``chunk_text`` before
embedding. Pass ``--reseed`` to rebuild all chunks (useful when sweeping
``CHUNK_SIZE`` / ``CHUNK_OVERLAP``).
"""

from __future__ import annotations

import argparse

from app.config import settings
from app.services.vector_store import vector_store

RUNBOOKS_DATA: list[dict[str, str]] = [
    {
        "title": "Runbook: Checkout Service NullPointer & Auth Failure Triage",
        "service": "checkout-service",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: Spike in HTTP 500 errors immediately after deployments on /api/v1/checkout. "
            "Stack trace points to TenantInterceptor.preHandle or OrderController.process throwing "
            "NullPointerException because 'session' is null or X-Tenant-ID context was dropped. "
            "Action Plan: "
            "1. Check if incoming requests carry X-Tenant-ID headers and inspect rollout diff. "
            "2. If regression occurred post-deploy, immediately execute rollback command: "
            "'helm rollback checkout-service-prod'. "
            "3. Verify recovery with 'kubectl rollout status deployment/checkout-service -n production'. "
            "4. Notify #incident-checkout on Slack and capture heap/trace logs before closing."
        ),
    },
    {
        "title": "Runbook: HikariCP Connection Pool Exhaustion on Postgres Services",
        "service": "users-service",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: Microservice fails readiness checks and logs 'HikariPool-1 - Connection is not "
            "available, request timed out after 30000ms' or 'FATAL: remaining connection slots are "
            "reserved for non-replication superuser connections'. Active connections equal max_connections. "
            "Remediation: "
            "1. Inspect active database queries: "
            "'SELECT pid, query, state, age(clock_timestamp(), query_start) FROM pg_stat_activity WHERE state != ''idle'';' "
            "2. Terminate hung or leaked transactions holding pool slots if safe. "
            "3. Restart hung application worker pods via 'kubectl rollout restart deployment/users-service -n production' "
            "to release leaked HikariCP connections, then raise pool leakDetectionThreshold."
        ),
    },
    {
        "title": "Post-Mortem: Q3 Stripe Gateway Latency Outage",
        "service": "payment-gateway-proxy",
        "doc_type": "PAST_POSTMORTEM",
        "content": (
            "Historical Incident Report (INC-4029): Upstream Stripe payment gateway (api.stripe.com/v1/charges) "
            "suffered regional degradation, causing outbound request latency to spike from 200ms to 9000ms "
            "and triggering ClientRequestTimeoutException / SocketTimeoutException. "
            "Root Cause: High upstream Stripe latency exhausted worker threads before circuit breaker opened. "
            "Resolution: Force circuit breaker OPEN or verify HALF_OPEN threshold via "
            "'curl -X POST http://payment-gateway-proxy:8080/actuator/circuitbreakers/stripe/open', "
            "enable graceful fallback response, and check https://status.stripe.com."
        ),
    },
    {
        "title": "Runbook: PgBouncer Max Client Connections Saturation",
        "service": "billing-db-proxy",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: Services behind PgBouncer receive 'ERROR: no more connections allowed (max_client_conn)' "
            "or 'server_login_retry' errors while PostgreSQL backend CPU and max_connections remain low. "
            "Unlike HikariCP app-side leaks, the bottleneck is PgBouncer's client connection ceiling or "
            "session-pooling mode holding idle connections. "
            "Remediation: "
            "1. Connect to PgBouncer admin console: 'psql -p 6432 -U pgbouncer pgbouncer -c \"SHOW POOLS; SHOW STATS;\"'. "
            "2. Switch pool_mode to transaction pooling if session mode is exhausting client slots. "
            "3. Reload PgBouncer config after raising max_client_conn: 'kubectl exec -it deploy/pgbouncer -- pgbouncer -R /etc/pgbouncer/pgbouncer.ini'."
        ),
    },
    {
        "title": "Runbook: PostgreSQL Unindexed Query & Row Lock Contention",
        "service": "orders-db",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: P99 query latency spikes above 5000ms with PostgreSQL logs showing "
            "'canceling statement due to statement timeout' and 'process waiting for ShareLock on transaction'. "
            "Connection pool is not necessarily at 100%, but sequential scans on large tables block writers. "
            "Remediation: "
            "1. Inspect blocked queries: "
            "'SELECT pid, pg_blocking_pids(pid), wait_event_type, query FROM pg_stat_activity WHERE cardinality(pg_blocking_pids(pid)) > 0;' "
            "2. Cancel the blocking long-running query with 'SELECT pg_cancel_backend(<pid>);'. "
            "3. Create the missing index concurrently: 'CREATE INDEX CONCURRENTLY idx_orders_tenant_created ON orders(tenant_id, created_at);'."
        ),
    },
    {
        "title": "Runbook: Kafka Consumer Group Rebalance Storm & Partition Lag",
        "service": "order-pipeline",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: Consumer lag grows rapidly while logs repeat 'CommitFailedException: Consumer group "
            "rebalance in progress', 'OffsetCommitTimeout', or 'Revoking previously assigned partitions'. "
            "Cause: Message processing duration exceeds max.poll.interval.ms, kicking consumers out of the "
            "group and triggering continuous rebalance loops. "
            "Remediation: "
            "1. Check consumer lag and group state: 'kafka-consumer-groups.sh --bootstrap-server kafka:9092 --describe --group order-pipeline-cg'. "
            "2. Reduce max.poll.records and increase max.poll.interval.ms to 600000ms in ConfigMap. "
            "3. Scale consumer replicas to match partition count using 'kubectl scale deployment/order-pipeline --replicas=6 -n production'."
        ),
    },
    {
        "title": "Runbook: Kubernetes Pod OOMKilled CrashLoopBackOff",
        "service": "analytics-worker",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: Pods restart repeatedly with Exit Code 137, Kubernetes event 'Reason: OOMKilled', "
            "and status CrashLoopBackOff. Container memory usage hits 100% of cgroup memory limit right before kill. "
            "Remediation: "
            "1. Confirm OOMKill reason: 'kubectl describe pod -l app=analytics-worker -n production | grep -A 5 \"Last State\"'. "
            "2. Capture memory profile or reduce batch ingestion concurrency via environment variable BATCH_SIZE. "
            "3. Patch deployment memory limit as immediate mitigation: "
            "'kubectl set resources deployment/analytics-worker -n production --limits=memory=4Gi --requests=memory=2Gi'."
        ),
    },
    {
        "title": "Runbook: JVM Full GC Stop-The-World Pause Degradation",
        "service": "search-indexer",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: Service does NOT crash or OOMKill (pod_restart_count is 0), but P99 latency spikes "
            "periodically above 8000ms with GC logs showing 'Pause Full (Allocation Failure) 4200ms' and "
            "old-gen heap occupancy pinned above 92%. "
            "Remediation: "
            "1. Inspect live heap histogram: 'kubectl exec deploy/search-indexer -- jmap -histo:live 1 | head -n 30'. "
            "2. Drain traffic from affected pod and trigger a rolling restart to clear fragmented old-gen heap. "
            "3. Tune G1GC flags (-XX:MaxGCPauseMillis=200 -XX:InitiatingHeapOccupancyPercent=35) and cap in-memory cache size."
        ),
    },
    {
        "title": "Runbook: Redis Memory Eviction & Cache Stampede",
        "service": "catalog-cache",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: Redis logs 'OOM command not allowed when used memory > maxmemory' or evicted_keys_per_sec "
            "spikes sharply, dropping cache hit rate below 25% and hammering the downstream primary database. "
            "Remediation: "
            "1. Inspect Redis memory and eviction stats: 'redis-cli -h catalog-redis INFO memory' and 'redis-cli --bigkeys'. "
            "2. Enable request coalescing / singleflight locking on catalog-service to stop the cache stampede. "
            "3. Increase Redis maxmemory or flush non-critical ephemeral keys with TTL jitter to prevent synchronized expiry."
        ),
    },
    {
        "title": "Runbook: CoreDNS Intermittent Lookup Timeouts in Kubernetes",
        "service": "api-gateway",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: Internal service-to-service HTTP/gRPC calls fail intermittently with 'i/o timeout' "
            "on UDP port 53, 'UnknownHostException', or 'Temporary failure in name resolution', while "
            "CoreDNS pods show elevated CPU or conntrack table exhaustion (nf_conntrack: table full). "
            "Remediation: "
            "1. Check CoreDNS pod health and logs: 'kubectl logs -n kube-system -l k8s-app=kube-dns --tail=100'. "
            "2. Scale CoreDNS replicas immediately: 'kubectl scale deployment/coredns -n kube-system --replicas=4'. "
            "3. Enable NodeLocal DNSCache and set ndots:2 in pod dnsConfig to cut redundant search-domain queries."
        ),
    },
    {
        "title": "Runbook: Internal gRPC Deadline Exceeded & Thread Pool Starvation",
        "service": "inventory-grpc",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: Upstream microservices log 'StatusRuntimeException: DEADLINE_EXCEEDED: deadline exceeded "
            "after 1500ms' calling internal inventory-grpc service (no external Stripe/third-party endpoint involved). "
            "gRPC executor active threads reach 100% with queued RPCs climbing. "
            "Remediation: "
            "1. Inspect gRPC thread pool saturation metrics and active RPC counts on inventory-grpc. "
            "2. Scale horizontal replicas: 'kubectl scale deployment/inventory-grpc --replicas=8 -n production'. "
            "3. Shed non-critical bulk sync RPCs and enforce retry budgets to prevent retry storms."
        ),
    },
    {
        "title": "Runbook: TLS Certificate Expiration on Ingress Gateway",
        "service": "edge-ingress",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: Clients receive 'SSLHandshakeException: PKIX path validation failed', "
            "'x509: certificate has expired or is not yet valid', or abrupt HTTP 0/TLS handshake failures "
            "across all routes behind edge-ingress. cert-manager logs failed ACME DNS-01 challenge. "
            "Remediation: "
            "1. Inspect certificate expiry: 'kubectl get certificate -A' and 'kubectl describe certificaterequest -n ingress'. "
            "2. Force renewal via cert-manager: 'cmctl renew edge-tls-cert -n ingress'. "
            "3. Verify renewed chain with 'openssl s_client -connect api.zero500.io:443 -servername api.zero500.io'."
        ),
    },
    {
        "title": "Runbook: Auth Service JWT Signing Key Rotation Mismatch",
        "service": "auth-service",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: Sudden spike in HTTP 401 Unauthorized across multiple downstream APIs with logs showing "
            "'InvalidSignatureException: kid=key-2026-10 not found in JWKS cache' after a key rotation job. "
            "Unlike HTTP 500 NullPointer regressions, requests fail cryptographic token verification with 401. "
            "Remediation: "
            "1. Verify active JWKS endpoint contains both previous and new key IDs: 'curl -s https://auth.internal/.well-known/jwks.json'. "
            "2. Restore the previous public key into the dual-key JWKS set so in-flight tokens validate during TTL overlap. "
            "3. Flush downstream JWKS caches or trigger rolling reload of api-gateway."
        ),
    },
    {
        "title": "Runbook: Object Storage S3 503 SlowDown & Rate Limit Throttling",
        "service": "media-pipeline",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: Upload and export workers fail with 'HTTP 503 SlowDown: Please reduce your request rate' "
            "or '429 TooManyRequests' against object storage prefixes during batch export jobs. "
            "Remediation: "
            "1. Throttle concurrent batch workers via 'kubectl set env deployment/media-pipeline MAX_UPLOAD_CONCURRENCY=8 -n production'. "
            "2. Enable exponential backoff with full jitter on S3 client retries. "
            "3. Distribute object keys across hashed prefixes to eliminate hot-partition throttling."
        ),
    },
    {
        "title": "Runbook: Node Disk Inode Exhaustion & Write Failures",
        "service": "log-shipper",
        "doc_type": "RUNBOOK",
        "content": (
            "Symptoms: Services fail to write temporary files or WAL segments with 'OSError: [Errno 28] No space "
            "left on device' even though 'df -h' shows plenty of free gigabytes; 'df -i' shows 100% IUse%. "
            "Remediation: "
            "1. Confirm inode exhaustion: 'df -i /var/lib/containerd /tmp'. "
            "2. Locate directories with millions of orphaned small files: 'find /tmp -xdev -printf \"%h\\n\" | sort | uniq -c | sort -rn | head -n 10'. "
            "3. Clean orphaned temp/spool files safely and enable logrotate + tmpwatch cron policy."
        ),
    },
    {
        "title": "Post-Mortem: Bad ConfigMap Environment Variable Breaking Canary Rollout",
        "service": "pricing-service",
        "doc_type": "PAST_POSTMORTEM",
        "content": (
            "Historical Incident Report (INC-4410): Canary pods entered immediate startup failure after a "
            "ConfigMap update introduced an unparsed string 'false ' / malformed URI for PRICING_RULES_URL, "
            "causing 'ConfigurationValidationError: Invalid URL scheme' on boot. "
            "Resolution: Revert the ConfigMap revision and abort canary rollout via "
            "'kubectl argo rollouts abort pricing-service -n production' and 'helm rollback pricing-service-prod'. "
            "Long-term fix: Add schema validation in CI before applying Kubernetes ConfigMaps."
        ),
    },
]


def seed(*, reseed: bool = False, chunk_size: int | None = None, overlap: int | None = None) -> int:
    """Seed runbooks into PostgreSQL + pgvector using deterministic text chunking.

    Returns the number of runbook documents newly indexed.
    """
    print("Connecting to DB and initializing schema...")
    vector_store.init_db(recreate_runbooks_if_dim_mismatch=reseed)

    with vector_store.get_connection() as conn, conn.cursor() as cur:
        if reseed:
            print("Reseed requested: truncating existing runbooks table...")
            cur.execute("TRUNCATE TABLE runbooks RESTART IDENTITY;")
            conn.commit()
            existing_titles: set[str] = set()
        else:
            cur.execute("SELECT DISTINCT title FROM runbooks;")
            existing_titles = {row[0] for row in cur.fetchall()}

    indexed_docs = 0
    eff_size = chunk_size or settings.CHUNK_SIZE
    eff_overlap = overlap if overlap is not None else settings.CHUNK_OVERLAP

    for doc in RUNBOOKS_DATA:
        if doc["title"] in existing_titles:
            continue
        print(f"Chunking & embedding ({eff_size}/{eff_overlap}): {doc['title']}...")
        vector_store.add_runbook(
            title=doc["title"],
            service=doc["service"],
            doc_type=doc["doc_type"],
            content=doc["content"],
            chunk_size=eff_size,
            overlap=eff_overlap,
        )
        indexed_docs += 1

    print(
        f"Seeding complete: {indexed_docs} new runbook(s) indexed "
        f"({len(RUNBOOKS_DATA)} total in catalog)."
    )
    return indexed_docs


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Seed Zero500 SRE runbooks into pgvector.")
    parser.add_argument(
        "--reseed",
        action="store_true",
        help="Clear existing runbooks and re-embed all chunks.",
    )
    parser.add_argument("--chunk-size", type=int, default=None, help="Override CHUNK_SIZE.")
    parser.add_argument("--overlap", type=int, default=None, help="Override CHUNK_OVERLAP.")
    args = parser.parse_args()
    seed(reseed=args.reseed, chunk_size=args.chunk_size, overlap=args.overlap)
