// Same-origin calls to atlas's API, as the signed-in tenant. The API key lives
// in sessionStorage: it lasts for this tab and is gone when the tab closes.
const KEY = 'atlas.apiKey';

// forge's backend ids, as names
export const BACKENDS = { gemini: 'Gemini', vllm: 'vLLM', cache: 'Cache' };

export const getKey = () => sessionStorage.getItem(KEY);
// Even signing back in with the same key starts a new session for in-flight reads.
let session = 0;
export const getSession = () => session;
export const setKey = (key) => { session++; sessionStorage.setItem(KEY, key); };
export const clearKey = () => { session++; sessionStorage.removeItem(KEY); };

// Set by App: called when the API rejects the key, so the UI signs out.
let onUnauthorized = () => {};
export const setUnauthorizedHandler = (fn) => { onUnauthorized = fn; };

// The key a request starts with, and a check that throws an AbortError once the
// workspace has changed: a late reply must never land in another session.
function guard() {
  const key = getKey();
  const startedIn = session;
  return {
    key,
    assertCurrent: () => {
      if (startedIn !== session || key !== getKey())
        throw new DOMException('The workspace session changed.', 'AbortError');
    },
  };
}

// Reject with the API's `detail` message as error.detail. A 429 says when to
// retry; 422 validation errors carry a list in `detail`, which isn't shown.
function fail(res, data) {
  if (res.status === 401) onUnauthorized();
  let detail = typeof data?.detail === 'string' ? data.detail : undefined;
  const retry = res.headers.get('Retry-After');
  if (detail && retry) detail += ` Try again in ${retry}s.`;
  throw Object.assign(new Error(`HTTP ${res.status}`), { status: res.status, detail });
}

const readJson = async (res) => {
  try {
    return await res.json();
  } catch {
    return null;
  }
};

// fetch() that resolves to the parsed JSON body (null for 204) and rejects on
// non-2xx, as fail() describes.
export default async function api(path, options = {}) {
  const { key, assertCurrent } = guard();
  const res = await fetch(path, {
    ...options,
    headers: { ...options.headers, 'X-API-Key': key ?? '' },
  });
  assertCurrent();
  if (res.status === 204) return null;
  const data = await readJson(res);
  // Reading a body is asynchronous too: a sign-out may happen after headers.
  assertCurrent();
  if (!res.ok) fail(res, data);
  if (data === null) throw new Error('The server returned an invalid response.');
  return data;
}

// A request answered with server-sent events: onEvent(name, data) for each one
// as it arrives, data parsed from JSON. Failures before the stream starts reject
// as api() does. Aborting `options.signal`, or a workspace change, stops reading
// and rejects with an AbortError.
export async function streamEvents(path, options, onEvent) {
  const { key, assertCurrent } = guard();
  const res = await fetch(path, {
    ...options,
    headers: { ...options.headers, 'X-API-Key': key ?? '' },
  });
  assertCurrent();
  if (!res.ok) {
    const data = await readJson(res);
    assertCurrent();
    fail(res, data);
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  try {
    for (;;) {
      const { value, done } = await reader.read();
      assertCurrent();
      if (done) return;
      buffer += decoder.decode(value, { stream: true });
      for (let end = buffer.indexOf('\n\n'); end >= 0; end = buffer.indexOf('\n\n')) {
        const block = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        const name = block.match(/^event: (.*)$/m)?.[1];
        const data = block.match(/^data: (.*)$/m)?.[1];
        if (name && data) onEvent(name, JSON.parse(data));
      }
    }
  } finally {
    reader.cancel().catch(() => {}); // stop downloading what no one will read
  }
}
