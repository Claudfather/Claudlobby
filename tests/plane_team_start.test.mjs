// The Bots step's team start (team-start.js): Start team (no goal: the lead asks in Rooms), and where a start stands.
import assert from 'node:assert/strict';
import test from 'node:test';
import {readFile} from 'node:fs/promises';
const {createTeamStart, withoutUncarried, stateKind, TEAM_START_TEXT, TEAM_STATE_TEXT, TEAM_STATUS, TEAM_REASON_TEXT,
  TEAM_OUTCOME_TEXT, SEND_OUTCOME_TEXT, FINISH_OUTCOME_TEXT, PROJECT_EXISTS_HELP, TEAM_RUN_REASONS, SLOW_AFTER}
  = await import(new URL('../claudlobby/plane/ui/team-start.js', import.meta.url));
const css = await readFile(new URL('../claudlobby/plane/ui/workspace.css', import.meta.url), 'utf8');
const flush = async () => { for (let i = 0; i < 4; i++) await new Promise(r => setImmediate(r)); };

function dom() {
  const document = {activeElement:null, createElement:tag => new Element(tag)};
  class Element {
    constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.dataset = {}; this.attributes = {};
      this.handlers = {}; this.hidden = false; this.disabled = false; this.className = ''; this._text = ''; this.open = false;
      this.value = ''; }
    get textContent() { return this.children.length ? this.children.map(c => c.textContent).join('') : this._text; }
    set textContent(value) { this.children = []; this._text = String(value); }
    append(...nodes) { for (const node of nodes) { node.parentNode = this; this.children.push(node); } }
    replaceChildren(...nodes) { this.children = []; this._text = ''; this.append(...nodes); }
    setAttribute(k, v) { this.attributes[k] = String(v); }
    getAttribute(k) { return this.attributes[k] ?? null; }
    addEventListener(name, fn) { this.handlers[name] = fn; }
    click() { if (this.tagName === 'SUMMARY') { this.parentNode.open = !this.parentNode.open; return; }
      if (!this.disabled) this.handlers.click?.(); }
    focus() { document.activeElement = this; }
  }
  return document;
}
const all = node => [node, ...node.children.flatMap(all)];
// What a person sees: not hidden, and inside a closed <details> only its <summary>.
const shown = node => node.hidden ? [] : [node, ...(node.tagName === 'DETAILS' && !node.open
  ? node.children.filter(c => c.tagName === 'SUMMARY') : node.children).flatMap(shown)];
const leaves = root => shown(root).filter(n => !n.children.length && n.textContent).map(n => n.textContent);
const button = (root, label) => shown(root).find(n => n.tagName === 'BUTTON' && n.textContent === label);
const open = root => { for (const node of all(root)) if (node.tagName === 'DETAILS' && !node.hidden) node.open = true; };

const KEY = 'claudlobby:team-goal:user:workspace:computer';
const RID = '00000000-0000-4000-8000-000000000077';
const memory = () => { const map = new Map();
  return {map, getItem:k => map.has(k) ? map.get(k) : null, setItem:(k, v) => map.set(k, String(v)), removeItem:k => map.delete(k)}; };
// After Claude is linked, on the workspace page, with no team: Start team.
const BASE = Object.freeze({start:{state:'none'}, teams:0, step:true, linked:true, canRun:true, live:true, chart:false});
const ended = (outcome, reason = null) => ({type:'claudfather.workspace.run-ended', version:1, run:'team', outcome, reason});
function harness({storage = memory(), input = {}, answer = true, clock = {t:1_000_000}} = {}) {
  const document = dom(), requests = [], copies = [], timers = [], handed = [];
  let current = {...BASE, ...input};
  const ts = createTeamStart({storage, storageKey:KEY, request:(...args) => { requests.push(args); return answer; },
    onHanded:() => handed.push(true), copyText:async text => { copies.push(text); }, now:() => clock.t, stopAfter:10000,
    setTimeout:(fn, ms) => { const timer = {fn, ms, active:true}; timers.push(timer); return timer; },
    clearTimeout:timer => { if (timer) timer.active = false; }, onChange:() => ts.render(current)});
  const chart = document.createElement('div'); chart.className = 'team-chart';
  const root = ts.build(document, chart);
  ts.render(current);
  return {ts, root, chart, storage, requests, copies, timers, clock, document, handed,
    set(next) { current = {...current, ...next}; ts.render(current); },
    fire(ms) { for (const timer of timers.filter(x => x.active && x.ms <= ms)) { timer.active = false; timer.fn(); } }};
}

