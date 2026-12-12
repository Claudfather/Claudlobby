import {test} from 'node:test';
import assert from 'node:assert/strict';
import {mountMissionForm} from '../claudlobby/plane/ui/mission-form.js';

function fixture(request) {
  const elements = new Map(), saved = new Map(), closeEvents = [];
  const document = {getElementById(id) {
    if (!elements.has(id)) elements.set(id, {value:'', hidden:false, open:false,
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
    assert.deepEqual(calls.map(c => c.action), ['read', 'preview']);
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
  const {el, form, deliverClose} = fixture(async (room, {action, mission, request_id}) => {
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
