import { api } from './api.js';
import { t } from './i18n.js';
import { go, renderRoute } from './router.js';
import { notify } from './auth.js';
import { esc } from './md.js';

let topics = [], selected = null, hits = null, query = '', searchTimer, revision = 0;
let active = false, request = 0, readEpoch = 0, markingAll = false, migrationEpoch = null;
let renaming = null, renameBusy = false, renameEpoch = 0;
const serverUnread = new Map(), pendingRead = new Map(), awaitingUnread = new Set();
const seen = new Map(), confirmed = new Map(), migrated = new Set();
const BADGE_DELAY = 150, BADGE_MAX_WAIT = 1000, BADGE_RETRIES = [1000, 2000, 4000, 8000];
let badgeEpoch = 0, badgeTimer, badgeDue = null, badgeDeadline = null, badgeRetries = 0;
let historyRetry = null;
let topicsInFlight = 0, readWrites = 0, badgeNotified = false;
const busyEvents = new Map();
let pendingSnapshot = null;
export function getTopics() { return topics; }
export function getTopic() { return topics.find(topic => topic.tid === selected) || null; }
export function noteTopicBusy(tid, value) {
  const busyKind = value ? 'answering' : null;
  const event = { value, busyKind };
  busyEvents.set(tid, event);
  const topic = topics.find(item => item.tid === tid);
  if (!topic) return false;
  const changed = topic.busy !== value || topic.busy_kind !== busyKind || topic.busyFromSnapshot;
  topic.busy = value;
  topic.busy_kind = busyKind;
  topic.busyFromSnapshot = false;
  return changed;
}
export function formatTime(value, date = false) {
  if (!value || Number.isNaN(Date.parse(value))) return '—';
  return new Date(value).toLocaleString(document.documentElement.lang,
    date ? { dateStyle: 'medium', timeStyle: 'short' } : { hour: '2-digit', minute: '2-digit' });
}
// Splitting on a capturing group leaves the matched parts at odd indexes.
export function queryPattern(query) {
  return new RegExp(`(${query.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')})`, 'giu');
}
export function hitMarkup(hit, query, attributes) {
  const excerpt = hit.snippet.split(queryPattern(query))
    .map((part, index) => index % 2 ? `<mark>${esc(part)}</mark>` : esc(part)).join('');
  const when = !hit.ts || Number.isNaN(Date.parse(hit.ts)) ? '—' : new Date(hit.ts).toLocaleString(
    document.documentElement.lang, { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
  return `<button class="hit" type="button" ${attributes}><span class="who">${esc(t(`search.role_${hit.role}`))}</span><span class="tm">${esc(when)}</span><span class="sn">${excerpt}</span></button>`;
}
function storedSeen(tid) { return seen.get(tid) ?? null; }
function mergeSeen(tid, seq) {
  if (!Number.isInteger(seq)) return;
  const saved = confirmed.get(tid) ?? null;
  confirmed.set(tid, saved === null ? seq : Math.max(saved, seq));
  const previous = storedSeen(tid);
  seen.set(tid, previous === null ? seq : Math.max(previous, seq));
}
function syncSeen(cursors) {
  for (const topic of topics) mergeSeen(topic.tid, cursors[topic.tid]);
}
function armBadgeRefresh() {
  clearTimeout(badgeTimer);
  if (!active || readWrites || topicsInFlight) return;
  // Badge updates can run sooner without replacing the history retry deadline.
  const historyDue = historyRetry && !historyRetry.ready ? historyRetry.due : Infinity;
  const due = Math.min(badgeDue ?? Infinity, historyDue);
  if (due === Infinity) return;
  badgeTimer = setTimeout(async () => {
    if (badgeDue === due) badgeDue = badgeDeadline = null;
    if (historyDue === due) historyRetry.ready = true;
    try { await refreshTopics({ badgeRequest: true }); }
    catch { /* refreshTopics handles badge failures and retries. */ }
  }, Math.max(0, due - performance.now()));
}
export function scheduleBadgeRefresh() {
  if (!active) return;
  ++badgeEpoch;
  badgeRetries = 0;
  const now = performance.now();
  badgeDeadline ??= now + BADGE_MAX_WAIT;
  badgeDue = Math.min(now + BADGE_DELAY, badgeDeadline);
  armBadgeRefresh();
}
export function scheduleHistoryRetry(attempt, retry) {
  const delay = BADGE_RETRIES[attempt];
  if (!active || delay === undefined) return null;
  historyRetry = retry ?? { due: performance.now() + delay };
  historyRetry.ready = false;
  armBadgeRefresh();
  return historyRetry;
}
export function cancelHistoryRetry(retry) {
  if (!retry || historyRetry !== retry) return;
  historyRetry = null;
  armBadgeRefresh();
}
function noteBadgeFailure(error, key = 'error.generic', report = true) {
  if (badgeNotified || error?.code === 'auth_required') return;
  if (report) notify(key);
  badgeNotified = true;
}
function badgeRefreshFailed(error, retry = true, report = true) {
  noteBadgeFailure(error, error?.code === 'bot_unreachable' ? 'error.bot_unreachable' : 'error.generic', report);
  if (!retry) return;
  if (badgeRetries < BADGE_RETRIES.length) {
    badgeDeadline = null;
    badgeDue = performance.now() + BADGE_RETRIES[badgeRetries++];
  } else {
    for (const [tid, pending] of pendingRead) {
      if (pending.inFlight) continue;
      pendingRead.delete(tid);
      awaitingUnread.add(tid);
    }
    renderTopics();
  }
}
function beginRead(tids = []) {
  if (!readWrites++) badgeDeadline = null;
  for (const tid of tids) {
    const pending = pendingRead.get(tid) ?? { inFlight: 0, succeeded: false };
    ++pending.inFlight;
    pendingRead.set(tid, pending);
  }
  armBadgeRefresh();
  if (tids.length) renderTopics();
  return tids;
}
function finishRead(tids, succeeded) {
  --readWrites;
  for (const tid of tids) {
    const pending = pendingRead.get(tid);
    --pending.inFlight;
    pending.succeeded ||= succeeded;
    if (!pending.inFlight && !pending.succeeded) pendingRead.delete(tid);
  }
  if (!succeeded && tids.length) renderTopics();
  if (!readWrites) badgeDeadline = null;
  scheduleBadgeRefresh();
}
function applyBadges() {
  const listed = new Set();
  let unconfirmed = false;
  for (const topic of topics) {
    const { tid, unread } = topic;
    listed.add(tid);
    const pending = pendingRead.get(tid);
    if (!pending?.inFlight) pendingRead.delete(tid);
    if (!Number.isInteger(unread)) {
      awaitingUnread.add(tid);
      unconfirmed = true;
    } else if (!pending?.inFlight) {
      serverUnread.set(tid, unread);
      awaitingUnread.delete(tid);
    }
  }
  for (const [tid, pending] of pendingRead) if (!pending.inFlight && !listed.has(tid)) pendingRead.delete(tid);
  for (const tid of awaitingUnread) if (!listed.has(tid)) awaitingUnread.delete(tid);
  if (unconfirmed) badgeRefreshFailed();
  else if (!awaitingUnread.size) {
    badgeRetries = 0;
    badgeNotified = false;
  }
}
export function markSeen(tid, seq) {
  if (!active || !Number.isInteger(seq)) return;
  const previous = storedSeen(tid), epoch = readEpoch;
  const value = previous === null ? seq : Math.max(previous, seq);
  if (previous === value) return;
  seen.set(tid, value);
  const write = beginRead([tid]);
  void api(`/topics/${encodeURIComponent(tid)}/seen`, { method: 'PUT', body: { seq: value } }).then(data => {
    if (!active || epoch !== readEpoch) return;
    mergeSeen(tid, data.seen);
    finishRead(write, true);
  }, error => {
    if (!active || epoch !== readEpoch) return;
    if (storedSeen(tid) === value) seen.set(tid, confirmed.get(tid) ?? null);
    noteBadgeFailure(error);
    finishRead(write, false);
  });
}
async function markAllSeen() {
  if (!active || markingAll) return;
  const epoch = readEpoch, button = document.querySelector('#markAllRead');
  markingAll = true; button.disabled = true;
  const write = beginRead(topics.map(topic => topic.tid));
  let succeeded = false;
  try {
    const data = await api('/topics/seen-all', { method: 'POST' });
    if (active && epoch === readEpoch) { syncSeen(data.seen); succeeded = true; }
  } catch (error) {
    if (active && epoch === readEpoch) noteBadgeFailure(error);
  } finally {
    if (epoch === readEpoch) {
      markingAll = false; button.disabled = false;
      finishRead(write, succeeded);
    }
  }
}
export function selectTopic(tid, seq = null, navigate = true, focusComposer = false) {
  if (!topics.some(topic => topic.tid === tid)) return;
  selected = tid;
  renderTopics();
  if (navigate) go('chat');
  document.dispatchEvent(new CustomEvent('topic-selected', { detail: { topic: getTopic(), seq, focusComposer, navigate } }));
}
export function renderTopics() {
  let html = '';
  for (const group of ['telegram', 'imported', 'unknown']) {
    const rows = topics.filter(topic => topic.group === group && topic.name.toLocaleLowerCase().includes(query.toLocaleLowerCase()));
    if (!rows.length) continue;
    html += `<div class="grp"><h3>${esc(t(`topic.group_${group}`))}</h3><span class="count">${rows.length}</span></div>`;
    for (const topic of rows) {
      const count = pendingRead.has(topic.tid) ? 0 : serverUnread.get(topic.tid) || 0;
      html += `<button class="cell" type="button" data-tid="${esc(topic.tid)}" aria-current="${topic.tid === selected}"><span class="ic">${esc(topic.name.slice(0, 1))}</span><span class="nm">${esc(topic.name)}</span><span class="tm">${esc(formatTime(topic.last_ts))}</span><span class="pv"><span>${esc(topic.preview)}</span>${count ? `<b class="unread" aria-label="${esc(t('topic.unread', { n: count }))}">${count}</b>` : ''}</span></button>`;
    }
  }
  if (query && hits) {
    // A Map keeps the topics in the order their first hit appears.
    const grouped = new Map();
    for (const hit of hits) {
      if (!grouped.has(hit.tid)) grouped.set(hit.tid, []);
      grouped.get(hit.tid).push(hit);
    }
    for (const [tid, rows] of grouped) {
      const name = topics.find(item => item.tid === tid)?.name || t('topic.unknown_name');
      html += `<div class="hitgrp">${esc(name)} · ${rows.length}</div>${rows.map(hit =>
        hitMarkup(hit, query, `data-tid="${esc(hit.tid)}" data-seq="${hit.seq}"`)).join('')}`;
    }
    if (!html) html = `<div class="search-note">${esc(t('search.no_results'))}</div>`;
    else if (hits.length >= 50) html += `<div class="search-note">${esc(t('search.latest_only'))}</div>`;
  }
  // Restore a focused list item across incoming events without moving focus from the composer.
  const focus = document.activeElement;
  const focusedTid = focus?.closest?.('#tlist .cell, #tlist .hit')?.dataset.tid;
  const focusedSeq = focus?.dataset.seq;
  const list = document.querySelector('#tlist');
  list.innerHTML = html;
  if (focusedTid) [...list.querySelectorAll('.cell, .hit')].find(cell =>
    cell.dataset.tid === focusedTid && cell.dataset.seq === focusedSeq)?.focus();
}
function setGlobalSearch(open) {
  const input = document.querySelector('#q');
  document.querySelector('#globalSearch').hidden = !open;
  document.querySelector('#gSearch').setAttribute('aria-pressed', String(open));
  if (open) { input.focus(); return; }
  ++request; clearTimeout(searchTimer); query = ''; hits = null; input.value = '';
  renderTopics();
}
async function migrateSeen() {
  const epoch = readEpoch;
  if (!active || migrationEpoch === epoch) return;
  migrationEpoch = epoch;
  const pending = topics.filter(topic => !migrated.has(topic.tid)).map(topic => topic.tid);
  try {
    await Promise.all(Array.from({ length: Math.min(4, pending.length) }, async () => {
      while (active && epoch === readEpoch && pending.length) {
        const tid = pending.shift();
        migrated.add(tid);
        let legacy = null;
        try {
          const raw = localStorage.getItem(`dtw-seen:${tid}`);
          if (raw !== null && Number.isInteger(Number(raw))) legacy = Number(raw);
        } catch { /* Server cursors work when browser storage is blocked. */ }
        if (legacy === null || (storedSeen(tid) !== null && legacy <= storedSeen(tid))) continue;
        const write = beginRead();
        let succeeded = false;
        try {
          const result = await api(`/topics/${encodeURIComponent(tid)}/seen`, { method: 'PUT', body: { seq: legacy } });
          if (!active || epoch !== readEpoch) return;
          mergeSeen(tid, result.seen);
          succeeded = true;
          try { localStorage.removeItem(`dtw-seen:${tid}`); } catch { /* Optional legacy cleanup. */ }
        } catch (error) {
          if (active && epoch === readEpoch && error.code !== 'auth_required') notify('error.generic');
        } finally {
          if (active && epoch === readEpoch) finishRead(write, succeeded);
        }
      }
    }));
  } finally {
    if (migrationEpoch === epoch) migrationEpoch = null;
  }
}
export async function refreshTopics({ badgeRequest = false, onSnapshot } = {}) {
  if (onSnapshot) pendingSnapshot = onSnapshot;
  const observedBusy = new Map(busyEvents);
  const generation = ++revision, authEpoch = readEpoch, requestedBadgeEpoch = badgeEpoch;
  ++topicsInFlight;
  try {
    const data = await api('/topics');
    if (!active || generation !== revision) return;
    const previous = getTopic();
    topics = data.topics;
    for (const topic of topics) {
      // Each busy event has a new identity, even if its value did not change.
      const event = busyEvents.get(topic.tid);
      topic.busyFromSnapshot = event === observedBusy.get(topic.tid);
      if (!topic.busyFromSnapshot) {
        topic.busy = event.value;
        topic.busy_kind = event.busyKind;
      }
      mergeSeen(topic.tid, topic.seen);

      if (topic.name_key) topic.name = t(topic.name_key);
      topic.name ||= topic.tid === 'unknown' ? t('topic.unknown_name') : topic.topic_id === null
        ? t('topic.general') : `Topic #${topic.topic_id}`;
      if (topic.group === 'imported') topic.preview = t('topic.imported_preview', { n: topic.count });
    }
    if (requestedBadgeEpoch === badgeEpoch) applyBadges();
    // The newest topic request can supply the snapshot for an older recovery request.
    const applySnapshot = pendingSnapshot;
    pendingSnapshot = null;
    applySnapshot?.(topics);
    const current = getTopic();
    if (!current) selectTopic(topics[0]?.tid, null, false);
    else {
      document.dispatchEvent(new CustomEvent('topic-updated', { detail: current }));
      if (current.busy !== previous?.busy || current.busy_kind !== previous?.busy_kind
          || (current.busy && current.busyFromSnapshot !== previous?.busyFromSnapshot)) {
        document.dispatchEvent(new CustomEvent('topic-busy-updated'));
      }
    }
    renderTopics();
    document.dispatchEvent(new CustomEvent('topics-updated', { detail: topics }));
    void migrateSeen();
  } catch (error) {
    if (active && generation === revision) {
      // Direct callers report their own failures, but follow the same retry schedule.
      badgeRefreshFailed(error, requestedBadgeEpoch === badgeEpoch, badgeRequest);
    }
    throw error;
  } finally {
    if (authEpoch === readEpoch) {
      --topicsInFlight;
      armBadgeRefresh();
    }
  }
}
export function noteEntry(tid, entry) {
  const topic = topics.find(item => item.tid === tid);
  if (!topic) return;
  topic.last_ts = entry.ts; topic.preview = entry.text; topic.count++;
  if (entry.imported) topic.imported_count++;
  topics.sort((a, b) => (b.last_ts || '').localeCompare(a.last_ts || ''));
  renderTopics();
}
function clearRenameError() {
  const error = document.querySelector('#renameError'), input = document.querySelector('#renameName');
  error.hidden = true; error.textContent = ''; delete error.dataset.i18n;
  input.removeAttribute('aria-invalid'); input.removeAttribute('aria-describedby');
}
function renameError(key) {
  const error = document.querySelector('#renameError'), input = document.querySelector('#renameName');
  error.dataset.i18n = key; error.textContent = t(key); error.hidden = false;
  input.setAttribute('aria-invalid', 'true'); input.setAttribute('aria-describedby', 'renameError'); input.focus();
}
async function renameCurrentTopic() {
  const topic = getTopic(), form = document.querySelector('#renameForm');
  const input = document.querySelector('#renameName'), name = input.value.trim(), generation = renameEpoch;
  if (!active || renameBusy) return;
  if (!topic?.renamable || renaming !== topic.tid) {
    renameError('error.generic');
    input.disabled = true; form.querySelector('button[type="submit"]').disabled = true;
    return;
  }
  clearRenameError();
  if (!name) { renameError('rename.empty'); return; }
  if (!form.reportValidity()) return;
  renameBusy = true; form.setAttribute('aria-busy', 'true');
  form.querySelectorAll('input, button').forEach(element => { element.disabled = true; });
  document.querySelector('#renameClose').disabled = true;
  try {
    await api(`/topics/${encodeURIComponent(topic.tid)}`, { method: 'PATCH', body: { name } });
    if (!active || generation !== renameEpoch) return;
    await refreshTopics();
    if (active && generation === renameEpoch) document.querySelector('#renameDlg').close();
  } catch (error) {
    if (active && generation === renameEpoch && error.code !== 'auth_required') renameError(
      ['telegram_unavailable', 'bot_unreachable', 'read_only'].includes(error.code) ? `error.${error.code}` : 'error.generic');
  } finally {
    if (generation === renameEpoch) {
      renameBusy = false; form.setAttribute('aria-busy', 'false');
      form.querySelectorAll('input, button').forEach(element => { element.disabled = false; });
      document.querySelector('#renameClose').disabled = false;
      if (document.querySelector('#renameDlg').open) input.focus();
    }
  }
}
export function initTopics() {
  document.querySelector('#markAllRead').addEventListener('click', () => { void markAllSeen(); });
  document.addEventListener('read-state', event => {
    if (!active) return;
    syncSeen(event.detail.seen);
    for (const [tid, cursor] of Object.entries(event.detail.seen)) {
      if (Number.isInteger(cursor)) awaitingUnread.add(tid);
    }
    scheduleBadgeRefresh();
  });
  const dialog = document.querySelector('#renameDlg'), form = document.querySelector('#renameForm');
  const input = document.querySelector('#renameName'), opener = document.querySelector('#headerRename');
  opener.addEventListener('click', () => {
    const topic = getTopic();
    if (!active || !topic?.renamable || renameBusy) return;
    renaming = topic.tid; input.value = topic.name; clearRenameError();
    input.disabled = false; form.querySelector('button[type="submit"]').disabled = false;
    document.dispatchEvent(new CustomEvent('close-header-menus'));
    dialog.showModal(); input.focus(); input.select();
  });
  for (const id of ['renameClose', 'renameCancel']) document.querySelector(`#${id}`).addEventListener('click', () => {
    if (!renameBusy) dialog.close();
  });
  dialog.addEventListener('cancel', event => { if (renameBusy) event.preventDefault(); });
  dialog.addEventListener('close', () => { renaming = null; clearRenameError(); opener.focus(); });
  input.addEventListener('input', clearRenameError);
  form.addEventListener('submit', event => { event.preventDefault(); void renameCurrentTopic(); });
  document.addEventListener('language-changed', () => {
    for (const topic of topics) {
      if (topic.name_key) topic.name = t(topic.name_key);
      if (topic.group === 'imported') topic.preview = t('topic.imported_preview', { n: topic.count });
    }
    renderTopics();
  });
  document.addEventListener('auth-change', event => {
    active = event.detail.authenticated; ++readEpoch; markingAll = false;
    ++revision; ++badgeEpoch;
    clearTimeout(badgeTimer);
    badgeDue = badgeDeadline = null;
    historyRetry = null;
    topicsInFlight = readWrites = badgeRetries = 0;
    badgeNotified = false;
    pendingRead.clear(); awaitingUnread.clear();
    document.querySelector('#markAllRead').disabled = false;
    if (!active) {
      ++renameEpoch; renaming = null; renameBusy = false; dialog.close(); clearRenameError();
      form.setAttribute('aria-busy', 'false');
      form.querySelectorAll('input, button').forEach(element => { element.disabled = false; });
      document.querySelector('#renameClose').disabled = false;
      topics = []; selected = null;
      pendingSnapshot = null; busyEvents.clear();
      serverUnread.clear(); seen.clear(); confirmed.clear(); migrated.clear(); setGlobalSearch(false);
    }
  });
  document.querySelector('#tlist').addEventListener('click', event => {
    const button = event.target.closest('[data-tid]');
    if (!button) return;
    const topic = topics.find(item => item.tid === button.dataset.tid);
    const seq = button.dataset.seq === undefined ? null : Number(button.dataset.seq);
    const focusComposer = !!(event.isTrusted && seq === null && topic && !topic.read_only && topic.tid !== 'unknown');
    selectTopic(button.dataset.tid, seq, true, focusComposer);
    if (focusComposer) {
      renderRoute();
      document.querySelector('#msgIn').focus();
    }
  });
  const searchBox = document.querySelector('#globalSearch'), searchToggle = document.querySelector('#gSearch');
  searchToggle.addEventListener('click', () => setGlobalSearch(searchBox.hidden));
  document.querySelector('#topicsPane').addEventListener('keydown', event => {
    if (event.key !== 'Escape' || event.isComposing || searchBox.hidden) return;
    setGlobalSearch(false); searchToggle.focus();
  });
  document.querySelector('#q').addEventListener('input', event => {
    query = event.target.value.trim(); hits = null; const generation = ++request;
    clearTimeout(searchTimer); renderTopics();
    if (!query) return;
    searchTimer = setTimeout(async () => {
      try {
        const data = await api(`/search?q=${encodeURIComponent(query.slice(0, 200))}`);
        if (active && generation === request) { hits = data.hits; renderTopics(); }
      } catch (error) { if (active && generation === request && error.code !== 'auth_required') notify('error.generic'); }
    }, 300);
  });
  const create = document.querySelector('.tfoot button');
  create.addEventListener('click', async () => {
    create.disabled = true;
    try {
      const result = await api('/topics', { method: 'POST', body: { name: t('topic.new_default') } });
      await refreshTopics(); selectTopic(result.topic.tid, null, false); go('manage');
      document.dispatchEvent(new CustomEvent('topic-created', { detail: result.topic }));
    } catch (error) { if (error.code !== 'auth_required') notify(error.code === 'telegram_unavailable' ? 'error.telegram_unavailable' : 'error.generic'); }
    finally { create.disabled = false; }
  });
}
