import {test} from 'node:test';
import assert from 'node:assert/strict';
import {mountMissionForm} from '../claudlobby/plane/ui/mission-form.js';

function fixture(request) {
  const elements = new Map(), saved = new Map(), closeEvents = [];
  const document = {createElement: () => ({}), getElementById(id) {
    if (!elements.has(id)) elements.set(id, {value:'', hidden:false, open:false,
      replaceChildren(...children) { this.children = children; },
      showModal() { this.open = true; },
      close() { this.open = false; closeEvents.push(() => this.onclose()); },
      addEventListener(name, fn) { this['on' + name] = fn; }});
    return elements.get(id);
  }};
  Object.defineProperty(globalThis, 'localStorage', {configurable:true, value:{
    get length() { return saved.size; },
    key: index => [...saved.keys()][index],
    getItem: k => saved.get(k), setItem: (k,v) => saved.set(k,v),
  }});
  return {el: id => document.getElementById(id), form: mountMissionForm(document, request),
    deliverClose() {
      const deliver = closeEvents.shift();
      assert.ok(deliver);
      deliver();
    }};
}

test('leaving a preview makes no edit and reopening reads the original operation', async () => {
  const calls = [];
  let current = 'Check the sample';
  async function request(room, payload) {
    calls.push(payload);
    if (payload.target === 'team') throw Object.assign(new Error(), {code:'mission_read_denied'});
    const base = {room, authority:'test-grant', receipt_scope:'test-fleet-and-owner'};
    if (payload.action === 'read') return {...base, mission:current};
    if (payload.action === 'preview') return {...base, old:current, new:payload.mission,
      changed:true, request_id:'sample-operation', review:'sample-review',
      restart_bots:['sample/engineer'], instruction_restart:['sample/engineer']};
    if (payload.action === 'recompose') current = payload.mission;
    return {...base, request_id:payload.request_id, phase:'done', config_committed:true};
  }
  const {el, form, deliverClose} = fixture(request);
  const open = () => el('team-settings').onclick();
  const draft = async () => {
    el('mission-field').value = 'Review sample reports';
    el('mission-field').oninput();
    await el('mission-preview').onclick();
    assert.match(el('mission-review').textContent, /Check the sample/);
    assert.match(el('mission-review').textContent, /sample\/engineer/);
  };
  const assertReceipt = () => {
    assert.equal(el('mission-dialog').open, true);
    assert.equal(el('mission-field').value, current);
    assert.equal(el('mission-field').disabled, false);
    assert.deepEqual(calls.at(-1), {action:'status', request_id:'sample-operation'});
    assert.match(el('mission-state').textContent, /Configuration published/);
  };
  try {
    form.select('all');
    assert.equal(el('team-settings').hidden, true);
    form.select('sample');
    await open(); await draft();
    el('mission-close').onclick();
    deliverClose();
    assert.equal(el('mission-dialog').open, false);
    assert.equal(el('mission-field').value, '');
    assert.equal(el('mission-field').disabled, true);
    assert.equal(el('mission-review').textContent, '');
    assert.equal(el('mission-apply').hidden, true);
    assert.deepEqual(calls, [{action:'read', target:'team'}, {action:'read'},
      {action:'preview', mission:'Review sample reports'}]);
    await open(); await draft();
    await el('mission-apply').onclick();
    assert.deepEqual(calls.at(-1), {action:'recompose', request_id:'sample-operation',
      mission:'Review sample reports', review:'sample-review'});
    el('mission-close').onclick();
    const reopening = open();
    deliverClose();
    await reopening;
    assertReceipt();
    el('mission-close').onclick();
    await open();
    deliverClose();
    assertReceipt();
  } finally { delete globalThis.localStorage; }
});

