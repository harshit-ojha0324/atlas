"""PDF limits terminate the parser, rather than abandoning an active thread."""

import json
import os
import subprocess
import sys

import pytest
from helpers import make_pdf

from app.core import pdf_parser
from app.core.chunking import DocumentTooLarge, extract_pages


def test_a_three_hundred_page_pdf_remains_supported():
    lines = [f"Page {number}: a routine report for the river restoration project." for number in range(300)]
    assert extract_pages(make_pdf(lines)) == list(enumerate(lines, 1))


def test_unreadable_pdf_has_a_safe_error(caplog, capfd):
    with pytest.raises(ValueError, match="^could not read the PDF$"):
        extract_pages(b"%PDF-1.4\nsensitive document text is not a valid PDF")
    assert "sensitive document text" not in caplog.text + capfd.readouterr().err


def test_oversized_input_is_rejected_before_starting_a_process(monkeypatch):
    monkeypatch.setattr(pdf_parser, "MAX_PDF_BYTES", 4)

    def unexpected_process(*args, **kwargs):
        pytest.fail("oversized input must not launch a parser")

    monkeypatch.setattr(pdf_parser.subprocess, "Popen", unexpected_process)
    with pytest.raises(DocumentTooLarge, match="limited to 10 MB"):
        extract_pages(b"12345")


@pytest.mark.parametrize(
    "setting, limit, pages, message",
    [
        ("MAX_PDF_PAGES", 2, ["one", "two", "three"], "pages"),
        ("MAX_EXTRACTED_CHARS", 10, ["123456", "789012"], "extracted characters"),
    ],
)
def test_page_and_total_text_limits_are_enforced_in_the_child(monkeypatch, setting, limit, pages, message):
    # Lower the child limit for a small but real PDF, retaining the parent
    # subprocess/response path and pypdf's actual extraction behavior.
    command = [
        sys.executable,
        "-c",
        f"from app.core import pdf_parser as p; p.{setting} = {limit}; p._main()",
    ]
    monkeypatch.setattr(pdf_parser, "_parser_command", lambda: command)
    with pytest.raises(DocumentTooLarge, match=message):
        extract_pages(make_pdf(pages))


@pytest.mark.parametrize(
    "script, timeout, max_output, message",
    [
        ("import time; time.sleep(30)", 0.15, 10000, "time limit"),
        ("import os, time; os.write(1, b'x' * 4096); time.sleep(30)", 5, 1024, "output limit"),
        # EOF on stdout is not completion: the parent must also bound wait().
        ("import os, time; os.close(1); time.sleep(30)", 0.15, 10000, "time limit"),
    ],
)
def test_over_limit_child_is_killed_and_reaped(monkeypatch, script, timeout, max_output, message):
    children = []
    popen = subprocess.Popen

    def record_process(*args, **kwargs):
        process = popen(*args, **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(pdf_parser, "PDF_TIMEOUT_SECONDS", timeout)
    monkeypatch.setattr(pdf_parser, "MAX_RESULT_BYTES", max_output)
    monkeypatch.setattr(pdf_parser, "_parser_command", lambda: [sys.executable, "-c", script])
    monkeypatch.setattr(pdf_parser.subprocess, "Popen", record_process)
    with pytest.raises(DocumentTooLarge, match=message):
        extract_pages(b"%PDF-")
    (child,) = children
    assert child.returncode is not None and child.returncode < 0
    assert child.stdout.closed
    with pytest.raises(ChildProcessError):
        os.waitpid(child.pid, os.WNOHANG)


@pytest.mark.parametrize(
    "payload",
    [
        b"sensitive document contents",
        json.dumps({"error": "sensitive document contents"}).encode(),
        b'{"pages":[[1,123]]}',
        b'{"pages":[[2,"ok"],[1,"out of order"]]}',
    ],
)
def test_child_response_is_validated_without_exposing_it(payload):
    with pytest.raises(ValueError, match="^could not read the PDF$"):
        pdf_parser._decode_result(payload)


def test_linux_limits_cover_memory_cpu_and_core_dumps(monkeypatch):
    import resource

    calls = []
    monkeypatch.setattr(pdf_parser.sys, "platform", "linux")
    monkeypatch.setattr(resource, "setrlimit", lambda kind, limits: calls.append((kind, limits)))
    pdf_parser._apply_resource_limits()
    assert calls == [
        (resource.RLIMIT_AS, (pdf_parser.PDF_MEMORY_BYTES, pdf_parser.PDF_MEMORY_BYTES)),
        (resource.RLIMIT_CPU, (pdf_parser.PDF_CPU_SECONDS, pdf_parser.PDF_CPU_SECONDS + 1)),
        (resource.RLIMIT_CORE, (0, 0)),
    ]


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="OS memory/CPU limits run in Linux containers"
)
@pytest.mark.parametrize("failure", ["memory", "cpu"])
def test_linux_kernel_enforces_parser_limits(monkeypatch, failure):
    setup = (
        "from app.core import pdf_parser as p\n"
        "p.PDF_MEMORY_BYTES = 128 * 1024 * 1024\n"
        "p.PDF_CPU_SECONDS = 1\n"
    )
    if failure == "memory":
        setup += "p._extract = lambda data: bytearray(256 * 1024 * 1024)\n"
    else:
        setup += "def burn(data):\n    while True: pass\np._extract = burn\n"
    monkeypatch.setattr(pdf_parser, "_parser_command", lambda: [sys.executable, "-c", setup + "p._main()"])
    monkeypatch.setattr(pdf_parser, "PDF_TIMEOUT_SECONDS", 5)
    with pytest.raises(DocumentTooLarge, match="memory or CPU limit"):
        extract_pages(b"%PDF-")
