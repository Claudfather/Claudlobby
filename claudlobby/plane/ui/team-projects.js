// A team's projects in the workspace view. workspace-parts.js mounts it under the Bots row, on the workspace page only,
// for a computer with one team. It lists that team's projects from the session-only setup-projects read
// (plane/projects_read.py) and offers New project, Add a project and Remove. A press only asks the embedding page
// (request-run, run 'project', with exactly intent, fleet and name): the page shows the computer's own card over the
// view, and the computer decides. While a change runs, the view says so in place and reads again until it ends.
// Every sentence is the owner's approved wording (2026-12-14). Every string is set with textContent, so nothing read
// from the computer can become markup. It imports nothing: the parts view passes the press-wait words in.
// It is the workspace's Projects page (phone-layout.js mountWorkspaceTabs), under the bar that names the team. A later
// phase makes that page a full editor of the computer's projects.yml: assigning a project to teams and taking one from
// a linked GitHub account.
// "a, b and c": the view's list words, with no comma before "and".
const BOT_LIST = new Intl.ListFormat('en-GB', {type:'conjunction'});
export const PROJECT_TEXT = Object.freeze({
  title:'Projects',
  local:name => `${name} · on this computer`,
  github:name => `${name} · on GitHub`,
  githubFixed:'Projects on GitHub can’t be changed here yet.',
  copying:'Each bot gets its copy as it restarts.',
  // A bot whose copy is not made yet, in plain words (2026-12-15): "Getting ready for engineer, lead and reviewer."
  noCopy:bots => `Getting ready for ${BOT_LIST.format(bots)}.`,
  create:'New project', add:'Add a project', remove:'Remove',
  // The New project field's own visible submit, beside Enter (one press, one outcome).
  next:'Continue',
  here:'Projects on this computer', noneHere:'No other projects are on this computer.',
  changing:'Changing your team’s projects. Its bots are restarting.',
  edited:'This team’s settings were changed on the computer, so its projects can’t be changed here.',
  folder:'This team works in a folder, not a project.',
  // Approved 2026-12-14: the list could not be read (and none is shown), and a change that ended failed.
  unread:'Couldn’t read this team’s projects just now.',
  failed:'That change didn’t finish. Nothing changed.',
  // The New project field: its label and hint, approved with the first project's name (2026-12-14).
  nameLabel:'Project name', nameHint:'Use lowercase letters, numbers and hyphens. Start with a letter.',
  // A project a declared projects.yaml lists has no Remove here; its own ending says why.
  hasBar:name => `${name} has its own done bar in projects.yaml on the computer. Remove that entry there first.`});

// The shapes the computer and the page agree on (tests/fixtures/team-projects-keys.json).
export const PROJECT_INTENTS = Object.freeze(['add_project','new_project','remove_project']);
export const PROJECT_NAME = /^[a-z][a-z0-9-]{0,39}$/;
export const FLEET_NAME = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const BOT_NAME = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;
const EDITABLE = Object.freeze([null,'bot_projects','not_a_project_team','team_file_edited']);
const WHY = Object.freeze([null,'github_project','project_has_bar']);
const COPY_STATES = Object.freeze(['made','waiting','missing','other','unknown']);
const CHANGE_STATES = Object.freeze(['none','changing','done','failed','refused']);
export const TEAM_PROJECTS_MAX = 20, LOCAL_MAX = 50;
// How a project run may end refused: core's names for the project intent (before the card, at the run's admission and
// after the yes, the last also with core's ready_ prefix once the repository was made or guarded) and the page's own.
// A yes the person declined, or a card that expired, ends declined or timed_out, not refused.
const BEFORE_CARD = ['not_here','not_started','setup_denied','no_team','busy','goal_unsent','team_file_edited','bot_projects',
  'not_a_project_team','already_added','name_taken','too_many_projects','not_added','github_project','project_has_bar',
  'last_project','too_many_bots','not_a_project','project_exists','project_unavailable','copy_differs','project_in_use','unreadable'];
