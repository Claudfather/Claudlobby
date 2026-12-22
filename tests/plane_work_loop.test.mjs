import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash, webcrypto } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';
import { ActionState } from '../claudlobby/plane/ui/action-state.js';
import { createMessageSends, sameAccess } from '../claudlobby/plane/ui/message-sends.js';
import { createDecisions, SAVED_DECISIONS } from '../claudlobby/plane/ui/decision-facts.js';

// Exercise the real controller without a browser dependency. This small DOM
// double models only the IDs, delegated buttons, focus and dialog close events
// used here. Browser rendering and native keyboard behavior remain browser QA.
const source = await readFile(new URL('../claudlobby/plane/ui/work-loop.js', import.meta.url), 'utf8');
const controller = source.replaceAll('from "./action-state.js"', `from "${new URL('../claudlobby/plane/ui/action-state.js', import.meta.url)}"`)
  .replaceAll('from "./permission-panel.js"', `from "${new URL('../claudlobby/plane/ui/permission-panel.js', import.meta.url)}"`)
  .replaceAll('from "./panel-state.js"', `from "${new URL('../claudlobby/plane/ui/panel-state.js', import.meta.url)}"`);
const { mountWorkLoop, conversationTaskLink } = await import(`data:text/javascript;base64,${Buffer.from(controller).toString('base64')}`);
const transportSource = (await readFile(new URL('../claudlobby/plane/ui/owner-api-client.js', import.meta.url), 'utf8'))
  .replace('"./action-state.js"', JSON.stringify(new URL('../claudlobby/plane/ui/action-state.js', import.meta.url).href));
const { createOwnerTransport } = await import(`data:text/javascript;base64,${Buffer.from(transportSource).toString('base64')}`);
const context = { version: 1, room: 'web', simulation: true,
  scope: { workspace: 'example', host: 'workshop', fleet: 'web', viewer: 'owner' },
  recipients: [{ id: 'lead', label: 'Lead', lead: true }, { id: 'worker', label: 'Worker' }],
  actions: ['message', 'feedback', 'nudge'] };
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };
const settle = async () => { for (let i = 0; i < 6; i++) await Promise.resolve(); };
const receipt = (request, status = 'delivered') => { const {body,...metadata}=request; return request.version === 2 ? {...metadata,status} : {...request,version:1,status}; };
function store() {
  const values = new Map();
  return { getItem: k => values.get(k) || null, setItem: (k, v) => values.set(k, v), removeItem: k => values.delete(k) };
}
function dom() {
  const elements = new Map();
  const document = { activeElement: null, selection: null, getSelection() { return this.selection; }, getElementById: id => elements.get(id),
    visibilityState: 'visible', listeners: new Map(), addEventListener(name, listener) { this.listeners.set(name, listener); } };
  class Element {
    constructor(id = '', dataset = {}) {
      this.id = id; this.dataset = dataset; this.isConnected = true;
      this.hidden = false; this.disabled = false; this.value = ''; this.children = []; this.listeners = new Map();
      this.className = ''; this.tagName = ''; this.open = false;
      if (id) elements.set(id, this);
    }
    set innerHTML(html) {
      if (this.id === 'work-recipient-choices') this.children.forEach(child => { child.isConnected = false; });
      this.html = html; this.children = [];
      for (const match of html.matchAll(/<([a-z][\w-]*)\b([^>]*)>/g)) {
        const attributes = match[2], id = attributes.match(/\bid="([^"]+)"/)?.[1] || '';
        const dataset = {};
        for (const data of attributes.matchAll(/data-([\w-]+)="([^"]*)"/g))
          dataset[data[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = data[2];
        if (id || Object.keys(dataset).length) {
          const child = new Element(id, dataset); child.hidden = /\bhidden\b/.test(attributes); child.disabled = /\bdisabled\b/.test(attributes);
          if (dataset.recipientChoice) {
            child.type = match[1] === 'select' ? 'select-one' : 'radio';
            child.value = attributes.match(/\bvalue="([^"]*)"/)?.[1] || '';
            child.checked = false;
          }
          this.children.push(child);
        }
      }
    }
    get innerHTML() { return this.html || ''; }
    querySelectorAll(selector) {
      const key = selector.match(/^\[data-([\w-]+)\]$/)?.[1]?.replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      const matches = child => key ? key in child.dataset : selector === 'details' ? child.tagName === 'DETAILS'
        : selector === '.msg[data-msg-id]' ? child.className === 'msg' && 'msgId' in child.dataset : false;
      const descendants = children => children.flatMap(child => [child, ...descendants(child.children)]);
      return descendants(this.children).filter(child => child.isConnected && matches(child));
    }
    contains(element) { return !!element && (element === this || this.children.some(child => child.contains(element))); }
    replaceChildren(...children) { this.html = ''; this.children = children; }
    closest(selector) {
      if (selector === '#attention, #tasks') return this.panel || null;
      if (selector.includes(', ')) return selector.split(', ').map(part => this.closest(part)).find(Boolean) || null;
      return this.querySelectorAll.call({ children: [this] }, selector)[0] || null;
    }
    addEventListener(name, listener) { this.listeners.set(name, listener); }
    emit(name, event = {}) { return this.listeners.get(name)?.(event); }
    append(element) { this.children.push(element); }
    focus() { document.activeElement = this; }
    showModal() { this.open = true; }
    close() { this.open = false; queueMicrotask(() => this.emit('close')); }
  }
  for (const id of ['work-loop', 'task-detail', 'task-detail-content', 'task-detail-close', 'task-detail-refresh', 'task-return', 'task-return-status', 'rail-right', 'attention', 'tasks', 'channel']) new Element(id);
  return { document, Element, get: id => elements.get(id) };
}
// Timers that run only when a test fires them, so no test waits on the page's real message-access rechecks.
function manualTimers() {
  const pending = new Map(), delays = [];
  let next = 1;
  return { pending, delays,
    setTimeout(run, ms) { delays.push(ms); pending.set(next, run); return next++; },
    clearTimeout(id) { pending.delete(id); },
    async fire() {
      const [id, run] = pending.entries().next().value || [];
      if (!run) return false;
      pending.delete(id); run(); await settle(); return true;
    } };
}
function harness(options = {}) {
  const ui = dom(), storage = options.storage || store();
  Object.defineProperty(globalThis, 'document', { configurable: true, value: ui.document });
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: storage });
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: options.returnStorage || store() });
  Object.defineProperty(globalThis, 'crypto', { configurable: true, value: options.crypto === undefined ? { randomUUID: () => 'new-request' } : options.crypto });
  const confirmations = [];
  globalThis.confirm = text => { confirmations.push(text); return options.confirm !== false; };
  const sends = [], lookups = [], preparations = [];
  const api = {
    ...(options.roomLabel ? {roomLabel:options.roomLabel} : {}),
    interactionContext: options.interactionContext || (() => context),
    ...(options.feedbackContext ? {feedbackContext:options.feedbackContext} : {}),
    ...(options.permissionContext ? {permissionContext:options.permissionContext} : {}),
    ...(options.nudgeContext || options.feedbackContext || options.permissionContext ? {...(options.nudgeContext ? {nudgeContext:options.nudgeContext} : {}),prepareAction:request=>{preparations.push(request);if(options.prepareAction)return options.prepareAction(request);const {body,...metadata}=request;return {...metadata,semantic_sha256:'d'.repeat(64)};}} : {}),
    ...(options.jget ? {jget:options.jget} : {}),
    ...(options.protected ? {mountSessionControls(){}} : {}),
    sendAction: request => { sends.push(request); return options.sendAction ? options.sendAction(request) : receipt(request); },
    actionReceipt: request => { lookups.push(request); return options.actionReceipt ? options.actionReceipt(request) : receipt(request); },
  };
  if (options.transport) Object.assign(api, options.transport);
  const timers = manualTimers();
  const loop = mountWorkLoop({ api, renderThread: options.renderThread ? thread => options.renderThread(thread, ui) : () => new ui.Element(),
    refresh: () => {}, onMessageRecipientActivate: options.onMessageRecipientActivate, timers });
  const picker = ui.get('work-recipient-choices');
  const recipientControls = () => picker.querySelectorAll('[data-recipient-choice]');
  const recipient = () => recipientControls().find(control => control.checked || control.type === 'select-one')?.value;
  const selectRecipient = (id, event = 'change') => {
    const control = recipientControls().find(element => element.value === id || element.type === 'select-one');
    assert.ok(control, 'recipient is offered by the current grant');
    if (control.type === 'radio') control.checked = true;
    else control.value = id;
    picker['on' + event]({target:control, currentTarget:picker});
  };
  const board = { state: 'ok', data: { tasks: ['task-a', 'task-b'].map(task_id => ({ task_id, fleet: 'web', title: task_id })) } };
  const update = (messages = { state: 'ok', data: { threads: [] } }, tasks = board) => loop.update(tasks, messages);
  const open = (id = 'task-a', fleet = 'web', panel = 'tasks') => {
    const button = new ui.Element('', { taskOpen: id, taskFleet: fleet });
    button.panel = ui.get(panel); button.panel.children = [button];
    ui.get('rail-right').children = [button];
    ui.get('rail-right').emit('click', { target: button }); return button;
  };
  const channelOpen = thread => {
    const link = thread.task_link || {}, button = new ui.Element('', {taskOpen:link.task_id,taskFleet:link.fleet,
      taskHost:link.host_uid,taskFleetUid:link.fleet_uid,taskThread:thread.key});
    ui.get('channel').children = [button];
    ui.get('channel').emit('click',{target:button});return button;
  };
  const pendingClick = (id, discard = false) => ui.get('work-pending').onclick({ target: new ui.Element('', { [discard ? 'discard' : 'request']: id }) });
  const submit = () => { ui.get('work-body').value = 'Hello'; ui.get('work-body').emit('input'); return ui.get('work-form').onsubmit({ preventDefault() {} }); };
  return { ...ui, loop, api, storage, sends, lookups, preparations, confirmations, update, open, channelOpen, pendingClick, submit, timers,
    recipient, recipientControls, selectRecipient };
}
test('recipient pills emit exact explicit choices and keep separate drafts without sending', async () => {
  const opened = [], h = harness({onMessageRecipientActivate: value => opened.push(value)});
  h.loop.setRoom('web'); await settle();
  assert.equal(h.recipient(), 'lead');
  assert.deepEqual(opened, [], 'an admitted default does not navigate');
  h.selectRecipient('lead', 'click');
  assert.deepEqual(opened, [{id:'lead', scope:context.scope}]);
  h.get('work-body').value = 'Lead draft'; h.get('work-body').emit('input');
  const worker = h.recipientControls().find(choice => choice.value === 'worker');
  const strip=h.get('work-recipient-choices');
  strip.scrollLeft=0;
  strip.getBoundingClientRect=()=>({left:0,right:120});
  worker.parentElement={getBoundingClientRect:()=>({left:115,right:185})};
  worker.focus(); h.selectRecipient('worker', 'click');
  assert.equal(opened.length, 1, 'new radio activation is handled by the native change event');
  h.selectRecipient('worker');
  assert.deepEqual(opened.at(-1), {id:'worker', scope:context.scope});
  assert.equal(h.document.activeElement, worker, 'the native radio retains keyboard focus');
  assert.equal(strip.scrollLeft,65,'scroll only the picker to reveal the newly selected recipient');
  h.update();
  assert.equal(strip.scrollLeft,65,'a background refresh leaves the strip alone');
  assert.equal(h.get('work-body').value, '');
  h.get('work-body').value = 'Worker draft'; h.get('work-body').emit('input');
  h.selectRecipient('lead'); assert.equal(h.get('work-body').value, 'Lead draft');
  h.selectRecipient('worker'); assert.equal(h.get('work-body').value, 'Worker draft');
  const stale = h.get('work-recipient-choices'), count = opened.length;
  h.loop.setRoom('all'); await settle();
  stale.onchange({target:worker,currentTarget:stale});
  stale.onclick({target:worker,currentTarget:stale});
  assert.equal(h.recipient(), undefined);
  assert.equal(opened.length, count, 'a prior room control cannot activate a new room');
  assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
});

test('Enter on a recipient pill cannot implicitly submit a saved draft', async () => {
  const h=harness();
  h.loop.setRoom('web');await settle();
  h.get('work-body').value='Leave this draft unsent';h.get('work-body').emit('input');
  const event={key:'Enter',preventDefault(){this.defaultPrevented=true;}};
  h.get('work-recipient-choices').emit('keydown',event);
  assert.equal(event.defaultPrevented,true);
  assert.equal(h.get('work-body').value,'Leave this draft unsent');
  assert.equal(h.sends.length,0);
});

test('large recipient lists keep the same native one-choice group', async () => {
  const opened = [];
  const large = {...context, recipients:[...context.recipients, {id:'reviewer',label:'Reviewer'}, {id:'other',label:'Other'}]};
  const h = harness({interactionContext:() => large, onMessageRecipientActivate: value => opened.push(value)});
  h.loop.setRoom('web'); await settle();
  assert.deepEqual(h.recipientControls().map(control => control.type), ['radio','radio','radio','radio']);
  assert.equal(h.recipient(), 'lead');
  assert.match(h.get('work-recipient-choices').innerHTML, /value="reviewer">[\s\S]*Reviewer/);
  h.selectRecipient('other');
  assert.equal(h.recipient(), 'other');
  assert.deepEqual(opened, [{id:'other', scope:context.scope}]);
  assert.equal(h.sends.length, 0);
});

function saved(storage, task = null) {
  return new ActionState(storage).begin(context, 'message', { recipient: 'lead', task_id: task }, 'Private old message', 'saved-request');
}

test('modal returns focus to the refreshed card with the same task and fleet identity', async () => {
  const h = harness(); h.loop.setRoom('web'); await settle(); h.update();
  const old = h.open(); old.isConnected = false;
  const wrongFleet = new h.Element('', { taskOpen: 'task-a', taskFleet: 'other' });
  const replacement = new h.Element('', { taskOpen: 'task-a', taskFleet: 'web' });
  h.get('rail-right').children = [wrongFleet, replacement]; h.update();
  h.get('task-detail-close').onclick(); await settle();
  assert.equal(h.document.activeElement, replacement);
});
test('modal focus falls back to another card, or the task rail if the task disappeared', async () => {
  for (const remaining of [true, false]) {
    const h = harness(); h.loop.setRoom('web'); await settle(); h.update();
    const old = h.open(); old.isConnected = false;
    const other = new h.Element('', { taskOpen: 'task-b', taskFleet: 'web' });
    h.get('rail-right').children = remaining ? [other] : [];
    h.get('task-detail').close(); await settle();
    assert.equal(h.document.activeElement, remaining ? other : h.get('rail-right'));
  }
});
test('context settling after task open offers an explicit refresh and then enables task actions', async () => {
  const access = deferred(), h = harness({ interactionContext: () => access.promise });
  h.loop.setRoom('web'); h.update(); h.open();
  assert.ok(h.get('task-detail-content').querySelectorAll('[data-kind]').every(button => button.disabled));
  access.resolve(context); await settle();
  assert.equal(h.get('task-detail-refresh').hidden, false);
  h.get('task-detail-refresh').onclick();
  assert.ok(h.get('task-detail-content').querySelectorAll('[data-kind]').every(button => !button.disabled));
});
test('late receipt names its original recipient and preserves a newly selected recipient draft', async () => {
  const storage = store(), original = saved(storage), lookup = deferred();
  const h = harness({ storage, actionReceipt: () => lookup.promise }); h.loop.setRoom('web'); await settle();
  const checking = h.pendingClick(original.request_id);
  h.selectRecipient('worker');
  h.get('work-body').value = 'Worker draft'; h.get('work-body').emit('input');
  lookup.resolve(receipt(original)); await checking;
  assert.match(h.get('work-notice').textContent, /message to Lead:.*delivery confirmed/);
  assert.equal(h.get('work-body').value, 'Worker draft');
  assert.equal(new ActionState(storage).pending.length, 0);
});
test('receipt notice names its original task even if a different task was selected before checking', async () => {
  const storage = store(), original = saved(storage, 'task-a'), h = harness({ storage });
  h.loop.setRoom('web'); await settle(); h.update(); h.open('task-b');
  h.get('task-detail-content').querySelectorAll('[data-kind]')[0].onclick(); await settle();
  await h.pendingClick(original.request_id);
  assert.match(h.get('work-notice').textContent, /message to Lead · task task-a:/);
});
test('reload and explicit discard never resend; discard requires the uncertainty confirmation', async () => {
  const storage = store(), original = saved(storage), h = harness({ storage, confirm: false });
  h.loop.setRoom('web'); await settle();
  assert.equal(h.get('work-send').disabled, true); assert.equal(h.sends.length, 0);
  await h.pendingClick(original.request_id, true);
  assert.equal(new ActionState(storage).pending.length, 1);
  assert.match(h.confirmations[0], /may already have been delivered/);
  globalThis.confirm = () => true;
  await h.pendingClick(original.request_id, true);
  assert.equal(new ActionState(storage).pending.length, 0);
  assert.equal(h.get('work-send').disabled, false);
  assert.match(h.get('work-pending').innerHTML, /saved-request/);
  assert.equal(h.sends.length, 0); assert.equal(h.lookups.length, 0);
});
test('corrupt saved records clear only after confirmation, with no transport calls', async () => {
  const storage = store(); storage.setItem('plane.pending-actions.v1', '{');
  const h = harness({ storage, confirm: false }); h.loop.setRoom('web'); await settle();
  assert.equal(h.get('work-clear-saved').hidden, false);
  h.get('work-clear-saved').onclick(); assert.equal(storage.getItem('plane.pending-actions.v1'), '{');
  assert.match(h.confirmations[0], /may include requests already delivered/);
  globalThis.confirm = () => true; h.get('work-clear-saved').onclick();
  assert.equal(storage.getItem('plane.pending-actions.v1'), '[]');
  assert.equal(h.get('work-clear-saved').hidden, true); assert.equal(h.get('work-send').disabled, false);
  assert.equal(h.sends.length, 0); assert.equal(h.lookups.length, 0);
});
test('missing UUID capability and storage write failure use plain nothing-sent notices', async () => {
  const failures = [{ crypto: {} }, { crypto: { randomUUID: () => { throw Error('raw UUID error'); } } },
    { storage: { getItem: () => null, setItem: () => { throw Error('raw quota error'); } } }];
  for (const options of failures) {
    const h = harness(options); h.loop.setRoom('web'); await settle(); await h.submit();
    assert.match(h.get('work-notice').textContent, /Nothing was sent/);
    assert.doesNotMatch(h.get('work-notice').textContent, /raw|randomUUID|quota/);
    assert.equal(h.sends.length, 0);
  }
});
test('late access and receipt responses cannot leak across room changes', async () => {
  const access = deferred(), h = harness({ interactionContext: room => room === 'web' ? access.promise : null });
  h.loop.setRoom('web'); await settle(); h.loop.setRoom('other'); access.resolve(context); await settle();
  assert.equal(h.get('work-form').hidden, true); assert.equal(h.get('work-scope').textContent, 'other');
  const storage = store(), original = saved(storage), lookup = deferred();
  const h2 = harness({ storage, actionReceipt: () => lookup.promise }); h2.loop.setRoom('web'); await settle();
  const checking = h2.pendingClick(original.request_id); h2.loop.setRoom('other'); await settle();
  lookup.resolve(receipt(original)); await checking;
  assert.equal(h2.get('work-form').hidden, true);
  assert.doesNotMatch(h2.get('work-notice').textContent, /delivery confirmed/);
  assert.equal(h2.get('work-pending').innerHTML, '');
});
test('one pending send attempts transport once and its late result preserves another recipient draft', async () => {
  const sending = deferred(), h = harness({ sendAction: () => sending.promise });
  h.loop.setRoom('web'); await settle();
  const first = h.submit(); await settle(); await h.submit();
  assert.equal(h.sends.length, 1);
  h.selectRecipient('worker');
  h.get('work-body').value = 'Keep worker draft'; h.get('work-body').emit('input');
  sending.resolve(receipt(h.sends[0])); await first;
  assert.equal(h.get('work-body').value, 'Keep worker draft');
  assert.match(h.get('work-notice').textContent, /message to Lead:.*delivery confirmed/);
});

test('modal focus prefers the original panel when refreshed cards duplicate task and fleet', async () => {
  const h = harness(); h.loop.setRoom('web'); await settle(); h.update();
  const old = h.open('task-a', 'web', 'tasks'); old.isConnected = false;
  const attention = new h.Element('', {taskOpen:'task-a',taskFleet:'web'});
  const task = new h.Element('', {taskOpen:'task-a',taskFleet:'web'});
  h.get('attention').children = [attention]; h.get('tasks').children = [task];
  h.get('rail-right').children = [attention, task]; h.update();
  h.get('task-detail-close').onclick(); await settle();
  assert.equal(h.document.activeElement, task);
});
test('in-flight sends cannot discard their saved ID until recorded or failed transport settles', async () => {
  for (const outcome of ['recorded', 'failed']) {
    const transport = deferred(), h = harness({sendAction:()=>transport.promise});
    h.loop.setRoom('web'); await settle(); const sending = h.submit(); await settle();
    const discard = () => h.get('work-pending').querySelectorAll('[data-discard]')[0];
    // While its one request runs, the bubble says Sending and offers nothing to discard.
    assert.equal(discard(), undefined);
    assert.match(h.get('work-pending').innerHTML, /Sending · to Lead/);
    await h.pendingClick(h.sends[0].request_id, true);
    assert.equal(h.confirmations.length, 0);
    assert.equal(new ActionState(h.storage).pending.length, 1);
    if (outcome === 'recorded') transport.resolve(receipt(h.sends[0], 'recorded'));
    else transport.reject(Error('lost response'));
    await sending;
    assert.equal(discard().disabled, false);
    await h.pendingClick(h.sends[0].request_id, true);
    assert.equal(h.confirmations.length, 1);
    assert.equal(new ActionState(h.storage).pending.length, 0);
    assert.equal(h.sends.length, 1);
  }
});
test('readable IDs in a damaged saved array are visible before confirmed clearing', async () => {
  for (const extra of ['invalid', 'oversized']) {
    const storage = store(), original = saved(storage);
    const rows = extra === 'invalid' ? [original, {request_id:'broken'}]
      : Array.from({length:21}, (_,i)=>({...original, request_id:`readable-${i}`}));
    const raw = JSON.stringify(rows); storage.setItem('plane.pending-actions.v1', raw);
    const h = harness({storage,confirm:false}); h.loop.setRoom('web'); await settle();
    const id = extra === 'invalid' ? 'saved-request' : 'readable-20';
    assert.ok(h.get('work-recoverable').innerHTML.includes(id));
    assert.equal(h.get('work-send').disabled, true);
    h.get('work-clear-saved').onclick();
    assert.equal(storage.getItem('plane.pending-actions.v1'), raw);
    assert.match(h.confirmations[0], /Copy any readable IDs/);
    globalThis.confirm = () => true; h.get('work-clear-saved').onclick();
    assert.equal(h.get('work-recoverable').innerHTML, '');
    assert.equal(h.sends.length, 0);
  }
});
test('late refusal from send and receipt lookup remains visible against its original task', async () => {
  for (const operation of ['send', 'lookup']) {
    const transport = deferred(), storage = store();
    const original = operation === 'lookup' ? saved(storage, 'task-a') : null;
    const h = harness({storage, sendAction:()=>transport.promise, actionReceipt:()=>transport.promise});
    h.loop.setRoom('web'); await settle();
    const pending = operation === 'lookup' ? h.pendingClick(original.request_id) : h.submit();
    h.selectRecipient('worker');
    h.get('work-body').value = 'Keep the new draft'; h.get('work-body').emit('input');
    transport.resolve(receipt(original || h.sends[0], 'rejected')); await pending;
    assert.match(h.get('work-notice').textContent, /message to Lead.*request refused/);
    if (original) assert.match(h.get('work-notice').textContent, /task task-a/);
    assert.equal(h.get('work-body').value, 'Keep the new draft');
    assert.equal(new ActionState(storage).pending.length, 0);
  }
});

test('receipt checks wait for their in-flight send; failed sends retain the original ID for recovery', async () => {
  const transport = deferred(), h = harness({sendAction:()=>transport.promise});
  h.loop.setRoom('web'); await settle();
  const sending = h.submit(); await settle();
  const request = h.sends[0];
  const receiptButton = () => h.get('work-pending').querySelectorAll('[data-request]')[0];
  assert.equal(receiptButton(), undefined, 'nothing to check while the send itself runs');
  await h.pendingClick(request.request_id);
  assert.equal(h.lookups.length, 0);
  assert.equal(new ActionState(h.storage).pending[0].request_id, request.request_id);
  transport.reject(Error('lost send response')); await sending;
  assert.equal(receiptButton().disabled, false);
  assert.match(h.get('work-notice').textContent, /Outcome unknown/);
  assert.equal(new ActionState(h.storage).pending[0].request_id, request.request_id);
  await h.pendingClick(request.request_id);
  assert.equal(h.lookups.length, 1);
  assert.equal(h.lookups[0].request_id, request.request_id);
  assert.match(h.get('work-notice').textContent, /message to Lead:.*delivery confirmed/);
  assert.equal(new ActionState(h.storage).pending.length, 0);
  assert.equal(h.sends.length, 1);
});


const canonicalDetail = id => ({state:'ok',data:{task:{task_id:id,fleet:'web',title:'Full selected task',body:'<body>\nFull description',
  state:'completed',resolved:true,current_assignment:null,assignments:[],history:[{event:'completed',occurred_at:'2026-10-10T00:00:00Z',detail:'<recorded detail>'}],
  history_window:{shown:1,total:501,truncated:true},assignments_window:{shown:0,total:0,truncated:false},issues:[]}}});

const linkedConversation = (fleet = 'web') => ({key:'chain:old-reply',work_item_id:'wi_'+'a'.repeat(32),
  task_link:{task_id:'wi_'+'a'.repeat(32),fleet,fleet_uid:'fleet_'+'b'.repeat(32),host_uid:'host_'+'c'.repeat(32)},
  messages:[{sender_short:'other/Worker',recipient_short:'web/Worker'}]});
const linkedDetail = thread => {const value=canonicalDetail(thread.work_item_id);
  Object.assign(value.data.task,{fleet:thread.task_link.fleet,fleet_uid:thread.task_link.fleet_uid});return value;};
const linkedChannel = thread => ({state:'ok',data:{threads:[thread]}});

test('main conversation opens an exact task outside the board without action effects and refocuses its replaced opener', async () => {
  const thread=linkedConversation(), calls=[];let contexts=0;
  const h=harness({interactionContext(){contexts++;return context;},jget(url){calls.push(url);return linkedDetail(thread);}});
  h.loop.setRoom('web');await settle();h.update(linkedChannel(thread),{state:'ok',data:{tasks:[]}});
  h.selectRecipient('worker');
  h.get('work-body').value='Unsent worker draft';h.get('work-body').emit('input');
  const saved=h.storage.getItem('plane.pending-actions.v1'),old=h.channelOpen(thread);await settle();
  assert.deepEqual(calls,['/api/tasks/'+thread.work_item_id+'?fleet=web']);assert.equal(contexts,1);
  assert.match(h.get('task-detail-content').innerHTML,/Full selected task/);assert.match(h.get('task-detail-content').innerHTML,/&lt;body&gt;/);
  assert.equal(h.get('work-body').value,'Unsent worker draft');assert.equal(h.recipient(),'worker');
  assert.equal(h.storage.getItem('plane.pending-actions.v1'),saved);assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
  old.isConnected=false;
  const wrong=new h.Element('',{...old.dataset,taskHost:'host_'+'d'.repeat(32)}),replacement=new h.Element('',{...old.dataset});
  h.get('channel').children=[wrong,replacement];h.loop.updateChannel(linkedChannel(thread));
  h.get('task-detail-close').onclick();await settle();
  assert.equal(h.document.activeElement,replacement);assert.equal(h.get('task-detail-content').innerHTML,'');
  assert.equal(h.get('work-body').value,'Unsent worker draft');assert.equal(h.recipient(),'worker');assert.equal(calls.length,1);
});

test('cross-team conversation opens only its recorded owner without switching room or borrowing its action context', async () => {
  const thread=linkedConversation('other'),calls=[];let contexts=0;
  const h=harness({interactionContext(){contexts++;return context;},jget(url){calls.push(url);return linkedDetail(thread);}});
  h.loop.setRoom('web');await settle();h.update(linkedChannel(thread));h.channelOpen(thread);await settle();
  assert.deepEqual(calls,['/api/tasks/'+thread.work_item_id+'?fleet=other']);assert.equal(contexts,1);
  assert.match(h.get('task-detail-content').innerHTML,/other · TASK/);
  assert.ok(h.get('task-detail-content').querySelectorAll('[data-kind]').every(button=>button.disabled));
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
  assert.equal(h.recipient(),'lead');assert.equal(h.get('work-send').disabled,false);
  h.get('task-detail-close').onclick();await settle();assert.equal(h.recipient(),'lead');
});

