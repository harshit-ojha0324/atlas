"""Extract untrusted PDFs in a disposable, resource-bounded process.

The worker keeps the synchronous extract_pages API, but can kill the parser
instead of leaving a timed-out thread running. Linux containers also impose
memory and CPU limits before importing pypdf. Other platforms still enforce
the wall-clock, input, output, page and text limits.
"""

import io
import json
import logging
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 2000
MAX_EXTRACTED_CHARS = 2_000_000
PDF_TIMEOUT_SECONDS = 30
PDF_CPU_SECONDS = 20
PDF_MEMORY_BYTES = 512 * 1024 * 1024
# UTF-8 JSON can use six bytes for one escaped control character, plus page
# numbers and punctuation. The parent enforces this bound while reading.
MAX_RESULT_BYTES = MAX_EXTRACTED_CHARS * 6 + MAX_PDF_PAGES * 32 + 1024

_LIMIT_MESSAGES = {
    "input": "PDFs are limited to 10 MB",
    "pages": f"PDFs are limited to {MAX_PDF_PAGES:,} pages",
    "text": f"PDFs are limited to {MAX_EXTRACTED_CHARS:,} extracted characters",
    "resources": "PDF processing exceeded its memory or CPU limit",
}


class DocumentTooLarge(ValueError):
    pass


class _ParseLimit(Exception):
    def __init__(self, kind: str):
        self.kind = kind


def _parser_command() -> list[str]:
    # Isolated mode avoids inheriting PYTHONPATH/site customizations. This file
    # imports no application modules, so the parser never loads the embedder.
    return [sys.executable, "-I", str(Path(__file__).resolve()), str(os.getpid())]


def extract_pages(data: bytes) -> list[tuple[int, str]]:
    """Return nonempty (page number, text) pairs, or a safe parsing/limit error."""
    if len(data) > MAX_PDF_BYTES:
        raise DocumentTooLarge(_LIMIT_MESSAGES["input"])
    # A file for stdin avoids blocking while writing to a parser that has hung.
    # TemporaryFile is unlinked immediately on the supported Unix platforms.
    with tempfile.TemporaryFile() as source:
        source.write(data)
        source.seek(0)
        deadline = time.monotonic() + PDF_TIMEOUT_SECONDS
        process = subprocess.Popen(
            _parser_command(), stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        try:
            result = _read_result(process, deadline)
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise DocumentTooLarge("PDF processing exceeded the time limit") from None
            if process.returncode in (-signal.SIGXCPU, -signal.SIGKILL):
                raise DocumentTooLarge(_LIMIT_MESSAGES["resources"])
            if process.returncode:
                raise ValueError("could not read the PDF")
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()  # reap on every path, including timeout or oversized output
            process.stdout.close()
    return _decode_result(result)


def _read_result(process: subprocess.Popen, deadline: float) -> bytes:
    result = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise DocumentTooLarge("PDF processing exceeded the time limit")
            block = os.read(process.stdout.fileno(), min(65536, MAX_RESULT_BYTES - len(result) + 1))
            if not block:
                return bytes(result)
            result.extend(block)
            if len(result) > MAX_RESULT_BYTES:
                raise DocumentTooLarge("PDF extraction exceeded the output limit")


def _decode_result(result: bytes) -> list[tuple[int, str]]:
    try:
        payload = json.loads(result)
        if isinstance(payload, dict) and payload.get("limit") in _LIMIT_MESSAGES:
            raise DocumentTooLarge(_LIMIT_MESSAGES[payload["limit"]])
        pages = payload["pages"]
        if not isinstance(pages, list) or len(pages) > MAX_PDF_PAGES:
            raise ValueError
        previous = total = 0
        for entry in pages:
            if not isinstance(entry, list) or len(entry) != 2:
                raise ValueError
            number, text = entry
            if type(number) is not int or not previous < number <= MAX_PDF_PAGES or not isinstance(text, str):
                raise ValueError
            previous = number
            total += len(text)
            if total > MAX_EXTRACTED_CHARS:
                raise DocumentTooLarge(_LIMIT_MESSAGES["text"])
        return [(number, text) for number, text in pages]
    except DocumentTooLarge:
        raise
    except (ValueError, KeyError, TypeError):
        # Never include child output or parser exception strings: either can
        # contain document text, malformed object contents, or credentials.
        raise ValueError("could not read the PDF") from None


def _apply_resource_limits() -> None:
    if sys.platform.startswith("linux"):
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (PDF_MEMORY_BYTES, PDF_MEMORY_BYTES))
        resource.setrlimit(resource.RLIMIT_CPU, (PDF_CPU_SECONDS, PDF_CPU_SECONDS + 1))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _die_with_parent(expected_parent: int | None = None) -> None:
    if sys.platform.startswith("linux"):
        import ctypes

        parent = os.getppid() if expected_parent is None else expected_parent
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
            raise OSError(ctypes.get_errno(), "could not guard parser lifetime")
        # Close the race if the worker died before the guard was installed.
        if os.getppid() != parent:
            raise SystemExit(1)


def _extract(data: bytes) -> list[tuple[int, str]]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if len(reader.pages) > MAX_PDF_PAGES:
        raise _ParseLimit("pages")
    pages = []
    total = 0
    for number, page in enumerate(reader.pages, 1):
        # Layout mode keeps words whole in glyph-positioned Quartz exports.
        raw = page.extract_text(extraction_mode="layout")
        total += len(raw)
        if total > MAX_EXTRACTED_CHARS:
            raise _ParseLimit("text")
        text = " ".join(raw.split())
        if text:
            pages.append((number, text))
    return pages


def _main(expected_parent: int | None = None) -> None:
    logging.disable(logging.CRITICAL)  # pypdf diagnostics can contain document data
    try:
        _die_with_parent(expected_parent)
        _apply_resource_limits()
        data = sys.stdin.buffer.read(MAX_PDF_BYTES + 1)
        if len(data) > MAX_PDF_BYTES:
            raise _ParseLimit("input")
        payload = {"pages": _extract(data)}
        output = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except _ParseLimit as exc:
        output = json.dumps({"limit": exc.kind}).encode("ascii")
    except MemoryError:
        output = b'{"limit":"resources"}'
    except Exception:
        output = b'{"error":"unreadable"}'
    sys.stdout.buffer.write(output)


if __name__ == "__main__":
    _main(int(sys.argv[1]) if len(sys.argv) > 1 else None)
