// The team's projects in the workspace view (plane/ui/team-projects.js): the read it accepts, the words it shows, and
// what a press asks of the page. The shared shapes come from tests/fixtures/team-projects-keys.json, the one file core
// and the website keep equal.
import assert from 'node:assert/strict';
import test from 'node:test';
import {readFile} from 'node:fs/promises';
import {createTeamProjects, projectsRead, projectsChange, PROJECT_TEXT, PROJECT_RUN_REASONS, PROJECT_INTENTS, PROJECT_NAME, FLEET_NAME,
  TEAM_PROJECTS_MAX, LOCAL_MAX} from '../claudlobby/plane/ui/team-projects.js';

const FIXTURE = JSON.parse(await readFile(new URL('./fixtures/team-projects-keys.json', import.meta.url), 'utf8'));
const RID = '00000000-0000-4000-8000-000000000001';

// A small DOM: enough for the view's nodes, buttons, a field and focus.
function dom() {
  const document = {activeElement:null, createElement:tag => new Element(tag)};
  class Element {
    constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.dataset = {}; this.attributes = {}; this.handlers = {};
      this.hidden = false; this._disabled = false; this.value = ''; this.textContent = ''; this.className = ''; this.parentNode = null; }
    set disabled(value) { this._disabled = value; if (value && document.activeElement === this) document.activeElement = null; }
    get disabled() { return this._disabled; }
    adopt(node) { if (node.parentNode) node.parentNode.children = node.parentNode.children.filter(c => c !== node); node.parentNode = this; return node; }
    append(...nodes) { for (const node of nodes) this.children.push(this.adopt(node)); }
    insertBefore(node, ref) { if (node === ref) return; this.adopt(node); const at = ref ? this.children.indexOf(ref) : -1; if (at < 0) this.children.push(node); else this.children.splice(at, 0, node); }
    remove() { if (this.parentNode) this.parentNode.children = this.parentNode.children.filter(c => c !== this); this.parentNode = null; }
    replaceChildren(...nodes) { for (const c of this.children) c.parentNode = null; this.children = []; this.append(...nodes); }
    setAttribute(k, v) { this.attributes[k] = String(v); }
    addEventListener(name, fn) { this.handlers[name] = fn; }
    focus() { document.activeElement = this; }
    click() { if (!this.disabled) this.handlers.click?.(); }
  }
  return document;
}
const descendants = node => [node, ...node.children.flatMap(descendants)];
const visible = node => { for (let n = node; n; n = n.parentNode) if (n.hidden) return false; return true; };
const lines = root => descendants(root).filter(n => visible(n) && !n.children.length && n.textContent && n.tagName !== 'BUTTON').map(n => n.textContent);
const buttons = root => descendants(root).filter(n => n.tagName === 'BUTTON' && visible(n));
const labels = root => buttons(root).map(n => n.textContent);
const press = (root, text, index = 0) => buttons(root).filter(n => n.textContent === text)[index].click();

const project = (name, changes = {}) => ({name, origin:{local:`~/claudfather-projects/${name}.git`}, merge:'ask', tier:'review',
  removable:true, why:null, copies:{lead:'made', engineer:'made', reviewer:'made'}, ...changes});
const team = (changes = {}) => ({fleet:'web-app', editable:null, projects:[project('first-project'), project('notes')],
  change:{state:'none', request_id:null, line:null}, ...changes});
const answer = (changes = {}) => ({version:1, teams:[team()], local:[{name:'first-project', path:'~/claudfather-projects/first-project.git', teams:['web-app']},
  {name:'notes', path:'~/claudfather-projects/notes.git', teams:['web-app']}, {name:'scratch', path:'~/claudfather-projects/scratch.git', teams:[]}], more:false, ...changes});