const ADMISSION = ['use_full_guide','start_failed','invalid_request'];
const AFTER_YES = ['expired','invalid_request','preview_lapsed','unreadable','project_unavailable','busy','goal_unsent',
  'copy_differs','project_in_use','needs_update','change_unconfirmed'];
export const PROJECT_RUN_REASONS = Object.freeze([...new Set([...BEFORE_CARD, ...ADMISSION, ...AFTER_YES,
  ...AFTER_YES.filter(code => !['expired','change_unconfirmed'].includes(code)).map(code => 'ready_' + code),
  'revision_differs','installation_changed','other'])]);

const plainObject = value => !!value && typeof value === 'object' && !Array.isArray(value) && Object.getPrototypeOf(value) === Object.prototype;
const keys = (value, fields) => plainObject(value) && Object.keys(value).sort().join() === [...fields].sort().join();
const uuid = value => typeof value === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(value);
const name = value => typeof value === 'string' && PROJECT_NAME.test(value);
const fleet = value => typeof value === 'string' && FLEET_NAME.test(value);
function project(p) {
  if (!keys(p, ['copies','merge','name','origin','removable','tier','why']) || !name(p.name) || typeof p.merge !== 'string'
    || typeof p.tier !== 'string' || typeof p.removable !== 'boolean' || !WHY.includes(p.why)) return null;
  const local = keys(p.origin, ['local']) && typeof p.origin.local === 'string', github = keys(p.origin, ['github']) && typeof p.origin.github === 'string';
  if (!local && !github || !plainObject(p.copies)) return null;
  const copies = Object.entries(p.copies);
  if (copies.length > 64 || copies.some(([bot, state]) => !BOT_NAME.test(bot) || !COPY_STATES.includes(state))) return null;
  // Only the name and where it is kept are shown: never a path or a repository's owner.
  return Object.freeze({name:p.name, github, removable:p.removable, why:p.why, copies:Object.freeze(Object.fromEntries(copies))});
}
// The setup-projects answer, with exactly its keys at every level, or null: an unusable answer draws nothing.
export function projectsRead(value) {
  if (!keys(value, ['local','more','teams','version']) || value.version !== 1 || typeof value.more !== 'boolean'
    || !Array.isArray(value.teams) || value.teams.length > 64 || !Array.isArray(value.local) || value.local.length > LOCAL_MAX) return null;
  const teams = [];
  for (const t of value.teams) {
    if (!keys(t, ['change','editable','fleet','projects']) || !fleet(t.fleet) || !EDITABLE.includes(t.editable)
      || !Array.isArray(t.projects) || t.projects.length > TEAM_PROJECTS_MAX
      || !keys(t.change, ['line','request_id','state']) || !CHANGE_STATES.includes(t.change.state)
      || !(t.change.request_id === null || uuid(t.change.request_id)) || !(t.change.line === null || typeof t.change.line === 'string')) return null;
    const projects = t.projects.map(project);
    if (projects.includes(null) || new Set(projects.map(p => p.name)).size !== projects.length) return null;
    teams.push(Object.freeze({fleet:t.fleet, editable:t.editable, projects:Object.freeze(projects), change:t.change.state}));
  }
  const local = [];
  for (const r of value.local) {
    if (!keys(r, ['name','path','teams']) || !name(r.name) || typeof r.path !== 'string' || !Array.isArray(r.teams) || r.teams.length > 64
      || !r.teams.every(fleet) || local.some(l => l.name === r.name)) return null;
    local.push(Object.freeze({name:r.name, teams:Object.freeze([...r.teams])}));
  }
  return Object.freeze({teams:Object.freeze(teams), local:Object.freeze(local)});
}
// The parts read's team.projects_change: {state, request_id} for a team projects edit, or null (none, or a core that has none).
export function projectsChange(value) {
  if (!keys(value, ['request_id','state']) || !['changing','done','failed','refused'].includes(value.state)
    || !(value.request_id === null || uuid(value.request_id))) return null;
  return Object.freeze({state:value.state, request_id:value.request_id});
}