test('main conversation refuses missing, mismatched, superseded and paused link metadata before any detail read', async () => {
  for(const mode of ['missing','id','host','fleet','superseded','source','session']) {
    const thread=linkedConversation(),calls=[],h=harness({jget(url){calls.push(url);return linkedDetail(thread);}});
    h.loop.setRoom('web');await settle();h.update(linkedChannel(thread));
    const stale=structuredClone(thread);
    if(mode==='missing')delete thread.task_link;
    if(mode==='id')thread.task_link.task_id='wi_'+'d'.repeat(32);
    if(mode==='host')thread.task_link.host_uid='unverified host';
    if(mode==='fleet')thread.task_link.fleet='all';
    if(mode==='superseded')thread.task_link.fleet_uid='fleet_'+'d'.repeat(32);
    if(mode==='source')h.loop.updateChannel({state:'unreadable'});
    if(mode==='session')h.loop.pause();
    h.channelOpen(stale);await settle();assert.deepEqual(calls,[],mode);assert.equal(h.get('task-detail').open,false,mode);
  }
});

test('action invalidation preserves readable linked tasks while session pause refuses them', async () => {
  const thread=linkedConversation(), calls=[],h=harness({jget(url){calls.push(url);return linkedDetail(thread);}});
  h.loop.setRoom('web');await settle();h.update(linkedChannel(thread));
  h.get('work-body').value='Keep this ordinary message draft';h.get('work-body').emit('input');
  h.loop.invalidate();h.channelOpen(thread);await settle();
  assert.equal(calls.length,1);assert.match(h.get('task-detail-content').innerHTML,/Full selected task/);
  assert.equal(h.get('work-send').disabled,true);
  h.get('task-detail-close').onclick();h.loop.pause();h.channelOpen(thread);await settle();
  assert.equal(calls.length,1);assert.equal(h.get('task-detail').open,false);
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});

test('channel loss preserves settled detail refusal and no-team remediation', async () => {
  for (const mode of ['denied','not_found','no-team','network']) {
    const h=harness({protected:true,jget(){if(mode==='network')throw Error('offline');
      return {state:mode,remediation:'Specific task refusal: '+mode};}});
    h.loop.setRoom('web');await settle();h.update();h.open('task-a',mode==='no-team'?'':'web');await settle();
    const before=h.get('task-detail-content').innerHTML;
    assert.match(before,mode==='no-team'?/no recorded team/:mode==='network'?/disconnected/:new RegExp('Specific task refusal: '+mode));
    h.loop.updateChannel({state:'unreadable',remediation:'Channel source loss'});
    assert.equal(h.get('task-detail-content').innerHTML,before,mode);
    assert.equal(h.get('task-detail-refresh').hidden,false);
  }
});

test('qualified task routes support raw owner UIDs or the same source qualifier without stripping the task ID', async () => {
  for (const qualifiedOwners of [[],['fleet_uid'],['host_uid','fleet_uid']]) {
    const thread=linkedConversation(), calls=[];
    for(const field of ['task_id',...qualifiedOwners])thread.task_link[field]='workshop::'+thread.task_link[field];
    thread.work_item_id=thread.task_link.task_id;
    const h=harness({jget(url){calls.push(url);const parsed=new URL(url,'https://example.invalid');
      assert.equal(decodeURIComponent(parsed.pathname.slice('/api/tasks/'.length)),thread.work_item_id);
      assert.equal(parsed.searchParams.get('fleet'),'web');return linkedDetail(thread);}});
    h.loop.setRoom('web');await settle();h.update(linkedChannel(thread));h.channelOpen(thread);await settle();
    assert.deepEqual(calls,['/api/tasks/workshop%3A%3Awi_'+'a'.repeat(32)+'?fleet=web']);
    assert.match(h.get('task-detail-content').innerHTML,/Full selected task|workshop::wi_/);
    assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
  }
});

test('a linked conversation never substitutes a board snapshot for unavailable exact detail', async () => {
  for (const response of [null, {state:'unavailable'}, {state:'ok',data:{task:null}}]) {
    const thread=linkedConversation(), h=harness({jget(){return response;}});
    h.loop.setRoom('web');await settle();
    h.update(linkedChannel(thread),{state:'ok',data:{tasks:[{task_id:thread.work_item_id,fleet:'web',title:'Stale board title',state:'queued'}]}});
    h.channelOpen(thread);await settle();
    assert.doesNotMatch(h.get('task-detail-content').innerHTML,/Stale board title|Limited detail/);
    assert.match(h.get('task-detail-content').innerHTML,/Task details are unavailable/);
    assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
  }
});

test('held channel task detail cannot survive source loss, session pause, room change or mismatched owner response', async () => {
  for(const loss of ['source','session','room','fleetUid','task','fleet']) {
    const thread=linkedConversation(),reply=deferred(),h=harness({protected:true,jget(){return reply.promise;}});
    h.loop.setRoom('web');await settle();h.update(linkedChannel(thread));h.channelOpen(thread);await settle();
    const value=linkedDetail(thread);
    if(loss==='source')h.loop.updateChannel({state:'unreadable',remediation:'Source access lost'});
    else if(loss==='session')h.loop.pause();else if(loss==='room')h.loop.setRoom('other');
    else if(loss==='fleetUid')value.data.task.fleet_uid='fleet_'+'d'.repeat(32);
    else if(loss==='task')value.data.task.task_id='wi_'+'d'.repeat(32);else value.data.task.fleet='other';
    reply.resolve(value);await settle();
    assert.doesNotMatch(h.get('task-detail-content').innerHTML,/Full selected task|Full description/,loss);
    assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
  }
});

test('selected canonical detail loads independently of capped board and escapes full body/history', async () => {
  const calls=[];
  const h=harness({jget(url){calls.push(url);return canonicalDetail('task-off-board');}});
  h.loop.setRoom('web');await settle();h.update();h.open('task-off-board');await settle();
  assert.deepEqual(calls,['/api/tasks/task-off-board?fleet=web']);
  assert.match(h.get('task-detail-content').innerHTML,/Full selected task/);
  assert.match(h.get('task-detail-content').innerHTML,/&lt;body&gt;/);
  assert.match(h.get('task-detail-content').innerHTML,/most recent of 501/);
  assert.match(h.get('task-detail-content').innerHTML,/recent channel window/);
  assert.doesNotMatch(h.get('task-detail-content').innerHTML,/<body>/);
});

test('task result and feedback precede closed history without inventing description or delivery', async () => {
  const response = canonicalDetail('task-a');
  response.data.task.body = null;
  response.data.task.terminal_event = {event:'completed',detail:JSON.stringify({summary:'Latest <result> from the recorded completion'})};
  response.data.task.history.push({event:'progress',detail:JSON.stringify({summary:'Later stale progress must not replace completion'})});
  const h = harness({jget:()=>response}); h.loop.setRoom('web'); await settle(); h.open(); await settle();
  const html = h.get('task-detail-content').innerHTML;
  assert.ok(html.indexOf('<h3>Recorded result</h3>') < html.indexOf('<h3>Feedback and conversation</h3>'));
  assert.match(html, /Latest &lt;result&gt; from the recorded completion[\s\S]*<dt>Assigned to<\/dt>[\s\S]*<h3>Feedback and conversation<\/h3>/);
  assert.ok(html.indexOf('id="task-reports"') < html.indexOf('<summary>Task details and history</summary>'));
  assert.ok(html.indexOf('id="task-permissions"') < html.indexOf('<summary>Task details and history</summary>'));
  assert.match(html,/Latest &lt;result&gt; from the recorded completion/);
  assert.doesNotMatch(html,/<result>|No confirmed delivery evidence|No task body was recorded/);
  assert.match(html,/No current assignment to check/);
  assert.match(html,/A separate task description is not available in this snapshot/);
  assert.doesNotMatch(html,/<details[^>]*\bopen\b/);
  assert.match(h.get('task-action-note').textContent,/complete; it cannot be nudged.*Use feedback/);
  assert.equal(h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='nudge').disabled,true);
  assert.equal(h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='feedback').disabled,false);
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});

test('the assigned worker stays visible when delivery has no confirming receipt', async () => {
  for (const integrity of [null, 'unconfirmed']) {
    const response = canonicalDetail('task-a');
    response.data.task.state = 'active';
    response.data.task.current_assignment = {assignee_alias:'Worker'};
    response.data.task.delivery = {message_id:'msg_example', integrity};
    const h = harness({jget:()=>response}); h.loop.setRoom('web'); await settle(); h.open(); await settle();
    const html = h.get('task-detail-content').innerHTML;
    assert.match(html, /Assigned to<\/dt><dd>Worker/);
    assert.ok(html.includes('<dt>Current assignment delivery</dt><dd>'
      + (integrity || 'Delivery of the current assignment is not confirmed in this view.') + '</dd>'));
    assert.doesNotMatch(html, /No current assignment to check/);
    assert.match(html, /<h3>Latest recorded update<\/h3>/);
    assert.match(html, /<dt>Assigned to<\/dt>[\s\S]*<h3>Latest recorded update<\/h3>/);
  }
});

for (const mismatch of [null,'event_id','event','task_id','assignment_id'])
test(`terminal result recovers nullable detail only from its exact frozen event: ${mismatch}`, async () => {
  const response=canonicalDetail('task-a');
  const terminal={event_id:'terminal-id',event:'completed',task_id:'task-a',assignment_id:'original-assignment',detail:null};
  const history={...terminal,detail:JSON.stringify({summary:'Exact terminal <summary>'})};
  if(mismatch) history[mismatch]='unrelated';
  response.data.task.terminal_event=terminal;
  response.data.task.history=[history,{event_id:'later',event:'progress',detail:JSON.stringify({summary:'Unrelated later progress'})}];
  const h=harness({jget:()=>response});h.loop.setRoom('web');await settle();h.open();await settle();
  const html=h.get('task-detail-content').innerHTML;
  const primary=html.slice(html.indexOf('<h3>Recorded result</h3>'),html.indexOf('<h3>Feedback and conversation</h3>'));
  if(mismatch) assert.match(primary,/Result text is not available/);
  else assert.match(primary,/Exact terminal &lt;summary&gt;/);
  assert.doesNotMatch(primary,/Unrelated later progress|<summary>/);
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});

test('long result is an escaped labelled excerpt with full text in a closed disclosure', async () => {
  const response=canonicalDetail('task-a');
  const summary='A'.repeat(1100)+'<full-result-tail>';
  response.data.task.terminal_event={event:'completed',detail:JSON.stringify({summary})};
  const h=harness({jget:()=>response});h.loop.setRoom('web');await settle();h.open();await settle();
  const html=h.get('task-detail-content').innerHTML;
  const detail=html.match(/<details class="task-record-details task-result-disclosure"><summary>Read full result<\/summary><pre class="task-record-body task-result">([^<]*)<\/pre><\/details>\s*<div class="task-result-preview">([\s\S]*?)<\/div>/);
  assert.ok(detail,'place the full result control before its alternate preview');
  assert.equal(detail[1],'A'.repeat(1100)+'&lt;full-result-tail&gt;');
  assert.match(detail[2],/Result excerpt \(first 1,000 characters\)/);
  assert.ok(detail[2].includes('A'.repeat(1000)+'…'));
  assert.doesNotMatch(detail[2],/full-result-tail/);
  assert.doesNotMatch(html,/<full-result-tail>|<details[^>]*\bopen\b/);
  const styles=await readFile(new URL('../claudlobby/plane/ui/workspace.css',import.meta.url),'utf8');
  assert.match(styles,/\.task-result-disclosure\[open\] \+ \.task-result-preview\s*\{\s*display:\s*none;?\s*\}/);
  assert.ok(html.indexOf('Read full result')<html.indexOf('<h3>Feedback and conversation</h3>'));
});

for (const [state, field, event] of [
  ['active', 'last_event', 'progress'],
  ['completed', 'terminal_event', 'completed'],
]) {
  test(`the ${state} task preview counts whole visible characters`, async () => {
    const firstThousand = 'a'.repeat(997) + 'e\u0301🇨🇦👩🏽‍💻';
    for (const tail of ['', '城', '…']) {
      const response = canonicalDetail('task-a');
      const task = response.data.task;
      task.state = state;
      task[field] = {event, detail: JSON.stringify({summary: firstThousand + tail})};
      const h = harness({jget: () => response});
      h.loop.setRoom('web'); await settle(); h.open(); await settle();
      const html = h.get('task-detail-content').innerHTML;
      const preview = [...html.matchAll(/<pre class="task-record-body task-result">([^<]*)<\/pre>/g)].at(-1)[1];
      assert.equal(preview, firstThousand + (tail ? '…' : ''));
      assert.equal(html.includes('<summary>Read full '), Boolean(tail));
      if (tail) assert.ok(html.includes(firstThousand + tail + '</pre>'));
    }
  });
}

test('late detail cannot replace another selected task or reopen a closed dialog', async () => {
  const first=deferred();
  const h=harness({jget(url){return url.includes('task-a')?first.promise:canonicalDetail('task-b');}});
  h.loop.setRoom('web');await settle();h.update();h.open('task-a');await settle();h.open('task-b');await settle();
  first.resolve(canonicalDetail('task-a'));await settle();
  assert.match(h.get('task-detail-content').innerHTML,/task-b/);
  assert.doesNotMatch(h.get('task-detail-content').innerHTML,/· task-a<\/p>/);
  const late=deferred();const closed=harness({jget(){return late.promise;}});
  closed.loop.setRoom('web');await settle();closed.open();await settle();closed.get('task-detail-close').onclick();await settle();
  late.resolve(canonicalDetail('task-a'));await settle();
  assert.equal(closed.get('task-detail').open,false);
  assert.doesNotMatch(closed.get('task-detail-content').innerHTML,/Full selected task/);
});

test('detail remains explicit snapshot until refresh and rejects a mismatched task', async () => {
  let calls=0;const h=harness({jget(){calls++;return canonicalDetail(calls===1?'task-a':'wrong-task');}});
  h.loop.setRoom('web');await settle();h.open();await settle();h.update();
  assert.equal(calls,1);assert.equal(h.get('task-detail-refresh').hidden,false);
  h.get('task-detail-refresh').onclick();await settle();
  assert.equal(calls,2);assert.match(h.get('task-detail-content').innerHTML,/unknown/);
  assert.doesNotMatch(h.get('task-detail-content').innerHTML,/Full selected task/);
});

test('unsupported synthetic detail retains labelled limited board snapshot; protected refusals do not', async () => {
  for(const guarded of [false,true]) {
    const h=harness({protected:guarded,jget(){return {state:'unavailable',remediation:'Unsupported detail route'};}});
    h.loop.setRoom('web');await settle();h.update();h.open();await settle();
    assert.match(h.get('task-detail-content').innerHTML,/unavailable/);
    if(guarded) assert.doesNotMatch(h.get('task-detail-content').innerHTML,/board snapshot/);
    else assert.match(h.get('task-detail-content').innerHTML,/limited board snapshot/);
  }
});

test('production scoped action refusal preserves readable details and disables only its capability', async () => {
  for (const field of ['workspace', 'host', 'fleet', 'viewer']) {
    const result = deferred();
    const h = harness({ jget() { return result.promise; } });
    h.loop.setRoom('web'); await settle(); h.open(); await settle();
    h.loop.invalidate(undefined, { ...context.scope, [field]: 'previous-scope' }, 'message', context.recipients[0].id);
    await settle();
    assert.equal(h.get('task-detail').open, true);
    assert.equal(h.get('work-form').hidden, false);
    result.resolve(canonicalDetail('task-a')); await settle();
    assert.match(h.get('task-detail-content').innerHTML, /Full selected task/);
  }
  const result = deferred();
  const h = harness({ jget() { return result.promise; } });
  h.loop.setRoom('web'); await settle(); h.open(); await settle();
  h.loop.invalidate(undefined, context.scope, 'message', context.recipients[0].id); await settle();
  assert.equal(h.get('task-detail').open, true);
  assert.equal(h.get('work-form').hidden, true);
  result.resolve(canonicalDetail('task-a')); await settle();
  assert.match(h.get('task-detail-content').innerHTML, /Full selected task/);
});

test('fresh submission refusal removes only owned pending row and keeps draft', async () => {
  const storage=store(); saved(storage);
  const refusal=Object.assign(Error('Refused'),{effect:'not_started'});
  const h=harness({storage,sendAction(){throw refusal;}});
  h.loop.setRoom('web'); await settle();
  h.selectRecipient('worker');
  await h.submit();
  const rows=JSON.parse(storage.getItem('plane.pending-actions.v1'));
  assert.deepEqual(rows.map(r=>r.request_id),['saved-request']);
  // The text left the box at once; its bubble says Not sent and offers Try again, which asks first.
  assert.equal(h.get('work-body').value,'');
  assert.match(h.get('work-pending').innerHTML,/Hello[\s\S]*Not sent · to Worker/);
  assert.match(h.get('work-notice').textContent,/This submission was refused before delivery/);
  assert.equal(h.sends.length,1);
  globalThis.confirm=()=>false;
  await h.get('work-pending').onclick({target:new h.Element('',{retry:h.sends[0].request_id})});
  assert.equal(h.sends.length,1,'declined: nothing is sent again');
  globalThis.confirm=()=>true;
  await h.get('work-pending').onclick({target:new h.Element('',{retry:h.sends[0].request_id})});
  assert.equal(h.sends.length,2,'agreed: sent once more as a new request');
  assert.notEqual(h.sends[1].request_id,undefined);assert.equal(h.sends[1].body,'Hello');
  assert.equal(h.sends[1].target.recipient,'worker');
});

test('reused local pending UUID cannot start a send or clear its earlier row', async () => {
  const storage=store(); saved(storage);
  const h=harness({storage,crypto:{randomUUID:()=> 'saved-request'}});
  h.loop.setRoom('web'); await settle();
  h.selectRecipient('worker');
  await h.submit();
  assert.equal(h.sends.length,0);
  assert.equal(JSON.parse(storage.getItem('plane.pending-actions.v1'))[0].request_id,'saved-request');
});

test('paused action context preserves selected team and does not fetch grants', async () => {
  const rooms=[]; const h=harness({interactionContext(room){rooms.push(room);return context;}});
  h.loop.setRoom('web'); await settle();
  h.selectRecipient('worker');
  h.get('work-body').value='Kept';h.get('work-body').emit('input');
  h.loop.pause(); await settle();
  assert.deepEqual(rooms,['web']);
  assert.equal(h.get('work-scope').textContent,'web');
  assert.match(h.get('work-notice').textContent,/Session access is paused/);
  assert.equal(h.get('work-send').disabled,true);
  assert.equal(h.get('work-retained').hidden,false);
  assert.equal(h.get('work-retained-body').value,'Kept');
  assert.match(h.get('work-retained-label').textContent,/message to Worker/);
  h.loop.setRoom('web');await settle();
  assert.equal(h.get('work-body').value,'Kept');
  assert.equal(h.recipient(),'worker');
  assert.equal(h.get('work-retained').hidden,true);
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
  assert.doesNotMatch(h.storage.getItem('plane.pending-actions.v1') || '',/Kept/);
});

test('connection loss keeps the original pending ID visible without granting receipt access or replaying',async()=>{
  const room='computer-1 / web',capability={...context,room,scope:{...context.scope,fleet:room}};
  let available=true;
  const h=harness({interactionContext:()=>available?capability:null,sendAction(){throw Error('lost response');}});
  h.loop.setRoom(room);await settle();await h.submit();
  const original=new ActionState(h.storage).pending[0],savedBytes=h.storage.getItem('plane.pending-actions.v1');
  available=false;h.loop.refreshActions('computer-1');await settle();
  assert.ok(h.get('work-pending').innerHTML.includes(original.request_id));
  assert.match(h.get('work-pending').innerHTML,/Outcome remains unknown/);
  assert.equal(h.get('work-pending').querySelectorAll('[data-request]')[0].disabled,true);
  // The text lives in its bubble, not the box.
  assert.match(h.get('work-pending').innerHTML,/Hello/);
  await h.pendingClick(original.request_id);
  assert.equal(h.sends.length,1);assert.equal(h.lookups.length,0);
  assert.equal(h.storage.getItem('plane.pending-actions.v1'),savedBytes);
  available=true;h.loop.refreshActions('computer-1');await settle();
  assert.equal(h.get('work-body').value,'');assert.equal(h.get('work-send').disabled,true);
  assert.equal(h.sends.length,1);assert.equal(h.lookups.length,0);
  h.loop.setRoom('other');await settle();
  assert.equal(h.get('work-pending').innerHTML,'');assert.equal(h.get('work-retained').hidden,true);
});


test('capability invalidation hides composer without hiding the refused submission notice', async () => {
  let h;
  const rooms=[];
  h=harness({interactionContext(room){rooms.push(room);return context;},sendAction(){
    h.loop.invalidate();
    throw Object.assign(Error('Refused'),{effect:'not_started'});
  }});
  h.loop.setRoom('web');await settle();await h.submit();
  assert.equal(h.get('work-form').hidden,true);
  assert.equal(h.get('work-send').disabled,true);
  assert.match(h.get('work-notice').textContent,/This submission was refused before delivery/);
  assert.deepEqual(rooms,['web']);
  assert.deepEqual(JSON.parse(h.storage.getItem('plane.pending-actions.v1')),[]);
});

test('refusal cleanup storage failure keeps original row and is handled without resend', async () => {
  const storage=store();
  const h=harness({storage,sendAction(){
    storage.setItem=()=>{throw Error('storage unavailable');};
    throw Object.assign(Error('Refused'),{effect:'not_started'});
  }});
  h.loop.setRoom('web');await settle();await h.submit();
  assert.equal(h.sends.length,1);
  assert.equal(JSON.parse(storage.getItem('plane.pending-actions.v1'))[0].request_id,'new-request');
  assert.match(h.get('work-notice').textContent,/saved row could not be updated/);
  assert.equal(h.get('work-send').disabled,true);
});


test('canonical attention question replaces stale board question and stays escaped', async () => {
  const value = canonicalDetail('task-a');
  value.data.task.attention_question = 'Fresh <question>\nChoose the next step.';
  value.data.task.attention_reason = ['escalated'];
  const h = harness({jget(){return value;}}); h.loop.setRoom('web'); await settle();
  h.loop.update({state:'ok',data:{tasks:[{task_id:'task-a',fleet:'web',attention_question:'Stale board question'}]}}, null);
  h.open(); await settle();
  const html = h.get('task-detail-content').innerHTML;
  assert.match(html,/Needs your input/); assert.match(html,/Fresh &lt;question&gt;/);
  assert.doesNotMatch(html,/Stale board question|Fresh <question>/);
});

test('history shows known prose and retains exact escaped JSON in closed disclosures', async () => {
  const value = canonicalDetail('task-a');
  const raw = JSON.stringify({summary:'Known <summary>\nSecond line',reason:'Known <reason>',question:'Known <question>',result:'Arbitrary result must stay raw'});
  value.data.task.history[0] = {...value.data.task.history[0],detail:raw,actor_alias:'bot:web/one',actor_short:'one',actor_uid:'actor-record-id',event_id:'event-record-id'};
  value.data.task.assignments = [{assignment_id:'assignment-record-id',state:'closed',assignee_alias:'bot:web/one',assignee_short:'one',assigned_by_alias:'bot:web/lead',assigned_by_short:'lead',history:[]}];
  const h = harness({jget(){return value;}}); h.loop.setRoom('web'); await settle(); h.open(); await settle();
  const html = h.get('task-detail-content').innerHTML;
  const primary = html.slice(html.indexOf('<h3>Task history</h3>'),html.indexOf('<summary>Recorded event details</summary>'));
  assert.match(primary,/Known &lt;summary&gt;\nSecond line/); assert.match(primary,/Known &lt;reason&gt;/);
  assert.match(primary,/Known &lt;question&gt;/); assert.doesNotMatch(primary,/Arbitrary result|actor-record-id|event-record-id/);
  assert.match(html,/&quot;result&quot;:&quot;Arbitrary result must stay raw&quot;/);
  assert.doesNotMatch(html,/<summary>[^<]*assignment-record-id|class="task-state"[^>]*>[^]*?task-a<\/p>/);
  assert.match(html,/<summary>one · closed<\/summary>/);
  assert.match(html,/<summary>Record identifiers<\/summary>/);
  assert.doesNotMatch(html,/<details[^>]*\bopen\b|<summary>Known/);
});

for (const raw of ['malformed <json>', '["<array>"]', 'null', '"<string>"'])
test(`malformed or non-object recorded detail stays raw without inferred prose: ${raw}`, async () => {
  const value = canonicalDetail('task-a'); value.data.task.history[0].detail = raw;
  const h = harness({jget(){return value;}}); h.loop.setRoom('web'); await settle(); h.open(); await settle();
  const html = h.get('task-detail-content').innerHTML;
  assert.match(html,/<summary>Recorded event details<\/summary>/);
  assert.doesNotMatch(html,/<p class="note">(?:Summary|Reason|Question)<\/p>|<json>|<array>|<string>/);
});

for (const close of ['button','escape','pause','source-loss'])
test(`closing private task detail erases its body/history and preserves refocus: ${close}`, async () => {
  const h = harness({jget(){return canonicalDetail('task-a');}}); h.loop.setRoom('web'); await settle();
  const opener = h.open(); await settle(); assert.match(h.get('task-detail-content').innerHTML,/Full description/);
  if(close === 'button') h.get('task-detail-close').onclick();
  else if(close === 'escape') h.get('task-detail').close();
  else if(close === 'pause') h.loop.pause();
  else h.loop.invalidate();
  await settle(); assert.equal(h.get('task-detail-content').innerHTML,'');
  assert.equal(h.document.activeElement,opener); assert.equal(h.get('task-detail').open,false);
});

test('unknown recorded team keeps only labelled readonly board snapshot, never protected fallback', async () => {
  for(const guarded of [false,true]) {
    let reads = 0;
    const h = harness({protected:guarded,jget(){reads++;return null;}}); h.loop.setRoom('web'); await settle();
    h.loop.update({state:'ok',data:{tasks:[{task_id:'task-a',resolved:false,issues:[{code:'unresolved_task'}]}]}},null);
    h.open('task-a',''); await settle();
    const html = h.get('task-detail-content').innerHTML;
    assert.equal(reads,0);
    if(guarded) { assert.match(html,/cannot be authorized/); assert.doesNotMatch(html,/board snapshot|Task history has unresolved/); }
    else { assert.match(html,/limited board snapshot/); assert.match(html,/Team not recorded|unresolved links/); }
  }
});

for (const actions of [[],['message'],['feedback'],['nudge'],['feedback','nudge'],['message','feedback','nudge']])
test(`task action note describes actual capabilities only: ${actions.join(',') || 'none'}`, async () => {
  const response=canonicalDetail('task-a'); response.data.task.state='queued';
  const h = harness({interactionContext(){return {...context,actions};},jget:()=>response}); h.loop.setRoom('web'); await settle(); h.update(); h.open(); await settle();
  const note = h.get('task-action-note').textContent;
  const buttons = h.get('task-detail-content').querySelectorAll('[data-kind]');
  for(const button of buttons) assert.equal(button.disabled,!actions.includes(button.dataset.kind));
  assert.equal(note.includes('send an ordinary message'),actions.includes('message'));
  assert.match(note,actions.includes('feedback') ? /Task feedback goes to this team’s lead/ : /Task feedback is unavailable/);
  assert.match(note,actions.includes('nudge') ? /Task nudges go to this team’s lead/ : /Nudges are unavailable/);
});


const ownerNudge = {version:2,room:'web',simulation:false,scope:{...context.scope,viewer:'nudge-only-generation'},
  recipients:[{id:'actor_'+ 'a'.repeat(32),label:'Manager',lead:true}],actions:['nudge'],release_id:'r-'+ 'b'.repeat(64)};
const nudgeTaskId='wi_'+ 'c'.repeat(32), nudgeAssignment='asg_'+ 'e'.repeat(32);
const ownerDetail = (assignment=null) => ({state:'ok',data:{task:{task_id:nudgeTaskId,fleet:'web',title:'Review the selected task',
  body:'Complete canonical body',resolved:true,state:assignment===null?'queued':'active',current_assignment:assignment,
  assignments:[],history:[],issues:[]}}});
const nudgeOptions = extra => ({interactionContext:()=>null,nudgeContext:()=>ownerNudge,protected:true,jget:()=>ownerDetail(),
  crypto:{randomUUID:()=> '11111111-1111-4111-8111-111111111111'},...extra});
