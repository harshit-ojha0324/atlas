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

// fetch() that resolves to the parsed JSON body (null for 204) and rejects on
// non-2xx with the API's `detail` message as error.detail. A 429 says when to
// retry; 422 validation errors carry a list in `detail`, which isn't shown.
export default async function api(path, options = {}) {
  const key = getKey();
  const startedIn = session;
  const assertCurrent = () => {
    if (startedIn !== session || key !== getKey())
      throw new DOMException('The workspace session changed.', 'AbortError');
  };
  const res = await fetch(path, {
    ...options,
    headers: { ...options.headers, 'X-API-Key': key ?? '' },
  });
  assertCurrent();
  if (res.status === 204) return null;
  let data;
  try {
    data = await res.json();
  } catch {
    data = null;
  }
  // Reading a body is asynchronous too: a sign-out may happen after headers.
  assertCurrent();
  if (res.status === 401) onUnauthorized();
  if (!res.ok) {
    let detail = typeof data?.detail === 'string' ? data.detail : undefined;
    const retry = res.headers.get('Retry-After');
    if (detail && retry) detail += ` Try again in ${retry}s.`;
    throw Object.assign(new Error(`HTTP ${res.status}`), { status: res.status, detail });
  }
  if (data === null) throw new Error('The server returned an invalid response.');
  return data;
}
