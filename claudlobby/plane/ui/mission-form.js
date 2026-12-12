// One form for the direct owner session and a source-qualified connected team.
export function mountMissionForm(document, request) {
  const byId = id => document.getElementById(id);
  const button = byId('team-settings'), dialog = byId('mission-dialog');
  const field = byId('mission-field'), review = byId('mission-review'), state = byId('mission-state');
  const preview = byId('mission-preview'), apply = byId('mission-apply'), status = byId('mission-status');
  const picker = byId('mission-picker'), menu = byId('mission-target');
  const label = byId('mission-label');
  const legacy = 'bot:engineer'; // Same omitted selector as git_update.mission_target.
  const subjectOf = result => result.target ?? legacy;
  let target, choices;
  let room, epoch = 0, authority, receiptScope, accepted, receipts = [], busy = false;

  function controls() {
    menu.disabled = busy || !authority;
    field.disabled = busy || !authority || !target;
    preview.disabled = field.disabled || !field.value.trim();
    apply.hidden = !accepted?.changed;
    apply.disabled = busy;
    status.hidden = receipts.length === 0;
    status.disabled = busy || !authority;
  }
  function clearReview() {
    accepted = null;
    review.textContent = '';
    controls();
  }
  function reset() {
    ++epoch;
    authority = receiptScope = target = null;
    choices = [];
    picker.hidden = true;
    menu.replaceChildren();
    receipts = [];
    busy = false;
    field.value = state.textContent = '';
    clearReview();
  }
  function storagePrefix() { return JSON.stringify(['mission-operation', room, receiptScope]) + ':'; }
  function retainedRequests(selected) {
    const requests = [];
    const prefix = storagePrefix(), available = new Set(choices);
    try {
      for (let index = 0; index < localStorage.length; index++) {
        const key = localStorage.key(index);
        if (!key?.startsWith(prefix)) continue;
        const requestId = key.slice(prefix.length);
        let entry;
        try { entry = JSON.parse(localStorage.getItem(key)); } catch { continue; }
        // Receipts saved before the picker carried only the submission time.
        const {recorded, target: subject} = typeof entry === 'number' ? {recorded: entry, target: legacy} : entry ?? {};
        if (requestId && Number.isFinite(recorded) && available.has(subject) && (!selected || selected === subject)) {
          requests.push({requestId, recorded, target: subject});
        }
      }
    } catch {}
    return requests.sort((a, b) => b.recorded - a.recorded);
  }
  async function run(call) {
    if (busy) return;
    const version = epoch, selectedRoom = room;
    busy = true;
    controls();
    try {
      await call(async (action, fields, selected, receive) => {
        if (version !== epoch) throw new Error('Team changed.');
        const payload = {action, ...fields};
        if (selected && (!picker.hidden || selected !== legacy)) payload.target = selected;
        const result = await request(selectedRoom, payload);
        if (version !== epoch) throw new Error('Team changed.');
        if (!result || result.room !== room || !result.authority || !result.receipt_scope
            || authority && authority !== result.authority || receiptScope && receiptScope !== result.receipt_scope) {
          authority = null;
          throw new Error('Team access changed. Reopen Team settings.');
        }
        if (selected && subjectOf(result) !== selected)
          throw new Error('The selected mission changed. Reopen Team settings.');
        if (fields.request_id && result.request_id !== fields.request_id)
          throw new Error('The host returned a different operation.');
        return receive ? receive(result) : result;
      });
    } catch (error) {
      if (version === epoch) {
        clearReview();
        state.textContent = error.message || 'The host could not complete this request.';
      }
    } finally {
      if (version === epoch) { busy = false; controls(); }
    }
  }
  function showStatus(result) {
    state.textContent = 'Operation ' + result.request_id + ' · ' + result.phase
      + (result.config_committed ? ' · Configuration published' : '')
      + (result.failed_stage ? ' · Failed during ' + result.failed_stage : '')
      + (result.health_errors ? ' · Host health checks need attention' : '');
  }
  function renderPicker(targets) {
    if (targets.length === choices.length && targets.every((value, i) => choices[i] === value)) return;
    choices = targets;
    menu.replaceChildren(...choices.map(value => {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = value === 'team' ? 'Whole team' : value.slice(4);
      return option;
    }));
  }
  function read(send, selected) {
    return send('read', {}, selected, result => {
      const current = subjectOf(result);
      const targets = result.targets ?? [legacy];
      if (!Array.isArray(targets) || !targets.includes(current))
        throw new Error('The selected mission changed. Reopen Team settings.');
      clearReview();
      authority = result.authority;
      receiptScope = result.receipt_scope;
      target = current;
      picker.hidden = !result.targets;
      label.textContent = picker.hidden ? 'Engineer mission' : 'Mission';
      renderPicker(targets);
      menu.value = target;
      field.value = result.mission;
      state.textContent = '';
    });
  }
  async function check(send) {
    const opened = epoch;
    // A locally recorded submission may have been refused before the host kept a receipt.
    for (const {requestId, target: subject} of receipts) {
      let result;
      try {
        result = await send('status', {request_id: requestId});
      } catch (error) {
        if (opened !== epoch || error.code !== 'mission_operation_unknown') throw error;
        continue;
      }
      if (opened !== epoch) return;
      if (subjectOf(result) !== subject) throw new Error('The host returned a different mission.');
      if (target !== subject) {
        try { await read(send, subject); }
        catch (error) {
          if (opened !== epoch || !authority) throw error;
          showStatus(result);
          state.textContent += ' · ' + error.message;
          return;
        }
      }
      if (opened === epoch) showStatus(result);
      return;
    }
    throw new Error('The host has no receipt for the submission yet.');
  }
  function load(selected) {
    const opened = epoch;
    return run(async send => {
      target = null;
      menu.value = field.value = '';
      receipts = [];
      clearReview();
      state.textContent = 'Loading the mission from the host…';
      try {
        await read(send, selected ?? 'team');
      } catch (error) {
        // The original grant supports only an unqualified engineer read.
        if (opened !== epoch || selected || error.code !== 'mission_read_denied') throw error;
        await read(send, legacy);
      }
      if (opened !== epoch) return;
      // On reopen, try all authorized missions. A manual selection stays on that mission.
      receipts = retainedRequests(selected);
      if (receipts.length) await check(send);
    });
  }
  button.onclick = () => {
    reset();
    dialog.showModal();
    return load();
  };
  menu.onchange = () => load(menu.value);
  field.oninput = clearReview;
  preview.onclick = () => run(send => send('preview', {mission: field.value}, target, result => {
    accepted = result;
    review.textContent = ['Current mission: ' + (result.old || '(empty)'), 'Proposed mission: ' + result.new,
      'Instructions change on restart: ' + (result.instruction_restart.join(', ') || 'none'),
      'Host update may restart: ' + (result.restart_bots.join(', ') || 'none')
        + (result.other_teams_affected ? ', plus bots on other teams' : '')].join('\n');
    state.textContent = result.changed ? 'Review the change before recomposing.' : 'The mission is unchanged.';
  }));
  apply.onclick = () => {
    if (!accepted?.changed || busy) return;
    const {request_id, new: mission, review: digest} = accepted;
    const recorded = Date.now();
    try { localStorage.setItem(storagePrefix() + request_id,
      target === legacy ? String(recorded) : JSON.stringify({target, recorded})); }
    catch { state.textContent = 'Allow local storage to reopen this operation after closing the page.'; return; }
    receipts = [{requestId: request_id, target}];
    clearReview();
    state.textContent = 'Requesting recompose…';
    return run(send => send('recompose', {request_id, mission, review: digest}, target, showStatus));
  };
  status.onclick = () => run(check);
  byId('mission-close').onclick = () => dialog.close();
  dialog.addEventListener('close', () => {
    // A queued close event may arrive after the dialog reopens.
    if (!dialog.open) reset();
  });
  return { select(selected) {
    if (dialog.open) dialog.close();
    reset();
    room = selected;
    button.hidden = typeof request !== 'function' || !room || room === 'all';
  }};
}
