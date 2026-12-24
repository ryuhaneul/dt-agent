import { api } from './api.js';
import { t } from './i18n.js';
import { esc } from './md.js';
import { getTopic, refreshTopics } from './topics.js';

const PROVIDERS = { claude: 'Claude', codex: 'Codex', gemini: 'Gemini', grok: 'Grok' };
// A level without a translation is shown as the server sends it.
const effortName = effort => t(`model.effort_${effort}`) || effort;

export function initModel() {
  const dialog = document.querySelector('#modelDlg'), header = document.querySelector('#tModel');
  const notice = document.querySelector('#modelNotice'), save = document.querySelector('#modelSave');
  const cancel = document.querySelector('#modelCancel');
  // `topic` is null while the dialog edits the default for new topics.
  let topic = null, state = null, tab = null, model = null, effort = null, errorKey = null;
  let opener = null, saving = false, version = 0, authenticated = false;

  const path = () => topic ? `/topics/${encodeURIComponent(topic.tid)}/model` : '/model';
  const listed = id => state?.options.flatMap(option => option.models).find(item => item.id === id);
  const shown = () => state?.options.find(option => option.provider === tab)?.models ?? [];
  // The selection survives a tab change, but is edited and saved only on its own tab.
  const picked = () => shown().find(item => item.id === model);
  const valid = () => {
    const choice = picked();
    return !!choice && (!choice.efforts.length || choice.efforts.includes(effort));
  };
  function renderHeader() {
    const current = getTopic();
    header.disabled = !authenticated || !current || current.read_only || current.tid === 'unknown';
    const level = current?.effort ? effortName(current.effort) : '';
    header.innerHTML = `<span>${esc(current?.model || '—')}${level ? ` <small>${esc(level)}</small>` : ''}</span>`;
    const value = [current?.model, level].filter(Boolean).join(' ');
    const name = value ? `${t('model.topic_title')}: ${value}` : t('model.topic_title');
    header.setAttribute('aria-label', name); header.title = name;
  }
  const chip = (key, pressed, label) =>
    `<button type="button" class="ac-chip" data-key="${esc(key)}" aria-pressed="${pressed}">${esc(label)}</button>`;
  function render() {
    const focused = dialog.contains(document.activeElement) ? document.activeElement.dataset.key : undefined;
    const loading = !state && !errorKey;
    notice.hidden = !loading && !errorKey;
    notice.className = loading ? 'hint' : 'ac-error';
    notice.setAttribute('role', loading ? 'status' : 'alert');
    notice.textContent = notice.hidden ? '' : t(loading ? 'autocompact.loading' : errorKey);
    document.querySelector('#modelTitle').textContent = t(topic ? 'model.topic_title' : 'model.default_title');
    document.querySelector('#modelContext').textContent = topic ? topic.name : t('model.default_context');
    document.querySelector('#modelNote').textContent = t(topic ? 'model.topic_note' : 'model.default_note');
    const pick = document.querySelector('#modelPick'), levels = document.querySelector('#modelEffort');
    const choice = picked();
    document.querySelector('#modelNow').hidden = pick.hidden = !state;
    levels.hidden = !choice?.efforts.length;
    pick.disabled = levels.disabled = saving;
    cancel.disabled = saving;
    save.disabled = saving || !valid();
    if (!state) return;
    document.querySelector('#modelNowLabel').textContent = t(topic ? 'model.now_topic' : 'model.now_default');
    document.querySelector('#modelNowValue').textContent =
      [listed(state.model)?.label ?? state.model, state.effort && effortName(state.effort)].filter(Boolean).join(' · ');
    document.querySelector('#modelTabs').innerHTML = state.options.map(({ provider }) =>
      `<button type="button" role="tab" data-key="tab:${esc(provider)}" aria-selected="${provider === tab}">${esc(PROVIDERS[provider] ?? provider)}</button>`).join('');
    document.querySelector('#modelList').innerHTML = shown().length
      ? shown().map(item => chip(`model:${item.id}`, item.id === model, item.label)).join('')
      : `<p class="hint">${esc(t('model.no_models'))}</p>`;
    document.querySelector('#modelEfforts').innerHTML = (choice?.efforts ?? [])
      .map(item => chip(`effort:${item}`, item === effort, effortName(item))).join('');
    // The buttons are rebuilt, so keyboard focus moves to the new copy.
    if (focused) [...dialog.querySelectorAll('[data-key]')].find(node => node.dataset.key === focused)?.focus();
  }
  function choose(id) {
    model = id;
    const { efforts } = picked();
    // A model without efforts keeps the level for the next model that has them.
    if (efforts.length && !efforts.includes(effort)) effort = efforts.includes('medium') ? 'medium' : efforts[0];
  }
  function apply(data) {
    state = data;
    const current = data.options.find(option => option.models.some(item => item.id === data.model));
    tab = (current ?? data.options[0])?.provider ?? null;
    model = current ? data.model : null;
    effort = data.effort;
    render();
  }
  async function show(selected, source) {
    const generation = ++version;
    topic = selected; opener = source; state = null; model = effort = tab = errorKey = null; saving = false;
    render();
    dialog.showModal();
    try {
      const data = await api(path());
      if (generation === version) apply(data);
    } catch (error) {
      if (generation !== version) return;
      errorKey = error.code === 'bot_unreachable' ? 'error.bot_unreachable' : 'error.generic';
      render();
    }
  }
  async function submit() {
    if (saving || !valid()) return;
    const generation = version;
    saving = true; errorKey = null; render();
    // Disabled controls drop focus; keep it inside the dialog.
    document.querySelector('#modelClose').focus();
    try {
      await api(path(), { method: 'PUT', body: { model, effort: picked().efforts.length ? effort : null } });
      if (generation === version) dialog.close();
      // The topics event also does this, but it can arrive late.
      await refreshTopics().catch(() => {});
    } catch (error) {
      if (generation !== version) return;
      saving = false;
      errorKey = error.code === 'web_turn_running' ? 'model.busy'
        : error.code === 'bot_unreachable' ? 'error.bot_unreachable' : 'error.generic';
      render();
    }
  }

  header.addEventListener('click', () => { void show(getTopic(), header); });
  document.querySelector('#gModel').addEventListener('click', event => { void show(null, event.currentTarget); });
  dialog.addEventListener('click', event => {
    const key = event.target.closest('[data-key]')?.dataset.key;
    if (!key || saving) return;
    const [kind, value] = [key.slice(0, key.indexOf(':')), key.slice(key.indexOf(':') + 1)];
    if (kind === 'tab') tab = value;
    else if (kind === 'model') choose(value);
    else effort = value;
    render();
  });
  save.addEventListener('click', () => { void submit(); });
  cancel.addEventListener('click', () => dialog.close());
  document.querySelector('#modelClose').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    // Native close events are queued: a newly reopened modal owns its new state.
    if (dialog.open) return;
    ++version; state = null;
    if (authenticated) opener?.focus();
    opener = null;
  });
  for (const name of ['topic-selected', 'topic-updated', 'topics-updated']) document.addEventListener(name, renderHeader);
  document.addEventListener('topic-selected', () => { if (dialog.open) dialog.close(); });
  document.addEventListener('language-changed', () => { renderHeader(); if (dialog.open) render(); });
  document.addEventListener('auth-change', event => {
    authenticated = event.detail.authenticated;
    if (!authenticated) { ++version; if (dialog.open) dialog.close(); }
    renderHeader();
  });
}
