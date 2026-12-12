// One form for the direct owner session and a source-qualified connected team.
export function mountMissionForm(document, request) {
  const byId = id => document.getElementById(id);
  const button = byId('team-settings'), dialog = byId('mission-dialog');
  const field = byId('mission-field'), review = byId('mission-review'), state = byId('mission-state');
  const preview = byId('mission-preview'), apply = byId('mission-apply'), status = byId('mission-status');
  let room, epoch = 0, authority, receiptScope, accepted, hasReceipts = false, busy = false;

  function controls() {
    field.disabled = busy || !authority;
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
    authority = receiptScope = null;
    hasReceipts = false;
    busy = false;
    field.value = state.textContent = '';
    clearReview();
  }
  function storagePrefix() { return JSON.stringify(['mission-operation', room, receiptScope]) + ':'; }
  function retainedRequests() {
    const requests = [];
    const prefix = storagePrefix();
    try {
      for (let index = 0; index < localStorage.length; index++) {
        const key = localStorage.key(index);
        if (!key?.startsWith(prefix)) continue;
        const requestId = key.slice(prefix.length);
        const recorded = Number(localStorage.getItem(key));
        if (requestId && Number.isFinite(recorded)) {
          requests.push({requestId, recorded});
        }
      }
    } catch {}
    return requests.sort((a, b) => b.recorded - a.recorded);
  }
  async function run(call, receive) {
    if (busy) return;
    const version = epoch;
    const selected = room;
    busy = true;
    controls();
    try {
      const result = await call((action, fields) => request(selected, {action, ...fields}));
      if (version !== epoch) return;
      if (!result || result.room !== room || !result.authority || !result.receipt_scope
          || authority && authority !== result.authority || receiptScope && receiptScope !== result.receipt_scope) {
        authority = null;
        throw new Error('Team access changed. Reopen Team settings.');
      }
      receive(result);
    } catch (error) {
      if (version === epoch) {
        clearReview();
        state.textContent = error.message || 'The host could not complete this request.';
      }
    } finally {
      if (version === epoch) { busy = false; controls(); }
    }
  }
  function send(action, fields, receive) {
    return run(request => request(action, fields), receive);
  }
  function checkRequestId(result, expected) {
    if (result?.request_id !== expected) throw new Error('The host returned a different operation.');
    return result;
  }
  function showStatus(result) {
    state.textContent = 'Operation ' + result.request_id + ' · ' + result.phase
      + (result.config_committed ? ' · Configuration published' : '')
      + (result.failed_stage ? ' · Failed during ' + result.failed_stage : '')
      + (result.health_errors ? ' · Host health checks need attention' : '');
  }
  function check() {
    const opened = epoch;
    const requests = retainedRequests();
    return run(async request => {
      for (const {requestId} of requests) {
        try {
          return checkRequestId(await request('status', {request_id: requestId}), requestId);
        } catch (error) {
          if (opened !== epoch || error.code !== 'mission_operation_unknown') throw error;
        }
      }
      throw new Error('The host has no receipt for the submission yet.');
    }, showStatus);
  }
  button.onclick = async () => {
    reset();
    const opened = epoch;
    dialog.showModal();
    state.textContent = 'Loading the mission from the host…';
    await send('read', {}, result => {
      authority = result.authority;
      receiptScope = result.receipt_scope;
      field.value = result.mission;
      state.textContent = '';
      hasReceipts = retainedRequests().length > 0;
    });
    if (opened === epoch && hasReceipts) await check();
  };
  field.oninput = clearReview;
  preview.onclick = () => send('preview', {mission: field.value}, result => {
    accepted = result;
    review.textContent = ['Current mission: ' + (result.old || '(empty)'), 'Proposed mission: ' + result.new,
      'Instructions change on restart: ' + (result.instruction_restart.join(', ') || 'none'),
      'Host update may restart: ' + (result.restart_bots.join(', ') || 'none')
        + (result.other_teams_affected ? ', plus bots on other teams' : '')].join('\n');
    state.textContent = result.changed ? 'Review the change before recomposing.' : 'The mission is unchanged.';
  });
  apply.onclick = () => {
    if (!accepted?.changed || busy) return;
    const {request_id, new: mission, review: digest} = accepted;
    try { localStorage.setItem(storagePrefix() + request_id, String(Date.now())); }
    catch { state.textContent = 'Allow local storage to reopen this operation after closing the page.'; return; }
    hasReceipts = true;
    clearReview();
    state.textContent = 'Requesting recompose…';
    return send('recompose', {request_id, mission, review: digest},
      result => showStatus(checkRequestId(result, request_id)));
  };
  status.onclick = check;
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
