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

const at = minute => new Date(Date.UTC(2026, 0, 2, 0, minute)).toISOString();
const entry = (tid, seq, minute, text) => ({
  id: `${tid}-${seq}`, seq, ts: at(minute), role: seq % 2 ? 'user' : 'bot', source: 'web', text, has_attachments: false,
});
// Matches at seq 5 (outside the first history page), 150 and 238.
const alpha = Array.from({ length: 240 }, (_, index) => entry('1.2', index + 1, index * 10,
  [5, 150, 238].includes(index + 1) ? `Filler line with a **Needle** <img src=x> at ${index + 1}.` : `Filler line ${index + 1}.`));
const beta = [entry('1.3', 1, 1600, 'A needle in the other topic.'), entry('1.3', 2, 1601, 'Nothing here.')];
beta[1].role = 'event'; beta[1].kind = 'background';
// Messages taller than the thread: one with a visible match near its end, one matching only across markup.
const tall = lines => `${Array.from({ length: lines }, (_, index) => `Paragraph ${index + 1}.`).join('\n\n')}`;
beta.push(entry('1.3', 3, 1602, `${tall(60)}\n\nThe deep word sits here.\n\n${tall(8)}`));
beta.push(entry('1.3', 4, 1603, `split **across** markup\n\n${tall(60)}`));
const histories = { '1.2': alpha, '1.3': beta };
const topics = [['1.2', 'Alpha', false], ['1.3', 'Beta', true], ['1.4', 'Needle drawer', false]].map(([tid, name, readOnly]) => ({
  tid, chat_id: 1, topic_id: Number(tid.slice(2)), name, group: 'telegram', count: histories[tid]?.length ?? 0,
  unread: 0, imported_count: 0, created_at: at(0), last_ts: at(2400), preview: 'Preview', read_only: readOnly,
  renamable: false, deletable: false, busy: false,
}));

async function mockChat(page, holds) {
  await page.routeWebSocket('**/api/ws', () => {});
  await page.route('**/api/**', async route => {
    const request = route.request(), url = new URL(request.url());
    const fulfill = json => route.fulfill({ json });
    const messages = url.pathname.match(/^\/api\/topics\/([^/]+)\/messages$/);
    if (messages) {
      const before = Number(url.searchParams.get('before') ?? Infinity);
      const eligible = (histories[messages[1]] ?? []).filter(item => item.seq < before);
      return fulfill({ entries: eligible.slice(-100), has_more: eligible.length > 100 });
    }
    switch (url.pathname) {
      case '/api/i18n': {
        const lang = url.searchParams.get('lang') || 'ko';
        return fulfill({ lang, strings: config.locales[lang] });
      }
      case '/api/auth/state':
        return fulfill({ authenticated: true, csrf: 'fixture', bridge_up: true, password_configured: true, totp_configured: true });
      case '/api/topics': return fulfill({ topics });
      case '/api/state': return fulfill({ telegram: { state: 'up' }, bot: { up: true }, outbox: { pending: 0 }, web_sessions: 1 });
      case '/api/outbox': return fulfill({ items: [] });
      case '/api/commands': return fulfill({ commands: [] });
      case '/api/search': {
        const q = url.searchParams.get('q').toLowerCase(), tid = url.searchParams.get('tid');
        const hits = Object.entries(histories).filter(([key]) => !tid || key === tid)
          .flatMap(([key, items]) => items.filter(item => item.text.toLowerCase().includes(q))
            .map(item => ({ tid: key, seq: item.seq, ts: item.ts, role: item.role, snippet: item.text })))
          .sort((a, b) => b.ts.localeCompare(a.ts)).slice(0, 50);
        if (holds.has(q)) await holds.get(q);
        return fulfill({ hits });
      }
      default: return fulfill({ seen: 0 });
    }
  });
}

const focused = page => page.evaluate(() => document.activeElement.id);
const marks = page => page.evaluate(() => ({
  found: [...document.querySelectorAll('#thread .found')].map(node => node.dataset.entrySeq),
  others: CSS.highlights.get('find')?.size ?? 0,
  now: CSS.highlights.get('find-now')?.size ?? 0,
}));
// The found message must sit inside the thread with 16px to spare above and below.
async function waitFound(page, seq) {
  await page.waitForFunction(seq => {
    const found = document.querySelector(`#thread .found[data-entry-seq="${seq}"]`);
    if (!found) return false;
    const node = found.getBoundingClientRect(), thread = document.querySelector('#thread').getBoundingClientRect();
    return node.top - thread.top >= 16 && thread.bottom - node.bottom >= 16;
  }, seq);
}
async function position(page, text) {
  await page.waitForFunction(text => document.querySelector('#findCount').textContent === text, text);
}

