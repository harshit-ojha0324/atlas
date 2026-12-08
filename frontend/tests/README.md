# Frontend regression checks

`ui-smoke.cjs` runs a real Chromium browser against the frontend with intercepted,
isolated API fixtures. It never authenticates against the backend or changes a
real workspace. Fixtures live only in this test; the application always uses its
original API service.

Start Vite from `frontend/`:

```sh
npm run dev -- --host 127.0.0.1
```

With Playwright and its matching Chromium installed in your development
environment, run from the repository root:

```sh
node frontend/tests/ui-smoke.cjs
node frontend/tests/reliability.cjs
```

The API session-boundary unit tests need only Node.js:

```sh
node --test frontend/tests/api.test.mjs
```

If Playwright is provided by an external toolchain, use `NODE_PATH` to point to
that toolchain's `node_modules` directory.

Optional environment variables:

- `ATLAS_UI_URL`: frontend URL (default `http://127.0.0.1:5173`).
- `ATLAS_CHROMIUM_PATH`: path to an existing compatible Chromium executable.
- `ATLAS_UI_SCREENSHOTS`: screenshot directory (default `/tmp/atlas-ui-review`).

Coverage includes sign-in and invalid/expired keys, session storage and sign-out,
question/follow-up payloads, safe answer formatting, keyboard-accessible sources,
security warnings, rate limits, document search/status filters, invalid and
oversized files, multipart upload, processing polls, drag-and-drop concurrency,
delete cancellation/success/failure, connectivity recovery, outages on first
load, empty states, conversation retention between sections, answer placement,
formatting and announcement, streamed answers, Stop and broken streams, citations that open their source and return,
retained failed questions, view URLs with Back,
reload and per-view scroll, starter cards staying clear of the composer from
600 to 1080 pixels tall, live numbers on Gateway and System with unknowns shown as unknown, the seven-click easter egg
and the titan scene following app state, reduced motion, and responsive layouts
at 320, 390, 768, 1024, and 1440 pixels.

These checks verify frontend behavior and API request compatibility. They do not
replace a live backend test of PDF ingestion, retrieval, or model generation.

The focused reliability suite covers late responses after workspace changes,
out-of-order library refreshes, pending-only and failed-only libraries, duplicate
question submissions, clipboard denial, unavailable dashboards, and deletion
locking. Both browser suites can run against `npm run preview` by setting
`ATLAS_UI_URL` to the preview URL.

## Continuous integration

The `frontend` job in `.github/workflows/ci.yml` runs on pushes to `main` and pull
requests. It installs the committed npm lockfile, builds the frontend, runs the
Node session tests, and runs both browser suites against the production preview.
The preview binds to localhost on a fixed port, and the job waits for it to answer
before opening Chromium. It stops the preview when the checks finish.

CI installs Playwright **1.62.1** in a temporary toolchain outside the project and
downloads that version’s matching Chromium and Linux system libraries. It does
not add a browser-testing dependency to the application. Node **22** runs the
build and tests.

For a comparable local run, install the same toolchain in a temporary directory:

```sh
ATLAS_BROWSER_TOOLS=$(mktemp -d)
npm install --prefix "$ATLAS_BROWSER_TOOLS" --no-save --package-lock=false playwright@1.62.1
node "$ATLAS_BROWSER_TOOLS/node_modules/playwright/cli.js" install chromium
export NODE_PATH="$ATLAS_BROWSER_TOOLS/node_modules"
export ATLAS_UI_URL=http://127.0.0.1:4173
npm ci --prefix frontend
npm run build --prefix frontend
node --test frontend/tests/api.test.mjs
npm run preview --prefix frontend -- --host 127.0.0.1 --port 4173 --strictPort
```

Run the two browser commands above in a second terminal with the same `NODE_PATH`
and `ATLAS_UI_URL`. Linux machines may also need Playwright’s
`install --with-deps chromium` command for system libraries.

Failed CI runs retain a `frontend-diagnostics` artifact for seven days, containing
the preview and test logs plus screenshots captured before the failure. The
browser suites use fixtures throughout; this job does not exercise live PDF
ingestion, retrieval, or model generation.