async function chooseNudge(h) {
  h.loop.setRoom('web');await settle();h.open(nudgeTaskId);await settle();
  const button=h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='nudge');
  assert.equal(button.disabled,false);button.onclick();await settle();
}
test('connection recovery retains the exact task draft as display only until explicit task selection',async()=>{
  let available=true;
  const h=harness(nudgeOptions({nudgeContext:()=>available?ownerNudge:null}));
  await chooseNudge(h);
  h.get('work-body').value='Keep this nudge reason';h.get('work-body').emit('input');
  h.loop.pause();available=false;h.loop.setRoom('web');await settle();
  assert.equal(h.get('work-retained').hidden,false);
  assert.equal(h.get('work-retained-body').value,'Keep this nudge reason');
  assert.match(h.get('work-retained-label').textContent,/nudge to Manager.*Review the selected task/);
  assert.equal(h.get('work-send').disabled,true);
  available=true;h.loop.setRoom('web');await settle();
  assert.equal(h.get('work-form').hidden,true);assert.equal(h.get('work-retained').hidden,false);
  h.open(nudgeTaskId);await settle();
  h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='nudge').onclick();await settle();
  assert.equal(h.get('work-body').value,'Keep this nudge reason');assert.equal(h.get('work-retained').hidden,true);
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});
for(const change of ['assignment','release'])
test(`reconnecting to the same task with a new ${change} cannot hide its retained draft`,async()=>{
  let capability=ownerNudge,assignment=null;
  const h=harness(nudgeOptions({nudgeContext:()=>capability,jget:()=>ownerDetail(assignment)}));
  await chooseNudge(h);
  h.get('work-body').value='Reason for the original selection';h.get('work-body').emit('input');
  h.loop.pause();
  if(change==='release')capability={...ownerNudge,release_id:'r-'+'f'.repeat(64)};
  else assignment={assignment_id:nudgeAssignment,task_id:nudgeTaskId,state:'active',terminal_event:null};
  h.loop.setRoom('web');await settle();h.open(nudgeTaskId);await settle();
  h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='nudge').onclick();await settle();
  assert.equal(h.get('work-retained').hidden,false);
  h.get('work-body').value='';h.get('work-body').emit('input');
  // A fresh empty composition may share a logical draft key, never its full target.
  h.open(nudgeTaskId);await settle();
  h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='nudge').onclick();await settle();
  assert.equal(h.get('work-retained').hidden,false);
  assert.equal(h.get('work-retained-body').value,'Reason for the original selection');
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});
for(const assignment of [null,{assignment_id:nudgeAssignment,task_id:nudgeTaskId,state:'active',terminal_event:null}])
test(`real nudge-only access freezes canonical ${assignment===null?'queued-null':'assigned'} detail, prepares then saves metadata before send`,async()=>{
  const preparation=deferred(), sent=deferred();
  const h=harness(nudgeOptions({jget:()=>ownerDetail(assignment),prepareAction:()=>preparation.promise,sendAction:request=>{
    assert.equal(new ActionState(h.storage).pending[0].semantic_sha256,request.semantic_sha256);return sent.promise;
  }}));
  await chooseNudge(h);assert.equal(h.get('work-form').hidden,false);assert.match(h.get('work-label').textContent,/team lead.*not approval/);
  assert.match(h.get('work-task').textContent,/Review the selected task/);assert.equal(h.get('work-reset').hidden,true);
  const submitting=h.submit();await settle();
  assert.equal(h.preparations.length,1);assert.equal(h.sends.length,0);assert.equal(new ActionState(h.storage).pending.length,0);
  assert.deepEqual(h.preparations[0].target,{recipient:ownerNudge.recipients[0].id,task_id:nudgeTaskId,assignment_id:assignment?.assignment_id ?? null,release_id:ownerNudge.release_id});
  assert.equal(h.preparations[0].semantic_sha256,undefined);assert.equal(h.preparations[0].body,'Hello');
  await h.get('work-form').onsubmit({preventDefault(){}});assert.equal(h.preparations.length,1);
  const {body,...metadata}=h.preparations[0];preparation.resolve({...metadata,semantic_sha256:'d'.repeat(64)});await settle();
  assert.equal(h.sends.length,1);assert.ok(!h.storage.getItem('plane.pending-actions.v1').includes('Hello'));
  sent.resolve(receipt(h.sends[0]));await submitting;assert.equal(new ActionState(h.storage).pending.length,0);
});
for(const change of ['body','body-reverted','room','pause','different-task','grant'])
test(`late nudge preparation cannot send after ${change} changes`,async()=>{
  const prepare=deferred(),h=harness(nudgeOptions({prepareAction:()=>prepare.promise}));await chooseNudge(h);
  const submitting=h.submit();await settle();
  if(change.startsWith('body')) {h.get('work-body').value='Edited reason';h.get('work-body').emit('input');if(change==='body-reverted'){h.get('work-body').value='Hello';h.get('work-body').emit('input');}}
  if(change==='room')h.loop.setRoom('other');if(change==='pause')h.loop.pause();
  if(change==='different-task')h.open('wi_'+ 'f'.repeat(32));
  if(change==='grant')h.loop.invalidate(undefined,ownerNudge.scope,'nudge');
  const {body,...metadata}=h.preparations[0];prepare.resolve({...metadata,semantic_sha256:'d'.repeat(64)});await submitting;
  assert.equal(h.sends.length,0);assert.equal(new ActionState(h.storage).pending.length,0);
});
for(const [label,mutate] of [['missing assignment',task=>delete task.current_assignment],['undefined assignment',task=>{task.current_assignment=undefined;}],['terminal task',task=>{task.state='completed';}],
  ['unresolved task',task=>{task.resolved=false;}],['wrong assignment task',task=>{task.current_assignment={assignment_id:nudgeAssignment,task_id:'wi_'+ 'f'.repeat(32),state:'active',terminal_event:null};}],
  ['active without assignment',task=>{task.state='active';}],['malformed assignment',task=>{task.current_assignment={assignment_id:'invalid',task_id:nudgeTaskId,state:'active',terminal_event:null};}]])
test(`real nudge stays disabled for ${label}`,async()=>{
  const detail=ownerDetail();mutate(detail.data.task);const h=harness(nudgeOptions({jget:()=>detail}));
  h.loop.setRoom('web');await settle();h.open(nudgeTaskId);await settle();
  const button=h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='nudge');
  assert.equal(button.disabled,true);button.onclick();assert.equal(h.get('work-form').hidden,true);assert.equal(h.preparations.length,0);
});
test('real nudge never selects from a legacy board snapshot',async()=>{
  const h=harness(nudgeOptions({jget:()=>null,protected:false}));h.loop.setRoom('web');await settle();
  h.loop.update({state:'ok',data:{tasks:[ownerDetail().data.task]}},null);h.open(nudgeTaskId);await settle();
  assert.match(h.get('task-detail-content').innerHTML,/limited board snapshot/);
  assert.equal(h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='nudge').disabled,true);
});
test('message draft and receipt remain usable while composing nudge and after only nudge grant refusal',async()=>{
  const storage=store(),original=saved(storage),h=harness(nudgeOptions({storage,interactionContext:()=>context}));
  h.loop.setRoom('web');await settle();h.selectRecipient('worker');
  h.get('work-body').value='Unsent worker message';h.get('work-body').emit('input');
  h.open(nudgeTaskId);await settle();h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='nudge').onclick();await settle();
  h.get('work-body').value='Unsent nudge reason';h.get('work-body').emit('input');
  assert.match(h.get('work-pending').innerHTML,/saved-request/);await h.pendingClick(original.request_id);
  assert.equal(h.lookups.length,1);assert.equal(h.get('work-body').value,'Unsent nudge reason');
  h.open(nudgeTaskId);await settle();h.loop.invalidate(undefined,ownerNudge.scope,'nudge');
  assert.equal(h.get('task-detail').open,true);assert.match(h.get('task-detail-content').innerHTML,/Complete canonical body/);
  const buttons=h.get('task-detail-content').querySelectorAll('[data-kind]');assert.equal(buttons.find(b=>b.dataset.kind==='nudge').disabled,true);
  h.get('task-detail-close').onclick();await settle();
  // Resume with unchanged message authority restores its original recipient/body.
  h.loop.setRoom('web');await settle();assert.equal(h.recipient(),'worker');assert.equal(h.get('work-body').value,'Unsent worker message');
});
test('message capability refusal preserves selected nudge reason and late old nudge scope cannot disable a new generation',async()=>{
  const h=harness(nudgeOptions({interactionContext:()=>context}));await chooseNudge(h);
  h.get('work-body').value='Keep nudge reason';h.get('work-body').emit('input');h.loop.invalidate(undefined,context.scope,'message');
  assert.equal(h.get('work-form').hidden,false);assert.equal(h.get('work-body').value,'Keep nudge reason');
  h.loop.invalidate(undefined,{...ownerNudge.scope,viewer:'old-generation'},'nudge');
  assert.equal(h.get('work-form').hidden,false);assert.equal(h.get('work-body').value,'Keep nudge reason');
});
test('lost nudge send reply reloads original metadata and receipt lookup ignores newer release/task state',async()=>{
  const storage=store(),h=harness(nudgeOptions({storage,sendAction:()=>Promise.reject(Error('lost reply'))}));await chooseNudge(h);await h.submit();
  const saved=new ActionState(storage).pending[0];assert.equal(saved.version,2);assert.equal(saved.target.assignment_id,null);
  assert.equal(h.sends.length,1);assert.match(h.get('work-notice').textContent,/Outcome unknown/);
  const newer={...ownerNudge,release_id:'r-'+ 'f'.repeat(64)},restored=harness(nudgeOptions({storage,nudgeContext:()=>newer,jget:()=>{throw Error('receipt must not read task');}}));
  restored.loop.setRoom('web');await settle();await restored.pendingClick(saved.request_id);
  assert.deepEqual(restored.lookups,[saved]);assert.equal(restored.preparations.length,0);assert.equal(restored.sends.length,0);
  assert.equal(new ActionState(storage).pending.length,0);
});
test('saved nudge logical task blocks a new send after assignment/release changes without retargeting recovery',async()=>{
  const storage=store(),h=harness(nudgeOptions({storage,sendAction:()=>Promise.reject(Error('lost'))}));await chooseNudge(h);await h.submit();
  const next={...ownerNudge,release_id:'r-'+ 'f'.repeat(64)},assignment={assignment_id:nudgeAssignment,task_id:nudgeTaskId,state:'active',terminal_event:null};
  const restored=harness(nudgeOptions({storage,nudgeContext:()=>next,jget:()=>ownerDetail(assignment)}));await chooseNudge(restored);
  assert.equal(restored.get('work-send').disabled,true);await restored.submit();assert.equal(restored.preparations.length,0);assert.equal(restored.sends.length,0);
  assert.equal(new ActionState(storage).pending.length,1);
});


test('recorded nudge retains original UUID, says delivery unconfirmed and checks receipt without prepare/send replay',async()=>{
  const h=harness(nudgeOptions({sendAction:request=>receipt(request,'recorded')}));await chooseNudge(h);await h.submit();
  const original=new ActionState(h.storage).pending[0];assert.ok(original);assert.equal(h.sends.length,1);assert.equal(h.preparations.length,1);
  assert.match(h.get('work-notice').textContent,/task nudge recorded.*delivery to the lead is unconfirmed.*original receipt/);
  assert.equal(h.get('work-send').disabled,true);await h.pendingClick(original.request_id);
  assert.equal(h.lookups.length,1);assert.deepEqual(h.lookups[0],original);assert.equal(h.sends.length,1);assert.equal(h.preparations.length,1);
  assert.equal(new ActionState(h.storage).pending.length,0);assert.match(h.get('work-notice').textContent,/nudge received.*no task result or approval/);
});
for(const effect of ['not_started','unknown'])
test(`nudge ${effect} send result resolves only proven fresh refusal and preserves reason`,async()=>{
  const failure=Error('unavailable');if(effect==='not_started')failure.effect='not_started';
  const h=harness(nudgeOptions({sendAction:()=>Promise.reject(failure)}));await chooseNudge(h);await h.submit();
  assert.equal(h.sends.length,1);assert.equal(h.get('work-body').value,'Hello');
  assert.equal(new ActionState(h.storage).pending.length,effect==='unknown'?1:0);
  assert.match(h.get('work-notice').textContent,effect==='unknown'?/Outcome unknown/:/refused before delivery/);
});
for(const [messages,nudges] of [[false,false],[true,false],[false,true],[true,true]])
test(`independent owner capabilities enable message=${messages} and nudge=${nudges} only`,async()=>{
  const h=harness(nudgeOptions({interactionContext:()=>messages?{...context,simulation:false,actions:['message']}:null,nudgeContext:()=>nudges?ownerNudge:null}));
  h.loop.setRoom('web');await settle();assert.equal(h.get('work-form').hidden,!messages);
  h.open(nudgeTaskId);await settle();const buttons=h.get('task-detail-content').querySelectorAll('[data-kind]');
  assert.equal(buttons.find(b=>b.dataset.kind==='nudge').disabled,!nudges);assert.equal(buttons.find(b=>b.dataset.kind==='feedback').disabled,true);
  assert.equal(h.get('task-detail').open,true);
});


test('late old-manager denial preserves refreshed nudge context with unchanged scope',async()=>{
  let current=ownerNudge, contextReads=0;
  const late=deferred();
  const h=harness(nudgeOptions({nudgeContext:()=>{contextReads++;return current;},sendAction:()=>late.promise}));
  await chooseNudge(h);
  const submitting=h.submit();await settle();
  assert.equal(h.sends.length,1);
  const original=h.sends[0];
  current={...ownerNudge,recipients:[{id:'actor_'+ 'f'.repeat(32),label:'New lead',lead:true}]};
  await chooseNudge(h);h.get('work-body').value='New lead reason';h.get('work-body').emit('input');
  // The transport reports the originating recipient for every mutation refusal.
  h.loop.invalidate(undefined,original.scope,'nudge',original.target.recipient);await settle();
  assert.equal(contextReads,2); // The old manager cannot start recovery for the new capability.
  assert.equal(h.get('work-form').hidden,false);assert.equal(h.get('work-body').value,'New lead reason');
  assert.equal(h.recipient(),current.recipients[0].id);
  late.resolve({...original,status:'unknown'});await submitting;
  assert.equal(new ActionState(h.storage).pending.length,1);assert.equal(h.sends.length,1);
  h.loop.invalidate(undefined,current.scope,'nudge',current.recipients[0].id);
  assert.equal(h.get('work-form').hidden,true);assert.equal(h.get('work-send').disabled,true);
});


async function ownerRecoveryHarness({ messages = false, recovery = 200, heldRecovery } = {}) {
  let session = 'ready', nudgeReads = 0, detailReads = 0, prepareCount = 0;
  const calls = [], redirects = [], timers = new Set();
  const newer = { ...ownerNudge, release_id: 'r-' + 'f'.repeat(64) };
  const transport = createOwnerTransport({
    EventSource: class { close() {} }, location: {replace(path) { redirects.push(path); }},
    setTimeout(fn) { timers.add(fn); return fn; }, clearTimeout(fn) { timers.delete(fn); },
    async fetch(url, options) {
      const body = options.body ? JSON.parse(options.body) : null; calls.push({url,body});
      let status = 200, data;
      if (url === '/api/owner/status') { status = session === 'ready' ? 200 : 503; data = {state:session, ...(session === 'ready' ? {read_profile:{version:1,profile:'direct-owner-read-v1',host_uid:'host_'+'1'.repeat(32)}} : {})}; }
      else if (url === '/api/owner/logout') data = {state:'signed_out'};
      else if (url === '/api/tasks?source-loss') { session='unavailable';status=503;data={state:'unavailable'}; }
      else if (url.startsWith('/api/tasks/')) {
        const assignment = ++detailReads > 1 ? {assignment_id:nudgeAssignment,task_id:nudgeTaskId,state:'active',terminal_event:null} : null;
        data = ownerDetail(assignment);
      } else if (url.endsWith('/context')) {
        if (body.kind === 'nudge') {
          if (body.room === 'web' && ++nudgeReads === 2) {
            if (heldRecovery) await heldRecovery.promise;
            status = recovery; data = recovery === 200 ? newer : {state:'denied'};
          } else data = body.room === 'web' ? ownerNudge : {...newer,room:body.room,scope:{...newer.scope,fleet:body.room}};
        } else { status=messages?200:403;data=messages?{...context,simulation:false,actions:['message']}:{state:'denied'}; }
      } else if (url.endsWith('/prepare')) {
        if (++prepareCount === 1) { status=403;data={state:'denied'}; }
        else { const {body:reason,...metadata}=body;data={...metadata,semantic_sha256:'d'.repeat(64)}; }
      } else if (url.endsWith('/send')) { const {body:reason,...metadata}=body;data={...metadata,status:'delivered'}; }
      else throw Error('unexpected '+url);
      return {status,async json(){return data;}};
    },
  });
  const h = harness(nudgeOptions({transport}));
  for (const id of ['owner-session','owner-session-status','owner-session-renew','owner-session-logout','owner-session-check']) new h.Element(id);
  const controls = transport.mountSessionControls({document:h.document,element:h.get('owner-session'),
    onPause(){h.loop.pause();},onActionPause(scope,kind,recipient){h.loop.invalidate(undefined,scope,kind,recipient);}});
  await controls.ready;
  return {...h,calls,redirects,controls,get nudgeReads(){return nudgeReads;}};
}
const flushRecovery = async () => { for(let i=0;i<5;i++) await new Promise(resolve=>setImmediate(resolve)); };
for (const messages of [false,true]) for (const recovery of [200,403])
test(`real prepare403 performs one capability read without mutation replay: messages=${messages}, context=${recovery}`,async()=>{
  const h=await ownerRecoveryHarness({messages,recovery});
  try {
    h.loop.setRoom('web');await flushRecovery();
    if(messages) {
      h.selectRecipient('worker');
      h.get('work-body').value='Ordinary worker draft';h.get('work-body').emit('input');
    }
    h.open(nudgeTaskId);await flushRecovery();
    h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='nudge').onclick();await settle();
    h.get('work-body').value='Keep logical task reason';h.get('work-body').emit('input');
    await h.get('work-form').onsubmit({preventDefault(){}});await flushRecovery();
    assert.equal(h.nudgeReads,2);assert.equal(h.calls.filter(c=>c.url.endsWith('/prepare')).length,1);
    assert.equal(h.calls.filter(c=>c.url.endsWith('/send')).length,0);assert.equal(new ActionState(h.storage).pending.length,0);
    assert.equal(h.get('work-form').hidden,!messages);assert.deepEqual(h.redirects,[]);
    if(messages) {assert.equal(h.recipient(),'worker');assert.equal(h.get('work-body').value,'Ordinary worker draft');}
    h.open(nudgeTaskId);await flushRecovery();
    const button=h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='nudge');
    assert.equal(button.disabled,recovery!==200);assert.match(h.get('task-detail-content').innerHTML,/Complete canonical body/);
    if(recovery===200) {
      button.onclick();await settle();assert.equal(h.get('work-body').value,'Keep logical task reason');
      await h.get('work-form').onsubmit({preventDefault(){}});await flushRecovery();
      const sent=h.calls.filter(c=>c.url.endsWith('/send'));assert.equal(sent.length,1);
      assert.equal(sent[0].body.target.assignment_id,nudgeAssignment);assert.equal(sent[0].body.target.release_id,'r-'+'f'.repeat(64));
      assert.equal(sent[0].body.body,'Keep logical task reason');assert.equal(h.nudgeReads,2);
    }
  } finally {h.controls.dispose();}
});
for (const loss of ['room','session','source'])
test(`late capability refresh cannot restore nudge after ${loss} loss`,async()=>{
  const held=deferred(),h=await ownerRecoveryHarness({heldRecovery:held});
  try {
    await chooseNudge(h);await flushRecovery();
    const submitting=h.submit();await flushRecovery();assert.equal(h.nudgeReads,2);
    if(loss==='room')h.loop.setRoom('all');
    if(loss==='session')h.get('owner-session-logout').emit('click');
    if(loss==='source')await h.api.jget('/api/tasks?source-loss');
    await flushRecovery();held.resolve();await submitting;await flushRecovery();
    assert.equal(h.get('work-form').hidden,true);assert.equal(h.calls.filter(c=>c.url.endsWith('/send')).length,0);
    assert.equal(new ActionState(h.storage).pending.length,0);
    if(loss==='room')assert.equal(h.get('work-scope').textContent,'all');
    else {h.open(nudgeTaskId);await flushRecovery();assert.equal(h.get('task-detail-content').querySelectorAll('[data-kind]').some(b=>!b.disabled),false);}
  } finally {h.controls.dispose();}
});
test('capability recovery does not overwrite a message edited while its nudge context read is pending',async()=>{
  const held=deferred(),h=await ownerRecoveryHarness({messages:true,heldRecovery:held});
  try {
    await chooseNudge(h);await flushRecovery();const submitting=h.submit();await flushRecovery();
    assert.equal(h.get('work-form').hidden,false);h.selectRecipient('worker');
    h.get('work-body').value='Message edited during recovery';h.get('work-body').emit('input');
    held.resolve();await submitting;await flushRecovery();
    assert.equal(h.get('work-body').value,'Message edited during recovery');assert.equal(h.recipient(),'worker');
    assert.equal(h.nudgeReads,2);assert.equal(h.calls.filter(c=>c.url.endsWith('/send')).length,0);
  } finally {h.controls.dispose();}
});


const ownerFeedback = {...ownerNudge,scope:{...ownerNudge.scope,viewer:'feedback-grant'},actions:['feedback']};
for(const authority of ['matching','no-lead','other-host','ungranted-recipient'])
test(`manager shortcut composes only an explicit matching granted lead and never sends: ${authority}`,async()=>{
  const lead=ownerNudge.recipients[0],first={id:'first-recipient',label:'First recipient'};
  const message={...context,simulation:false,actions:['message'],recipients:authority==='ungranted-recipient'?[first]:[first,{id:lead.id,label:lead.label}]};
  const nudge=authority==='other-host'?{...ownerNudge,scope:{...ownerNudge.scope,host:'another-host'}}:ownerNudge;
  const h=harness({interactionContext:()=>message,...(authority==='no-lead'?{}:{nudgeContext:()=>nudge})});
  h.loop.setRoom('web');await settle();
  h.loop.setView('tasks');
  h.update();
  assert.equal(h.get('work-manager').hidden,authority!=='matching');
  // With the lead known a new message goes to the lead (41-08); this draft is written to the first recipient instead.
  if(authority==='matching'){assert.equal(h.recipient(),lead.id);h.selectRecipient(first.id);}
  h.get('work-body').value='First recipient draft';h.get('work-body').emit('input');
  h.get('work-manager').onclick();await settle();
  assert.equal(h.get('work-composer-content').hidden,authority!=='matching');
  if(authority==='matching') {
    assert.equal(h.recipient(),lead.id);assert.equal(h.get('work-form').hidden,false);
    h.selectRecipient(first.id);
    assert.equal(h.get('work-body').value,'First recipient draft');
    h.loop.invalidate(undefined,message.scope,'message');assert.equal(h.get('work-manager').hidden,true);
  } else assert.equal(h.recipient(),first.id);
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});
// 41-08: a computer's message context lists its bots by name and marks no lead; the team's task contexts name its lead.
// A new message goes to that lead, however the answers arrive; with no lead known it goes to the first bot, as before.
const unmarkedMessage={...context,simulation:false,actions:['message'],recipients:[{id:'engineer',label:'engineer'},
  {id:ownerNudge.recipients[0].id,label:'lead'},{id:'reviewer',label:'reviewer'}]};
for(const order of ['message first','lead first','after an automatic recheck'])
test(`a new message goes to the team's lead by default: ${order}`,async()=>{
  const lead=ownerNudge.recipients[0].id,message=deferred(),nudge=deferred();
  const automatic=order==='after an automatic recheck';
  let allowed=!automatic,nudgeReads=0;
  const h=harness({interactionContext:()=>allowed?message.promise:null,nudgeContext:()=>{nudgeReads++;return allowed?nudge.promise:null;}});
  h.loop.setRoom('web');await settle();
  if(!allowed){
    assert.equal(h.get('work-form').hidden,true);assert.equal(h.get('work-check-access').hidden,true,'rechecks run without a button');
    allowed=true;assert.equal(await h.timers.fire(),true);
  }
  if(order==='lead first'){nudge.resolve(ownerNudge);await settle();}
  message.resolve(unmarkedMessage);await settle();
  if(order!=='lead first'){
    assert.equal(h.recipient(),'engineer','before the lead is known: the first bot, as before');
    if(automatic){
      assert.equal(nudgeReads,1,'an automatic recheck reads messages only');
      h.loop.setRoom('web');await settle(); // An action refresh reads the task contexts again.
    }
    nudge.resolve(ownerNudge);await settle();
  }
  assert.equal(h.get('work-form').hidden,false);assert.equal(h.recipient(),lead);
  assert.equal(h.get('work-mode-note').textContent,'');
  h.loop.setRoom('web');await settle();
  assert.equal(h.recipient(),lead,'an action refresh keeps the lead');
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});
// A computer that marks its lead on the message context needs no task grant: the lead is the default from the first paint.
test('a message-only grant whose context marks the lead addresses a new message to the lead at once',async()=>{
  const lead=ownerNudge.recipients[0].id,message=deferred();
  const marked={...unmarkedMessage,recipients:[{id:'engineer',label:'engineer'},{id:lead,label:'manager',lead:true},{id:'reviewer',label:'reviewer'}]};
  const h=harness({interactionContext:()=>message.promise});
  h.loop.setRoom('web');await settle();
  message.resolve(marked);await settle();
  assert.equal(h.get('work-form').hidden,false);assert.equal(h.recipient(),lead,'the first value shown is the lead');
  assert.match(h.get('work-recipient-choices').innerHTML,/>manager · lead</);
  h.loop.setRoom('web');await settle();
  assert.equal(h.recipient(),lead,'an action refresh keeps the lead');
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});
// A lead bot already named lead is listed once by name; any other lead keeps the mark.
test('a lead whose name already is lead is not marked lead again in the To list',async()=>{
  const lead=ownerNudge.recipients[0].id;
  for(const [label,shown] of [['lead','lead'],['Lead','Lead'],['LEAD','LEAD'],['manager','manager · lead'],['team lead','team lead · lead']]){
    const marked={...unmarkedMessage,recipients:[{id:'engineer',label:'engineer'},{id:lead,label,lead:true},{id:'reviewer',label:'reviewer'}]};
    const h=harness({interactionContext:()=>marked});
    h.loop.setRoom('web');await settle();
    const options=[...h.get('work-recipient-choices').innerHTML.matchAll(/<input type="radio"[^>]* value="([^"]*)">\s*<span>([^<]*)<\/span>/g)].map(m=>[m[1],m[2]]);
    assert.deepEqual(options,[['engineer','engineer'],[lead,shown],['reviewer','reviewer']],label);
    assert.equal(h.recipient(),lead,`${label}: still the default`);
  }
});
test('a bot the person chose, or a message already written, is not moved when the lead becomes known',async()=>{
  for(const touch of ['chosen','written']){
    const nudge=deferred(),h=harness({interactionContext:()=>unmarkedMessage,nudgeContext:()=>nudge.promise});
    h.loop.setRoom('web');await settle();
    assert.equal(h.recipient(),'engineer',touch);
    if(touch==='chosen'){h.selectRecipient('reviewer');}
    else{h.get('work-body').value='Hello engineer';h.get('work-body').emit('input');}
    nudge.resolve(ownerNudge);await settle();
    assert.equal(h.recipient(),touch==='chosen'?'reviewer':'engineer',touch);
    if(touch==='written')assert.equal(h.get('work-body').value,'Hello engineer');
    h.loop.setRoom('web');await settle();
    assert.equal(h.recipient(),touch==='chosen'?'reviewer':'engineer',`${touch}: kept across an action refresh`);
  }
});
const feedbackOptions = extra => ({interactionContext:()=>null,feedbackContext:()=>ownerFeedback,protected:true,jget:()=>ownerDetail(),
  crypto:{randomUUID:()=> '22222222-2222-4222-8222-222222222222'},...extra});