async function inTopic(page) {
  const toggle = page.locator('#tSearch'), input = page.locator('#findQ');
  assert.equal(await page.locator('#find').isHidden(), true);
  await toggle.click();
  assert.equal(await focused(page), 'findQ');
  assert.equal(await toggle.getAttribute('aria-pressed'), 'true');

  await input.fill('needle');
  await position(page, '1 / 3');
  await waitFound(page, 238);
  assert.equal(await focused(page), 'findQ');
  assert.equal(await page.locator('#findHits .hit').count(), 3);
  assert.equal(await page.locator('#findHits img').count(), 0);
  assert.equal(await page.locator('#findHits mark').first().textContent(), 'Needle');
  assert.equal(await page.locator('#findHits .who').first().textContent(), strings['search.role_bot']);
  assert.deepEqual((await marks(page)).found, ['238']);
  assert.equal((await marks(page)).now, 1);
  assert.ok(await page.locator('#findHits').evaluate(node => node.clientHeight <= Math.min(232, innerWidth <= 760 ? innerHeight * 0.33 : 232)));

  // An IME composition must not move.
  await input.evaluate(node => node.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true })));
  await position(page, '1 / 3');
  await input.press('Enter');
  await position(page, '2 / 3');
  await waitFound(page, 150);
  assert.equal(await focused(page), 'findQ');
  await input.press('Shift+Enter');
  await position(page, '1 / 3');
  await waitFound(page, 238);
  await input.press('Shift+Enter');
  // Wraps to the oldest match, which is not loaded yet.
  await position(page, '3 / 3');
  await waitFound(page, 5);
  assert.equal(await focused(page), 'findQ');
  await page.locator('#findNext').click();
  await position(page, '1 / 3');
  await waitFound(page, 238);
  assert.equal(await focused(page), 'findNext');
  await page.locator('#findHits .hit').nth(1).click();
  await position(page, '2 / 3');
  await waitFound(page, 150);
  assert.equal(await focused(page), 'findQ');

  // A rerender and a replaced node keep the border and the highlights.
  await page.evaluate(async () => (await import('/static/js/chat.js')).renderThread());
  await waitFound(page, 150);
  assert.equal((await marks(page)).now, 1);
  await page.evaluate(() => {
    const thread = document.querySelector('#thread'), found = thread.querySelector('.found');
    const fresh = found.cloneNode(true);
    fresh.classList.remove('found');
    found.replaceWith(fresh);
  });
  await waitFound(page, 150);
  assert.equal((await marks(page)).now, 1);

  await input.press('Escape');
  assert.equal(await page.locator('#find').isHidden(), true);
  assert.equal(await focused(page), 'tSearch');
  assert.deepEqual(await marks(page), { found: [], others: 0, now: 0 });

  await toggle.click();
  assert.equal(await input.inputValue(), '');
  await input.fill('absent words');
  await position(page, '0 / 0');
  assert.equal(await page.locator('#findHits').textContent(), strings['search.no_results']);
  assert.equal(await page.locator('#findNext').isDisabled(), true);
  await input.fill('filler');
  await position(page, '1 / 50');
  assert.equal(await page.locator('#findHits .search-note').textContent(), strings['search.latest_only']);
  await page.locator('#findClose').click();
  assert.equal(await page.locator('#find').isHidden(), true);
  assert.deepEqual(await marks(page), { found: [], others: 0, now: 0 });
}

async function lateResponse(page, holds) {
  let release;
  holds.set('filler', new Promise(resolve => { release = resolve; }));
  await page.locator('#tSearch').click();
  const slow = page.waitForRequest(/\/api\/search\?q=filler/);
  await page.locator('#findQ').fill('filler');
  await slow;
  await page.locator('#findQ').fill('needle');
  await position(page, '1 / 3');
  const done = page.waitForResponse(/\/api\/search\?q=filler/);
  release();
  await (await done).finished();
  await page.waitForTimeout(100);
  await position(page, '1 / 3');
  holds.clear();
}

async function tallMessages(page) {
  await page.locator('#findQ').fill('deep word');
  await position(page, '1 / 1');
  await page.waitForFunction(() => {
    const found = document.querySelector('#thread .found[data-entry-seq="3"]');
    const range = [...(CSS.highlights.get('find-now') ?? [])][0];
    if (!found || !range) return false;
    const thread = document.querySelector('#thread').getBoundingClientRect(), line = range.getBoundingClientRect();
    return found.getBoundingClientRect().height > thread.height - 32
      && Math.abs((line.top + line.bottom) / 2 - (thread.top + thread.bottom) / 2) <= 2;
  });
  // The server matches the raw text; the rendered text has no such run, so the message starts 16px down.
  await page.locator('#findQ').fill('**across** markup');
  await position(page, '1 / 1');
  await page.waitForFunction(() => {
    const found = document.querySelector('#thread .found[data-entry-seq="4"]');
    if (!found) return false;
    const offset = found.getBoundingClientRect().top - document.querySelector('#thread').getBoundingClientRect().top;
    return Math.abs(offset - 16) <= 2;
  });
}

