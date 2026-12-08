"""POST /ask and POST /ask/stream: retrieve from the tenant's documents, answer through forge.

With history, a follow-up is first rewritten into a standalone question (one
forge call), which is then used for both retrieval and the answer (a second
call), as LangChain's ConversationalRetrievalChain did in the RAG app.

The security layer (app/core/security.py) runs around it, in the RAG app's
order: redact PII, then check for injection, so neither the refusal nor
anything after it ever handles the raw PII.

/ask/stream runs the same steps and sends the answer as it's written, as
server-sent events: `sources` (what the answer may cite), then `delta` (text to
append) or `replace` (all the text so far, when masking changed what was already
sent), and finally `done` (the same body /ask returns) or `error` ({detail}).
Problems found before the answer starts (rate limits, a blocked question, forge
refusing) are plain HTTP errors, as on /ask.
"""

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_session, limit_queries
from app.core.answer import (
    CONDENSE_PROMPT,
    NO_CONTEXT_ANSWER,
    RAG_PROMPT,
    ForgeFailure,
    complete,
    deltas,
    format_context,
    format_history,
    open_stream,
)
from app.core.retrieval import Hit, retrieve, spread
from app.core.security import filter_output, is_injection, redact_pii, releasable
from app.observability import tenant_stats
from app.observability.metrics import SECURITY_EVENTS

log = logging.getLogger("atlas.ask")

# extra passages fetched so that ones withheld by the injection screen don't
# leave the answer with fewer than k
OVERFETCH = 4
# "Summarize this", "what is my document about": questions about a whole
# document, which get passages from all through it as well as search's.
# ponytail: a word list, so "sum it up" is missed; widen it as misses show up.
WHOLE_DOCUMENT = re.compile(
    r"\b(summar(y|ies|ise|ize)|overview|outline|tl;?dr|gist|main (points|ideas|topics|themes)"
    r"|key (points|ideas|takeaways))\b|\bwhat\b.*\b(about|cover|covers|contain|contains)\W*$",
    re.IGNORECASE,
)
SPREAD_PASSAGES = 12
router = APIRouter(tags=["ask"])


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=4000)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    history: list[Message] = Field(default_factory=list, max_length=20)
    k: int = Field(default=4, ge=1, le=20)

    @field_validator("question")
    @classmethod
    def question_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("question must not be blank")
        return value.strip()


class Source(BaseModel):
    document_id: int
    document: str
    page: int
    excerpt: str


class AskOut(BaseModel):
    answer: str
    question: str  # the standalone question used for retrieval and answering (PII redacted)
    sources: list[Source]
    forge_backend: str | None  # which model answered: vllm | gemini | cache; None if no call was made
    forge_cache: str | None
    security_warnings: list[str]


async def _event(redis, kind: str, tenant_id: int, detail: str = "") -> None:
    SECURITY_EVENTS.labels(kind=kind).inc()
    log.info("security tenant=%s %s %s", tenant_id, kind, detail)  # never logs the raw text
    await tenant_stats.bump(redis, tenant_id, f"event:{kind}")


@dataclass
class Prepared:
    """Everything before the answer: the standalone question and what to ground it in."""

    question: str
    hits: list[Hit]
    started: float
    warnings: list[str] = field(default_factory=list)

    @property
    def prompt(self) -> str:
        return RAG_PROMPT.format(context=format_context(self.hits), question=self.question)

    def sources(self) -> list[Source]:
        return [
            Source(document_id=h.document_id, document=h.document, page=h.page, excerpt=h.text[:200])
            for h in self.hits
        ]


async def _failed(state, tenant_id: int, e: ForgeFailure) -> HTTPException:
    await tenant_stats.bump(state.redis, tenant_id, "failed")
    headers = {"Retry-After": e.retry_after} if e.retry_after else None
    return HTTPException(status_code=e.status, detail=e.detail, headers=headers)