test('after regrant and a refused second submission, reopen the accepted operation', async () => {
  let grant = 'original-grant', previewed = 0;
  const statusRequests = [];
  const {el, form, deliverClose} = fixture(async (room, {action, target, mission, request_id}) => {
    if (target) throw Object.assign(new Error(), {code:'mission_read_denied'});
    const binding = {room, authority: grant, receipt_scope: 'same-fleet-and-owner'};
    if (action === 'read') return {...binding, mission: 'Current mission'};
    if (action === 'preview') return {...binding, old: 'Current mission', new: mission,
      changed: true, request_id: 'operation-' + ++previewed, review: 'review',
      restart_bots: [], instruction_restart: []};
    if (action === 'status') statusRequests.push(request_id);
    if (request_id === 'operation-2') {
      if (action === 'recompose') throw new Error('A host update is still pending.');
      throw Object.assign(new Error('No receipt yet.'), {code: 'mission_operation_unknown'});
    }
    return {...binding, request_id, phase: 'quiesce', config_committed: false};
  });
  let time = 100;
  const clock = Date.now;
  Date.now = () => time++;
  const submit = async mission => {
    el('mission-field').value = mission;
    await el('mission-preview').onclick();
    await el('mission-apply').onclick();
  };
  try {
    form.select('sample');
    await el('team-settings').onclick();
    await submit('First review');
    assert.match(el('mission-state').textContent, /operation-1 · quiesce/);
    await submit('Second review');
    assert.match(el('mission-state').textContent, /still pending/);
    el('mission-close').onclick();
    deliverClose();
    grant = 'new-grant';
    await el('team-settings').onclick();
    assert.deepEqual(statusRequests, ['operation-2', 'operation-1']);
    assert.match(el('mission-state').textContent, /operation-1 · quiesce/);
  } finally {
    Date.now = clock;
    delete globalThis.localStorage;
  }
});

test('a custom roster edits one mission at a time and reopens the correct receipt', async t => {
  t.after(() => delete globalThis.localStorage);
  const calls = [], targets = ['team', 'bot:team', 'bot:sample-lead'];
  let saved = 'Check the draft';
  const {el, form, deliverClose} = fixture(async (room, payload) => {
    calls.push(payload);
    const {action, request_id, mission} = payload;
    const target = action === 'status' ? 'bot:sample-lead' : payload.target ?? 'team';
    const base = {room, target, authority:'scope', receipt_scope:'owner'};
    if (action === 'read') return {...base, targets, mission: target === 'team' ? 'Shared goal' : saved};
    if (action === 'preview') return {...base, old:saved, new:mission, changed:true,
      request_id:'sample-operation', review:'sample-review', restart_bots:[], instruction_restart:[]};
    if (action === 'recompose') saved = mission;
    return {...base, request_id, phase:'done', config_committed:true};
  });
  form.select('sample');
  const menu = el('mission-target');
  await el('team-settings').onclick();
  assert.equal(el('mission-picker').hidden, false);
  assert.deepEqual(menu.children.map(o => o.textContent), ['Whole team', 'team', 'sample-lead']);
  assert.equal(el('mission-field').value, 'Shared goal');
  el('mission-field').value = 'Replace this preview';
  await el('mission-preview').onclick();
  menu.value = 'bot:sample-lead';
  await menu.onchange();
  assert.equal(el('mission-apply').hidden, true);
  assert.equal(el('mission-field').value, saved);
  el('mission-field').value = 'Review the sample';
  await el('mission-preview').onclick();
  await el('mission-apply').onclick();
  assert.deepEqual(calls.at(-1), {action:'recompose', mission:saved, target:menu.value,
    request_id:'sample-operation', review:'sample-review'});
  menu.value = 'team';
  await menu.onchange();
  assert.equal(el('mission-status').hidden, true);
  assert.equal(el('mission-field').value, 'Shared goal');
  el('mission-close').onclick();
  deliverClose();
  await el('team-settings').onclick();
  assert.equal(menu.value, 'bot:sample-lead');
  assert.equal(el('mission-field').value, saved);
  assert.deepEqual(calls.slice(-2), [{action:'status', request_id:'sample-operation'},
    {action:'read', target:'bot:sample-lead'}]);
  assert.match(el('mission-state').textContent, /Configuration published/);
});