for(const transition of ['none','room','session'])
test(`feedback context waits for nudge and fences the originating epoch: ${transition}`,async()=>{
  const held=deferred(),reads=[];
  const h=harness(feedbackOptions({interactionContext:room=>{reads.push(['message',room]);return null;},
    nudgeContext:room=>{reads.push(['nudge',room]);return room==='web'?held.promise:null;},
    feedbackContext:room=>{reads.push(['feedback',room]);return room==='web'?ownerFeedback:null;}}));
  h.loop.setRoom('web');await settle();
  assert.deepEqual(reads,[['message','web'],['nudge','web']]);
  if(transition==='none') {
    h.open(nudgeTaskId);await settle();
    assert.match(h.get('task-action-note').textContent,/Checking task feedback access/);
    assert.doesNotMatch(h.get('task-action-note').textContent,/feedback.*unavailable/);
    // Rooms leaves task-action checks to the access line about messages; Tasks names them.
    assert.equal(h.get('work-mode').textContent,'');assert.equal(h.get('work-unavailable').textContent,'');
    h.loop.setView('tasks');
    assert.equal(h.get('work-mode').textContent,'CHECKING ACTION ACCESS');
    assert.match(h.get('work-unavailable').textContent,/Checking task action access/);
    h.loop.setView('channel');
  }
  if(transition==='room')h.loop.setRoom('other');
  if(transition==='session')h.loop.pause();
  await settle();held.resolve(ownerNudge);await settle();
  assert.equal(reads.filter(([kind,room])=>kind==='feedback'&&room==='web').length,transition==='none'?1:0);
  if(transition==='room')assert.equal(reads.filter(([kind,room])=>kind==='feedback'&&room==='other').length,1);
  assert.equal(h.preparations.length,0);assert.equal(h.sends.length,0);
});
async function chooseFeedback(h) {
  h.loop.setRoom('web');await settle();h.open(nudgeTaskId);await settle();
  const button=h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='feedback');
  assert.equal(button.disabled,false);button.onclick();await settle();
}
for(const state of ['queued','active','completed','failed','cancelled'])
test(`real feedback freezes canonical ${state} selection; terminal feedback uses explicit null`,async()=>{
  const assignment=state==='active'?{assignment_id:nudgeAssignment,task_id:nudgeTaskId,state:'active',terminal_event:null}:null;
  const data=ownerDetail(assignment);data.data.task.state=state;
  const h=harness(feedbackOptions({jget:()=>data,nudgeContext:()=>ownerNudge}));
  h.loop.setRoom('web');await settle();h.open(nudgeTaskId);await settle();
  const buttons=h.get('task-detail-content').querySelectorAll('[data-kind]');
  assert.equal(buttons.find(b=>b.dataset.kind==='nudge').disabled,['completed','failed','cancelled'].includes(state));
  buttons.find(b=>b.dataset.kind==='feedback').onclick();await settle();
  assert.match(h.get('work-notice').textContent,/comment.*does not approve or change/);
  await h.submit();assert.equal(h.sends.length,1);assert.equal(h.preparations[0].kind,'feedback');
  assert.equal(h.sends[0].target.assignment_id,assignment?.assignment_id??null);
  assert.match(h.get('work-notice').textContent,/lead received this feedback/);
});
for(const messages of [false,true])for(const nudges of [false,true])for(const feedback of [false,true])
test(`independent owner capabilities: message=${messages},nudge=${nudges},feedback=${feedback}`,async()=>{
  const h=harness(feedbackOptions({interactionContext:()=>messages?{...context,simulation:false,actions:['message']}:null,
    nudgeContext:()=>nudges?ownerNudge:null,feedbackContext:()=>feedback?ownerFeedback:null}));
  h.loop.setRoom('web');await settle();assert.equal(h.get('work-form').hidden,!messages);
  h.open(nudgeTaskId);await settle();const buttons=h.get('task-detail-content').querySelectorAll('[data-kind]');
  assert.equal(buttons.find(b=>b.dataset.kind==='feedback').disabled,!feedback);
  assert.equal(buttons.find(b=>b.dataset.kind==='nudge').disabled,!nudges);
  assert.equal(h.sends.length,0);assert.equal(h.preparations.length,0);
});
for(const change of ['body','body-reverted','room','pause','different-task','grant'])
test(`late feedback prepare never sends after ${change}`,async()=>{
  const held=deferred(),h=harness(feedbackOptions({prepareAction:()=>held.promise}));await chooseFeedback(h);
  const submitting=h.submit();await settle();
  if(change.startsWith('body')){h.get('work-body').value='Edited comment';h.get('work-body').emit('input');if(change==='body-reverted'){h.get('work-body').value='Hello';h.get('work-body').emit('input');}}
  if(change==='room')h.loop.setRoom('other');if(change==='pause')h.loop.pause();if(change==='different-task')h.open('wi_'+'f'.repeat(32));
  if(change==='grant')h.loop.invalidate(undefined,ownerFeedback.scope,'feedback',ownerFeedback.recipients[0].id);
  const {body,...metadata}=h.preparations[0];held.resolve({...metadata,semantic_sha256:'d'.repeat(64)});await submitting;
  assert.equal(h.sends.length,0);assert.equal(new ActionState(h.storage).pending.length,0);
});
for(const [label,change] of [['missing current assignment',t=>delete t.current_assignment],['terminal with active assignment',t=>{t.state='completed';t.current_assignment={assignment_id:nudgeAssignment,task_id:nudgeTaskId,state:'active',terminal_event:null};}],['unresolved',t=>{t.resolved=false;}],['historical assignment',t=>{t.state='completed';t.current_assignment={assignment_id:nudgeAssignment,task_id:nudgeTaskId,state:'completed',terminal_event:'completed'};}]])
test(`feedback refuses malformed selection: ${label}`,async()=>{
 const data=ownerDetail();change(data.data.task);const h=harness(feedbackOptions({jget:()=>data}));h.loop.setRoom('web');await settle();h.open(nudgeTaskId);await settle();
 const button=h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='feedback');assert.equal(button.disabled,true);button.onclick();assert.equal(h.preparations.length,0);
});
test('feedback recorded and lost-response reload keep original metadata; inspection never prepares or sends',async()=>{
  for(const lost of [false,true]) {
    const storage=store(),h=harness(feedbackOptions({storage,sendAction:r=>{if(lost)throw Error('lost');return receipt(r,'recorded');}}));await chooseFeedback(h);await h.submit();
    const original=new ActionState(storage).pending[0];assert.equal(original.kind,'feedback');assert.ok(!storage.getItem('plane.pending-actions.v1').includes('Hello'));
    if(!lost)assert.match(h.get('work-notice').textContent,/recorded.*delivery.*unconfirmed/);
    const newer={...ownerFeedback,release_id:'r-'+'f'.repeat(64)},restored=harness(feedbackOptions({storage,feedbackContext:()=>newer,jget:()=>{throw Error('lookup must not select task');}}));
    restored.loop.setRoom('web');await settle();assert.equal(restored.sends.length,0);assert.equal(restored.preparations.length,0);
    await restored.pendingClick(original.request_id);assert.deepEqual(restored.lookups,[original]);assert.equal(restored.sends.length,0);assert.equal(restored.preparations.length,0);
  }
});
test('feedback reallow leaves old-generation request visible and prevents inspecting it under replacement grant',async()=>{
  const storage=store(),h=harness(feedbackOptions({storage,sendAction:()=>{throw Error('lost');}}));await chooseFeedback(h);await h.submit();const original=new ActionState(storage).pending[0];
  const newer={...ownerFeedback,scope:{...ownerFeedback.scope,viewer:'replacement-grant'}},restored=harness(feedbackOptions({storage,feedbackContext:()=>newer}));
  restored.loop.setRoom('web');await settle();assert.match(restored.get('work-pending').innerHTML,/Retained request from prior access/);assert.ok(restored.get('work-pending').innerHTML.includes(original.request_id));
  await restored.pendingClick(original.request_id);assert.equal(restored.lookups.length,0);assert.equal(new ActionState(storage).pending.length,1);
});
test('feedback refusal has one independent refresh and preserves message/nudge drafts without auto-selecting task',async()=>{
  let feedbackReads=0,nudgeReads=0;const held=deferred();
  const h=harness(feedbackOptions({interactionContext:()=>({...context,simulation:false,actions:['message']}),nudgeContext:()=>{nudgeReads++;return ownerNudge;},
    feedbackContext:()=>++feedbackReads===1?ownerFeedback:held.promise}));
  h.loop.setRoom('web');await settle();h.selectRecipient('worker');h.get('work-body').value='Worker draft';h.get('work-body').emit('input');
  h.open(nudgeTaskId);await settle();h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='nudge').onclick();await settle();
  h.get('work-body').value='Nudge reason';h.get('work-body').emit('input');h.open(nudgeTaskId);await settle();h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='feedback').onclick();await settle();
  h.get('work-body').value='Feedback comment';h.get('work-body').emit('input');h.loop.invalidate(undefined,ownerFeedback.scope,'feedback',ownerFeedback.recipients[0].id);await settle();
  assert.equal(feedbackReads,2);assert.equal(nudgeReads,1);assert.equal(h.get('work-body').value,'Worker draft');assert.equal(h.recipient(),'worker');
  h.get('work-body').value='New worker draft';h.get('work-body').emit('input');held.resolve(ownerFeedback);await settle();assert.equal(h.get('work-body').value,'New worker draft');
  h.open(nudgeTaskId);await settle();h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='feedback').onclick();await settle();assert.equal(h.get('work-body').value,'Feedback comment');
  h.open(nudgeTaskId);await settle();h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='nudge').onclick();await settle();assert.equal(h.get('work-body').value,'Nudge reason');assert.equal(h.sends.length,0);
});
test('late old-manager feedback refusal cannot disable refreshed same-viewer capability',async()=>{
  let current=ownerFeedback;const h=harness(feedbackOptions({feedbackContext:()=>current}));await chooseFeedback(h);
  current={...ownerFeedback,recipients:[{id:'actor_'+'f'.repeat(32),label:'New lead',lead:true}]};h.loop.setRoom('web');await settle();
  h.loop.invalidate(undefined,ownerFeedback.scope,'feedback',ownerFeedback.recipients[0].id);h.open(nudgeTaskId);await settle();
  assert.equal(h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='feedback').disabled,false);
});
test('feedback selection owns snapshots of context and current assignment, not transport response objects',async()=>{
  const capability=structuredClone(ownerFeedback),assignment={assignment_id:nudgeAssignment,task_id:nudgeTaskId,state:'active',terminal_event:null};
  const data=ownerDetail(assignment),originalTarget={recipient:capability.recipients[0].id,task_id:nudgeTaskId,assignment_id:nudgeAssignment,release_id:capability.release_id};
  const h=harness(feedbackOptions({feedbackContext:()=>capability,jget:()=>data}));
  h.loop.setRoom('web');await settle();h.open(nudgeTaskId);await settle();
  capability.scope.viewer='changed-outside-controller';capability.recipients[0].id='actor_'+'f'.repeat(32);
  capability.release_id='r-'+'f'.repeat(64);capability.actions[0]='nudge';
  data.data.task.task_id='wi_'+'f'.repeat(32);data.data.task.state='completed';
  assignment.assignment_id='asg_'+'f'.repeat(32);assignment.terminal_event='completed';
  h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='feedback').onclick();await settle();await h.submit();
  assert.equal(h.sends.length,1);assert.deepEqual(h.sends[0].target,originalTarget);
  assert.deepEqual(h.sends[0].scope,ownerFeedback.scope);assert.equal(h.sends[0].kind,'feedback');
});
test('nudge and feedback capability refreshes have independent generations and never replace the message draft',async()=>{
  const feedback=deferred(),nudge=deferred();let feedbackReads=0,nudgeReads=0;
  const h=harness(feedbackOptions({interactionContext:()=>({...context,simulation:false,actions:['message']}),
    feedbackContext:()=>++feedbackReads===1?ownerFeedback:feedback.promise,nudgeContext:()=>++nudgeReads===1?ownerNudge:nudge.promise}));
  h.loop.setRoom('web');await settle();h.get('work-body').value='Independent message draft';h.get('work-body').emit('input');
  h.loop.invalidate(undefined,ownerFeedback.scope,'feedback',ownerFeedback.recipients[0].id);
  h.loop.invalidate(undefined,ownerNudge.scope,'nudge',ownerNudge.recipients[0].id);await settle();
  assert.equal(feedbackReads,2);assert.equal(nudgeReads,2);nudge.resolve(ownerNudge);await settle();h.open(nudgeTaskId);await settle();
  let buttons=h.get('task-detail-content').querySelectorAll('[data-kind]');
  assert.equal(buttons.find(b=>b.dataset.kind==='feedback').disabled,true);assert.equal(buttons.find(b=>b.dataset.kind==='nudge').disabled,false);
  assert.match(h.get('task-action-note').textContent,/Checking task feedback access/);
  feedback.resolve(ownerFeedback);await settle();buttons=h.get('task-detail-content').querySelectorAll('[data-kind]');
  assert.equal(buttons.find(b=>b.dataset.kind==='feedback').disabled,false);assert.equal(h.get('work-body').value,'Independent message draft');
  assert.doesNotMatch(h.get('task-action-note').textContent,/Checking task feedback access/);
  assert.equal(h.preparations.length,0);assert.equal(h.sends.length,0);
});
for(const loss of ['room','pause'])
test(`late feedback capability refresh cannot restore access after ${loss}`,async()=>{
  const held=deferred();let reads=0;
  const h=harness(feedbackOptions({feedbackContext:()=>++reads===1?ownerFeedback:held.promise}));await chooseFeedback(h);
  h.loop.invalidate(undefined,ownerFeedback.scope,'feedback',ownerFeedback.recipients[0].id);await settle();assert.equal(reads,2);
  if(loss==='room')h.loop.setRoom('all');else h.loop.pause();
  held.resolve(ownerFeedback);await settle();h.open(nudgeTaskId);await settle();
  assert.equal(h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='feedback').disabled,true);
  assert.equal(h.get('work-form').hidden,true);assert.equal(h.sends.length,0);assert.equal(h.preparations.length,0);
});

const inspectedWorker = { uid: 'actor_' + '2'.repeat(32), alias: 'bot:web/subteam/worker',
  fleet: 'web/subteam', fleet_uid: 'fleet_' + '3'.repeat(32), provisional: false, current: true };
const inspectionContext = { ...context, simulation: false, room: inspectedWorker.fleet,
  scope: { ...context.scope, fleet: inspectedWorker.fleet }, actions: ['message'],
  recipients: [{ id: 'actor_' + '1'.repeat(32), label: 'Worker', lead: true },
    { id: inspectedWorker.uid, label: 'Worker' }] };

test('bot selection uses the exact admitted UID and room, keeps recipient drafts and never calls transport', async () => {
  let contextReads = 0;
  const opened = [];
  const h = harness({ interactionContext: () => { contextReads++; return inspectionContext; },
    onMessageRecipientActivate:value=>opened.push(value) });
  h.loop.setRoom(inspectedWorker.fleet); await settle();
  h.loop.setView('tasks');
  const lead = { ...inspectedWorker, uid: inspectionContext.recipients[0].id, alias: 'bot:web/subteam/lead' };
  h.get('work-body').value = 'Draft for the lead'; h.get('work-body').emit('input');
  assert.equal(h.loop.selectMessageRecipient(inspectedWorker), true);
  assert.equal(h.get('work-composer-content').hidden, false);
  assert.equal(h.recipient(), inspectedWorker.uid);
  assert.equal(h.get('work-body').value, '');
  h.get('work-body').value = 'Draft for this worker'; h.get('work-body').emit('input');
  assert.equal(h.loop.selectMessageRecipient(lead), true);
  assert.equal(h.get('work-body').value, 'Draft for the lead');
  assert.equal(h.loop.selectMessageRecipient(inspectedWorker), true);
  assert.equal(h.get('work-body').value, 'Draft for this worker');
  assert.equal(h.document.activeElement, h.get('work-body'));
  assert.equal(contextReads, 1); assert.deepEqual(h.sends, []); assert.deepEqual(h.lookups, []); assert.deepEqual(h.preparations, []);
  assert.deepEqual(opened.map(p=>p.id), [inspectedWorker.uid,lead.uid,inspectedWorker.uid]);
  for (const activation of opened) assert.deepEqual(activation.scope, inspectionContext.scope);
});

for (const patch of [{ uid: 'actor_' + '9'.repeat(32) }, { fleet: 'other/team' },
  { provisional: true }, { current: false }, { uid: 'Worker' }, { fleet_uid: '' }])
test(`bot selection refuses unavailable identity ${JSON.stringify(patch)} without lead fallback`, async () => {
  const h = harness({ interactionContext: () => inspectionContext }); h.loop.setRoom(inspectedWorker.fleet); await settle();
  h.get('work-body').value = 'Keep this draft'; h.get('work-body').emit('input');
  const previous = h.recipient();
  assert.equal(h.loop.canSelectMessageRecipient({ ...inspectedWorker, ...patch }), false);
  assert.equal(h.loop.selectMessageRecipient({ ...inspectedWorker, ...patch }), false);
  assert.equal(h.recipient(), previous); assert.equal(h.get('work-body').value, 'Keep this draft');
  assert.deepEqual(h.sends, []); assert.deepEqual(h.lookups, []); assert.deepEqual(h.preparations, []);
});

test('unavailable inspection selection is never queued when later authority arrives; revocation refuses selection', async () => {
  const waiting = deferred(); let reads = 0;
  const h = harness({ interactionContext: () => { reads++; return waiting.promise; } });
  h.loop.setRoom(inspectedWorker.fleet); await settle();
  assert.equal(h.loop.selectMessageRecipient(inspectedWorker), false);
  waiting.resolve(inspectionContext); await settle();
  assert.equal(h.recipient(), inspectionContext.recipients[0].id);
  h.loop.invalidate(undefined, inspectionContext.scope, 'message', inspectedWorker.uid);
  assert.equal(h.loop.selectMessageRecipient(inspectedWorker), false);
  assert.equal(reads, 1); assert.deepEqual(h.sends, []);
  const readonly = harness({ interactionContext: () => null }); readonly.loop.setRoom(inspectedWorker.fleet); await settle();
  assert.equal(readonly.loop.selectMessageRecipient(inspectedWorker), false);
});

test('bot selection preserves pending recipient UUIDs without receipt lookup or resend', async () => {
  const storage = store(); const state = new ActionState(storage);
  state.begin(inspectionContext, 'message', { recipient: inspectedWorker.uid, task_id: null }, 'Already submitted', 'original-worker-request');
  const h = harness({ storage, interactionContext: () => inspectionContext }); h.loop.setRoom(inspectedWorker.fleet); await settle();
  assert.equal(h.loop.selectMessageRecipient(inspectedWorker), true);
  assert.equal(h.get('work-send').disabled, true);
  assert.equal(new ActionState(storage).pending[0].request_id, 'original-worker-request');
  assert.deepEqual(h.sends, []); assert.deepEqual(h.lookups, []);
});

test('selecting an inspected bot resets task composition and fences a pending preparation', async () => {
  const prepare = deferred();
  const worker = { ...inspectedWorker, fleet: 'web', alias: 'bot:web/worker' };
  const message = { ...inspectionContext, room: 'web', scope: { ...inspectionContext.scope, fleet: 'web' } };
  const h = harness(nudgeOptions({ interactionContext: () => message, prepareAction: () => prepare.promise }));
  await chooseNudge(h); const submitting = h.submit(); await settle();
  assert.equal(h.preparations.length, 1); assert.equal(h.sends.length, 0);
  assert.equal(h.loop.selectMessageRecipient(worker), true);
  assert.equal(h.get('work-task').textContent, ''); assert.equal(h.get('work-label').textContent, 'Message');
  assert.equal(h.recipient(), worker.uid); assert.equal(h.get('work-body').value, '');
  const { body, ...metadata } = h.preparations[0]; prepare.resolve({ ...metadata, semantic_sha256: 'd'.repeat(64) });
  await submitting;
  assert.equal(h.sends.length, 0); assert.equal(new ActionState(h.storage).pending.length, 0);
  assert.match(h.get('work-notice').textContent, /Task nudge was not sent\. Your reason is kept/);
  h.open(nudgeTaskId); await settle();
  h.get('task-detail-content').querySelectorAll('[data-kind]').find(b => b.dataset.kind === 'nudge').onclick();
  assert.equal(h.get('work-body').value, 'Hello');
});


test('late delivery for the prior recipient keeps the newly selected bot draft', async () => {
  const sent = deferred();
  const h = harness({ interactionContext: () => inspectionContext, sendAction: () => sent.promise });
  h.loop.setRoom(inspectedWorker.fleet); await settle();
  const submitting = h.submit(); await settle(); assert.equal(h.sends.length, 1);
  assert.equal(h.loop.selectMessageRecipient(inspectedWorker), true);
  h.get('work-body').value = 'New worker draft'; h.get('work-body').emit('input');
  sent.resolve(receipt(h.sends[0])); await submitting;
  assert.equal(h.recipient(), inspectedWorker.uid);
  assert.equal(h.get('work-body').value, 'New worker draft');
  assert.equal(h.sends.length, 1); assert.deepEqual(h.lookups, []);
});

// Channel reads run app.js's own threadArticle and machineryBlock, so the
// message and disclosure markup the controller selects on is production's: a
// rename there fails these tests. Only the leaf formatters are stubbed. Reads
// never ask the action transport to prepare or send.
const appSource = await readFile(new URL('../claudlobby/plane/ui/app.js', import.meta.url), 'utf8');
function appSlice(start, end) {
  const from = appSource.indexOf(start), to = appSource.indexOf(end, from);
  assert.ok(from >= 0 && to > from, `app.js no longer contains ${start} before ${end}`);
  return appSource.slice(from, to);
}
const conversationRead = (...threads) => ({ state: 'ok', data: { threads } });
const conversationThread = (id = 'task-a', messages = ['first'], extra = {}) => ({
  key: id, work_item_id: id, latest_seq: messages.length, task_events: [],
  messages: messages.map(msg_id => ({msg_id, body: msg_id, message_class: 'chat', sender_short: 'lead', recipient_short: 'owner'})), ...extra,
});
// The shared double keeps innerHTML flat; a rendered card needs its nesting.
function markupElement(ui) {
  const root = new ui.Element();
  Object.defineProperty(root, 'innerHTML', { get() { return this.html || ''; }, set(html) {
    this.html = html; this.children = [];
    const open = [this];
    for (const [, close, tag, attributes] of html.matchAll(/<(\/?)([a-z][\w-]*)\b([^>]*)>/g)) {
      if (close) { open.pop(); continue; }
      const dataset = {};
      for (const data of attributes.matchAll(/data-([\w-]+)="([^"]*)"/g))
        dataset[data[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = data[2];
      const child = new ui.Element('', dataset);
      child.tagName = tag.toUpperCase(); child.className = attributes.match(/\bclass="([^"]*)"/)?.[1] || '';
      open.at(-1).append(child); open.push(child);
    }
  } });
  return root;
}
function conversationRenderer(thread, ui) {
  if (!ui.threadArticle) {
    const bindings = { document: { createElement: () => markupElement(ui) }, currentFleet: 'web', conversationTaskLink,
      esc: value => String(value ?? ''), permissionDecisionLine: () => null, ago: () => '', clip: text => text, latestTx: () => null, nudgeReason: () => null,
      deliveryLine: () => '', bodyBlock: message => `<div class="body">${message.body}</div>`,
      CLASS_TAGS: new Set(), THREAD_TERMINAL_STATUS: {} };
    runInNewContext(appSlice('function roomAddress(', 'function focusedThreads(') + appSlice('function machineryBlock(', '// Keyed render:'), bindings);
    ui.threadArticle = bindings.threadArticle;
  }
  return ui.threadArticle(thread, false);
}
// Located by structure, not by the controller's selectors.
const nodesIn = (root, match) => root.children.flatMap(child => [...(match(child) ? [child] : []), ...nodesIn(child, match)]);
const messagesIn = article => nodesIn(article, node => 'msgId' in node.dataset);
const disclosuresIn = article => nodesIn(article, node => node.tagName === 'DETAILS');
// A Selection double with one Range: its endpoints and the nodes it spans.
const selectionOver = (anchorNode, focusNode, ...spanned) => ({ isCollapsed: false, anchorNode, focusNode, rangeCount: 1,
  getRangeAt: () => ({ collapsed: false, intersectsNode: node => spanned.some(root => root === node || root.contains(node) || node.contains(root)) }) });
async function conversationHarness(options = {}) {
  const reads = [];
  const h = harness({renderThread:conversationRenderer, jget(url) { reads.push(url); return canonicalDetail(url.includes('task-b') ? 'task-b' : 'task-a'); }, ...options});
  h.loop.setRoom('web'); await settle(); h.update(conversationRead(conversationThread())); h.open(); await settle();
  return {...h, reads};
}
test('same-task recent replies update only conversation, retaining disclosures and frozen action selection', async () => {
  const h = await conversationHarness(), content = h.get('task-detail-content'), snapshot = content.innerHTML;
  const first = h.get('task-reports').children[0];
  assert.equal(messagesIn(first).length, 1); assert.equal(disclosuresIn(first).length, 1); disclosuresIn(first)[0].open = true;
  h.selectRecipient('worker');
  h.get('work-body').value = 'Unsent worker draft'; h.get('work-body').emit('input');
  h.update(conversationRead(conversationThread('task-a', ['first', 'reply']), conversationThread('task-b', ['foreign'])),
    {state:'ok',data:{tasks:[{task_id:'task-a',fleet:'web',state:'active',current_assignment:{assignment_id:'new'}}]}});
  const article = h.get('task-reports').children[0];
  assert.deepEqual(messagesIn(article).map(message => message.dataset.msgId), ['first', 'reply']);
  assert.deepEqual(disclosuresIn(article).map(disclosure => disclosure.open), [true, false]);
  assert.equal(content.innerHTML, snapshot); assert.equal(h.reads.length, 1);
  assert.equal(h.recipient(), 'worker'); assert.equal(h.get('work-body').value, 'Unsent worker draft');
  content.querySelectorAll('[data-kind]')[0].onclick();
  h.get('work-body').value = 'Task comment'; await h.get('work-form').onsubmit({preventDefault(){}});
  assert.equal(h.sends[0].target.task_id, 'task-a'); assert.equal(h.sends[0].kind, 'feedback');
  assert.equal(h.preparations.length, 0); assert.equal(h.lookups.length, 0);
});
test('unchanged conversation nodes remain and receipt-only evidence updates without a new read', async () => {
  const h = await conversationHarness(), first = h.get('task-reports').children[0];
  h.update(conversationRead(conversationThread())); assert.equal(h.get('task-reports').children[0], first);
  h.update(conversationRead(conversationThread('task-a', ['first'], {delivery:'received'})));
  assert.notEqual(h.get('task-reports').children[0], first); assert.equal(h.reads.length, 1);
  assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
});
test('a changed message viewer redraws the task conversation, which names that viewer You', async () => {
  let viewer = 'actor_'+'a'.repeat(32), drawn = 0;
  const h = await conversationHarness({interactionContext: () => ({...context, viewer_actor_uid:viewer}),
    renderThread: (thread, ui) => { drawn++; return conversationRenderer(thread, ui); }});
  const first = h.get('task-reports').children[0], before = drawn;
  assert.equal(h.loop.messageHistoryContext().viewerActorUid, viewer);
  h.update(conversationRead(conversationThread())); assert.equal(h.get('task-reports').children[0], first);
  viewer = 'actor_'+'b'.repeat(32);
  h.loop.setRoom('web', {keepDetail:true}); await settle();
  assert.equal(h.loop.messageHistoryContext().viewerActorUid, viewer);
  h.update(conversationRead(conversationThread()));
  assert.notEqual(h.get('task-reports').children[0], first, 'the same records are redrawn for the new viewer');
  assert.ok(drawn > before);
});
test('conversation focus or text selection defers updates until explicit opt-in without replacing the task', async () => {
  // 'spanning' is select-all in the dialog: both endpoints lie outside the region.
  for (const interaction of ['focus', 'selection', 'spanning']) {
    const h = await conversationHarness(), reports = h.get('task-reports'), first = reports.children[0];
    const content = h.get('task-detail-content'), control = disclosuresIn(first)[0].children[0];
    const selection = interaction === 'selection' ? selectionOver(control, control, control)
      : interaction === 'spanning' ? selectionOver(content, content, content) : null;
    if (interaction === 'focus') control.focus(); else h.document.selection = selection;
    const focused = h.document.activeElement;
    h.update(conversationRead(conversationThread('task-a', ['first', 'reply'])));
    assert.equal(reports.children[0], first); assert.equal(h.get('task-conversation-update').hidden, false);
    assert.equal(h.document.activeElement, focused); assert.equal(h.document.selection, selection);
    h.get('task-conversation-update').onclick();
    assert.equal(messagesIn(reports.children[0]).length, 2); assert.equal(h.get('task-conversation-update').hidden, true);
    assert.equal(h.document.activeElement, reports); assert.equal(h.reads.length, 1);
    // Focus left on the region by that opt-in must not defer every later update.
    h.document.selection = null;
    h.update(conversationRead(conversationThread('task-a', ['first', 'reply', 'third'])));
    assert.equal(messagesIn(reports.children[0]).length, 3); assert.equal(h.get('task-conversation-update').hidden, true);
    assert.equal(h.document.activeElement, reports);
    assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
  }
});
test('hiding a focused update button keeps focus on the conversation region without taking it from elsewhere', async () => {
  for (const outcome of ['updated', 'reverted', 'elsewhere']) {
    const h = await conversationHarness(), reports = h.get('task-reports'), button = h.get('task-conversation-update');
    const control = disclosuresIn(reports.children[0])[0].children[0], close = h.get('task-detail-close');
    h.document.selection = selectionOver(control, control, control);
    h.update(conversationRead(conversationThread('task-a', ['first', 'reply']))); assert.equal(button.hidden, false);
    if (outcome === 'elsewhere') close.focus(); else button.focus();
    h.document.selection = null;
    h.update(conversationRead(conversationThread('task-a', outcome === 'updated' ? ['first', 'reply', 'third'] : ['first'])));
    assert.equal(button.hidden, true); assert.equal(messagesIn(reports.children[0]).length, outcome === 'updated' ? 3 : 1);
    assert.equal(h.document.activeElement, outcome === 'elsewhere' ? close : reports);
    assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
  }
});
test('the real stream source callback clears an open conversation through the channel-only door and keeps the board', async () => {
  const h = harness({renderThread:conversationRenderer, jget() { return {state:'unavailable',remediation:'Unsupported detail route'}; }});
  h.loop.setRoom('web'); await settle(); h.update(conversationRead(conversationThread())); h.open(); await settle();
  assert.match(h.get('task-detail-content').innerHTML, /limited board snapshot/);
  assert.equal(messagesIn(h.get('task-reports').children[0]).length, 1);
  // app.js's own openStream, wired to this controller; only its panels are stubbed.
  const listeners = new Map(), cleared = [];
  const bindings = { createEventSource: () => ({ addEventListener: (name, listener) => listeners.set(name, listener) }),
    workLoop: h.loop, $: id => h.get(id), renderSummary() {}, renderHeader: value => cleared.push(value),
    renderHostFacts: value => cleared.push(value), invalidateOverview() {cleared.push(null,null);}, resetAgentPresence(){}, clearTaskHistory(){}, sessionPaused:false, renderChannel() {}, pushDebugRow() {}, scheduleRefresh() {}, generation: 0 };
  runInNewContext(appSlice('function openStream() {', '$("debug-toggle")'), bindings); bindings.openStream();
  listeners.get('source')({ data: JSON.stringify({state:'unreadable',remediation:'Source access unavailable'}) });
  assert.deepEqual(cleared, [null, null]);
  assert.equal(h.get('task-reports').children.length, 0); assert.match(h.get('task-reports').innerHTML, /Source access unavailable/);
  h.get('task-detail-refresh').onclick(); await settle();
  assert.match(h.get('task-detail-content').innerHTML, /limited board snapshot/);
  assert.match(h.get('task-reports').innerHTML, /Source access unavailable/);
});
test('a refresh started before stream source loss cannot restore the cleared conversation on public or owner reads', async () => {
  for (const guarded of [false, true]) {
    const h = await conversationHarness({protected: guarded}), reports = h.get('task-reports');
    // app.js's own refreshBoards, coalescing, safety timer and stream callback; reads and timers are held here.
    const requests = [], timers = [], listeners = new Map(), painted = [];
    const bindings = { activityRecovery:null, agentDirectoryVisible:()=>false,resetAgentPresence(){}, fleetsSeen: true, workLoop: h.loop, $: id => h.get(id), esc:String,
      jget(url) { const request = deferred(); requests.push({ url, ...request }); return request.promise; },
      setTimeout(callback, delay) { timers.push({ callback, delay }); return timers.length; }, clearTimeout() {},
      createEventSource: () => ({ addEventListener: (name, listener) => listeners.set(name, listener) }),
      channelUrl: () => '/api/channel', fleetQuery: () => '', syncWorkRoom: () => false, adoptFleets() {},
      renderChannel: value => painted.push(value), renderTasks() {}, acceptTaskPoll(v){return v;}, clearTaskHistory(){}, renderFleet() {}, renderSummary() {}, renderHeader() {},
      renderHostFacts() {}, renderFleetTabs() {}, renderOverview() {}, renderState() {}, pushDebugRow() {} };
    runInNewContext(appSlice('let refreshTimer = null;', '$("debug-toggle")'), bindings); bindings.openStream();
    const board = {state:'ok',data:{tasks:[{task_id:'task-a',fleet:'web',title:'task-a'}]}};
    const answer = async channel => {
      for (const request of requests.splice(0))
        request.resolve(request.url === '/api/channel' ? channel : request.url === '/api/tasks' ? board : {state:'ok',data:{}});
      await settle(); await settle();
    };
    const stale = bindings.refreshBoards(); assert.equal(requests.length, 5);
    listeners.get('source')({ data: JSON.stringify({state:'unreadable',remediation:'Source access unavailable'}) });
    assert.equal(reports.children.length, 0); assert.match(reports.innerHTML, /Source access unavailable/);
    await answer(conversationRead(conversationThread('task-a', ['first', 'older']))); await stale;
    assert.deepEqual(painted.map(env=>env.state), ["unreadable"]); assert.equal(reports.children.length, 0); assert.match(reports.innerHTML, /Source access unavailable/);
    // The retired read is replaced through the existing coalesced refetch, which re-arms the safety timer.
    assert.equal(timers.filter(timer => timer.delay===400).length,1);
    timers.find(timer=>timer.delay===400).callback(); assert.equal(requests.length, 5);
    await answer(conversationRead(conversationThread('task-a', ['first', 'recovered'])));
    assert.deepEqual(painted.map(env=>env.state), ["unreadable", "ok"]);
    assert.deepEqual(messagesIn(reports.children[0]).map(message => message.dataset.msgId), ['first', 'recovered']);
    assert.ok(timers.some(timer => timer.delay===60000),'fast board safety timer is rearmed');
    assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
  }
});
test('conversation does not disturb focus or selection in the frozen lifecycle region', async () => {
  const h = await conversationHarness(), content = h.get('task-detail-content');
  const title = h.get('task-detail-title'), selection = selectionOver(title, title, title);
  assert.ok(content.contains(title) && !h.get('task-reports').contains(title));
  h.get('task-detail-close').focus(); h.document.selection = selection;
  h.update(conversationRead(conversationThread('task-a', ['first', 'reply'])));
  assert.equal(messagesIn(h.get('task-reports').children[0]).length, 2);
  assert.equal(h.document.activeElement, h.get('task-detail-close')); assert.equal(h.document.selection, selection);
});
test('source loss clears conversation immediately and a retained update button cannot revive old room or session text', async () => {
  for (const change of ['room', 'session', 'close']) {
    const h = await conversationHarness(), reports = h.get('task-reports');
    disclosuresIn(reports.children[0])[0].children[0].focus();
    h.update(conversationRead(conversationThread('task-a', ['first', 'reply'])));
    const staleButton = h.get('task-conversation-update'); assert.equal(staleButton.hidden, false);
    h.update({state:'denied',remediation:'Source access unavailable'});
    assert.equal(reports.children.length, 0); assert.match(reports.innerHTML, /Source access unavailable/);
    // Focus moves off the cleared message onto the region now holding only the state.
    assert.equal(staleButton.hidden, true); assert.equal(h.document.activeElement, reports);
    if (change === 'room') h.loop.setRoom('other');
    else if (change === 'session') h.loop.pause(); else h.get('task-detail-close').onclick();
    staleButton.onclick(); await settle();
    assert.equal(h.get('task-detail-content').innerHTML, '');
    assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
  }
});
test('a superseded task update button cannot update a newly selected opaque task', async () => {
  const h = await conversationHarness(), reports = h.get('task-reports'); reports.children[0].focus();
  h.update(conversationRead(conversationThread('task-a', ['first','reply']), conversationThread('task-b', ['other'])));
  const staleButton = h.get('task-conversation-update'); h.open('task-b'); await settle();
  assert.equal(h.get('task-reports').children[0].dataset.key, 'task-b');
  staleButton.onclick(); assert.equal(h.get('task-reports').children[0].dataset.key, 'task-b');
  assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
});
test('recent conversation updates cannot advance the prepared feedback assignment or release', async () => {
  const assignment = {assignment_id:nudgeAssignment,task_id:nudgeTaskId,state:'active',terminal_event:null};
  let detailReads = 0;
  const h = harness(feedbackOptions({renderThread:conversationRenderer,jget(){detailReads++;return ownerDetail(assignment);}}));
  h.loop.setRoom('web'); await settle(); h.update(conversationRead(conversationThread(nudgeTaskId))); h.open(nudgeTaskId); await settle();
  const changed = ownerDetail({...assignment,assignment_id:'asg_'+'f'.repeat(32)}).data.task;
  h.update(conversationRead(conversationThread(nudgeTaskId,['first','reply'])),{state:'ok',data:{tasks:[changed]}});
  assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
  h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='feedback').onclick(); await settle();
  await h.submit();
  assert.equal(detailReads, 1); assert.equal(h.preparations.length, 1);
  assert.equal(h.preparations[0].target.assignment_id, nudgeAssignment);
  assert.equal(h.preparations[0].target.release_id, ownerFeedback.release_id);
  assert.equal(h.sends[0].target.assignment_id, nudgeAssignment);
});

