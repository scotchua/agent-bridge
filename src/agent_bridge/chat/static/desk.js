'use strict';

const $ = id => document.getElementById(id);
const names = {claude: 'Claude', codex: 'Codex'};
const stepNames = {write: 'Write', review: 'Review', revise: 'Revise'};
const decisionMessages = {approve: 'Approved.', 'not-needed': 'Marked not needed.',
  'stop-showing': 'This item is now hidden.'};
const date = new Intl.DateTimeFormat(undefined, {dateStyle: 'medium'});
const fragment = new URLSearchParams(location.hash.slice(1));
if (fragment.has('token')) {
  sessionStorage.setItem('room-token', fragment.get('token'));
  history.replaceState(null, '', location.pathname);
}

let selected = null;
let detail = null;
let queue = [];
let queueKey = '';
let generation = 0;
let busy = false;
let refreshing = false;
let toolStates = {};
let previewTimer, saveTimer, previewSequence = 0;
const edits = new Map(storedEdits());
const choices = new Map();
const expanded = new Set();
const rendered = new Map();

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

// Unsaved draft text stays in this browser tab, so a page refresh can't lose it.
function storedEdits() {
  try {
    return JSON.parse(sessionStorage.getItem('desk-edits')) || [];
  } catch {
    return [];
  }
}

function keepEdits() {
  try {
    if (edits.size) sessionStorage.setItem('desk-edits', JSON.stringify([...edits]));
    else sessionStorage.removeItem('desk-edits');
  } catch {
    // The browser's storage is full. Leaving the page still warns first.
  }
}

function setText(id, text) {
  if ($(id).textContent !== text) $(id).textContent = text;
}

function replaceWhenChanged(id, value, build) {
  const key = JSON.stringify(value);
  if (rendered.get(id) === key) return;
  $(id).replaceChildren(...build(value));
  rendered.set(id, key);
}

