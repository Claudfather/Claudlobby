// The Bots tab's cards (plane/ui/team-bots.js): each bot in plain words, read only, from the inventory read the view
// already makes. The role and model words come from tests/fixtures/bot-words.json, the one file this view and
// claudlobby/plane/team_words.py keep equal (tests/test_plane_bot_words.py).
import assert from 'node:assert/strict';
import test from 'node:test';
import {readFile} from 'node:fs/promises';
import {BOT_TEXT, ROLES, UNKNOWN_LINE, MODELS, MODEL_DEFAULT, inventoryBots, modelWords, createTeamBots} from '../claudlobby/plane/ui/team-bots.js';

const WORDS = JSON.parse(await readFile(new URL('./fixtures/bot-words.json', import.meta.url), 'utf8'));
const LONG = 'For an explicit request from the owner, plan the work, split it into tasks for the engineer and the reviewer, '
  + 'follow each one up and report back in plain words. Ask the owner before each merge, and keep every change on its own branch.';

function dom() {
  const document = {activeElement:null, createElement:tag => new Element(tag)};
  class Element {
    constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.attributes = {}; this.handlers = {}; this.hidden = false;
      this.textContent = ''; this.className = ''; this.parentNode = null; this.disabled = false; }
    adopt(node) { if (node.parentNode) node.parentNode.children = node.parentNode.children.filter(c => c !== node); node.parentNode = this; return node; }
    append(...nodes) { for (const node of nodes) this.children.push(this.adopt(node)); }
    replaceChildren(...nodes) { for (const c of this.children) c.parentNode = null; this.children = []; this.append(...nodes); }
    setAttribute(k, v) { this.attributes[k] = String(v); }
    getAttribute(k) { return this.attributes[k] ?? null; }
    addEventListener(name, fn) { this.handlers[name] = fn; }
    focus() { document.activeElement = this; }
    click() { if (!this.disabled) this.handlers.click?.(); }
  }
  return document;
}
const descendants = node => [node, ...node.children.flatMap(descendants)];
const visible = node => { for (let n = node; n; n = n.parentNode) if (n.hidden) return false; return true; };
const lines = root => descendants(root).filter(n => visible(n) && !n.children.length && n.textContent && n.tagName !== 'BUTTON').map(n => n.textContent);
const labels = root => descendants(root).filter(n => n.tagName === 'BUTTON' && visible(n)).map(n => n.textContent);
const press = (root, text, index = 0) => descendants(root).filter(n => n.tagName === 'BUTTON' && visible(n) && n.textContent === text)[index].click();

const bot = (name, changes = {}) => ({alias:`bot:web-app/${name}`, short:name, model:'claude-opus-4-1', account:'claudlobby', mission:null,
  reports_to:name === 'lead' ? null : 'lead', manages:name === 'lead' ? ['engineer','reviewer'] : [], group:null, permissions_mode:'auto',
  counts:{skills:3, guardrails:5}, last_seen:'2026-12-15T10:00:00Z', ...changes});
const envelope = (bots = [bot('reviewer'), bot('engineer', {model:'sonnet'}), bot('lead', {mission:LONG})]) =>
  ({state:'ok', data:{bots, projects:[], library:[], counts:{bots:bots.length, projects:0, library:0, library_in_use:0}}, provenance:{}});

function view({answers = [envelope()]} = {}) {
  const document = dom(), reads = [];
  let clock = 1000;
  const pending = [];
  const m = createTeamBots({document, now:() => clock, read:fleet => { reads.push(fleet);
    const next = answers.length > 1 ? answers.shift() : answers[0];
    return next instanceof Promise ? next : Promise.resolve(typeof next === 'function' ? next(fleet) : next); }});
  return {m, root:m.element, reads, pending, tick:ms => { clock += ms; }};
}
const flush = () => new Promise(resolve => setTimeout(resolve, 0));

