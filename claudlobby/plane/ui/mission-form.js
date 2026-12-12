// One form for the direct owner session and a source-qualified connected team.
export function mountMissionForm(document, request) {
  const byId = id => document.getElementById(id);
  const button = byId('team-settings'), dialog = byId('mission-dialog');
  const field = byId('mission-field'), review = byId('mission-review'), state = byId('mission-state');
  const preview = byId('mission-preview'), apply = byId('mission-apply'), status = byId('mission-status');
  const picker = byId('mission-picker'), menu = byId('mission-target');
  const legacy = 'bot:engineer';
  let target, choices;
  let room, epoch = 0, authority, receiptScope, accepted, hasReceipts = false, busy = false;

  function controls() {
    menu.disabled = busy || !authority;
    field.disabled = busy || !authority || !target;
    preview.disabled = field.disabled || !field.value.trim();
    apply.hidden = !accepted?.changed;
    apply.disabled = busy;
    status.hidden = !hasReceipts;
    status.disabled = busy;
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
    hasReceipts = false;
    busy = false;
    field.value = state.textContent = '';
    clearReview();
  }
  function storagePrefix() { return JSON.stringify(['mission-operation', room, receiptScope]) + ':'; }
  function retainedRequests(selected = target) {
    const requests = [];
    const prefix = storagePrefix();
    try {
      for (let index = 0; index < localStorage.length; index++) {
        const key = localStorage.key(index);
        if (!key?.startsWith(prefix)) continue;
        const requestId = key.slice(prefix.length);
        let entry;
        try { entry = JSON.parse(localStorage.getItem(key)); } catch { continue; }
        // Receipts saved before the picker carried only the submission time.
        const {recorded, target: subject} = typeof entry === 'number' ? {recorded: entry, target: legacy} : entry ?? {};
        if (requestId && Number.isFinite(recorded) && choices.includes(subject) && (!selected || selected === subject)) {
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
        if (selected && !picker.hidden) payload.target = selected;
        const result = await request(selectedRoom, payload);
        if (version !== epoch) throw new Error('Team changed.');
        if (!result || result.room !== room || !result.authority || !result.receipt_scope
            || authority && authority !== result.authority || receiptScope && receiptScope !== result.receipt_scope) {
          authority = null;
          throw new Error('Team access changed. Reopen Team settings.');
        }
        if (selected && (result.target ?? legacy) !== selected)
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
  function read(send, selected) {
    target = null;
    menu.value = '';
    hasReceipts = false;
    field.value = '';
    clearReview();
    state.textContent = 'Loading the mission from the host…';
    return send('read', {}, selected, result => {
      const current = result.target ?? legacy;
      const targets = result.targets ?? [legacy];
      if (!Array.isArray(targets) || !targets.includes(current))
        throw new Error('The selected mission changed. Reopen Team settings.');
      authority = result.authority;
      receiptScope = result.receipt_scope;
      choices = targets;
      const shared = !selected && targets.includes('team') && typeof result.team_mission === 'string';
      target = shared ? 'team' : current;
      picker.hidden = !result.targets;
      byId('mission-label').textContent = picker.hidden ? 'Engineer mission' : 'Mission';
      menu.replaceChildren(...choices.map(value => {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = value === 'team' ? 'Whole team' : value.slice(4);
        return option;
      }));
      menu.value = target;
      field.value = shared ? result.team_mission : result.mission;
      state.textContent = '';
      hasReceipts = retainedRequests().length > 0;
    });
  }
  async function check(send, selected = target) {
    const opened = epoch;
    // A locally recorded submission may have been refused before the host kept a receipt.
    for (const {requestId, target: subject} of retainedRequests(selected)) {
      let result;
      try {
        result = await send('status', {request_id: requestId});
      } catch (error) {
        if (opened !== epoch || error.code !== 'mission_operation_unknown') throw error;
        continue;
      }
      if (opened !== epoch) return;
      if ((result.target ?? legacy) !== subject) throw new Error('The host returned a different mission.');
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
  button.onclick = () => {
    reset();
    dialog.showModal();
    return run(async send => {
      await read(send);
      if (retainedRequests(null).length) await check(send, null);
    });
  };
  menu.onchange = () => run(async send => {
    await read(send, menu.value);
    if (hasReceipts) await check(send);
  });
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
    hasReceipts = true;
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
