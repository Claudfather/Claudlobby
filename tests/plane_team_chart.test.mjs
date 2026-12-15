// The starter team chart (team-chart.js): drawn from the computer's starter team read, read-only, kept in memory only.
import assert from 'node:assert/strict';
import test from 'node:test';
import {readFile} from 'node:fs/promises';
const {createTeamChart, teamAnswer, sections, TEAM_TEXT, GROUP_TEXT, runsOn, routinesLine, collapsedLine, instructionsNote,
  loadingLine, withoutGeneratorComment} = await import(new URL('../claudlobby/plane/ui/team-chart.js', import.meta.url));
const source = await readFile(new URL('../claudlobby/plane/ui/team-chart.js', import.meta.url), 'utf8');
const css = await readFile(new URL('../claudlobby/plane/ui/workspace.css', import.meta.url), 'utf8');
const flush = async () => { for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r)); };

function dom() {
  const document = {activeElement:null, createElement:tag => new Element(tag)};
  class Element {
    constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.dataset = {}; this.attributes = {};
      this.handlers = {}; this.hidden = false; this.disabled = false; this.className = ''; this._text = ''; this.open = false; this.scrolled = 0; }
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
const byClass = (root, name) => all(root).filter(n => n.className.split(' ').includes(name));
const button = (root, label) => shown(root).find(n => n.tagName === 'BUTTON' && n.textContent === label);

const member = (id, reports_to, extra = {}) => ({id, title:id[0].toUpperCase() + id.slice(1), line:`${id} line`, reports_to,
  model:'Claude Sonnet', shown:[{group:'knows', name:'local-project', line:'Knows a folder.'}, {group:'rules', name:'no-push-main', line:'Own branch.'}],
  routines:5, ...extra});
const TEAM = members => ({version:1, team:{state:'not_started', template:'local-project', revision:'r1:' + 'a'.repeat(64), owner:'You',
  can:['Change files in your project folder.'], asks_first:['deploying'], members}});
const STARTER = TEAM([member('lead', null, {model:'Claude Opus'}), member('engineer', 'lead'), member('reviewer', 'lead')]);
const TEXT = '# lead — x\n\nintro\n## Fleet Mission\nApproved goal: the first goal you give your team.\n## status\nmore\n';
const reply = (bot, text = TEXT, revision = STARTER.team.revision) => ({version:1, bot, revision, text});

function harness({answer = STARTER, texts = bot => reply(bot), variant = 'parts', state = 'ready', onChange} = {}) {
  const document = dom(), calls = [];
  let snapshot = {state, epoch:1, readOnly:false};
  const client = {snapshot:() => snapshot,
    setupTeam:async () => { calls.push('team'); return typeof answer === 'function' ? answer() : answer; },
    setupInstructions:async bot => { calls.push(bot); return texts(bot); }};
  const chart = createTeamChart({document, client, variant, onChange});
  const move = next => { snapshot = {...snapshot, ...next}; chart.connectionChanged(snapshot); };
  return {document, client, chart, calls, move, root:chart.root, instructions:calls => calls.filter(c => c !== 'team')};
}

test('the chart draws "You", the lead under it and the workers under the lead, at 1, 3 and 7 members', async () => {
  for (const members of [[member('lead', null)], STARTER.team.members,
    [member('lead', null), ...['a', 'b', 'c', 'd', 'e', 'f'].map(n => member('worker-' + n, 'lead'))]]) {
    const h = harness({answer:TEAM(members)});
    assert.equal(await h.chart.load(), true); assert.equal(h.root.hidden, false);
    const tree = byClass(h.root, 'team-chart-tree')[0];
    assert.equal(tree.getAttribute('role'), 'list');
    const owner = tree.children[0];
    assert.equal(owner.getAttribute('aria-level'), '1'); assert.equal(byClass(owner, 'team-chart-you')[0].textContent, 'You');
    const nodes = all(tree).filter(n => n.dataset.bot);
    assert.deepEqual(nodes.map(n => [n.dataset.bot, n.getAttribute('aria-level')]),
      members.map(m => [m.id, m.reports_to ? '3' : '2']));
    for (const node of nodes) assert.ok(leaves(node).includes(TEAM_TEXT.notStarted), 'every card says Not started in words');
  }
  // Workers sit side by side only when the screen is wide enough; at phone width the chart stays one indented list.
  assert.match(css, /@media\(min-width:761px\)\s*\{[^}]*\.team-chart-branch \.team-chart-branch \{ grid-template-columns:repeat\(auto-fit,minmax\(200px,1fr\)\)/);
  assert.doesNotMatch(css.slice(css.indexOf('.team-chart {')), /presence|--status-ok/, 'nothing in the chart looks running');
});

test('compact by default: titles, lines and "Not started"; equipment, model and promises wait behind their disclosures', async () => {
  const h = harness(); await h.chart.load();
  const seen = leaves(h.root);
  assert.equal(seen[0], TEAM_TEXT.banner); assert.equal(TEAM_TEXT.banner, 'Your starter team. Nothing is running yet.');
  assert.equal(seen[1], TEAM_TEXT.canSummary, 'the one line is followed by the disclosure');
  assert.equal(TEAM_TEXT.starts, undefined, 'one plain line, not a second one saying the same');
  for (const hidden of ['Change files in your project folder.', 'deploying', runsOn('Claude Opus'), 'Knows a folder.',
    routinesLine(5), TEAM_TEXT.read]) assert.equal(seen.includes(hidden), false, hidden);
  assert.ok(seen.includes(TEAM_TEXT.canSummary) && seen.filter(t => t === TEAM_TEXT.equipped).length === 3);
  const lead = all(h.root).find(n => n.dataset.bot === 'lead').children[0]; // its card, without the workers under it
  all(lead).find(n => n.tagName === 'SUMMARY').click();
  const opened = leaves(lead);
  assert.deepEqual(opened.slice(opened.indexOf(TEAM_TEXT.equipped)),
    [TEAM_TEXT.equipped, runsOn('Claude Opus'), GROUP_TEXT.knows, 'Knows a folder.', GROUP_TEXT.rules, 'Own branch.', routinesLine(5), TEAM_TEXT.read]);
  all(h.root).find(n => n.tagName === 'SUMMARY' && n.textContent === TEAM_TEXT.canSummary).click();
  assert.deepEqual(leaves(byClass(h.root, 'team-chart-promises')[0]),
    [TEAM_TEXT.canSummary, TEAM_TEXT.can, 'Change files in your project folder.', TEAM_TEXT.asks, 'deploying']);
  // The guided step says what comes next.
  const g = harness({variant:'guided'}); await g.chart.load();
  assert.deepEqual(leaves(g.root).slice(0, 2), [TEAM_TEXT.banner, TEAM_TEXT.guided]);
});

test('library text is only ever text', async () => {
  const evil = '<script>alert(1)</script><img src=x onerror=alert(1)>';
  const h = harness({answer:TEAM([member('lead', null, {line:evil, shown:[{group:'can', name:'x', line:evil}]})]),
    texts:bot => reply(bot, `# lead\n## ${evil}\n${evil}\n`, 'r1:' + 'a'.repeat(64))});
  await h.chart.load();
  assert.ok(all(h.root).some(n => n.textContent === evil));
  assert.equal(all(h.root).some(n => ['SCRIPT', 'IMG'].includes(n.tagName)), false);
  assert.doesNotMatch(source, /innerHTML|outerHTML|insertAdjacentHTML|\.html\(/);
});

test('an answer the view cannot draw whole is not drawn', () => {
  assert.equal(teamAnswer({version:1, team:null}), null);
  for (const bad of [null, {}, {version:2, team:null}, TEAM([]), TEAM([member('lead', 'nobody')]), TEAM([member('Lead', null)]),
    TEAM([member('lead', null), member('lead', null)]), TEAM([member('lead', null, {shown:Array(9).fill({group:'knows', name:'x', line:'y'})})]),
    TEAM([member('lead', null, {shown:[{group:'other', name:'x', line:'y'}]})]), TEAM([member('lead', null, {line:'two\nlines'})]),
    {...STARTER, team:{...STARTER.team, state:'running'}}])
    assert.equal(teamAnswer(bad), undefined, JSON.stringify(bad));
});

test('the composer header comment is hidden in the instructions view only', async () => {
  const comment = '<!-- Generated by Claudlobby from the authored fleet.yaml and library inputs. Edit those sources.\n'
    + '     More words on a second line. -->\n';
  const body = '# lead — x\n\n## Fleet Mission\nGoal.\n';
  const raw = comment + body;
  const h = harness({texts: bot => reply(bot, raw)}); await h.chart.load();
  byClass(h.root, 'team-chart-link')[0].click(); await flush();
  const shownText = () => byClass(byClass(h.root, 'team-chart-instructions')[0], 'team-chart-section').map(b => b.textContent).join('\n');
  assert.equal(shownText(), body);
  assert.doesNotMatch(shownText(), /Generated by|<!--/);
  assert.equal(withoutGeneratorComment(raw), body);
  // Only a leading generator comment goes; the received text and other comments are untouched.
  const later = '# lead\n<!-- Generated by someone later -->\ntext\n', other = '<!-- note -->\n# lead\n';
  assert.equal(withoutGeneratorComment(later), later);
  assert.equal(withoutGeneratorComment(other), other);
  assert.equal(withoutGeneratorComment('<!-- Generated by never closed\n# lead\n'), '<!-- Generated by never closed\n# lead\n');
  // An unclosed header must not let a later comment's closing tag swallow the text between them.
  const swallowed = '<!-- Generated by never closed\n\n# lead\nwords\n<!-- note -->\nmore\n';
  assert.equal(withoutGeneratorComment(swallowed), swallowed);
});

test('the instructions open in place with a contents list; no ids from library text and no hash change', async () => {
  const h = harness(); await h.chart.load();
  const existing = h.document.createElement('div'); existing.id = 'status';
  const link = byClass(h.root, 'team-chart-link')[0];
  link.click(); await flush();
  assert.deepEqual(h.instructions(h.calls), ['lead']);
  assert.equal(byClass(h.root, 'team-chart-main')[0].hidden, true, 'the chart steps aside; no modal and no nested box');
  const reader = byClass(h.root, 'team-chart-instructions')[0];
  assert.equal(h.document.activeElement, button(reader, TEAM_TEXT.back));
  assert.equal(leaves(reader)[1], instructionsNote('Lead'));
  const contents = byClass(reader, 'team-chart-contents')[0];
  assert.deepEqual(shown(contents).filter(n => n.tagName === 'BUTTON').map(n => n.textContent), ['Fleet Mission', 'status']);
  const blocks = byClass(reader, 'team-chart-section');
  assert.equal(blocks.map(b => b.textContent).join('\n'), TEXT, 'every line, in order');
  assert.ok(blocks.every(b => b.tagName === 'PRE' && b.id === undefined && /^\d+$/.test(b.dataset.section)));
  assert.equal(all(h.root).some(n => n.id !== undefined), false, 'no element in the chart carries an id');
  assert.equal(existing.id, 'status');
  shown(contents).find(n => n.tagName === 'BUTTON' && n.textContent === 'status').click();
  assert.equal(blocks[2].scrolled, 1);
  assert.doesNotMatch(source, /location|\.hash|history\./);
  // Back to your team puts focus on the link that opened the text.
  button(reader, TEAM_TEXT.back).click();
  assert.equal(byClass(h.root, 'team-chart-main')[0].hidden, false);
  assert.equal(h.document.activeElement, link);
});

test('texts are kept for this computer and account: a second open reads nothing; a new revision, sign-out or dispose drops them', async () => {
  const h = harness(); await h.chart.load();
  const open = async bot => { all(h.root).find(n => n.dataset.bot === bot).children[0].children.at(-1).children.at(-1).click(); await flush();
    button(byClass(h.root, 'team-chart-instructions')[0], TEAM_TEXT.back).click(); };
  await open('lead'); await open('lead'); await open('engineer');
  assert.deepEqual(h.instructions(h.calls), ['lead', 'engineer']);
  // A renewal passing through keeps everything and reads nothing.
  h.move({state:'renewing'}); h.move({state:'ready'}); await flush();
  assert.deepEqual(h.calls, ['team', 'lead', 'engineer']);
  // A new connection reads the team again; the same revision keeps the texts.
  h.move({state:'ready', epoch:2}); await flush(); assert.deepEqual(h.calls, ['team', 'lead', 'engineer'], 'the host decides when to read');
  await h.chart.load(); await open('lead');
  assert.deepEqual(h.calls, ['team', 'lead', 'engineer', 'team']);
  // A changed revision on a new connection drops them.
  const next = {...STARTER, team:{...STARTER.team, revision:'r2:' + 'b'.repeat(64)}};
  const g = harness({texts:bot => reply(bot, TEXT, g.revision ?? STARTER.team.revision)}); await g.chart.load();
  byClass(g.root, 'team-chart-link')[0].click(); await flush();
  g.client.setupTeam = async () => { g.calls.push('team'); return next; }; g.revision = next.team.revision;
  g.move({epoch:2}); await g.chart.load();
  assert.equal(byClass(g.root, 'team-chart-instructions')[0].hidden, true, 'an open text of the old revision closes');
  byClass(g.root, 'team-chart-link')[0].click(); await flush();
  assert.deepEqual(g.calls, ['team', 'lead', 'team', 'lead']);
  // Sign-out ends this account's view: the chart and its texts go.
  h.move({state:'signed_out'}); assert.equal(h.root.hidden, true); assert.equal(h.chart.shown(), false);
  h.move({state:'ready', epoch:3}); await h.chart.load(); await open('lead');
  assert.deepEqual(h.instructions(h.calls), ['lead', 'engineer', 'lead']);
  h.chart.dispose(); assert.equal(h.root.hidden, true); assert.equal(h.chart.shown(), false);
});

test('a lapse keeps the chart and any open text on screen, says so, and waits for the next connection', async () => {
  const h = harness(); await h.chart.load();
  const links = byClass(h.root, 'team-chart-link').filter(n => n.textContent === TEAM_TEXT.read);
  links[0].click(); await flush();
  const reader = byClass(h.root, 'team-chart-instructions')[0];
  h.move({state:'expired'});
  assert.equal(reader.hidden, false); assert.ok(leaves(reader).includes('# lead — x\n\nintro'));
  button(reader, TEAM_TEXT.back).click();
  assert.ok(leaves(h.root).includes(TEAM_TEXT.lapsed));
  assert.deepEqual(links.map(link => link.disabled), [false, true, true], 'only a text already fetched still opens');
  h.move({state:'ready', epoch:2}); await h.chart.load();
  assert.equal(leaves(h.root).includes(TEAM_TEXT.lapsed), false);
  assert.deepEqual(links.map(link => link.disabled), [false, false, false]);
});

test('each way an instructions read can end says what happened', async () => {
  const cases = [
    [bot => ({version:1, bot, revision:STARTER.team.revision, too_long:true}), TEAM_TEXT.tooLong, false],
    [() => { throw Object.assign(new Error('refused'), {status:403}); }, TEAM_TEXT.refused, true],
    [() => { throw Object.assign(new Error('lost'), {status:404}); }, TEAM_TEXT.refused, true],
    [() => { throw new Error('timed out'); }, TEAM_TEXT.noAnswer, true],
    [bot => ({version:1, bot:'engineer', revision:STARTER.team.revision, text:'x'}), TEAM_TEXT.refused, true]];
  for (const [texts, line, retry] of cases) {
    const h = harness({texts}); await h.chart.load();
    byClass(h.root, 'team-chart-link')[0].click(); await flush();
    const reader = byClass(h.root, 'team-chart-instructions')[0];
    assert.ok(leaves(reader).includes(line), line);
    assert.equal(!!button(reader, TEAM_TEXT.tryAgain), retry, line);
    if (retry) { button(reader, TEAM_TEXT.tryAgain).click(); await flush(); assert.equal(h.instructions(h.calls).length, 2); }
  }
  // While it loads, the line says whose instructions it is getting.
  let release; const h = harness({texts:() => new Promise((_, reject) => { release = () => reject(new Error('lost')); })}); await h.chart.load();
  byClass(h.root, 'team-chart-link')[0].click(); await flush();
  const reader = byClass(h.root, 'team-chart-instructions')[0], status = byClass(reader, 'team-chart-status')[0];
  assert.equal(status.textContent, loadingLine('Lead')); assert.equal(status.dataset.tone, 'working');
  // A read lost because the connection ended says so, with the workspace's own Connect as the way back.
  h.move({state:'expired'}); release(); await flush();
  assert.equal(status.textContent, TEAM_TEXT.ended);
  assert.equal(button(reader, TEAM_TEXT.tryAgain), undefined);
});

test('a refused, lost or null team read draws nothing and is not retried; a read-only connection never reads', async () => {
  for (const answer of [() => { throw Object.assign(new Error('old core'), {status:404}); }, () => { throw new Error('lost'); },
    {version:1, team:null}, {version:1, team:{}}]) {
    const h = harness({answer}); assert.equal(await h.chart.load(), false);
    assert.equal(h.root.hidden, true); await h.chart.load(); await flush();
    assert.deepEqual(h.calls, ['team'], 'once per connection, never on a timer');
  }
  const h = harness(); h.client.snapshot = () => ({state:'ready', epoch:1, readOnly:true});
  assert.equal(await h.chart.load(), false); assert.deepEqual(h.calls, []);
  assert.doesNotMatch(source, /setInterval|setTimeout/);
});

test('folded in the guided panel: one line naming the team, with Show', async () => {
  const h = harness({variant:'guided'}); await h.chart.load();
  h.chart.collapse(true);
  assert.deepEqual(leaves(h.root), [collapsedLine(['Lead', 'Engineer', 'Reviewer']), TEAM_TEXT.show]);
  assert.equal(collapsedLine(['Lead', 'Engineer', 'Reviewer']), 'Your team: Lead, Engineer, Reviewer');
  button(h.root, TEAM_TEXT.show).click();
  assert.ok(leaves(h.root).includes(TEAM_TEXT.banner));
});

test('the text splits at its section headings and keeps every line', () => {
  assert.deepEqual(sections('# t\nintro\n## A\na\n## B\nb'), [{heading:null, body:'# t\nintro'}, {heading:'A', body:'## A\na'},
    {heading:'B', body:'## B\nb'}]);
  assert.deepEqual(sections('## A\na'), [{heading:'A', body:'## A\na'}]);
});