for (const source of ['', 'north']) test(`production ${source ? 'connected' : 'direct'} roster selects the exact bot in the message composer`, async () => {
  const worker = source ? { ...inspectedWorker, uid: source + '::' + inspectedWorker.uid,
    alias: source + '::' + inspectedWorker.alias, fleet: source + ' / ' + inspectedWorker.fleet,
    fleet_uid: source + '::' + inspectedWorker.fleet_uid } : inspectedWorker;
  const capability = source ? { ...inspectionContext, room: worker.fleet,
    scope: { ...inspectionContext.scope, fleet: worker.fleet, host: source + '::host_' + 'a'.repeat(32) },
    recipients: inspectionContext.recipients.map(recipient => ({ ...recipient, id: source + '::' + recipient.id })) } : inspectionContext;
  const app = await readFile(new URL('../claudlobby/plane/ui/app.js', import.meta.url), 'utf8');
  const adopt = app.slice(app.indexOf('function adoptFleets('), app.indexOf('function fleetQuery('));
  const roster = app.slice(app.indexOf('function railRow('), app.indexOf('// The header in the operator'));
  const recipient = app.slice(app.indexOf('function equipmentRecipient()'), app.indexOf('function refreshEquipmentAction()'));
  // Minimal sanitized actual owner-browser response shapes: fleets has uid;
  // overview must carry that same uid when it replaces the initial dimension.
  // Server regression verifies both actual endpoint projections against SQLite.
  const fleet = { alias: worker.fleet, uid: worker.fleet_uid, bots: 2, provisional: 0 };
  const dimension = { state: 'ok', data: { fleets: [fleet], default: fleet.alias } };
  const overview = { state: 'ok', data: { fleets: [{ ...fleet, open: 0, attention: 0 }], default: fleet.alias } };
  let contextReads = 0;
  const h = harness({ interactionContext: () => { contextReads++; return capability; } });
  h.loop.setRoom(fleet.alias); await settle();
  const rail = new h.Element('fleet');
  const bindings = { document: h.document, $: id => h.get(id), fleets: [], fleetsSeen: false, currentFleet: null,
    currentView: 'channel', sessionPaused: false, sessionEpoch: 1, rosterIdentities: new Map(), rosterGeneration: 0,
    equipmentAlias: null, equipmentSelection: null, equipmentFocus: null,
    inventoryAliases: new Set([worker.alias]), renderState: () => false,
    workLoop: h.loop, activeRoom: () => fleet.alias,
    refreshEquipmentAction() {}, esc: value => String(value), ago: () => '', loadPick: () => null };
  runInNewContext(`${adopt}
${roster}
${recipient}`, bindings);
  bindings.adoptFleets(dimension); bindings.adoptFleets(overview);
  bindings.renderFleet({ state: 'ok', data: { identities: [{ ...worker, kind: 'actor', short: 'Worker' }] } });
  assert.equal(rail.querySelectorAll('[data-bot-inspect]')[0].dataset.botInspect, worker.uid);
  bindings.equipmentSelection = bindings.rosterIdentities.get(worker.uid); bindings.equipmentAlias = worker.alias;
  const identity = bindings.equipmentRecipient();
  assert.equal(identity.fleet_uid, fleet.uid);
  assert.equal(h.loop.canSelectMessageRecipient(identity), true);
  let message = rail.querySelectorAll('[data-bot-message]')[0];
  assert.equal(message.disabled, false);
  h.get('work-loop').scrollIntoView = () => {};
  message.emit('click');
  assert.equal(h.recipient(), worker.uid); assert.equal(contextReads, 1);
  if (source) {
    // The other computer can expose the same raw actor and fleet IDs.
    const twin = { ...identity, uid: identity.uid.replace('north::', 'south::'),
      fleet_uid: identity.fleet_uid.replace('north::', 'south::'), fleet: identity.fleet.replace('north / ', 'south / ') };
    for (const candidate of [twin, { ...identity, fleet_uid: inspectedWorker.fleet_uid },
      { ...identity, fleet_uid: twin.fleet_uid }, { ...identity, provisional: true }, { ...identity, current: false }])
      assert.equal(h.loop.canSelectMessageRecipient(candidate), false);
    h.get('work-body').value = 'Keep connected draft'; h.get('work-body').emit('input');
    message.focus();
    bindings.renderFleet({ state: 'ok', data: { identities: [{ ...worker, kind: 'actor', short: 'Worker' }] } });
    message = rail.querySelectorAll('[data-bot-message]')[0];
    assert.equal(h.document.activeElement, message);
    bindings.sessionEpoch++; message.emit('click');
    assert.equal(h.get('work-body').value, 'Keep connected draft');
    h.loop.invalidate(undefined, capability.scope, 'message', worker.uid);
    bindings.refreshRosterActions(); assert.equal(message.disabled, true);
    message.emit('click'); assert.equal(h.get('work-form').hidden, true);
  }
  assert.equal(contextReads, 1);
  assert.deepEqual(h.sends, []); assert.deepEqual(h.preparations, []); assert.deepEqual(h.lookups, []);
});

// Bounded-lineage diagnostics concern the room window, never this selected task.
const lineageRead = (unresolved_threads, ...threads) => ({state:'ok',data:{threads,
  lineage:{max_hops:32,max_ancestor_lookups:1000,ancestor_lookups:14,unresolved_threads,reasons:['<private technical reason>']}}});
test('room lineage notice is honest with an empty selected conversation and never a failed load', async () => {
  const h = await conversationHarness(); h.update(lineageRead(2, conversationThread('task-b')));
  const note = h.get('task-lineage-note'), reports = h.get('task-reports');
  assert.equal(note.hidden, false); assert.match(note.textContent, /recent replies in this team/);
  assert.match(note.textContent, /Task conversations may be incomplete/); assert.doesNotMatch(note.textContent, /task-a|2|1000|32|private technical|<|failed|unavailable/);
  assert.match(reports.innerHTML, /No linked conversation/); assert.doesNotMatch(reports.innerHTML, /failed|unavailable/);
  assert.equal(h.get('task-detail-refresh').hidden, false); assert.equal(h.reads.length, 1);
  assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
});
test('absent or invalid lineage diagnostics stay compatible and a resolved window removes the notice', async () => {
  const h = await conversationHarness(), reports = h.get('task-reports'), first = reports.children[0], note = h.get('task-lineage-note');
  assert.equal(note.hidden, true);
  h.update(lineageRead(1,conversationThread())); assert.equal(note.hidden, false); assert.equal(reports.children[0], first);
  for (const count of [0,-1,'1',null,1.5,Number.MAX_SAFE_INTEGER+1]) {
    h.update(lineageRead(count,conversationThread())); assert.equal(note.hidden, true); assert.equal(note.textContent, '');
  }
  h.update(lineageRead(3,conversationThread())); assert.equal(note.hidden, false);
  h.update(conversationRead(conversationThread())); assert.equal(note.hidden, true); assert.equal(note.textContent, '');
  assert.equal(reports.children[0], first); assert.equal(h.reads.length, 1);
});
test('notice-only updates preserve conversation focus, expanded disclosures and message draft until explicit update', async () => {
  const h = await conversationHarness(), reports = h.get('task-reports'), first = reports.children[0], note = h.get('task-lineage-note');
  const disclosure = disclosuresIn(first)[0], control = disclosure.children[0]; disclosure.open = true; control.focus();
  h.selectRecipient('worker'); h.get('work-body').value = 'Keep this draft'; h.get('work-body').emit('input');
  control.focus(); h.update(lineageRead(4,conversationThread()));
  assert.equal(note.hidden, true); assert.equal(h.get('task-conversation-update').hidden, false);
  assert.equal(h.document.activeElement, control); assert.equal(reports.children[0], first); assert.equal(disclosure.open, true);
  h.get('task-conversation-update').onclick(); assert.equal(note.hidden, false); assert.equal(reports.children[0], first);
  assert.equal(disclosure.open, true); assert.equal(h.document.activeElement, reports);
  assert.equal(h.recipient(), 'worker'); assert.equal(h.get('work-body').value, 'Keep this draft');
  assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
});
test('selected lineage text defers notice removal and conversation changes together', async () => {
  const h = await conversationHarness(), reports = h.get('task-reports'), note = h.get('task-lineage-note');
  h.update(lineageRead(1,conversationThread())); const original = reports.children[0];
  const selection = selectionOver(note,note,note); h.document.selection = selection;
  h.update(lineageRead(0,conversationThread('task-a',['first','reply'])));
  assert.equal(note.hidden, false); assert.equal(reports.children[0], original);
  assert.equal(h.document.selection, selection); assert.equal(h.get('task-conversation-update').hidden, false);
  h.get('task-conversation-update').onclick(); assert.equal(note.hidden, true); assert.equal(note.textContent, '');
  assert.equal(messagesIn(reports.children[0]).length, 2); assert.equal(h.document.activeElement, reports);
  assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
});
test('room diagnostic changes do not re-render or interrupt when visible notice and conversation are unchanged', async () => {
  const h = await conversationHarness(); h.update(lineageRead(1,conversationThread()));
  const reports = h.get('task-reports'), first = reports.children[0], note = h.get('task-lineage-note'), copy = note.textContent;
  const control = disclosuresIn(first)[0].children[0]; control.focus();
  h.update(lineageRead(17,conversationThread()));
  assert.equal(note.textContent, copy); assert.equal(h.get('task-conversation-update').hidden, true);
  assert.equal(reports.children[0], first); assert.equal(h.document.activeElement, control);
});
test('source loss clears visible or deferred lineage notices and stale task/session/room handlers cannot restore them', async () => {
  for (const change of ['source','room','session','task']) {
    const h = await conversationHarness(), reports = h.get('task-reports'), note = h.get('task-lineage-note');
    h.update(lineageRead(1,conversationThread())); h.document.selection = selectionOver(note,note,note);
    h.update(lineageRead(0,conversationThread())); const stale = h.get('task-conversation-update');
    assert.equal(stale.hidden, false); assert.equal(note.hidden, false);
    if (change === 'source') {
      h.loop.updateChannel({state:'unreadable',remediation:'Source access unavailable',data:{lineage:{unresolved_threads:99}}});
      assert.equal(note.hidden, true); assert.equal(note.textContent, ''); assert.equal(stale.hidden, true);
      assert.match(reports.innerHTML, /Source access unavailable/); stale.onclick(); assert.equal(note.hidden, true);
    } else {
      if (change === 'room') h.loop.setRoom('other'); else if (change === 'session') h.loop.pause();
      else { h.document.selection = null; h.update(conversationRead(conversationThread('task-b'))); h.open('task-b'); }
      await settle(); stale.onclick();
      if (change === 'task') assert.equal(h.get('task-lineage-note').hidden, true);
      else assert.equal(h.get('task-detail-content').innerHTML, '');
    }
    assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
  }
});

test('the all-teams channel notice does not attribute room diagnostics to the selected task team', async () => {
  const h = await conversationHarness(); h.loop.setRoom(null); await settle();
  h.update(lineageRead(1,conversationThread())); h.open(); await settle();
  assert.match(h.get('task-lineage-note').textContent, /recent replies across teams/);
  assert.doesNotMatch(h.get('task-lineage-note').textContent, /in this team|task-a|web|channel window/);
  assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
});

for (const kind of ['nudge','feedback']) test(`connected qualified ${kind} uses the canonical selected-task composer and retains detail across source action refresh`,async()=>{
 const source='computer-1',room=source+' / web',id=source+'::'+nudgeTaskId;
 const capability={...ownerNudge,room,actions:[kind],scope:{...ownerNudge.scope,fleet:room},recipients:ownerNudge.recipients.map(r=>({...r,id:source+'::'+r.id}))};
 const detail=ownerDetail();detail.data.task={...detail.data.task,task_id:id,fleet:room};
 const h=harness({interactionContext:()=>null,[kind+'Context']:()=>capability,roomLabel:value=>value===room?'Computer 1 / web':value,protected:true,jget:()=>detail,crypto:{randomUUID:()=> '11111111-1111-4111-8111-111111111111'}});
 h.loop.setRoom(room);await settle();h.open(id,room);await settle();
 assert.match(h.get('task-detail-content').innerHTML,/Computer 1 \/ web/);
 const button=h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind===kind);assert.equal(button.disabled,false);button.onclick();await settle();
 await h.submit();assert.equal(h.preparations.length,1);assert.equal(h.sends.length,1);assert.equal(h.sends[0].target.task_id,id);assert.equal(h.sends[0].target.assignment_id,null);
 h.open(id,room);await settle();h.loop.refreshActions('computer-2');assert.equal(h.get('task-detail').open,true);
 h.loop.refreshActions(source);await settle();assert.equal(h.get('task-detail').open,true);assert.match(h.get('task-detail-content').innerHTML,/Complete canonical body/);
});

test('composer and recoverable pending labels show the readable team while retaining the stable routing scope',async()=>{
  const room='c-abcdefghijklmnopqrstuvwxy / web',label='Computer 1 / web';
  const capability={...context,room,scope:{...context.scope,fleet:room}};
  const state=new ActionState(store()),request=state.begin(capability,'message',{recipient:'lead',task_id:null},'Private draft','original-uuid');
  const storage={getItem:()=>JSON.stringify([state.metadata(request),{invalid:true}]),setItem(){}};
  const h=harness({interactionContext:()=>capability,roomLabel:value=>value===room?label:value,storage});h.loop.setRoom(room);await settle();
  assert.equal(h.get('work-scope').textContent,label);assert.match(h.get('work-recoverable').innerHTML,/Computer 1 \/ web/);
  assert.doesNotMatch(h.get('work-recoverable').innerHTML,/c-abcdefghijkl/);assert.match(h.get('work-recoverable').innerHTML,/original-uuid/);
  assert.equal(h.sends.length+h.lookups.length+h.preparations.length,0);
});


test('recorded reports survive the recent window and remain a frozen task snapshot', async () => {
  const h = await conversationHarness({ jget() {
    const response = canonicalDetail('task-a');
    response.data.task.report_threads = [conversationThread('task-a', ['older-result'])];
    response.data.task.reports_window = {limit:8,truncated:true};
    return response;
  } });
  const recorded = h.get('task-recorded-reports'), first = recorded.children[0];
  assert.deepEqual(messagesIn(first).map(m => m.dataset.msgId), ['older-result']);
  assert.match(h.get('task-detail-content').innerHTML, /Some recorded reports are outside this bounded view/);
  disclosuresIn(first)[0].open = true;
  h.get('work-body').value = 'Unsent draft'; h.get('work-body').emit('input');
  h.update(conversationRead(conversationThread('task-a', ['new-reply'])));
  assert.equal(recorded.children[0], first); assert.equal(disclosuresIn(first)[0].open, true);
  assert.deepEqual(messagesIn(h.get('task-reports').children[0]).map(m => m.dataset.msgId), ['new-reply']);
  assert.equal(h.get('work-body').value, 'Unsent draft');
  assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
  const olderHost = await conversationHarness();
  assert.match(olderHost.get('task-recorded-reports').innerHTML, /Recorded reports are unavailable/);
});

test('task review exposes retained evidence without treating a completion or a reported review as verified', async () => {
  const h = await conversationHarness({jget() {
    const response = canonicalDetail('task-a');
    const task = response.data.task;
    task.state = 'completed';
    const thread = conversationThread('task-a', ['reported-review']);
    thread.messages[0].message_class = 'report';
    thread.messages[0].report = {state:'captured', pr_role:'reviewed', pr_url:'https://example.test/pull/7'};
    task.report_threads = [thread, conversationThread('task-b', ['foreign-report'])];
    task.reports_window = {limit:8,truncated:true};
    return response;
  }});
  const content = h.get('task-detail-content').innerHTML;
  assert.match(content, /Review status: Unknown/);
  assert.match(content, /exact result version.*independent reviewer/i);
  assert.ok(content.indexOf('id="task-recorded-reports"') < content.indexOf('Feedback and conversation'));
  assert.match(content, /Some recorded reports are outside this bounded view/);
  const reports = h.get('task-recorded-reports');
  assert.deepEqual(reports.children.flatMap(messagesIn).map(m => m.dataset.msgId), ['reported-review']);
  assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
});

test('task comments and replies precede report duplicates without dropping or mutating messages', async () => {
  const thread = conversationThread('task-a', ['long-report','feedback','reply','dispatch']);
  thread.messages[0].message_class = 'report'; thread.messages[2].message_class = 'answer';
  thread.messages[3].message_class = 'task_request';
  const original = JSON.stringify(thread);
  const h = await conversationHarness(); h.update(conversationRead(thread));
  assert.deepEqual(messagesIn(h.get('task-reports').children[0]).map(m=>m.dataset.msgId), ['feedback','reply','long-report','dispatch']);
  assert.equal(JSON.stringify(thread),original);
  assert.match(h.get('task-detail-content').innerHTML,/Comments and replies appear first/);
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});

test('composer names the recipient and keeps direct message distinct from task feedback', async () => {
  const h = harness(feedbackOptions({interactionContext:()=>context}));
  h.loop.setRoom('web'); await settle();
  h.selectRecipient('worker');
  assert.equal(h.recipient(),'worker');
  assert.equal(h.get('work-task').textContent,'');
  h.open(nudgeTaskId); await settle();
  h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='feedback').onclick();
  assert.match(h.get('work-mode-note').textContent,/Feedback to Manager.*does not approve, reopen or change/);
  assert.equal(h.get('work-recipient').disabled,true);
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});


const permissionRecord={permission_id:'perm_'+'1'.repeat(32),task_id:nudgeTaskId,request_event_id:'ev_'+'2'.repeat(32),assignment_id:null,
 requester:{uid:'actor_'+'3'.repeat(32),alias:'Lead'},scope:{action:'merge',target:'example/repo#1',constraints:'Only the reviewed commit'},
 scope_sha256:'4'.repeat(64),reason:'Ready <for> review',state:'pending',decided_by:null,decision_reason:null};
const ownerPermission={version:2,room:'web',scope:{workspace:'example',host:'host_'+'5'.repeat(32),fleet:'web',viewer:'permission-grant'},
 simulation:false,actions:['permission'],release_id:'r-'+'6'.repeat(64),task_id:nudgeTaskId,permissions:[permissionRecord],has_more:false};
const permissionReceipt=(request,state='approved')=>{const {body,...metadata}=request;return {...metadata,status:'recorded',execution:'not_requested',notification:'not_requested',
 permission:{...permissionRecord,state,decided_by:{uid:'actor_'+'7'.repeat(32),alias:'Owner'},decision_reason:'Decision recorded'}};};
const permissionOptions=extra=>({interactionContext:()=>null,permissionContext:()=>ownerPermission,protected:true,jget:()=>ownerDetail(),
 crypto:{randomUUID:()=> '11111111-1111-4111-8111-111111111111'},sendAction:permissionReceipt,actionReceipt:permissionReceipt,...extra});
async function openPermission(h){h.loop.setRoom('web');await settle();h.open(nudgeTaskId);await settle();return h.get('task-permissions');}
function selectPermission(h,panel,decision){panel.onclick({target:panel.querySelectorAll('[data-permission-decision]').find(b=>b.dataset.permissionDecision===decision)});h.get('permission-decision-reason').value='Owner reason';h.get('permission-decision-reason').oninput();}
const taskPermissionStatus = h => h.get('task-permission-summary')?.textContent || '';

test('task permission panel requires explicit decision, retains a lost-response UUID and only inspects it after reload',async()=>{
 const storage=store(),h=harness(permissionOptions({storage,sendAction:()=>{throw Error('Lost response');}})),panel=await openPermission(h);
 assert.match(panel.innerHTML,/Only the reviewed commit/);assert.match(panel.innerHTML,/Ready &lt;for&gt; review/);
 selectPermission(h,panel,'approve');assert.equal(h.sends.length,0);
 await h.get('permission-decision-form').onsubmit({preventDefault(){}});
 assert.equal(h.sends.length,1);assert.ok(!storage.getItem('plane.pending-permissions.v1').includes('Owner reason'));
 const restored=harness(permissionOptions({storage})),next=await openPermission(restored);
 assert.ok(next.querySelectorAll('[data-permission-decision]').every(b=>b.disabled));
 assert.match(taskPermissionStatus(restored), /1 permission request needs review/);
 next.onclick({target:next.querySelectorAll('[data-permission-receipt]')[0]});await settle();
 assert.equal(restored.sends.length,0);assert.equal(restored.lookups.length,1);
 assert.match(next.innerHTML,/Permission is currently approved/);assert.equal(storage.getItem('plane.pending-permissions.v1'),'[]');
 assert.equal(taskPermissionStatus(restored), '');
 selectPermission(restored,next,'revoke');assert.equal(restored.sends.length,0);
});

test('a recorded decision updates permission status without clearing incomplete history', async () => {
  const missing = {permission_id: 'perm_' + '8'.repeat(32), task_id: nudgeTaskId, state: 'unavailable'};
  const another = {...permissionRecord, permission_id: 'perm_' + '9'.repeat(32), request_event_id: 'ev_' + 'a'.repeat(32)};
  for (const [has_more, permissions, before, after] of [
    [false, [permissionRecord], /^1 permission request needs review$/, ''],
    [false, [permissionRecord, another], /^2 permission requests need review$/, '1 permission request needs review'],
    [true, [permissionRecord], /At least 1 permission request.*history is incomplete/, 'Permission history is incomplete'],
    [false, [permissionRecord, missing], /At least 1 permission request.*history is incomplete/, 'Permission history is incomplete'],
  ]) {
    const context = {...ownerPermission, permissions, has_more};
    const h = harness(permissionOptions({permissionContext: () => context}));
    const panel = await openPermission(h);
    assert.match(taskPermissionStatus(h), before);
    selectPermission(h, panel, 'approve');
    await h.get('permission-decision-form').onsubmit({preventDefault() {}});
    assert.match(panel.innerHTML, /Permission is currently approved/);
    assert.equal(taskPermissionStatus(h), after);
  }
});