test('retry a retained member operation before its receipt or its mission is available', async t => {
  t.after(() => delete globalThis.localStorage);
  const member = 'bot:sample';
  const polls = [];
  const {el, form} = fixture(async (room, {action, request_id, target = 'team'}) => {
    const base = {room, target, receipt_scope:'owner', authority:'scope'};
    if (action === 'status') {
      polls.push(request_id);
      if (polls.length === 1) throw Object.assign(new Error(), {code:'mission_operation_unknown'});
      return {...base, target:member, request_id, phase:polls.length === 2 ? 'quiesce' : 'done'};
    }
    if (target === member && polls.length === 2) throw new Error('Member unavailable');
    return {...base, targets:['team', member], mission:target};
  });
  const prefix = JSON.stringify(['mission-operation', 'sample', 'owner']);
  localStorage.setItem(prefix + ':pending', JSON.stringify({target:member, recorded:1}));
  form.select('sample');
  await el('team-settings').onclick();
  const status = el('mission-status');
  for (const message of [/no receipt/, /quiesce.*Member unavailable/]) {
    assert.match(el('mission-state').textContent, message);
    assert.equal(el('mission-field').value, 'team');
    assert.equal(status.hidden || status.disabled, false);
    await status.onclick();
  }
  assert.deepEqual(polls, ['pending', 'pending', 'pending']);
  assert.equal(el('mission-target').value, member);
  assert.match(el('mission-state').textContent, /done/);
});

test('reopen finds an older operation and checks the newest again on the next poll', async t => {
  let queued = true;
  const clock = Date.now;
  let time = 0;
  Date.now = () => ++time;
  t.after(() => { Date.now = clock; delete globalThis.localStorage; });
  const {el, form, deliverClose} = fixture(async (room, {action, target = 'team', request_id, mission}) => {
    const base = {room, target, receipt_scope:'owner', authority:'scope'};
    if (action === 'read') return {...base, targets:['team', 'bot:sample'], mission:target};
    if (action === 'preview') return {...base, request_id:target, new:mission, changed:true,
      restart_bots:[], instruction_restart:[], review:'review'};
    if (request_id === 'team') {
      if (action === 'recompose') throw new Error('Response timed out.');
      if (queued) throw Object.assign(new Error('Not submitted'), {code:'mission_operation_unknown'});
      return {...base, request_id, phase:'done'};
    }
    return {...base, target:'bot:sample', request_id, phase:'quiesce'};
  });
  form.select('sample');
  await el('team-settings').onclick();
  for (const value of ['bot:sample', 'team']) {
    el('mission-target').value = value;
    await el('mission-target').onchange();
    el('mission-field').value = 'New goal';
    await el('mission-preview').onclick();
    await el('mission-apply').onclick();
  }
  el('mission-close').onclick();
  deliverClose();
  await el('team-settings').onclick();
  assert.equal(el('mission-target').value, 'bot:sample');
  assert.match(el('mission-state').textContent, /quiesce/);
  queued = false;
  await el('mission-status').onclick();
  assert.equal(el('mission-target').value, 'team');
  assert.match(el('mission-state').textContent, /team · done/);
});

test('a full approval opens on the shared mission in one read and recovers from a failed member read', async t => {
  t.after(() => delete globalThis.localStorage);
  let calls = 0;
  const {el, form} = fixture(async (room, payload) => {
    ++calls;
    const base = {room, authority:'scope', receipt_scope:'owner',
      targets:['team', 'bot:engineer'], target:'bot:engineer', mission:'Personal goal'};
    if (calls === 1) {
      assert.deepEqual(payload, {action:'read', target:'team'});
      return {...base, target:'team', mission:'Shared goal'};
    }
    assert.equal(payload.target, 'bot:engineer');
    if (calls === 2) throw Object.assign(new Error('Read unavailable'), {code:'mission_read_denied'});
    return base;
  });
  form.select('sample');
  await el('team-settings').onclick();
  const menu = el('mission-target');
  assert.equal(calls, 1);
  assert.equal(menu.value, 'team');
  assert.equal(el('mission-field').value, 'Shared goal');
  menu.value = 'bot:engineer';
  await menu.onchange();
  assert.equal(menu.value, '');
  assert.equal(el('mission-field').disabled, true);
  menu.value = 'bot:engineer';
  await menu.onchange();
  assert.equal(el('mission-field').value, 'Personal goal');
});

test('a room change during a read cannot repopulate a dismissed editor', async t => {
  t.after(() => delete globalThis.localStorage);
  let resolve;
  const {el, form} = fixture(() => new Promise(done => { resolve = done; }));
  form.select('first');
  const opening = el('team-settings').onclick();
  resolve({room:'first', authority:'scope', receipt_scope:'owner', mission:'Previous goal',
    targets:['team', 'bot:sample'], target:'team'});
  queueMicrotask(() => form.select('second'));
  await opening;
  assert.equal(el('mission-field').value, '');
  assert.equal(el('mission-field').disabled, true);
  assert.equal(el('mission-picker').hidden, true);
});
