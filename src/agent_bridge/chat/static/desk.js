'use strict';

const $ = id => document.getElementById(id);
const names = {claude: 'Claude', codex: 'Codex', gemini: 'Gemini', folder: 'Drafts folder', you: 'You'};
const sections = {working: 'Working now', review: 'All reviews', later: 'Later',
  done: 'Done', passed: 'Passed', backlog: 'Backlog'};
const toolLabels = {ready: 'Ready', not_set_up: 'Not set up', updated: 'Updated',
  signed_out: 'Signed out', not_allowed: 'Sharing off', failed: 'Failed'};
const stepNames = {write: 'Write', review: 'Review', revise: 'Revise'};
const decisionMessages = {approve: 'Approved.', 'not-needed': 'Moved to Passed.',
  'stop-showing': 'This item is now hidden.', move: 'Item moved.',
  later: 'Moved to Later.', 'bring-back': 'Brought back.'};
const date = new Intl.DateTimeFormat(undefined, {dateStyle: 'medium'});
const timestamp = new Intl.DateTimeFormat(undefined, {dateStyle: 'medium', timeStyle: 'short'});
const deskRoutes = /^(home|new|sources|add|working|review|later|done|passed|item\/[1-9]\d{0,18}|workspace\/[a-z0-9_]+|team\/(claude|codex|gemini))$/;

function takeToken() {
  const fragment = new URLSearchParams(location.hash.slice(1));
  if (!fragment.has('token')) return;
  sessionStorage.setItem('room-token', fragment.get('token'));
  fragment.delete('token');
  const route = fragment.get('view') || [...fragment.keys()][0];
  history.replaceState(null, '', location.pathname + location.search + (deskRoutes.test(route) ? '#' + route : ''));
}

takeToken();

let view = '';
let selected = null;
let detail = null;
let desk = {items: [], workspaces: [], counts: {workspaces: {}}, links: [], settings: {}};
let loaded = false;
let sources = null;
let live = {on: false, tools: {}, rows: []};
let liveRequest = null;
let sourcesRequest = null;
let generation = 0;
let busy = false;
let refreshing = false;
let toolStates = {};
let previewTimer, saveTimer, previewSequence = 0;
let workspaceEditing = null;
let addFileRead = 0;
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

function link(text, route, className) {
  const anchor = node('a', text, className);
  anchor.href = '#' + route;
  return anchor;
}