test('before Claude is linked: only the starter team, and no button (Link Claude is the Claude part\'s, on Connectors)', () => {
  const h = harness({input:{linked:false, chart:true}});
  assert.deepEqual(leaves(h.root), []); assert.equal(h.root.hidden, false); assert.equal(h.chart.hidden, false);
  assert.equal(shown(h.root).some(n => n.tagName === 'BUTTON'), false);
  assert.equal('link' in TEAM_START_TEXT, false, 'the step has no Link Claude of its own');
});

test('after Claude is linked: Start team with no goal box, which asks the page with no goal, once', () => {
  const h = harness();
  assert.deepEqual(leaves(h.root), ['Start team', 'Starts your three bots. Your lead will ask you in Rooms what to work on.']);
  assert.equal(all(h.root).some(n => n.tagName === 'TEXTAREA' || n.tagName === 'INPUT'), false, 'no goal to type');
  assert.equal(button(h.root, 'Start team').disabled, false, 'nothing to fill in first');
  button(h.root, 'Start team').click();
  assert.deepEqual(h.requests, [[]], 'the view sends no goal');
  assert.ok(leaves(h.root).includes('Waiting for your OK on this page…'));
  assert.equal(button(h.root, 'Start team').disabled, true);
  button(h.root, 'Start team').click(); assert.equal(h.requests.length, 1, 'a double press asks once');
  assert.equal(button(h.root, 'Stop waiting'), undefined, 'Stop waiting only once the wait has lasted');
  h.fire(10000);
  button(h.root, 'Stop waiting').click();
  assert.equal(leaves(h.root).includes('Waiting for your OK on this page…'), false);
  assert.equal(button(h.root, 'Start team').disabled, false, 'Start team again');
  // A page that could not be asked: nothing waits.
  const lost = harness({answer:false}); button(lost.root, 'Start team').click();
  assert.equal(button(lost.root, 'Start team').disabled, false);
  assert.equal(leaves(lost.root).includes('Waiting for your OK on this page…'), false);
  // Without a live connection nothing can be started.
  h.set({live:false}); assert.equal(button(h.root, 'Start team').disabled, true);
});

test('an approved Start team hands the person to Rooms at once; any other answer leaves them here', () => {
  const h = harness();
  button(h.root, 'Start team').click();
  h.ts.runEnded(ended('approved'));
  assert.deepEqual(h.handed, [true], 'approved: the view goes to Rooms');
  for (const outcome of ['declined', 'timed_out']) {
    const other = harness(); button(other.root, 'Start team').click(); other.ts.runEnded(ended(outcome));
    assert.deepEqual(other.handed, [], outcome);
  }
  const refused = harness(); button(refused.root, 'Start team').click(); refused.ts.runEnded(ended('refused', 'busy'));
  assert.deepEqual(refused.handed, []);
  // Finish starting and Send the goal stay where they are: the team already has its chat.
  const finish = harness({input:{start:{state:'unfinished', request_id:RID}, teams:1, step:false}});
  button(finish.root, 'Finish starting').click(); finish.ts.runEnded(ended('approved'));
  assert.deepEqual(finish.handed, []);
});

test('a goal draft an older view kept is cleared: no goal text stays in this browser', () => {
  const storage = memory(); storage.setItem(KEY, 'Ship the new checkout');
  harness({storage});
  assert.equal(storage.getItem(KEY), null);
});

