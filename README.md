# atlas

[![ci](https://github.com/harshit-ojha0324/atlas/actions/workflows/ci.yml/badge.svg)](https://github.com/harshit-ojha0324/atlas/actions/workflows/ci.yml)

atlas is a multi-tenant retrieval-augmented generation (RAG) service. Tenants upload PDFs and ask questions about them in a web interface, over a REST API, or as MCP tools. Background workers parse, chunk and embed documents into Postgres with pgvector. Answers are generated through [forge](https://github.com/harshit-ojha0324/forge), an LLM gateway that provides per-tenant quotas, response caching and failover between models.

<img src="docs/images/ui-ask.png" alt="Atlas web interface: an answer from Gemini about vacation, parental leave and remote work, with numbered citations beside its sources, 3 of 4 cited" width="860">

- Tenant isolation. Every query, rate limit, model quota and cached answer is scoped to the tenant.
- Fair ingestion. Each tenant has its own queue, so one tenant's backlog doesn't delay another's documents.
- Exactly-once indexing. A worker crash at any point leaves each document indexed once, never twice.
- Defensive answering. PII is redacted, prompt-injection attempts are blocked (including instructions planted in uploaded documents), credentials are masked in answers, and questions the documents can't answer are declined without calling the model.

## Architecture

```
 Browser ─────────▶ API (FastAPI) ─────────────────────────────▶ forge ──▶ primary model
 REST client         │  web UI · auth · rate limits · security      │       (fallback on failure)
 MCP client          │  retrieval                                  │
   └─▶ MCP server ───┘                                             cache, quotas, fair queueing
       (one tenant)  │
                     ├──▶ Postgres + pgvector   tenants, documents, chunks
                     └──▶ Redis                 rate limits, one ingest stream per tenant
                                │
                                ▼
                     Ingestion worker(s)        round-robin across tenants:
                                                parse → chunk → embed → commit → ack
```

| Component | Technology |
|---|---|
| API, worker | Python 3.12, FastAPI, SQLAlchemy (async), Alembic |
| Storage | PostgreSQL 16 with pgvector |
| Queueing, rate limits | Redis 7: Streams and a Lua token bucket |
| Embeddings | `all-MiniLM-L6-v2` (sentence-transformers, CPU) |
| Generation | forge (OpenAI-compatible gateway) |
| Web interface | React 18, Vite and Motion, built into the image and served by the API |
| Agent interface | MCP (`mcp` SDK, streamable HTTP or stdio) |

## Quick start

Requirements: Docker, and a checkout of [forge](https://github.com/harshit-ojha0324/forge) next to this repository (or `FORGE_DIR=/path/to/forge` in `.env`).

```bash
make up                      # api, worker, postgres, redis, forge with mock models
make tenant NAME=acme        # prints the tenant's API key once
make new-key NAME=acme       # lost it? prints another key; keys already issued keep working
```

```bash
curl -H "X-API-Key: $KEY" -F file=@handbook.pdf localhost:8000/documents
curl -H "X-API-Key: $KEY" localhost:8000/documents/1
curl -H "X-API-Key: $KEY" -H 'content-type: application/json' \
     -d '{"question": "How many vacation days do employees get?"}' localhost:8000/ask
```

Open `http://localhost:8000` and sign in with the key, or use the API directly. A new tenant can upload and ask immediately. By default forge serves mock models, so answers are placeholder text. To use Gemini, copy `.env.example` to `.env` and add an API key. Gemini is configured as forge's fallback, which serves only when the primary fails, so either stop the mock primary (`docker compose stop mock-vllm`) or set the `FORGE_PRIMARY_*` variables instead.

| Service | Port |
|---|---|
| API | 8000 |
| forge | 8081 |
| MCP server (`make mcp`) | 8090 |
| Postgres (tests) | 5433 |

All ports are bound to localhost.

## Web interface

The API serves a web interface at `/`, so it shares the API's origin and needs no CORS setup.

- **Sign in** with a workspace's API key. The key is kept for the browser tab only and cleared when it closes.
- **Ask** answers questions as they're written, with **Stop** to cut an answer short, and keeps the conversation for follow-ups. On wide screens the sources sit beside the answer. Each `[n]` citation opens and highlights the passage it came from, and passages the answer didn't cite are collapsed and dimmed. Any security notes and the model that answered are shown with the answer, and **Copy** copies it. **New** starts a fresh conversation. Suggestion cards start a question for you to finish with a topic.
- **Library** shows document and passage counts, a search you can clear, and a status filter. New uploads show as processing and switch to ready (or failed, with the reason) on their own. An empty library is told apart from one whose documents are still processing or failed.
- **Gateway** shows the workspace's token use and rate limits right now, whether forge's primary model is in use, the last 7 days of answers (by model, from cache, declined, failed, and how long they took), and how to connect over REST and MCP.
- **System** shows live readiness for Postgres, Redis and forge, the workers alive, the workspace's processing queue and security events, the recorded results of `make verify`, and the known limits.

These numbers are the workspace's own. Anything Atlas can't read right now shows as unknown, never as zero.

The sign-in screen also hides an easter egg.

<img src="docs/images/ui-home.png" alt="Ask page: document and passage counts, the question box and three suggestion cards" width="720">

<img src="docs/images/ui-library.png" alt="Library: counts, an upload area, a note on what happens to a PDF, and a list with three documents ready and a fourth processing" width="720">

<img src="docs/images/ui-gateway.png" alt="Gateway page: token use, rate limits, the primary model skipped so Gemini answers, and the last 7 days of answers" width="720">

<img src="docs/images/ui-system.png" alt="System page: services reachable, workers alive, the processing queue, security events and recorded check results" width="720">

<img src="docs/images/ui-signin.png" alt="Sign-in screen: a large armillary sphere and three short points beside the API key form" width="720">

To work on the interface, run `npm install` and `npm run dev` in `frontend/`; the development server forwards API calls to `localhost:8000`.

## API

All endpoints except health checks require an `X-API-Key` header.

| Method and path | Description |
|---|---|
| `POST /documents` | Upload a PDF (up to 10 MB). Returns `202` with `status: pending`. Uploading identical content under the same name returns the existing document. New content under an existing name replaces the previous version once the new one is indexed. |
| `GET /documents/{id}` | Document status: `pending`, `ready`, or `failed` with an `error`. |
| `GET /documents` | All of the tenant's documents. |
| `DELETE /documents/{id}` | Delete a document and its chunks. |
| `POST /search` | `{query, k}`: the `k` nearest passages (default 4, max 20) with document, page and similarity score. |
| `POST /ask` | `{question, history?, k?}`: an answer with cited sources: a citation like `[1]` is the first entry in `sources`. With `history`, the question is treated as a follow-up. The response includes `security_warnings` and `forge_backend` (the model that answered, or `cache`). |
| `POST /ask/stream` | The same request and checks as `/ask`, answered with server-sent events as the answer is written: `sources`, then `delta` (text to append) or `replace` (all the text so far, when masking changed what was already sent), and finally `done` (the body `/ask` returns) or `error` (`{detail}`). Problems found before the answer starts are ordinary HTTP errors. |
| `GET /gateway` | This tenant's token quota and rate limits, forge's breaker state, and its last 7 days of answers and their latency. A value that can't be read is `null`. |
| `GET /system` | Workers alive, this tenant's ingest queue, document totals and security events, and the recorded results of `make verify`. A value that can't be read is `null`. |
| `GET /healthz`, `/readyz`, `/metrics` | Liveness, readiness (Postgres and Redis), Prometheus metrics. |

Rate-limited responses return `429` with `Retry-After`.

Interactive documentation is served at `localhost:8000/docs`:

<img src="docs/images/api-docs.png" alt="atlas API documentation listing the health, documents and ask endpoints" width="720">

A question containing an email address, answered by Gemini through forge. The address is redacted before the question reaches the model, the answer cites its page, and the response reports which model answered:

<img src="docs/images/ask.png" alt="curl call to POST /ask returning a cited answer, two sources, forge_backend gemini and a PII warning" width="820">

## MCP server

`app/mcp_server.py` exposes one tenant's documents to MCP clients. It's a client of the REST API, so the same isolation, limits and security checks apply. API errors are returned as tool errors with the API's reason, so the calling model can act on them.

| Tool | Description |
|---|---|
| `list_documents()` | The tenant's documents and their status |
| `search_documents(query, k=4)` | Nearest passages |
| `ask(question)` | Answer with sources; pass a standalone question |

```bash
make mcp KEY=atlas_...                                             # http://localhost:8090/mcp
claude mcp add --transport http atlas http://localhost:8090/mcp    # Claude Code
```

For clients that launch servers over stdio:

```json
{"mcpServers": {"atlas": {
  "command": "/path/to/atlas/.venv/bin/python",
  "args": ["-m", "app.mcp_server", "--stdio"],
  "env": {"ATLAS_API_KEY": "atlas_...", "ATLAS_API_URL": "http://localhost:8000"}}}}
```

The server has no authentication of its own: anyone who can reach it acts as its tenant. Keep it on localhost.

## Design

### Storage

Chunks and their embeddings live in Postgres rather than a separate vector database. A document's chunks and its `ready` status are committed in one transaction, which is what makes indexing exactly-once (see below). Every chunk row carries its `tenant_id`, and the retrieval function requires one, so a query can't cross tenants by omission. Search is currently an exact scan of the tenant's chunks; an HNSW index can be added when volume requires it.

### Ingestion

An upload commits the PDF as a `pending` row, then attempts to append its id to the tenant's Redis stream (`ingest:<tenant_id>`). That database row is the durable work record: if the API dies before enqueueing or Redis loses the entry, workers recreate delivery in bounded background scans. Once the row is committed, a queue failure still returns `202`; the accepted PDF stays available for recovery. Workers form a consumer group across all tenant streams:

- **Fairness.** A worker takes the next document from the next tenant with queued work, round-robin. A tenant's backlog delays other tenants by at most one document per worker. Fairness is per document, not per page.
- **Exactly once.** Chunks and the `ready` status commit in one transaction, under a row lock that only proceeds if the document is still `pending`. The stream entry is acknowledged after the commit, so a redelivery after a crash is a no-op.
- **Recovery.** A restarted worker resumes the entries it held. Entries held by a worker that doesn't return are claimed by another after two minutes. Reconciliation walks pending documents in batches of 100, pausing five seconds between complete scans. Publishing deduplicates by document and checks that the corresponding stream entry still exists. A database processing lock prevents Redis resets or redelivery from starting a competing attempt while a worker is still active.
- **Retention.** Work streams are never trimmed to a maximum length. Acknowledgment and entry deletion happen together, after the database commits the result. Unread and in-progress jobs remain available; a long backlog consumes storage until workers finish it.
- **Failures.** Unreadable or empty PDFs, and documents over 2,000 chunks, are marked `failed` with a reason. Unexpected parser/model errors are marked `failed` and sent to a dead-letter stream (`ingest:dlq`). Database errors leave delivery pending for retry. A document that repeatedly crashes the worker is dead-lettered after three attempts. Attempts are counted in Postgres before work begins.

PDF extraction runs in a disposable subprocess with a 30-second wall-clock timeout, at most 2,000 pages and 2,000,000 extracted characters, and bounded output. Linux containers also impose 512 MiB of address space and 20 seconds of CPU time; the parser is killed if its worker dies. Limit failures are visible on the document, and the worker continues with the next upload. The API caps the whole upload body before multipart parsing (10 MiB plus 64 KiB for multipart framing), including chunked requests. These limits reduce resource-exhaustion exposure; they are not an operating-system sandbox for arbitrary code execution.

Documents are split into semantic chunks: sentences are embedded, and a new chunk starts at large shifts in meaning (250–1,000 characters).

### Answering

`/ask` and `/ask/stream` call forge at temperature 0 with atlas's one forge key, marked `delegate: true` in forge's configuration, and names the tenant in `X-Forge-Subtenant`. forge therefore applies quotas, fair queueing and caching per tenant, with nothing to provision when a tenant is created or deleted. forge trusts atlas to name tenants correctly, so that key must stay on the server. The cache key covers the full prompt, including retrieved passages, so re-indexing a document invalidates cached answers. Follow-up questions are first rewritten into standalone questions. Questions about a whole document ("summarize this", "what is my document about") name no topic for search to match, so they also get 12 passages spaced evenly through the tenant's newest documents.

If the best passage scores below 0.25 cosine similarity (`ASK_MIN_SCORE`), atlas answers that the documents don't cover the question without calling the model. The threshold sits between the scores of answerable (0.42–0.72) and unanswerable (0.04–0.16) questions in the evaluation set.

### Security

On `/ask`:

- PII. Email addresses, phone numbers, SSNs and card numbers are redacted from the question and history before they reach the model.
- Injection. Questions that look like prompt-injection attempts are rejected with `400`. Such turns in the history are dropped instead, whichever role the client labels them with, and a follow-up rewritten by the model is checked again before it's used.
- Planted instructions. Retrieved passages containing instructions aimed at the model, in their text or their file name, are excluded from the prompt (indirect injection through uploaded documents). Extra passages are retrieved so the context isn't reduced.
- Credentials. API keys, passwords, tokens and whole private-key blocks in answers are masked. `/ask/stream` sends text only up to the last whitespace, masked, so a credential is never shown before it's complete enough to match.

Each action is reported in `security_warnings` and counted in the `security_events_total` metric. Raw text is never logged. A missing API key gets `401`, blank questions and searches are rejected before any embedding, and a malformed reply from the model becomes a `502`. Detection is pattern-based; see [Limitations](#limitations).

### Rate limits

Each tenant has two token buckets, enforced atomically in Redis:
- Uploads: 10, refilling at 12 per minute
- Queries (`/search`, `/ask`): 30, refilling at 1 per second

If Redis is unavailable during rate limiting, uploads return `503` and queries are allowed. If queue delivery fails after the PDF has committed, the API returns `202` and background reconciliation retries delivery.

## Configuration

Settings are read from the environment (see `app/config.py`). The most relevant:

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://atlas:atlas@localhost:5432/atlas` | Postgres connection |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis connection |
| `FORGE_BASE_URL` | `http://localhost:8080` | forge gateway |
| `FORGE_API_KEY` | `forge-atlas-localdev-key` | atlas's key on forge; must match a `delegate: true` entry in forge's tenants file |
| `ASK_MIN_SCORE` | `0.25` | Minimum passage score for `/ask` to call the model |
| `RATE_UPLOAD_CAPACITY`, `RATE_UPLOAD_REFILL_PER_S` | `10`, `0.2` | Upload bucket |
| `RATE_QUERY_CAPACITY`, `RATE_QUERY_REFILL_PER_S` | `30`, `1.0` | Query bucket |
| `WORKER_MAX_ATTEMPTS` | `3` | Crashed attempts before a document is dead-lettered |
| `WORKER_RECLAIM_MIN_IDLE_MS` | `120000` | Idle time before another worker claims an entry |
| `WORKER_RECOVERY_BATCH_SIZE` | `100` | Pending documents examined per reconciliation batch (1–1,000) |
| `WORKER_RECOVERY_INTERVAL_S` | `5` | Pause between complete reconciliation scans |

## Testing and verification

```bash
pip install -e '.[dev]'    # with the stack running for the database tests
make test                  # unit and database integration tests
make eval                  # retrieval and grounding evaluation
make drill                 # crash recovery
make drill-fairness        # cross-tenant fairness
make bench                 # load test
make verify                # tests, eval and drills; records the results shown on the System page
```

| Check | What it verifies | Latest result |
|---|---|---|
| Tests | Tenant isolation, worker delivery guarantees, queue recovery, PDF resource limits, fairness, `/ask` and its security layer, rate limits, MCP tools | 164 passing on Linux |
| Browser tests (`frontend/tests`) | The interface against the production build with API fixtures: each page with its loading, empty and error states, both themes, layouts from 320px wide, stale responses across sign-out | 163 smoke checks, 28 reliability checks, 6 session tests |
| `make eval` | 12 questions over a 10-page handbook, end to end: retrieval of the right page, answers grounded in it, and declining out-of-scope questions. Gate: 85%. | 100% relevance (hit@4), 100% grounded, hit@1 8/9 |
| `make eval` with `--judge-answers`, on Gemini | As above, and each answer must state the gold fact and cite the source on the right page as `[n]`. Needs a real model (see Quick start); not run in CI. | 9/9 answers correct, each citing the right page; 3/3 out-of-scope declined without a model call |
| `make drill` | Kills the worker mid-document with `SIGKILL`, restarts it, and compares the result with an undisturbed run | Indexed once: same 562 chunks, no duplicates |
| `make drill-fairness` | A one-page upload from tenant B while tenant A has six large documents queued | B waited 7.1s (44.2s with a single shared queue) |
| `make bench` | 50 searches and 10 questions per second for 60s. Gate: under 1% errors, p95 under 250 ms and 500 ms. | 0 errors in 3,599 requests; p95 24 ms (`/search`), 31 ms (`/ask`). See [benchmarks/2026-10-28](benchmarks/2026-10-28). |

Database tests run against a real pgvector instance. CI runs lint and tests, builds the interface and runs the browser tests, then starts the full stack and gates on the evaluation, both drills and the benchmark.

### Sample runs

The evaluation with answers judged on Gemini (`gemini-flash-lite-latest`), run locally on 2026-10-29:

<img src="docs/images/eval-gemini.png" alt="Evaluation output: 12 of 12 questions pass, with each answer citing its handbook page" width="820">

The crash-recovery drill: the worker is killed with `SIGKILL` partway through a 300-page document, restarted, and checked against an undisturbed run of the same PDF:

<img src="docs/images/drill.png" alt="Kill-the-worker drill: all seven exactly-once checks pass" width="820">

The fairness drill: tenant B's one-page upload waits for tenant A's document in progress, not for A's whole backlog:

<img src="docs/images/fairness.png" alt="Noisy-neighbour drill: tenant B waited 7.1 seconds against a 23.1 second limit" width="820">

The load test on a GitHub-hosted runner ([CI run 40813987003](https://github.com/harshit-ojha0324/atlas/actions/runs/40813987003)), 30s at 50 searches and 10 questions per second:

<img src="docs/images/bench.png" alt="k6 benchmark output from CI: all thresholds pass, 0 errors in 1,801 requests" width="820">

## Limitations

- CI runs against mock models, so it gates retrieval and grounding but not answer content. Answer content is checked with `--judge-answers` against a real model, run manually (last result: 9/9 on `gemini-flash-lite-latest`). The evaluation set is 12 questions over one short document.
- Each document is embedded twice during ingestion (per sentence for chunking, then per chunk).
- Fair scheduling is per document; a very large PDF occupies a worker until it finishes.
- Whole-document questions ("summarize this") are answered from 12 passages spread through the document, a sample rather than a full read, and are recognised from a word list.
- PII and injection detection are pattern-based. Ten-digit numbers such as order IDs are redacted as phone numbers.
- `/ask` and the MCP `ask` tool return the whole answer at once; only `/ask/stream` streams. Gemini Flash-Lite sends short answers in a few large pieces, so streaming mostly helps with long answers.
- The web interface's browser tests run in CI against the production build with isolated API fixtures. They cover interface behavior and API contracts; the stack job separately verifies ingestion and retrieval. See [frontend test instructions](frontend/tests/README.md).
- There is no command to delete a tenant.
- Every tenant gets the same forge quota and weight, set on atlas's entry in forge's tenants file.

## Repository layout

```
app/
  main.py                 application setup
  config.py               settings
  worker.py               ingestion worker
  mcp_server.py           MCP server
  api/                    routes and dependencies (auth, rate limits)
  core/                   chunking, embeddings, retrieval, answering, security, rate limiter
  models/                 database models
  scripts/create_tenant.py, new_key.py
frontend/                 web interface (React, Vite)
migrations/               Alembic migrations
scripts/                  evaluation, drills, benchmark, shared helpers
bench/                    k6 load test
benchmarks/               recorded benchmark results
docs/images/              screenshots used in this README
tests/
deploy/                   forge tenant configuration (local development)
```

## Acknowledgements

atlas reuses components from earlier projects: the gateway from [forge](https://github.com/harshit-ojha0324/forge); the Redis Streams worker and token-bucket limiter from [shrtr](https://github.com/harshit-ojha0324/shrtr); the chunker, prompts, security patterns, evaluation set, and the starting point for the web interface's upload and chat logic from [Gemini-Powered-RAG-System](https://github.com/harshit-ojha0324/Gemini-Powered-RAG-System); and the MCP server structure from [smart-city-navigator](https://github.com/harshit-ojha0324/smart-city-navigator).
