// The starter team as a small org chart: "You" on top, the lead under it and the workers under the lead, before
// Claude and before Launch. Read-only: nothing here edits, stores or starts anything. It is drawn in two places, the
// guided panel's "Meet your team" step (guided-setup.js) and the parts view's Bots row (workspace-parts.js), from the
// computer's starter team read (owner_setup.py SetupEngine.team). Each bot's full instructions (its composed
// CLAUDE.md) open in place from a secondary link (SetupEngine.instructions).
// Every string is set with textContent, so library text can never become markup. Nothing is stored outside this
// instance: the team answer and the instructions already fetched are kept in memory for this computer and this
// signed-in account, dropped on sign-out and on dispose, and kept on screen when the connection lapses.
export const TEAM_TEXT = Object.freeze({
  step:'Meet your team',                                              // S5
  banner:'This is your team. Nothing is running yet.',                // S1
  guided:'Sign in to Claude below, then give them their first goal.', // S6
  starts:'This is the team your workspace will start.',               // S12
  status:'Starter team · not started',                                // S2
  notStarted:'Not started',
  canSummary:'What your team can do', can:'What your team can do:',   // S3
  asks:'It’s told to ask you before:',                                // S4
  equipped:'Equipped with',
  read:'Read its full instructions', back:'Back to your team', show:'Show', tryAgain:'Try again',
  lapsed:'Not connected. Connect again to refresh your team.',        // S13
  ended:'Your connection to this computer ended. Connect again to see these instructions.', // S10a
  tooLong:'These instructions are too long to show here.',            // S10b
  noAnswer:'Your computer didn’t answer. Check that it’s on, then try again.', // S10c
  refused:'Your computer didn’t send these instructions.',            // S10d
  contents:'Sections'});
export const GROUP_TEXT = Object.freeze({knows:'Knows about', can:'Can do', rules:'Rules it follows'}); // G
const GROUPS = Object.keys(GROUP_TEXT);
export const runsOn = model => `Runs on ${model}`;
export const routinesLine = n => `plus ${n} team ${n === 1 ? 'routine' : 'routines'}, listed in its instructions`;
export const collapsedLine = titles => `Your team: ${titles.join(', ')}`; // S7
export const instructionsNote = title => `These are the instructions this computer would give ${title} today. They are long. Your first goal goes where it says “the first goal you give your team”.`; // S8
export const loadingLine = title => `Getting ${title}’s instructions from your computer…`; // S9
const BOT = /^[a-z][a-z0-9-]{0,39}$/;
const text = (value, max) => typeof value === 'string' && value.length > 0 && value.length <= max && !/[\u0000-\u001f\u007f]/.test(value);
const has = (value, fields) => value && typeof value === 'object' && !Array.isArray(value) && fields.every(key => Object.hasOwn(value, key));
const refusal = error => [400,401,403,404,409].includes(error?.status);
// The connection states a read is sent in; the states that keep what is shown (a renewal passing through); and the
// states that end this account's view (its answer and texts are dropped). Every other state is a lapse.
const PASSING = ['renewing','checking','connecting'];
const ENDED = ['denied','signed_out','disposed'];