async def _prepare(
    body: AskRequest, request: Request, tenant_id: int, session: AsyncSession
) -> Prepared | AskOut:
    """The checks, the follow-up rewrite and retrieval. An AskOut means it was
    declined: nothing relevant to answer from, so no model is called."""
    state = request.app.state
    started = time.perf_counter()
    warnings: list[str] = []

    question, pii = redact_pii(body.question)
    if pii:
        warnings.append(f"PII redacted from the question: {', '.join(pii)}")
        await _event(state.redis, "pii_redacted", tenant_id, ",".join(pii))
    if is_injection(question):
        await _event(state.redis, "injection_blocked", tenant_id)
        raise HTTPException(status_code=400, detail="question blocked: it looks like a prompt injection")
    # Clients send history back as typed, so it gets the same redaction. A history
    # turn that fails the injection check is dropped, not refused: one blocked
    # question shouldn't block the rest of the conversation. Both roles are
    # supplied by the client, so an assistant label does not make text trusted.
    history = []
    for m in body.history:
        content = redact_pii(m.content)[0]
        if is_injection(content):
            await _event(state.redis, "history_turn_dropped", tenant_id)
            continue
        history.append({"role": m.role, "content": content})

    try:
        if history:
            settings = state.settings
            rewritten = await complete(
                state.forge,
                settings.forge_api_key,
                tenant_id,
                settings.forge_model,
                CONDENSE_PROMPT.format(chat_history=format_history(history), question=question),
            )
            question = redact_pii(rewritten.text.strip())[0] or question
            if is_injection(question):
                await _event(state.redis, "injection_blocked", tenant_id)
                raise ForgeFailure(502, "the answer service returned an unsafe question; try rephrasing")
    except ForgeFailure as e:
        raise await _failed(state, tenant_id, e)

    query_vec = await run_in_threadpool(state.embedder.embed_query, question)
    hits = await retrieve(session, tenant_id, query_vec, body.k + OVERFETCH)
    whole = bool(WHOLE_DOCUMENT.search(question))
    spread_hits = []
    if whole:
        seen = {(h.document_id, h.page, h.text) for h in hits}
        spread_hits = [
            h
            for h in await spread(session, tenant_id, SPREAD_PASSAGES)
            if (h.document_id, h.page, h.text) not in seen
        ]
        hits += spread_hits
    # File names are also client-supplied and included in the model context.
    safe_hits = [h for h in hits if not is_injection(h.text) and not is_injection(h.document)]
    if len(safe_hits) < len(hits):
        dropped = sorted({f"{h.document} p{h.page}" for h in hits if h not in safe_hits})
        warnings.append(
            f"Left out passages that contain instructions aimed at the model: {', '.join(dropped)}"
        )
        await _event(state.redis, "chunk_dropped", tenant_id)
    searched = [h for h in safe_hits if h not in spread_hits][: body.k]
    safe_hits = searched + [h for h in safe_hits if h in spread_hits]
    # Nothing relevant to ground an answer in: say so without spending
    # tokens, and without handing the model unrelated text to guess from.
    # A whole-document question matches nothing by design, so it has no floor.
    if not safe_hits or (not whole and safe_hits[0].score < state.settings.ask_min_score):
        await tenant_stats.bump(state.redis, tenant_id, "declined")
        return AskOut(
            answer=NO_CONTEXT_ANSWER,
            question=question,
            sources=[],
            forge_backend=None,
            forge_cache=None,
            security_warnings=warnings,
        )
    return Prepared(question=question, hits=safe_hits, started=started, warnings=warnings)


async def _finish(state, tenant_id: int, prepared: Prepared, text: str, backend: str, cache: str) -> AskOut:
    answer, masked = filter_output(text)
    warnings = list(prepared.warnings)
    if masked:
        warnings.append(f"Credentials masked in the answer: {', '.join(masked)}")
        await _event(state.redis, "output_filtered", tenant_id, ",".join(masked))
    await tenant_stats.record_answer(state.redis, tenant_id, backend, time.perf_counter() - prepared.started)
    return AskOut(
        answer=answer,
        question=prepared.question,
        sources=prepared.sources(),
        forge_backend=backend,
        forge_cache=cache,
        security_warnings=warnings,
    )


@router.post("/ask")
async def ask(
    body: AskRequest,
    request: Request,
    tenant_id: int = Depends(limit_queries),
    session: AsyncSession = Depends(get_session),
) -> AskOut:
    state = request.app.state
    prepared = await _prepare(body, request, tenant_id, session)
    if isinstance(prepared, AskOut):
        return prepared
    settings = state.settings
    try:
        reply = await complete(
            state.forge, settings.forge_api_key, tenant_id, settings.forge_model, prepared.prompt
        )
    except ForgeFailure as e:
        raise await _failed(state, tenant_id, e)
    return await _finish(state, tenant_id, prepared, reply.text, reply.backend, reply.cache)


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


async def _stream_answer(state, tenant_id: int, prepared: Prepared, upstream):
    sent = ""  # the masked text the client has so far
    raw = ""
    yield _sse("sources", {"sources": [s.model_dump() for s in prepared.sources()]})
    try:
        async for text in deltas(upstream):
            raw += text
            safe = releasable(raw)
            if safe == sent:
                continue
            if safe.startswith(sent):
                yield _sse("delta", {"text": safe[len(sent) :]})
            else:  # a credential completed across text already sent: resend it masked
                yield _sse("replace", {"text": safe})
            sent = safe
        if not raw.strip():
            raise ForgeFailure(502, "the answer service returned an empty or invalid answer")
    except ForgeFailure as e:
        await tenant_stats.bump(state.redis, tenant_id, "failed")
        yield _sse("error", {"detail": e.detail})
        return
    finally:
        await upstream.aclose()  # also when the client goes: forge stops generating
    backend = upstream.headers.get("x-forge-backend", "unknown")
    cache = upstream.headers.get("x-forge-cache", "miss")
    done = await _finish(state, tenant_id, prepared, raw, backend, cache)
    yield _sse("done", done.model_dump())


async def _declined(out: AskOut):
    yield _sse("sources", {"sources": []})
    yield _sse("done", out.model_dump())


@router.post("/ask/stream", response_class=StreamingResponse)
async def ask_stream(
    body: AskRequest,
    request: Request,
    tenant_id: int = Depends(limit_queries),
    session: AsyncSession = Depends(get_session),
):
    state = request.app.state
    prepared = await _prepare(body, request, tenant_id, session)
    if isinstance(prepared, AskOut):
        events = _declined(prepared)
    else:
        settings = state.settings
        try:
            upstream = await open_stream(
                state.forge, settings.forge_api_key, tenant_id, settings.forge_model, prepared.prompt
            )
        except ForgeFailure as e:
            raise await _failed(state, tenant_id, e)
        events = _stream_answer(state, tenant_id, prepared, upstream)
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
