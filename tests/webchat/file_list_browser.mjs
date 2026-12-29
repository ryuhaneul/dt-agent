import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const config = JSON.parse(await fs.readFile(process.argv[2], 'utf8'));
const { chromium } = await import(pathToFileURL(path.resolve(process.env.DTW_PLAYWRIGHT_MODULE)));
const strings = config.strings;
const text = (key, values = {}) => Object.entries(values)
  .reduce((value, [name, replacement]) => value.replaceAll(`{${name}}`, replacement), strings[key]);

const hex = number => number.toString(16).padStart(32, '0');
const addressOf = (tid, number) => `/api/topics/${tid}/messages/m${number}/attachments/${hex(number)}`;
// Ids from 900 up have no thumbnail on the server.
function file(number, name, extra = {}) {
  const url = addressOf(extra.tid ?? '1.2', number);
  return {
    tid: '1.2', entry_id: `m${number}`, id: hex(number), name, size: 512, ts: '2026-01-02T09:05:00Z', role: 'bot',
    download_url: url, preview_url: /\.(png|jpg)$/.test(name) ? `${url}/preview` : null, ...extra,
  };
}

const HOSTILE_TOPIC = 'Server <b>notes</b> <img src=x>';
const LONG_TOPIC = 'A very long topic name that cannot fit beside the sender, size and time';
const HOSTILE_NAME = '<img src=y onerror=alert(1)> <b>bold</b>.txt';
const topicFiles = [
  file(1, 'today.pdf', { ts: '2026-01-03T08:15:00Z', size: 2048, role: 'user' }),
  file(2, 'chart.png', { size: 3 * 1024 ** 2 }),
  file(900, 'broken.png', { role: 'event' }),
  file(3, HOSTILE_NAME),
  file(4, 'archive.zip', { status: 'expired', download_url: null, preview_url: null }),
  // Addresses that do not follow from the row's own identifiers are never used.
  file(7, 'elsewhere.png', { download_url: 'https://files.example/elsewhere.png', preview_url: 'https://files.example/thumb.png' }),
  file(8, 'other-row.png', { download_url: addressOf('1.2', 2), preview_url: `${addressOf('1.2', 2)}/preview` }),
  file(9, 'odd-id.png', { id: 'not-a-file-id', download_url: '/api/topics/1.2/messages/m9/attachments/not-a-file-id' }),
  file(10, 'other-preview.jpg', { preview_url: `${addressOf('1.2', 2)}/preview` }),
  file(5, 'long.extension', { ts: '2026-01-01T23:50:00Z' }),
  file(6, 'no-extension', { ts: '2026-01-01T10:00:00Z' }),
];
const allFiles = [
  file(20, 'first.pdf', { topic: 'Name from the response' }),
  file(21, 'second.pdf', { tid: '1.4', topic: 'Name from the response' }),
  file(22, 'a-rather-long-file-name_without_spaces_that_has_to_wrap_somewhere_2026.xlsx', { tid: '1.5', size: 1023 * 1024 ** 2, ts: '2026-01-02T23:59:00Z' }),
  file(23, 'gone-topic.txt', { tid: '9.9', topic: '<i>Unlisted</i> topic' }),
];
// 230 matches: the first page is short, the second repeats one row of the first, the third ends the list.
const paged = number => file(1000 + number, `log-${number}.txt`, { ts: number < 150 ? '2026-01-02T09:05:00Z' : '2026-01-01T09:05:00Z' });
const range = (from, to) => Array.from({ length: to - from }, (_, index) => paged(from + index));
const pages = { 0: range(0, 98), 100: range(97, 188), 200: range(188, 218) };