function view({sent = true} = {}) {
  const document = dom(), asks = [], timers = [];
  let changes = 0;
  const m = createTeamProjects({request:ask => { asks.push(ask); return sent; }, onChange:() => { changes++; },
    words:{waiting:'Waiting for your OK on this page…', stop:'Stop waiting'}, stopAfter:10000,
    setTimeout:(fn, ms) => { const t = {fn, ms, active:true}; timers.push(t); return t; }, clearTimeout:t => { if (t) t.active = false; }});
  const root = m.build(document);
  const draw = (state = {}) => m.render({shown:true, live:true, changing:false, ...state});
  return {m, root, asks, timers, document, draw, changes:() => changes, fire:() => { for (const t of timers.filter(x => x.active)) { t.active = false; t.fn(); } }};
}

test('the words are the owner\'s approved list, with the view\'s apostrophes', () => {
  assert.equal(PROJECT_TEXT.title, 'Projects');
  assert.equal(PROJECT_TEXT.local('notes'), 'notes · on this computer');
  assert.equal(PROJECT_TEXT.github('shop'), 'shop · on GitHub');
  assert.equal(PROJECT_TEXT.githubFixed, 'Projects on GitHub can’t be changed here yet.');
  assert.equal(PROJECT_TEXT.copying, 'Each bot gets its copy as it restarts.');
  assert.equal(PROJECT_TEXT.noCopy(['engineer','lead','reviewer']), 'Getting ready for engineer, lead and reviewer.');
  assert.equal(PROJECT_TEXT.noCopy(['engineer','reviewer']), 'Getting ready for engineer and reviewer.');
  assert.equal(PROJECT_TEXT.noCopy(['lead']), 'Getting ready for lead.');
  assert.equal(PROJECT_TEXT.next, 'Continue');
  assert.deepEqual([PROJECT_TEXT.create, PROJECT_TEXT.add, PROJECT_TEXT.remove], ['New project','Add a project','Remove']);
  assert.equal(PROJECT_TEXT.here, 'Projects on this computer');
  assert.equal(PROJECT_TEXT.noneHere, 'No other projects are on this computer.');
  assert.equal(PROJECT_TEXT.changing, 'Changing your team’s projects. Its bots are restarting.');
  assert.equal(PROJECT_TEXT.edited, 'This team’s settings were changed on the computer, so its projects can’t be changed here.');
  assert.equal(PROJECT_TEXT.folder, 'This team works in a folder, not a project.');
  assert.equal(PROJECT_TEXT.nameLabel, 'Project name');
  assert.equal(PROJECT_TEXT.nameHint, 'Use lowercase letters, numbers and hyphens. Start with a letter.');
  assert.equal(PROJECT_TEXT.hasBar('notes'), 'notes has its own done bar in projects.yaml on the computer. Remove that entry there first.');
});

test('the shared shapes agree with the fixture: intents, name rules, the page request and every refusal', () => {
  const {start, page_request, refusals, read} = FIXTURE;
  assert.deepEqual([...PROJECT_INTENTS], start.intents);
  assert.equal(PROJECT_NAME.source, start.name);
  assert.equal(FLEET_NAME.source, start.fleet);
  assert.deepEqual(start.frame.keys, ['fleet','intent','name']);
  assert.deepEqual(page_request.keys, ['fleet','intent','name','run','type','version']);
  assert.equal(page_request.run, 'project');
  // Every refusal core can end a project run with is one the view accepts; declined is an outcome, not a reason.
  const outcomes = ['declined'];
  for (const code of [...refusals.beforeCard, ...refusals.admission, ...refusals.afterYes].filter(code => !outcomes.includes(code)))
    assert.ok(PROJECT_RUN_REASONS.includes(code), code);
  for (const code of refusals.afterYes.filter(code => !refusals.notPrefixed.includes(code) && !['declined','expired'].includes(code)))
    assert.ok(PROJECT_RUN_REASONS.includes(refusals.readyPrefix + code), refusals.readyPrefix + code);
  for (const own of ['revision_differs','installation_changed','other']) assert.ok(PROJECT_RUN_REASONS.includes(own), own);
  assert.equal(PROJECT_RUN_REASONS.includes('declined'), false);
  assert.equal(new Set(PROJECT_RUN_REASONS).size, PROJECT_RUN_REASONS.length);
  assert.equal(TEAM_PROJECTS_MAX, read.projectsMax);
  assert.equal(LOCAL_MAX, read.localMax);
});