// The starter team answer: {version:1, team:null} or a team this view can draw whole. Anything else is unusable.
export function teamAnswer(value) {
  if (!has(value, ['version','team']) || value.version !== 1) return undefined;
  if (value.team === null) return null;
  const t = value.team;
  if (!has(t, ['state','revision','owner','can','asks_first','members']) || t.state !== 'not_started' || !text(t.revision, 200)
    || !text(t.owner, 40) || ![t.can, t.asks_first].every(list => Array.isArray(list) && list.length <= 12 && list.every(line => text(line, 200)))
    || !Array.isArray(t.members) || t.members.length < 1 || t.members.length > 16) return undefined;
  const ids = t.members.map(member => member?.id);
  if (new Set(ids).size !== ids.length) return undefined;
  for (const m of t.members) {
    if (!has(m, ['id','title','line','reports_to','model','shown','routines']) || !BOT.test(m.id) || !text(m.title, 60)
      || !text(m.line, 200) || !(m.reports_to === null || ids.includes(m.reports_to) && m.reports_to !== m.id) || !text(m.model, 60)
      || !Array.isArray(m.shown) || m.shown.length > 8 || !Number.isSafeInteger(m.routines) || m.routines < 0
      || m.shown.some(part => !has(part, ['group','name','line']) || !GROUPS.includes(part.group) || !text(part.line, 200))) return undefined;
  }
  return Object.freeze({revision:t.revision, owner:t.owner, can:[...t.can], asks:[...t.asks_first],
    members:t.members.map(m => Object.freeze({id:m.id, title:m.title, line:m.line, reports:m.reports_to, model:m.model,
      shown:m.shown.map(part => Object.freeze({group:part.group, line:part.line})), routines:m.routines}))});
}
// One bot's instructions answer: {state:'ok', text} or {state:'too_long'}; anything else is unusable.
function instructionsAnswer(value, bot) {
  if (!has(value, ['version','bot','revision']) || value.version !== 1 || value.bot !== bot || !text(value.revision, 200)) return null;
  if (value.too_long === true && !Object.hasOwn(value, 'text')) return {state:'too_long', revision:value.revision};
  if (typeof value.text !== 'string' || !value.text.length || Object.hasOwn(value, 'too_long')) return null;
  return {state:'ok', revision:value.revision, text:value.text};
}
// Display only: the composer's leading "<!-- Generated by … -->" header is for editors of the sources, not for a
// person reading what the bot receives. The composed file and the answer kept in memory stay whole.
export function withoutGeneratorComment(value) {
  // The comment must close inside its own leading block (before the first blank line); otherwise the text stays whole.
  const match = /^\s*<!--\s*Generated by (?:(?!\n[^\S\n]*\n)[\s\S])*?-->[^\S\n]*\n?/.exec(value);
  return match ? value.slice(match[0].length) : value;
}
// The text split at its "## " headings: [{heading, body}], the first with no heading.
export function sections(value) {
  const out = [{heading:null, lines:[]}];
  for (const line of value.split('\n')) {
    if (line.startsWith('## ')) out.push({heading:line.slice(3).trim() || 'Section', lines:[line]});
    else out.at(-1).lines.push(line);
  }
  return out.filter((part, index) => index > 0 || part.lines.some(line => line.trim()))
    .map(part => ({heading:part.heading, body:part.lines.join('\n')}));
}

