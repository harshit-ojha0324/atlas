import assert from 'node:assert/strict';
import { beforeEach, test } from 'node:test';
import api, { clearKey, getKey, setKey, setUnauthorizedHandler, streamEvents } from '../src/services/api.js';

let unauthorized;
beforeEach(() => {
  const values = new Map();
  globalThis.sessionStorage = {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };
  unauthorized = 0;
  setUnauthorizedHandler(() => { unauthorized++; clearKey(); });
  setKey('workspace-a');
});

const deferred = () => {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
};

for (const status of [200, 401]) {
  test(`late ${status} from another workspace is discarded without signing out`, async () => {
    const response = deferred();
    globalThis.fetch = () => response.promise;
    const request = api('/documents');
    const rejected = assert.rejects(request, { name: 'AbortError' });
    clearKey();
    setKey('workspace-b');
    response.resolve(Response.json(status === 200 ? [{ name: 'Private A.pdf' }] : {}, { status }));
    await rejected;
    assert.equal(getKey(), 'workspace-b');
    assert.equal(unauthorized, 0);
  });
}

test('signing back into the same workspace also invalidates earlier requests', async () => {
  const response = deferred();
  globalThis.fetch = () => response.promise;
  const request = api('/documents');
  const rejected = assert.rejects(request, { name: 'AbortError' });
  clearKey();
  setKey('workspace-a');
  response.resolve(Response.json([], { status: 200 }));
  await rejected;
});

test('a session switch while the response body loads discards the body', async () => {
  const body = deferred();
  const started = deferred();
  globalThis.fetch = async () => ({
    status: 200, ok: true,
    json: () => { started.resolve(); return body.promise; },
  });
  const request = api('/documents');
  const rejected = assert.rejects(request, { name: 'AbortError' });
  await started.promise;
  setKey('workspace-b');
  body.resolve([{ name: 'Private A.pdf' }]);
  await rejected;
});

test('a current unauthorized response signs out and preserves the API error', async () => {
  globalThis.fetch = async () => Response.json({ detail: 'Invalid API key' }, { status: 401 });
  await assert.rejects(api('/documents'), { status: 401, detail: 'Invalid API key' });
  assert.equal(unauthorized, 1);
  assert.equal(getKey(), null);
});

test('a non-JSON successful response fails instead of returning unusable data', async () => {
  globalThis.fetch = async () => new Response('<html>proxy page</html>', { status: 200 });
  await assert.rejects(api('/documents'), /invalid response/);
});

const sse = (...events) => events.map(([name, data]) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`).join('');
const streamOf = (...chunks) => new Response(new ReadableStream({
  start(controller) {
    for (const chunk of chunks) controller.enqueue(new TextEncoder().encode(chunk));
    controller.close();
  },
}), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });

test('a stream delivers each event in order, even when split across chunks', async () => {
  const body = sse(['sources', { sources: [] }], ['delta', { text: 'Hel' }], ['delta', { text: 'lo ' }], ['done', { answer: 'Hello' }]);
  globalThis.fetch = async () => streamOf(body.slice(0, 7), body.slice(7, 40), body.slice(40));
  const seen = [];
  await streamEvents('/ask/stream', { method: 'POST' }, (name, data) => seen.push([name, data]));
  assert.deepEqual(seen.map(([name]) => name), ['sources', 'delta', 'delta', 'done']);
  assert.equal(seen[3][1].answer, 'Hello');
});

test('a stream refused before it starts rejects like any request', async () => {
  globalThis.fetch = async () => Response.json({ detail: 'Query rate limit exceeded.' }, { status: 429, headers: { 'Retry-After': '3' } });
  await assert.rejects(streamEvents('/ask/stream', {}, () => {}), { status: 429, detail: 'Query rate limit exceeded. Try again in 3s.' });
  globalThis.fetch = async () => Response.json({ detail: 'Invalid API key' }, { status: 401 });
  await assert.rejects(streamEvents('/ask/stream', {}, () => {}), { status: 401 });
  assert.equal(unauthorized, 1);
});

test('a workspace switch mid-stream stops it, and nothing more is delivered', async () => {
  let push;
  globalThis.fetch = async () => new Response(new ReadableStream({ start(controller) { push = controller; } }), { status: 200 });
  const seen = [];
  const request = streamEvents('/ask/stream', {}, (name) => seen.push(name));
  const rejected = assert.rejects(request, { name: 'AbortError' });
  await new Promise((resolve) => setTimeout(resolve, 0));
  push.enqueue(new TextEncoder().encode(sse(['delta', { text: 'Private A ' }])));
  await new Promise((resolve) => setTimeout(resolve, 0));
  setKey('workspace-b');
  push.enqueue(new TextEncoder().encode(sse(['delta', { text: 'more of A' }])));
  await rejected;
  assert.deepEqual(seen, ['delta']);
});