test('the read: exactly the fixture\'s keys at every level, its states, and its caps', () => {
  const {read} = FIXTURE;
  assert.ok(projectsRead(answer()));
  const a = answer();
  assert.deepEqual(Object.keys(a).sort(), read.answer);
  assert.deepEqual(Object.keys(a.teams[0]).sort(), read.team);
  assert.deepEqual(Object.keys(a.teams[0].projects[0]).sort(), read.project);
  assert.deepEqual(Object.keys(a.teams[0].change).sort(), read.change);
  assert.deepEqual(Object.keys(a.local[0]).sort(), read.local);
  for (const editable of read.editable) assert.ok(projectsRead(answer({teams:[team({editable})]})), String(editable));
  for (const why of read.why) assert.ok(projectsRead(answer({teams:[team({projects:[project('a', {why, removable:why === null}), project('b')]})]})), String(why));
  for (const state of read.copyStates) assert.ok(projectsRead(answer({teams:[team({projects:[project('a', {copies:{lead:state}})]})]})), state);
  for (const state of read.changeStates) assert.ok(projectsRead(answer({teams:[team({change:{state, request_id:RID, line:state === 'failed' ? 'x' : null}})]})), state);
  assert.ok(projectsRead(answer({teams:[team({projects:[project('a', {origin:{github:'example-org/a'}})]})]})));
  const bad = [
    {...answer(), extra:1}, (({more, ...rest}) => rest)(answer()), answer({version:2}), answer({more:'no'}),
    answer({teams:[{...team(), extra:1}]}), answer({teams:[team({fleet:'-bad'})]}), answer({teams:[team({editable:'other'})]}),
    answer({teams:[team({change:{state:'stuck', request_id:null, line:null}})]}), answer({teams:[team({change:{state:'done', request_id:'x', line:null}})]}),
    answer({teams:[team({projects:[{...project('a'), extra:1}]})]}), answer({teams:[team({projects:[project('A')]})]}),
    answer({teams:[team({projects:[project('a', {origin:{local:'x', github:'y'}})]})]}), answer({teams:[team({projects:[project('a', {copies:{lead:'cloned'}})]})]}),
    answer({teams:[team({projects:[project('a', {why:'locked'})]})]}), answer({teams:[team({projects:[project('a'), project('a')]})]}),
    answer({teams:[team({projects:Array.from({length:read.projectsMax + 1}, (_, i) => project('p' + i))})]}),
    answer({local:[{name:'a', path:'~/a.git', teams:[], extra:1}]}), answer({local:[{name:'Bad', path:'~/a.git', teams:[]}]}),
    answer({local:[{name:'a', path:'~/a.git', teams:[]}, {name:'a', path:'~/b.git', teams:[]}]}),
    answer({local:[{name:'a', path:'~/a.git', teams:Array.from({length:65}, (_, i) => 't' + i)}]}),
    answer({local:Array.from({length:read.localMax + 1}, (_, i) => ({name:'p' + i, path:'~/p.git', teams:[]}))}), null, [], 'x'];
  for (const value of bad) assert.equal(projectsRead(value), null, JSON.stringify(value)?.slice(0, 160));
});

test('the parts read\'s team.projects_change: the fixture\'s keys and states, or none', () => {
  const {state} = FIXTURE.read;
  assert.deepEqual(state.path, ['team','projects_change']);
  for (const s of state.states) assert.deepEqual(projectsChange({state:s, request_id:RID}), {state:s, request_id:RID});
  assert.deepEqual(projectsChange({state:'changing', request_id:null}), {state:'changing', request_id:null});
  for (const bad of [null, undefined, {state:'none', request_id:null}, {state:'changing'}, {state:'changing', request_id:RID, line:null}, {state:'changing', request_id:'x'}])
    assert.equal(projectsChange(bad), null, JSON.stringify(bad));
});