function button(text, work) {
  const control = node('button', text);
  control.type = 'button';
  control.onclick = work;
  return control;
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
  const container = $(id);
  const active = container.contains(document.activeElement) && document.activeElement;
  const focusKey = active && (active.dataset.focus || active.getAttribute('href'));
  container.replaceChildren(...build(value));
  rendered.set(id, key);
  if (focusKey) {
    const controls = [...container.querySelectorAll('a, button, select, input')];
    const target = controls.find(control => (control.dataset.focus || control.getAttribute('href')) === focusKey)
      || controls[0] || container.closest('section')?.querySelector('h1[tabindex]');
    target?.focus({preventScroll: true});
  }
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

function workspace(id) {
  return desk.workspaces.find(entry => entry.id === id);
}

function option(label, value) {
  const entry = node('option', label);
  entry.value = value;
  return entry;
}

function workspaceOptions(select, first, omit) {
  const value = select.value;
  const options = first ? [option(first, '')] : [];
  for (const entry of desk.workspaces) {
    if (entry.id !== omit) options.push(option(entry.name, entry.id));
  }
  select.replaceChildren(...options);
  if (options.some(option => option.value === value)) select.value = value;
}

function requestOptions() {
  const choice = $('lead').value || null;
  const target = $('request-workspace').value;
  return target ? {choice, workspace: target} : {choice};
}

function joinNames(tools) {
  return new Intl.ListFormat(undefined, {style: 'long', type: 'conjunction'})
    .format(tools.map(tool => names[tool] || tool));
}

async function updatePlan() {
  const sequence = ++previewSequence;
  clearTimeout(previewTimer);
  const text = $('request').value;
  $('start').disabled = true;
  if (!loaded || !text.trim()) {
    setText('plan', '');
    setText('preview-prompt', '');
    return;
  }
  try {
    const plan = await api('/preview', {text, ...requestOptions()});
    if (sequence !== previewSequence) return;
    const target = workspace(plan.workspace);
    const route = 'Goes to ' + (target?.name || plan.workspace) + ' ' + plan.workspace_reason + '.';
    const available = tool => !toolStates[tool] || toolStates[tool].state === 'ready';
    const lead = [plan.lead, ...plan.reviewers].find(available);
    const reviewers = plan.reviewers.filter(tool => tool !== lead && available(tool));
    const review = reviewers.length ? ' ' + joinNames(reviewers)
      + (reviewers.length === 1 ? ' reviews.' : ' review.') : ' No reviewer is ready.';
    const isUnsorted = plan.workspace === 'unsorted';
    const work = isUnsorted ? ' Nothing in Unsorted is sent to a tool.'
      : plan.private ? ' This workspace is private. Nothing is sent to a tool.'
      : lead ? ' ' + names[lead] + ' writes.' + review : ' No tool is ready.';
    setText('plan', route + work);
    setText('preview-prompt', plan.private || isUnsorted ? 'Nothing will be sent.' : plan.prompt);
    $('start').disabled = plan.private || isUnsorted;
  } catch (error) {
    if (sequence === previewSequence) setText('plan', error.message);
  }
}

function planSoon() {
  ++previewSequence;
  clearTimeout(previewTimer);
  $('start').disabled = true;
  setText('preview-prompt', '');
  previewTimer = setTimeout(updatePlan, 200);
}

function toggle(control, panel) {
  const open = $(panel).hidden;
  $(panel).hidden = !open;
  $(control).setAttribute('aria-expanded', String(open));
  return open;
}

function itemLink(item) {
  const anchor = link(undefined, 'item/' + item.id, 'item-link');
  const meta = node('span', undefined, 'soft');
  const target = workspace(item.workspace);
  if (target) meta.append(node('span', target.name, 'tag ' + target.color));
  const source = item.kind !== 'incoming' ? 'Your request' : item.app === 'you' ? 'Added by you'
    : (item.app === 'folder' ? item.job.split(/[\\/]/).pop() : item.job) + ' (' + names[item.app] + ')';
  meta.append(node('span', source + ' · ' + date.format(item.created * 1000)));
  anchor.append(meta, node('strong', item.title));
  if (item.message) anchor.append(node('span', item.message, 'flag'));
  if (item.section === 'later') anchor.append(node('span', 'Returns ' + date.format(item.later_until * 1000), 'soft'));
  if (item.excerpt) anchor.append(node('span', item.excerpt, 'soft excerpt'));
  return anchor;
}

function activityRow(row) {
  const element = node('div', undefined, 'activity-row');
  const minutes = Math.max(0, Math.floor((Date.now() / 1000 - row.last_active) / 60));
  const length = minutes < 60 ? minutes + ' min' : Math.floor(minutes / 60) + ' hr';
  const ago = minutes ? length + ' ago' : 'just now';
  const state = row.state === 'quiet' ? 'Quiet for ' + length
    : (row.state === 'your_turn' ? 'Your turn' : 'Working') + ', ' + ago;
  const title = row.id ? link(row.title, 'item/' + row.id) : node('span', row.title);
  const time = node('time', state, 'activity-state ' + row.state);
  time.dateTime = new Date(row.last_active * 1000).toISOString();
  time.title = timestamp.format(row.last_active * 1000);
  element.append(node('span', row.tool ? names[row.tool] : 'Desk'), title, time);
  return element;
}

function renderWorking() {
  const items = desk.items.filter(item => item.section === 'working');
  const deskRows = items.map(item => ({id: item.id, title: item.title, state: 'working', last_active: item.created}));
  const sessions = desk.settings.show_sessions ? live.rows : [];
  const count = (desk.counts.working ?? 0) + sessions.length;
  setText('count-working', String(count));
  setText('all-working', 'See all ' + count);
  const rows = [...sessions, ...deskRows].sort((a, b) => b.last_active - a.last_active).slice(0, 5);
  const minute = Math.floor(Date.now() / 60000);
  replaceWhenChanged('home-working', [rows, minute], ([entries]) => entries.length
    ? entries.map(activityRow) : [node('p', 'Nothing working right now.', 'soft')]);
  $('sessions-off').hidden = !loaded || desk.settings.show_sessions;
  $('sessions-on').hidden = !desk.settings.show_sessions;
  $('desk-working-section').hidden = !items.length;
  replaceWhenChanged('desk-working', [deskRows, minute], ([entries]) => entries.map(activityRow));
  replaceWhenChanged('live-rows', [live.on, sessions, minute], ([on, entries]) => entries.length
    ? entries.map(activityRow) : [node('p', on ? 'No recent sessions.' : 'Checking sessions…', 'soft')]);
  replaceWhenChanged('session-warnings', live.tools, tools => Object.entries(tools)
    .filter(([, status]) => status.state === 'unreadable')
    .map(([tool]) => node('p', "Can't read " + names[tool] + "'s sessions right now. The rest of the desk still works.")));
  setText('session-note', (toolStates.gemini ? 'Gemini shows only work it does through Agent Bridge. ' : '')
    + "Cloud sessions don't show.");
}

function webURL(address) {
  try {
    const url = new URL(address);
    if (url.protocol === 'http:' || url.protocol === 'https:') return url.href;
  } catch {
    // Leave invalid addresses as plain text.
  }
  return null;
}

function renderLinks(id, manage) {
  replaceWhenChanged(id, desk.links, links => links.map(entry => {
    const row = node('li', undefined, manage ? 'row entry' : '');
    const url = webURL(entry.url);
    const title = node(url ? 'a' : 'span', entry.name);
    if (url) {
      title.href = url;
      title.target = '_blank';
      title.rel = 'noopener noreferrer';
    }
    row.append(title);
    if (manage) {
      const remove = button('Remove', () => updateDesk('/links/' + entry.id + '/remove', {}));
      remove.dataset.focus = 'remove-link-' + entry.id;
      remove.setAttribute('aria-label', 'Remove link ' + entry.name);
      row.append(remove);
    }
    return row;
  }));
}

function renderHome() {
  const reviews = desk.items.filter(item => item.section === 'review').slice(0, 5);
  setText('all-reviews', 'See all ' + (desk.counts.review ?? 0));
  replaceWhenChanged('home-reviews', [reviews, desk.workspaces], ([items]) => items.length
    ? items.map(itemLink) : [node('p', 'No items to review.', 'soft')]);
  $('first-use').hidden = !loaded || Boolean(desk.items.length) || desk.settings.show_sessions;
  $('home-links-section').hidden = !desk.links.length;
  renderLinks('home-links', false);
}

function reviewEntries(items) {
  // Keep the existing five-per-source list limit on the full reviews page.
  const sources = new Map();
  for (const item of items) {
    if (item.kind !== 'incoming') continue;
    const key = JSON.stringify([item.app, item.job]);
    if (!sources.has(key)) sources.set(key, []);
    sources.get(key).push(item);
  }
  const entries = [];
  for (const item of items) {
    const key = JSON.stringify([item.app, item.job]);
    const group = item.kind === 'incoming' && sources.get(key);
    const index = group ? group.indexOf(item) : -1;
    const open = expanded.has(key);
    if (index < 5 || open) entries.push(itemLink(item));
    if (index === 4 && group.length > 5) {
      const more = button(open ? 'Show fewer from ' + item.job : (group.length - 5) + ' more from ' + item.job, () => {
        if (open) expanded.delete(key);
        else expanded.add(key);
        renderList();
      });
      more.className = 'more';
      more.dataset.focus = key;
      more.setAttribute('aria-expanded', String(open));
      entries.push(more);
    }
  }
  return entries;
}

function renderList() {
  if ($('list-view').hidden) return;
  const id = view.startsWith('workspace/') ? view.slice(10) : null;
  const target = workspace(id);
  setText('list-heading', id ? target?.name || 'Workspace' : sections[view]);
  $('edit-workspace').hidden = !target || id === 'unsorted';
  const items = desk.items.filter(item => id ? item.workspace === id : item.section === view);
  replaceWhenChanged('queue', [view, items, desk.workspaces, [...expanded], loaded], () => {
    if (!loaded) return [];
    if (id && !target) return [node('p', 'This workspace is no longer on the desk.')];
    if (!items.length) return [node('p', 'No items here yet.', 'soft')];
    if (!id) return view === 'review' ? reviewEntries(items) : items.map(itemLink);
    return Object.keys(sections).flatMap(section => {
      const rows = items.filter(item => item.section === section);
      if (!rows.length) return [];
      const group = node('section');
      const heading = node('div', undefined, 'section-head');
      heading.append(node('h2', sections[section]));
      group.append(heading, ...rows.map(itemLink));
      return [group];
    });
  });
}

function renderTeam() {
  replaceWhenChanged('team-menu', toolStates, states => Object.entries(states).map(([tool, status]) => {
    const anchor = link(undefined, 'team/' + tool, 'menu-link');
    anchor.append(node('span', names[tool], 'dot ' + (status.state === 'ready' ? 'green' : 'orange')),
      node('span', toolLabels[status.state] || status.state, 'soft'));
    return anchor;
  }));
  replaceWhenChanged('source-tools', toolStates, states => Object.entries(states).map(([tool, status]) => {
    const row = node('div', undefined, 'entry');
    row.append(link(names[tool], 'team/' + tool), node('span', ' · ' + (toolLabels[status.state] || status.state), 'soft'));
    if (status.state !== 'ready' && status.next_step) row.append(node('p', status.next_step));
    return row;
  }));
  if (view.startsWith('team/')) {
    const tool = view.slice(5);
    const status = toolStates[tool];
    setText('team-heading', status ? names[tool] : 'Your team');
    replaceWhenChanged('team-detail', status || null, entry => {
      if (!entry) return [node('p', 'No connection status for this tool.')];
      const rows = [node('p', toolLabels[entry.state] || entry.state)];
      if (entry.detail) rows.push(node('p', entry.detail));
      if (entry.state !== 'ready' && entry.next_step) rows.push(node('p', entry.next_step));
      return rows;
    });
  }
}

function renderSources() {
  if (!sources) return;
  replaceWhenChanged('sources', [sources.sources, sources.folders.map(folder => folder.path), desk.workspaces],
    ([entries, paths]) => {
      const rows = entries.filter(entry => entry.app !== 'folder' || paths.includes(entry.job));
      if (!rows.length) return [node('p', 'No sources yet.', 'soft')];
      return rows.map(source => {
        const key = JSON.stringify([source.app, source.job]);
        const body = {app: source.app, job: source.job};
        const row = node('div', undefined, 'entry');
        row.append(node('h3', source.job), node('p', names[source.app] + ' · '
          + (source.last_seen ? 'Last item ' + timestamp.format(source.last_seen * 1000) : 'No items yet'), 'soft'));
        const actions = node('div', undefined, 'actions');
        const select = node('select');
        select.dataset.focus = 'workspace-' + key;
        select.setAttribute('aria-label', 'Workspace for ' + source.job);
        workspaceOptions(select);
        select.value = source.workspace;
        select.onchange = () => {
          const target = select.value;
          select.value = source.workspace;
          updateSources('/sources/move', {...body, workspace: target});
        };
        const toggleSource = button(source.enabled ? 'On' : 'Off', () =>
          updateSources('/sources/toggle', {...body, enabled: !source.enabled}));
        toggleSource.dataset.focus = 'toggle-' + key;
        toggleSource.setAttribute('role', 'switch');
        toggleSource.setAttribute('aria-checked', String(Boolean(source.enabled)));
        toggleSource.setAttribute('aria-label', 'Receive items from ' + source.job);
        actions.append(select, toggleSource);
        row.append(actions);
        return row;
      });
    });
  replaceWhenChanged('folders', sources.folders, folders => folders.map(folder => {
    const row = node('div', undefined, 'entry');
    row.append(node('h3', folder.path), node('p', folder.last_scan
      ? 'Last scan ' + timestamp.format(folder.last_scan * 1000) : 'Waiting for first scan.', 'soft'));
    if (folder.message) row.append(node('p', folder.message));
    for (const [reason, count] of Object.entries(folder.skipped)) {
      row.append(node('p', count + ' skipped · ' + reason, 'soft'));
    }
    const remove = button('Remove folder', () => updateSources('/folders/remove', {path: folder.path}));
    remove.dataset.focus = 'remove-folder-' + folder.path;
    remove.setAttribute('aria-label', 'Remove folder ' + folder.path);
    row.append(remove);
    return row;
  }));
}

function renderMenu() {
  for (const section of ['review', 'later', 'done', 'passed']) {
    setText('count-' + section, String(desk.counts[section] ?? 0));
  }
  replaceWhenChanged('workspace-menu', [desk.workspaces, desk.counts.workspaces], ([workspaces, counts]) =>
    workspaces.map(entry => {
      const anchor = link(undefined, 'workspace/' + entry.id, 'menu-link');
      const count = counts[entry.id] || {};
      anchor.append(node('span', entry.name, 'dot ' + entry.color),
        node('span', String((count.review ?? 0) + (count.working ?? 0) + (count.backlog ?? 0)), 'soft'));
      return anchor;
    }));
  const current = view.startsWith('item/') ? itemReturn() : view;
  for (const anchor of $('sidebar').querySelectorAll('a[href^="#"]')) {
    if (anchor.getAttribute('href') === '#' + current) anchor.setAttribute('aria-current', 'page');
    else anchor.removeAttribute('aria-current');
  }
}

function routeFromHash() {
  const route = location.hash.slice(1);
  return deskRoutes.test(route) ? route : 'home';
}

function itemReturn() {
  const back = history.state?.deskReturn;
  if (typeof back === 'string' && /^(home|new|working|review|later|done|passed|workspace\/[a-z0-9_]+)$/.test(back)) {
    return back === 'new' ? 'home' : back;
  }
  const item = detail?.item || desk.items.find(entry => entry.id === selected);
  return item?.section === 'backlog' ? 'workspace/' + item.workspace : item?.section || 'review';
}

function renderBack() {
  const back = itemReturn();
  const label = back === 'home' ? 'Home' : sections[back] || workspace(back.slice(10))?.name || 'workspace';
  $('back-to-list').href = '#' + back;
  setText('back-to-list', 'Back to ' + label);
}

function navigate(route, replace = false) {
  const back = route.startsWith('item/') ? (view.startsWith('item/') ? itemReturn() : view) : undefined;
  if (location.hash !== '#' + route) {
    history[replace ? 'replaceState' : 'pushState']({deskReturn: back}, '', '#' + route);
  }
  showRoute(true);
}

function menu(open) {
  $('sidebar').dataset.open = String(open);
  $('menu-button').setAttribute('aria-expanded', String(open));
}

function showRoute(focus = false) {
  takeToken();
  const next = routeFromHash();
  if (location.hash !== '#' + next) history.replaceState(null, '', '#' + next);
  if (next === view) {
    if (focus) {
      const open = $('sidebar').dataset.open === 'true';
      menu(false);
      if (view === 'new') $('request').focus();
      else if (open) document.querySelector('main section:not([hidden]) h1')?.focus();
    }
    return;
  }
  ++generation;
  view = next;
  const [page, id] = view.split('/');
  const panel = page === 'home' || page === 'new' ? 'home'
    : page === 'workspace' || ['review', 'later', 'done', 'passed'].includes(page) ? 'list' : page;
  select(page === 'item' ? Number(id) : null);
  for (const name of ['home', 'working', 'list', 'team', 'sources', 'add', 'item']) {
    $(name + '-view').hidden = name !== panel;
  }
  $('home-summary').hidden = view !== 'home';
  menu(false);
  renderList();
  renderTeam();
  renderMenu();
  if (page === 'item') renderBack();
  if (page === 'sources') pollSources();
  if (focus) {
    const heading = page === 'new' ? $('request') : page === 'item' ? $('item-loading')
      : $(panel === 'home' ? 'request-heading' : panel + '-heading');
    heading.focus();
  }
  if (loaded && selected !== null) refreshItem().catch(report);
  else if (!loaded) poll();
}

function showMissing(id) {
  const edit = edits.get(id);
  if (edit) {
    edit.conflict = true;
    keepEdits();
  }
  renderItem(null);
  setText('item-loading', edit ? 'This item was hidden. Your unsaved text is here to copy.' : 'This item is no longer on the desk.');
  $('hidden-draft').hidden = !edit;
  $('hidden-text').value = edit?.text || '';
}

async function refreshItem(force = true) {
  const id = selected;
  if (id === null) return;
  const current = generation;
  const row = desk.items.find(item => item.id === id);
  if (!row) {
    showMissing(id);
    return;
  }
  if (!force && detail?.item.rev === row.rev && row.status !== 'working') return;
  try {
    const next = await api('/items/' + id);
    if (generation === current) renderItem(next);
  } catch (error) {
    if (generation !== current) return;
    if (error.status === 404) showMissing(id);
    else throw error;
  }
}

async function refresh(force = true) {
  const current = generation;
  const data = await api('/items');
  if (generation !== current) return;
  const changed = !loaded || JSON.stringify(desk.workspaces) !== JSON.stringify(data.workspaces);
  const startLive = data.settings.show_sessions && !desk.settings.show_sessions;
  if (!data.settings.show_sessions && desk.settings.show_sessions) {
    liveRequest = null;
    live = {on: false, tools: {}, rows: []};
  }
  desk = data;
  loaded = true;
  if (changed) {
    workspaceOptions($('request-workspace'), 'Auto workspace');
    workspaceOptions($('add-target'));
    if (detail && $('move-dialog').open) workspaceOptions($('move-target'), 'Choose a workspace', detail.item.workspace);
    planSoon();
  }
  renderLinks('setup-links', true);
  renderHome();
  renderWorking();
  renderList();
  renderSources();
  renderMenu();
  if (selected !== null) renderBack();
  if (startLive) pollLive();
  await refreshItem(force);
}

async function poll() {
  if (document.hidden || busy || refreshing) return;
  refreshing = true;
  try {
    await refresh(false);
  } catch (error) {
    if (!busy) report(error);
  } finally {
    refreshing = false;
  }
}

async function pollLive() {
  if (document.hidden || liveRequest || !desk.settings.show_sessions) return;
  const request = api('/live');
  liveRequest = request;
  try {
    const result = await request;
    if (liveRequest !== request || document.hidden) return;
    live = result;
    desk.settings.show_sessions = result.on;
    renderHome();
    renderWorking();
  } catch (error) {
    if (liveRequest === request && !document.hidden) report(error);
  } finally {
    if (liveRequest === request) liveRequest = null;
  }
}

async function pollSources() {
  if (document.hidden || sourcesRequest || view !== 'sources' || busy) return;
  const request = api('/sources');
  sourcesRequest = request;
  try {
    const result = await request;
    if (sourcesRequest !== request) return;
    sources = result;
    renderSources();
  } catch (error) {
    if (sourcesRequest === request && view === 'sources') report(error);
  } finally {
    if (sourcesRequest === request) sourcesRequest = null;
  }
}

async function toolStatus() {
  if (document.hidden) return;
  try {
    const {tools} = await api('/status');
    if (JSON.stringify(tools) !== JSON.stringify(toolStates)) {
      const value = $('lead').value;
      toolStates = tools;
      $('lead').replaceChildren(option('Auto lead', ''), ...Object.keys(tools).map(tool => option(names[tool], tool)));
      if (tools[value]) $('lead').value = value;
      planSoon();
    }
    renderTeam();
    renderMenu();
    renderWorking();
  } catch (error) {
    report(error);
  }
}

async function act(work, errorBox = null) {
  if (busy) return;
  busy = true;
  ++generation;
  setText('notice', '');
  if (errorBox) errorBox.textContent = '';
  try {
    await work();
  } catch (error) {
    if (errorBox) errorBox.textContent = error.message;
    else report(error);
    if (error.status === 409) {
      try { await refresh(); } catch (refreshError) { report(refreshError); }
    }
  } finally {
    busy = false;
    if ([...edits.values()].some(edit => !edit.conflict)) saveSoon();
  }
}

function updateDesk(path, body, dialog = null, after = null) {
  act(async () => {
    const result = await api(path, body);
    dialog?.close();
    await refresh();
    if (after) after(result);
  }, dialog?.querySelector('.form-error'));
}

function updateSources(path, body, dialog = null) {
  act(async () => {
    sourcesRequest = null;
    await api(path, body);
    dialog?.close();
    sources = await api('/sources');
    renderSources();
  }, dialog?.querySelector('.form-error'));
}

function openDialog(id) {
  const dialog = $(id);
  dialog.querySelector('.form-error').textContent = '';
  dialog.showModal();
}

function editWorkspace(entry) {
  workspaceEditing = entry?.id || null;
  setText('workspace-heading', entry ? 'Edit workspace' : 'Add a workspace');
  $('workspace-name').value = entry?.name || '';
  $('workspace-color').value = entry?.color || 'blue';
  $('workspace-words').value = entry?.words.join('\n') || '';
  $('workspace-private').checked = Boolean(entry?.private);
  $('workspace-backlog').checked = Boolean(entry?.backlog);
  $('remove-workspace').hidden = !entry || entry.id === 'my_work';
  openDialog('workspace-dialog');
}

$('menu-button').onclick = () => menu($('sidebar').dataset.open !== 'true');
$('sidebar').addEventListener('keydown', event => {
  if (event.key === 'Escape' && $('sidebar').dataset.open === 'true') {
    menu(false);
    $('menu-button').focus();
  }
});
document.addEventListener('click', event => {
  const anchor = event.target.closest('a[href^="#"]');
  if (!anchor || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  navigate(anchor.getAttribute('href').slice(1));
});
window.addEventListener('hashchange', () => showRoute(true));

$('request').addEventListener('input', planSoon);
$('lead').addEventListener('change', updatePlan);
$('request-workspace').addEventListener('change', updatePlan);
$('preview').onclick = () => { if (toggle('preview', 'request-preview')) updatePlan(); };
$('request-form').onsubmit = event => {
  event.preventDefault();
  if ($('start').disabled) return;
  act(async () => {
    const origin = view;
    const text = $('request').value;
    const options = requestOptions();
    const result = await api('/items', {text, ...options});
    choices.set(result.item_id, options.choice);
    if ($('request').value === text && JSON.stringify(requestOptions()) === JSON.stringify(options)) {
      $('request').value = '';
      $('lead').value = '';
      $('request-workspace').value = '';
      if (!$('request-preview').hidden) toggle('preview', 'request-preview');
      updatePlan();
    }
    await runResult(result, 'start', {choice: options.choice});
    if (view === origin) navigate('item/' + result.item_id);
  });
};

for (const control of document.querySelectorAll('[data-sessions]')) {
  control.onclick = () => act(async () => {
    const show = control.dataset.sessions === 'on';
    liveRequest = null;
    live = {on: false, tools: {}, rows: []};
    desk.settings = await api('/settings', {show_sessions: show});
    if (show && view === 'home') navigate('working');
    renderHome();
    renderWorking();
    if (view === 'working') $('working-view').querySelector('[data-sessions="' + (show ? 'off' : 'on') + '"]').focus();
    if (show) await pollLive();
  });
}

for (const control of document.querySelectorAll('[data-close]')) {
  control.onclick = () => control.closest('dialog').close();
}
$('add-workspace').onclick = () => editWorkspace(null);
$('edit-workspace').onclick = () => editWorkspace(workspace(view.slice(10)));
$('workspace-form').onsubmit = event => {
  event.preventDefault();
  const body = {name: $('workspace-name').value, color: $('workspace-color').value,
    words: $('workspace-words').value.split('\n').map(word => word.trim()).filter(Boolean),
    private: $('workspace-private').checked, backlog: $('workspace-backlog').checked};
  const path = workspaceEditing ? '/workspaces/' + workspaceEditing : '/workspaces';
  updateDesk(path, body, $('workspace-dialog'), ({workspace: entry}) => navigate('workspace/' + entry.id));
};
$('remove-workspace').onclick = () => {
  const entry = workspace(workspaceEditing);
  if (busy || !entry || !window.confirm('Remove ' + entry.name + '? Its items and sources will go to Unsorted.')) return;
  updateDesk('/workspaces/' + entry.id + '/remove', {}, $('workspace-dialog'), () => navigate('workspace/unsorted', true));
};

$('make-folder').onclick = () => updateSources('/folders', {make: true});
$('use-folder').onclick = () => openDialog('folder-dialog');
$('folder-form').onsubmit = event => {
  event.preventDefault();
  updateSources('/folders', {path: $('folder-path').value}, $('folder-dialog'));
};
$('add-link').onclick = () => openDialog('link-dialog');
$('link-form').onsubmit = event => {
  event.preventDefault();
  updateDesk('/links', {name: $('link-name').value, url: $('link-url').value}, $('link-dialog'), () => $('link-form').reset());
};

$('folder-dialog').addEventListener('close', () => $('folder-form').reset());
$('add-file').onchange = async () => {
  const generation = ++addFileRead;
  const file = $('add-file').files[0];
  if (!file) {
    $('add-submit').disabled = false;
    return;
  }
  $('add-submit').disabled = true;
  setText('notice', '');
  const previousText = $('add-text').value;
  try {
    if (!/\.(md|txt)$/i.test(file.name)) throw new Error('Choose a .md or .txt file.');
    if (file.size > 160003) throw new Error('Use a draft of at most 40,000 characters.');
    let text;
    try {
      text = new TextDecoder('utf-8', {fatal: true}).decode(await file.arrayBuffer());
    } catch {
      throw new Error('This file could not be read as UTF-8 text.');
    }
    if (generation !== addFileRead) return;
    if ([...text].length > 40000) throw new Error('Use a draft of at most 40,000 characters.');
    if ($('add-text').value !== previousText) throw new Error('Your text changed while the file was loading. Choose the file again to use it.');
    $('add-text').value = text;
    if (!$('add-title').value) $('add-title').value = Array.from(file.name.replace(/\.[^.]+$/, '')).slice(0, 200).join('');
  } catch (error) {
    if (generation === addFileRead) report(error);
  } finally {
    if (generation === addFileRead) {
      $('add-file').value = '';
      $('add-submit').disabled = false;
    }
  }
};
$('add-form').onsubmit = event => {
  event.preventDefault();
  if ($('add-submit').disabled) return;
  const body = {title: $('add-title').value, text: $('add-text').value, workspace: $('add-target').value};
  updateDesk('/add', body, null, ({item}) => {
    if ($('add-title').value === body.title && $('add-text').value === body.text) {
      $('add-title').value = '';
      $('add-text').value = '';
    }
    if (view === 'add') navigate('item/' + item.id);
  });
};

bindItemControls();

window.addEventListener('beforeunload', event => {
  if (edits.size || $('request').value.trim() || $('instructions').value.trim() ||
      $('add-title').value.trim() || $('add-text').value.trim()) event.preventDefault();
});

document.addEventListener('visibilitychange', () => {
  if (document.hidden) return;
  poll();
  pollLive();
  pollSources();
  toolStatus();
});

if (!location.hash) {
  const initial = edits.size ? 'item/' + [...edits.keys()].pop() : 'home';
  history.replaceState(null, '', '#' + initial);
}
showRoute();
toolStatus();
if (edits.size) saveSoon();
setInterval(poll, 1500);
setInterval(pollLive, 5000);
setInterval(pollSources, 5000);
setInterval(toolStatus, 60_000);
