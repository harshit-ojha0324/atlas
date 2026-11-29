"""Crashes and Redis resets must not lose accepted work or race live workers."""

import asyncio
import hashlib
import threading

from helpers import make_pdf
from redis.exceptions import ConnectionError
from sqlalchemy import select

from app.api import routes_documents
from app.core.ingest_queue import publish
from app.models import Document
from app.worker import IngestWorker

PAGE = "The maintenance plan covers the north pumping station."


async def state(env, doc_id):
    async with env.sessions() as session:
        row = await session.get(Document, doc_id)
        return row.status, row.attempts, row.chunk_count


async def test_committed_document_without_any_redis_delivery_is_recovered(env):
    data = make_pdf([PAGE])
    async with env.sessions.begin() as session:
        doc = Document(
            tenant_id=env.ids["a"],
            name="crash.pdf",
            sha256=hashlib.sha256(data).hexdigest(),
            content=data,
            status="pending",
        )
        session.add(doc)
        await session.flush()
        doc_id = doc.id
    # Exactly the state left by process death between COMMIT and publish.
    assert await env.redis.exists(env.stream("a")) == 0
    worker = env.worker()
    await worker.recover_pending()
    await env.drain(worker)
    assert await state(env, doc_id) == ("ready", 1, 1)


async def test_lost_publish_reply_does_not_duplicate_the_delivery(env, monkeypatch):
    async def lose_reply(*args):
        await publish(*args)
        raise ConnectionError("reply lost after Redis accepted the entry")

    monkeypatch.setattr(routes_documents, "publish", lose_reply)
    response = await env.upload("a", "reply.pdf", [PAGE])
    assert response.status_code == 202
    workers = [env.worker("one"), env.worker("two")]
    await asyncio.gather(*(worker.recover_pending() for worker in workers))
    assert await env.redis.xlen(env.stream("a")) == 1
    await env.drain(workers[0])
    assert await state(env, response.json()["id"]) == ("ready", 1, 1)
    assert await env.redis.xlen(env.stream("a")) == 0
    assert await env.redis.hlen(f"{env.stream('a')}:entries") == 0


async def test_recovery_visits_every_batch_and_repairs_missing_entries(env):
    ids = [(await env.upload("a", f"{i}.pdf", [PAGE])).json()["id"] for i in range(5)]
    env.settings.worker_recovery_batch_size = 2
    worker = env.worker()
    await worker.streams()  # cache the old consumer group
    await env.redis.flushdb()
    assert [await worker.recover_pending() for _ in range(3)] == [2, 2, 1]
    assert worker.recovery_cursor == 0
    # A still-running worker must recreate groups lost during Redis reset.
    await worker.step(sweep=True, block_ms=None)
    await env.drain(worker)
    assert [await state(env, doc_id) for doc_id in ids] == [("ready", 1, 1)] * 5
    assert await env.pending() == 0


async def test_stale_marker_is_repaired_and_old_ack_preserves_new_delivery(env):
    doc_id = (await env.upload("a", "lost.pdf", [PAGE])).json()["id"]
    worker = env.worker()
    await worker.streams()
    old_id = (await env.redis.xrange(env.stream("a")))[0][0]
    await env.redis.xreadgroup(env.settings.stream_group, worker.name, {env.stream("a"): ">"})
    await env.redis.xdel(env.stream("a"), old_id)
    new_id = await publish(env.redis, env.settings, env.ids["a"], doc_id)
    assert new_id != old_id
    await worker.ack(env.stream("a"), old_id)
    assert await env.redis.hget(f"{env.stream('a')}:entries", str(doc_id)) == new_id
    assert len(await env.redis.xrange(env.stream("a"))) == 1
    await env.drain(worker)
    assert await state(env, doc_id) == ("ready", 1, 1)


async def test_ack_removes_only_completed_work_and_preserves_the_backlog(env):
    ids = [(await env.upload("a", f"{i}.pdf", [PAGE])).json()["id"] for i in range(5)]
    worker = env.worker()
    await worker.step(sweep=False, block_ms=None)
    remaining = await env.redis.xrange(env.stream("a"))
    assert [int(fields["doc_id"]) for _, fields in remaining] == ids[1:]
    assert await env.redis.hlen(f"{env.stream('a')}:entries") == 4
    await env.drain(worker)
    assert await env.redis.xlen(env.stream("a")) == 0


async def test_redis_reset_during_processing_does_not_start_a_second_attempt(env, monkeypatch):
    import app.worker as module

    doc_id = (await env.upload("a", "active.pdf", [PAGE])).json()["id"]
    started, release = threading.Event(), threading.Event()
    extract = module.extract_pages

    def slow_extract(content):
        started.set()
        if not release.wait(10):
            raise AssertionError("test did not release the parser")
        return extract(content)

    monkeypatch.setattr(module, "extract_pages", slow_extract)
    first, second = env.worker("first"), env.worker("second")
    task = asyncio.create_task(first.step(sweep=False, block_ms=None))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        await env.redis.flushdb()
        await second.recover_pending()
        await second.step(sweep=False, block_ms=None)
        assert await state(env, doc_id) == ("pending", 1, None)
        assert await env.pending() == 1  # the busy attempt was not acknowledged
    finally:
        release.set()
        await task
    await env.drain(second)
    assert await state(env, doc_id) == ("ready", 1, 1)
    assert await env.pending() == 0


async def test_parser_limit_is_a_visible_failure_and_worker_keeps_processing(env, monkeypatch):
    import app.worker as module
    from app.core.chunking import DocumentTooLarge

    failed = (await env.upload("a", "too-large.pdf", [PAGE])).json()["id"]
    valid = (await env.upload("a", "valid.pdf", [PAGE])).json()["id"]
    extract = module.extract_pages
    calls = 0

    def limit_first(content):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise DocumentTooLarge("PDF processing exceeded the time limit")
        return extract(content)

    monkeypatch.setattr(module, "extract_pages", limit_first)
    await env.drain()
    async with env.sessions() as session:
        assert await session.scalar(select(Document.error).where(Document.id == failed)) == (
            "PDF processing exceeded the time limit"
        )
    assert (await state(env, failed))[0] == "failed"
    assert await state(env, valid) == ("ready", 1, 1)


async def test_worker_run_recovers_without_an_api_retry(env):
    doc_id = (await env.upload("a", "queued.pdf", [PAGE])).json()["id"]
    await env.redis.flushdb()
    env.settings.worker_block_ms = 10
    env.settings.worker_recovery_interval_s = 0.01
    worker: IngestWorker = env.worker()
    task = asyncio.create_task(worker.run())
    try:
        async with asyncio.timeout(5):
            while (await state(env, doc_id))[0] == "pending":
                await asyncio.sleep(0.01)
    finally:
        worker.request_shutdown()
        await task
    assert await state(env, doc_id) == ("ready", 1, 1)