test('the list: one line per project, where it is kept, its copies, and New project and Add a project', () => {
  const v = view();
  v.m.set(projectsRead(answer({teams:[team({projects:[project('first-project'), project('notes', {copies:{lead:'made', engineer:'missing', reviewer:'missing'}}),
    project('shop', {origin:{github:'example-org/shop'}, removable:false, why:'github_project'})]})]})));
  v.draw();
  assert.equal(v.root.hidden, false);
  assert.deepEqual(lines(v.root), ['Projects','first-project · on this computer','notes · on this computer','Getting ready for engineer and reviewer.',
    'shop · on GitHub','Projects on GitHub can’t be changed here yet.']);
  assert.deepEqual(labels(v.root), ['Remove','Remove','New project','Add a project'], 'no Remove for a GitHub project');
  assert.ok(buttons(v.root).every(b => /\bpill\b/.test(b.className)), 'real buttons');
  // No plumbing: never the team's file name, a path, a repository owner or a copy state's name.
  const text = descendants(v.root).map(n => n.textContent).join('\n');
  for (const word of ['web-app','claudfather-projects','example-org','.git','made','missing','fleet']) assert.equal(text.includes(word), false, word);
});

test('copies being made say so once; a lone project has no Remove; a project with its own done bar says why it has none', () => {
  const v = view();
  v.m.set(projectsRead(answer({teams:[team({projects:[project('first-project', {copies:{lead:'made', engineer:'waiting'}})]})]})));
  v.draw();
  assert.ok(lines(v.root).includes('Each bot gets its copy as it restarts.'));
  assert.deepEqual(labels(v.root), ['New project','Add a project'], 'a team needs one project, so its last has no Remove');
  v.m.set(projectsRead(answer({teams:[team({projects:[project('first-project'), project('notes', {removable:false, why:'project_has_bar'})]})]})));
  v.draw();
  assert.ok(lines(v.root).includes('notes has its own done bar in projects.yaml on the computer. Remove that entry there first.'));
  assert.deepEqual(labels(v.root), ['Remove','New project','Add a project']);
});

test('a team whose projects cannot change here says why in words and offers nothing', () => {
  for (const [editable, words] of [['bot_projects', PROJECT_TEXT.edited], ['team_file_edited', PROJECT_TEXT.edited], ['not_a_project_team', PROJECT_TEXT.folder]]) {
    const v = view();
    v.m.set(projectsRead(answer({teams:[team({editable, projects:editable === 'not_a_project_team' ? [] : [project('a'), project('b')]})]})));
    v.draw();
    assert.ok(lines(v.root).includes(words), editable);
    assert.deepEqual(labels(v.root), [], editable);
  }
});

test('while a change runs the view says so in place and offers nothing; from the parts read or from the list', () => {
  const v = view();
  v.m.set(projectsRead(answer()));
  v.draw({changing:true});
  assert.equal(lines(v.root)[1], 'Changing your team’s projects. Its bots are restarting.');
  assert.deepEqual(labels(v.root), []);
  v.m.set(projectsRead(answer({teams:[team({change:{state:'changing', request_id:RID, line:null}})]})));
  v.draw();
  assert.equal(v.m.changing, true);
  assert.ok(lines(v.root).includes(PROJECT_TEXT.changing));
  assert.deepEqual(labels(v.root), []);
  v.m.set(projectsRead(answer({teams:[team({change:{state:'done', request_id:RID, line:null}})]})));
  v.draw();
  assert.equal(lines(v.root).includes(PROJECT_TEXT.changing), false);
  assert.deepEqual(labels(v.root), ['Remove','Remove','New project','Add a project']);
});

