'use strict';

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
  const url = link && webURL(link);
  anchor.hidden = !url;
  if (url) {
    setText('source-link', link);
    anchor.href = url;
  } else anchor.removeAttribute('href');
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
  const wasLoading = document.activeElement === $('item-loading');
  $('item-loading').hidden = Boolean(next);
  if (!next) return;
  const {item, run, author, reviewers, revision, notes, pending_diff: pending, sent, not_sent: notSent} = next;
  const working = item.status === 'working';
  const handled = item.status === 'handled';
  const incoming = item.kind === 'incoming';
  const focused = document.activeElement;
  setText('title', item.title);
  setText('item-location', item.workspace_name + ' · ' + (item.section === 'review' ? 'Up for review' : sections[item.section])
    + (item.section === 'later' ? ' · Returns ' + date.format(item.later_until * 1000) : ''));
  renderBack();
  renderLink(item.link);

  const by = names[author] ? names[author] + (incoming ? ' revised it.' : ' wrote this.')
    : author === 'person' && item.working_text ? 'You edited this.' : '';
  const own = [!incoming ? '' : item.app === 'you' ? 'You added this.' : 'Draft from ' + item.job + '.', by].filter(Boolean).join(' ');
  const used = notes.filter(note => note.used === 1).length;
  const noteCount = notes.length + (notes.length === 1 ? ' note' : ' notes');
  const noteSummary = notes.some(note => note.used === null) ? noteCount + '.' : noteCount + ', ' + used + ' used.';
  const review = reviewers.length && notes.length ? joinNames(reviewers)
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
  $('move').hidden = desk.workspaces.length < 2;
  $('later').hidden = handled || working || item.section === 'later';
  $('bring-back').hidden = item.section !== 'later';
  $('bring-back').disabled = working;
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
  if (wasLoading || (focused && $('item').contains(focused) && (focused.disabled || focused.closest('[hidden]')))) {
    $('title').focus();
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
  $('hidden-draft').hidden = true;
  $('hidden-text').value = '';
  setText('item-loading', 'Opening item…');
  renderItem(null);
}

async function saveDraft(id = selected, retry = false) {
  const edit = edits.get(id);
  if (!edit) return;
  if (edit.conflict && !retry) throw new Error('Save your draft edits first.');
  const sent = edit.text;
  try {
    const {item} = await api('/items/' + id + '/edit', {rev: retry ? detail.item.rev : edit.rev, text: sent});
    if (detail?.item.id === id) detail.item = item;
    if (edit.text === sent) edits.delete(id);
    else edit.rev = item.rev;
    edit.conflict = false;
    return item;
  } catch (error) {
    edit.conflict = true;
    throw error;
  } finally {
    renderSaved();
  }
}

function saveSoon() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => {
    const pending = [...edits].filter(([, edit]) => !edit.conflict);
    if (!pending.length) return;
    act(async () => {
      for (const [id] of pending) {
        try { await saveDraft(id); } catch (error) { report(error); }
      }
      await refresh();
    });
  }, 450);
}

function askPermission(tools, action) {
  const prompt = $('permission');
  const recipients = joinNames(tools.map(entry => names[entry.tool] + ' (' + entry.company + ')'));
  const material = action === 'review' ? 'draft' : action === 'changes' ? 'request and draft' : 'request';
  setText('permission-message', 'This sends your ' + material + ' to ' + recipients + '.');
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
    setText('notice', 'Saved on your desk.');
  } else if (result.status === 'blocked') {
    setText('notice', result.message);
  }
  await refresh();
  return result.status;
}

