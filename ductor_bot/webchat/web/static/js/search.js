import { api } from './api.js';
import { notify } from './auth.js';
import { t } from './i18n.js';
import { esc } from './md.js';
import { getTopic, hitMarkup, queryPattern, selectTopic } from './topics.js';

// Search within the open topic; `tid` is null while the search line is closed.
let tid = null, query = '', hits = null, current = 0, request = 0, timer, moving = null;

// Ranges of the query in one message body; activity and attachment labels are not message text.
function matches(body, pattern) {
  const ranges = [], walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.parentElement.closest('button, .activity-trace, .message-attachment')) continue;
    for (const match of node.data.matchAll(pattern)) {
      const range = new Range();
      range.setStart(node, match.index); range.setEnd(node, match.index + match[0].length);
      ranges.push(range);
    }
  }
  return ranges;
}

export function initSearch() {
  const toggle = document.querySelector('#tSearch'), panel = document.querySelector('#find');
  const input = document.querySelector('#findQ'), count = document.querySelector('#findCount');
  const list = document.querySelector('#findHits'), thread = document.querySelector('#thread');

  // Only classes and highlight ranges change, so the message DOM stays as rendered.
  function highlight() {
    const hit = tid === null ? null : hits?.[current];
    const found = hit ? thread.querySelector(`[data-entry-seq="${Number(hit.seq)}"]`) : null;
    for (const node of thread.querySelectorAll('.found')) if (node !== found) node.classList.remove('found');
    found?.classList.add('found');
    if (!globalThis.CSS?.highlights) return;
    CSS.highlights.delete('find'); CSS.highlights.delete('find-now');
    if (tid === null || !query) return;
    const others = new Highlight(), now = new Highlight(), pattern = queryPattern(query);
    for (const body of thread.querySelectorAll('[data-entry-seq] .md')) {
      const target = found?.contains(body) ? now : others;
      for (const range of matches(body, pattern)) target.add(range);
    }
    CSS.highlights.set('find', others); CSS.highlights.set('find-now', now);
  }
  function render() {
    const total = hits?.length ?? 0;
    count.textContent = hits ? `${total ? current + 1 : 0} / ${total}` : '';
    for (const id of ['findPrev', 'findNext']) document.querySelector(`#${id}`).disabled = !total;
    list.hidden = !hits;
    let html = '';
    if (hits) {
      html = hits.map((hit, index) => hitMarkup(hit, query, `data-index="${index}" aria-current="${index === current}"`)).join('');
      if (!total) html = `<div class="search-note">${esc(t('search.no_results'))}</div>`;
      else if (total >= 50) html += `<div class="search-note">${esc(t('search.latest_only'))}</div>`;
    }
    list.innerHTML = html;
    list.querySelector('[aria-current="true"]')?.scrollIntoView({ block: 'nearest' });
    highlight();
  }
  function show(index) {
    if (!hits?.length) return;
    current = (index + hits.length) % hits.length;
    render();
    moving = hits[current].seq;
    // focusComposer: the caller owns focus, so opening the message leaves it on the search line.
    selectTopic(tid, hits[current].seq, false, true);
  }
  function reset() {
    ++request; clearTimeout(timer); hits = null; current = 0; moving = null;
  }
  function close() {
    reset(); tid = null; query = ''; input.value = '';
    panel.hidden = true; toggle.setAttribute('aria-pressed', 'false');
    render();
  }
  function sync() {
    const topic = getTopic();
    toggle.disabled = !topic;
    if (tid !== null && topic?.tid !== tid) close();
  }

  toggle.addEventListener('click', () => {
    if (tid !== null) { close(); return; }
    tid = getTopic().tid; panel.hidden = false; toggle.setAttribute('aria-pressed', 'true');
    render(); input.focus();
  });
  document.querySelector('#findClose').addEventListener('click', () => { close(); toggle.focus(); });
  document.querySelector('#findPrev').addEventListener('click', () => show(current - 1));
  document.querySelector('#findNext').addEventListener('click', () => show(current + 1));
  list.addEventListener('click', event => {
    const button = event.target.closest('[data-index]');
    if (!button) return;
    input.focus(); show(Number(button.dataset.index));
  });
  panel.addEventListener('keydown', event => {
    if (event.isComposing) return;
    if (event.key === 'Escape') { event.preventDefault(); close(); toggle.focus(); }
    else if (event.key === 'Enter' && event.target === input) {
      event.preventDefault(); show(current + (event.shiftKey ? -1 : 1));
    }
  });
  input.addEventListener('input', () => {
    reset(); query = input.value.trim(); render();
    if (!query) return;
    const generation = request;
    timer = setTimeout(async () => {
      try {
        const data = await api(`/search?q=${encodeURIComponent(query.slice(0, 200))}&tid=${encodeURIComponent(tid)}`);
        if (generation !== request) return;
        hits = data.hits;
        if (hits.length) show(0);
        else render();
      } catch (error) { if (generation === request && error.code !== 'auth_required') notify('error.generic'); }
    }, 300);
  });
  // The thread centres the message. One too tall for 16px margins centres its first match instead.
  document.addEventListener('entry-shown', event => {
    if (event.detail.seq !== moving) return;
    moving = null;
    const message = thread.querySelector(`[data-entry-seq="${Number(event.detail.seq)}"]`);
    if (!message) return;
    const view = thread.getBoundingClientRect(), box = message.getBoundingClientRect();
    if (box.height <= view.height - 32) return;
    const pattern = queryPattern(query);
    const match = [...message.querySelectorAll('.md')].flatMap(body => matches(body, pattern))
      .find(range => range.getClientRects().length);
    if (!match) { thread.scrollTop += box.top - view.top - 16; return; }
    const line = match.getBoundingClientRect();
    thread.scrollTop += line.top + line.height / 2 - view.top - view.height / 2;
  });
  // Rerenders replace message nodes, which drops the class and the highlight ranges.
  new MutationObserver(() => { if (tid !== null) highlight(); })
    .observe(thread, { childList: true, subtree: true, characterData: true });
  for (const name of ['topic-selected', 'topics-updated', 'auth-change']) document.addEventListener(name, sync);
  document.addEventListener('language-changed', render);
}
