// Focused regressions for session boundaries, overlapping reads, and failure states.
// Uses the same isolated browser setup as ui-smoke.cjs; never calls a live backend.
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const { chromium } = require('playwright');

const origin = process.env.ATLAS_UI_URL || 'http://127.0.0.1:5173';
const output = process.env.ATLAS_UI_SCREENSHOTS || '/tmp/atlas-ui-review';
const ready = (id, name) => ({ id, name, status: 'ready', pages: 1, chunk_count: 2 });
const defer = () => {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
};
let checks = 0;
function check(condition, label) {
  assert.ok(condition, label);
  checks++;
  console.log(`PASS ${label}`);
}

async function setup(browser, docs = [ready(1, 'Workspace A.pdf')]) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, reducedMotion: 'reduce' });
  await context.addInitScript(() => {
    if (!sessionStorage.getItem('atlas.apiKey')) sessionStorage.setItem('atlas.apiKey', 'fixture-a');
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async () => { throw new DOMException('Denied', 'NotAllowedError'); } },
    });
  });
  const page = await context.newPage();
  const state = { docs, nextList: null, nextDelete: null, deletes: 0, asks: 0, gatewayFailure: false, errors: [] };
  page.on('pageerror', (e) => state.errors.push(e.message));
  const reply = (route, body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
  await page.route('**/*', async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (!/^\/(documents(?:\/\d+)?|ask(?:\/stream)?|gateway|system|readyz)$/.test(path)) return route.continue();
    if (path === '/documents' && request.method() === 'GET') {
      if (state.nextList) {
        const delayed = state.nextList;
        state.nextList = null;
        delayed.started.resolve();
        const result = await delayed.promise;
        await reply(route, result.body, result.status || 200);
        delayed.finished.resolve();
        return;
      }
      return reply(route, request.headers()['x-api-key'] === 'fixture-b' ? [ready(2, 'Workspace B.pdf')] : state.docs);
    }
    if (request.method() === 'DELETE') {
      state.deletes++;
      if (state.nextDelete) await state.nextDelete.promise;
      state.docs = state.docs.filter((doc) => String(doc.id) !== path.split('/').pop());
      return route.fulfill({ status: 204 });
    }
    if (path === '/ask/stream') {
      state.asks++;
      const done = { answer: 'The policy allows 25 days.', sources: [], security_warnings: [], forge_backend: 'gemini' };
      return route.fulfill({
        status: 200,
        contentType: 'text/event-stream',
        body: [['sources', { sources: [] }], ['delta', { text: 'The policy allows ' }], ['done', done]]
          .map(([name, data]) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`)
          .join(''),
      });
    }
    if (path === '/gateway') return reply(route, {}, state.gatewayFailure ? 503 : 200);
    if (path === '/readyz') return reply(route, { postgres: 'ok', redis: 'ok', forge: 'ok' });
    return reply(route, {});
  });
  await page.goto(origin);
  await page.getByRole('button', { name: 'Sign out', exact: true }).waitFor();
  await page.waitForFunction(() => document.querySelector('.connection')?.textContent.includes('document'));
  return { context, page, state };
}

const holdList = (state) => {
  const pending = { ...defer(), started: defer(), finished: defer() };
  state.nextList = pending;
  return pending;
};
const nav = (page, name) => page.getByRole('navigation').getByRole('link', { name }).click();
const settle = async (page, pending) => {
  await pending.finished.promise;
  await page.waitForTimeout(100); // Let the delivered fetch and React update settle.
};

(async () => {
  await fs.mkdir(output, { recursive: true });
  const browser = await chromium.launch({ headless: true, executablePath: process.env.ATLAS_CHROMIUM_PATH || undefined });
  try {
    for (const status of [200, 401]) {
      const { context, page, state } = await setup(browser);
      const pending = holdList(state);
      await nav(page, /Library/);
      await pending.started.promise;
      await page.getByRole('button', { name: 'Sign out', exact: true }).click();
      await page.getByLabel('Workspace API key').fill('fixture-b');
      await page.getByRole('button', { name: 'Enter your workspace' }).click();
      await page.getByText('Workspace B.pdf', { exact: true }).waitFor();
      pending.resolve({ status, body: status === 200 ? [ready(1, 'Private A.pdf')] : { detail: 'Invalid key' } });
      await settle(page, pending);
      check(await page.getByText('Workspace B.pdf', { exact: true }).isVisible(), `late ${status} cannot replace or sign out the new workspace`);
      check((await page.getByText('Private A.pdf', { exact: true }).count()) === 0, 'old workspace data stays absent');
      check(state.errors.length === 0, 'workspace switch has no runtime errors');
      await context.close();
    }

    {
      const { context, page, state } = await setup(browser, [ready(1, 'Old.pdf'), ready(2, 'Keep.pdf')]);
      const pending = holdList(state);
      await nav(page, /Library/);
      await pending.started.promise;
      state.docs = [ready(2, 'Keep.pdf')];
      await nav(page, 'Ask Atlas');
      await page.getByText('1 document ready', { exact: true }).waitFor();
      pending.resolve({ body: [ready(1, 'Old.pdf'), ready(2, 'Keep.pdf')] });
      await settle(page, pending);
      check(await page.getByText('1 document ready', { exact: true }).isVisible(), 'older refresh cannot restore deleted documents');
      await context.close();
    }

    for (const status of ['pending', 'failed']) {
      const { context, page, state } = await setup(browser, [{ id: 1, name: 'Handbook.pdf', status, error: 'No readable text found.' }]);
      const heading = status === 'pending' ? 'Your documents are processing' : 'Your documents need attention';
      await page.getByText(heading, { exact: true }).waitFor();
      check((await page.getByText('Add your first PDF, then ask about it.', { exact: true }).count()) === 0, `${status} library is not called empty`);
      check(await page.getByRole('textbox', { name: 'Your question' }).isDisabled(), `${status} library keeps asking disabled`);
      for (const width of [1440, 390, 320]) {
        await page.setViewportSize({ width, height: width < 500 ? 844 : 1000 });
        check(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${status} state fits ${width}px`);
        await page.screenshot({ path: `${output}/ask-${status}-${width}.png`, fullPage: true });
      }
      check(state.errors.length === 0, `${status} state has no runtime errors`);
      await context.close();
    }

    {
      const { context, page, state } = await setup(browser, [ready(1, 'One.pdf'), ready(2, 'Two.pdf')]);
      await page.getByRole('textbox', { name: 'Your question' }).fill('How much leave?');
      await page.locator('.composer form').evaluate((form) => {
        form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
        form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      });
      await page.getByText('Answered by Gemini', { exact: true }).waitFor();
      check(state.asks === 1, 'duplicate submit events send one question');
      await page.getByRole('button', { name: 'Copy answer', exact: true }).click();
      await page.getByRole('alert').filter({ hasText: 'Copy failed.' }).waitFor();
      check(true, 'clipboard denial gives an announced answer-copy error');
      await page.screenshot({ path: `${output}/answer-copy-error-desktop.png`, fullPage: true });
      for (const width of [390, 320]) {
        await page.setViewportSize({ width, height: 844 });
        check(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `conversation and copy error fit ${width}px`);
        await page.screenshot({ path: `${output}/answer-copy-error-${width}.png`, fullPage: true });
      }
      await page.setViewportSize({ width: 1440, height: 1000 });
      state.gatewayFailure = true;
      await nav(page, 'Gateway');
      await page.getByText('This page couldn’t be loaded. Values are unknown. Retrying automatically.', { exact: true }).waitFor();
      check(!(await page.locator('.view:not([hidden])').innerText()).includes('Loading…'), 'failed dashboard load stops saying loading');
      await page.getByRole('button', { name: 'Copy ask example', exact: true }).click();
      await page.getByRole('alert').filter({ hasText: 'Select the code above' }).waitFor();
      check(true, 'clipboard denial gives an announced code-copy error');
      await nav(page, /Library/);
      state.nextDelete = defer();
      page.once('dialog', (dialog) => dialog.accept());
      await page.getByRole('button', { name: 'Delete One.pdf', exact: true }).click();
      check(await page.getByRole('button', { name: 'Delete Two.pdf', exact: true }).isDisabled(), 'all deletion controls stay disabled during a pending deletion');
      state.nextDelete.resolve();
      await page.getByText('One.pdf', { exact: true }).waitFor({ state: 'hidden' });
      check(state.deletes === 1 && await page.getByRole('button', { name: 'Delete Two.pdf', exact: true }).isEnabled(), 'delete completion restores the remaining control');
      check(state.errors.length === 0, 'changed failure flows have no runtime errors');
      await context.close();
    }
    console.log(`\n${checks} focused checks passed. Screenshots: ${output}`);
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
