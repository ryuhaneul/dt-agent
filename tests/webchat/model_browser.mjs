import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const config = JSON.parse(await fs.readFile(process.argv[2], 'utf8'));
const { chromium } = await import(pathToFileURL(path.resolve(process.env.DTW_PLAYWRIGHT_MODULE)));
const mime = { '.html': 'text/html', '.css': 'text/css', '.js': 'application/javascript', '.woff2': 'font/woff2', '.svg': 'image/svg+xml' };
const server = http.createServer(async (request, response) => {
  const { pathname } = new URL(request.url, 'http://localhost');
  const name = pathname === '/' ? 'index.html' : pathname.replace(/^\/static\//, '');
  try {
    const body = await fs.readFile(path.join(config.static, name));
    const csp = name === 'starflow/base-stars.html' ? config.starflowCsp : config.csp;
    response.writeHead(200, { 'Content-Type': mime[path.extname(name)] || 'application/octet-stream', 'Content-Security-Policy': csp });
    response.end(body);
  } catch {
    response.writeHead(404).end();
  }
});
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const origin = `http://127.0.0.1:${server.address().port}`;
const strings = config.locales.ko;

const efforts = ['low', 'medium', 'high', 'xhigh', 'max'];
const models = (ids, list = efforts) => ids.map(id => ({ id, label: id, efforts: list }));
const OPTIONS = [
  { provider: 'claude', models: models(['haiku', 'opus']) },
  { provider: 'codex', models: [{ id: 'codex-two-levels', label: 'Codex Two Levels', efforts: ['low', 'high'] }] },
  { provider: 'gemini', models: models(['pro'], []) },
  { provider: 'grok', models: models(['grok'], ['low', 'medium', 'high']) },
];
const at = '2026-01-02T00:00:00.000Z';
const entry = { id: 'entry-1', seq: 1, ts: at, role: 'bot', source: 'web', text: 'Hello.', has_attachments: false };
const topic = (tid, name, model, effort, extra = {}) => ({
  tid, chat_id: 1, topic_id: 2, name, group: 'telegram', count: 1, unread: 0, imported_count: 0, created_at: at,
  last_ts: at, preview: 'Preview', read_only: false, renamable: false, deletable: false, busy: false, model, effort, ...extra,
});

async function open(browser, width) {
  const context = await browser.newContext({ viewport: { width, height: 900 } });
  const page = await context.newPage(), errors = [];
  const server = {
    topics: [topic('1.2', 'Alpha', 'opus', 'xhigh'), topic('1.3', 'Beta', 'haiku', 'high', { read_only: true }),
      topic('unknown', 'Unknown', null, null, { group: 'unknown', read_only: true })],
    topic: { model: 'opus', provider: 'claude', effort: 'xhigh' },
    fallback: { model: 'haiku', provider: 'claude', effort: 'high' },
    options: OPTIONS, status: 200, hold: null, calls: [],
  };
  page.on('pageerror', error => errors.push(String(error)));
  await page.addInitScript(() => {
    window.violations = [];
    document.addEventListener('securitypolicyviolation', event => window.violations.push(event.violatedDirective));
  });
  await page.routeWebSocket('**/api/ws', () => {});
  await page.route('**/api/**', async route => {
    const request = route.request(), url = new URL(request.url()), method = request.method();
    const fulfill = (json, status = 200) => route.fulfill({ status, json });
    if (url.pathname.endsWith('/messages')) return fulfill({ entries: [entry], has_more: false });
    const target = url.pathname === '/api/model' ? 'fallback' : url.pathname.endsWith('/model') ? 'topic' : null;
    if (target) {
      const body = method === 'PUT' ? request.postDataJSON() : null;
      server.calls.push([method, url.pathname, body]);
      const { hold, status } = server;
      if (hold) await hold;
      if (status !== 200) return fulfill({ error: status === 409 ? 'web_turn_running' : 'generic' }, status);
      if (body) {
        server[target] = { ...server[target], ...body };
        if (target === 'topic') Object.assign(server.topics[0], body);
      }
      return fulfill({ ...server[target], options: server.options });
    }
    switch (url.pathname) {
      case '/api/i18n': {
        const lang = url.searchParams.get('lang') || 'ko';
        return fulfill({ lang, strings: config.locales[lang] });
      }
      case '/api/auth/state':
        return fulfill({ authenticated: true, csrf: 'fixture', bridge_up: true, password_configured: true, totp_configured: true });
      case '/api/topics': return fulfill({ topics: server.topics });
      case '/api/state': return fulfill({ telegram: { state: 'up' }, bot: { up: true }, outbox: { pending: 0 }, web_sessions: 1 });
      case '/api/outbox': return fulfill({ items: [] });
      case '/api/commands': return fulfill({ commands: [] });
      default: return fulfill({ seen: 1 });
    }
  });
  await page.goto(origin);
  await page.locator('#thread [data-entry-seq="1"]').waitFor();
  return { context, page, errors, server };
}

const isOpen = page => page.locator('#modelDlg').evaluate(node => node.open);
const pressed = page => page.locator('#modelDlg .ac-chip[aria-pressed="true"]').evaluateAll(nodes => nodes.map(node => node.dataset.key));
const tab = (page, name) => page.locator(`#modelDlg [data-key="tab:${name}"]`).click();
const chip = (page, key) => page.locator(`#modelDlg [data-key="${key}"]`).click();
const ready = page => page.locator('#modelTabs [data-key]').first().waitFor();
const state = async page => ({ effort: await page.locator('#modelEffort').isVisible(), save: await page.locator('#modelSave').isEnabled() });
async function openTopic(page) {
  await page.locator('#tModel').click();
  await ready(page);
}
async function close(page) {
  await page.locator('#modelClose').click();
  await page.locator('#modelDlg').waitFor({ state: 'hidden' });
}
function hold(server) {
  let release;
  server.hold = new Promise(resolve => { release = resolve; });
  return () => { release(); };
}

async function selection(page, server) {
  const header = page.locator('#tModel');
  assert.equal(await header.textContent(), `opus ${strings['model.effort_xhigh']}`);
  assert.equal(await header.getAttribute('aria-label'), `${strings['model.topic_title']}: opus ${strings['model.effort_xhigh']}`);

  const release = hold(server);
  await header.click();
  assert.equal(await page.locator('#modelSave').isDisabled(), true);
  release(); server.hold = null;
  await ready(page);
  assert.deepEqual(server.calls.at(-1), ['GET', '/api/topics/1.2/model', null]);
  assert.equal(await page.locator('#modelTitle').textContent(), strings['model.topic_title']);
  assert.equal(await page.locator('#modelContext').textContent(), 'Alpha');
  assert.equal(await page.locator('#modelNote').textContent(), strings['model.topic_note']);
  assert.equal(await page.locator('#modelNowValue').textContent(), `opus · ${strings['model.effort_xhigh']}`);
  assert.deepEqual(await pressed(page), ['model:opus', 'effort:xhigh']);

  // Keyboard: tabs and chips are buttons, and focus survives the rerender.
  await page.locator('#modelDlg [data-key="tab:gemini"]').focus();
  await page.keyboard.press('Enter');
  assert.equal(await page.evaluate(() => document.activeElement.dataset.key), 'tab:gemini');
  // A tab without the selection neither edits nor saves it.
  assert.deepEqual(await state(page), { effort: false, save: false });
  await tab(page, 'claude');
  assert.deepEqual(await pressed(page), ['model:opus', 'effort:xhigh']);
  assert.deepEqual(await state(page), { effort: true, save: true });

  // The level is kept across a model without levels.
  await tab(page, 'gemini');
  await page.locator('#modelDlg [data-key="model:pro"]').focus();
  await page.keyboard.press('Space');
  assert.equal(await page.evaluate(() => document.activeElement.dataset.key), 'model:pro');
  assert.deepEqual(await state(page), { effort: false, save: true });
  await tab(page, 'claude');
  await chip(page, 'model:opus');
  assert.deepEqual(await pressed(page), ['model:opus', 'effort:xhigh']);
  // Unsupported level without medium: the first one.
  await tab(page, 'codex');
  await chip(page, 'model:codex-two-levels');
  assert.deepEqual(await pressed(page), ['model:codex-two-levels', 'effort:low']);
  // Supported level: kept.
  await chip(page, 'effort:high');
  await tab(page, 'claude');
  await chip(page, 'model:haiku');
  assert.deepEqual(await pressed(page), ['model:haiku', 'effort:high']);
  // Unsupported level: medium.
  await chip(page, 'effort:max');
  await tab(page, 'grok');
  await chip(page, 'model:grok');
  assert.deepEqual(await pressed(page), ['model:grok', 'effort:medium']);
}

async function failuresAndSaves(page, server) {
  const dialog = page.locator('#modelDlg'), save = page.locator('#modelSave'), notice = page.locator('#modelNotice');
  for (const [status, key] of [[409, 'model.busy'], [503, 'error.generic']]) {
    server.status = status;
    await save.click();
    await notice.filter({ hasText: strings[key] }).waitFor();
    assert.equal(await isOpen(page), true);
    assert.deepEqual(await pressed(page), ['model:grok', 'effort:medium']);
    assert.equal(await save.isEnabled(), true);
    assert.equal(await dialog.evaluate(node => node.contains(document.activeElement)), true);
  }
  server.status = 200;
  await tab(page, 'gemini');
  await chip(page, 'model:pro');
  await save.click();
  await dialog.waitFor({ state: 'hidden' });
  assert.deepEqual(server.calls.at(-1), ['PUT', '/api/topics/1.2/model', { model: 'pro', effort: null }]);
  await page.waitForFunction(() => document.querySelector('#tModel').textContent === 'pro');
  assert.equal(await page.evaluate(() => document.activeElement.id), 'tModel');

  await page.locator('#gModel').click();
  await ready(page);
  assert.deepEqual(server.calls.at(-1), ['GET', '/api/model', null]);
  assert.equal(await page.locator('#modelTitle').textContent(), strings['model.default_title']);
  assert.equal(await page.locator('#modelContext').textContent(), strings['model.default_context']);
  assert.equal(await page.locator('#modelNowLabel').textContent(), strings['model.now_default']);
  assert.equal(await page.locator('#modelNote').textContent(), strings['model.default_note']);
  await chip(page, 'model:opus');
  await save.click();
  await dialog.waitFor({ state: 'hidden' });
  assert.deepEqual(server.calls.at(-1), ['PUT', '/api/model', { model: 'opus', effort: 'high' }]);
}

async function lateResponses(page, server) {
  // A read that answers after its dialog was closed.
  let release = hold(server);
  await page.locator('#gModel').click();
  await close(page);
  server.hold = null;
  await openTopic(page);
  release();
  await page.waitForTimeout(150);
  assert.equal(await page.locator('#modelTitle').textContent(), strings['model.topic_title']);
  assert.equal(await page.locator('#modelNowLabel').textContent(), strings['model.now_topic']);
  // A save that answers after its dialog was closed leaves the next one open.
  release = hold(server);
  await page.locator('#modelSave').click();
  await close(page);
  server.hold = null;
  await page.locator('#gModel').click();
  await ready(page);
  release();
  await page.waitForTimeout(150);
  assert.equal(await isOpen(page), true);
  assert.equal(await page.locator('#modelTitle').textContent(), strings['model.default_title']);
  await close(page);
}

async function unlisted(page, server) {
  // The current model is gone: shown as is, nothing selected, its level kept for the next pick.
  server.topic = { model: 'gone-model', provider: 'codex', effort: 'high' };
  await openTopic(page);
  assert.equal(await page.locator('#modelNowValue').textContent(), `gone-model · ${strings['model.effort_high']}`);
  assert.deepEqual(await pressed(page), []);
  assert.equal(await page.locator('#modelTabs [aria-selected="true"]').textContent(), 'Claude');
  assert.deepEqual(await state(page), { effort: false, save: false });
  await chip(page, 'model:opus');
  assert.deepEqual(await pressed(page), ['model:opus', 'effort:high']);
  await close(page);

  // The model is listed but no longer takes the current level.
  server.topic = { model: 'codex-two-levels', provider: 'codex', effort: 'xhigh' };
  await openTopic(page);
  assert.deepEqual(await pressed(page), ['model:codex-two-levels']);
  assert.deepEqual(await state(page), { effort: true, save: false });
  await chip(page, 'effort:high');
  assert.deepEqual(await state(page), { effort: true, save: true });
  await close(page);

  server.topic = { model: 'opus', provider: 'claude', effort: 'high' };
  server.options = [OPTIONS[0], { provider: 'codex', models: [] }];
  await openTopic(page);
  await tab(page, 'codex');
  assert.equal(await page.locator('#modelList').textContent(), strings['model.no_models']);
  assert.deepEqual(await state(page), { effort: false, save: false });
  await tab(page, 'claude');
  assert.deepEqual(await pressed(page), ['model:opus', 'effort:high']);
  assert.deepEqual(await state(page), { effort: true, save: true });
  await close(page);
  server.options = OPTIONS;
}

async function closing(page) {
  const select = tid => page.evaluate(async tid => (await import('/static/js/topics.js')).selectTopic(tid), tid);
  await openTopic(page);
  await select('1.3');
  assert.equal(await isOpen(page), false);
  assert.equal(await page.locator('#tModel').isDisabled(), true);
  assert.equal(await page.locator('#tModel').textContent(), `haiku ${strings['model.effort_high']}`);
  await select('unknown');
  assert.equal(await page.locator('#tModel').isDisabled(), true);
  assert.equal(await page.locator('#tModel').textContent(), '—');
  await select('1.2');
  await page.locator('#gModel').click();
  await ready(page);
  await page.evaluate(async () => (await import('/static/js/router.js')).setAuthenticated(false));
  assert.equal(await isOpen(page), false);
}

const browser = await chromium.launch(config.chromium ? { executablePath: config.chromium } : {});
try {
  const desktop = await open(browser, 1280);
  await selection(desktop.page, desktop.server);
  await failuresAndSaves(desktop.page, desktop.server);
  await lateResponses(desktop.page, desktop.server);
  await unlisted(desktop.page, desktop.server);
  await closing(desktop.page);
  const mobile = await open(browser, 390);
  assert.equal(await mobile.page.locator('#tModel small').isHidden(), true);
  assert.equal(await mobile.page.locator('#tModel').getAttribute('aria-label'),
    `${strings['model.topic_title']}: opus ${strings['model.effort_xhigh']}`);
  for (const { context, page, errors } of [desktop, mobile]) {
    assert.deepEqual(await page.evaluate(() => window.violations), []);
    assert.deepEqual(errors, []);
    await context.close();
  }
} finally {
  await browser.close();
  server.close();
}