test('each start state says where it stands and what comes next, with details in a drawer', () => {
  const cases = [
    [{state:'planning'}, ['Getting your team ready…'], []],
    [{state:'launching', request_id:RID}, ['Starting your team… This can take a few minutes. You can leave this page.', 'Details'], ['Request: ' + RID]],
    [{state:'goal_unsent', request_id:RID}, ['Your team is running, but it hasn’t received your goal yet.', 'Send the goal', 'Details'], ['Request: ' + RID]],
    [{state:'unfinished', request_id:RID}, ['Your team is running, but you can’t message it yet.', 'Finish starting', 'Details'], ['Request: ' + RID]],
    [{state:'failed', request_id:RID, line:'This team\'s start stopped before the update began; finish it with Update this computer.'},
      ['Your team couldn’t start.', 'This page can’t fix it yet. Copy the details below; you’ll need them to get help.', 'Details'],
      ['This team\'s start stopped before the update began; finish it with Update this computer.', 'Request: ' + RID, 'Copy details']],
    [{state:'running', request_id:RID, goal:{state:'sent', reason:null}, live:'up'}, ['Your team is working on your goal.', 'Details'], ['Goal: sent to your team.', 'Request: ' + RID]],
    // A start with no goal: its lead asks for one, so there is no goal line at all.
    [{state:'running', request_id:RID, goal:{state:'none', reason:null}, live:'up'}, ['Your team is running.', 'Details'], ['Request: ' + RID]],
    [{state:'running', request_id:RID, goal:{state:'not_sent', reason:'no_room'}, live:'up'}, ['Your team is running.', 'Details'],
      ['Goal: not sent.', 'Reason: no_room', 'Request: ' + RID]],
    // A start that finished says nothing of a team stopped since: running only while its bots are seen up.
    [{state:'running', request_id:RID, goal:{state:'not_sent', reason:'no_room'}, live:'down'}, ['Your team was started.', 'Details'],
      ['Goal: not sent.', 'Reason: no_room', 'Request: ' + RID]],
    [{state:'running', request_id:RID, goal:{state:'sent', reason:null}, live:null}, ['Your team was started.', 'Details'], ['Goal: sent to your team.']],
    [{state:'paused', request_id:null}, ['Your computer reports a state this page doesn’t know yet.',
      'Reload this page. If it stays, update your computer.', 'Details'], ['State: paused']],
  ];
  for (const [start, words, inside] of cases) {
    const h = harness({input:{start, step:false}});
    assert.deepEqual(leaves(h.root), words, start.state);
    assert.equal(button(h.root, 'Start team'), undefined);
    open(h.root);
    for (const line of inside) assert.ok(leaves(h.root).includes(line), start.state + ': ' + line);
    if (start.goal?.state === 'none') assert.equal(leaves(h.root).some(line => line.startsWith('Goal:')), false);
  }
  assert.deepEqual(Object.keys(TEAM_STATUS), ['planning', 'launching', 'goal_unsent', 'unfinished', 'failed', 'running', 'unknown']);
  assert.equal(stateKind(null), 'none'); assert.equal(stateKind({state:'planned'}), 'none', 'an unanswered card: Start team again');
  assert.equal(stateKind({state:'unreadable'}), 'unknown');
});

test('a team started with no goal is never offered Send the goal', () => {
  for (const start of [{state:'unfinished', request_id:RID}, {state:'running', request_id:RID, goal:{state:'none', reason:null}, live:'up'},
    {state:'launching', request_id:RID}]) {
    for (const teams of [0, 1]) {
      const h = harness({input:{start, teams, step:false}});
      assert.equal(button(h.root, 'Send the goal'), undefined, JSON.stringify(start));
    }
  }
});

test('a launch that lasts 15 minutes adds a line, and a page opened again still knows when it began', () => {
  const storage = memory(), clock = {t:1_000_000};
  const h = harness({storage, clock, input:{start:{state:'launching', request_id:RID}, step:false}});
  assert.equal(leaves(h.root).includes(TEAM_STATE_TEXT.slow), false);
  clock.t += SLOW_AFTER;
  h.fire(SLOW_AFTER * 1000 + 50);
  assert.ok(leaves(h.root).includes('This is taking longer than usual. You can leave this page and check back later.'));
  const reopened = harness({storage, clock, input:{start:{state:'launching', request_id:RID}, step:false}});
  assert.ok(leaves(reopened.root).includes(TEAM_STATE_TEXT.slow));
  const other = harness({storage, clock, input:{start:{state:'launching', request_id:'00000000-0000-4000-8000-000000000078'}, step:false}});
  assert.equal(leaves(other.root).includes(TEAM_STATE_TEXT.slow), false, 'a new start begins its own wait');
});

test('Send the goal and Finish starting ask the page with no goal, and their own endings say so', () => {
  for (const [state, label, own] of [['goal_unsent', 'Send the goal', SEND_OUTCOME_TEXT], ['unfinished', 'Finish starting', FINISH_OUTCOME_TEXT]]) {
    const h = harness({input:{start:{state, request_id:RID}, teams:1, step:false}});
    button(h.root, label).click();
    assert.deepEqual(h.requests, [[]], state);
    assert.ok(leaves(h.root).includes('Waiting for your OK on this page…'));
    assert.equal(button(h.root, label).disabled, true);
    h.ts.runEnded(ended('declined'));
    assert.ok(leaves(h.root).includes(own.declined), state);
    button(h.root, label).click();
    h.ts.runEnded(ended('timed_out'));
    assert.ok(leaves(h.root).includes(own.timed_out), state);
    h.set({canRun:false});
    assert.equal(button(h.root, label), undefined, 'only where the page can run it');
  }
  assert.equal(FINISH_OUTCOME_TEXT.timed_out, 'That took too long. Press Finish starting again.');
});