async function api(path, body) {
  const response = await fetch('/api/desk' + path, {
    method: body === undefined ? 'GET' : 'POST',
    headers: {
      'Authorization': 'Bearer ' + (sessionStorage.getItem('room-token') || ''),
      'Content-Type': 'application/json',
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.error);
    error.status = response.status;
    throw error;
  }
  return result;
}

function report(error) {
  setText('notice', error.message);
}

async function updatePlan() {
  const sequence = ++previewSequence;
  try {
    const plan = await api('/preview', {text: $('request').value, choice: $('lead').value || null});
    if (sequence !== previewSequence) return;
    const off = tool => toolStates[tool] && toolStates[tool].state !== 'ready';
    const lead = names[plan.lead], reviewer = names[plan.reviewer];
    setText('plan', $('workspace-private').checked ? 'Your work is marked private, so nothing is sent to a tool.'
      : off(plan.lead) && off(plan.reviewer) ? lead + ' and ' + reviewer + " aren't ready yet."
      : off(plan.lead) ? lead + " isn't ready, so " + reviewer + ' will write it. It will not be reviewed.'
      : off(plan.reviewer) ? lead + ' will write it. ' + reviewer + " isn't ready, so it will not be reviewed."
      : lead + ' will lead ' + plan.reason + '. ' + reviewer + ' will review.');
    setText('preview-prompt', plan.prompt);
  } catch (error) {
    if (sequence === previewSequence) report(error);
  }
}

function planSoon() {
  ++previewSequence;
  clearTimeout(previewTimer);
  previewTimer = setTimeout(updatePlan, 200);
}

function toggle(control, panel) {
  const open = $(panel).hidden;
  $(panel).hidden = !open;
  $(control).setAttribute('aria-expanded', String(open));
  return open;
}

function queueButton(text, key, className) {
  const button = node('button', text, className);
  button.type = 'button';
  button.dataset.key = key;
  return button;
}

function listItem(item) {
  const button = queueButton(undefined, 'item-' + item.id, 'item-link');
  button.dataset.id = item.id;
  const source = item.kind === 'incoming' ? item.job + ' (' + (names[item.app] || item.app) + ')' : 'Your request';
  button.append(node('strong', item.title), node('span', source + ' · ' + date.format(item.created * 1000), 'soft'));
  if (item.message) button.append(node('span', item.message, 'flag'));
  if (item.excerpt) button.append(node('span', item.excerpt, 'soft excerpt'));
  button.onclick = () => chooseItem(item.id);
  return button;
}

function renderQueue() {
  const key = JSON.stringify([queue, [...expanded]]);
  const list = $('queue');
  if (key !== queueKey) {
    const focused = list.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    const sections = [];
    for (const [status, label] of [['needs_you', 'Needs you'], ['working', 'Working'], ['handled', 'Handled']]) {
      const items = queue.filter(item => item.status === status);
      const section = node('section');
      section.append(node('h2', label + ' (' + items.length + ')'));
      const sources = new Map();
      if (status === 'needs_you') {
        for (const item of items) {
          if (item.kind !== 'incoming') continue;
          const source = JSON.stringify([item.app, item.job]);
          if (!sources.has(source)) sources.set(source, []);
          sources.get(source).push(item);
        }
      }
      for (const item of items) {
        const source = JSON.stringify([item.app, item.job]);
        const group = sources.get(source);
        const index = group ? group.indexOf(item) : -1;
        if (!group || index < 5 || expanded.has(source)) section.append(listItem(item));
        if (index === 4 && group.length > 5) {
          const open = expanded.has(source);
          const more = queueButton(open ? 'Show fewer from ' + item.job : (group.length - 5) + ' more from ' + item.job,
                                   'more-' + source, 'more');
          more.setAttribute('aria-expanded', String(open));
          more.onclick = () => {
            if (open) expanded.delete(source);
            else expanded.add(source);
            renderQueue();
          };
          section.append(more);
        }
      }
      sections.push(section);
    }
    list.replaceChildren(...sections);
    queueKey = key;
    if (focused) {
      const buttons = [...list.querySelectorAll('button')];
      const target = buttons.find(button => button.dataset.key === focused)
        || buttons.find(button => Number(button.dataset.id) === selected) || buttons[0] || $('request');
      target.focus({preventScroll: target.dataset.key === focused});
    }
  }
  for (const button of list.querySelectorAll('button[data-id]')) {
    const current = String(Number(button.dataset.id) === selected);
    if (button.getAttribute('aria-current') !== current) button.setAttribute('aria-current', current);
  }
}

function focusQueue() {
  ($('queue').querySelector('button[data-id]') || $('request')).focus();
}

function renderDiff(id, diff) {
  replaceWhenChanged(id, diff, changes => (changes || []).map(({op, text}) => (
    node({same: 'span', added: 'ins', removed: 'del'}[op], text)
  )));
}

function renderNotes(notes) {
  $('notes-section').hidden = notes.length === 0;
  replaceWhenChanged('notes', notes, entries => entries.map(note => {
    const entry = node('div', undefined, 'note');
    if (note.quote) {
      const quote = node('p');
      quote.append(node('q', note.quote));
      entry.append(quote);
    }
    entry.append(node('p', (names[note.tool] || note.tool) + ': ' + note.problem));
    if (note.fix) entry.append(node('p', 'Suggested: ' + note.fix));
    if (note.used !== null) {
      const answer = node('p');
      answer.append(node('strong', note.used ? 'Used.' : 'Not used.'), node('span', ' ' + note.reason, 'soft'));
      entry.append(answer);
    }
    return entry;
  }));
}

function renderLink(link) {
  const anchor = $('source-link');
  if (!link) {
    anchor.hidden = true;
    anchor.removeAttribute('href');
    return;
  }
  try {
    const url = new URL(link);
    if (url.protocol === 'http:' || url.protocol === 'https:') {
      setText('source-link', link);
      anchor.href = url.href;
      anchor.hidden = false;
      return;
    }
  } catch {
    // An invalid link has no action.
  }
  anchor.hidden = true;
  anchor.removeAttribute('href');
}

function renderSaved() {
  keepEdits();
  if (!detail) return;
  const edit = edits.get(detail.item.id);
  $('save').hidden = !edit?.conflict;
  $('save').disabled = detail.item.status === 'working';
  setText('saved', edit?.conflict ? 'Draft has unsaved edits.' : edit ? 'Saving…' : 'Saved');
}

function renderItem(next) {
  detail = next;
  $('item').hidden = !next;
  $('empty').hidden = Boolean(next);
  if (!next) return;
  const {item, run, author, reviewers, revision, notes, pending_diff: pending, sent, not_sent: notSent} = next;
  const working = item.status === 'working';
  const handled = item.status === 'handled';
  const incoming = item.kind === 'incoming';
  const unsorted = item.workspace === 'unsorted';
  const focused = document.activeElement;
  setText('title', item.title);
  renderLink(item.link);

  const by = names[author] ? names[author] + (incoming ? ' revised it.' : ' wrote this.')
    : author === 'person' && item.working_text ? 'You edited this.' : '';
  const own = [incoming ? 'Draft from ' + item.job + '.' : '', by].filter(Boolean).join(' ');
  const used = notes.filter(note => note.used === 1).length;
  const noteCount = notes.length + (notes.length === 1 ? ' note' : ' notes');
  const noteSummary = notes.some(note => note.used === null) ? noteCount + '.' : noteCount + ', ' + used + ' used.';
  const review = reviewers.length && notes.length ? reviewers.map(tool => names[tool]).join(' and ')
    + ' reviewed the draft. ' + noteSummary : '';
  setText('credits', [own, review].filter(Boolean).join(' '));
  const progress = run?.phase === 'review' ? 'Reviewing the draft…'
    : run?.phase === 'revise' ? names[run.lead] + ' is revising…' : 'Writing the draft…';
  setText('run-message', working ? progress : (run?.message || ''));
  const failed = !working && !handled && run?.status === 'failed';
  $('asked').hidden = !item.request;
  setText('asked-text', item.request);
  if (failed && !item.working_text && rendered.get('asked') !== run.id) {
    $('asked').open = true;
    rendered.set('asked', run.id);
  }
  $('revision').hidden = revision === null;
  renderDiff('revision-diff', revision);

  const draft = $('draft');
  const edit = edits.get(item.id);
  const text = (edit?.text ?? item.working_text).replace(/\r\n?/g, '\n');
  if (draft.value !== text) {
    const start = draft.selectionStart, end = draft.selectionEnd;
    draft.value = text;
    if (focused === draft) draft.setSelectionRange(start, end);
  }
  draft.readOnly = working;
  renderSaved();
  $('pending').hidden = pending === null;
  setText('pending-title', item.message || 'New version available');
  renderDiff('pending-diff', pending);
  renderNotes(notes);

  $('sent').hidden = sent.length === 0;
  replaceWhenChanged('sent-steps', sent, steps => steps.flatMap(step => [
    node('h3', stepNames[step.role] + ' · ' + names[step.tool]), node('pre', step.prompt),
  ]));

  $('keep-private').setAttribute('aria-pressed', String(Boolean(item.keep_private)));
  $('approve').disabled = working || handled;
  $('changes').disabled = working || Boolean(notSent);
  $('not-needed').disabled = handled;
  $('use-new-version').disabled = $('keep-mine').disabled = working;
  $('move').hidden = !unsorted;
  $('move').disabled = working;
  setText('not-sent', notSent);
  if (notSent && !$('change-form').hidden) toggle('changes', 'change-form');
  $('review').hidden = !incoming || handled;
  $('review').disabled = working || Boolean(notSent);
  $('try-again').disabled = $('finish').disabled = $('retry-request').disabled = Boolean(notSent);
  $('stop-showing').hidden = !incoming;
  $('stop-showing').disabled = working;
  $('try-again').hidden = handled || run?.status !== 'interrupted';
  $('finish').hidden = handled || run?.status !== 'needs_finish';
  $('retry-changes').hidden = !failed || run.kind !== 'changes';
  $('retry-changes').disabled = Boolean(notSent);
  $('retry-request').hidden = incoming || working || handled || Boolean(item.working_text)
    || Boolean(run && (run.status !== 'failed' || run.kind === 'changes'));
  if (focused && $('item').contains(focused) && (focused.disabled || focused.closest('[hidden]'))) $('title').focus();
}

async function refresh(force = true) {
  const current = generation;
  const id = selected;
  const data = await api('/items');
  if (generation !== current) return;
  queue = data.items;
  $('workspace-private').checked = Boolean(data.workspaces.find(workspace => workspace.id === 'my_work')?.private);
  $('workspace-private').disabled = false;
  if ($('start').disabled !== $('workspace-private').checked) {
    $('start').disabled = $('workspace-private').checked;
    updatePlan();
  }
  renderQueue();
  if (id === null) return;
  const row = queue.find(item => item.id === id);
  if (!row) {
    if (edits.has(id)) setText('notice', detail ? 'This item was hidden. Your unsaved text is here to copy.'
      : 'This item was hidden. Your unsaved text: ' + edits.get(id).text);
    else {
      const hadFocus = $('item').contains(document.activeElement);
      select(null);
      if (hadFocus) focusQueue();
    }
    return;
  }
  if (!force && detail?.item.rev === row.rev && row.status !== 'working') return;
  const next = await api('/items/' + id);
  if (generation === current) renderItem(next);
}

async function poll() {
  if (busy || refreshing) return;
  refreshing = true;
  try {
    await refresh(false);
  } catch (error) {
    if (!busy) report(error);
  } finally {
    refreshing = false;
  }
}

async function toolStatus() {
  try {
    const {tools} = await api('/status');
    if (JSON.stringify(tools) !== JSON.stringify(toolStates)) {
      toolStates = tools;
      planSoon();
    }
    replaceWhenChanged('tools', tools, states => Object.entries(states).map(([tool, state]) => {
      const labels = {not_set_up: 'not set up', updated: 'was updated', signed_out: 'signed out', not_allowed: 'sharing off'};
      return node('p', names[tool] + ': ' + (labels[state.state] || state.state) + '. ' + state.next_step);
    }));
  } catch (error) {
    setText('tools', error.message);
  }
}

async function act(work) {
  if (busy) return;
  busy = true;
  ++generation;
  setText('notice', '');
  try {
    await work();
  } catch (error) {
    report(error);
    if (error.status === 409) {
      try { await refresh(); } catch (refreshError) { report(refreshError); }
    }
  } finally {
    busy = false;
    if (edits.has(selected) && !edits.get(selected).conflict) saveSoon();
  }
}

function select(id) {
  if (selected === id) return;
  selected = id;
  for (const panel of ['asked', 'sent', 'revision']) $(panel).open = false;
  rendered.delete('asked');
  $('change-form').hidden = true;
  $('changes').setAttribute('aria-expanded', 'false');
  $('instructions').value = '';
  renderItem(null);
}

function chooseItem(id) {
  act(async () => {
    if (selected === id) {
      $('title').focus();
      return;
    }
    const edit = edits.get(selected);
    if (edit && !edit.conflict) await saveDraft();
    select(id);
    await refresh();
    $('title').focus();
  });
}

async function saveDraft(retry = false) {
  const id = selected;
  const edit = edits.get(id);
  if (!edit) return;
  if (edit.conflict && !retry) throw new Error('Save your draft edits first.');
  const sent = edit.text;
  try {
    const {item} = await api('/items/' + id + '/edit', {rev: retry ? detail.item.rev : edit.rev, text: sent});
    detail.item = item;
    if (edit.text === sent) edits.delete(id);
    else edit.rev = item.rev;
    edit.conflict = false;
    renderSaved();
  } catch (error) {
    edit.conflict = true;
    renderSaved();
    throw error;
  }
}

function saveSoon() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => act(() => saveDraft()), 450);
}

