"""Bound the upload envelope before multipart parsing can spool unlimited data."""

from tempfile import SpooledTemporaryFile

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.pdf_parser import MAX_PDF_BYTES

# Room for the multipart boundary, filename and headers around one 10 MiB PDF.
MAX_UPLOAD_BODY_BYTES = MAX_PDF_BYTES + 64 * 1024


class UploadBodyLimit:
    def __init__(self, app: ASGIApp, max_bytes: int = MAX_UPLOAD_BODY_BYTES):
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"].rstrip("/") != "/documents":
            await self.app(scope, receive, send)
            return

        async def reject():
            await JSONResponse(
                {"detail": "upload request is too large; send one PDF up to 10 MB"}, status_code=413
            )(scope, receive, send)

        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length" and value.isdigit() and int(value) > self.max_bytes:
                await reject()
                return

        # Check actual bytes as well: Content-Length is optional for chunked
        # uploads. Buffer only up to the cap, then replay for the normal parser.
        with SpooledTemporaryFile(max_size=1024 * 1024) as body:
            size = 0
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                chunk = message.get("body", b"")
                size += len(chunk)
                if size > self.max_bytes:
                    await reject()
                    return
                await run_in_threadpool(body.write, chunk)
                if not message.get("more_body", False):
                    break
            await run_in_threadpool(body.seek, 0)
            remaining = size
            finished = False

            async def replay():
                nonlocal remaining, finished
                if finished:
                    return await receive()
                chunk = await run_in_threadpool(body.read, 65536)
                remaining -= len(chunk)
                finished = remaining == 0
                return {"type": "http.request", "body": chunk, "more_body": not finished}

            await self.app(scope, replay, send)