test('an unknown or mismatched decision receipt leaves the pending summary and original request', async () => {
  for (const outcome of ['unknown', 'mismatched']) {
    const h = harness(permissionOptions({sendAction: request => {
      const receipt = permissionReceipt(request);
      return outcome === 'unknown' ? {...receipt, status: 'unknown', permission: null}
        : {...receipt, request_id: '22222222-2222-4222-8222-222222222222'};
    }}));
    const panel = await openPermission(h);
    selectPermission(h, panel, 'approve');
    await h.get('permission-decision-form').onsubmit({preventDefault() {}});
    assert.match(taskPermissionStatus(h), /1 permission request needs review/);
    assert.match(panel.innerHTML, /outcome is unconfirmed/i);
    assert.equal(new ActionState(h.storage, 'plane.pending-permissions.v1').pending[0].request_id, h.sends[0].request_id);
  }
});

test('changing task access during permission preparation prevents send; a new task cannot accept the old response',async()=>{
 const preparation=deferred(),h=harness(permissionOptions({prepareAction:()=>preparation.promise})),panel=await openPermission(h);
 selectPermission(h,panel,'decline');const submitting=h.get('permission-decision-form').onsubmit({preventDefault(){}});
 h.loop.invalidate(undefined,ownerPermission.scope,'permission');
 const {body,...metadata}=h.preparations[0];preparation.resolve({...metadata,semantic_sha256:'d'.repeat(64)});await submitting;
 assert.equal(h.sends.length,0);assert.match(panel.innerHTML,/Permission access paused/);
 const nextTask = {...ownerDetail().data.task, task_id: 'wi_' + 'f'.repeat(32), fleet: 'other', permission_pending: 2};
 const response=deferred(),j=harness(permissionOptions({sendAction:()=>response.promise,
   jget: url => url.includes(nudgeTaskId) ? ownerDetail() : {state: 'ok', data: {task: nextTask}}})),other=await openPermission(j);
 selectPermission(j,other,'approve');const sending=j.get('permission-decision-form').onsubmit({preventDefault(){}});await settle();
 j.loop.setRoom('other');await settle();j.open(nextTask.task_id, 'other');await settle();
 assert.match(taskPermissionStatus(j), /2 permission requests need review/);
 response.resolve(permissionReceipt(j.sends[0]));await sending;
 assert.match(taskPermissionStatus(j), /2 permission requests need review/);
 assert.equal(new ActionState(j.storage,'plane.pending-permissions.v1').pending.length,1);
});

test('recorded permission keeps an uncertain notification receipt across reload without blocking revocation',async()=>{
 const storage=store(),unknown=request=>({...permissionReceipt(request),notification:'unknown'});
 const h=harness(permissionOptions({storage,sendAction:unknown})),panel=await openPermission(h);
 selectPermission(h,panel,'approve');await h.get('permission-decision-form').onsubmit({preventDefault(){}});
 const original=JSON.parse(storage.getItem('plane.pending-permissions.v1'))[0];
 assert.ok(original.request_id);assert.match(panel.innerHTML,/notification is unconfirmed/);
 assert.equal(taskPermissionStatus(h), '');
 const approved={...ownerPermission,permissions:[permissionReceipt(h.sends[0]).permission]};
 const restored=harness(permissionOptions({storage,permissionContext:()=>approved,
   actionReceipt:request=>({...permissionReceipt(request),notification:'received'})})),next=await openPermission(restored);
 assert.equal(next.querySelectorAll('[data-permission-decision]')[0].disabled,false);
 selectPermission(restored,next,'revoke');assert.equal(restored.sends.length,0);
 next.onclick({target:next.querySelectorAll('[data-permission-receipt]')[0]});await settle();
 assert.equal(restored.lookups[0].request_id,original.request_id);assert.equal(restored.sends.length,0);
 assert.match(next.innerHTML,/requesting bot received the notice/);
 assert.equal(storage.getItem('plane.pending-permissions.v1'),'[]');
});

for (const kind of ['feedback', 'nudge']) for (const outcome of ['draft', 'recorded', 'unknown'])
test(`composer opens ${kind} context without changing its ${outcome} draft, target or receipt`, async () => {
  const assignment = {assignment_id:nudgeAssignment,task_id:nudgeTaskId,state:'active',terminal_event:null};
  const reads = [];
  const h = harness((kind === 'feedback' ? feedbackOptions : nudgeOptions)({
    jget(url) { reads.push(url); return ownerDetail(reads.length === 1 ? assignment : {...assignment,assignment_id:'asg_'+'f'.repeat(32)}); },
    sendAction(request) { if (outcome === 'unknown') throw Error('lost response'); return receipt(request, 'recorded'); },
  }));
  await (kind === 'feedback' ? chooseFeedback(h) : chooseNudge(h));
  h.get('work-body').value = 'Keep my task comment'; h.get('work-body').emit('input');
  if (outcome !== 'draft') await h.get('work-form').onsubmit({preventDefault(){}});
  const pending = h.storage.getItem('plane.pending-actions.v1'), notice = h.get('work-notice').textContent;
  const recipient = h.recipient(), label = h.get('work-task').textContent;
  const counts = [h.preparations.length,h.sends.length,h.lookups.length];
  assert.equal(h.get('work-open-task').hidden, false); assert.equal(h.get('work-open-task').disabled, false);
  h.get('work-open-task').onclick(); await settle();
  assert.deepEqual(reads, Array(2).fill(`/api/tasks/${nudgeTaskId}?fleet=web`));
  assert.equal(h.get('task-detail').open, true); assert.match(h.get('task-detail-content').innerHTML, /Complete canonical body/);
  h.get('task-detail-close').onclick(); await settle();
  assert.equal(h.document.activeElement, h.get('work-open-task'));
  assert.equal(h.get('work-body').value, 'Keep my task comment'); assert.equal(h.recipient(), recipient);
  assert.equal(h.get('work-task').textContent, label); assert.equal(h.get('work-notice').textContent, notice);
  assert.equal(h.storage.getItem('plane.pending-actions.v1'), pending);
  assert.deepEqual([h.preparations.length,h.sends.length,h.lookups.length], counts);
  if (outcome === 'draft') {
    await h.get('work-form').onsubmit({preventDefault(){}});
    assert.equal(h.preparations[0].target.assignment_id, nudgeAssignment);
    assert.equal(h.preparations[0].target.release_id, (kind === 'feedback' ? ownerFeedback : ownerNudge).release_id);
    assert.equal(h.sends.length, 1);
  } else {
    assert.equal(h.get('work-send').disabled, true);
    const original = new ActionState(h.storage).pending[0];
    await h.pendingClick(original.request_id);
    assert.equal(h.lookups[0].request_id, original.request_id);
    assert.deepEqual(h.lookups[0].target, original.target); assert.equal(h.sends.length, 1);
  }
});

test('composer context read keeps a qualified conversation task outside the board and checks its exact fleet UID', async () => {
  const source = 'north', room = source+' / web', id = source+'::'+nudgeTaskId;
  const fleetUid = source+'::fleet_'+'1'.repeat(32), hostUid = source+'::host_'+'2'.repeat(32);
  const capability = {...ownerFeedback,room,scope:{...ownerFeedback.scope,fleet:room},
    recipients:ownerFeedback.recipients.map(r=>({...r,id:source+'::'+r.id}))};
  const thread = {key:'conversation-with-an-older-task',work_item_id:id,
    task_link:{task_id:id,fleet:room,fleet_uid:fleetUid,host_uid:hostUid},messages:[]};
  const reads = [], data = ownerDetail(); data.data.task = {...data.data.task,task_id:id,fleet:room,fleet_uid:fleetUid};
  const h = harness(feedbackOptions({feedbackContext:()=>capability,jget(url){reads.push(url);return data;}}));
  h.loop.setRoom(room); await settle(); h.update(conversationRead(thread),{state:'ok',data:{tasks:[]}});
  h.channelOpen(thread); await settle();
  h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='feedback').onclick(); await settle();
  h.get('work-body').value='Context from an older conversation'; h.get('work-body').emit('input');
  // The reference survives replacement of the capped channel and board windows.
  h.update(conversationRead(),{state:'ok',data:{tasks:[]}});
  h.get('work-open-task').onclick(); await settle();
  assert.deepEqual(reads,Array(2).fill(`/api/tasks/${encodeURIComponent(id)}?fleet=${encodeURIComponent(room)}`));
  assert.match(h.get('task-detail-content').innerHTML,/Complete canonical body/);
  h.get('task-detail-close').onclick(); await settle();
  data.data.task.fleet_uid = 'south::fleet_'+'1'.repeat(32);
  h.get('work-open-task').onclick(); await settle();
  assert.match(h.get('task-detail-content').innerHTML,/Task details are unavailable/);
  assert.doesNotMatch(h.get('task-detail-content').innerHTML,/Complete canonical body/);
  assert.equal(h.get('work-body').value,'Context from an older conversation');
  assert.deepEqual([h.preparations.length,h.sends.length,h.lookups.length],[0,0,0]);
});

for (const loss of ['room','session','source']) test(`composer context read fences late data after ${loss} access loss`, async () => {
  const held = deferred(); let reads = 0;
  const h = harness(feedbackOptions({jget(){return ++reads === 1 ? ownerDetail() : held.promise;}}));
  await chooseFeedback(h); h.update(conversationRead());
  h.get('work-body').value='Keep this feedback'; h.get('work-body').emit('input');
  const open = h.get('work-open-task'); open.onclick(); await settle();
  assert.equal(reads,2);
  if (loss === 'room') h.loop.setRoom('other');
  else if (loss === 'session') h.loop.pause();
  else h.loop.updateChannel({state:'disconnected'});
  await settle(); held.resolve(ownerDetail()); await settle();
  assert.doesNotMatch(h.get('task-detail-content').innerHTML,/Complete canonical body/);
  open.onclick(); await settle(); assert.equal(reads,2);
  assert.deepEqual([h.preparations.length,h.sends.length,h.lookups.length],[0,0,0]);
});

test('opening composer context during preparation does not reselect or cancel its frozen action', async () => {
  const prepared = deferred(), h = harness(feedbackOptions({prepareAction:()=>prepared.promise}));
  await chooseFeedback(h); const submitting = h.submit(); await settle();
  h.get('work-open-task').onclick(); await settle();
  const {body,...metadata} = h.preparations[0]; prepared.resolve({...metadata,semantic_sha256:'d'.repeat(64)});
  await submitting;
  assert.equal(h.preparations.length,1); assert.equal(h.sends.length,1); assert.equal(h.lookups.length,0);
  assert.equal(h.sends[0].request_id,h.preparations[0].request_id);
});


for (const loss of ['room', 'session']) for (const remaining of [true, false])
test(`composer context close restores visible rail focus after ${loss} loss (remaining card: ${remaining})`, async () => {
  const h = harness(feedbackOptions()); await chooseFeedback(h);
  h.get('work-open-task').onclick(); await settle();
  const card = new h.Element('', {taskOpen:'task-b',taskFleet:'web'});
  h.get('rail-right').children = remaining ? [card] : [];
  if (loss === 'room') h.loop.setRoom('other');
  else h.loop.pause();
  await settle();
  assert.equal(h.get('task-detail').open, false);
  assert.equal(h.get('work-form').hidden, true);
  assert.equal(h.get('work-open-task').hidden, true);
  assert.equal(h.document.activeElement, remaining ? card : h.get('rail-right'));
  if (!remaining) assert.equal(h.get('rail-right').tabIndex, -1);
  assert.deepEqual([h.preparations.length,h.sends.length,h.lookups.length], [0,0,0]);
});

const actionDenied = () => Object.assign(new Error('Refused'),{code:'action_not_authorized'});
for(const feedback of [false,true])
test(`explicit team action denials describe each action independently: feedback=${feedback}`,async()=>{
  const refuse=()=>{throw actionDenied();};
  const h=harness(nudgeOptions({interactionContext:refuse,nudgeContext:refuse,feedbackContext:feedback?()=>ownerFeedback:refuse}));
  h.loop.setRoom('web');await settle();h.open(nudgeTaskId);await settle();
  if(!feedback) {
    // Rooms says it once, in the message access line; Tasks keeps the whole-team note.
    assert.equal(h.get('work-unavailable').textContent,'');
    assert.match(h.get('work-access-status').textContent,/aren’t allowed for this team\. Approve messages on the team’s computer, then choose Check again\./);
    h.loop.setView('tasks');
    assert.match(h.get('work-unavailable').textContent,/not authorized.*Reading remains available.*computer’s owner/);
    assert.equal(h.get('work-mode').textContent,'ACTION NOT AUTHORIZED');
    h.loop.setView('channel');
    assert.match(h.get('task-action-note').textContent,/Task feedback is not authorized/);
  } else {
    assert.match(h.get('task-action-note').textContent,/Task feedback goes to this team’s lead/);
    assert.doesNotMatch(h.get('task-action-note').textContent,/host owner must approve action access/);
  }
  assert.match(h.get('task-action-note').textContent,/Nudges are not authorized/);
  const buttons=h.get('task-detail-content').querySelectorAll('[data-kind]');
  assert.equal(buttons.find(b=>b.dataset.kind==='feedback').disabled,!feedback);
  assert.equal(buttons.find(b=>b.dataset.kind==='nudge').disabled,true);
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});

test('a late denied context cannot replace a new team composer or its draft',async()=>{
  const old=deferred(),h=harness({interactionContext:room=>room==='old'?old.promise:context});
  h.loop.setRoom('old');await settle();h.loop.setRoom('web');await settle();
  h.get('work-body').value='Keep this draft';h.get('work-body').emit('input');
  old.reject(actionDenied());await settle();
  assert.equal(h.get('work-body').value,'Keep this draft');
  assert.doesNotMatch(h.get('work-mode').textContent,/NOT AUTHORIZED/);
  assert.equal(h.sends.length,0);
});

test('permission panel distinguishes explicit denial from unavailable access without admitting decisions',async()=>{
  for(const denied of [true,false]) {
    const h=harness(permissionOptions({permissionContext:()=>{throw denied?actionDenied():new Error('Offline');}}));
    const panel=await openPermission(h);
    assert.match(panel.innerHTML,denied?/Permission decisions are not authorized.*Reading remains available.*host owner/:/Permission access is unavailable/);
    assert.equal(panel.querySelectorAll('[data-permission-decision]').length,0);
    assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
  }
});

test('a connection that carries no permission answers says to answer from the workspace and offers no decision',async()=>{
  const h=harness(permissionOptions({permissionContext:undefined}));
  const panel=await openPermission(h);
  assert.match(panel.innerHTML,/Answer requests from the banner at the top of your workspace\./);
  assert.equal(panel.querySelectorAll('[data-permission-decision]').length,0);
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});

test('a reader sees pending permission status by the task title as the record changes', async () => {
  const detail = ownerDetail();
  const task = detail.data.task;
  const h = harness(permissionOptions({jget: () => detail, permissionContext: () => { throw actionDenied(); }}));
  for (const [count, incomplete, expected] of [
    [1, false, '1 permission request needs review'],
    [2, true, 'At least 2 permission requests need review. Permission history is incomplete'],
    [0, true, 'Permission history is incomplete'],
    [0, false, null],
  ]) {
    task.permission_pending = count;
    task.permission_incomplete = incomplete;
    const panel = await openPermission(h);
    assert.match(h.get('task-detail-content').innerHTML, /id="task-permission-summary"[\s\S]*<dl class="task-facts">/);
    assert.equal(taskPermissionStatus(h), expected || '');
    assert.equal(h.get('task-permission-summary').hidden, !expected);
    assert.equal(panel.querySelectorAll('[data-permission-decision]').length, 0);
  }
  assert.equal(h.sends.length + h.preparations.length + h.lookups.length, 0);
});

test('message denial preserves the useful authorized feedback-only path',async()=>{
  const h=harness(feedbackOptions({interactionContext:()=>{throw actionDenied();}}));
  h.loop.setRoom('web');await settle();
  assert.match(h.get('work-unavailable').textContent,/Open a task to give feedback/);
  assert.doesNotMatch(h.get('work-mode').textContent,/NOT AUTHORIZED/);
  h.open(nudgeTaskId);await settle();
  const feedback=h.get('task-detail-content').querySelectorAll('[data-kind]').find(b=>b.dataset.kind==='feedback');
  assert.equal(feedback.disabled,false);assert.equal(h.sends.length,0);
});

test('explicit action access check reads only missing capabilities once and preserves the message draft and receipt',async()=>{
  let allowed=false;const held=deferred(),reads=[],storage=store(),original=saved(storage);
  const h=harness(nudgeOptions({storage,roomLabel:()=>'<Current computer> / Team',
    interactionContext:room=>{reads.push(['message',room]);return {...context,simulation:false,actions:['message']};},
    nudgeContext:room=>{reads.push(['nudge',room]);if(!allowed)throw actionDenied();return held.promise;}}));
  h.loop.setRoom('web');await settle();h.update();
  h.selectRecipient('worker');
  h.get('work-body').value='Keep the worker draft';h.get('work-body').emit('input');h.get('work-body').focus();
  const pending=storage.getItem('plane.pending-actions.v1'),check=h.get('work-check-access');
  assert.equal(check.hidden,true,'working messages require no task-access controls');
  assert.equal(h.get('work-access-help').hidden,true);
  h.loop.setView('tasks');h.get('work-composer-toggle').onclick();
  assert.equal(check.hidden,false);assert.equal(check.disabled,false);
  assert.match(h.get('work-access-room').textContent,/<Current computer> \/ Team/);
  assert.match(h.get('work-access-status').textContent,/Nudges: not authorized/);
  allowed=true;check.focus();check.onclick();check.onclick();await settle();
  assert.equal(check.disabled,true);assert.deepEqual(reads,[['message','web'],['nudge','web'],['nudge','web']]);
  held.resolve(ownerNudge);await settle();
  assert.equal(check.hidden,false);assert.equal(check.disabled,true);assert.equal(h.get('work-body').value,'Keep the worker draft');
  assert.equal(h.get('work-access-help').hidden,false); // Allowed actions remain inspectable independently of connection.
  assert.match(h.get('work-access-status').textContent,/Messages: available.*Nudges: available/);
  assert.equal(h.recipient(),'worker');assert.equal(h.document.activeElement,check);
  assert.equal(storage.getItem('plane.pending-actions.v1'),pending);
  assert.match(h.get('work-pending').innerHTML,new RegExp(original.request_id));
  assert.deepEqual([h.sends.length,h.preparations.length,h.lookups.length],[0,0,0]);
});

for(const mode of ['task composer','selected detail'])
test(`action access check preserves the ${mode} and its exact task target`,async()=>{
  let allowed=false,feedbackReads=0,detailReads=0;
  const h=harness(feedbackOptions({feedbackContext:()=>{feedbackReads++;return ownerFeedback;},
    interactionContext:()=>{if(!allowed)throw actionDenied();return {...context,simulation:false,actions:['message']};},
    jget:()=>{detailReads++;return ownerDetail();}}));
  await chooseFeedback(h);h.get('work-body').value='Keep this linked comment';h.get('work-body').emit('input');
  if(mode==='selected detail'){h.get('work-open-task').onclick();await settle();}
  const detail=h.get('task-detail-content').innerHTML,focus=h.document.activeElement;
  allowed=true;h.get('work-check-access').onclick();await settle();
  assert.equal(h.get('work-body').value,'Keep this linked comment');
  assert.equal(h.get('work-send').textContent,'Send feedback');assert.equal(h.get('work-task').textContent,'Task: Review the selected task');
  assert.equal(h.get('task-detail-content').innerHTML,detail);assert.equal(h.get('task-detail').open,mode==='selected detail');
  assert.equal(detailReads,mode==='selected detail'?2:1);assert.equal(feedbackReads,1);assert.equal(h.document.activeElement,focus);
  assert.deepEqual([h.sends.length,h.preparations.length,h.lookups.length],[0,0,0]);
  await h.get('work-form').onsubmit({preventDefault(){}});
  assert.equal(h.preparations.length,1);assert.equal(h.preparations[0].kind,'feedback');
  assert.equal(h.preparations[0].target.task_id,nudgeTaskId);assert.equal(h.preparations[0].target.release_id,ownerFeedback.release_id);
  assert.equal(h.preparations[0].target.assignment_id,null);
});

test('while the connection rides through a restart, the access line says so instead of asking for a connection check',async()=>{
  const h=harness(nudgeOptions({interactionContext:()=>null,nudgeContext:()=>{throw actionDenied();}}));
  h.loop.setRoom('web');await settle();h.update();
  h.loop.setRide('Restarting your team…');
  assert.equal(h.get('work-access-status').textContent,'Checking for messages on this team…','a readable team keeps its own words');
  h.update({state:'disconnected'});
  assert.equal(h.get('work-access-status').textContent,'Restarting your team…');
  h.loop.setView('tasks');assert.equal(h.get('work-access-status').textContent,'Restarting your team…');
  h.loop.setView('channel');
  h.loop.setRide('');
  assert.equal(h.get('work-access-status').textContent,'Check your team connection before checking message access.');
  assert.deepEqual([h.sends.length,h.preparations.length,h.lookups.length],[0,0,0],'nothing is sent meanwhile');
});

test('action access help distinguishes authorization, unavailable transport and disconnected reads',async()=>{
  const h=harness(nudgeOptions({interactionContext:()=>null,nudgeContext:()=>{throw actionDenied();}}));
  h.loop.setRoom('web');await settle();h.update();
  // A plain unavailable answer never claims messages are being turned on. Nudges refused by a messages-only
  // approval are not news in Rooms: no tag, no builder note, only the message line, and no composer yet.
  assert.equal(h.get('work-access-status').textContent,'Checking for messages on this team…');
  assert.equal(h.get('work-mode').textContent,'');assert.equal(h.get('work-unavailable').textContent,'');
  assert.equal(h.get('work-form').hidden,true);
  const help=h.get('work-loop').innerHTML;
  assert.doesNotMatch(help,/--root DATA_ROOT|local operator terminal/);
  // The person's view carries no builder guide: no link to repository documentation.
  assert.doesNotMatch(help,/github\.com|first-team-setup|Action approval guide|<a /);
  h.loop.setView('tasks');
  assert.match(h.get('work-access-status').textContent,/Messages: unavailable.*Nudges: not authorized/);
  h.loop.setView('channel');
  h.update({state:'disconnected'});assert.equal(h.get('work-check-access').disabled,true);
  assert.match(h.get('work-access-status').textContent,/Check your team connection/i);
  const readonly=harness({transport:{interactionContext:undefined,nudgeContext:undefined,feedbackContext:undefined,sendAction:undefined,actionReceipt:undefined}});
  readonly.loop.setRoom('web');await settle();
  assert.equal(readonly.get('work-check-access').hidden,true);
  assert.match(readonly.get('work-access-status').textContent,/Messaging isn’t supported/i);
  assert.deepEqual([h.sends.length,h.preparations.length,h.lookups.length],[0,0,0]);
});

for(const loss of ['room','pause','disconnected'])
test(`late access checks are fenced after ${loss} and cannot grant or overwrite drafts`,async()=>{
  const held=deferred();let checking=false,reads=0;
  const h=harness({interactionContext:room=>{reads++;if(room==='other')return {...context,room,scope:{...context.scope,fleet:room}};if(checking)return held.promise;throw actionDenied();}});
  h.loop.setRoom('web');await settle();h.update();checking=true;h.get('work-check-access').onclick();await settle();
  if(loss==='room'){h.loop.setRoom('other');await settle();h.get('work-body').value='Other team draft';h.get('work-body').emit('input');}
  else if(loss==='pause')h.loop.pause();
  else h.update({state:'disconnected'});
  held.resolve(context);await settle();
  if(loss==='room')assert.equal(h.get('work-body').value,'Other team draft');
  else {assert.equal(h.get('work-form').hidden,true);assert.equal(h.get('work-check-access').disabled,true);}
  assert.equal(reads,loss==='room'?3:2);assert.deepEqual([h.sends.length,h.preparations.length,h.lookups.length],[0,0,0]);
});

test('action access check is disabled during context reads, task reads, writes, receipt reads and all teams',async()=>{
  const contextRead=deferred(),taskRead=deferred(),write=deferred(),lookup=deferred();let initial=true,reads=0;
  const storage=store();saved(storage);
  const h=harness(nudgeOptions({storage,interactionContext:()=>{reads++;return initial?contextRead.promise:{...context,simulation:false,actions:['message']};},
    nudgeContext:()=>null,jget:()=>taskRead.promise,sendAction:()=>write.promise,actionReceipt:()=>lookup.promise}));
  h.loop.setRoom('web');h.update();assert.equal(h.get('work-check-access').disabled,true);
  h.get('work-check-access').onclick();await settle();assert.equal(reads,1);
  initial=false;contextRead.resolve({...context,simulation:false,actions:['message']});await settle();
  h.open(nudgeTaskId);await settle();assert.equal(h.get('work-check-access').disabled,true);
  taskRead.resolve(ownerDetail());await settle();assert.equal(h.get('work-check-access').disabled,false);
  h.get('task-detail-close').onclick();await settle();
  h.selectRecipient('worker');
  const sending=h.submit();await settle();assert.equal(h.get('work-check-access').disabled,true);
  write.resolve(receipt(h.sends[0],'recorded'));await sending;
  const checking=h.pendingClick('saved-request');await settle();assert.equal(h.get('work-check-access').disabled,true);
  lookup.resolve(receipt(new ActionState(storage).pending.find(p=>p.request_id==='saved-request')));await checking;
  h.loop.setRoom('all');await settle();assert.equal(h.get('work-check-access').disabled,true);
  const count=reads;h.get('work-check-access').onclick();await settle();assert.equal(reads,count);
});

test('Rooms shows its editor without a disclosure and Tasks can show the same composer explicitly',async()=>{
  const h=harness();h.loop.setRoom('web');await settle();h.update();
  const content=h.get('work-composer-content'),toggle=h.get('work-composer-toggle');
  assert.doesNotMatch(h.get('work-loop').innerHTML,/<details id="work-composer"/);
  assert.equal(content.hidden,false);assert.equal(toggle.hidden,true);
  assert.equal(h.get('work-composer-label').textContent,'Message');
  h.loop.setView('tasks');assert.equal(content.hidden,true);assert.equal(toggle.hidden,false);
  toggle.onclick();assert.equal(content.hidden,false);
  h.loop.setView('channel');assert.equal(content.hidden,false);assert.equal(toggle.hidden,true);
  assert.deepEqual([h.sends.length,h.preparations.length,h.lookups.length],[0,0,0]);
});

test('the Rooms editor stays on the page through a room change, an action refresh and an invalidation',async()=>{
  const h=harness();h.loop.setRoom('north / web');await settle();h.update();
  const content=h.get('work-composer-content');
  h.get('work-body').value='Keep this draft';h.get('work-body').emit('input');
  h.loop.setRoom('north / docs');await settle();h.update();assert.equal(content.hidden,false,'room change');
  h.loop.refreshActions('north');await settle();assert.equal(content.hidden,false,'action refresh');
  h.loop.invalidate();await settle();assert.equal(content.hidden,false,'invalidation');
  assert.deepEqual([h.sends.length,h.preparations.length,h.lookups.length],[0,0,0]);
});

test('Tasks view keeps one collapsed composer, its draft and receipt IDs across refresh and manual reopening',async()=>{
  const storage=store();saved(storage);const h=harness({storage});h.loop.setRoom('web');await settle();h.update();
  h.selectRecipient('worker');
  h.get('work-body').value='Keep the worker draft';h.get('work-body').emit('input');h.get('work-body').focus();
  const pending=storage.getItem('plane.pending-actions.v1'),form=h.get('work-form'),content=h.get('work-composer-content'),toggle=h.get('work-composer-toggle');
  const c={currentView:'channel',workLoop:h.loop,agentDirectoryVisible:()=>false,closeEquipment(){},clearInterval(){},gridTimer:null,trustTimer:null,
    $:id=>h.get(id)||new h.Element(id),document:Object.assign(h.document,{body:{classList:{toggle(){}}},querySelectorAll:()=>[]})};
  runInNewContext(appSlice('function setRoomOptions(', 'let trustTimer ='),c);
  c.setView('tasks');assert.equal(content.hidden,true);assert.equal(h.document.activeElement,h.get('work-composer-toggle'));
  assert.match(h.get('work-composer-label').textContent,/Message/);
  assert.equal(h.get('work-composer-status').textContent,'Draft kept','no awaiting-confirmation count in the composer');
  h.update();assert.equal(content.hidden,true);
  toggle.onclick();h.update();c.setView('tasks');assert.equal(content.hidden,false);
  c.setView('channel');assert.equal(content.hidden,false);c.setView('tasks');assert.equal(content.hidden,true);
  assert.equal(h.get('work-form'),form);assert.equal(h.get('work-body').value,'Keep the worker draft');
  assert.equal(h.recipient(),'worker');assert.equal(storage.getItem('plane.pending-actions.v1'),pending);
  assert.deepEqual([h.sends.length,h.preparations.length,h.lookups.length],[0,0,0]);
});