test('New project: the press opens the field with a visible Continue; a name outside the rule asks nothing, a good one asks once', () => {
  const v = view();
  v.m.set(projectsRead(answer())); v.draw();
  const field = descendants(v.root).find(n => n.tagName === 'INPUT');
  assert.equal(visible(field), false);
  assert.equal(labels(v.root).includes('Continue'), false, 'no Continue before the field opens');
  press(v.root, 'New project'); v.draw();
  assert.equal(visible(field), true); assert.equal(v.document.activeElement, field);
  assert.ok(lines(v.root).includes('Project name'));
  assert.deepEqual(labels(v.root), ['Remove','Remove','New project','Add a project','Continue'], 'Continue sits under the field');
  assert.equal(v.asks.length, 0);
  for (const bad of ['', 'Notes', '1notes', 'a'.repeat(41), 'my notes']) {
    field.value = bad; press(v.root, 'Continue'); v.draw();
    assert.equal(v.asks.length, 0, bad);
    assert.equal(descendants(v.root).find(n => n.className === 'part-projects-hint').dataset.invalid, 'true');
  }
  field.handlers.input(); v.draw();
  assert.equal(descendants(v.root).find(n => n.className === 'part-projects-hint').dataset.invalid, 'false', 'typing clears the mark');
  field.value = ' recipes '; press(v.root, 'Continue');
  assert.deepEqual(v.asks, [{intent:'new_project', fleet:'web-app', name:'recipes'}]);
  v.draw();
  assert.ok(lines(v.root).includes('Waiting for your OK on this page…'));
  assert.ok(buttons(v.root).every(b => b.disabled || b.textContent === 'Stop waiting'), 'one press at a time');
  press(v.root, 'Continue'); field.handlers.keydown({key:'Enter', preventDefault() {}});
  assert.equal(v.asks.length, 1, 'a second press asks nothing more');
});

test('New project: Enter sends as Continue does; pressing New project again closes the field and keeps the name', () => {
  const v = view();
  v.m.set(projectsRead(answer())); v.draw();
  const field = descendants(v.root).find(n => n.tagName === 'INPUT');
  press(v.root, 'New project'); v.draw();
  field.value = 'draft';
  press(v.root, 'New project'); v.draw();
  assert.equal(visible(field), false); assert.equal(labels(v.root).includes('Continue'), false);
  assert.equal(v.asks.length, 0, 'closing asks nothing');
  press(v.root, 'New project'); v.draw();
  assert.equal(field.value, 'draft', 'the name typed stays');
  field.value = 'recipes'; field.handlers.keydown({key:'Enter', preventDefault() {}});
  assert.deepEqual(v.asks, [{intent:'new_project', fleet:'web-app', name:'recipes'}]);
});

test('Add a project lists the computer\'s other projects as buttons, or says there are none; a pick asks once', () => {
  const v = view();
  v.m.set(projectsRead(answer())); v.draw();
  press(v.root, 'Add a project'); v.draw();
  assert.ok(lines(v.root).includes('Projects on this computer'));
  assert.deepEqual(labels(v.root), ['Remove','Remove','New project','Add a project','scratch'], 'only a project this team does not have');
  press(v.root, 'scratch');
  assert.deepEqual(v.asks, [{intent:'add_project', fleet:'web-app', name:'scratch'}]);
  const none = view();
  none.m.set(projectsRead(answer({local:[{name:'notes', path:'~/n.git', teams:['web-app']}]}))); none.draw();
  press(none.root, 'Add a project'); none.draw();
  assert.ok(lines(none.root).includes('No other projects are on this computer.'));
  press(none.root, 'Add a project'); none.draw();
  assert.equal(lines(none.root).includes('No other projects are on this computer.'), false, 'pressed again, the list closes');
});