// On a low phone screen the match stays readable: the day line does not stick over it while searching.
async function lowScreen(page) {
  await page.locator('#tSearch').click();
  await page.locator('#findQ').fill('needle');
  await position(page, '1 / 3');
  // The older match has history below it, so the thread is still scrolled up after closing.
  await page.locator('#findNext').click();
  await position(page, '2 / 3');
  // The thread is too short for 16px margins here, so only the match itself is checked.
  await page.waitForFunction(() => {
    const thread = document.querySelector('#thread').getBoundingClientRect();
    const range = [...(CSS.highlights.get('find-now') ?? [])][0];
    if (!range || !document.querySelector('#thread .found[data-entry-seq="150"]')) return false;
    const match = range.getBoundingClientRect();
    return match.top >= thread.top && match.bottom <= thread.bottom;
  });
  assert.equal(await page.evaluate(() => {
    const match = [...CSS.highlights.get('find-now')][0].getBoundingClientRect();
    return [...document.querySelectorAll('#thread .day')].some(day => {
      const box = day.getBoundingClientRect();
      return box.top < match.bottom && box.bottom > match.top;
    });
  }), false);
  const day = page.locator('#thread .day').first();
  assert.equal(await day.evaluate(node => getComputedStyle(node).position), 'static');
  await page.locator('#findClose').click();
  await page.waitForFunction(() => getComputedStyle(document.querySelector('#thread .day')).position === 'sticky');
}

async function global(page, mobile) {
  const toggle = page.locator('#gSearch'), input = page.locator('#q');
  if (mobile) await page.locator('.chat-head [data-route="list"]').click();
  assert.equal(await input.isHidden(), true);
  await toggle.click();
  assert.equal(await focused(page), 'q');
  await input.fill('needle');
  await page.locator('#tlist .hitgrp').first().waitFor();
  // Name matches come first. Beta's hit is between Alpha's in time, yet each topic stays in one group.
  assert.deepEqual(await page.locator('#tlist > *').evaluateAll(nodes => nodes.map(node =>
    node.matches('.hit') ? node.dataset.seq : node.matches('.cell') ? node.dataset.tid
      : node.matches('.grp') ? node.querySelector('h3').textContent : node.textContent)),
  [strings['topic.group_telegram'], '1.4', 'Alpha · 3', '238', '150', '5', 'Beta · 1', '1']);
  assert.equal(await page.locator('#tlist img').count(), 0);
  await input.press('Escape');
  assert.equal(await input.isHidden(), true);
  assert.equal(await focused(page), 'gSearch');
  assert.equal(await page.locator('#tlist .cell').count(), 3);
  assert.equal(await page.locator('#tlist .hit').count(), 0);

  await toggle.click();
  assert.equal(await input.inputValue(), '');
  await input.fill('absent words');
  await page.locator('#tlist .search-note').filter({ hasText: strings['search.no_results'] }).waitFor();
  await input.fill('filler');
  await page.locator('#tlist .search-note').filter({ hasText: strings['search.latest_only'] }).waitFor();
  await toggle.click();
  assert.equal(await input.isHidden(), true);
  assert.equal(await toggle.getAttribute('aria-pressed'), 'false');
  await toggle.click();
  await input.fill('needle');
  await page.locator('#tlist .hit[data-tid="1.3"]').click();
  await page.locator('#thread [data-entry-seq="1"]').filter({ hasText: 'other topic' }).waitFor();
}

const browser = await chromium.launch(config.chromium ? { executablePath: config.chromium } : {});
try {
  await fs.mkdir(config.shots, { recursive: true });
  for (const [width, height] of [[1280, 900], [390, 844]]) {
    const context = await browser.newContext({ viewport: { width, height } });
    const page = await context.newPage(), holds = new Map(), errors = [];
    page.on('pageerror', error => errors.push(String(error)));
    await mockChat(page, holds);
    await page.goto(origin);
    await page.locator('#thread [data-entry-seq="240"]').waitFor();
    await inTopic(page);
    await lateResponse(page, holds);
    // Changing the topic closes the search; a read-only topic can be searched.
    await page.evaluate(async () => (await import('/static/js/topics.js')).selectTopic('1.3'));
    assert.equal(await page.locator('#find').isHidden(), true);
    assert.deepEqual(await marks(page), { found: [], others: 0, now: 0 });
    await page.locator('#thread [data-entry-seq="2"]').waitFor();
    await page.locator('#tSearch').click();
    await page.locator('#findQ').fill('needle');
    await position(page, '1 / 1');
    await page.locator('#thread .found[data-entry-seq="1"]').waitFor();
    await page.locator('#findQ').fill('nothing');
    await position(page, '1 / 1');
    assert.equal(await page.locator('#findHits .who').textContent(), strings['search.role_event']);
    await page.locator('#thread .event.found[data-entry-seq="2"]').waitFor();
    await tallMessages(page);
    await page.locator('#findClose').click();
    await global(page, width <= 760);
    await page.locator('#tSearch').click();
    await page.evaluate(async () => (await import('/static/js/router.js')).setAuthenticated(false));
    assert.equal(await page.locator('#find').evaluate(node => node.hidden), true);
    assert.equal(await page.locator('#globalSearch').evaluate(node => node.hidden), true);
    assert.deepEqual(errors, []);
    await context.close();
  }
  const low = await browser.newPage({ viewport: { width: 390, height: 667 } });
  await mockChat(low, new Map());
  await low.goto(origin);
  await low.locator('#thread [data-entry-seq="240"]').waitFor();
  await lowScreen(low);
} finally {
  await browser.close();
  server.close();
}