for(const action of ['feedback','nudge'])
test(`task ${action} deliberately reveals the same composer and keeps its frozen selection while collapsed`,async()=>{
  const h=harness((action==='feedback'?feedbackOptions:nudgeOptions)());h.loop.setView('tasks');
  await (action==='feedback'?chooseFeedback:chooseNudge)(h);
  const content=h.get('work-composer-content'),toggle=h.get('work-composer-toggle');assert.equal(content.hidden,false);assert.equal(h.document.activeElement,h.get('work-body'));
  h.get('work-body').value='Keep this task draft';h.get('work-body').emit('input');
  assert.match(h.get('work-composer-label').textContent,action==='feedback'?/Task feedback/:/Ask team lead/);
  assert.match(h.get('work-composer-status').textContent,/Draft kept/);
  toggle.onclick();h.update();assert.equal(content.hidden,true);
  assert.equal(h.get('work-body').value,'Keep this task draft');assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
  toggle.onclick();await h.get('work-form').onsubmit({preventDefault(){}});
  assert.equal(h.preparations.length,1);assert.equal(h.sends.length,1);assert.equal(h.lookups.length,0);
  assert.equal(h.sends[0].kind,action);assert.equal(h.sends[0].target.task_id,nudgeTaskId);
  assert.equal(h.sends[0].target.assignment_id,null);assert.equal(h.sends[0].target.release_id,ownerNudge.release_id);
});

test('a saved receipt is discoverable without expanding the room editor',async()=>{
  const storage=store(),original=saved(storage),h=harness({storage});
  h.loop.setRoom('web');await settle();h.update();
  assert.equal(h.get('work-form').hidden,false);
  // A saved request is a bubble beside the composer, not a row in a folded panel.
  assert.equal(h.get('work-receipts').hidden,true);
  assert.match(h.get('work-pending').innerHTML,new RegExp(original.request_id));
  assert.match(h.get('work-pending').innerHTML,/Outcome unknown/);
  assert.equal(h.lookups.length,0);
  await h.pendingClick(original.request_id);
  assert.equal(h.lookups.length,1);
  assert.equal(h.sends.length,0);
});

test('collapsing during a send preserves one request and exposes its unconfirmed outcome without replay',async()=>{
  const sent=deferred(),h=harness({sendAction:()=>sent.promise});h.loop.setRoom('web');await settle();
  const submitting=h.submit();await settle();const request=h.sends[0],pending=h.storage.getItem('plane.pending-actions.v1');
  h.loop.setView('tasks');assert.equal(h.get('work-composer-content').hidden,true);
  assert.doesNotMatch(h.get('work-composer-status').textContent,/awaiting confirmation|Sending/);
  assert.match(h.get('work-pending').innerHTML,/Sending · to Lead/);
  // The box is empty; a second submit with the same text typed again is held back by the unresolved request.
  h.loop.setView('channel');h.get('work-body').value='Hello';await h.get('work-form').onsubmit({preventDefault(){}});
  assert.equal(h.sends.length,1);assert.equal(h.storage.getItem('plane.pending-actions.v1'),pending);
  sent.resolve(receipt(request,'recorded'));await submitting;
  assert.equal(h.get('work-composer-content').hidden,false);assert.doesNotMatch(h.get('work-composer-status').textContent,/awaiting confirmation/);
  assert.match(h.get('work-pending').innerHTML,/Sent · to Lead/);
  assert.equal(new ActionState(h.storage).pending[0].request_id,request.request_id);
  assert.equal(h.lookups.length,0);
  // Recorded but not yet confirmed: its receipt is looked at once more, shortly, with no resend.
  await h.timers.fire();
  assert.equal(h.lookups.length,1);assert.equal(h.sends.length,1);
  assert.match(h.get('work-pending').innerHTML,/Delivered · to Lead/);
});

for(const response of [null,{...context,version:99},'reject'])
test(`an unavailable message context is rechecked in plain words that never promise messages: ${response?.version||response}`,async()=>{
  const h=harness({interactionContext(){if(response==='reject')throw Error('temporary');return response;}});
  h.loop.setRoom('web');await settle();h.update();
  const words=()=>[h.get('work-notice').textContent,h.get('work-access-status').textContent,h.get('work-unavailable').textContent,
    h.get('work-check-access').textContent].join(' ');
  const builder=/local operator|incompatible|legitimately|configuration|compatibility|could not be confirmed|couldn’t be confirmed/i;
  // While the page checks again on its own there is no button, and the words are plain. A host that is unavailable,
  // a source that is not ready or a version mismatch is not "turning on" and not "yet".
  assert.equal(h.get('work-notice').textContent,'This page checks again on its own for a few minutes.');
  assert.equal(h.get('work-access-status').textContent,'Checking for messages on this team…');
  assert.equal(h.get('work-check-access').hidden,true);
  assert.doesNotMatch(words(),builder);assert.doesNotMatch(words(),/grant.*missing|approve.*access|turning on|yet/i);
  while(await h.timers.fire());
  // About 3, 10 and 30 seconds, then each minute, for about ten minutes in all.
  assert.deepEqual(h.timers.delays,[3000,10000,30000,...Array(9).fill(60000)]);
  assert.ok(h.timers.delays.reduce((a,b)=>a+b)<=600000);
  // Once they run out the person can check again, in the same plain words.
  assert.equal(h.get('work-access-status').textContent,'Messages aren’t available for this team right now.');
  assert.doesNotMatch(words(),/turning on|yet/i);
  assert.equal(h.get('work-notice').textContent,'Choose Check again to look once more.');
  assert.equal(h.get('work-check-access').hidden,false);assert.equal(h.get('work-check-access').textContent,'Check again');
  assert.equal(h.get('work-check-access').disabled,false);
  assert.doesNotMatch(words(),builder);
  // A manual check after they run out does not start another series.
  await h.get('work-check-access').onclick();await settle();
  assert.equal(h.timers.pending.size,0);assert.equal(h.get('work-check-access').hidden,false);
  assert.equal(h.get('work-send').disabled,true);
  assert.equal(h.sends.length,0);
});

test('message access read again on its own opens the composer without a click and stops on a room change',async()=>{
  const reads=[];let answers=[null,null];
  const h=harness({interactionContext:room=>{reads.push(room);return room==='web'&&answers.length?answers.shift():room==='web'?context:null;}});
  h.loop.setRoom('web');await settle();h.update();
  assert.deepEqual(reads,['web']);assert.equal(h.get('work-form').hidden,true);
  assert.equal(h.get('work-check-access').hidden,true);assert.equal(h.timers.pending.size,1);
  await h.timers.fire();
  assert.deepEqual(reads,['web','web'],'the second read still finds nothing');assert.equal(h.get('work-form').hidden,true);
  await h.timers.fire();
  assert.deepEqual(reads,['web','web','web']);
  assert.equal(h.get('work-form').hidden,false,'the third read opens the composer, with no click');
  assert.equal(h.recipient(),'lead');assert.equal(h.timers.pending.size,0,'and the rechecks stop');
  assert.equal(h.get('work-access-help').hidden,true);
  // A new room's rechecks end when the room changes again: no pending timer and no further reads.
  answers=[];h.loop.setRoom('other');await settle();h.update();
  assert.equal(h.timers.pending.size,1);const before=reads.length;
  h.loop.setRoom('all');await settle();
  assert.equal(h.timers.pending.size,0);assert.equal(await h.timers.fire(),false);
  assert.equal(reads.length,before+1,'only the new selection was read');
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});

test('message rechecks wait while the page is hidden and end on a refusal',async()=>{
  let answer=null,reads=0;
  const h=harness({interactionContext:()=>{reads++;if(answer==='deny')throw actionDenied();return answer;}});
  h.loop.setRoom('web');await settle();h.update();
  h.document.visibilityState='hidden';await h.timers.fire();
  assert.equal(reads,1,'a hidden page reads nothing');assert.equal(h.timers.pending.size,0);
  h.document.visibilityState='visible';h.document.listeners.get('visibilitychange')();await settle();
  assert.equal(reads,2,'shown again, it picks the schedule up');assert.equal(h.timers.pending.size,1);
  answer='deny';await h.timers.fire();
  assert.equal(reads,3);assert.equal(h.timers.pending.size,0,'a refusal ends the rechecks');
  assert.equal(h.get('work-access-status').textContent,REFUSED);
  assert.equal(h.get('work-check-access').hidden,false);
});

const REFUSED='Messages from this browser aren’t allowed for this team. Approve messages on the team’s computer, then choose Check again.';
const messagesPending=()=>Object.assign(new Error('Not yet'),{code:'messages_pending'});
test('a host that says messages are still being turned on is read again until the composer opens, with no click',async()=>{
  let answers=['pending','pending'],reads=0;
  const h=harness(nudgeOptions({interactionContext:()=>{reads++;const next=answers.shift();if(next==='pending')throw messagesPending();return {...context,simulation:false,actions:['message']};},
    nudgeContext:()=>{throw actionDenied();}}));
  h.loop.setRoom('web');await settle();h.update();
  // Only the host's pending answer says "turning on"; the messages-only approval's nudge refusal is not shown in Rooms.
  assert.equal(h.get('work-access-status').textContent,'Turning on messages for this team…');
  assert.equal(h.get('work-notice').textContent,'This page checks again on its own while your team gets ready.');
  assert.equal(h.get('work-mode').textContent,'');assert.equal(h.get('work-unavailable').textContent,'');
  assert.equal(h.get('work-check-access').hidden,true);assert.equal(h.get('work-form').hidden,true);
  assert.equal(h.timers.pending.size,1,'pending is not a refusal: the rechecks run');
  await h.timers.fire();
  assert.equal(reads,2);assert.equal(h.get('work-access-status').textContent,'Turning on messages for this team…');
  await h.timers.fire();
  assert.equal(reads,3);assert.equal(h.get('work-form').hidden,false,'the composer opens with no click');
  assert.equal(h.recipient(),'lead');assert.equal(h.timers.pending.size,0);
  assert.equal(h.get('work-mode').textContent,'');assert.equal(h.get('work-unavailable').textContent,'');
  assert.doesNotMatch(h.get('work-loop').innerHTML+h.get('work-notice').textContent,/host owner|not authorized/i);
  assert.equal(h.sends.length+h.preparations.length+h.lookups.length,0);
});

test('a team still pending after the rechecks run out says not yet, and automatic rechecks read messages only',async()=>{
  let nudgeReads=0;
  const h=harness(nudgeOptions({interactionContext:()=>{throw messagesPending();},nudgeContext:()=>{nudgeReads++;return null;}}));
  h.loop.setRoom('web');await settle();h.update();
  while(await h.timers.fire());
  assert.equal(nudgeReads,1,'automatic rechecks never read task contexts');
  assert.equal(h.get('work-access-status').textContent,'Messages aren’t on for this team yet.');
  assert.equal(h.get('work-check-access').hidden,false);
  // A person's Check again reads every missing capability.
  await h.get('work-check-access').onclick();await settle();
  assert.equal(nudgeReads,2);
});

test('after three empty answers the page stops saying it is checking, offers Check again and keeps reading quietly',async()=>{
  let reads=0,answer=null;
  const h=harness({interactionContext:()=>{reads++;return answer;}});
  h.loop.setRoom('web');await settle();h.update();
  assert.equal(h.get('work-access-status').textContent,'Checking for messages on this team…');
  assert.equal(h.get('work-check-access').hidden,true);
  await h.timers.fire();
  assert.equal(reads,2);assert.equal(h.get('work-access-status').textContent,'Checking for messages on this team…');
  await h.timers.fire();
  // The third empty answer while the team reads fine: a plain line and the button, and the schedule still runs.
  assert.equal(reads,3);
  assert.equal(h.get('work-access-status').textContent,'Messages aren’t available for this team right now.');
  assert.equal(h.get('work-notice').textContent,'Choose Check again to look once more.');
  assert.equal(h.get('work-check-access').hidden,false);assert.equal(h.get('work-check-access').disabled,false);
  assert.equal(h.get('work-check-access').textContent,'Check again');
  assert.equal(h.timers.pending.size,1,'the rechecks keep reading quietly');
  await h.timers.fire();
  assert.equal(reads,4);assert.equal(h.get('work-access-status').textContent,'Messages aren’t available for this team right now.');
  // A person's Check again that finds access opens the composer.
  answer=context;await h.get('work-check-access').onclick();await settle();
  assert.equal(reads,5);assert.equal(h.get('work-form').hidden,false);assert.equal(h.timers.pending.size,0);
  assert.equal(h.sends.length,0);
});

test('empty answers while the team cannot be read do not count, and a refusal or not yet keeps its own words',async()=>{
  let answers=[null,null,null,'pending','pending','pending','pending'];
  const h=harness({interactionContext:()=>{const next=answers.shift();if(next==='pending')throw messagesPending();return next;}});
  h.loop.setRoom('web');await settle();h.update(undefined,{state:'error'});
  await h.timers.fire();await h.timers.fire();
  assert.equal(h.get('work-access-status').textContent,'Check your team connection before checking message access.');
  h.update();await h.timers.fire();
  // Two reads ran while the team could not be read; they are not answers about messages.
  assert.equal(h.get('work-access-status').textContent,'Checking for messages on this team…');
  for(let i=0;i<4;i++) await h.timers.fire();
  assert.equal(h.get('work-access-status').textContent,'Turning on messages for this team…','409 keeps its words');
  assert.equal(h.get('work-check-access').hidden,true);
});

test('an automatic message recheck is not held up by a task read still in flight',async()=>{
  let reads=0;const never=new Promise(()=>{});
  const h=harness(nudgeOptions({interactionContext:()=>{reads++;return reads<3?null:{...context,simulation:false,actions:['message']};},
    nudgeContext:()=>never}));
  h.loop.setRoom('web');await settle();h.update();
  assert.equal(reads,1);
  await h.timers.fire();await h.timers.fire();
  assert.equal(reads,3,'the nudge read still out does not skip the message rechecks');
  assert.equal(h.get('work-form').hidden,false);
});

test('a refreshed team keeps its place in the recheck schedule and its plain words',async()=>{
  let reads=0;
  const h=harness({interactionContext:()=>{reads++;return null;}});
  h.loop.setRoom('web');await settle();h.update();
  await h.timers.fire();await h.timers.fire();
  assert.equal(h.get('work-access-status').textContent,'Messages aren’t available for this team right now.');
  // The same team selected again (a connection refresh re-reads it): the schedule continues and the words stay plain.
  h.loop.setRoom('web',{keepDetail:true});await settle();h.update();
  assert.equal(h.get('work-access-status').textContent,'Messages aren’t available for this team right now.');
  while(await h.timers.fire());
  assert.equal(h.timers.delays.length,12,'one bounded schedule of about ten minutes, not a fresh one');
  // Another team starts over.
  h.loop.setRoom('other');await settle();h.update();
  assert.equal(h.get('work-access-status').textContent,'Checking for messages on this team…');
});

test('a message is the person’s own bubble at once and the box is free while its one request runs',async()=>{
  const sent=deferred(),h=harness({sendAction:()=>sent.promise});h.loop.setRoom('web');await settle();h.update();
  const submitting=h.submit();await settle();
  // Instantly: the bubble with its Sending mark, an empty box and no waiting words in the composer.
  assert.match(h.get('work-pending').innerHTML,/Hello[\s\S]*Sending · to Lead/);
  assert.equal(h.get('work-body').value,'');
  assert.doesNotMatch(h.get('work-composer-status').textContent+h.get('work-notice').textContent,/Sending|awaiting/);
  h.get('work-body').value='Next thought';h.get('work-body').emit('input');
  assert.equal(h.sends.length,1);
  sent.resolve(receipt(h.sends[0],'delivered'));await submitting;
  assert.match(h.get('work-pending').innerHTML,/Delivered · to Lead/);
  assert.equal(h.get('work-body').value,'Next thought','the next draft is untouched');
  // Once the conversation shows the text, its bubble steps aside.
  h.update({state:'ok',data:{threads:[{key:'t',messages:[{body:'Hello'}]}]}});
  assert.equal(h.get('work-pending').innerHTML,'');
  assert.equal(h.sends.length,1);assert.equal(new ActionState(h.storage).pending.length,0);
});

test('an unknown send outcome says so plainly and offers Check, which never resends',async()=>{
  const h=harness({sendAction(){throw Error('lost response');}});h.loop.setRoom('web');await settle();
  await h.submit();
  assert.match(h.get('work-pending').innerHTML,/Hello[\s\S]*Outcome unknown · to Lead/);
  const id=h.sends[0].request_id;
  await h.pendingClick(id);
  assert.equal(h.lookups.length,1);assert.equal(h.lookups[0].request_id,id);assert.equal(h.sends.length,1);
  assert.match(h.get('work-pending').innerHTML,/Delivered · to Lead/);
});

test('Try again never sends over new typing or another send, and keeps its bubble',async()=>{
  const refusal=Object.assign(Error('Refused'),{effect:'not_started'});let refuse=true;
  let ids=0;const h=harness({crypto:{randomUUID:()=>`request-${++ids}`},sendAction(){if(refuse)throw refusal;}});
  h.loop.setRoom('web');await settle();h.update();
  await h.submit();
  const id=h.sends[0].request_id;refuse=false;
  h.get('work-body').value='A different thought';h.get('work-body').emit('input');
  let asked=0;globalThis.confirm=()=>{asked++;return true;};
  await h.get('work-pending').onclick({target:new h.Element('',{retry:id})});
  assert.equal(asked,0,'nothing is asked while the box holds other text');
  assert.equal(h.sends.length,1);assert.equal(h.get('work-body').value,'A different thought');
  assert.match(h.get('work-notice').textContent,/Send or clear the text in the box first, then press Try again/);
  assert.match(h.get('work-pending').innerHTML,/Hello[\s\S]*Not sent/);
  // Cleared, the same Try again asks and sends the original text once as a new request.
  h.get('work-body').value='';h.get('work-body').emit('input');
  await h.get('work-pending').onclick({target:new h.Element('',{retry:id})});
  assert.equal(asked,1);assert.equal(h.sends.length,2);assert.equal(h.sends[1].body,'Hello');
  assert.notEqual(h.sends[1].request_id,id);
});

test('a delivered bubble is not taken away by an earlier identical message',async()=>{
  const h=harness();h.loop.setRoom('web');await settle();
  h.update({state:'ok',data:{threads:[{key:'t',messages:[{body:'Hello'}]}]}});
  await h.submit();
  assert.match(h.get('work-pending').innerHTML,/Hello[\s\S]*Delivered · to Lead/,'the older Hello is not this one');
  h.update({state:'ok',data:{threads:[{key:'t',messages:[{body:'Hello'},{body:'Hello'}]}]}});
  assert.equal(h.get('work-pending').innerHTML,'','its own copy in the conversation lets it step aside');
});

test('two refreshes before an empty answer still keep the recheck schedule',async()=>{
  const h=harness({interactionContext:()=>null});
  h.loop.setRoom('web');await settle();h.update();
  await h.timers.fire();await h.timers.fire();
  // Refreshed twice in a row: the first takes the place, the second must not drop it.
  h.loop.setRoom('web',{keepDetail:true});h.loop.setRoom('web',{keepDetail:true});await settle();h.update();
  while(await h.timers.fire());
  assert.equal(h.timers.delays.length,12,'one bounded schedule, not a fresh one');
});

test('messages taken away mid-session are not described as not yet',async()=>{
  const h=harness();h.loop.setRoom('web');await settle();h.update();
  assert.equal(h.get('work-form').hidden,false);
  h.loop.invalidate(undefined,context.scope,'message');await settle();
  assert.equal(h.get('work-access-status').textContent,'Messages aren’t available for this team right now.');
  assert.doesNotMatch(h.get('work-access-status').textContent,/yet|turning on/i);
});