function askPermission(tools, action) {
  const prompt = $('permission');
  const recipients = tools.map(entry => names[entry.tool] + ' (' + entry.company + ')');
  const material = action === 'review' ? 'draft' : action === 'changes' ? 'request and draft' : 'request';
  setText('permission-message', 'This sends your ' + material + ' to ' + recipients.join(' and ') + '.');
  prompt.returnValue = 'cancel';
  prompt.showModal();
  return new Promise(resolve => prompt.addEventListener('close', () => resolve(prompt.returnValue === 'send'), {once: true}));
}

async function runResult(result, action, options) {
  if (result.status === 'needs_ok') {
    if (await askPermission(result.tools, action)) {
      return runResult(await api('/items/' + result.item_id + '/' + action,
        {rev: result.rev, ...options, consent: result.consent}), action, options);
    }
    setText('notice', 'Saved for later.');
  } else if (result.status === 'blocked') {
    setText('notice', result.message);
  }
  await refresh();
  return result.status;
}

function itemAction(action, options = {}) {
  return act(async () => {
    if (!detail) return;
    const immediate = action === 'keep-private' || (action === 'not-needed' && detail.item.status === 'working');
    if (!immediate) await saveDraft();
    if (!immediate && edits.has(selected)) throw new Error('Wait for your draft edits to save.');
    const result = await api('/items/' + selected + '/' + action, {rev: detail.item.rev, ...options});
    if (immediate && result.item && edits.has(selected) && !edits.get(selected).conflict) {
      edits.get(selected).rev = result.item.rev;
      keepEdits();
    }
    const returnFocus = result.item?.hidden && $('item').contains(document.activeElement);
    if (result.item?.hidden) select(null);
    if (result.status) {
      const status = await runResult(result, action, options);
      if (action === 'changes' && status === 'running' && $('instructions').value === options.instructions) {
        $('instructions').value = '';
        $('cancel-changes').click();
      }
    } else {
      await refresh();
      if (decisionMessages[action]) setText('notice', decisionMessages[action]);
      if (returnFocus) focusQueue();
    }
  });
}