test('every answer the page may give a team run has a line or a read; refused (other) takes Start team away until a new connection', () => {
  assert.deepEqual([...TEAM_RUN_REASONS].sort(), ['busy', 'goal_format', 'goal_unsendable', 'installation_changed', 'no_team', 'not_here',
    'not_linked', 'not_started', 'other', 'preview_lapsed', 'project_exists', 'project_unavailable', 'revision_differs', 'sender_name_refused', 'setup_denied',
    'team_exists', 'team_start_failed', 'use_full_guide']);
  for (const [reason, line] of Object.entries(TEAM_REASON_TEXT)) {
    const h = harness(); button(h.root, 'Start team').click();
    h.ts.runEnded(ended('refused', reason));
    assert.ok(leaves(h.root).includes(line), reason);
    assert.equal(leaves(h.root).includes('Waiting for your OK on this page…'), false, reason + ': the wait ended');
    open(h.root);
    assert.equal(leaves(h.root).includes(PROJECT_EXISTS_HELP), reason === 'project_exists', reason);
  }
  for (const [outcome, line] of Object.entries(TEAM_OUTCOME_TEXT)) {
    const h = harness(); button(h.root, 'Start team').click();
    h.ts.runEnded(ended(outcome));
    assert.ok(leaves(h.root).includes(line), outcome);
  }
  const h = harness(); button(h.root, 'Start team').click();
  h.ts.runEnded(ended('refused', 'other'));
  assert.equal(button(h.root, 'Start team'), undefined);
  assert.ok(leaves(h.root).includes('Open your workspace from the Workspace link to start your team.'));
  h.ts.connectionChanged(); h.set({});
  assert.notEqual(button(h.root, 'Start team'), undefined);
  // The line belongs to the state it came with: once the computer reports something else, the read speaks.
  const moved = harness(); button(moved.root, 'Start team').click();
  moved.ts.runEnded(ended('refused', 'busy'));
  moved.set({start:{state:'launching', request_id:RID}, step:false});
  assert.equal(leaves(moved.root).includes(TEAM_REASON_TEXT.busy), false);
});

test('a computer that could not make the project says so, and Start team can be pressed again', () => {
  const h = harness(); button(h.root, 'Start team').click();
  h.ts.runEnded(ended('refused', 'project_unavailable'));
  assert.ok(leaves(h.root).includes(TEAM_REASON_TEXT.project_unavailable));
  assert.equal(button(h.root, 'Start team').disabled, false);
  button(h.root, 'Start team').click();
  assert.equal(h.requests.length, 2, 'pressed again, it asks again');
});

test('Copy details copies the failure, core\'s line and the request id', async () => {
  const h = harness({input:{start:{state:'failed', request_id:RID, line:'The team file was changed after its start stopped.'}, step:false}});
  open(h.root);
  button(h.root, 'Copy details').click(); await flush();
  assert.deepEqual(h.copies, ['Your team couldn’t start.\nThe team file was changed after its start stopped.\nRequest: ' + RID]);
  assert.ok(leaves(h.root).includes('Copied.'));
});

test('with a team set up, only a start that needs the person stays in the step', () => {
  for (const [start, kept] of [[{state:'running', request_id:RID, goal:{state:'sent', reason:null}}, false],
    [{state:'running', request_id:RID, goal:{state:'none', reason:null}}, false],
    [{state:'planning'}, false], [{state:'running', request_id:RID, goal:{state:'pending', reason:null}}, true],
    [{state:'goal_unsent', request_id:RID}, true], [{state:'unfinished', request_id:RID}, true],
    [{state:'failed', request_id:RID, line:null}, true], [{state:'launching', request_id:RID}, true]]) {
    const h = harness({input:{start, teams:1, step:false}});
    assert.equal(h.root.hidden, !kept, JSON.stringify(start));
  }
});