// Document 03: once a team is ready the website's frame shows this message box. Without a message grant it says so
// plainly and sends nothing.
test('without message access the message box reports refusal and sends nothing',async()=>{
  const h=harness({interactionContext:()=>{throw actionDenied();},protected:true});
  h.loop.setRoom('web');await settle();h.update();
  assert.equal(h.timers.pending.size,0,'a refusal is not read again on its own');
  assert.equal(h.get('work-access-status').textContent,REFUSED);
  assert.equal(h.get('work-mode').textContent,'ACTION NOT AUTHORIZED');
  assert.equal(h.get('work-form').hidden,true);assert.equal(h.get('work-send').disabled,true);
  await h.submit();
  assert.deepEqual([h.sends.length,h.preparations.length,h.lookups.length],[0,0,0]);
});
// Merge gate (document 03): the task detail, recipients and saved requests draw bot-written text as plain text. The
// rooms, check-ins and lists are covered in plane_activity_renderer.test.mjs.
const HOSTILE='<img src=x onerror=1><a href="https://example.invalid">link</a><form><input></form>';
const plainText=html=>html.replace(/<[^>]*>/g,' ').replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&quot;/g,'"').replace(/&#39;/g,"'").replace(/&amp;/g,'&');
const tagsOf=html=>[...html.matchAll(/<\/?([a-zA-Z][\w-]*)/g)].map(m=>m[0].toLowerCase());
async function renderTaskAndComposer(value){
  const storage=store(),at='2026-01-01T00:00:00Z';
  const owner={...context,simulation:false,recipients:[{id:'lead',label:value('recipient'),lead:true},{id:'worker',label:value('worker')}]};
  new ActionState(storage).begin(owner,'message',{recipient:'lead',task_id:null},'Private old message','saved-request');
  const detail={state:'ok',data:{task:{task_id:nudgeTaskId,fleet:'web',title:value('task title'),state:value('task state'),body:value('task body'),
    resolved:false,attention_question:value('question'),delivery:{integrity:value('integrity')},
    current_assignment:{assignee_short:value('assignee'),assignee_uid:'actor_x',state:'active',expected_by:null},
    last_event:{event:value('last event'),occurred_at:at,detail:JSON.stringify({summary:value('summary')})},
    assignments:[{assignee_short:value('assignment bot'),assignee_uid:'actor_y',state:value('assignment state'),assigned_by_alias:value('assigned by'),history:[]}],
    history:[{event:value('history event'),occurred_at:at,actor_short:value('actor'),actor_uid:'actor_z',detail:JSON.stringify({reason:value('event reason')})}],
    issues:[{code:value('issue code'),blocking:true}]}}};
  const h=harness({storage,interactionContext:()=>owner,protected:true,jget:()=>detail});
  h.loop.setRoom('web');await settle();h.update();h.open(nudgeTaskId);await settle();
  return ['task-detail-content','work-recipient-choices','work-pending'].map(id=>h.get(id).innerHTML).join('\n');
}
test('bot-written text in the task detail, recipients and saved requests is drawn as plain text',async()=>{
  const fields=new Set(),hostile=await renderTaskAndComposer(name=>{fields.add(name);return `${HOSTILE}·${name}`;});
  const plain=await renderTaskAndComposer(name=>`plain words·${name}`);
  assert.deepEqual(tagsOf(hostile),tagsOf(plain),'the same elements, whatever the text');
  assert.doesNotMatch(hostile,/<(?:img|form)\b|<a href="https:\/\/example\.invalid"/i);
  for (const input of hostile.matchAll(/<input\b[^>]*>/g))
    assert.match(input[0], /^<input type="radio" name="work-recipient" data-recipient-choice="true" value="[^"]*">$/);
  const text=plainText(hostile);
  assert.equal(fields.size,17);
  for(const name of fields)assert.ok(text.includes(`${HOSTILE}·${name}`),`${name} is visible as its literal text`);
});

const lastTaskKey = 'claudlobby:last-task:v2', legacyLastTaskKey = 'claudlobby:last-task:v1';
const referenceId = '55555555-5555-4555-8555-555555555555';
const returnKey = 'c-' + BigInt('0x' + referenceId.replaceAll('-', '')).toString(36);
const returnFixture = {
  fleet: `${returnKey} / web`, key: returnKey,
  task_id: `${returnKey}::wi_${'1'.repeat(32)}`,
  fleet_uid: `${returnKey}::fleet_${'2'.repeat(32)}`,
  host_uid: `${returnKey}::host_${'3'.repeat(32)}`,
};
const returnIdentity = ['https://shell.example.test', '77777777-7777-4777-8777-777777777777',
  '88888888-8888-4888-8888-888888888888', '99999999-9999-4999-8999-999999999999', referenceId,
  1, 'https://private-computer.example.test', null, returnFixture.host_uid, returnFixture.fleet_uid];
const immediateDigest = {subtle:{async digest(algorithm, bytes) {
  assert.equal(algorithm, 'SHA-256');
  return Uint8Array.from(createHash('sha256').update(bytes).digest()).buffer;
}}};
function taskReturnHarness(returnStorage, {read, scope, crypto = immediateDigest, board = null, readOnly = false} = {}) {
  const fixture = returnFixture;
  const task = {...fixture, title:'Continue the brief', body:'Sensitive brief text', state:'completed', history:[]};
  const scopeFor = () => ({key:fixture.key, identity:JSON.stringify(returnIdentity), epoch:1,
    fleetUid:fixture.fleet_uid, hostUid:fixture.host_uid, ...scope?.()});
  const tasks = board || {state:'ok',data:{tasks:[task],sources:[{key:fixture.key,state:'ok'}]}};
  const detail = {state:'ok', data:{task}};
  const reads = [], accountChecks = [];
  const h = harness({returnStorage, crypto, protected:true, transport:{
    ...(readOnly && {readOnlyWorkspaceEntry:true, interactionContext:undefined, sendAction:undefined, actionReceipt:undefined}),
    taskReturnScope: fleet => fleet === fixture.fleet ? scopeFor() : null,
    checkTaskReturnScope:async fleet => {accountChecks.push(fleet); return scopeFor();},
  }, jget: url => {reads.push(url); return read ? read(url, tasks, detail) : url.startsWith('/api/tasks?') ? tasks : detail;}});
  h.loop.setRoom(fixture.fleet);
  h.loop.setView('tasks');
  h.loop.updateTaskReturn(tasks);
  return {...h, reads, accountChecks, task, tasks};
}

test('explicit task return starts with fresh account and board checks before exact task detail in a new session', async () => {
  const saved = store();
  const initial = taskReturnHarness(saved);
  assert.equal(initial.get('task-return').hidden, true);
  initial.open(initial.task.task_id, initial.task.fleet);
  await settle();
  const bookmark = JSON.parse(saved.getItem(lastTaskKey));
  assert.deepEqual(bookmark, {
    scope:createHash('sha256').update(lastTaskKey + '\0' + JSON.stringify(returnIdentity)).digest('hex'),
    id:`wi_${'1'.repeat(32)}`,
  });
  assert.equal(initial.get('task-return').hidden, false);

  const reopened = taskReturnHarness(saved);
  await settle();
  assert.equal(reopened.get('task-return').hidden, false);
  assert.equal(reopened.get('task-detail').open, false);
  assert.deepEqual(reopened.reads, []);
  await reopened.get('task-return').onclick();
  assert.deepEqual(reopened.accountChecks, [initial.task.fleet]);
  const fleet = encodeURIComponent(initial.task.fleet);
  assert.deepEqual(reopened.reads, [`/api/tasks?fleet=${fleet}`, `/api/tasks/${encodeURIComponent(initial.task.task_id)}?fleet=${fleet}`]);
  assert.equal(reopened.get('task-detail').open, true);
  assert.match(reopened.get('task-detail-content').innerHTML, /Continue the brief/);
  assert.deepEqual(reopened.sends, []);
});

test('task return hides other bindings and ignores a delayed detail after source replacement', async () => {
  const saved = store();
  const initial = taskReturnHarness(saved);
  initial.open(initial.task.task_id, initial.task.fleet);
  await settle();
  const other = taskReturnHarness(saved, {scope:() => ({identity:'different account, reference or host'})});
  await settle();
  assert.equal(other.get('task-return').hidden, true);
  await other.get('task-return').onclick();
  assert.deepEqual(other.reads, []);

  const waiting = deferred(), requested = deferred();
  let sourceEpoch = 1;
  const reopened = taskReturnHarness(saved, {scope:() => ({epoch:sourceEpoch}), read(url, board) {
    if (url.startsWith('/api/tasks?')) return board;
    requested.resolve();
    return waiting.promise;
  }});
  await settle();
  const opening = reopened.get('task-return').onclick();
  await requested.promise;
  ++sourceEpoch;
  reopened.loop.taskReturnChanged();
  waiting.resolve({state:'ok',data:{task:{...reopened.task, title:'Stale private result'}}});
  await opening;
  assert.equal(reopened.get('task-return').hidden, true);
  assert.equal(reopened.get('task-detail').open, false);
  assert.doesNotMatch(reopened.get('task-detail-content').innerHTML, /Stale private result/);
  assert.deepEqual(reopened.sends, []);
});

test('task return ignores saved browser state outside an admitted connected source', async () => {
  const saved = store();
  const initial = taskReturnHarness(saved);
  initial.open(initial.task.task_id, initial.task.fleet);
  await settle();
  const storageCalls = [];
  const noScope = harness({returnStorage:{getItem: key => storageCalls.push(key), removeItem: key => storageCalls.push(key)}});
  noScope.loop.setRoom(initial.task.fleet);
  noScope.loop.setView('tasks');
  noScope.loop.updateTaskReturn(initial.tasks);
  assert.equal(noScope.get('task-return').hidden, true);
  assert.deepEqual(storageCalls, []);

  const wrongHost = taskReturnHarness(saved, {board:{state:'ok',data:{tasks:[initial.task], sources:[
    {key:initial.task.key, state:'ok', host_uid:`${initial.task.key}::host_${'f'.repeat(32)}`},
  ]}}});
  await settle();
  assert.equal(wrongHost.get('task-return').hidden, true);
  assert.deepEqual(wrongHost.reads, []);
});

test('task return purges the old cleartext bookmark and fails closed without Web Crypto', async () => {
  const saved = store(), reads = [];
  saved.setItem(legacyLastTaskKey, JSON.stringify({scope:JSON.stringify(returnIdentity), id:returnFixture.task_id}));
  const h = taskReturnHarness({...saved, getItem(key) { reads.push(key); return saved.getItem(key); }}, {crypto:{}});
  assert.equal(saved.getItem(legacyLastTaskKey), null);
  h.open(h.task.task_id, h.task.fleet);
  await settle();
  assert.equal(h.get('task-detail').open, true);
  assert.equal(h.get('task-return').hidden, true);
  assert.equal(saved.getItem(lastTaskKey), null);
  assert.deepEqual(reads, []);
});

test('task return never persists private scope identifiers, even across a deferred digest and a scope switch', async () => {
  for (const switchField of ['account', 'source']) {
    const storage = store(), writes = [];
    const saved = {...storage, setItem(key, value) { writes.push(value); storage.setItem(key, value); }};
    const pending = deferred();
    const alternate = [...returnIdentity];
    if (switchField === 'account') alternate[1] = '66666666-6666-4666-8666-666666666666';
    else alternate[6] = 'https://replacement-computer.example.test';
    let current = returnIdentity, firstDigest;
    const crypto = {subtle:{digest(algorithm, bytes) {
      if (!firstDigest) {
        firstDigest = () => webcrypto.subtle.digest(algorithm, bytes);
        return pending.promise;
      }
      return immediateDigest.subtle.digest(algorithm, bytes);
    }}};
    const h = taskReturnHarness(saved, {crypto, scope:() => ({identity:JSON.stringify(current),
      epoch:switchField === 'source' && current === alternate ? 2 : 1})});
    h.open(h.task.task_id, h.task.fleet);
    await settle();
    assert.equal(h.get('task-detail').open, true);
    assert.deepEqual(writes, []);
    current = alternate;
    h.loop.taskReturnChanged();
    h.loop.updateTaskReturn(h.tasks);
    await settle();
    assert.equal(h.get('task-return').hidden, true);
    if (switchField === 'account') {
      pending.resolve(await firstDigest());
      await settle();
      assert.deepEqual(writes, [], 'account switch rejects the old pending bookmark');
    }

    h.open(h.task.task_id, h.task.fleet);
    await settle();
    assert.equal(writes.length, 1);
    assert.equal(h.get('task-return').hidden, false);
    if (switchField === 'source') {
      pending.resolve(await firstDigest());
      await settle();
      assert.equal(writes.length, 1, 'source switch prevents the late digest replacing the new bookmark');
      assert.equal(saved.getItem(lastTaskKey), writes[0]);
    }
    for (const privateValue of [...returnIdentity, ...alternate, returnKey, 'fleet_' + '2'.repeat(32),
      'host_' + '3'.repeat(32), h.task.title, h.task.body].filter(value => typeof value === 'string')) {
      assert.ok(!writes[0].includes(privateValue), 'stored value excludes private identity and task content');
    }
  }
});

test('task return reopens admitted older work with a fresh exact read and no automatic paging', async () => {
  const saved = store();
  const initial = taskReturnHarness(saved);
  const newest = {...initial.tasks, data:{...initial.tasks.data, tasks:[]}};
  const loaded = {...initial.tasks, data:{...initial.tasks.data, task_page:{version:1, cursor:'older'}}};
  initial.loop.updateTaskReturn(loaded);
  initial.open(initial.task.task_id, initial.task.fleet);
  await settle();

  const reopened = taskReturnHarness(saved, {board:newest});
  assert.equal(reopened.get('task-return').hidden, true);
  reopened.loop.updateTaskReturn(loaded);
  await settle();
  assert.equal(reopened.get('task-return').hidden, false);
  assert.deepEqual(reopened.reads, []);
  await reopened.get('task-return').onclick();
  const fleet = encodeURIComponent(initial.task.fleet);
  assert.deepEqual(reopened.accountChecks, [initial.task.fleet]);
  assert.deepEqual(reopened.reads, [`/api/tasks?fleet=${fleet}`, `/api/tasks/${encodeURIComponent(initial.task.task_id)}?fleet=${fleet}`]);
  assert.equal(reopened.get('task-detail').open, true);
  assert.deepEqual(reopened.sends, []);

  const refused = taskReturnHarness(saved, {board:newest, read(url, board) {
    return url.startsWith('/api/tasks?') ? board : {state:'denied'};
  }});
  refused.loop.updateTaskReturn(loaded);
  await settle();
  await refused.get('task-return').onclick();
  assert.equal(refused.get('task-detail').open, false);
  assert.match(refused.get('task-return-status').textContent, /Couldn’t reopen/);
  refused.loop.clearTaskReturn();
  assert.equal(refused.get('task-return').hidden, true);
});

test('read-only workspace entry shows recorded tasks without their action controls', async () => {
  const h = harness({transport:{readOnlyWorkspaceEntry:true,interactionContext:undefined,sendAction:undefined,actionReceipt:undefined}});
  h.loop.setRoom('web'); await settle(); h.update();
  // Rooms keeps the message box's place with one plain line; nothing to type into and nothing to send.
  assert.equal(h.get('work-loop').hidden,false);
  assert.equal(h.get('work-form').hidden,true);
  assert.equal(h.get('work-unavailable').textContent,'This view is read-only. Messages can’t be sent from here.');
  assert.equal(h.get('work-access-help').hidden,true);
  h.loop.setView('tasks'); assert.equal(h.get('work-loop').hidden,true); h.loop.setView('channel');
  h.open(); await settle();
  assert.match(h.get('task-detail-content').innerHTML,/task-a/);
  assert.doesNotMatch(h.get('task-detail-content').innerHTML,/Give feedback|Nudge task/);
  assert.equal(h.get('task-action-note').textContent,'Read-only workspace.');
});

test('read-only task return reopens review evidence after fresh scope checks without offering actions', async () => {
  const saved = store();
  const initial = taskReturnHarness(saved, {readOnly:true});
  initial.open(initial.task.task_id, initial.task.fleet);
  await settle();
  assert.deepEqual(Object.keys(JSON.parse(saved.getItem(lastTaskKey))).sort(), ['id','scope']);

  const reopened = taskReturnHarness(saved, {readOnly:true});
  await settle();
  assert.equal(reopened.get('task-return').hidden, false);
  await reopened.get('task-return').onclick();
  assert.deepEqual(reopened.accountChecks, [initial.task.fleet]);
  assert.equal(reopened.get('task-detail').open, true);
  assert.equal(reopened.get('work-loop').hidden, true);
  const detail = reopened.get('task-detail-content').innerHTML;
  assert.match(detail, /Review evidence/);
  assert.doesNotMatch(detail, /Give feedback|Nudge task/);
  assert.equal(reopened.get('task-action-note').textContent, 'Read-only workspace.');
  assert.deepEqual(reopened.sends, []);
});

// The two rules the page above only calls, tested on their own: no page, no document, the real ActionState.
const clearRefusal = () => Object.assign(Error('Refused'), {effect:'not_started'});
const lostReply = () => { throw Error('lost reply'); };
const openTab = storage => { const state = new ActionState(storage); return {state, sends:createMessageSends(state)}; };
const openDecisions = storage => { const state = new ActionState(storage, SAVED_DECISIONS); return {state, decisions:createDecisions(state)}; };
const beginMessage = (sends, recipient = 'lead', id = 'request-1', body = 'Hello') =>
  sends.begin(context, 'message', {recipient, task_id:null}, body, id);
const nudgeRequest = (sends, n) => sends.prepare(ownerNudge, {recipient:ownerNudge.recipients[0].id, task_id:nudgeTaskId,
  assignment_id:null, release_id:ownerNudge.release_id}, 'Any news?', `${n.repeat(8)}-1111-4111-8111-111111111111`);
const prepared = ({body, ...metadata}) => ({...metadata, semantic_sha256:'d'.repeat(64)});
const stepsOf = (sends, request, reachable = true) => sends.next(request, reachable).map(({step, ready}) => ready ? step : step + ' (not ready)');

test('neither rule module touches a page, and each imports only rules', async () => {
  for (const [name, allowed] of [['message-sends.js', ['./action-state.js']], ['decision-facts.js', ['./action-state.js', './message-sends.js']]]) {
    const text = await readFile(new URL('../claudlobby/plane/ui/' + name, import.meta.url), 'utf8');
    assert.doesNotMatch(text.replace(/^\s*\/\/.*$/gm, ''), /\b(?:document|window|globalThis|innerHTML|sessionStorage|localStorage|confirm|setTimeout|fetch)\b/, name);
    assert.deepEqual([...text.matchAll(/\bfrom "([^"]+)"/g)].map(match => match[1]), allowed, name);
  }
});

// "Not sure" is never "failed".
test('only a clear refusal counts as not sent; every other failure waits for its receipt', async () => {
  for (const [label, answer, status, steps] of [
    ['clear refusal', () => { throw clearRefusal(); }, 'not_sent', ['retry']],
    ['lost reply', lostReply, 'unknown', ['check','discard']],
    ['another effect', () => { throw Object.assign(Error('odd'), {effect:'unknown'}); }, 'unknown', ['check','discard']],
    ['no error at all', () => Promise.reject(), 'unknown', ['check','discard']],
    ['no receipt', () => null, 'unknown', ['check','discard']],
    ['another request’s receipt', request => ({...receipt(request), request_id:'someone-else'}), 'unknown', ['check','discard']],
    ['an unknown receipt', request => receipt(request, 'unknown'), 'unknown', ['check','discard']],
    ['recorded', request => receipt(request, 'recorded'), 'sent', ['check','discard']],
    ['refused by receipt', request => receipt(request, 'rejected'), 'not_sent', ['retry']],
    ['delivered', request => receipt(request), 'delivered', []],
  ]) {
    const storage = store(), {sends} = openTab(storage), entry = beginMessage(sends);
    await sends.send(entry, answer);
    assert.equal(entry.status, status, label);
    assert.deepEqual(stepsOf(sends, entry.request), steps, label);
    // The saved ID goes only once the outcome is known.
    assert.equal(new ActionState(storage).pending.length, ['unknown','sent'].includes(status) ? 1 : 0, label);
  }
});

test('a clear refusal whose saved ID cannot be cleared stays unknown, never not sent', async () => {
  const storage = store(), {sends} = openTab(storage), entry = beginMessage(sends);
  storage.setItem = () => { throw Error('storage full'); };
  assert.deepEqual(await sends.send(entry, () => { throw clearRefusal(); }), {reply:null, refused:true});
  assert.equal(entry.status, 'unknown');
  assert.deepEqual(stepsOf(sends, entry.request), ['check','discard']);
});

test('one request goes out once: it cannot be sent again, checked or discarded while its reply is out', async () => {
  const storage = store(), {sends} = openTab(storage), reply = deferred(), out = [];
  const entry = beginMessage(sends), sending = sends.send(entry, request => { out.push(request.request_id); return reply.promise; });
  assert.equal(entry.status, 'sending');
  assert.deepEqual(stepsOf(sends, entry.request), []);
  assert.equal(sends.mayCheck(entry.request, true), false);
  await assert.rejects(sends.check(entry.request, request => receipt(request)), /still running/);
  assert.throws(() => sends.discard(entry.request), /still running/);
  await assert.rejects(sends.send(entry, request => { out.push(request.request_id); }), /already sent/);
  reply.reject(Error('lost reply')); await sending;
  await assert.rejects(sends.send(entry, request => { out.push(request.request_id); }), /already sent/, 'nor after a lost reply');
  assert.deepEqual(out, ['request-1']); assert.equal(entry.status, 'unknown');
  assert.deepEqual(sends.earlier(), [], 'still this tab’s own send, listed once');
  sends.discard(entry.request); assert.deepEqual(sends.entries(), []);
});

test('an ID that was ever used here cannot start another request', async () => {
  const {sends} = openTab(store()), first = beginMessage(sends);
  assert.throws(() => beginMessage(sends, 'worker', 'request-1'), /already used/);
  await sends.send(first, request => receipt(request));
  assert.throws(() => beginMessage(sends, 'worker', 'request-1'), /already used/, 'delivered');
  const second = beginMessage(sends, 'worker', 'request-2');
  await sends.send(second, lostReply); sends.discard(second.request);
  assert.throws(() => beginMessage(sends, 'lead', 'request-2'), /already used/, 'discarded');
  const nudge = nudgeRequest(sends, '1');
  await sends.send(sends.beginPrepared(ownerNudge, nudge, prepared(nudge)), request => receipt(request));
  assert.throws(() => nudgeRequest(sends, '1'), /already used/, 'a delivered task action is not even prepared again');
  assert.throws(() => sends.beginPrepared(ownerNudge, nudge, prepared(nudge)), /already used/);
});

test('two sends at once to one bot: only the first goes out, until its outcome is known', async () => {
  const {sends} = openTab(store()), reply = deferred(), out = [];
  const go = entry => sends.send(entry, request => { out.push(request.request_id); return reply.promise; });
  const first = beginMessage(sends), sending = go(first);
  assert.throws(() => beginMessage(sends, 'lead', 'request-2'), /Check the original receipt/);
  reply.reject(Error('lost reply')); await sending;
  assert.throws(() => beginMessage(sends, 'lead', 'request-2'), /Check the original receipt/, 'a lost reply still holds it');
  assert.equal(sends.mayBegin(first.request), false);
  assert.equal(sends.mayBegin({...first.request, target:{recipient:'worker', task_id:null}}), true, 'only that bot is held');
  assert.equal(await sends.check(first.request, request => receipt(request)), 'delivered');
  assert.equal(sends.mayBegin(first.request), true);
  assert.equal(beginMessage(sends, 'lead', 'request-2').status, 'sending');
  assert.deepEqual(out, ['request-1']);
});

test('two sends at once to two bots keep their own outcomes, whichever answers first', async () => {
  const storage = store(), {sends} = openTab(storage), replies = {lead:deferred(), worker:deferred()};
  const [lead, worker] = [beginMessage(sends, 'lead', 'request-1'), beginMessage(sends, 'worker', 'request-2')];
  const both = [lead, worker].map(entry => sends.send(entry, request => replies[request.target.recipient].promise));
  assert.equal(sends.quiet(), false);
  replies.worker.resolve(receipt(worker.request)); await both[1];
  assert.deepEqual([lead.status, worker.status], ['sending','delivered']);
  replies.lead.reject(Error('lost reply')); await both[0];
  assert.deepEqual([lead.status, worker.status], ['unknown','delivered']);
  assert.deepEqual(new ActionState(storage).pending.map(row => row.request_id), ['request-1']);
  assert.equal(sends.quiet(), true);
});

test('two prepared task actions at once: the second is refused before it can go out', () => {
  const storage = store(), {sends} = openTab(storage), [one, two] = ['1','2'].map(n => nudgeRequest(sends, n));
  assert.equal(sends.beginPrepared(ownerNudge, one, prepared(one)).body, 'Any news?');
  assert.throws(() => sends.beginPrepared(ownerNudge, two, prepared(two)), /Check the original receipt/);
  assert.deepEqual(new ActionState(storage).pending.map(row => row.request_id), [one.request_id]);
});

test('a reload in the middle of a send finds it unknown, sends nothing and still holds that bot', async () => {
  const storage = store(), before = openTab(storage).sends, entry = beginMessage(before);
  void before.send(entry, () => new Promise(() => {}));
  const {sends} = openTab(storage), [saved] = sends.earlier();
  assert.equal(saved.request_id, 'request-1'); assert.equal(saved.body, undefined, 'the text is never saved');
  assert.deepEqual(sends.entries(), []);
  assert.equal(sends.status(saved), 'unknown');
  assert.deepEqual(stepsOf(sends, saved), ['check','discard']);
  assert.throws(() => beginMessage(sends, 'lead', 'request-2'), /Check the original receipt/);
  assert.throws(() => beginMessage(sends, 'worker', 'request-1'), /already used/);
  assert.equal(await sends.check(saved, request => receipt(request)), 'delivered');
  assert.deepEqual(sends.earlier(), []);
  assert.equal(beginMessage(sends, 'lead', 'request-2').status, 'sending');
});

test('a receipt that arrives late settles its own request, and a look that finds nothing changes nothing', async () => {
  const storage = store(), {sends} = openTab(storage), entry = beginMessage(sends);
  await sends.send(entry, request => receipt(request, 'recorded'));
  for (const look of [lostReply, () => null, request => receipt(request, 'recorded')]) {
    await sends.check(entry.request, look);
    sends.forget('request-1'); assert.deepEqual(sends.entries(), [entry], 'recorded is not settled');
    assert.equal(entry.status, 'sent'); assert.equal(new ActionState(storage).pending.length, 1);
  }
  const late = deferred(), looking = sends.check(entry.request, () => late.promise);
  assert.equal(sends.isChecking('request-1'), true); assert.equal(sends.quiet(), false); assert.equal(sends.mayCheck(entry.request, true), false);
  await assert.rejects(sends.check(entry.request, lostReply), /still running/, 'one look at a time');
  assert.deepEqual(stepsOf(sends, entry.request), ['check (not ready)','discard (not ready)']);
  late.resolve(receipt(entry.request)); assert.equal(await looking, 'delivered');
  assert.equal(entry.status, 'delivered'); assert.equal(new ActionState(storage).pending.length, 0);
  assert.equal(sends.quiet(), true); assert.equal(sends.mayCheck(entry.request, true), false, 'settled: nothing left to check');
});

test('the page may look again by itself only at a recorded send; an unknown one waits for a person', async () => {
  const automatic = {automatic:true}, {sends, state} = openTab(store());
  const recorded = beginMessage(sends), unknown = beginMessage(sends, 'worker', 'request-2');
  assert.equal(sends.mayCheck(recorded.request, true, automatic), false, 'still out');
  await sends.send(recorded, request => receipt(request, 'recorded')); await sends.send(unknown, lostReply);
  assert.equal(sends.mayCheck(recorded.request, true, automatic), true);
  assert.equal(sends.mayCheck(unknown.request, true, automatic), false); assert.equal(sends.mayCheck(unknown.request, true), true);
  state.discard(recorded.request);
  assert.equal(recorded.status, 'sent'); assert.equal(sends.mayCheck(recorded.request, true, automatic), false, 'no longer saved');
});

test('without the same access a request can be let go but not checked', async () => {
  const {sends} = openTab(store()), entry = beginMessage(sends);
  await sends.send(entry, lostReply);
  assert.deepEqual(stepsOf(sends, entry.request, false), ['check (not ready)','discard']);
  assert.equal(sends.mayCheck(entry.request, false), false);
  assert.equal(sameAccess(entry.request, context), true);
  for (const other of [undefined, {...context, version:2}, {...context, scope:{...context.scope, viewer:'another-grant'}}])
    assert.equal(sameAccess(entry.request, other), false);
});

test('only a send that was clearly not sent may be tried again, and only a settled one leaves the list', async () => {
  const {sends} = openTab(store()), refused = beginMessage(sends), unknown = beginMessage(sends, 'worker', 'request-2');
  assert.equal(sends.retryable('request-1'), null, 'still out');
  sends.forget('request-1'); assert.equal(sends.entry('request-1'), refused, 'still out');
  await sends.send(refused, () => { throw clearRefusal(); }); await sends.send(unknown, lostReply);
  assert.equal(sends.retryable('request-1'), refused); assert.equal(sends.retryable('request-2'), null);
  sends.forget('request-1'); sends.forget('request-2');
  assert.deepEqual(sends.entries(), [unknown]);
  const again = beginMessage(sends, 'lead', 'request-3');
  assert.equal(again.status, 'sending', 'a new request, begun by the person');
  await sends.send(again, request => receipt(request)); sends.forget('request-3');
  assert.deepEqual(sends.entries(), [unknown], 'delivered');
});

test('a tab that cannot save request IDs safely begins nothing', () => {
  const storage = store(); storage.setItem('plane.pending-actions.v1', '{damaged');
  const {sends} = openTab(storage), row = {kind:'message', scope:context.scope, target:{recipient:'lead', task_id:null}};
  assert.equal(sends.mayBegin(row), false); assert.throws(() => beginMessage(sends), /cannot be saved/);
});

// "You decided", "the bot was told" and "it's done" stay three separate facts.
const decide = ({state, decisions}, decision = 'approve', id = '11111111-1111-4111-8111-111111111111', from = ownerPermission) => {
  const target = {permission_id:permissionRecord.permission_id, task_id:nudgeTaskId, scope_sha256:permissionRecord.scope_sha256, release_id:from.release_id};
  const request = state.prepare(from, target, 'Owner reason', id, decision);
  return decisions.begin(from, request, prepared(request));
};
const told = (request, notification, state) => ({...permissionReceipt(request, state), notification});
const choicesOf = (decisions, permission, taskState = 'active', from = ownerPermission) =>
  decisions.choices(from, permission, taskState).map(({decision, ready}) => ready ? decision : decision + ' (not ready)');

test('a decision receipt gives three separate facts, and never says the work is done', () => {
  for (const [decision, state] of [['approve','approved'],['decline','declined'],['approve','revoked']])
    for (const notification of ['received','not_requested','failed','unknown']) {
      const tab = openDecisions(store()), {state:saved, decisions} = tab, request = decide(tab, decision);
      assert.deepEqual(decisions.accept(request, told(request, notification, state)), {decided:state, told:notification, done:'unknown'});
      // The bot not being told yet never undoes the decision; its saved ID stays so that the notice can be checked.
      assert.equal(saved.pending.length, notification === 'unknown' ? 1 : 0, notification);
    }
});

test('a receipt that proves nothing, or claims the work was done, settles nothing', () => {
  for (const wrong of [request => ({...permissionReceipt(request), status:'unknown', permission:null}),
    request => ({...permissionReceipt(request), request_id:'22222222-2222-4222-8222-222222222222'}),
    request => ({...permissionReceipt(request), execution:'completed'}), request => permissionReceipt(request, 'declined'), () => null]) {
    const tab = openDecisions(store()), {state, decisions} = tab, request = decide(tab);
    assert.deepEqual(decisions.accept(request, wrong(request)), {decided:'unknown', told:'unknown', done:'unknown'});
    assert.equal(state.pending.length, 1); assert.equal(decisions.waiting(ownerPermission, permissionRecord), true);
  }
});

test('a lost reply and a clear refusal are told apart, and both keep the saved decision for its receipt', () => {
  const tab = openDecisions(store()), {state, decisions} = tab; decide(tab);
  assert.deepEqual(decisions.afterSendError(Error('lost reply')), {decided:'unknown', told:'unknown', done:'unknown'});
  assert.deepEqual(decisions.afterSendError(clearRefusal()), {decided:'not_started', told:'unknown', done:'unknown'});
  assert.equal(state.pending.length, 1);
  assert.deepEqual(choicesOf(decisions, permissionRecord), ['approve (not ready)','decline (not ready)']);
});

test('a reload in the middle of a decision offers only its receipt until that settles it', () => {
  const storage = store(); decide(openDecisions(storage));
  const {state, decisions} = openDecisions(storage), [{row, sameAccess}] = decisions.saved(ownerPermission);
  assert.equal(sameAccess, true); assert.equal(row.decision, 'approve'); assert.equal(row.body, undefined, 'the reason is never saved');
  assert.deepEqual(choicesOf(decisions, permissionRecord), ['approve (not ready)','decline (not ready)']);
  assert.equal(decisions.accept(row, permissionReceipt(row)).decided, 'approved');
  assert.deepEqual(decisions.saved(ownerPermission), []); assert.equal(state.pending.length, 0);
});

test('an approval whose notice is confirmed late can be revoked meanwhile', () => {
  const tab = openDecisions(store()), {decisions} = tab, request = decide(tab);
  decisions.accept(request, told(request, 'unknown'));
  const approved = permissionReceipt(request).permission;
  assert.deepEqual(choicesOf(decisions, approved), ['revoke']);
  assert.equal(decisions.saved(ownerPermission).length, 1);
  assert.equal(decisions.accept(request, told(request, 'received')).told, 'received');
  assert.deepEqual(decisions.saved(ownerPermission), []);
  decide(tab, 'revoke', '33333333-3333-4333-8333-333333333333', {...ownerPermission, permissions:[approved]});
  assert.deepEqual(choicesOf(decisions, approved), ['revoke (not ready)'], 'a revocation still out holds the next one');
});

test('a decision goes out once, and its saved ID cannot be removed while its reply is out', async () => {
  const tab = openDecisions(store()), {state, decisions} = tab, request = decide(tab), reply = deferred(), out = [];
  const go = () => decisions.send(request, saved => { out.push(saved.request_id); return reply.promise; });
  const sending = go();
  assert.throws(() => decisions.discard(request), /still running/);
  await assert.rejects(go(), /already sent/);
  reply.reject(Error('lost reply')); await assert.rejects(sending, /lost reply/);
  await assert.rejects(go(), /already sent/, 'nor after a lost reply');
  assert.deepEqual(out, [request.request_id]); assert.equal(state.pending.length, 1);
  decisions.discard(request); assert.deepEqual(decisions.saved(ownerPermission), []);
});

test('a used request ID is refused before anything is saved or sent', async () => {
  const tab = openDecisions(store()), {state, decisions} = tab, request = decide(tab);
  await decisions.send(request, () => null); decisions.accept(request, permissionReceipt(request));
  assert.throws(() => decide(tab), /already used/); assert.equal(state.pending.length, 0);
});

test('a decision and a message in one tab are saved apart, and a decision holds back only its own request', () => {
  const storage = store(), {sends} = openTab(storage), tab = openDecisions(storage); decide(tab);
  assert.equal(beginMessage(sends).status, 'sending');
  assert.deepEqual(openTab(storage).sends.earlier().map(row => row.kind), ['message']);
  assert.deepEqual(openDecisions(storage).state.pending.map(row => row.kind), ['permission']);
  const another = {...permissionRecord, permission_id:'perm_' + '9'.repeat(32)};
  assert.deepEqual(choicesOf(tab.decisions, another), ['approve','decline']);
});

test('two decisions at once on one request: the second is refused before it can go out', () => {
  const tab = openDecisions(store()), {decisions} = tab; decide(tab, 'approve');
  assert.throws(() => decide(tab, 'decline', '22222222-2222-4222-8222-222222222222'), /Check the original receipt/);
  assert.deepEqual(decisions.saved(ownerPermission).map(({row}) => row.decision), ['approve']);
});

test('what may be decided follows the recorded state, live work for an approval, and safe storage', () => {
  const {state, decisions} = openDecisions(store());
  assert.deepEqual(choicesOf(decisions, permissionRecord), ['approve','decline']);
  for (const over of ['completed','failed','cancelled', null])
    assert.deepEqual(choicesOf(decisions, permissionRecord, over), ['approve (not ready)','decline'], over);
  for (const settled of ['declined','revoked','unavailable']) assert.deepEqual(choicesOf(decisions, {...permissionRecord, state:settled}), []);
  assert.deepEqual(choicesOf(decisions, {...permissionRecord, state:'approved'}, 'completed'), ['revoke']);
  state.storageError = true;
  assert.deepEqual(choicesOf(decisions, permissionRecord), ['approve (not ready)','decline (not ready)']);
});

test('a decision saved under earlier access stays listed and holds its request, but needs that access to be checked', () => {
  const tab = openDecisions(store()), {decisions} = tab; decide(tab);
  const renewed = {...ownerPermission, scope:{...ownerPermission.scope, viewer:'another-grant'}};
  assert.deepEqual(decisions.saved(renewed).map(({sameAccess}) => sameAccess), [false]);
  assert.equal(decisions.waiting(renewed, permissionRecord), true);
  for (const elsewhere of [{...ownerPermission, task_id:'wi_' + 'f'.repeat(32)},
    ...['workspace','host','fleet'].map(key => ({...ownerPermission, scope:{...ownerPermission.scope, [key]:'other'}}))]) {
    assert.deepEqual(decisions.saved(elsewhere), []); assert.equal(decisions.waiting(elsewhere, permissionRecord), false);
  }
});
