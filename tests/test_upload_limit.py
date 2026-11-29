"""Reject oversized multipart envelopes before the application parses them."""

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import Response

from app.api.upload_limit import UploadBodyLimit


@pytest.mark.parametrize("headers", [{}, {"Content-Length": "1"}])
async def test_chunked_or_understated_upload_is_bounded_before_parsing(headers):
    reached = False
    reads = 0

    async def app(scope, receive, send):
        nonlocal reached
        reached = True

    async def body():
        nonlocal reads
        for _ in range(20):
            reads += 1
            yield b"four"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=UploadBodyLimit(app, 10)), base_url="http://t"
    ) as client:
        result = await client.post("/documents", headers=headers, content=body())
    assert result.status_code == 413 and not reached
    assert reads == 3  # stop consuming immediately at the cap


async def test_oversized_content_length_is_rejected_without_reading_body():
    async def body():
        pytest.fail("an oversized declared body must not be read")
        yield b""

    async def app(scope, receive, send):
        pytest.fail("multipart parser must not run")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=UploadBodyLimit(app, 10)), base_url="http://t"
    ) as client:
        result = await client.post("/documents", headers={"Content-Length": "100"}, content=body())
    assert result.status_code == 413


async def test_valid_upload_replays_the_exact_bytes_and_other_routes_are_unaffected():
    async def app(scope, receive, send):
        body = await Request(scope, receive).body()
        await Response(body)(scope, receive, send)

    async def chunks():
        yield b"part one"
        yield b"part two"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=UploadBodyLimit(app, 16)), base_url="http://t"
    ) as client:
        result = await client.post("/documents", content=chunks())
        assert result.status_code == 200 and result.content == b"part onepart two"
        other = await client.post("/other", content=b"x" * 32)
        assert other.status_code == 200 and other.content == b"x" * 32
