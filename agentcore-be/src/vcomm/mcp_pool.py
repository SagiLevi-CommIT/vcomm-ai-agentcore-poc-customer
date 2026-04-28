"""Per-tenant multi-worker MCP subprocess pool.

Each tenant gets a bucket of MCP workers (MCPClient instances), each
backed by its own stdio subprocess with ``TENANT_ID_DEFAULT`` set in the
environment. Workers are created lazily on demand and reused across
requests via a checkout/checkin context manager.

Pool sizing parameters are loaded from Secrets Manager
(``vcomm/app-config`` -> ``mcp_pool``).

Concurrency safety: a ``threading.Semaphore`` per bucket caps the number
of concurrent checkouts (= concurrent agent invocations) for that tenant.
Each checked-out worker has exclusive use of its stdio pipe, preventing
JSON-RPC interleaving.

Ported from Alidade's ``alidade.mcp_pool``.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from typing import Generator

from mcp import StdioServerParameters, stdio_client
from strands.tools.mcp import MCPClient

from vcomm.config import config

logger = logging.getLogger("vcomm.mcp_pool")

MCP_SERVER_MODULE = "vcomm.mcp_server.server"


def _pool_cfg() -> dict:
    """Return mcp_pool section from Secrets Manager (cached by ConfigLoader)."""
    return config.app_config.get("mcp_pool", {})


class _Worker:
    """One MCP subprocess bound to a single tenant."""

    __slots__ = ("client", "tenant_id", "created_at", "last_used", "in_use")

    def __init__(self, client: MCPClient, tenant_id: str) -> None:
        self.client = client
        self.tenant_id = tenant_id
        self.created_at = time.time()
        self.last_used = time.time()
        self.in_use = False


class _TenantBucket:
    """Pool of workers for one tenant, guarded by a Semaphore.

    Workers are created lazily -- the bucket starts empty and grows
    on demand up to *max_workers* based on concurrent request pressure.
    """

    __slots__ = ("tenant_id", "max_workers", "workers", "semaphore")

    def __init__(self, tenant_id: str, max_workers: int) -> None:
        self.tenant_id = tenant_id
        self.max_workers = max_workers
        self.workers: list[_Worker] = []
        self.semaphore = threading.Semaphore(max_workers)


class TenantMCPPool:
    """Module-level singleton managing all per-tenant MCP worker pools."""

    def __init__(self) -> None:
        self._buckets: dict[str, _TenantBucket] = {}
        self._lock = threading.Lock()
        self._total_workers = 0

    @contextmanager
    def checkout(self, tenant_id: str) -> Generator[MCPClient, None, None]:
        """Checkout a warm MCPClient for *tenant_id*.

        Blocks up to ``checkout_timeout_seconds`` if all workers for this
        tenant are busy. Creates workers lazily up to the per-tenant cap.
        """
        bucket = self._get_or_create_bucket(tenant_id)

        checkout_timeout = int(_pool_cfg().get("checkout_timeout_seconds", 30))
        acquired = bucket.semaphore.acquire(timeout=checkout_timeout)
        if not acquired:
            raise TimeoutError(
                f"All {bucket.max_workers} MCP workers busy "
                f"for tenant {tenant_id}"
            )

        worker = None
        try:
            worker = self._acquire_worker(bucket)
            worker.in_use = True
            worker.last_used = time.time()
            yield worker.client
        finally:
            if worker is not None:
                worker.in_use = False
                worker.last_used = time.time()
            bucket.semaphore.release()

    def _get_or_create_bucket(self, tenant_id: str) -> _TenantBucket:
        with self._lock:
            if tenant_id not in self._buckets:
                self._evict_stale_buckets()
                max_per_tenant = int(
                    _pool_cfg().get("max_workers_per_tenant", 3)
                )
                self._buckets[tenant_id] = _TenantBucket(
                    tenant_id, max_per_tenant
                )
            return self._buckets[tenant_id]

    def _acquire_worker(self, bucket: _TenantBucket) -> _Worker:
        with self._lock:
            for w in bucket.workers:
                if not w.in_use:
                    return w

            max_total = int(_pool_cfg().get("max_total_workers", 10))
            if (
                len(bucket.workers) < bucket.max_workers
                and self._total_workers < max_total
            ):
                client = self._create_client(bucket.tenant_id)
                worker = _Worker(client, bucket.tenant_id)
                bucket.workers.append(worker)
                self._total_workers += 1
                logger.info(
                    "Created MCP worker for tenant %s (%d/%d in bucket, %d total)",
                    bucket.tenant_id,
                    len(bucket.workers),
                    bucket.max_workers,
                    self._total_workers,
                )
                return worker

            raise RuntimeError("No available worker despite semaphore grant")

    @staticmethod
    def _create_client(tenant_id: str) -> MCPClient:
        env = {
            **os.environ,
            "PYTHONPATH": "/app:/app/vcomm",
            "TENANT_ID_DEFAULT": tenant_id,
        }
        return MCPClient(
            lambda: stdio_client(
                StdioServerParameters(
                    command=sys.executable,
                    args=["-m", MCP_SERVER_MODULE],
                    env=env,
                )
            )
        )

    def _evict_stale_buckets(self) -> None:
        now = time.time()
        stale = [
            tid
            for tid, b in self._buckets.items()
            if all(not w.in_use for w in b.workers)
            and all(
                now - w.last_used
                > int(_pool_cfg().get("worker_ttl_seconds", 600))
                for w in b.workers
            )
        ]
        for tid in stale:
            bucket = self._buckets.pop(tid)
            self._total_workers -= len(bucket.workers)
            logger.info(
                "Evicted %d stale workers for tenant %s",
                len(bucket.workers),
                tid,
            )


mcp_pool = TenantMCPPool()