test('Remove asks for exactly that project; Stop waiting shows only once the wait lasted, and ends it', () => {
  const v = view();
  v.m.set(projectsRead(answer())); v.draw();
  press(v.root, 'Remove', 1);
  assert.deepEqual(v.asks, [{intent:'remove_project', fleet:'web-app', name:'notes'}]);
  v.draw();
  assert.equal(labels(v.root).includes('Stop waiting'), false);
  assert.equal(v.timers.filter(t => t.active && t.ms === 10000).length, 1);
  v.fire(); v.draw();
  assert.ok(labels(v.root).includes('Stop waiting'));
  press(v.root, 'Stop waiting'); v.draw();
  assert.equal(lines(v.root).includes('Waiting for your OK on this page…'), false);
  assert.deepEqual(labels(v.root), ['Remove','Remove','New project','Add a project']);
});

test('a press the page did not take changes nothing; its refusal (other) takes the buttons away until a new connection', () => {
  const v = view({sent:false});
  v.m.set(projectsRead(answer())); v.draw();
  press(v.root, 'Remove');
  v.draw();
  assert.equal(lines(v.root).includes('Waiting for your OK on this page…'), false);
  const w = view();
  w.m.set(projectsRead(answer())); w.draw();
  press(w.root, 'Remove');
  w.m.runEnded({run:'project', outcome:'refused', reason:'other'}); w.draw();
  assert.deepEqual(labels(w.root), []);
  assert.ok(lines(w.root).includes('first-project · on this computer'), 'the list stays');
  w.m.connectionChanged(); w.draw();
  assert.equal(w.root.hidden, true, 'a new connection reads again before it draws');
  w.m.set(projectsRead(answer())); w.draw();
  assert.deepEqual(labels(w.root), ['Remove','Remove','New project','Add a project']);
});

test('an approved run closes the field and clears the name; a declined one keeps it for another try', () => {
  const v = view();
  v.m.set(projectsRead(answer())); v.draw();
  press(v.root, 'New project'); const field = descendants(v.root).find(n => n.tagName === 'INPUT');
  field.value = 'recipes'; press(v.root, 'Continue'); v.draw();
  v.m.runEnded({run:'project', outcome:'declined', reason:null}); v.draw();
  assert.equal(visible(field), true); assert.equal(field.value, 'recipes');
  assert.equal(v.document.activeElement, field, 'the name has focus again for another try');
  press(v.root, 'Continue');
  v.m.runEnded({run:'project', outcome:'approved', reason:null}); v.draw();
  assert.equal(visible(field), false); assert.equal(field.value, '');
});

test('nothing is drawn for a computer with more than one team, none, or an unread list', () => {
  const v = view();
  v.draw(); assert.equal(v.root.hidden, true);
  v.m.set(projectsRead(answer({teams:[team(), team({fleet:'other'})]}))); v.draw();
  assert.equal(v.root.hidden, true);
  v.m.set(projectsRead(answer({teams:[]}))); v.draw();
  assert.equal(v.root.hidden, true);
  v.m.set(projectsRead(answer())); v.draw({shown:false});
  assert.equal(v.root.hidden, true);
});

test('a list read again keeps each row\'s node, so keyboard focus stays on its button', () => {
  const v = view();
  v.m.set(projectsRead(answer())); v.draw();
  const target = buttons(v.root).filter(b => b.textContent === 'Remove')[1];
  target.focus();
  v.m.set(projectsRead(answer({teams:[team({projects:[project('first-project'), project('notes'), project('recipes')]})]}))); v.draw();
  assert.equal(buttons(v.root).includes(target), true);
  assert.equal(v.document.activeElement, target);
});

test('every string reaches the page as text: the module never writes markup', async () => {
  const source = await readFile(new URL('../claudlobby/plane/ui/team-projects.js', import.meta.url), 'utf8');
  assert.equal(/innerHTML|outerHTML|insertAdjacentHTML|document\.write/.test(source), false);
  assert.equal(/^import /m.test(source), false, 'it imports nothing, so the publisher pins it as a leaf');
});