test('the role and model words are the fixture\'s, the ones the starter team uses', () => {
  assert.deepEqual(Object.fromEntries(Object.entries(ROLES).map(([id, r]) => [id, [...r]])), WORDS.roles);
  assert.equal(UNKNOWN_LINE, WORDS.unknown_line);
  assert.deepEqual(MODELS.map(m => [...m]), WORDS.models);
  assert.equal(MODEL_DEFAULT, WORDS.model_default);
  assert.equal(modelWords('claude-opus-4-1'), 'Claude Opus');
  assert.equal(modelWords('SONNET'), 'Claude Sonnet');
  assert.equal(modelWords(null), 'Claude');
  assert.equal(modelWords('gpt'), 'Claude');
});

test('the words are plain: no file names, modes or ids', () => {
  assert.equal(BOT_TEXT.told, 'What it’s told');
  assert.deepEqual([BOT_TEXT.showAll, BOT_TEXT.showLess], ['Show all', 'Show less']);
  assert.equal(BOT_TEXT.runsOn('Claude Opus'), 'Runs on Claude Opus');
  assert.deepEqual([BOT_TEXT.autoOn, BOT_TEXT.autoOff, BOT_TEXT.promptsSkipped], ['Auto mode on', 'Auto mode off', 'Permission prompts skipped']);
  assert.equal(BOT_TEXT.unread, 'Couldn’t read this team’s bots just now.');
});

test('the read: the lead first, then its team by name; each in plain words; an unusable read is none', () => {
  const bots = inventoryBots(envelope());
  assert.deepEqual(bots.map(b => b.id), ['lead','engineer','reviewer']);
  assert.deepEqual(bots[0], {id:'lead', title:'Lead', line:WORDS.roles.lead[1], model:'Claude Opus', mode:'Auto mode on', mission:LONG});
  assert.equal(bots[1].model, 'Claude Sonnet');
  assert.equal(bots[2].mission, null);
  const modes = mode => inventoryBots(envelope([bot('lead', {permissions_mode:mode})]))[0].mode;
  assert.equal(modes('auto'), 'Auto mode on');
  for (const mode of ['default','acceptEdits','plan','dontAsk']) assert.equal(modes(mode), 'Auto mode off', mode);
  for (const mode of ['bypassPermissions','dangerously_skip']) assert.equal(modes(mode), 'Permission prompts skipped', mode);
  assert.equal(modes(null), null);
  const helper = inventoryBots(envelope([bot('scout-2')]))[0];
  assert.deepEqual([helper.title, helper.line], ['Scout 2', WORDS.unknown_line], 'a bot with no words of its own: its name in title case');
  assert.deepEqual(inventoryBots(envelope([])), []);
  // One odd field never blanks the team: a long paragraph is cut, and a value of the wrong kind is left out.
  const odd = inventoryBots(envelope([bot('lead', {mission:'x'.repeat(5000), model:3, permissions_mode:7}), bot('engineer', {mission:42})]));
  assert.equal(odd[0].mission.length, 4000); assert.equal(odd[0].model, 'Claude'); assert.equal(odd[0].mode, null);
  assert.equal(odd[1].mission, null);
  for (const bad of [null, {state:'unavailable'}, {state:'ok', data:{}}, {state:'ok', data:{bots:'x'}},
    envelope([{...bot('lead'), alias:7}]),
    envelope([bot('lead'), bot('lead')]), envelope([{...bot('lead'), alias:'bot:web-app/Bad Name'}]),
    envelope(Array.from({length:65}, (_, i) => bot('b' + i)))])
    assert.equal(inventoryBots(bad), null, JSON.stringify(bad)?.slice(0, 120));
});