// client: the computer's connected read client (setupTeam, setupInstructions, snapshot). variant: 'guided' (the
// panel's step) or 'parts' (the Bots row). accepts(state): the connection states a read is sent in. enabled(): whether
// the host wants a starter team read now (the parts view only once its own read says no team). onChange: repaint.
export function createTeamChart({document, client, variant = 'parts', accepts = state => ['ready','setup_only'].includes(state),
  enabled = () => true, onChange = () => {}}) {
  let team = null, epoch = null, readFor = null, reading = null, lapsed = false, disposed = false, collapsed = false, open = false;
  let view = null, opener = null; // the bot whose instructions are open, and the link that opened them
  const texts = new Map(); // bot -> {state, revision, text}; 'loading', 'ok', 'too_long', 'ended', 'failed', 'refused'
  const make = (tag, className, value) => { const node = document.createElement(tag); if (className) node.className = className;
    if (value !== undefined) node.textContent = value; return node; };
  const button = (label, className, onClick) => { const node = make('button', className, label); node.type = 'button';
    node.addEventListener('click', () => { if (!node.disabled) onClick(); }); return node; };
  const root = make('div', 'team-chart'); root.dataset.variant = variant; root.hidden = true;
  const main = make('div', 'team-chart-main'), collapsedRow = make('div', 'team-chart-collapsed');
  const collapsedText = make('p', 'team-chart-collapsed-line'), showButton = button(TEAM_TEXT.show, 'pill ghost team-chart-show', () => {
    open = true; paint(); onChange(); });
  collapsedRow.append(collapsedText, showButton);
  const lapseNote = make('p', 'team-chart-lapse', TEAM_TEXT.lapsed); lapseNote.setAttribute('role', 'status');
  const banner = make('div', 'team-chart-banner');
  banner.append(make('p', 'team-chart-banner-line', TEAM_TEXT.banner),
    ...(variant === 'guided' ? [make('p', 'team-chart-banner-line', TEAM_TEXT.guided)] : []),
    make('p', 'team-chart-banner-line', TEAM_TEXT.starts));
  const promises = make('details', 'team-chart-promises'), promisesBody = make('div', 'team-chart-promises-body');
  promises.append(make('summary', '', TEAM_TEXT.canSummary), promisesBody);
  const tree = make('ul', 'team-chart-tree'); tree.setAttribute('role', 'list');
  main.append(banner, lapseNote, promises, tree);
  const reader = make('div', 'team-chart-instructions'); reader.hidden = true;
  root.append(collapsedRow, main, reader);
  const links = new Map(); // bot -> its "Read its full instructions" link

  function drawTeam() {
    promisesBody.replaceChildren();
    if (team.can.length) {
      const list = make('ul', 'team-chart-lines'); list.setAttribute('role', 'list');
      for (const line of team.can) list.append(make('li', '', line));
      promisesBody.append(make('p', 'team-chart-heading', TEAM_TEXT.can), list);
    }
    if (team.asks.length) {
      const list = make('ul', 'team-chart-lines'); list.setAttribute('role', 'list');
      for (const line of team.asks) list.append(make('li', '', line));
      promisesBody.append(make('p', 'team-chart-heading', TEAM_TEXT.asks), list);
    }
    promises.hidden = !team.can.length && !team.asks.length;
    tree.replaceChildren(); links.clear();
    const owner = make('li', 'team-chart-node team-chart-owner'); owner.setAttribute('aria-level', '1');
    owner.append(make('div', 'team-chart-card team-chart-you', team.owner));
    tree.append(owner);
    const children = new Map(), placed = new Set();
    for (const m of team.members) {
      const parent = m.reports && team.members.some(other => other.id === m.reports) ? m.reports : null;
      if (!children.has(parent)) children.set(parent, []);
      children.get(parent).push(m);
    }
    const branch = (parentNode, parent, level) => {
      const kids = (children.get(parent) ?? []).filter(m => !placed.has(m.id));
      if (!kids.length) return;
      const list = make('ul', 'team-chart-branch'); list.setAttribute('role', 'list');
      for (const m of kids) {
        placed.add(m.id);
        const node = make('li', 'team-chart-node'); node.setAttribute('aria-level', String(level)); node.dataset.bot = m.id;
        node.append(card(m)); list.append(node);
        branch(node, m.id, level + 1);
      }
      parentNode.append(list);
    };
    branch(owner, null, 2);
    // A reporting loop would leave a bot out: it goes under "You", never dropped.
    const stray = team.members.filter(m => !placed.has(m.id));
    if (stray.length) { children.set(undefined, stray); branch(owner, undefined, 2); }
  }
  function card(m) {
    const box = make('div', 'team-chart-card'), head = make('div', 'team-chart-card-head');
    head.append(make('strong', 'team-chart-title', m.title), make('span', 'team-chart-state', TEAM_TEXT.notStarted));
    const equip = make('details', 'team-chart-equip');
    equip.append(make('summary', '', TEAM_TEXT.equipped), make('p', 'team-chart-model', runsOn(m.model)));
    for (const group of GROUPS) {
      const parts = m.shown.filter(part => part.group === group);
      if (!parts.length) continue;
      const list = make('ul', 'team-chart-lines'); list.setAttribute('role', 'list');
      for (const part of parts) list.append(make('li', '', part.line));
      equip.append(make('p', 'team-chart-heading', GROUP_TEXT[group]), list);
    }
    if (m.routines) equip.append(make('p', 'team-chart-routines', routinesLine(m.routines)));
    const link = button(TEAM_TEXT.read, 'team-chart-link', () => openInstructions(m, link));
    links.set(m.id, link);
    equip.append(link);
    box.append(head, make('p', 'team-chart-line', m.line), equip);
    return box;
  }
  const live = () => { const state = client.snapshot(); return !state.readOnly && accepts(state.state); };
  // A text worth keeping: the instructions, or the answer that they are too long to show.
  const settled = kept => kept?.state === 'ok' || kept?.state === 'too_long';
  function openInstructions(m, link) {
    view = m; opener = link; fill();
    const kept = texts.get(m.id);
    if (kept?.revision !== team.revision || !settled(kept)) void fetchText(m);
    paint(); onChange();
    back.focus?.();
  }
  async function fetchText(m) {
    if (!live()) { texts.set(m.id, {state:'ended', revision:team.revision}); return; }
    const at = epoch, revision = team.revision;
    texts.set(m.id, {state:'loading', revision});
    paint(); onChange();
    let answer = null, failure = null;
    try { answer = instructionsAnswer(await client.setupInstructions(m.id), m.id); if (!answer) failure = 'refused'; }
    catch (error) { failure = refusal(error) ? 'refused' : 'failed'; }
    if (disposed || texts.get(m.id)?.state !== 'loading' || epoch !== at) return;
    if (failure && !live()) failure = 'ended';
    texts.set(m.id, failure ? {state:failure, revision} : answer);
    paint(); onChange();
  }
  const back = button(TEAM_TEXT.back, 'pill ghost team-chart-back', () => {
    const link = opener; view = null; opener = null; paint(); onChange(); link?.focus?.(); });
  const note = make('p', 'team-chart-note'), status = make('p', 'team-chart-status'); status.setAttribute('role', 'status');
  const retry = button(TEAM_TEXT.tryAgain, 'pill ghost team-chart-retry', () => { if (view) void fetchText(view); });
  const contents = make('ul', 'team-chart-contents'); contents.setAttribute('role', 'list');
  const body = make('div', 'team-chart-text');
  const readerHead = make('div', 'setup-actions'); readerHead.append(back);
  // Built the first time a text opens, so a panel that never opens one holds none of its buttons.
  const fill = () => { if (!reader.children.length) reader.append(readerHead, note, status, retry, contents, body); };
  let drawnText = null;
  function drawText(value) {
    if (drawnText === value) return;
    drawnText = value; contents.replaceChildren(); body.replaceChildren();
    if (value === null) return;
    sections(withoutGeneratorComment(value)).forEach((part, index) => {
      // No id from library text: each section is found by its node, never by a name in the page.
      const block = make('pre', 'team-chart-section', part.body); block.dataset.section = String(index);
      body.append(block);
      if (part.heading !== null) {
        const item = make('li', ''), go = button(part.heading, 'team-chart-link', () => block.scrollIntoView?.({block:'start'}));
        item.append(go); contents.append(item);
      }
    });
    contents.hidden = !contents.children.length;
  }
  function paint() {
    root.hidden = !team;
    if (!team) return;
    const folded = collapsed && !open;
    collapsedRow.hidden = !folded;
    collapsedText.textContent = collapsedLine(team.members.map(m => m.title));
    main.hidden = folded || !!view;
    reader.hidden = folded || !view;
    lapseNote.hidden = !lapsed;
    // Links for texts not yet fetched wait for the next connection.
    for (const [id, link] of links) {
      const kept = texts.get(id);
      link.disabled = lapsed && !(kept?.revision === team.revision && settled(kept));
    }
    if (!view) { drawText(null); return; }
    const kept = texts.get(view.id) ?? {state:'ended'};
    note.textContent = instructionsNote(view.title);
    status.textContent = kept.state === 'loading' ? loadingLine(view.title) : kept.state === 'too_long' ? TEAM_TEXT.tooLong
      : kept.state === 'ended' ? TEAM_TEXT.ended : kept.state === 'failed' ? TEAM_TEXT.noAnswer : kept.state === 'refused' ? TEAM_TEXT.refused : '';
    if (kept.state === 'loading') status.dataset.tone = 'working'; else delete status.dataset.tone;
    status.hidden = !status.textContent;
    retry.hidden = !['failed','refused'].includes(kept.state);
    retry.disabled = !live();
    drawText(kept.state === 'ok' ? kept.text : null);
  }
  function drop() {
    team = null; texts.clear(); view = null; opener = null; lapsed = false; open = false; drawText(null); paint();
  }
  // One starter team read for this connection (force: again, as a focus refresh asks). A refused, lost or unusable
  // answer leaves the chart away, or keeps one already shown for this connection; it is never retried by a timer.
  async function load({force = false} = {}) {
    if (disposed || !live() || !enabled() || typeof client.setupTeam !== 'function') return false;
    const at = client.snapshot().epoch;
    if (reading || !force && readFor === at) return reading ?? false;
    readFor = at;
    reading = (async () => {
      let value;
      try { value = teamAnswer(await client.setupTeam()); } catch { value = undefined; }
      if (disposed || client.snapshot().epoch !== at) return false;
      if (value === null) drop();
      else if (value) {
        // The same revision is the same team: what is drawn, and any text already fetched, stays.
        const fresh = !team || team.revision !== value.revision;
        if (team && fresh) { texts.clear(); view = null; opener = null; }
        team = value; epoch = at; lapsed = false;
        if (fresh) drawTeam();
      } else if (epoch !== at) drop();
      paint();
      return !!team;
    })();
    try { return await reading; } finally { reading = null; if (!disposed) onChange(); }
  }
  function connectionChanged(state) {
    if (disposed || state.readOnly) return;
    if (ENDED.includes(state.state)) { const had = !!team; drop(); readFor = null; if (had) onChange(); return; }
    if (PASSING.includes(state.state)) return;
    // A connection that can read: the host reads the team when it knows the computer wants one (its own read first).
    if (accepts(state.state)) {
      if (team && epoch !== state.epoch) {
        // A new connection: texts are kept only if the next read names the same revision (load compares).
        for (const [id, kept] of texts) if (!settled(kept)) texts.delete(id);
      }
      return;
    }
    // The session lapsed (or the computer cannot be reached): what is on screen stays, and says so.
    if (team && !lapsed) { lapsed = true; paint(); onChange(); }
  }
  return Object.freeze({root, load, connectionChanged,
    shown:() => !!team,
    // Guided panel: once Claude is linked or a Launch is under way the chart folds to one line, with Show.
    collapse(value) { const next = !!value; if (next === collapsed) return; collapsed = next; if (!next) open = false; paint(); },
    clear() { drop(); readFor = null; },
    dispose() { disposed = true; texts.clear(); team = null; view = null; root.hidden = true; }});
}
