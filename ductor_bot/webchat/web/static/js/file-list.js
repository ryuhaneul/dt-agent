// Files exchanged in one topic or in all topics, listed in one dialog.
import { api } from './api.js';
import { sizeLabel } from './attachment-view.js';
import { dayLabel, localDay, messageDate, messageFormats } from './chat.js';
import { t } from './i18n.js';
import { esc } from './md.js';
import { getTopic, getTopics } from './topics.js';

const PAGE = 100;
const FILE_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/></svg>';
const DOWNLOAD_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 4v11m0 0 4.5-4.5M12 15l-4.5-4.5M5 19.5h14"/></svg>';

function extension(name) {
  const dot = name.lastIndexOf('.'), value = dot > 0 ? name.slice(dot + 1) : '';
  return value && value.length <= 5 ? esc(value.toUpperCase()) : FILE_ICON;
}

// Only the address this row's own identifiers lead to is used as a link or image source.
function address(file) {
  if (!/^[a-f0-9]{32}$/.test(file.id)) return null;
  const base = `/api/topics/${encodeURIComponent(file.tid)}/messages/${encodeURIComponent(file.entry_id)}/attachments/${file.id}`;
  return file.download_url === base ? base : null;
}

// `topic` is the name shown in the all-topic list, and null in a topic list.
function rowMarkup(file, date, topic) {
  const href = address(file), name = String(file.name), expired = file.status === 'expired';
  const preview = href && file.preview_url === `${href}/preview` ? file.preview_url : null;
  const facts = expired ? `<span class="file-expired">${esc(t('attach.expired'))}</span>`
    : `<span>${esc(t(`search.role_${file.role}`))} · ${esc(sizeLabel(file.size))}</span>${date ? `<span class="file-time">· ${esc(messageFormats().clock.format(date))}</span>` : ''}`;
  return `<li class="file-row${expired ? ' gone' : ''}"><span class="file-thumb" data-name="${esc(name)}" aria-hidden="true">${preview ? `<img src="${esc(preview)}" alt="" loading="lazy">` : extension(name)}</span>`
    + `<div><div class="file-name" title="${esc(name)}">${esc(name)}</div><div class="file-meta">${topic === null ? '' : `<span class="file-topic">${esc(topic)}</span><span>·</span>`}${facts}</div></div>`
    + (href ? `<a class="file-dl" href="${esc(href)}" download title="${esc(t('attach.download'))}" aria-label="${esc(t('attach.download_name', { name }))}">${DOWNLOAD_ICON}</a>` : '<span></span>')
    + '</li>';
}

