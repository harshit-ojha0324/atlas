"""Ingestion worker (Redis Streams consumer group), ported from shrtr's analytics worker.

Fairness: every tenant has its own stream (ingest:<tenant_id>). A worker takes
the next document from the first tenant after the last one it served that has
work waiting, so a tenant's backlog delays another tenant by at most one
document per worker, not by the whole backlog (forge's per-tenant queues, in
plain round-robin). Fair by document, not by work: one huge PDF still holds a
worker until it's done, as forge's fairness is by slots, not tokens.

Guarantees:
- durable acceptance: pending database rows are reconciled into Redis in bounded
  batches. Lost queue deliveries are recreated, without trimming unread work.
- at-least-once delivery: an entry stays in the group's pending list until XACK.
  Every 10th loop a worker retries its own pending entries (so a restarted
  worker resumes what it held when it died) and XAUTOCLAIMs those of workers
  idle past worker_reclaim_min_idle_ms (ones that never came back).
- effectively-once ingestion: a document's chunks and status='ready' commit in
  one transaction, under a row lock that backs off unless the row is still
  pending; XACK only after that commit. A crash between commit and XACK
  redelivers an entry that is then skipped.
- three kinds of poison:
  * a bad PDF (unreadable, no text, too many chunks): status=failed with the
    reason, acked. That's the uploader's error, not the queue's.
  * parser/model processing raised unexpectedly: dead-lettered, status=failed.
    Database failures leave entries pending for retry.
  * the worker died mid-document (OOM, segfault, kill -9), which raises
    nothing. Each attempt is counted in PostgreSQL *before* any work, so a
    document that has died worker_max_attempts times is dead-lettered on its
    next delivery. Redis's delivery count can't do this job: it also climbs
    while PostgreSQL is down (shrtr's lesson). This counter can't, because
    bumping it needs PostgreSQL.

Run: python -m app.worker  (WORKER_NAME env overrides the consumer name)
"""

import asyncio
import logging
import os
import signal
import socket
import time

from prometheus_client import Counter, Gauge, Histogram, start_http_server
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.core.chunking import DocumentTooLarge, build_chunks, extract_pages
from app.core.ingest_queue import acknowledge, publish
from app.db.session import make_engine, make_sessionmaker
from app.models import Chunk, Document

log = logging.getLogger("worker.ingest")

OUTCOMES = Counter("ingest_outcomes_total", "Stream entries by outcome", ["outcome"])
INGEST_SECONDS = Histogram(
    "ingest_duration_seconds",
    "Parse + chunk + embed + commit, per document",
    buckets=[0.5, 1, 2, 5, 10, 30, 60, 120],
)
STREAM_PENDING = Gauge("stream_pending_entries", "Entries pending (unacked) in the consumer group")

STALE_CONSUMER_MS = 3_600_000  # live workers poll every worker_block_ms, so 1h idle = gone


class DocumentBusy(Exception):
    """Another worker holds the document's database processing lock."""


