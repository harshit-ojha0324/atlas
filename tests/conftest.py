"""Fixtures for tests that run against real Postgres + pgvector (needs `make up`).

Redis is fakeredis; the worker runs in-process via Env.drain().
"""

import asyncio
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import fakeredis
import httpx
import pytest
import respx
from helpers import ZEBRA, FakeEmbedder, make_pdf
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import deps
from app.config import Settings
from app.core.ratelimit import RateLimiter
from app.db.session import make_sessionmaker
from app.main import create_app
from app.models import ApiKey, Tenant
from app.worker import IngestWorker

ROOT = Path(__file__).resolve().parents[1]
FORGE = "http://forge.test"
TEST_DB = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://atlas:atlas@127.0.0.1:5433/atlas_test")


@pytest.fixture(scope="session")
def database():
    async def create_test_db():
        admin = create_async_engine(TEST_DB.rsplit("/", 1)[0] + "/atlas", isolation_level="AUTOCOMMIT")
        try:
            async with admin.connect() as conn:
                if not await conn.scalar(text("SELECT 1 FROM pg_database WHERE datname = 'atlas_test'")):
                    await conn.execute(text("CREATE DATABASE atlas_test"))
        finally:
            await admin.dispose()

    try:
        asyncio.run(create_test_db())
    except OSError as e:
        if os.environ.get("CI"):  # in CI a missing database is a failure, never a silent skip
            raise
        pytest.skip(f"needs Postgres at {TEST_DB} (run `make up`): {e}")
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env={**os.environ, "DATABASE_URL": TEST_DB},
        check=True,
        capture_output=True,
    )


@dataclass
class Env:
    client: httpx.AsyncClient
    sessions: async_sessionmaker
    redis: fakeredis.FakeAsyncRedis
    settings: Settings
    keys: dict[str, str]
    ids: dict[str, int]

    def as_tenant(self, name: str) -> dict:
        return {"X-API-Key": self.keys[name]}

    def stream(self, tenant: str) -> str:
        return self.settings.tenant_stream(self.ids[tenant])

    def worker(self, name: str = "test-worker", embedder=None) -> IngestWorker:
        return IngestWorker(self.settings, self.redis, self.sessions, embedder or FakeEmbedder(), name=name)

    async def upload(self, tenant: str, name: str, pages: list[str] | None = None, data: bytes = b""):
        body = data or make_pdf(pages or [])
        return await self.client.post(
            "/documents", headers=self.as_tenant(tenant), files={"file": (name, body, "application/pdf")}
        )

    async def drain(self, worker: IngestWorker | None = None) -> None:
        """Run a worker until the stream has nothing left for it."""
        worker = worker or self.worker()
        while await worker.step(sweep=True, block_ms=None):
            pass

    async def pending(self) -> int:
        streams = [
            self.settings.tenant_stream(t) for t in await self.redis.smembers(self.settings.tenants_key)
        ]
        return sum([(await self.redis.xpending(s, self.settings.stream_group))["pending"] for s in streams])


@pytest.fixture
async def env(database):
    engine = create_async_engine(TEST_DB)
    sessions = make_sessionmaker(engine)
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE tenants RESTART IDENTITY CASCADE"))
    keys, ids = {}, {}
    async with sessions() as session:
        for name in ("a", "b"):
            tenant = Tenant(name=name)
            session.add(tenant)
            await session.flush()
            keys[name], ids[name] = f"key-{name}", tenant.id
            session.add(ApiKey(tenant_id=tenant.id, key_hash=deps.hash_key(keys[name]), name="test"))
        await session.commit()

    # FakeEmbedder scores unrelated text near 0, so tests opt out of the relevance floor
    settings = Settings(worker_reclaim_min_idle_ms=0, ask_min_score=-1.0)
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    app = create_app()  # no lifespan under ASGITransport: wire state by hand
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessionmaker = sessions
    app.state.embedder = FakeEmbedder()
    app.state.redis = redis
    app.state.rate_limiter = RateLimiter(redis)
    app.state.forge = httpx.AsyncClient(base_url=FORGE)  # tests mock it with respx
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        yield Env(client, sessions, redis, settings, keys, ids)
    await app.state.forge.aclose()
    await engine.dispose()


def sse(pieces: list[str], done: bool = True) -> bytes:
    """An OpenAI-style SSE body that streams these pieces of text exactly as given."""
    lines = [f"data: {json.dumps({'choices': [{'delta': {'content': p}}]})}\n\n" for p in pieces]
    return ("".join(lines) + ("data: [DONE]\n\n" if done else "")).encode()


@pytest.fixture
def forge():
    """Mock forge. Records every chat request; answers follow-up rewrites with ZEBRA."""
    calls = []

    def reply(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(
            {
                "auth": request.headers["authorization"],
                "subtenant": request.headers["x-forge-subtenant"],
                **body,
            }
        )
        prompt = body["messages"][0]["content"]
        text = ZEBRA if prompt.rstrip().endswith("Standalone Question:") else "grounded answer [p1]"
        if body.get("stream"):
            return httpx.Response(
                200,
                content=sse([w + " " for w in text.split(" ")[:-1]] + text.split(" ")[-1:]),
                headers={
                    "content-type": "text/event-stream",
                    "x-forge-backend": "vllm",
                    "x-forge-cache": "miss",
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": text}}]},
            headers={"x-forge-backend": "vllm", "x-forge-cache": "miss"},
        )

    with respx.mock(base_url=FORGE, assert_all_called=False) as router:
        route = router.post("/v1/chat/completions").mock(side_effect=reply)
        yield route, calls