const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==', 'base64');
const ATTACHMENT = /^\/api\/topics\/[^/]+\/messages\/[^/]+\/attachments\/([a-f0-9]{32})(\/preview)?$/;
const mime = { '.html': 'text/html', '.css': 'text/css', '.js': 'application/javascript', '.woff2': 'font/woff2', '.svg': 'image/svg+xml' };
const server = http.createServer(async (request, response) => {
  const { pathname } = new URL(request.url, 'http://localhost');
  const attachment = pathname.match(ATTACHMENT);
  if (attachment) {
    const [, id, preview] = attachment;
    if (preview && parseInt(id, 16) >= 900) return response.writeHead(404).end();
    return preview
      ? response.writeHead(200, { 'Content-Type': 'image/png' }).end(PNG)
      : response.writeHead(200, { 'Content-Type': 'application/octet-stream', 'Content-Disposition': 'attachment; filename="today.pdf"' }).end('file body');
  }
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

const topic = (tid, name, extra = {}) => ({
  tid, chat_id: 1, topic_id: Number(tid.slice(2)), name, group: 'telegram', count: 0, unread: 0, imported_count: 0,
  created_at: '2026-01-01T00:00:00Z', last_ts: null, preview: '', read_only: false, renamable: false, deletable: false,
  busy: false, ...extra,
});
const TOPICS = [
  topic('1.2', HOSTILE_TOPIC), topic('1.3', 'Archive', { read_only: true }), topic('1.4', LONG_TOPIC),
  topic('1.5', 'Photos'), topic('unknown', 'Unknown', { topic_id: null, group: 'unknown', read_only: true }),
];

// `mock.reply` answers one list request; a test replaces it, holds a response or makes it fail.
function defaultReply({ tid, q }) {
  if (tid === '1.3') return { files: [], total: 0 };
  const files = (tid ? topicFiles : allFiles).filter(item => item.name.toLowerCase().includes(q.toLowerCase()));
  return { files, total: files.length };
}

async function openPage(browser, { width = 1360, height = 900, touch = false, authenticated = true, topics = TOPICS } = {}) {
  const context = await browser.newContext({
    viewport: { width, height }, hasTouch: touch, isMobile: touch, locale: 'ko-KR', timezoneId: 'UTC', reducedMotion: 'reduce',
  });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  const mock = { reply: defaultReply, requests: [], errors: [] };
  page.on('pageerror', error => mock.errors.push(String(error)));
  page.on('console', message => { if (/Content Security Policy/i.test(message.text())) mock.errors.push(message.text()); });
  await page.addInitScript(() => document.addEventListener('securitypolicyviolation',
    event => { throw new Error(`CSP violation: ${event.violatedDirective} ${event.blockedURI}`); }));
  await page.clock.install({ time: new Date('2026-01-03T12:00:00Z') });
  await page.routeWebSocket('**/api/ws', () => {});
  await page.route('**/api/**', async route => {
    const url = new URL(route.request().url());
    if (ATTACHMENT.test(url.pathname)) return route.continue();
    const fulfill = json => route.fulfill({ json });
    const list = url.pathname.match(/^\/api\/(?:topics\/([^/]+)\/)?attachments$/);
    if (list) {
      const query = { tid: list[1] ?? null, q: url.searchParams.get('q'), offset: Number(url.searchParams.get('offset')) };
      mock.requests.push(`${url.pathname}${url.search}`);
      const reply = await mock.reply(query);
      return reply ? fulfill(reply) : route.fulfill({ status: 500, json: { error: 'generic' } });
    }
    if (url.pathname.endsWith('/messages')) return fulfill({ entries: [], has_more: false });
    switch (url.pathname) {
      case '/api/i18n': return fulfill({ lang: 'ko', strings });
      case '/api/auth/state': return fulfill({ authenticated, csrf: 'fixture', bridge_up: true, password_configured: true, totp_configured: true });
      case '/api/topics': return fulfill({ topics });
      case '/api/state': return fulfill({ telegram: { state: 'up' }, bot: { up: true }, outbox: { pending: 0 }, web_sessions: 1 });
      case '/api/masterkey/status': return fulfill({ state: 'unconfigured' });
      default: return fulfill({ items: [], commands: [], seen: 0 });
    }
  });
  await page.goto(origin);
  await page.locator('body:not([data-auth-pending])').waitFor();
  if (authenticated && topics.length) await page.locator('#headerCron:not([disabled])').waitFor();
  return { page, context, mock };
}

const dialog = page => page.locator('#fileListDlg');
const rows = page => page.locator('#fileListRows .file-row');
const names = page => page.locator('#fileListRows .file-name').allTextContents();
const note = page => page.locator('#fileListNote');
const focused = page => page.evaluate(() => document.activeElement.id);
const row = (page, name) => rows(page).filter({ has: page.locator('.file-name', { hasText: name }) });
const shows = (page, locator, value) => locator.filter({ hasText: value }).waitFor();
const selectTopic = (page, tid) => page.evaluate(async tid => (await import('/static/js/topics.js')).selectTopic(tid), tid);
const format = (page, ts, options) => page.evaluate(([ts, options]) =>
  new Intl.DateTimeFormat(document.documentElement.lang, options).format(new Date(ts)), [ts, options]);
const clock = (page, ts) => format(page, ts, { hour: '2-digit', minute: '2-digit' });
async function assertClosedAndEmpty(page) {
  await dialog(page).waitFor({ state: 'hidden' });
  await page.waitForFunction(() => !document.querySelector('#fileListRows').childElementCount);
  assert.equal(await page.locator('#fileListQ').inputValue(), '');
  assert.equal(await page.locator('#fileListContext').textContent(), '');
  assert.equal(await page.locator('#fileListCount').textContent(), '');
}
// A response the test releases by hand. `sent` settles when the request has arrived.
function hold(mock, matches) {
  let release, arrived;
  const released = new Promise(resolve => { release = resolve; });
  const sent = new Promise(resolve => { arrived = resolve; });
  const before = mock.reply;
  mock.reply = async query => {
    if (!matches(query)) return before(query);
    mock.reply = before;
    arrived();
    await released;
    return before(query);
  };
  return { sent, release };
}
// Releases a held response and waits until the page has had the chance to use it.
async function deliver(page, held, url) {
  const done = page.waitForResponse(response => response.url().endsWith(url));
  held.release();
  await (await done).finished();
  // The test's clock may be paused, which also stops the page's animation frames.
  await page.waitForTimeout(100);
}

async function contents(page, mock) {
  await page.locator('#tFiles').click();
  await rows(page).first().waitFor();
  assert.equal(await focused(page), 'fileListQ');
  assert.deepEqual(mock.requests, ['/api/topics/1.2/attachments?q=&offset=0']);
  assert.equal(await page.locator('#fileListTitle').textContent(), strings['filelist.topic_title']);
  assert.equal(await page.locator('#fileListContext').textContent(), HOSTILE_TOPIC);
  assert.equal(await page.locator('#fileListQ').getAttribute('placeholder'), strings['filelist.search_topic']);
  assert.equal(await page.locator('#fileListQ').getAttribute('aria-label'), strings['filelist.search_topic']);
  assert.equal(await page.locator('#fileListCount').textContent(), text('filelist.count', { n: topicFiles.length }));
  assert.equal(await page.locator('#fileListStatus').textContent(), text('filelist.count', { n: topicFiles.length }));
  assert.deepEqual(await names(page), topicFiles.map(item => item.name));
  assert.equal(await page.locator('#fileListRows .file-topic').count(), 0);
  assert.equal(await page.locator('#fileListMore').isHidden(), true);

  assert.deepEqual(await page.locator('#fileListRows .file-day').allTextContents(), [strings['chat.today'],
    await format(page, '2026-01-02T12:00:00Z', { dateStyle: 'medium' }), await format(page, '2026-01-01T12:00:00Z', { dateStyle: 'medium' })]);
  assert.deepEqual(await page.locator('#fileListRows section').evaluateAll(nodes => nodes.map(node => node.querySelectorAll('li').length)), [1, 8, 2]);
  for (const [name, role, size, ts] of [['today.pdf', 'user', '2.0 KiB', '2026-01-03T08:15:00Z'],
    ['chart.png', 'bot', '3.0 MiB', '2026-01-02T09:05:00Z'], ['broken.png', 'event', '512 B', '2026-01-02T09:05:00Z']]) {
    assert.deepEqual(await row(page, name).locator('.file-meta > span').allTextContents(),
      [`${strings[`search.role_${role}`]} · ${size}`, `· ${await clock(page, ts)}`]);
  }

  const link = row(page, 'today.pdf').locator('a.file-dl');
  assert.equal(await link.getAttribute('href'), addressOf('1.2', 1));
  assert.equal(await link.getAttribute('download'), '');
  assert.equal(await link.getAttribute('aria-label'), text('attach.download_name', { name: 'today.pdf' }));
  const gone = row(page, 'archive.zip');
  assert.equal(await gone.locator('a, button').count(), 0);
  assert.equal(await gone.locator('.file-expired').textContent(), strings['attach.expired']);

  // Names are text, never markup.
  assert.equal(await page.locator('#fileListDlg b, #fileListDlg i, #fileListDlg img[src="x"], #fileListDlg img[src="y"]').count(), 0);
  assert.equal(await row(page, 'bold').locator('.file-name').getAttribute('title'), HOSTILE_NAME);

  for (const name of ['elsewhere.png', 'other-row.png', 'odd-id.png']) {
    assert.equal(await row(page, name).locator('a, img').count(), 0, name);
  }
  assert.equal(await row(page, 'other-preview.jpg').locator('img').count(), 0);
  assert.equal(await row(page, 'other-preview.jpg').locator('a.file-dl').getAttribute('href'), addressOf('1.2', 10));

  const thumb = name => row(page, name).locator('.file-thumb');
  const image = thumb('chart.png').locator('img');
  assert.equal(await image.getAttribute('src'), `${addressOf('1.2', 2)}/preview`);
  assert.equal(await image.getAttribute('loading'), 'lazy');
  await page.waitForFunction(() => document.querySelector('#fileListRows img')?.naturalWidth === 1);
  // A preview that cannot be loaded gives way to the extension.
  await shows(page, thumb('broken.png'), 'PNG');
  assert.equal(await thumb('broken.png').locator('img').count(), 0);
  assert.equal(await thumb('today.pdf').textContent(), 'PDF');
  for (const name of ['long.extension', 'no-extension']) {
    assert.equal(await thumb(name).textContent(), '', name);
    assert.equal(await thumb(name).locator('svg').count(), 1, name);
  }

  const download = page.waitForEvent('download');
  await link.click();
  const saved = await download;
  assert.equal(new URL(saved.url()).pathname, addressOf('1.2', 1));
  assert.equal(saved.suggestedFilename(), 'today.pdf');
  assert.equal(await fs.readFile(await saved.path(), 'utf8'), 'file body');
  assert.equal(await dialog(page).isVisible(), true);

  await page.locator('#fileListClose').click();
  await dialog(page).waitFor({ state: 'hidden' });
  assert.equal(await focused(page), 'tFiles');

  mock.requests.length = 0;
  await page.locator('#gFiles').click();
  await shows(page, page.locator('#fileListCount'), text('filelist.count', { n: allFiles.length }));
  assert.deepEqual(mock.requests, ['/api/attachments?q=&offset=0']);
  assert.equal(await page.locator('#fileListTitle').textContent(), strings['filelist.all_title']);
  assert.equal(await page.locator('#fileListContext').textContent(), strings['filelist.all_description']);
  assert.equal(await page.locator('#fileListQ').getAttribute('placeholder'), strings['filelist.search_all']);
  // The name the screen already has comes first; the response names a topic it does not have.
  assert.deepEqual(await page.locator('#fileListRows .file-topic').allTextContents(),
    [HOSTILE_TOPIC, LONG_TOPIC, 'Photos', '<i>Unlisted</i> topic']);
  assert.equal(await page.locator('#fileListDlg b, #fileListDlg i, #fileListDlg img[src="x"]').count(), 0);
  await page.keyboard.press('Escape');
  await dialog(page).waitFor({ state: 'hidden' });
  assert.equal(await focused(page), 'gFiles');
}

async function searching(page, mock) {
  const input = page.locator('#fileListQ');
  await page.locator('#gFiles').click();
  await shows(page, page.locator('#fileListCount'), text('filelist.count', { n: 4 }));
  await page.clock.pauseAt(new Date(await page.evaluate(() => Date.now()) + 1000));

  // One request, 300 ms after the last keystroke.
  mock.requests.length = 0;
  await input.pressSequentially('sec');
  await page.clock.runFor(200);
  await input.pressSequentially('ond');
  await page.clock.runFor(299);
  await page.waitForTimeout(100);
  assert.deepEqual(mock.requests, []);
  await page.clock.runFor(1);
  await shows(page, page.locator('#fileListCount'), text('filelist.count', { n: 1 }));
  assert.deepEqual(mock.requests, ['/api/attachments?q=second&offset=0']);
  assert.deepEqual(await names(page), ['second.pdf']);

  // A Hangul composition ends in one search for its final value.
  await input.fill('');
  const cdp = await page.context().newCDPSession(page);
  mock.requests.length = 0;
  for (const value of ['ㄴ', '노', '놀', '노으', '노을']) {
    await cdp.send('Input.imeSetComposition', { text: value, selectionStart: value.length, selectionEnd: value.length });
    await page.clock.runFor(100);
  }
  await cdp.send('Input.insertText', { text: '노을' });
  await page.clock.runFor(300);
  await shows(page, note(page), strings['search.no_results']);
  assert.deepEqual(mock.requests, [`/api/attachments?q=${encodeURIComponent('노을')}&offset=0`]);
  assert.equal(await page.locator('#fileListCount').textContent(), text('filelist.count', { n: 0 }));

  // A response for an earlier query is dropped as soon as the query changes, before the next request.
  await input.fill('');
  await page.clock.runFor(300);
  await shows(page, page.locator('#fileListCount'), text('filelist.count', { n: 4 }));
  const early = hold(mock, query => query.q === 'first');
  await input.fill('first');
  await page.clock.runFor(300);
  await early.sent;
  await input.fill('second');
  await deliver(page, early, '/api/attachments?q=first&offset=0');
  assert.equal((await names(page)).length, 4);
  await page.clock.runFor(300);
  await shows(page, page.locator('#fileListCount'), text('filelist.count', { n: 1 }));

  // It is also dropped when it arrives after the newer one.
  const slow = hold(mock, query => query.q === 'first');
  await input.fill('first');
  await page.clock.runFor(300);
  await slow.sent;
  await input.fill('.pdf');
  await page.clock.runFor(300);
  await shows(page, page.locator('#fileListCount'), text('filelist.count', { n: 2 }));
  await deliver(page, slow, '/api/attachments?q=first&offset=0');
  assert.deepEqual(await names(page), ['first.pdf', 'second.pdf']);

  // A failure says so, and the next search recovers.
  const before = mock.reply;
  mock.reply = query => query.q === 'broken' ? null : before(query);
  await input.fill('broken');
  await page.clock.runFor(300);
  await shows(page, note(page), strings['error.generic']);
  assert.equal(await rows(page).count(), 0);
  await input.fill('second');
  await page.clock.runFor(300);
  await shows(page, page.locator('#fileListCount'), text('filelist.count', { n: 1 }));
  assert.equal(await note(page).isHidden(), true);
  await page.clock.resume();
  await page.keyboard.press('Escape');
  await dialog(page).waitFor({ state: 'hidden' });
  mock.reply = defaultReply;

  // Opening again starts with an empty query, and another use drops the response of the previous one.
  const previous = hold(mock, query => query.tid === null);
  await page.locator('#gFiles').click();
  await previous.sent;
  assert.equal(await input.inputValue(), '');
  assert.equal(await note(page).textContent(), strings['cron.loading']);
  await page.keyboard.press('Escape');
  await dialog(page).waitFor({ state: 'hidden' });
  await selectTopic(page, '1.3');
  await page.locator('#tFiles').click();
  // A topic without files says something else than a search without results. Read-only topics can be listed.
  await shows(page, note(page), strings['filelist.empty']);
  await deliver(page, previous, '/api/attachments?q=&offset=0');
  assert.equal(await rows(page).count(), 0);
  assert.equal(await note(page).textContent(), strings['filelist.empty']);
  await page.keyboard.press('Escape');
  await dialog(page).waitFor({ state: 'hidden' });
}

async function paging(page, mock) {
  let fail = true;
  mock.reply = ({ offset }) => offset === 200 && fail ? null : { files: pages[offset], total: 230 };
  const more = page.locator('#fileListMore'), body = page.locator('#fileListBody');
  const scrollToEnd = () => body.evaluate(node => { node.scrollTop = node.scrollHeight; return node.scrollTop; });
  mock.requests.length = 0;
  await page.locator('#gFiles').click();
  await more.waitFor();
  assert.equal(await more.textContent(), strings['filelist.more']);
  assert.equal(await rows(page).count(), 98);

  let position = await scrollToEnd();
  assert.ok(position > 0);
  await more.click();
  await page.waitForFunction(() => document.querySelectorAll('#fileListRows .file-row').length === 188);
  assert.equal(await body.evaluate(node => node.scrollTop), position);

  position = await scrollToEnd();
  await more.click();
  await shows(page, note(page), strings['error.generic']);
  assert.equal(await rows(page).count(), 188);
  assert.equal(await more.isVisible(), true);
  fail = false;
  position = await scrollToEnd();
  await more.click();
  await page.waitForFunction(() => document.querySelectorAll('#fileListRows .file-row').length === 218);
  assert.equal(await body.evaluate(node => node.scrollTop), position);
  assert.equal(await more.isHidden(), true);
  assert.equal(await note(page).isHidden(), true);
  assert.deepEqual(mock.requests, [0, 100, 200, 200].map(offset => `/api/attachments?q=&offset=${offset}`));
  assert.equal(new Set(await names(page)).size, 218);
  assert.equal(await page.locator('#fileListRows .file-day').count(), 2);
  assert.deepEqual(await page.locator('#fileListRows section').evaluateAll(nodes => nodes.map(node => node.querySelectorAll('li').length)), [150, 68]);
  await page.keyboard.press('Escape');
  await dialog(page).waitFor({ state: 'hidden' });
  mock.reply = defaultReply;
}

async function leaving(page, mock) {
  await selectTopic(page, '1.2');
  await page.locator('#tFiles').click();
  await rows(page).first().waitFor();
  await page.locator('#fileListQ').fill('pdf');
  await selectTopic(page, '1.4');
  await assertClosedAndEmpty(page);

  await page.locator('#tFiles').click();
  await rows(page).first().waitFor();
  await page.evaluate(() => { location.hash = 'manage'; });
  await assertClosedAndEmpty(page);
  await page.evaluate(() => { location.hash = 'chat'; });
  await page.locator('#tFiles').waitFor();

  await selectTopic(page, 'unknown');
  assert.equal(await page.locator('#tFiles').isDisabled(), true);
  assert.equal(await page.locator('#gFiles').isDisabled(), false);
  await selectTopic(page, '1.3');
  assert.equal(await page.locator('#tFiles').isDisabled(), false);

  const late = hold(mock, query => query.tid === null);
  await page.locator('#gFiles').click();
  await late.sent;
  await page.evaluate(async () => (await import('/static/js/router.js')).setAuthenticated(false));
  await assertClosedAndEmpty(page);
  await deliver(page, late, '/api/attachments?q=&offset=0');
  assert.equal(await rows(page).count(), 0);
  assert.equal(await page.locator('#tFiles').evaluate(node => node.disabled), true);
  assert.equal(await page.locator('#gFiles').evaluate(node => node.disabled), true);
}

async function layout(page, width) {
  const openList = async button => {
    if (button === '#gFiles' && width <= 760) await page.locator('.chat-head [data-route="list"]').click();
    await page.locator(button).click();
    await rows(page).first().waitFor();
  };
  await selectTopic(page, '1.2');
  for (const button of ['#tFiles', '#gFiles']) {
    await openList(button);
    assert.deepEqual(await page.evaluate(() => [document.documentElement, document.querySelector('#fileListDlg'),
      document.querySelector('#fileListBody')].map(node => node.scrollWidth - node.clientWidth)), [0, 0, 0], `${width}px ${button} overflow`);
    if (width <= 760) {
      for (const target of ['#fileListClose', '#fileListRows a.file-dl']) {
        const box = await page.locator(target).first().boundingBox();
        assert.ok(box.width >= 44 && box.height >= 44, `${width}px ${target}: ${box.width}x${box.height}`);
      }
    }
    // Every time is shown whole, inside its line and the dialog.
    const clipped = await page.locator('#fileListRows .file-time').evaluateAll(nodes => nodes.filter(node => {
      const box = node.getBoundingClientRect(), line = node.parentElement.getBoundingClientRect();
      const frame = node.closest('dialog').getBoundingClientRect();
      return !box.width || node.scrollWidth > node.clientWidth || box.left < line.left - 0.5
        || box.right > Math.min(line.right, frame.right) + 0.5;
    }).length);
    assert.equal(clipped, 0, `${width}px ${button} clipped times`);
    await page.keyboard.press('Escape');
    await dialog(page).waitFor({ state: 'hidden' });
  }
}

async function touch(page) {
  await page.locator('#tFiles').click();
  await rows(page).first().waitFor();
  assert.equal(await focused(page), 'fileListTitle');
  await page.locator('#fileListClose').tap();
  await dialog(page).waitFor({ state: 'hidden' });
  assert.equal(await focused(page), 'tFiles');
  await page.locator('.chat-head [data-route="list"]').tap();
  await page.locator('#gFiles').tap();
  await rows(page).first().waitFor();
  assert.equal(await focused(page), 'fileListTitle');
  await page.keyboard.press('Escape');
  await dialog(page).waitFor({ state: 'hidden' });
  assert.equal(await focused(page), 'gFiles');
}

const browser = await chromium.launch(config.chromium ? { executablePath: config.chromium } : {});
try {
  const run = async (options, ...steps) => {
    const { page, context, mock } = await openPage(browser, options);
    for (const step of steps) await step(page, mock);
    assert.deepEqual(mock.errors, []);
    await context.close();
  };
  await run({}, contents, searching, paging, leaving);
  await run({ width: 390, height: 844, touch: true }, touch);
  for (const [width, height] of [[1360, 800], [760, 800], [390, 844], [320, 720]]) {
    await run({ width, height, touch: width <= 760 }, page => layout(page, width));
  }
  await run({ authenticated: false }, async page => {
    assert.equal(await page.locator('#tFiles').evaluate(node => node.disabled), true);
    assert.equal(await page.locator('#gFiles').evaluate(node => node.disabled), true);
  });
  await run({ topics: [] }, async page => {
    await page.locator('#gFiles:not([disabled])').waitFor();
    assert.equal(await page.locator('#tFiles').isDisabled(), true);
  });
} finally {
  await browser.close();
  server.close();
}