test('a press re-checks that the view can carry it: one that lands after the connection dropped asks nothing', () => {
  const v = view();
  v.m.set(projectsRead(answer())); v.draw();
  const remove = buttons(v.root).find(b => b.textContent === 'Remove');
  v.draw({live:false});
  remove.handlers.click(); // as if the press was already on its way when the connection dropped
  assert.deepEqual(v.asks, []);
  v.draw(); press(v.root, 'Add a project'); v.draw(); v.draw({live:false});
  const pick = buttons(v.root).find(b => b.textContent === 'scratch');
  pick.handlers.click();
  assert.deepEqual(v.asks, []);
  v.draw();
  press(v.root, 'scratch');
  assert.deepEqual(v.asks, [{intent:'add_project', fleet:'web-app', name:'scratch'}]);
});

test('a read that failed with no list draws a plain line; loading draws none; a list already shown stays; one team only', () => {
  const v = view();
  v.draw();
  assert.equal(v.root.hidden, true, 'still loading: nothing, no failure line');
  v.m.readFailed(); v.draw();
  assert.equal(v.root.hidden, false);
  assert.deepEqual(lines(v.root), ['Projects', 'Couldn’t read this team’s projects just now.']);
  assert.deepEqual(labels(v.root), []);
  v.draw({shown:false});
  assert.equal(v.root.hidden, true, 'off the page: nothing');
  v.m.set(projectsRead(answer())); v.draw();
  assert.equal(lines(v.root).includes(PROJECT_TEXT.unread), false, 'a good read clears it');
  assert.deepEqual(labels(v.root), ['Remove','Remove','New project','Add a project']);
  v.m.readFailed(); v.draw();
  assert.equal(lines(v.root).includes(PROJECT_TEXT.unread), false, 'a lost read keeps the list already shown');
  v.m.connectionChanged(); v.draw();
  assert.equal(v.root.hidden, true, 'a new connection starts loading again');
  const many = view();
  many.m.set(projectsRead(answer({teams:[team(), team({fleet:'other'})]}))); many.m.readFailed(); many.draw();
  assert.equal(many.root.hidden, true, 'more than one team stays blank');
});

test('a change that ended failed says so in words, from the list or the parts read, and the buttons stay', () => {
  assert.equal(PROJECT_TEXT.unread, 'Couldn’t read this team’s projects just now.');
  assert.equal(PROJECT_TEXT.failed, 'That change didn’t finish. Nothing changed.');
  const v = view();
  v.m.set(projectsRead(answer({teams:[team({change:{state:'failed', request_id:RID, line:null}})]}))); v.draw();
  assert.ok(lines(v.root).includes(PROJECT_TEXT.failed));
  assert.deepEqual(labels(v.root), ['Remove','Remove','New project','Add a project']);
  v.m.set(projectsRead(answer())); v.draw({failed:true});
  assert.ok(lines(v.root).includes(PROJECT_TEXT.failed), 'the parts read says failed, the list has not moved');
  v.m.set(projectsRead(answer({teams:[team({change:{state:'done', request_id:RID, line:null}})]}))); v.draw({failed:true});
  assert.equal(lines(v.root).includes(PROJECT_TEXT.failed), false, 'a newer list that says done wins');
  v.m.set(projectsRead(answer({teams:[team({change:{state:'failed', request_id:RID, line:null}})]}))); v.draw({changing:true});
  assert.ok(lines(v.root).includes(PROJECT_TEXT.changing) && !lines(v.root).includes(PROJECT_TEXT.failed), 'a new change under way replaces it');
});

test('the projects block spans the full width of the card at every width', async () => {
  const css = await readFile(new URL('../claudlobby/plane/ui/workspace.css', import.meta.url), 'utf8');
  const rule = /\.workspace-parts \.part-projects \{([^}]*)\}/.exec(css)?.[1] ?? '';
  assert.match(rule, /grid-column:\s*1 \/ -1/);
  assert.doesNotMatch(rule, /grid-column:\s*2/);
});