$('request').addEventListener('input', planSoon);
$('lead').addEventListener('change', updatePlan);
$('change-lead').onclick = () => { if (toggle('change-lead', 'lead-label')) $('lead').focus(); };
$('preview').onclick = () => { if (toggle('preview', 'request-preview')) updatePlan(); };
$('request-form').onsubmit = event => {
  event.preventDefault();
  act(async () => {
    const text = $('request').value;
    const choice = $('lead').value || null;
    await saveDraft();
    const result = await api('/items', {text, choice});
    choices.set(result.item_id, choice);
    if ($('request').value === text && ($('lead').value || null) === choice) {
      $('request').value = '';
      $('lead').value = '';
      if (!$('request-preview').hidden) toggle('preview', 'request-preview');
      updatePlan();
    }
    select(result.item_id);
    await runResult(result, 'start', {choice});
    if (document.activeElement === $('start')) $('title').focus();
  });
};

$('draft').addEventListener('input', () => {
  const id = detail.item.id;
  if (!edits.has(id)) edits.set(id, {rev: detail.item.rev, conflict: false});
  const edit = edits.get(id);
  edit.text = $('draft').value;
  renderSaved();
  if (!edit.conflict) saveSoon();
});
$('save').onclick = () => act(async () => { await saveDraft(true); await refresh(); });
$('workspace-private').onchange = () => {
  const checkbox = $('workspace-private');
  if (busy) {
    checkbox.checked = !checkbox.checked;
    return;
  }
  act(async () => {
    try {
      await api('/workspace', {private: checkbox.checked});
    } catch (error) {
      checkbox.checked = !checkbox.checked;
      throw error;
    }
    await refresh();
  });
};