export function initFileList() {
  const dialog = document.querySelector('#fileListDlg'), body = document.querySelector('#fileListBody');
  const title = document.querySelector('#fileListTitle'), context = document.querySelector('#fileListContext');
  const input = document.querySelector('#fileListQ'), count = document.querySelector('#fileListCount');
  const rows = document.querySelector('#fileListRows'), note = document.querySelector('#fileListNote');
  const more = document.querySelector('#fileListMore'), status = document.querySelector('#fileListStatus');
  const topicButton = document.querySelector('#tFiles'), allButton = document.querySelector('#gFiles');
  // `tid` is null for the all-topic list. A response from an older `generation` is dropped.
  let tid = null, generation = 0, offset = 0, loadingMore = false, timer, opener = null, restore = false;
  const shown = new Set();

  function say(message, visible = true) {
    note.textContent = visible ? message : '';
    note.hidden = !visible || !message;
    status.textContent = message;
  }
  function clear() {
    ++generation; clearTimeout(timer);
    shown.clear(); rows.replaceChildren(); count.textContent = ''; more.hidden = true; say('');
  }
  function append(files) {
    for (const file of files) {
      const key = `${file.entry_id}:${file.id}`;
      if (shown.has(key)) continue;
      shown.add(key);
      const date = messageDate(file.ts), day = localDay(date);
      let group = rows.lastElementChild;
      if (group?.dataset.day !== day) {
        const id = `fileDay${rows.childElementCount}`;
        rows.insertAdjacentHTML('beforeend', `<section data-day="${day}"><h3 class="file-day" id="${id}">${esc(dayLabel(date))}</h3><ul aria-labelledby="${id}"></ul></section>`);
        group = rows.lastElementChild;
      }
      const topic = tid === null ? getTopics().find(item => item.tid === file.tid)?.name ?? file.topic : null;
      group.lastElementChild.insertAdjacentHTML('beforeend', rowMarkup(file, date, topic));
    }
  }
  // The first page replaces the list; a later page is added below the rows already shown.
  async function load(next) {
    const run = generation, query = input.value.trim().slice(0, 200);
    const path = tid === null ? '/attachments' : `/topics/${encodeURIComponent(tid)}/attachments`;
    // An earlier error note stays until the next page is in: removing it first would move the scroll position.
    if (next) { loadingMore = true; status.textContent = ''; }
    else if (!rows.childElementCount) say(t('cron.loading'));
    try {
      const data = await api(`${path}?q=${encodeURIComponent(query)}&offset=${next}`);
      if (run !== generation) return;
      if (!next) { shown.clear(); rows.replaceChildren(); body.scrollTop = 0; }
      offset = next;
      append(data.files);
      count.textContent = t('filelist.count', { n: data.total });
      more.hidden = !(offset + PAGE < data.total);
      // A page can hold no rows when none of its files can be served.
      if (!rows.childElementCount && more.hidden) say(t(query ? 'search.no_results' : 'filelist.empty'));
      else { say(''); status.textContent = count.textContent; }
    } catch (error) {
      if (run !== generation || error.code === 'auth_required') return;
      if (!next) clear();
      say(t('error.generic'));
    } finally {
      if (run === generation) loadingMore = false;
    }
  }
  function open(button, scope) {
    opener = button; restore = true; tid = scope; loadingMore = false;
    clear();
    input.value = '';
    title.textContent = t(scope === null ? 'filelist.all_title' : 'filelist.topic_title');
    context.textContent = scope === null ? t('filelist.all_description') : getTopic().name;
    input.placeholder = t(scope === null ? 'filelist.search_all' : 'filelist.search_topic');
    input.setAttribute('aria-label', input.placeholder);
    dialog.showModal();
    // Touch devices keep the keyboard closed until the search field is tapped.
    (matchMedia('(pointer: fine)').matches ? input : title).focus();
    void load(0);
  }
  // Leaving the topic, the screen or the session closes the list without moving focus back.
  // The router may have closed the dialog already, before announcing the new route.
  function leave() {
    restore = false; clear(); input.value = ''; context.textContent = '';
    dialog.close();
  }
  function sync() {
    const topic = getTopic();
    topicButton.disabled = !topic || topic.tid === 'unknown';
  }

  topicButton.addEventListener('click', () => open(topicButton, getTopic().tid));
  allButton.addEventListener('click', () => open(allButton, null));
  document.querySelector('#fileListClose').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    // The event is queued, so the dialog may already have been opened again.
    if (dialog.open) return;
    clear();
    if (restore) opener?.focus();
  });
  input.addEventListener('input', () => {
    ++generation; clearTimeout(timer); loadingMore = false; more.hidden = true; status.textContent = '';
    timer = setTimeout(() => void load(0), 300);
  });
  more.addEventListener('click', () => { if (!loadingMore) void load(offset + PAGE); });
  // Image errors do not bubble, and the content security policy forbids inline handlers.
  rows.addEventListener('error', event => {
    const thumb = event.target.closest('.file-thumb');
    if (thumb) thumb.innerHTML = extension(thumb.dataset.name);
  }, true);
  document.addEventListener('topic-selected', () => { leave(); sync(); });
  document.addEventListener('topics-updated', sync);
  document.addEventListener('route-change', leave);
  document.addEventListener('auth-change', event => {
    allButton.disabled = !event.detail.authenticated;
    if (!event.detail.authenticated) leave();
    sync();
  });
}
