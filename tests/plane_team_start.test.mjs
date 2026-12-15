// The Bots step's team start (team-start.js): the goal, Start team, and where a team start stands.
import assert from 'node:assert/strict';
import test from 'node:test';
import {readFile} from 'node:fs/promises';
const {createTeamStart, teamGoal, oneParagraph, withoutUncarried, stateKind, TEAM_START_TEXT, TEAM_STATE_TEXT, TEAM_STATUS, TEAM_REASON_TEXT,
  TEAM_OUTCOME_TEXT, SEND_OUTCOME_TEXT, PROJECT_EXISTS_HELP, TEAM_RUN_REASONS, GOAL_MAX, COUNT_FROM, SLOW_AFTER}
  = await import(new URL('../claudlobby/plane/ui/team-start.js', import.meta.url));
const css = await readFile(new URL('../claudlobby/plane/ui/workspace.css', import.meta.url), 'utf8');
const flush = async () => { for (let i = 0; i < 4; i++) await new Promise(r => setImmediate(r)); };

function dom() {
  const document = {activeElement:null, createElement:tag => new Element(tag)};
  class Element {
    constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.dataset = {}; this.attributes = {};
      this.handlers = {}; this.hidden = false; this.disabled = false; this.className = ''; this._text = ''; this.open = false;
      this.scrolled = 0; this.value = ''; }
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
    scrollIntoView() { this.scrolled++; }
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
// After Claude is linked, on the workspace page, with no team: the goal and Start team.
const BASE = Object.freeze({start:{state:'none'}, teams:0, step:true, offerLink:false, linked:true, canRun:true, live:true, chart:false});
function harness({storage = memory(), input = {}, answer = true, clock = {t:1_000_000}} = {}) {
  const document = dom(), requests = [], copies = [], timers = [];
  let links = 0, current = {...BASE, ...input};
  const ts = createTeamStart({storage, storageKey:KEY, request:goal => { requests.push(goal); return answer; }, onLink:() => { links++; },
    copyText:async text => { copies.push(text); }, now:() => clock.t, stopAfter:10000,
    setTimeout:(fn, ms) => { const timer = {fn, ms, active:true}; timers.push(timer); return timer; },
    clearTimeout:timer => { if (timer) timer.active = false; }, onChange:() => ts.render(current)});
  const chart = document.createElement('div'); chart.className = 'team-chart';
  const root = ts.build(document, chart);
  ts.render(current);
  const field = () => all(root).find(n => n.tagName === 'TEXTAREA');
  return {ts, root, chart, storage, requests, copies, timers, clock, document, field, links:() => links,
    set(next) { current = {...current, ...next}; ts.render(current); },
    type(value) { field().value = value; field().handlers.input(); },
    fire(ms) { for (const timer of timers.filter(x => x.active && x.ms <= ms)) { timer.active = false; timer.fn(); } }};
}

test('the goal follows core\'s rule: one paragraph of 1 to 2000 characters, trimmed, with no control characters', () => {
  assert.deepEqual(teamGoal('  Improve checkout tests  '), {goal:'Improve checkout tests', length:22, problem:null});
  for (const empty of ['', ' \u00a0 ', '\n', undefined, 7]) assert.equal(teamGoal(empty).problem, 'empty', JSON.stringify(empty));
  assert.equal(teamGoal('a'.repeat(GOAL_MAX)).problem, null);
  assert.equal(teamGoal('a'.repeat(GOAL_MAX + 1)).problem, 'long');
  assert.equal(teamGoal('\u{1F600}'.repeat(GOAL_MAX)).problem, null, 'counted in characters (code points), as core counts');
  for (const brk of ['\n', '\r', '\t', '\v', '\f', '\u0085', '\u2028', '\u2029'])
    assert.equal(teamGoal('one' + brk + 'two').problem, 'paragraph', JSON.stringify(brk));
  // Controls, format characters (bidi controls, a soft hyphen, a byte order mark), private use, unassigned code points
  // and lone surrogates, as the team run refuses them.
  for (const bad of ['\u0000', '\u0001', '\u001f', '\u007f', '\u0080', '\u009f', '\ud800', '\udc00', '\u202e', '\u200b',
    '\u00ad', '\ufeff', '\ue000', '\u{F0000}', '\u0378'])
    assert.equal(teamGoal('one' + bad + 'two').problem, 'unsupported', JSON.stringify(bad));
  assert.equal(teamGoal('one\u2028two').problem, 'paragraph', 'a line separator is a line break: Make one paragraph');
  assert.equal(teamGoal('one\u2029two').problem, 'paragraph');
  for (const kept of ['Family \u{1F468}\u200d\u{1F469}\u200d\u{1F467} trip', 'Caf\u00e9 \u4e2d\u6587 \u{1F680}', 'na\u0303o'])
    assert.equal(teamGoal(kept).problem, null, JSON.stringify(kept) + ': the zero-width joiner keeps emoji whole');
  assert.equal(withoutUncarried('Ship\u202e it\ue000 \u{1F468}\u200d\u{1F469}\u00ad'), 'Ship it \u{1F468}\u200d\u{1F469}');
  assert.equal(oneParagraph(' First line \n\n  second\tthird \u2028fourth '), 'First line second third fourth');
  assert.equal(teamGoal(oneParagraph('First\r\nsecond')).problem, null);
});

test('before Claude is linked: the starter team, then one button, which asks for the link and nothing else', () => {
  const h = harness({input:{offerLink:true, linked:false, chart:true}});
  const seen = shown(h.root);
  assert.ok(seen.indexOf(h.chart) >= 0 && seen.indexOf(h.chart) < seen.indexOf(button(h.root, TEAM_START_TEXT.link)), 'the bots first');
  assert.deepEqual(leaves(h.root), ['Link Claude to start your team']);
  assert.equal(shown(h.root).includes(h.field()), false, 'no goal before Claude');
  button(h.root, TEAM_START_TEXT.link).click();
  assert.equal(h.links(), 1); assert.deepEqual(h.requests, []);
  h.set({linkDisabled:true});
  assert.equal(button(h.root, TEAM_START_TEXT.link).disabled, true, 'not a second time while the link is asked for');
  // Where the view does not offer the link (another page, or the Claude part has a line), the step shows only the bots.
  h.set({offerLink:false, linkDisabled:false});
  assert.deepEqual(leaves(h.root), []); assert.equal(h.root.hidden, false); assert.equal(h.chart.hidden, false);
});

test('after Claude is linked: the goal with Start team under it, which asks the page with the trimmed goal, once', () => {
  const h = harness();
  assert.deepEqual(leaves(h.root), ['What should your team work on?', 'Start team', 'You can change this later.']);
  assert.equal(button(h.root, 'Start team').disabled, true, 'nothing to send yet');
  h.type('  Improve checkout tests  ');
  assert.equal(button(h.root, 'Start team').disabled, false);
  button(h.root, 'Start team').click();
  assert.deepEqual(h.requests, ['Improve checkout tests']);
  assert.equal(h.field().value, 'Improve checkout tests', 'the field shows what was sent');
  assert.ok(leaves(h.root).includes('Waiting for your OK on this page…'));
  assert.equal(button(h.root, 'Start team').disabled, true);
  button(h.root, 'Start team').click(); assert.equal(h.requests.length, 1, 'a double press asks once');
  assert.equal(button(h.root, 'Stop waiting'), undefined, 'Stop waiting only once the wait has lasted');
  h.fire(10000);
  button(h.root, 'Stop waiting').click();
  assert.equal(leaves(h.root).includes('Waiting for your OK on this page…'), false);
  assert.equal(button(h.root, 'Start team').disabled, false, 'Start team again');
  // A page that could not be asked: nothing waits.
  const lost = harness({answer:false}); lost.type('Improve checkout tests'); button(lost.root, 'Start team').click();
  assert.equal(button(lost.root, 'Start team').disabled, false);
  assert.equal(leaves(lost.root).includes('Waiting for your OK on this page…'), false);
  // Without a live connection nothing can be started.
  h.set({live:false}); assert.equal(button(h.root, 'Start team').disabled, true);
});

test('the goal\'s draft survives a reload, and a declined card, until the computer reports the start', () => {
  const storage = memory(), clock = {t:1_000_000};
  const first = harness({storage, clock}); first.type('Ship the new checkout');
  assert.equal(storage.getItem(KEY), 'Ship the new checkout');
  const again = harness({storage, clock});
  assert.equal(again.field().value, 'Ship the new checkout');
  button(again.root, 'Start team').click();
  again.ts.runEnded({type:'claudfather.workspace.run-ended', version:1, run:'team', outcome:'declined', reason:null});
  assert.equal(again.field().value, 'Ship the new checkout'); assert.equal(storage.getItem(KEY), 'Ship the new checkout');
  assert.ok(leaves(again.root).includes('Your team wasn’t started.'));
  again.type('Ship the new checkout today');
  assert.equal(leaves(again.root).includes('Your team wasn’t started.'), false, 'typing clears the answer');
  again.set({start:{state:'launching', request_id:RID}, step:false});
  assert.equal(storage.getItem(KEY), null, 'the computer has the goal now');
  assert.equal(harness({storage, clock}).field().value, '');
  // Emptied by the person: nothing kept.
  const emptied = harness({storage}); emptied.type('x'); emptied.type('');
  assert.equal(storage.getItem(KEY), null);
});

test('a goal with line breaks gets a one-paragraph fix; a long goal says so; the counter shows near the limit', () => {
  const h = harness();
  h.type('First line\nsecond line');
  assert.ok(leaves(h.root).includes('Keep it to one paragraph.'));
  assert.equal(h.field().getAttribute('aria-invalid'), 'true');
  assert.equal(button(h.root, 'Start team').disabled, true);
  button(h.root, 'Make one paragraph').click();
  assert.equal(h.field().value, 'First line second line');
  assert.equal(h.document.activeElement, h.field(), 'the field keeps the focus');
  assert.equal(button(h.root, 'Make one paragraph'), undefined);
  assert.equal(leaves(h.root).includes('Keep it to one paragraph.'), false);
  assert.equal(button(h.root, 'Start team').disabled, false);
  h.type('a'.repeat(COUNT_FROM - 1));
  assert.equal(leaves(h.root).some(line => /characters$/.test(line)), false);
  h.type('a'.repeat(COUNT_FROM));
  assert.ok(leaves(h.root).includes('1,800 of 2,000 characters'));
  h.type('a'.repeat(GOAL_MAX + 1));
  assert.ok(leaves(h.root).includes('That’s longer than 2000 characters.'));
  assert.ok(leaves(h.root).includes('2,001 of 2,000 characters'));
  assert.equal(button(h.root, 'Start team').disabled, true);
  h.type('one\u0001two');
  assert.ok(leaves(h.root).includes('Remove hidden or unsupported characters.'));
});

test('each start state says where it stands and what comes next, with details in a drawer', () => {
  const cases = [
    [{state:'planning'}, ['Getting your team ready…'], []],
    [{state:'launching', request_id:RID}, ['Starting your team… This can take a few minutes. You can leave this page.', 'Details'], ['Request: ' + RID]],
    [{state:'goal_unsent', request_id:RID}, ['Your team is running, but it hasn’t received your goal yet.', 'Send the goal', 'Details'], ['Request: ' + RID]],
    [{state:'failed', request_id:RID, line:'This team\'s start stopped before the update began; finish it with Update this computer.'},
      ['Your team couldn’t start.', 'This page can’t fix it yet. Copy the details below; you’ll need them to get help.', 'Details'],
      ['This team\'s start stopped before the update began; finish it with Update this computer.', 'Request: ' + RID, 'Copy details']],
    [{state:'running', request_id:RID, goal:{state:'sent', reason:null}, live:'up'}, ['Your team is working on your goal.', 'Details'], ['Goal: sent to your team.', 'Request: ' + RID]],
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
    assert.equal(shown(h.root).includes(h.field()), false, start.state + ': no goal field');
    assert.equal(button(h.root, 'Start team'), undefined);
    open(h.root);
    for (const line of inside) assert.ok(leaves(h.root).includes(line), start.state + ': ' + line);
  }
  assert.deepEqual(Object.keys(TEAM_STATUS), ['planning', 'launching', 'goal_unsent', 'failed', 'running', 'unknown']);
  assert.equal(stateKind(null), 'none'); assert.equal(stateKind({state:'planned'}), 'none', 'an unanswered card: Start team again');
  assert.equal(stateKind({state:'unreadable'}), 'unknown');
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

test('Send the goal asks the page with no goal, and its own endings say so', () => {
  const h = harness({input:{start:{state:'goal_unsent', request_id:RID}, teams:1, step:false}});
  button(h.root, 'Send the goal').click();
  assert.deepEqual(h.requests, [null]);
  assert.ok(leaves(h.root).includes('Waiting for your OK on this page…'));
  assert.equal(button(h.root, 'Send the goal').disabled, true);
  h.ts.runEnded({run:'team', outcome:'declined', reason:null});
  assert.ok(leaves(h.root).includes('Your goal wasn’t sent.'));
  button(h.root, 'Send the goal').click();
  h.ts.runEnded({run:'team', outcome:'timed_out', reason:null});
  assert.ok(leaves(h.root).includes('That took too long. Press Send the goal again.'));
  h.set({canRun:false});
  assert.equal(button(h.root, 'Send the goal'), undefined, 'only where the page can run it');
});

test('every answer the page may give a team run has a line or a read; refused (other) takes Start team away until a new connection', () => {
  assert.deepEqual([...TEAM_RUN_REASONS].sort(), ['busy', 'goal_format', 'goal_unsendable', 'installation_changed', 'no_team', 'not_here',
    'not_linked', 'not_started', 'other', 'preview_lapsed', 'project_exists', 'project_unavailable', 'revision_differs', 'sender_name_refused', 'setup_denied',
    'team_exists', 'team_start_failed', 'use_full_guide']);
  for (const [reason, line] of Object.entries(TEAM_REASON_TEXT)) {
    const h = harness(); h.type('Improve checkout tests'); button(h.root, 'Start team').click();
    h.ts.runEnded({run:'team', outcome:'refused', reason});
    assert.ok(leaves(h.root).includes(line), reason);
    assert.equal(leaves(h.root).includes('Waiting for your OK on this page…'), false, reason + ': the wait ended');
    open(h.root);
    assert.equal(leaves(h.root).includes(PROJECT_EXISTS_HELP), reason === 'project_exists', reason);
  }
  for (const [outcome, line] of Object.entries(TEAM_OUTCOME_TEXT)) {
    const h = harness(); h.type('x'); button(h.root, 'Start team').click();
    h.ts.runEnded({run:'team', outcome, reason:null});
    assert.ok(leaves(h.root).includes(line), outcome);
  }
  assert.equal(SEND_OUTCOME_TEXT.declined, 'Your goal wasn’t sent.');
  const h = harness(); h.type('Improve checkout tests'); button(h.root, 'Start team').click();
  h.ts.runEnded({run:'team', outcome:'refused', reason:'other'});
  assert.equal(button(h.root, 'Start team'), undefined);
  assert.ok(leaves(h.root).includes('Open your workspace from the Workspace link to start your team.'));
  assert.equal(h.field().value, 'Improve checkout tests', 'the draft stays');
  h.ts.connectionChanged(); h.set({});
  assert.notEqual(button(h.root, 'Start team'), undefined);
  // The line belongs to the state it came with: once the computer reports something else, the read speaks.
  const moved = harness(); moved.type('x'); button(moved.root, 'Start team').click();
  moved.ts.runEnded({run:'team', outcome:'refused', reason:'busy'});
  moved.set({start:{state:'launching', request_id:RID}, step:false});
  assert.equal(leaves(moved.root).includes(TEAM_REASON_TEXT.busy), false);
});

test('a computer that could not make the project says so, and Start team can be pressed again', () => {
  const h = harness(); h.type('Improve checkout tests'); button(h.root, 'Start team').click();
  h.ts.runEnded({run:'team', outcome:'refused', reason:'project_unavailable'});
  assert.equal(TEAM_REASON_TEXT.project_unavailable, 'Your computer couldn’t make the project. Nothing was started. Press Start team to try again.');
  assert.ok(leaves(h.root).includes(TEAM_REASON_TEXT.project_unavailable));
  assert.equal(button(h.root, 'Start team').disabled, false);
  assert.equal(h.field().value, 'Improve checkout tests', 'the draft stays');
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
    [{state:'planning'}, false], [{state:'running', request_id:RID, goal:{state:'pending', reason:null}}, true],
    [{state:'goal_unsent', request_id:RID}, true], [{state:'failed', request_id:RID, line:null}, true],
    [{state:'launching', request_id:RID}, true]]) {
    const h = harness({input:{start, teams:1, step:false}});
    assert.equal(h.root.hidden, !kept, JSON.stringify(start));
  }
});

test('its sentences are plain: no internal names, and every string is set as text', async () => {
  const texts = [TEAM_START_TEXT, TEAM_STATE_TEXT, TEAM_STATUS, TEAM_REASON_TEXT, TEAM_OUTCOME_TEXT, SEND_OUTCOME_TEXT]
    .flatMap(Object.values).concat(PROJECT_EXISTS_HELP);
  for (const text of texts) assert.doesNotMatch(text, /\b[a-z]+_[a-z_]+\b|template|local project|request-run|intent|payload/i, text);
  const source = await readFile(new URL('../claudlobby/plane/ui/team-start.js', import.meta.url), 'utf8');
  assert.doesNotMatch(source, /innerHTML|insertAdjacentHTML|outerHTML/);
});

test('on a phone the targets are 44px, the field does not zoom, and focusing it brings Start team into view', () => {
  const h = harness();
  h.field().handlers.focus();
  const start = button(h.root, 'Start team');
  assert.equal(start.scrolled, 0);
  h.fire(300);
  assert.equal(start.scrolled, 1, 'above the on-screen keyboard');
  const plain = css.replace(/\/\*[\s\S]*?\*\//g, '');
  assert.match(plain, /\.part-team-start \.pill \{[^}]*min-height:44px/);
  assert.match(plain, /\.part-team-details > summary \{[^}]*min-height:44px/);
  // 16px everywhere, not only on narrow screens: a wide phone or a tablet must not zoom in either.
  const field = [...plain.matchAll(/(@media[^{]*\{)?\s*([^{}@]*textarea\.part-team-field)\s*\{([^}]*)\}/g)];
  assert.deepEqual(field.map(([, media, , body]) => [!!media, /font-size:16px/.test(body)]), [[false, true]]);
});

test('without String.prototype.isWellFormed (Safari before 16.4) the goal check still finds a lone surrogate, and never throws', () => {
  const descriptor = Object.getOwnPropertyDescriptor(String.prototype, 'isWellFormed');
  delete String.prototype.isWellFormed;
  try {
    assert.equal(''.isWellFormed, undefined);
    assert.equal(teamGoal('Ship \u{1F680} today').problem, null, 'a pair is well formed');
    for (const bad of ['a\ud800b', 'a\udc00b', 'a\udc00\ud800b', '\u{1F680}\ud800x']) assert.equal(teamGoal(bad).problem, 'unsupported', JSON.stringify(bad));
    const h = harness(); h.type('a\ud800b');
    assert.ok(leaves(h.root).includes('Remove hidden or unsupported characters.'));
  } finally { Object.defineProperty(String.prototype, 'isWellFormed', descriptor); }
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
  named.set({start:{state:'running', request_id:RID, goal:{state:'sent', reason:null}}});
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
  const h = harness({input:{start:null, step:true, offerLink:false, linked:false, canRun:false, chart:true}});
  assert.equal(h.root.hidden, false);
  assert.deepEqual(h.root.children.filter(n => !n.hidden), [h.chart], 'only the starter team shows');
});

test('hidden characters in the goal are named before any press, with one button that removes them', () => {
  const h = harness();
  h.type('Ship the \u202echeckout\ue000 \u{1F468}\u200d\u{1F469}');
  assert.ok(leaves(h.root).includes('Remove hidden or unsupported characters.'));
  assert.equal(button(h.root, 'Start team').disabled, true);
  assert.equal(button(h.root, 'Make one paragraph'), undefined);
  button(h.root, 'Remove them').click();
  assert.equal(h.field().value, 'Ship the checkout \u{1F468}\u200d\u{1F469}');
  assert.equal(h.document.activeElement, h.field());
  assert.equal(leaves(h.root).includes('Remove hidden or unsupported characters.'), false);
  button(h.root, 'Start team').click();
  assert.deepEqual(h.requests, ['Ship the checkout \u{1F468}\u200d\u{1F469}']);
  // Line breaks first, then what is left: each fix in its turn.
  h.ts.runEnded({run:'team', outcome:'declined', reason:null});
  h.type('one\ntwo\u200b');
  button(h.root, 'Make one paragraph').click();
  assert.ok(leaves(h.root).includes('Remove hidden or unsupported characters.'));
  button(h.root, 'Remove them').click();
  assert.equal(h.field().value, 'one two');
});

test('busy and team_exists before any card: once the read says the team is launching or running, the read speaks', () => {
  for (const [reason, start, teams, line] of [
    ['busy', {state:'launching', request_id:RID}, 0, TEAM_STATE_TEXT.launching],
    ['team_exists', {state:'goal_unsent', request_id:RID}, 1, TEAM_STATE_TEXT.goal_unsent],
    ['team_exists', {state:'running', request_id:RID, goal:{state:'pending', reason:null}, live:'up'}, 1, TEAM_STATE_TEXT.runningOnly]]) {
    const h = harness(); h.type('Improve checkout tests'); button(h.root, 'Start team').click();
    h.ts.runEnded({run:'team', outcome:'refused', reason});
    assert.ok(leaves(h.root).includes(TEAM_REASON_TEXT[reason]), reason + ': said at once');
    h.set({start, teams, step:false}); // the one fresh read after the answer
    assert.equal(leaves(h.root).includes(TEAM_REASON_TEXT[reason]), false, reason);
    assert.equal(leaves(h.root)[0], line, reason);
  }
  // An update that is not this team's start: the read still says none, so the line stays, and it fits.
  const h = harness(); h.type('Improve checkout tests'); button(h.root, 'Start team').click();
  h.ts.runEnded({run:'team', outcome:'refused', reason:'busy'}); h.set({});
  assert.ok(leaves(h.root).includes('Your computer is finishing an update. Try again in a few minutes.'));
});