class IngestWorker:
    def __init__(
        self, settings: Settings, redis: Redis, sessions: async_sessionmaker, embedder, name: str = ""
    ):
        self.settings = settings
        self.redis = redis
        self.sessions = sessions
        self.embedder = embedder
        # hostname (container ID under compose) + pid. A restarted container
        # keeps both (pid 1), so it comes back as the same consumer and its
        # pending entries are its own again.
        self.name = name or os.environ.get("WORKER_NAME") or f"{socket.gethostname()}-{os.getpid()}"
        self.shutting_down = False
        self.ready_streams: set[str] = set()  # streams whose consumer group this worker has ensured
        self.last_served = ""  # the stream the last new entry came from
        self.recovery_cursor = 0

    # --- stream plumbing (from shrtr) ---

    async def streams(self) -> list[str]:
        """Every tenant stream, in tenant order, each with its consumer group."""
        group = self.settings.stream_group
        tenant_ids = sorted(int(t) for t in await self.redis.smembers(self.settings.tenants_key))
        streams = [self.settings.tenant_stream(t) for t in tenant_ids]
        for key in streams:
            if key in self.ready_streams:
                continue
            try:
                await self.redis.xgroup_create(key, group, id="0", mkstream=True)
            except ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
            # recreated containers leave consumers behind: drop idle ones holding nothing
            for c in await self.redis.xinfo_consumers(key, group):
                if c["pending"] == 0 and c["idle"] > STALE_CONSUMER_MS:
                    await self.redis.xgroup_delconsumer(key, group, c["name"])
            self.ready_streams.add(key)
        return streams

    async def ack(self, stream: str, entry_id: str) -> None:
        await acknowledge(self.redis, self.settings, stream, entry_id)

    async def dlq(self, stream: str, entry_id: str, fields: dict, reason: str) -> None:
        await self.redis.xadd(
            self.settings.dlq_key,
            {
                "stream": stream,
                "original_id": entry_id,
                "reason": reason,
                **{k: str(v) for k, v in fields.items()},
            },
            maxlen=self.settings.dlq_maxlen,  # bounded: a poison flood can't grow Redis forever
            approximate=True,
        )
        await self.ack(stream, entry_id)
        OUTCOMES.labels(outcome="dlq").inc()

    async def recover_pending(self) -> int:
        """Repair one bounded batch, including rows committed before a queue crash.

        A cursor walks every pending row, not just the first batch. No permanent
        'sent' flag: a Redis restart must also recover previously queued work.
        """
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(Document.id, Document.tenant_id)
                    .where(Document.status == "pending", Document.id > self.recovery_cursor)
                    .order_by(Document.id)
                    .limit(self.settings.worker_recovery_batch_size)
                )
            ).all()
        for doc_id, tenant_id in rows:
            await publish(self.redis, self.settings, tenant_id, doc_id)
            self.recovery_cursor = doc_id
        if len(rows) < self.settings.worker_recovery_batch_size:
            self.recovery_cursor = 0
        return len(rows)

    async def reconcile(self) -> None:
        while not self.shutting_down:
            try:
                count = await self.recover_pending()
                if count == self.settings.worker_recovery_batch_size:
                    await asyncio.sleep(0)  # finish this scan without delaying ingestion/heartbeats
                    continue
            except Exception as exc:
                log.warning("queue recovery will retry (%s)", type(exc).__name__)
            await asyncio.sleep(self.settings.worker_recovery_interval_s)

    # --- one entry ---

    async def handle(self, stream: str, entry_id: str, fields: dict | None) -> None:
        if not fields:  # trimmed from the stream while pending: nothing to process
            await self.ack(stream, entry_id)
            return
        try:
            doc_id = int(fields["doc_id"])
        except (KeyError, ValueError):
            await self.dlq(stream, entry_id, fields, "parse_error")
            return
        try:
            dead_letter_reason = await self.ingest(doc_id)
        except DocumentBusy:
            # Redis loss/reclaim can redeliver while another worker is alive.
            # Leave the delivery pending until that attempt has finished.
            return
        if dead_letter_reason:
            await self.dlq(stream, entry_id, fields, dead_letter_reason)
        else:
            await self.ack(stream, entry_id)

    async def ingest(self, doc_id: int) -> str | None:
        """Process one document. Returns a dead-letter reason, or None to ack."""
        async with self.sessions.begin() as session:
            # A PostgreSQL lock survives Redis resets and releases on worker
            # death. Final status/chunks use this same transaction, so a lost
            # database connection cannot commit after it loses the lock.
            locked = await session.scalar(
                text("SELECT pg_try_advisory_xact_lock(CAST(:doc_id AS bigint))"), {"doc_id": doc_id}
            )
            if not locked:
                raise DocumentBusy
            try:
                return await self._ingest(doc_id, session)
            except SQLAlchemyError:
                raise  # database failures leave the entry pending for retry
            except Exception as exc:
                log.error("ingesting document %s failed (%s)", doc_id, type(exc).__name__)
                await self.mark_failed(
                    doc_id, "internal error while processing; try uploading again", session=session
                )
                return "processing_error"

    async def _ingest(self, doc_id: int, session: AsyncSession) -> str | None:
        claimed = await self.claim(doc_id)
        if claimed is None:
            OUTCOMES.labels(outcome="skipped").inc()  # already done, superseded or deleted
            return None
        tenant_id, name, content, attempts = claimed
        if attempts > self.settings.worker_max_attempts:
            await self.mark_failed(
                doc_id, f"gave up: {attempts - 1} processing attempts died before finishing", session=session
            )
            return "max_attempts"

        start = time.perf_counter()
        try:
            pages = await asyncio.to_thread(extract_pages, content)
        except DocumentTooLarge as exc:
            await self.mark_failed(doc_id, str(exc), session=session)
            return None
        except Exception:
            await self.mark_failed(doc_id, "could not read the PDF", session=session)
            return None
        try:
            chunks = await asyncio.to_thread(build_chunks, pages, self.embedder)
        except DocumentTooLarge as e:
            await self.mark_failed(doc_id, str(e), session=session)
            return None
        if not chunks:
            await self.mark_failed(doc_id, "the PDF has no extractable text", session=session)
            return None

        outcome = await self.commit(doc_id, tenant_id, name, len(pages), chunks, session=session)
        OUTCOMES.labels(outcome=outcome).inc()
        INGEST_SECONDS.observe(time.perf_counter() - start)
        log.info("document %s: %s (%d chunks)", doc_id, outcome, len(chunks))
        return None

    async def claim(self, doc_id: int):
        """Count this attempt, committed before any work, and load the document.
        None when it's no longer pending."""
        async with self.sessions.begin() as session:
            return (
                await session.execute(
                    update(Document)
                    .where(Document.id == doc_id, Document.status == "pending")
                    .values(attempts=Document.attempts + 1)
                    .returning(Document.tenant_id, Document.name, Document.content, Document.attempts)
                )
            ).one_or_none()

    async def commit(
        self,
        doc_id: int,
        tenant_id: int,
        name: str,
        pages: int,
        chunks: list,
        session: AsyncSession | None = None,
    ) -> str:
        if session is None:
            async with self.sessions.begin() as transaction:
                return await self.commit(doc_id, tenant_id, name, pages, chunks, session=transaction)
        same_name = (Document.tenant_id == tenant_id) & (Document.name == name)
        # Lock versions in one order: parallel replacements must not each
        # lock their own row and then deadlock while deleting older rows.
        # Redelivered entries also wait here and back off once ready.
        versions = (
            await session.execute(
                select(Document.id, Document.status).where(same_name).order_by(Document.id).with_for_update()
            )
        ).all()
        if dict(versions).get(doc_id) != "pending":
            return "skipped"
        # Only a successfully indexed replacement makes this version stale.
        # A newer pending upload may still fail; keep this usable version
        # searchable until that replacement commits its own chunks.
        newer = any(version_id > doc_id and status == "ready" for version_id, status in versions)
        if newer:
            await session.execute(delete(Document).where(Document.id == doc_id))
            return "superseded"
        # older versions go only now, so the previous one stayed searchable until this commit
        await session.execute(delete(Document).where(same_name, Document.id < doc_id))
        await session.execute(
            insert(Chunk),
            [
                {
                    "document_id": doc_id,
                    "tenant_id": tenant_id,
                    "idx": i,
                    "page": p,
                    "text": t,
                    "embedding": v,
                }
                for i, (p, t, v) in enumerate(chunks)
            ],
        )
        await session.execute(
            update(Document)
            .where(Document.id == doc_id)
            .values(status="ready", pages=pages, chunk_count=len(chunks), content=None, error=None)
        )
        return "ready"

    async def mark_failed(self, doc_id: int, error: str, session: AsyncSession | None = None) -> None:
        if session is None:
            async with self.sessions.begin() as transaction:
                return await self.mark_failed(doc_id, error, session=transaction)
        await session.execute(
            update(Document)
            .where(Document.id == doc_id, Document.status == "pending")
            .values(status="failed", error=error, content=None)
        )
        OUTCOMES.labels(outcome="failed").inc()

    # --- the loop ---

    async def retry_pending(self, streams: list[str]) -> list[tuple[str, str, dict]]:
        """My own pending entries, then other consumers' stalled ones, from every stream.

        ponytail: two Redis calls per tenant stream every 10th loop; batch them
        in a pipeline if tenants number in the thousands.
        """
        group = self.settings.stream_group
        entries, pending = [], 0
        for key in streams:
            mine = await self.redis.xreadgroup(group, self.name, {key: "0"}, count=10)
            entries += [(key, *e) for e in (mine[0][1] if mine else [])]
            try:
                res = await self.redis.xautoclaim(
                    key,
                    group,
                    self.name,
                    min_idle_time=self.settings.worker_reclaim_min_idle_ms,
                    start_id="0-0",
                    count=10,
                )
                entries += [(key, *e) for e in res[1]]
            except ResponseError:
                pass
            summary = await self.redis.xpending(key, group)
            pending += summary.get("pending", 0) if isinstance(summary, dict) else 0
        STREAM_PENDING.set(pending)
        return entries

    async def take_next(self, streams: list[str], block_ms: int | None) -> list[tuple[str, str, dict]]:
        """A new entry from the first tenant after the last one served that has work waiting."""
        group = self.settings.stream_group
        after = streams.index(self.last_served) + 1 if self.last_served in streams else 0
        for key in streams[after:] + streams[:after]:
            # count=1: documents are heavy, so a reclaim never steals a queue of them
            resp = await self.redis.xreadgroup(group, self.name, {key: ">"}, count=1)
            if resp:
                self.last_served = key
                return [(key, *resp[0][1][0])]
        if not block_ms:
            return []
        if not streams:  # no tenant has uploaded yet
            await asyncio.sleep(block_ms / 1000)
            return []
        # Nothing queued anywhere: wait on every stream. A tenant's first-ever
        # stream joins on the next loop, so its first upload can wait one block.
        resp = await self.redis.xreadgroup(
            group, self.name, {k: ">" for k in streams}, count=1, block=block_ms
        )
        return [(key, *e) for key, batch in resp or [] for e in batch]

    async def step(self, sweep: bool, block_ms: int | None) -> int:
        """One loop iteration; returns how many entries it handled."""
        try:
            streams = await self.streams()
            entries = await self.retry_pending(streams) if sweep else []
            # ">" returns only never-delivered entries, so none repeat the sweep's
            entries += await self.take_next(streams, None if entries else block_ms)
            for stream, entry_id, fields in entries:
                await self.handle(stream, entry_id, fields)
            return len(entries)
        except ResponseError as exc:
            if "NOGROUP" not in str(exc):
                raise
            # Redis was reset after this worker cached its groups. Recreate
            # from ID 0 next time so recovered entries are delivered again.
            self.ready_streams.clear()
            return 0

    async def beat(self) -> None:
        """Say this worker is alive, and forget workers that stopped saying so."""
        now = time.time()
        key = self.settings.workers_key
        await self.redis.zadd(key, {self.name: now})
        await self.redis.zremrangebyscore(key, "-inf", now - self.settings.worker_heartbeat_ttl_s)

    async def heartbeat(self) -> None:
        # its own task: a big document holds the main loop for longer than the TTL
        while not self.shutting_down:
            try:
                await self.beat()
            except (RedisError, OSError) as exc:
                log.warning("couldn't write heartbeat: %r", exc)
            await asyncio.sleep(self.settings.worker_heartbeat_s)

    async def run(self) -> None:
        log.info(
            "worker %s consuming %s:* / %s", self.name, self.settings.stream_key, self.settings.stream_group
        )
        heartbeat = asyncio.create_task(self.heartbeat())
        recovery = asyncio.create_task(self.reconcile())
        loop_n = 0
        while not self.shutting_down:
            try:
                await self.step(sweep=loop_n % 10 == 0, block_ms=self.settings.worker_block_ms)
            except RedisError as exc:
                log.warning("redis error, backing off: %s", exc)
                await asyncio.sleep(2)
            except Exception as exc:
                # not acked -> stays pending -> retried by the next sweep
                log.error("entry failed; left pending for retry (%s)", type(exc).__name__)
                await asyncio.sleep(2)
            loop_n += 1
        heartbeat.cancel()
        recovery.cancel()
        await asyncio.gather(heartbeat, recovery, return_exceptions=True)
        try:
            await self.redis.zrem(self.settings.workers_key, self.name)  # gone now, not after the TTL
        except (RedisError, OSError) as exc:
            log.warning("couldn't clear heartbeat: %r", exc)
        log.info("graceful shutdown complete")

    def request_shutdown(self, *_):
        # finish the current document, then exit (clean compose/K8s rollouts)
        self.shutting_down = True


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    from app.core.embeddings import Embedder  # loads torch; not needed by tests

    settings = get_settings()
    # socket_timeout above the XREADGROUP block, or every idle poll times out (shrtr's lesson)
    redis = Redis.from_url(
        settings.redis_url, decode_responses=True, socket_timeout=settings.worker_block_ms / 1000 + 5
    )
    engine = make_engine(settings)
    worker = IngestWorker(settings, redis, make_sessionmaker(engine), Embedder())
    start_http_server(settings.worker_metrics_port)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, worker.request_shutdown)
    try:
        await worker.run()
    finally:
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