test('each bot shows as a card: role, what it does, model and mode, and what it\'s told behind Show all', async () => {
  const v = view();
  v.m.refresh({fleet:'web-app', shown:true}); await flush();
  assert.equal(v.root.hidden, false);
  const text = lines(v.root);
  assert.deepEqual(text.slice(0, 5), ['Lead', WORDS.roles.lead[1], 'Runs on Claude Opus · Auto mode on', 'What it’s told', LONG.slice(0, LONG.lastIndexOf(' ', 180)) + '…']);
  assert.ok(text.includes('Engineer') && text.includes('Runs on Claude Sonnet · Auto mode on'));
  assert.deepEqual(labels(v.root), ['Show all'], 'only a long paragraph has Show all; a bot told nothing more has no section');
  press(v.root, 'Show all');
  assert.ok(lines(v.root).includes(LONG));
  assert.deepEqual(labels(v.root), ['Show less']);
  press(v.root, 'Show less');
  assert.equal(lines(v.root).includes(LONG), false);
  // No plumbing: never an alias, the team's file name, the account, a raw model or a mode's own name.
  const all = descendants(v.root).map(n => n.textContent).join('\n');
  for (const word of ['bot:', 'web-app', 'claudlobby', 'claude-opus', 'acceptEdits', 'auto\n', 'skills', 'guardrails']) assert.equal(all.includes(word), false, word);
});

test('it reads only while the Bots tab shows one team, once a minute at most, and again for another team', async () => {
  const v = view();
  v.m.refresh({fleet:'web-app', shown:false}); await flush();
  assert.deepEqual(v.reads, []);
  v.m.refresh({fleet:'all', shown:true}); await flush();
  assert.deepEqual(v.reads, [], 'every team at once: no cards');
  assert.equal(v.root.hidden, true);
  v.m.refresh({fleet:'web-app', shown:true}); v.m.refresh({fleet:'web-app', shown:true}); await flush();
  assert.deepEqual(v.reads, ['web-app'], 'one read at a time');
  v.tick(30000); v.m.refresh({fleet:'web-app', shown:true}); await flush();
  assert.deepEqual(v.reads, ['web-app']);
  v.tick(31000); v.m.refresh({fleet:'web-app', shown:true}); await flush();
  assert.deepEqual(v.reads, ['web-app','web-app']);
  v.m.refresh({fleet:'shop', shown:true});
  assert.equal(v.root.hidden, true, 'another team\'s cards never show under this one');
  await flush();
  assert.deepEqual(v.reads, ['web-app','web-app','shop']);
});

test('an answer for a team no longer chosen is dropped; a failed read keeps the cards shown, or says so when there are none', async () => {
  let release;
  const slow = new Promise(resolve => { release = resolve; });
  const v = view({answers:[slow, envelope([bot('lead', {mission:'Shop work.'})])]});
  v.m.refresh({fleet:'web-app', shown:true});
  v.m.refresh({fleet:'shop', shown:true}); await flush();
  release(envelope()); await flush();
  assert.deepEqual(lines(v.root).slice(-1), ['Shop work.'], 'the shop team\'s answer, not the late one');
  const failing = view({answers:[envelope(), {state:'unavailable'}]});
  failing.m.refresh({fleet:'web-app', shown:true}); await flush();
  failing.tick(61000); failing.m.refresh({fleet:'web-app', shown:true}); await flush();
  assert.ok(lines(failing.root).includes('Lead'), 'a failed refresh keeps what was shown');
  const none = view({answers:[() => { throw new Error('down'); }, envelope()]});
  none.m.refresh({fleet:'web-app', shown:true}); await flush();
  assert.deepEqual(lines(none.root), ['Couldn’t read this team’s bots just now.']);
  none.tick(5000); none.m.refresh({fleet:'web-app', shown:true}); await flush();
  assert.equal(none.reads.length, 1, 'a failed read waits a few seconds before the next');
  none.tick(6000); none.m.refresh({fleet:'web-app', shown:true}); await flush();
  assert.equal(none.reads.length, 2, 'then tries again, not a whole minute later');
  assert.ok(lines(none.root).includes('Lead'));
});

test('every string is text, never markup', async () => {
  const v = view({answers:[envelope([bot('lead', {mission:'<img src=x onerror=alert(1)>'})])]});
  v.m.refresh({fleet:'web-app', shown:true}); await flush();
  assert.ok(lines(v.root).includes('<img src=x onerror=alert(1)>'));
  assert.equal(descendants(v.root).some(n => n.tagName === 'IMG'), false);
});