// request({intent, fleet, name}): asks the page, true when sent. words: the press-wait line and Stop waiting.
export function createTeamProjects({request, onChange = () => {}, words, stopAfter,
  setTimeout = globalThis.setTimeout, clearTimeout = globalThis.clearTimeout}) {
  // data: the last usable read for this connection. notHere: the page answered a press refused (other), so it cannot
  // run one: the buttons go until a new connection. open: the New project field or the Add picker. pressed: the press
  // the page has not answered (one at a time). invalid: a New project press with a name outside the rule.
  // usable: the last render offered presses (a live connection, an editable team, nothing under way); a press checks it
  // again, so one that lands after the connection dropped asks nothing.
  let data = null, unread = false, notHere = false, open = null, pressed = null, stopShown = false, stopTimer = null, invalid = false, mount = null, disposed = false,
    usable = false, refocus = false;
  const team = () => data?.teams.length === 1 ? data.teams[0] : null;
  function endPress() { clearTimeout(stopTimer); stopTimer = null; stopShown = false; pressed = null; }
  function send(intent, projectName) {
    const t = team();
    if (!t || pressed || !usable || request({intent, fleet:t.fleet, name:projectName}) !== true) return;
    pressed = {intent, name:projectName};
    stopTimer = setTimeout(() => { stopTimer = null; if (!disposed && pressed) { stopShown = true; onChange(); } }, stopAfter);
    onChange();
  }
  // New project opens the field, or closes it again (the name typed stays). Continue or Enter sends the name, once it
  // follows the rule.
  function toggleNew() {
    open = open === 'new' ? null : 'new'; invalid = false; onChange();
    if (open) { mount.form.hidden = false; mount.input.focus(); }
  }
  function sendNew() {
    if (!usable || pressed) return;
    const value = mount.input.value.trim();
    if (!PROJECT_NAME.test(value)) { invalid = true; onChange(); mount.input.focus(); return; }
    send('new_project', value);
  }
  function build(document) {
    const make = (tag, className, text) => { const node = document.createElement(tag); node.className = className; if (text !== undefined) node.textContent = text; return node; };
    const button = (label, className, onPress) => { const node = make('button', 'pill ' + className, label); node.type = 'button';
      node.addEventListener('click', () => { if (!node.disabled && !disposed) onPress(); }); return node; };
    const root = make('section','part-projects'); root.hidden = true;
    const title = make('h3','part-projects-title',PROJECT_TEXT.title); title.id = 'part-projects-title';
    root.setAttribute('aria-labelledby', title.id);
    const line = make('p','part-projects-line'); line.setAttribute('role','status');
    const list = make('ul','part-projects-list'); list.setAttribute('role','list');
    const notes = make('div','part-projects-notes');
    const actions = make('div','setup-actions part-projects-actions');
    const create = button(PROJECT_TEXT.create,'setup-primary',toggleNew);
    const add = button(PROJECT_TEXT.add,'ghost',() => { open = open === 'add' ? null : 'add'; onChange(); });
    create.setAttribute('aria-controls','part-projects-new'); add.setAttribute('aria-controls','part-projects-here');
    actions.append(create, add);
    const form = make('div','part-projects-new'); form.id = 'part-projects-new'; form.hidden = true;
    const field = make('label','setup-field'), input = make('input','setup-input part-projects-field'), hint = make('p','part-projects-hint',PROJECT_TEXT.nameHint);
    input.type = 'text'; input.setAttribute('autocomplete','off'); input.setAttribute('autocapitalize','none'); input.setAttribute('spellcheck','false');
    input.setAttribute('maxlength','40'); hint.id = 'part-projects-hint'; input.setAttribute('aria-describedby', hint.id);
    const next = button(PROJECT_TEXT.next,'setup-primary',sendNew), nextRow = make('div','setup-actions part-projects-next');
    nextRow.append(next);
    input.addEventListener('keydown', event => { if (event?.key === 'Enter') { event.preventDefault?.(); sendNew(); } });
    input.addEventListener('input', () => { if (invalid) { invalid = false; onChange(); } });
    field.append(make('span','setup-field-label',PROJECT_TEXT.nameLabel), input);
    form.append(field, hint, nextRow);
    const here = make('div','part-projects-here'); here.id = 'part-projects-here'; here.hidden = true;
    const hereTitle = make('p','part-projects-here-title',PROJECT_TEXT.here), hereList = make('div','setup-actions part-projects-here-list'),
      hereNone = make('p','part-projects-note',PROJECT_TEXT.noneHere);
    here.append(hereTitle, hereList, hereNone);
    const wait = make('p','part-projects-line',words.waiting); wait.setAttribute('role','status');
    const stop = button(words.stop,'ghost',() => { endPress(); onChange(); });
    const waitBox = make('div','part-projects-wait'); waitBox.append(wait, stop);
    root.append(title, line, list, notes, actions, form, here, waitBox);
    mount = {make, button, root, line, list, notes, actions, create, add, next, form, input, hint, here, hereList, hereNone, waitBox, stop, rows:new Map(), picks:new Map()};
    return root;
  }
  const setText = (node, text) => { if (node.textContent !== text) node.textContent = text; };
  // shown: the parts view shows this computer's projects. live: its connection can carry a press. changing: a change
  // the computer runs for this team (the parts read's team.projects_change, or the list's own when it has none).
  function render({shown, live, changing, failed = false}) {
    if (!mount) return;
    const t = team();
    // No list to show, and the read that was asked for failed: only the title and the plain line. While the first read is
    // still loading (no failure yet), or for a computer with more than one team, nothing is drawn.
    const noList = shown && !data && unread;
    mount.root.hidden = !shown || !(t || noList);
    if (mount.root.hidden) { usable = false; return; }
    const parts = [mount.list, mount.notes, mount.actions, mount.form, mount.here, mount.waitBox];
    if (!t) {
      usable = false; open = null; invalid = false;
      setText(mount.line, PROJECT_TEXT.unread); mount.line.hidden = false;
      for (const node of parts) node.hidden = true;
      return;
    }
    const moving = changing || t.change === 'changing';
    // A change that ended failed: the list's own state, or the parts read's when the list has not moved past it.
    const didFail = t.change === 'failed' || (failed && t.change === 'none');
    setText(mount.line, moving ? PROJECT_TEXT.changing : didFail ? PROJECT_TEXT.failed : t.editable === 'not_a_project_team' ? PROJECT_TEXT.folder
      : t.editable ? PROJECT_TEXT.edited : '');
    mount.list.hidden = false;
    mount.line.hidden = !mount.line.textContent;
    // Controls only where a change can be asked for: an editable team, no change under way, a page that runs it.
    const offered = !moving && t.editable === null && !notHere;
    usable = offered && live && !pressed;
    if (!offered) { open = null; invalid = false; }
    const removable = offered && t.projects.length > 1;
    const seen = new Set(), rows = [];
    for (const p of t.projects) {
      seen.add(p.name);
      const missing = Object.entries(p.copies).filter(([, state]) => state === 'missing').map(([bot]) => bot);
      const signature = [p.github, p.why, missing.join()].join('|');
      let entry = mount.rows.get(p.name);
      if (entry?.signature !== signature) {
        const item = mount.make('li','part-project'), label = mount.make('span','part-project-name', p.github ? PROJECT_TEXT.github(p.name) : PROJECT_TEXT.local(p.name));
        const remove = mount.button(PROJECT_TEXT.remove,'ghost',() => send('remove_project', p.name));
        remove.setAttribute('aria-label', `${PROJECT_TEXT.remove} ${p.name}`);
        item.append(label, remove);
        if (missing.length) item.append(mount.make('p','part-projects-note',PROJECT_TEXT.noCopy(missing)));
        if (p.why === 'project_has_bar') item.append(mount.make('p','part-projects-note',PROJECT_TEXT.hasBar(p.name)));
        entry = {signature, item, remove}; mount.rows.set(p.name, entry);
      }
      entry.remove.hidden = !removable || !p.removable;
      entry.remove.disabled = !usable;
      rows.push(entry.item);
    }
    for (const key of [...mount.rows.keys()]) if (!seen.has(key)) mount.rows.delete(key);
    patch(mount.list, rows);
    const notes = [];
    if (t.projects.some(p => p.github)) notes.push(PROJECT_TEXT.githubFixed);
    if (t.projects.some(p => Object.values(p.copies).includes('waiting'))) notes.push(PROJECT_TEXT.copying);
    if ([...mount.notes.children].map(n => n.textContent).join('\n') !== notes.join('\n'))
      mount.notes.replaceChildren(...notes.map(text => mount.make('p','part-projects-note',text)));
    mount.notes.hidden = !notes.length;
    mount.actions.hidden = !offered;
    mount.create.disabled = mount.add.disabled = mount.next.disabled = !usable;
    mount.create.setAttribute('aria-expanded', String(open === 'new'));
    mount.add.setAttribute('aria-expanded', String(open === 'add'));
    mount.form.hidden = open !== 'new';
    mount.input.disabled = !usable;
    // A press that ended without a change (declined, refused) gives the name its focus back, once it can take a press.
    if (refocus && usable) { refocus = false; if (open === 'new') mount.input.focus(); }
    mount.hint.dataset.invalid = String(invalid);
    mount.input.setAttribute('aria-invalid', String(invalid));
    mount.here.hidden = open !== 'add';
    if (open === 'add') {
      const names = new Set(t.projects.map(p => p.name)), picks = [], kept = new Set();
      for (const r of data.local) {
        if (names.has(r.name) || r.teams.includes(t.fleet)) continue;
        kept.add(r.name);
        let pick = mount.picks.get(r.name);
        if (!pick) { pick = mount.button(r.name,'ghost',() => send('add_project', r.name)); mount.picks.set(r.name, pick); }
        pick.disabled = !usable;
        picks.push(pick);
      }
      for (const key of [...mount.picks.keys()]) if (!kept.has(key)) mount.picks.delete(key);
      patch(mount.hereList, picks);
      mount.hereList.hidden = !picks.length; mount.hereNone.hidden = !!picks.length;
    }
    mount.waitBox.hidden = !pressed;
    mount.stop.hidden = !stopShown;
  }
  // Patch in place: a node already in its place is not touched, so keyboard focus stays where it is.
  function patch(parent, nodes) {
    nodes.forEach((node, i) => { if (parent.children[i] !== node) parent.insertBefore(node, parent.children[i] ?? null); });
    for (const extra of [...parent.children].slice(nodes.length)) extra.remove();
  }
  return Object.freeze({build, render,
    set(value) { data = value; unread = false; },
    // A read that failed (lost, refused or unusable). It only shows when there is no list yet: a list already shown stays.
    readFailed() { unread = true; },
    // A new connection: what was read and the page's refusal belong to the old one.
    connectionChanged() { data = null; unread = false; notHere = false; open = null; invalid = false; endPress(); },
    // The page's answer to this view's press. Refused (other): the page cannot run it, so the buttons go until a new
    // connection. Approved: the change runs, so the field and the picker close.
    runEnded(message) {
      endPress();
      if (message.outcome === 'refused' && message.reason === 'other') notHere = true;
      if (message.outcome === 'approved') { open = null; invalid = false; if (mount) mount.input.value = ''; }
      else refocus = open === 'new';
    },
    get shown() { return !!mount && !mount.root.hidden; },
    get changing() { return team()?.change === 'changing'; },
    dispose() { disposed = true; endPress(); mount = null; data = null; }});
}