test('its sentences are plain: no internal names, and every string is set as text', async () => {
  const texts = [TEAM_START_TEXT, TEAM_STATE_TEXT, TEAM_STATUS, TEAM_REASON_TEXT, TEAM_OUTCOME_TEXT, SEND_OUTCOME_TEXT, FINISH_OUTCOME_TEXT]
    .flatMap(Object.values).concat(PROJECT_EXISTS_HELP);
  for (const text of texts) assert.doesNotMatch(text, /\b[a-z]+_[a-z_]+\b|template|local project|request-run|intent|payload|connect/i, text);
  const source = await readFile(new URL('../claudlobby/plane/ui/team-start.js', import.meta.url), 'utf8');
  assert.doesNotMatch(source, /innerHTML|insertAdjacentHTML|outerHTML/);
  assert.equal(withoutUncarried('Ship‮ it \u{1F468}‍\u{1F469}­'), 'Ship it \u{1F468}‍\u{1F469}');
});

test('on a phone the targets are 44px', () => {
  const plain = css.replace(/\/\*[\s\S]*?\*\//g, '');
  assert.match(plain, /\.part-team-start \.pill \{[^}]*min-height:44px/);
  assert.match(plain, /\.part-team-details > summary \{[^}]*min-height:44px/);
  assert.doesNotMatch(plain, /part-team-field|part-team-hint|part-team-counter/, 'the goal box is gone, and so is its style');
});

test('a launch with no request id keeps its time in this page only, and the stored time goes once the launch does', () => {
  const storage = memory(), clock = {t:1_000_000}, key = KEY + ':launching';
  const anonymous = harness({storage, clock, input:{start:{state:'launching', request_id:null}, step:false}});
  assert.equal(storage.getItem(key), null, 'nothing shared');
  clock.t += SLOW_AFTER;
  assert.equal(leaves(harness({storage, clock, input:{start:{state:'launching', request_id:null}, step:false}}).root)
    .includes(TEAM_STATE_TEXT.slow), false, 'another page starts its own wait');
  anonymous.set({}); assert.ok(leaves(anonymous.root).includes(TEAM_STATE_TEXT.slow), 'this page still knows its own');
  const named = harness({storage, clock, input:{start:{state:'launching', request_id:RID}, step:false}});
  assert.equal(JSON.parse(storage.getItem(key)).request_id, RID);
  named.set({start:{state:'running', request_id:RID, goal:{state:'none', reason:null}}});
  assert.equal(storage.getItem(key), null, 'gone with the launch');
  // A page opened after the launch ended drops a marker left behind, once.
  storage.setItem(key, JSON.stringify({request_id:RID, at:clock.t}));
  harness({storage, clock, input:{start:{state:'none'}}});
  assert.equal(storage.getItem(key), null);
});

test('the step\'s box takes no place in the layout: with no team start the starter team sits in the Bots row as before', () => {
  const plain = css.replace(/\/\*[\s\S]*?\*\//g, '');
  assert.match(plain, /\.workspace-parts \.part-team-start \{ display:contents; \}/);
  assert.doesNotMatch(plain, /\.part-team-start \.part-team \{/, 'the starter team keeps its own spacing');
  const h = harness({input:{start:null, step:true, linked:false, canRun:false, chart:true}});
  assert.equal(h.root.hidden, false);
  assert.deepEqual(h.root.children.filter(n => !n.hidden), [h.chart], 'only the starter team shows');
});

test('busy and team_exists before any card: once the read says the team is launching or running, the read speaks', () => {
  for (const [reason, start, teams, line] of [
    ['busy', {state:'launching', request_id:RID}, 0, TEAM_STATE_TEXT.launching],
    ['team_exists', {state:'goal_unsent', request_id:RID}, 1, TEAM_STATE_TEXT.goal_unsent],
    ['team_exists', {state:'running', request_id:RID, goal:{state:'pending', reason:null}, live:'up'}, 1, TEAM_STATE_TEXT.runningOnly]]) {
    const h = harness(); button(h.root, 'Start team').click();
    h.ts.runEnded(ended('refused', reason));
    assert.ok(leaves(h.root).includes(TEAM_REASON_TEXT[reason]), reason + ': said at once');
    h.set({start, teams, step:false}); // the one fresh read after the answer
    assert.equal(leaves(h.root).includes(TEAM_REASON_TEXT[reason]), false, reason);
    assert.equal(leaves(h.root)[0], line, reason);
  }
  // An update that is not this team's start: the read still says none, so the line stays, and it fits.
  const h = harness(); button(h.root, 'Start team').click();
  h.ts.runEnded(ended('refused', 'busy')); h.set({});
  assert.ok(leaves(h.root).includes('Your computer is finishing an update. Try again in a few minutes.'));
});