function itemAction(action, options = {}, dialog = null) {
  const item = detail?.item;
  if (!item) return;
  act(async () => {
    const id = item.id;
    const immediate = action === 'keep-private' || (action === 'not-needed' && item.status === 'working');
    const saved = immediate ? null : await saveDraft(id);
    if (!immediate && edits.has(id)) throw new Error('Wait for your draft edits to save.');
    const rev = saved?.rev ?? item.rev;
    const result = await api('/items/' + id + '/' + action, {rev, ...options});
    dialog?.close();
    if (immediate && result.item && edits.has(id) && !edits.get(id).conflict) {
      edits.get(id).rev = result.item.rev;
      keepEdits();
    }
    if (result.item?.hidden && selected === id) navigate(itemReturn(), true);
    if (result.status) {
      const status = await runResult(result, action, options);
      if (selected === id && action === 'changes' && status === 'running' && $('instructions').value === options.instructions) {
        $('instructions').value = '';
        if (!$('change-form').hidden) $('cancel-changes').click();
      }
    } else {
      await refresh();
      if (decisionMessages[action]) setText('notice', decisionMessages[action]);
    }
  }, dialog?.querySelector('.form-error'));
}

function laterDate(offset) {
  const day = new Date();
  day.setDate(day.getDate() + offset);
  return day;
}

function dateInput(day) {
  return [day.getFullYear(), String(day.getMonth() + 1).padStart(2, '0'),
    String(day.getDate()).padStart(2, '0')].join('-');
}

function bindItemControls() {
  $('draft').addEventListener('input', () => {
    const id = detail.item.id;
    if (!edits.has(id)) edits.set(id, {rev: detail.item.rev, conflict: false});
    const edit = edits.get(id);
    edit.text = $('draft').value;
    renderSaved();
    if (!edit.conflict) saveSoon();
  });
  $('save').onclick = () => act(async () => { await saveDraft(selected, true); await refresh(); });

  $('move').onclick = () => {
    const item = detail.item;
    workspaceOptions($('move-target'), 'Choose a workspace', item.workspace);
    $('move-target').value = '';
    setText('move-note', item.kind === 'incoming' && item.app !== 'you'
      ? 'New drafts from this source will also go there.' : '');
    openDialog('move-dialog');
  };
  $('move-form').onsubmit = event => {
    event.preventDefault();
    itemAction('move', {workspace: $('move-target').value}, $('move-dialog'));
  };
  $('later').onclick = () => {
    $('later-form').reset();
    $('later-date').min = dateInput(laterDate(1));
    const today = new Date();
    const year = new Date(today.getFullYear() + 1, today.getMonth(), today.getDate());
    if (year.getMonth() !== today.getMonth()) year.setDate(0);
    $('later-date').max = dateInput(year);
    $('later-choice').onchange();
    openDialog('later-dialog');
  };
  $('later-choice').onchange = () => {
    const custom = $('later-choice').value === 'date';
    $('later-date-label').hidden = !custom;
    $('later-date').disabled = !custom;
    $('later-date').required = custom;
  };
  $('later-form').onsubmit = event => {
    event.preventDefault();
    const choice = $('later-choice').value;
    const days = choice === 'tomorrow' ? 1 : ((8 - new Date().getDay()) % 7 || 7);
    const until = choice === 'date' ? $('later-date').value : dateInput(laterDate(days));
    itemAction('later', {until}, $('later-dialog'));
  };

  for (const action of ['approve', 'not-needed', 'review', 'stop-showing', 'bring-back',
    'use-new-version', 'keep-mine', 'try-again', 'finish']) {
    $(action).onclick = () => itemAction(action);
  }
  $('retry-request').onclick = () => {
    const savedChoice = detail.run?.lead_reason === 'because you chose it' ? detail.run.chosen_lead : null;
    const picked = choices.get(selected) || savedChoice;
    const turnedOff = Object.keys(toolStates).length && !toolStates[picked];
    itemAction('start', {choice: turnedOff ? null : picked});
  };
  $('edit-request').onclick = () => {
    if ($('request').value.trim() && $('request').value !== detail.item.request) {
      setText('notice', 'Start or clear your current request first.');
    } else {
      $('request').value = detail.item.request;
      $('request-workspace').value = detail.item.workspace;
      updatePlan();
    }
    navigate('new');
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
}