for (const action of ['approve', 'not-needed', 'review', 'stop-showing', 'move',
  'use-new-version', 'keep-mine', 'try-again', 'finish']) {
  $(action).onclick = () => itemAction(action);
}
$('retry-request').onclick = () => {
  const savedChoice = detail.run?.lead_reason === 'because you chose it' ? detail.run.chosen_lead : null;
  itemAction('start', {choice: choices.get(selected) || savedChoice});
};
$('edit-request').onclick = () => {
  if ($('request').value.trim() && $('request').value !== detail.item.request) {
    setText('notice', 'Start or clear the request at the top first.');
  } else {
    $('request').value = detail.item.request;
    updatePlan();
  }
  $('request').focus();
};
$('retry-changes').onclick = () => {
  if (!$('instructions').value.trim()) $('instructions').value = detail.run.instructions;
  if ($('change-form').hidden) toggle('changes', 'change-form');
  $('instructions').focus();
};
$('keep-private').onclick = () => itemAction('keep-private', {private: !detail.item.keep_private});
$('changes').onclick = () => { if (toggle('changes', 'change-form')) $('instructions').focus(); };
$('cancel-changes').onclick = () => {
  $('change-form').hidden = true;
  $('changes').setAttribute('aria-expanded', 'false');
  ($('changes').disabled ? $('title') : $('changes')).focus();
};
$('change-form').onsubmit = event => {
  event.preventDefault();
  itemAction('changes', {instructions: $('instructions').value});
};
$('copy').onclick = async () => {
  try {
    await navigator.clipboard.writeText($('draft').value);
    setText('notice', 'Copied.');
  } catch {
    $('draft').focus();
    $('draft').select();
    setText('notice', 'Copy the selected text.');
  }
};

window.addEventListener('beforeunload', event => {
  if (edits.size || $('request').value.trim() || $('instructions').value.trim()) event.preventDefault();
});

if (edits.size) chooseItem([...edits.keys()].pop());
else poll();
updatePlan();
toolStatus();
setInterval(poll, 1500);
setInterval(toolStatus, 60_000);
