// The parts view: one row for each part of a started computer, from the parts read (setup-state).
// It reads over a connection the person already made. Its one working control is the Claude part's: Link Claude
// asks the embedding page (never this view) to run the permission card, and the sign-in that follows is claude-signin.js.
// Every sentence a person reads here is the owner's approved wording (2026-11-23). The Claude part's own sentences
// (CLAUDE_TEXT and claude-signin.js's link endings) are final as of 2026-11-26: the owner delegated their words.
import { createClaudeSignin, SIGNIN_PROGRESS, linkEnding, LINK_ENDING_BUTTONS, LINK_CLOSING } from "./claude-signin.js";
import { createTeamChart, TEAM_TEXT } from "./team-chart.js";
import { createTeamStart, seenRunning, stateKind, TEAM_STATUS, TEAM_RUN_REASONS, TEAM_START_TEXT, withoutUncarried } from "./team-start.js";
import { createTeamProjects, projectsChange, projectsRead, FLEET_NAME, PROJECT_INTENTS, PROJECT_NAME, PROJECT_RUN_REASONS } from "./team-projects.js";
export { TEAM_RUN_REASONS, FLEET_NAME, PROJECT_INTENTS, PROJECT_NAME, PROJECT_RUN_REASONS };
const keys = (value, fields) => value && typeof value === 'object' && !Array.isArray(value)
  && Object.keys(value).sort().join() === [...fields].sort().join();
const has = (value, fields) => value && typeof value === 'object' && !Array.isArray(value) && fields.every(key => Object.hasOwn(value, key));
export const PARTS = Object.freeze(['computer','provider','bots','helper']);
// The sentences the view shows, each with its id on the sheet; the owner approved them on 2026-11-23.
export const PART_TEXT = Object.freeze({
  linked:'Linked',                  // A14, B15
  provider:'Claude', notLinked:'Not linked', // A15
  bots:'Bots', none:'None yet', // A16; its disabled Create a bot button is retired (11a): absent features are left out
  starter:TEAM_TEXT.status,         // S2: the starter team the website will start, before Launch
  asleep:'Asleep until Claude is linked', // A17
  later:'Coming soon',              // B17
  oneTeam:'1 team set up'});        // the owner's sentence for one team (2026-11-23)
// The Claude part's own sentences (plan section 6; final as of 2026-11-26): B10 (both), N12, N4, B11 and B15.
export const CLAUDE_TEXT = Object.freeze({
  link:'Link Claude',                     // B10
  elsewhere:'Link Claude from the page where you added this computer.', // B10
  update:'Update this computer to link Claude.', goUpdate:'Go to the update', // N12
  waiting:'Linking Claude…', // N4
  stop:'Stop waiting',                    // B11
  saved:'A Claude sign-in is saved on this computer.'}); // B15
// Stop waiting (B11) is offered only once a wait has lasted this long. The setup page answers every request, so it is
// rarely needed, and until then nothing takes Link Claude's place: a double-click cannot press it.
export const STOP_AFTER_MS = 10000;
// A team start the computer moves on by itself is read again this often while it is planning or a project change runs
// (launching and settling are read faster, below), while the view is visible.
export const FOLLOW_MS = 15000;
// A team start in flight (launching) is read this often, so the view says the goal went and the team runs within a few
// seconds of it, and a started team whose bots are not seen up yet this often (the computer looks for a new team's bots
// at once when asked, so this is the whole wait). Neither is a global poll: both end with the start.
export const START_FOLLOW_MS = 5000;
export const SETTLE_FOLLOW_MS = 3000;
const MOVING = Object.freeze(['planning','launching']);
// A started team whose bots the computer's live poll has not seen up yet (team.start.live sampling or down) is read again
// as often, this many times per start (two minutes in all at SETTLE_FOLLOW_MS, as before).
export const SETTLE_READS = 40;
const SETTLING = Object.freeze(['sampling','down']);
// A change to the team's projects is read again as often, at most this many times (about 10 minutes) from a press, a
// focus refresh or a new connection: a computer that never says the change ended, or whose reads keep failing, is not
// read on a timer forever. Past that the view keeps what it shows and reads again on the next focus.
export const PROJECT_READS = 40;
// The start shown once the page answered this view's team run approved, until a read answers: the computer may be
// restarting its services for it, so that read can be lost.
const LAUNCHING = Object.freeze({state:'launching', request_id:null, line:null, goal:null});
// A completed refusal is the computer's answer (core's setup door refuses with 403); a lost or unknown answer proves nothing.
const refusal = error => [400,401,403,409].includes(error?.status);
// The count is the saved configuration's, also true mid-Launch, after a failed Launch and after a stop, so it says
// "set up", never "running"; its ring says nothing runs for sure. A team start the read reports (team.start) knows more:
// while there is one, the bots part says where it stands instead (TEAM_STATUS, with its own mark), Running only when
// seenRunning: otherwise the count speaks again.
// Only one team has a sentence: with more the bots part says nothing (no plural is approved).
// The embedding page may name the provider, bots and helper parts (part_names in the connected document), never a
// computer: each computer keeps its own saved name. A name is 1 to 40 ASCII letters and digits in words joined by
// one space or one hyphen, so it cannot read like a status ("Claude - Linked", "Claude: Linked"). Anything else
// drops the whole field, never one name. Nor may a name hold a status the view says ("Linked", "Not linked",
// "Claude Linked", "None yet", "Coming soon", "1 team set up"), which would be drawn beside the real one and contradict it.
const NAMED = Object.freeze(['provider','bots','helper']);
const NAME = /^[A-Za-z0-9]+(?:[ -][A-Za-z0-9]+)*$/;
const words = text => text.toLowerCase().split(/[ -]/);
const STATUSES = Object.freeze([...['linked','notLinked','none','asleep','later','oneTeam','starter'].map(key => PART_TEXT[key]),
  ...Object.values(TEAM_STATUS)].map(words));
const saysStatus = name => { const w = words(name);
  return STATUSES.some(status => w.some((_, i) => status.every((word, j) => w[i+j] === word))); };
export function partNames(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value) || Object.getPrototypeOf(value) !== Object.prototype) return null;
  const entries = Object.entries(value);
  if (entries.some(([key, name]) => !NAMED.includes(key) || typeof name !== 'string' || name.length > 40 || !NAME.test(name) || saysStatus(name))) return null;
  return Object.freeze(Object.fromEntries(entries));
}
const uuid = value => typeof value === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(value);
const signinPart = value => has(value, ['generation','phase','attempt_id','state','reason','code_sent','retryable','unconfirmed'])
  && uuid(value.generation) && ['approved','waiting','ended'].includes(value.phase) && (value.attempt_id === null || uuid(value.attempt_id))
  && (value.state === null || typeof value.state === 'string') && (value.reason === null || typeof value.reason === 'string')
  && [value.code_sent, value.retryable, value.unconfirmed].every(flag => typeof flag === 'boolean');
// The parts read's team.start (team_start.py team_state): null from a core that has none. Its state is core's name,
// shown as an unknown state when this view does not know it; a value it cannot read at all is an unknown state too,
// never a reason to drop the rest of the answer.
function teamStart(team) {
  if (!Object.hasOwn(team, 'start')) return null;
  const s = team.start, text = (value, max) => typeof value === 'string' && value.length <= max ? value : null;
  if (!has(s, ['state']) || !text(s.state, 60)) return Object.freeze({state:'unreadable', request_id:null, line:null, goal:null});
  return Object.freeze({state:s.state, request_id:uuid(s.request_id) ? s.request_id : null, line:text(s.line, 2000),
    goal:has(s.goal, ['state']) && text(s.goal.state, 60)
      ? Object.freeze({state:s.goal.state, reason:text(s.goal.reason, 60)}) : null,
    live:text(s.live, 60)}); // core's live poll (team_start.py team_state); null from a core that does not say
}
// The parts read's answer (owner_setup.py SetupEngine.state). Later versions add keys inside a part, so only the
// keys read here are required; a state this view does not know makes the whole answer unusable, never half drawn.
function answer(value) {
  if (!has(value, ['version','computer','provider','team','teams','bots','helper']) || value.version !== 1
    || !['started','not_started'].includes(value.computer) || !Number.isSafeInteger(value.teams) || value.teams < 0
    || !has(value.provider, ['state']) || !['not_linked','linked'].includes(value.provider.state)
    || has(value.provider, ['link']) && !['available','not_here'].includes(value.provider.link)
    || has(value.provider, ['signin']) && !signinPart(value.provider.signin)
    || !has(value.team, ['state']) || typeof value.team.state !== 'string'
    || !Array.isArray(value.bots) || !has(value.helper, ['state']) || !['asleep','later'].includes(value.helper.state)) return null;
  // link: the computer's marker ('available' or 'not_here'), null from a core that has none. signin: the link
  // approval's sign-in, null when there is none (provider.signin, owner_setup.py), copied to the keys read here.
  const signin = value.provider.signin;
  return Object.freeze({computer:value.computer, provider:value.provider.state, teams:value.teams, helper:value.helper.state,
    team:value.team.state, start:teamStart(value.team),
    // Where a change to a team's projects stands (team.projects_change), null when there is none or core has none.
    projectsChange:projectsChange(value.team.projects_change),
    waiting:Number.isSafeInteger(value.team.requests_waiting) && value.team.requests_waiting > 0 ? Math.min(value.team.requests_waiting, 99) : 0, link:value.provider.link ?? null, signin:signin ? Object.freeze({generation:signin.generation,
      phase:signin.phase, attempt_id:signin.attempt_id, state:signin.state, reason:signin.reason, code_sent:signin.code_sent,
      retryable:signin.retryable, unconfirmed:signin.unconfirmed}) : null});
}

// The requests a team has waiting for the person's answer. The banner is the only way in; its list is the
// session-only setup-requests read, and each button only asks the page (request-run, run 'answer'): the page shows
// the card, the computer decides and records. The banner, row and button words are the owner's approved wording.
export const REQUEST_TEXT = Object.freeze({
  one:'1 request waiting for you', many:count => `${count} requests waiting for you`,
  review:'Review', notYet:'Not yet', more:'More requests are waiting. Answer these and the rest will appear here.',
  loading:'Looking for your requests…', failed:'Your requests couldn’t be loaded. Close this list and open it again.',
  none:'No requests are waiting for you.',
  merge:(name, project) => `${name} asks to add work to ${project || 'your project'}`,
  other:{deploy:'deploy', spend:'spend money', delete:'delete data'}});
// Presses are ignored this long after the rows of an open list change.
export const PRESS_LOCK_MS = 400;
const REQUEST_KINDS = Object.freeze(['merge','deploy','spend','delete']);
const PERMISSION_ID = /^perm_[0-9a-f]{32}$/;
const ROW_KEYS = ['answerable','asked_at','asked_by','fleet','kind','permission_id','project','task_title'];
// A bot's words are shown as text only, with hidden and direction-changing characters taken out and a bound on length.
const plain = (value, max) => { const text = withoutUncarried(value).replace(/\s+/g, ' ').trim();
  return text.length > max ? text.slice(0, max - 1) + '…' : text; };
// The setup-requests answer (team_answer.py waiting): exact keys, or null (the list then says it couldn't load).
export function requestList(value) {
  if (!keys(value, ['version','requests','more']) || value.version !== 1 || typeof value.more !== 'boolean'
    || !Array.isArray(value.requests) || value.requests.length > 20) return null;
  const rows = [];
  for (const r of value.requests) {
    if (!keys(r, ROW_KEYS) || !PERMISSION_ID.test(r.permission_id) || !REQUEST_KINDS.includes(r.kind) || typeof r.answerable !== 'boolean'
      || (r.project !== null && typeof r.project !== 'string') || typeof r.asked_by !== 'string' || typeof r.task_title !== 'string' || typeof r.fleet !== 'string') return null;
    rows.push(Object.freeze({permission_id:r.permission_id, kind:r.kind, answerable:r.answerable,
      asked_by:plain(r.asked_by, 40) || 'A bot', project:r.project === null ? null : plain(r.project, 60) || null, task_title:plain(r.task_title, 120)}));
  }
  return Object.freeze({rows:Object.freeze(rows), more:value.more});
}
export const requestWords = row => row.kind === 'merge' ? REQUEST_TEXT.merge(row.asked_by, row.project)
  : `${row.asked_by} asks to ${REQUEST_TEXT.other[row.kind]}`;

// One computer's parts. client: its connected read client; name(): its saved name; names: partNames() or null;
// hold(): true while the entry keeps today's panel for a launch this page sent or follows, when nothing is read.
// riding(): true while the entry checks again, by itself, a connection whose answer was lost (connected-workspace.js):
// the answer shown stays meanwhile, and is read again once the connection is ready.
// The parts read is sent once for each new ready connection and on refresh() (the window regained focus), never
// to retry, and on a timer only while a team start is under way (FOLLOW_MS, visible only), which the computer moves on
// by itself. A read the hold kept back is sent once by release() when the hold ends. A read asked
// for while one is in flight is never answered by it (that read was sent before whatever asks now): one fresh read
// follows it, shared by every request made meanwhile. A refusal, a lost answer or a computer whose core has no parts read leaves
// started() false, so the view shows exactly what it showed before this read existed; once an answer is shown for this
// connection, such a refresh keeps it, so one failed read never takes the view away.
// The Claude part (section "The Claude part" of the plan). mode: the browser carrier's frame mode ('setup', 'saved' or
// 'workspace', connected-workspace.js frameMode), null for a view opened straight from the computer. The setup frame and
// the workspace page can run what the view asks (pageRuns), the only places Link Claude can be asked. request(run) asks
// that page, with run 'link', 'update' or 'team' (with no goal: the computer starts a team, or finishes one that runs,
// by its own state), and says whether it was sent; the view only ever calls it from a press. runEnded(message) takes
// the page's answer.
// The Bots step (team-start.js) offers Start team, once Claude is linked, only on the workspace page, and only for a
// computer whose core can start a team there: its link marker and its team.start. Link Claude is always the Claude
// part's own (the Connectors tab). teamKey: where the step keeps a launch's first sight in this browser's storage for
// this computer (null: nowhere).
// onStartHanded: this view's Start team was approved, so the computer has the start (the page goes to Rooms, where the
// team's lead will ask what to work on).
export function createWorkspaceParts({client, name, names = null, key, hold = () => false, riding = () => false, onChange = () => {}, onStartFinished = () => {},
  onStartHanded = () => {},
  mode = null, request = () => false, teamKey = null, now = () => Date.now()/1000, visible = () => true,
  setTimeout = globalThis.setTimeout, clearTimeout = globalThis.clearTimeout,
  copyText = text => globalThis.navigator.clipboard.writeText(text)}) {
  // The saved return never acts on setup; it and the workspace page also read parts on a setup-only session (the page
  // routes on the answer).
  const pageRuns = mode === 'setup' || mode === 'workspace', savedEntry = mode === 'saved', workspacePage = mode === 'workspace';
  let current = null, readFor = null, reading = null, disposed = false, mount = null, last = client.snapshot();
  // The starter team (team-chart.js), under the Bots row while the computer has no team, inside the Bots step
  // (team-start.js); both made with the view.
  let chart = null, team = null;
  let queued = null, wake = null, forceQueued = false; // the one fresh read promised to requests made while a read is in flight, its resolver, and whether one of them was a focus refresh
  let held = false; // a read for a ready connection was kept back by hold()
  // The request banner's list: open, the rows read (null: none read or unreadable), whether a read is under way, the
  // press the page has not answered (one at a time), and the Stop waiting timer for it.
  let listOpen = false, list = null, listFailed = false, listReading = false, answering = null, answerStop = false, answerTimer = null, listToken = 0, lockUntil = 0;
  const rowNodes = new Map(); // permission_id -> {signature, item, buttons}: a row keeps its node (and focus) across reads
  let stopNode = null;
  // The team's projects (team-projects.js): its list is the session-only setup-projects read, read once for each
  // connection, on a focus refresh, after a project run, and on each read while a change runs or once its state moved.
  // approvedChange: the page answered this view's project run approved, until the computer confirms it (a parts read
  // whose projects_change moved from approvedFrom, or a list read sent after the answer). projectReads: the timed
  // reads left for following a change (PROJECT_READS).
  let projects = null, projectsToken = 0, projectsFor = null, projectsSeen = null, approvedChange = false, approvedFrom = null, approvedToken = 0,
    projectReads = PROJECT_READS;
  let followTimer = null; // the next read of a team start under way
  let startSeen; // how the last read showed the start (undefined: none read yet); a change into running tells the page (onStartFinished)
  let settle = {id:undefined, left:0}; // the reads left for a started team whose bots are not seen up yet
  // The Claude part. waiting: this view pressed Link Claude and the page has not answered (Stop waiting only ends the
  // line, a later answer still lands); stopShown: the wait has lasted STOP_AFTER_MS, so Stop waiting is offered (its
  // timer, stopTimer); settling: approvals this view waited for whose read has not answered yet. sg: the lifted sign-in
  // step for the current link approval (claude-signin.js),
  // with no storage: the parts read is its memory. busy/busyOp: one sign-in call at a time. notice: 'refused' (a status
  // check refused on a view that did not run the link) or 'closing' (a begin on the setup page that never reached the
  // computer), each cleared when the read's sign-in changes. noOffer: the page answered "Go to the update" with no
  // offer to show; cleared by a read with a link marker and by a new connection. linkNotHere: the workspace page answered
  // this view's Link Claude at once with refused (other), so it cannot run it: Link Claude is hidden, with no error,
  // until a new connection.
  let linkNotHere = false, noOffer = false, waiting = false, stopShown = false, stopTimer = null, settling = 0, sg = null, busy = false, busyOp = null,
    epochs = 0, notice = null, noticeFor = null;
  const acceptsParts = state => state === 'ready' || (savedEntry || workspacePage) && state === 'setup_only';
  const ready = () => {
    const state = client.snapshot();
    return !state.readOnly && acceptsParts(state.state);
  };
  function wait(on) {
    clearTimeout(stopTimer); stopTimer = null; stopShown = false; waiting = on;
    if (on) stopTimer = setTimeout(() => { stopTimer = null; if (!disposed && waiting) { stopShown = true; onChange(); } }, STOP_AFTER_MS);
  }
  function connectionChanged(state) {
    const before = last; last = state;
    chart?.connectionChanged(state);
    // Renewing or checking the same session (ready, renewing or checking, ready again) moves the epoch once and keeps
    // the answer: the view stays as it was through it and no read is sent for it. It must end ready on the computer the
    // answer came from; any other change, or an end anywhere but ready, drops the answer.
    const passing = value => value === 'renewing' || value === 'checking';
    const renewal = before.state === 'ready' && passing(state.state)
      || passing(before.state) && state.state === 'ready' && (state.read_profile?.host_uid ?? null) === current?.host;
    if (current && renewal && current.epoch === before.epoch) {
      current = {...current, epoch:state.epoch}; if (readFor !== null) readFor = state.epoch; if (projectsFor === before.epoch) projectsFor = state.epoch;
    }
    // The entry checks the same session again by itself: the answer stays, and is read again once it is ready.
    else if (current && riding() && current.epoch === before.epoch && ['unavailable','checking'].includes(state.state)) {
      current = {...current, epoch:state.epoch}; readFor = null;
    }
    else {
      if (state.epoch !== before.epoch) { // a new connection: the page is asked again
        noOffer = linkNotHere = false; team?.connectionChanged(); projects?.connectionChanged(); projectsFor = projectsSeen = null; approvedChange = false; ++projectsToken;
        projectReads = PROJECT_READS;
      }
      if (current && (current.epoch !== state.epoch || !acceptsParts(state.state))) { current = null; dropSignin(); }
    }
    if (!state.readOnly && acceptsParts(state.state) && readFor !== state.epoch) void read();
  }
  // The starter team is read for a started computer whose answer for this connection says no team and no Launch under way.
  const wantsTeam = () => !!current && current.computer === 'started' && current.teams === 0 && current.team !== 'launch_unfinished'
    && current.epoch === client.snapshot().epoch;
  // force: a focus refresh, which reads the starter team again (a queued read keeps it).
  async function read(force = false) {
    if (disposed || !ready() || typeof client.setupState !== 'function') return false;
    if (hold()) { held = true; return false; }
    held = false;
    // A read in flight was sent before whatever asks now (an approval, a begin, a new connection, a press), so its
    // answer never stands in for this one: once it settles one fresh read is sent, and every request meanwhile shares it.
    if (reading) { forceQueued ||= force; return queued ??= new Promise(resolve => { wake = resolve; }); }
    const epoch = client.snapshot().epoch;
    readFor = epoch;
    reading = (async () => {
      let value = null;
      try { value = answer(await client.setupState()); } catch { value = null; }
      if (disposed || !ready() || client.snapshot().epoch !== epoch) return false;
      // An unusable or lost refresh keeps an answer already shown for this connection.
      if (value) {
        current = {...value, epoch, host:client.snapshot().read_profile?.host_uid ?? null};
        if (approvedChange && JSON.stringify(value.projectsChange) !== approvedFrom) approvedChange = false;
      }
      if (value && force) projectReads = PROJECT_READS;
      else if (current?.epoch !== epoch) { current = null; dropSignin(); }
      if (value) { syncSignin(); if (value.link !== null) noOffer = false; announceStart(value.start); }
      // No team and no Launch under way: read the starter team once for this connection (again on a focus refresh).
      if (value && wantsTeam()) void chart?.load({force});
      else if (value) chart?.clear();
      follow();
      if (value && listOpen && !listReading) void loadList();
      if (value && wantsProjects()) {
        const seen = JSON.stringify(value.projectsChange);
        if (force || projectsFor !== epoch || seen !== projectsSeen || projectsChanging()) { projectsFor = epoch; void loadProjects(); }
        projectsSeen = seen;
      }
      return !!value;
    })();
    try { return await reading; }
    finally {
      reading = null;
      if (queued) { const resolve = wake, again = forceQueued; queued = wake = null; forceQueued = false; resolve(disposed ? false : read(again)); }
      if (!disposed) onChange();
    }
  }
  // A team start under way is read again after FOLLOW_MS, while the view is visible: hidden, it is read once it is shown
  // again (refresh), and followed on from there. So is a started team whose bots are not seen up yet, SETTLE_READS times, at SETTLE_FOLLOW_MS.
  // A change to the team's projects is followed the same way while it runs: its bots restart, and the list shows each
  // bot's copy as it is made.
  // The page is told once when a start it saw under way reaches running (its goal is recorded and its team has rooms), so
  // its chat and rooms read again now, not at their next timer. A first read, or a start already running, tells nothing.
  function announceStart(start) {
    const seen = start ? `${stateKind(start)}/${start.request_id ?? ''}/${start.goal?.state ?? ''}` : null, before = startSeen;
    startSeen = seen;
    if (before !== undefined && seen !== before && stateKind(start) === 'running') onStartFinished();
  }
  function follow() {
    clearTimeout(followTimer); followTimer = null;
    if (disposed || !current) return;
    const start = current.start, kind = stateKind(start), starting = MOVING.includes(kind);
    const change = !starting && projectsChanging() && projectReads > 0, moving = starting || change;
    let delay = kind === 'launching' ? START_FOLLOW_MS : FOLLOW_MS;
    if (!moving && kind === 'running' && SETTLING.includes(start.live)) {
      if (settle.id !== start.request_id) settle = {id:start.request_id, left:SETTLE_READS};
      if (settle.left === 0) return;
      settle.left -= 1; delay = SETTLE_FOLLOW_MS;
    } else if (!moving) return;
    followTimer = setTimeout(() => {
      followTimer = null;
      if (!disposed && visible()) { if (change) projectReads -= 1; void read(); }
    }, delay);
  }
  const signinKey = () => current?.signin ? `${current.signin.generation}/${current.signin.phase}/${current.signin.attempt_id}` : null;
  function dropSignin() {
    if (!sg) return;
    const old = sg; sg = null; old.dead = true; old.module.stopPoll(); old.module.dispose();
    mount?.claude.step.replaceChildren();
  }
  // Keeps the sign-in step in line with the read: one for a link approval that has not ended, resumed from the read's
  // attempt (its url and time left come from setup-signin-status), none once it ended, Claude is linked or it is gone.
  function syncSignin() {
    const signin = current?.signin ?? null;
    if (noticeFor !== signinKey()) { notice = null; noticeFor = signinKey(); }
    // A read sent before a Try again can say the sign-in ended while that begin is in flight: the step waits for its answer.
    if (mount && signin?.phase === 'ended' && current.provider !== 'linked' && sg?.beginning && sg.generation === signin.generation) return;
    if (savedEntry || !mount || !signin || current.provider === 'linked' || signin.phase === 'ended') { dropSignin(); return; }
    const have = sg?.module.attempt()?.attempt_id ?? null;
    if (sg && sg.generation === signin.generation && (signin.attempt_id === have || busy)) return;
    dropSignin();
    if (notice === 'refused') return; // this page may not carry it; nothing is asked of it again until the sign-in changes
    startSignin(signin.generation, signin.attempt_id, 'resume');
    if (signin.attempt_id !== null) void runOp('signin-status', true);
  }
  function startSignin(generation, attemptId, mode) {
    dropSignin();
    // beginning: its begin is in flight; lost: its begin failed with no refusal, so may or may not have reached the computer.
    const g = {dead:false, epoch:++epochs, generation, mode, answered:false, beginning:false, lost:false, module:null};
    g.module = createClaudeSignin({calls:(action, input) => client.setupSignin(action, input),
      // No storage: the one kept attempt is the computer's, named by the parts read.
      store:{read:() => attemptId === null ? null : JSON.stringify({generation, attempt_id:attemptId}), write:() => {}},
      host:{approval:() => ({generation, expires_at:Number.MAX_SAFE_INTEGER, provider_signin:true}), pending:() => false,
        busy:() => busy, busyOperation:() => busyOp, active:() => !disposed && !g.dead && ready(), disposed:() => disposed || g.dead,
        epoch:() => g.epoch, changed:() => onChange(), run:(operation, options) => runOp(operation, options?.quiet === true)},
      now, visible, setTimeout, clearTimeout, copyText});
    g.module.load();
    sg = g;
    if (mount) {
      const make = mount.make, row = (...nodes) => { const node = make('div','setup-actions'); node.append(...nodes); return node; };
      const action = (label, className, operation) => { const node = make('button', className, label); node.type = 'button';
        node.addEventListener('click', () => { if (!node.disabled) void runOp(operation); }); return node; };
      mount.claude.step.replaceChildren();
      g.module.mount({make, action, row, repaint:() => onChange(), step:before => {
        const body = make('div','setup-step-body'); mount.claude.step.append(...before, body); return {body}; }});
    }
    return g;
  }
  // One sign-in call, as the page's own setup panel runs one (claude-signin.js operate/failed), with the link road's
  // difference: a call this page refuses before any answer came is not an error, it is the line that sends the person
  // to the page where they added this computer (or, for Try again, Link Claude).
  async function runOp(operation, quiet = false) {
    const g = sg;
    if (!g || g.dead || busy || disposed) return false;
    busy = true; busyOp = quiet || !Object.hasOwn(SIGNIN_PROGRESS, operation) ? null : operation;
    if (operation === 'signin-begin') g.beginning = true;
    onChange();
    let ok = false;
    try { ok = await g.module.operate(operation, g.epoch); if (ok) g.answered = true; }
    catch (error) {
      const restored = operation === 'signin-retry' ? g.module.restoreRetry(error) : '';
      if (!disposed && !g.dead) {
        if (g.answered || restored) g.module.failed(operation, error, restored, g.epoch);
        else if (pageRuns && (operation === 'signin-begin' && (refusal(error) || error?.code === 'signin_not_started')
          || g.lost && refusal(error))) {
          // This page ran the link and began the sign-in itself, and that begin never reached the computer: the computer
          // refused it, this browser never sent it, or the computer refused a later call for the attempt of a begin whose
          // answer was lost (core refused that check, which also stops that attempt here). The plan's "begin refused" row.
          // Nothing started, so the attempt is dropped.
          notice = 'closing'; noticeFor = signinKey(); dropSignin();
        }
        // A lost or failed answer on the page that ran the link (a begin that may in fact have started, or a check) is
        // an ordinary failure: the step keeps its attempt and offers Check sign-in progress.
        else if (pageRuns) { if (operation === 'signin-begin') g.lost = true; g.module.failed(operation, error, restored, g.epoch); }
        // Off the setup page, the computer's refusal of a call this view never ran the link for, or a Try again this
        // browser never sent, sends the person back to the setup page: nothing started here. A lost or failed answer
        // proves nothing: the step keeps its attempt and offers Check sign-in progress, as once any call has been answered.
        else if (refusal(error) || operation === 'signin-begin' && error?.code === 'signin_not_started') {
          notice = 'refused'; noticeFor = signinKey(); dropSignin();
        }
        else g.module.failed(operation, error, restored, g.epoch);
      }
    }
    finally {
      busy = false; busyOp = null; g.beginning = false;
      if (!disposed && !g.dead) {
        onChange(); g.module.schedule();
        if (ok && operation === 'signin-begin') void read(); // the read now names this attempt
        // An ending is drawn from the status answer itself (endedView); no timer reads the parts. The next
        // event read (focus, visibility, pageshow, run-ended) refreshes.
      } else if (!disposed) onChange();
    }
    return ok;
  }
  // The team's projects are shown on the workspace page for a started computer with one team (with more, nothing is
  // drawn: no words for several teams are approved).
  const wantsProjects = () => workspacePage && !!current && current.computer === 'started' && current.teams === 1;
  const projectsChanging = () => !!current && (approvedChange || current.projectsChange?.state === 'changing' || !!projects?.changing);
  // A stale answer never replaces a newer one; a lost or unusable one keeps the list already shown for this connection.
  async function loadProjects() {
    if (disposed || !ready() || typeof client.setupProjects !== 'function') return;
    const token = ++projectsToken, epoch = client.snapshot().epoch;
    let value = null;
    try { value = projectsRead(await client.setupProjects()); } catch { value = null; }
    if (disposed || token !== projectsToken || client.snapshot().epoch !== epoch) return;
    if (!value) { projects?.readFailed(); onChange(); return; } // no list yet: the view says so; a list already shown stays
    const was = projectsChanging();
    projects?.set(value);
    if (token > approvedToken) approvedChange = false; // read after the answer: the list says where the change stands
    // The list may say a change runs that the parts read has not seen yet, or that it ended: follow it, or stop.
    if (projectsChanging() !== was) follow();
    onChange();
  }
  // The list is read when the banner is opened and again after each answer; a stale answer never replaces a newer one.
  async function loadList() {
    if (disposed || !ready() || typeof client.setupRequests !== 'function') return;
    const token = ++listToken, epoch = client.snapshot().epoch;
    listReading = true; onChange();
    let value = null;
    try { value = requestList(await client.setupRequests()); } catch { value = null; }
    if (disposed || token !== listToken || client.snapshot().epoch !== epoch) return;
    listReading = false; listFailed = !value;
    if (value) {
      // A stable order while the list is open: rows already shown keep their place (with their fresh words), new ones go
      // at the end, answered ones go. When the rows change, presses are ignored for a moment, so a tap meant for one
      // request can never land on another.
      const prev = list?.rows ?? [], fresh = new Map(value.rows.map(r => [r.permission_id, r]));
      const rows = [...prev.filter(r => fresh.has(r.permission_id)).map(r => fresh.get(r.permission_id)),
        ...value.rows.filter(r => !prev.some(p => p.permission_id === r.permission_id))];
      if (list && (rows.length !== prev.length || rows.some((r, i) => r.permission_id !== prev[i].permission_id))) lockUntil = now() * 1000 + PRESS_LOCK_MS;
      list = Object.freeze({rows, more:value.more});
    }
    onChange();
  }
  function toggleList() {
    if (!workspacePage || !current?.waiting) return;
    listOpen = !listOpen;
    if (listOpen) { list = null; listFailed = false; rowNodes.clear(); void loadList(); } else { ++listToken; listReading = false; }
    onChange();
  }
  function endAnswering() {
    clearTimeout(answerTimer); answerTimer = null; answerStop = false; answering = null;
  }
  // Review and Not yet only ask the page; the page shows the card for Review, and the computer records.
  function pressAnswer(row, decision) {
    if (!workspacePage || answering || !ready() || !['approve','decline'].includes(decision) || decision === 'approve' && !row.answerable) return;
    if (request('answer', {permission_id:row.permission_id, decision}) !== true) return;
    answering = {permission_id:row.permission_id, decision};
    answerTimer = setTimeout(() => { answerTimer = null; if (!disposed && answering) { answerStop = true; onChange(); } }, STOP_AFTER_MS);
    onChange();
  }
  function beginSignin(mode) {
    const signin = current?.signin;
    // Only Try again starts one by this road's own press: the last read says the sign-in ended, or the step's own
    // status check saw it end (the poll reads nothing, so the read may still say waiting).
    const own = sg && sg.generation === signin?.generation && ['needs_attention','cancelled','unknown'].includes(sg.module.state());
    if (!mount || !signin || signin.phase !== 'ended' && !own) return false;
    startSignin(signin.generation, null, mode);
    void runOp('signin-begin');
    return true;
  }
  // The page's answer to this view's request (the entry checked who sent it and its exact keys).
  async function runEnded(message) {
    if (disposed || !message) return false;
    if (message.run === 'answer') {
      // The page's answer to a press: whatever happened, the state and the list are read again (the page draws the
      // card and the ending; the view only repaints what is still waiting).
      endAnswering(); onChange();
      await read(); // a good read also reads the open list again
      return true;
    }
    if (message.run === 'project') {
      // A project run: the page drew the card and its ending. Approved: the computer runs the change, so the view says
      // so until a read answers, then follows it. Refused (other): nothing ran, and the page cannot run one, so the
      // buttons go until a new connection and nothing is read again.
      projects?.runEnded(message);
      if (message.outcome === 'approved') {
        approvedChange = true; approvedFrom = JSON.stringify(current?.projectsChange ?? null); approvedToken = projectsToken;
        projectReads = PROJECT_READS;
      }
      onChange();
      if (!(message.outcome === 'refused' && message.reason === 'other')) await read(true);
      return true;
    }
    if (message.run === 'team') {
      // A team run: its line, then one fresh read, which says where the start stands. Refused (other): nothing ran.
      // Approved: the computer has the start (or the goal), so the view says it is under way until a read answers.
      team?.runEnded(message);
      if (message.outcome === 'approved' && current?.start) { current = {...current, start:LAUNCHING}; onChange(); }
      if (!(message.outcome === 'refused' && message.reason === 'other')) await read();
      return true;
    }
    if (message.run !== 'link') {
      // An update answer: stopped means the page showed its offer; refused (other) means it has none to show, so the
      // button that asked for it goes (N12's line stays).
      if (message.outcome !== 'refused') return false;
      noOffer = true; onChange(); return true;
    }
    // The workspace page answers a Link Claude it cannot run there (refused, other) at once: nothing ran, so nothing is
    // read again, and Link Claude stays hidden until a new connection.
    if (workspacePage && waiting && message.outcome === 'refused' && message.reason === 'other') {
      wait(false); linkNotHere = true; onChange(); return true;
    }
    // An approval this view waited for keeps its waiting line with no button until that read answers, so Link Claude never
    // flashes back between an approval and its begin. Any other answer, or one this view never waited for, settles nothing.
    const expecting = waiting, settle = expecting && message.outcome === 'approved';
    wait(false); if (settle) settling++;
    onChange();
    let value = false;
    try { value = await read(); } // once, fresh (never one sent before this answer); the only read this answer asks for
    finally { if (settle) settling--; }
    if (!disposed) onChange();
    // Approved and still waiting: the sign-in begins by itself, once. After Stop waiting it waits for its own button.
    if (message.outcome === 'approved' && expecting && value && !disposed && !busy && current?.signin?.phase === 'approved'
      && current.signin.attempt_id === null) {
      if (!sg) startSignin(current.signin.generation, null, 'begin');
      void runOp('signin-begin');
    }
    return true;
  }
  const canLink = () => pageRuns && !linkNotHere;
  // The Bots step (team-start.js): a started computer with no team and no Launch or team approval, on the workspace
  // page, for a core that can start a team there. Once Claude is linked it offers Start team.
  const botsStep = () => current.teams === 0 && current.team === 'none' && stateKind(current.start) === 'none';
  const startsHere = () => workspacePage && current.link === 'available' && !!current.start;
  function pressLink() {
    if (!canLink() || busy || waiting || settling) return; // a second press of a double-click asks nothing more
    notice = null;
    if (request('link') === true) { wait(true); onChange(); }
  }
  // An answer kept through a renewal or a session check stays shown while it lasts, and one kept through a ride while
  // the entry checks the connection again.
  const live = () => { const {state, epoch} = client.snapshot();
    return !!current && (ready() || ['renewing','checking'].includes(state) || state === 'unavailable' && riding()) && epoch === current.epoch; };
  const started = () => live() && current.computer === 'started';
  function mountView(document) {
    const make = (tag, className, text) => { const node = document.createElement(tag); node.className = className; if (text !== undefined) node.textContent = text; return node; };
    const root = make('section','workspace-parts'); root.hidden = true; root.tabIndex = -1;
    const rowsList = make('ul','parts-list'); rowsList.setAttribute('role','list');
    // The request banner, in the header of the strip: one button, and under it the list it opens.
    const asks = make('div','part-requests'); asks.hidden = true;
    const banner = make('button','pill setup-primary part-requests-banner'); banner.type = 'button'; banner.id = 'part-requests-banner';
    banner.setAttribute('aria-expanded','false'); banner.setAttribute('aria-controls','part-requests-list');
    banner.addEventListener('click', () => { if (!banner.disabled) toggleList(); });
    const asksList = make('div','part-requests-list'); asksList.id = 'part-requests-list'; asksList.hidden = true;
    asks.append(banner, asksList);
    root.append(asks, rowsList);
    const rows = {};
    for (const part of PARTS) {
      const row = make('li','part'), mark = make('span','part-mark'), label = make('strong','part-name'), status = make('span','part-status');
      row.dataset.part = part; mark.setAttribute('aria-hidden','true'); row.append(mark,label,status); rowsList.append(row);
      rows[part] = {row,label,status};
    }
    chart?.dispose(); team?.dispose();
    chart = createTeamChart({document, client, variant:'parts', accepts:acceptsParts, enabled:wantsTeam, onChange:() => { if (!disposed) onChange(); }});
    chart.root.className += ' part-team';
    team = createTeamStart({storageKey:teamKey, request:() => request('team', null), onHanded:() => onStartHanded(), copyText, now,
      stopAfter:STOP_AFTER_MS, setTimeout, clearTimeout, onChange:() => { if (!disposed) onChange(); }});
    rows.bots.row.append(team.build(document, chart.root));
    projects?.dispose(); projectsFor = null;
    projects = createTeamProjects({request:ask => request('project', ask), words:{waiting:TEAM_START_TEXT.waiting, stop:CLAUDE_TEXT.stop},
      stopAfter:STOP_AFTER_MS, setTimeout, clearTimeout, onChange:() => { if (!disposed) onChange(); }});
    root.append(projects.build(document)); // its own full-width block below the status rows, not inside the Bots row
    // The Claude part, inside the provider row: one line, at most one button, and the lifted sign-in step.
    const claudeBox = make('div','part-claude'), line = make('p','part-claude-line'), actions = make('div','setup-actions'),
      button = make('button','pill setup-primary part-claude-button'), stop = make('button','pill ghost part-claude-button',CLAUDE_TEXT.stop),
      step = make('div','part-claude-step');
    line.setAttribute('role','status'); button.type = 'button'; stop.type = 'button'; actions.append(button,stop);
    claudeBox.append(line,actions,step); rows.provider.row.append(claudeBox);
    button.addEventListener('click', () => {
      if (button.disabled) return;
      const operation = button.dataset.operation;
      if (operation === 'link') pressLink();
      else if (operation === 'update') request('update'); // only asks the page to show its own offer; the view never updates anything
      else if (operation === 'try_again') { if (!busy && beginSignin('retry')) onChange(); }
      else if (operation === 'check_again') void read();
    });
    stop.addEventListener('click', () => { wait(false); onChange(); });
    mount = {root,rows,make,asks,banner,asksList,claude:{box:claudeBox,line,button,stop,step}};
    return root;
  }
  // visible: whether the entry shows the view at all (it keeps today's panel while that panel follows its own launch).
  function render(visible = true) {
    if (!mount) return;
    const {root,rows} = mount, shown = visible && started();
    root.hidden = !shown;
    // The request bar may sit above the chat (phone-layout.js), out from under root: it hides with the view.
    if (!shown) { mount.asks.hidden = true; return; }
    const set = (part, label, state, text) => {
      const {row,label:node,status} = rows[part];
      if (node.textContent !== label) node.textContent = label;
      if (status.textContent !== text) status.textContent = text; // no repeated announcement
      row.dataset.state = state;
    };
    const computer = name();
    root.setAttribute('aria-label', computer);
    set('computer', computer, 'linked', PART_TEXT.linked);
    const linked = current.provider === 'linked' || sg?.module.state() === 'connected'; // the step's own answer counts before a read says it
    set('provider', names?.provider ?? PART_TEXT.provider, linked ? 'linked' : current.provider, linked ? PART_TEXT.linked : PART_TEXT.notLinked);
    // The Bots step shows even where the starter team read is refused.
    const step = botsStep(), here = startsHere();
    const kind = stateKind(current.start);
    const starting = kind !== 'none' && (kind !== 'running' || seenRunning(current.start)) ? TEAM_STATUS[kind] : null;
    const starter = wantsTeam() && !!chart?.shown(), named = starter || step && here;
    set('bots', names?.bots ?? PART_TEXT.bots, starting ? kind : current.teams ? 'teams' : named ? 'starter' : 'none',
      starting ?? (current.teams === 1 ? PART_TEXT.oneTeam : current.teams ? '' : named ? PART_TEXT.starter : PART_TEXT.none));
    if (chart && !starter) chart.root.hidden = true;
    // Once Claude is linked the starter team folds to one line (Show opens it), so Start team sits near the top.
    chart?.collapse(linked && step && here);
    root.dataset.teams = String(current.teams);
    team?.render({start:current.start, teams:current.teams, step, linked, canRun:here, live:ready(), chart:starter});
    renderClaude(claudeView());
    renderRequests();
    projects?.render({shown:wantsProjects(), live:ready(), changing:approvedChange || current.projectsChange?.state === 'changing',
      failed:current.projectsChange?.state === 'failed'});
    // The helper has no name in core: drawn only when the embedding page names it.
    rows.helper.row.hidden = !names?.helper;
    if (names?.helper) set('helper', names.helper, current.helper, current.helper === 'later' ? PART_TEXT.later : PART_TEXT.asleep);
  }
  // The banner (count from the read's team.requests_waiting) and, once opened, the list from setup-requests. Hidden at 0.
  function renderRequests() {
    const {asks,banner,asksList,make} = mount, count = workspacePage ? current.waiting : 0;
    asks.hidden = !count;
    if (!count) { if (listOpen) { listOpen = false; ++listToken; listReading = false; } asksList.hidden = true; asksList.replaceChildren(); return; }
    const text = count === 1 ? REQUEST_TEXT.one : REQUEST_TEXT.many(count);
    if (banner.textContent !== text) banner.textContent = text;
    banner.setAttribute('aria-expanded', String(listOpen));
    asksList.hidden = !listOpen;
    if (!listOpen) return;
    const nodes = [];
    if (listFailed) nodes.push(make('p','part-requests-line', REQUEST_TEXT.failed));
    else if (!list) nodes.push(make('p','part-requests-line', REQUEST_TEXT.loading));
    else if (!list.rows.length) nodes.push(make('p','part-requests-line', REQUEST_TEXT.none));
    const locked = () => now() * 1000 < lockUntil, seen = new Set();
    for (const row of list?.rows ?? []) {
      seen.add(row.permission_id);
      const signature = [row.kind, row.answerable, row.asked_by, row.project, row.task_title].join('|');
      let entry = rowNodes.get(row.permission_id);
      if (entry?.signature !== signature) {
        const item = make('div','part-request'), buttons = [];
        item.dataset.kind = row.kind; item.append(make('p','part-request-words', requestWords(row)));
        if (row.task_title) item.append(make('p','part-request-task', row.task_title));
        const actions = make('div','setup-actions');
        const choose = (label, className, decision) => { const b = make('button', 'pill ' + className, label); b.type = 'button';
          b.addEventListener('click', () => { if (!b.disabled && !locked()) pressAnswer(row, decision); }); buttons.push(b); return b; };
        if (row.answerable) actions.append(choose(REQUEST_TEXT.review, 'setup-primary', 'approve'));
        actions.append(choose(REQUEST_TEXT.notYet, 'ghost', 'decline'));
        item.append(actions);
        entry = {signature, item, buttons}; rowNodes.set(row.permission_id, entry);
      }
      for (const b of entry.buttons) b.disabled = !!answering || !ready();
      nodes.push(entry.item);
    }
    for (const id of [...rowNodes.keys()]) if (!seen.has(id)) rowNodes.delete(id);
    if (list?.more) nodes.push(make('p','part-requests-line', REQUEST_TEXT.more));
    if (answering) {
      const wait = make('p','part-requests-line', TEAM_START_TEXT.waiting); wait.setAttribute('role','status'); nodes.push(wait);
      if (answerStop) {
        if (!stopNode) { stopNode = make('button','pill ghost', CLAUDE_TEXT.stop); stopNode.type = 'button';
          stopNode.addEventListener('click', () => { endAnswering(); onChange(); }); }
        nodes.push(stopNode);
      }
    } else stopNode = null;
    // Patch in place: a node already in its place is not touched, so keyboard focus stays where it is.
    nodes.forEach((node, i) => { if (asksList.children[i] !== node) asksList.insertBefore(node, asksList.children[i] ?? null); });
    for (const extra of [...asksList.children].slice(nodes.length)) extra.remove();
  }
  // What the Claude part shows for this read (the table in the plan's section on the Claude part): a line, at most one
  // button, or the lifted sign-in step.
  // The ending a status check just reported, before any read has said it: the same line and button the read would give.
  function endedView() {
    const m = sg?.module, state = m?.state();
    if (!['connected','needs_attention','cancelled','unknown'].includes(state)) return null;
    if (state === 'connected') return {line:CLAUDE_TEXT.saved};
    // A status cannot say whether the computer still holds an unconfirmed sign-in, so that ending keeps Check again,
    // whose read says.
    const unconfirmed = state === 'unknown' && m.reason() === 'child_quiet_unproven';
    const ending = linkEnding({state, reason:m.reason(), code_sent:m.flags().sent, retryable:m.retryable(), unconfirmed});
    return {line:ending.line, button:ending.button === 'link' && !canLink() ? null : ending.button};
  }
  function claudeView() {
    const c = current, signin = c.signin;
    // Waiting for the page's answer: the line, and Stop waiting only once the wait has lasted (never where Link Claude was before then).
    const waitingView = {line:CLAUDE_TEXT.waiting, button:stopShown ? 'stop' : null};
    if (c.provider === 'linked' || sg?.module.state() === 'connected') return {line:CLAUDE_TEXT.saved};       // linked wins over any sign-in
    if (savedEntry) return c.link === 'not_here' ? {} : {line:CLAUDE_TEXT.elsewhere};
    if (notice === 'closing') return {line:LINK_CLOSING, button:canLink() ? 'link' : null};
    if (signin && signin.phase !== 'ended') {
      const done = endedView();
      if (done) return done;
      if ((waiting || settling) && signin.attempt_id === null) return waitingView;
      return notice === 'refused' ? {line:CLAUDE_TEXT.elsewhere} : {step:true};
    }
    // A Try again answered after this read: the step follows the new attempt (also one whose begin lost its answer, which
    // may have started, so it keeps it and offers Check sign-in progress) until a read names the current attempt.
    if (signin && !busy && sg?.generation === signin.generation && (sg.module.attempt()?.attempt_id ?? signin.attempt_id) !== signin.attempt_id)
      return endedView() ?? {step:true};
    if (signin) {
      const ending = linkEnding(signin), button = ending.button;
      return {line:ending.line, button:button === 'link' && !canLink() ? null : button};
    }
    if (c.link === 'not_here') return {};                                // a nine-card computer links Claude in its own road
    if (c.link === null) return pageRuns ? (noOffer ? {line:CLAUDE_TEXT.update} : {line:CLAUDE_TEXT.update, button:'update'}) : {line:CLAUDE_TEXT.elsewhere};
    if (!pageRuns) return {line:CLAUDE_TEXT.elsewhere};
    if (linkNotHere) return {};
    if (waiting || settling) return waitingView;
    return {button:'link'};
  }
  // view: claudeView()'s answer for this render.
  function renderClaude(view) {
    const {box,line,button,stop,step} = mount.claude;
    const text = view.line ?? '';
    if (line.textContent !== text) line.textContent = text;
    line.hidden = !text;
    const main = view.button && view.button !== 'stop' ? view.button : null;
    button.hidden = !main; stop.hidden = view.button !== 'stop';
    if (main) {
      button.dataset.operation = main;
      const label = main === 'link' ? CLAUDE_TEXT.link : main === 'update' ? CLAUDE_TEXT.goUpdate : LINK_ENDING_BUTTONS[main];
      if (button.textContent !== label) button.textContent = label;
      button.disabled = busy || !ready();
    }
    step.hidden = !view.step;
    box.hidden = !text && !main && view.button !== 'stop' && !view.step;
    if (view.step && sg) {
      const f = sg.module.flags();
      const lead = f.typed ? 'code' : f.waitingLink ? 'link' : f.retryOffered ? 'retry'
        : f.manualCheck && !f.ended && f.refusal !== 'attempt' ? 'status' : null;
      sg.module.paint({live:ready(), busy, shown:true, flags:f, filled:(name, quiet) => lead === name ? 'pill setup-primary' : quiet});
    }
  }
  return Object.freeze({connectionChanged, refresh:() => read(true), started, render, mountView, runEnded,
    // The entry's hold ended: a read it kept back is sent now, once; with none kept back nothing is sent.
    release:() => held ? read() : Promise.resolve(false),
    teams:() => started() ? current.teams : null,
    // The computer's read says it has no team and no Launch under way (true of a reset computer too).
    noTeam:() => live() && current.teams === 0 && current.team === 'none',
    // Whether an answer for this connection is held, whatever it says; until one is, the entry keeps its form.
    answered:() => live(),
    checking:() => !!reading,
    // The computer says a Launch it dispatched has not finished cleanly (in progress, or needing attention). Not tied to
    // started(): a first team's Launch runs on a computer that reads not_started until its configuration is committed,
    // and the panel must not say "nothing runs yet" there either. It only hides that line and holds the panel.
    // A team start the computer reports (team.start) is not such a Launch: the parts show it.
    launchUnfinished:() => live() && current.team === 'launch_unfinished' && stateKind(current.start) === 'none',
    // The answer held says a change that restarts the team is under way: a team start moving on, or its projects
    // changing. Kept through a ride, so the entry can say the team is restarting rather than that it lost the computer.
    restarting:() => live() && (MOVING.includes(stateKind(current.start)) || projectsChanging()),
    get root() { return mount?.root ?? null; },
    dispose() { projects?.dispose(); projects = null; dropSignin(); clearTimeout(answerTimer); clearTimeout(stopTimer); clearTimeout(followTimer); stopTimer = followTimer = null; disposed = true; current = null; chart?.dispose(); chart = null;
      team?.dispose(); team = null; mount = null; }});
}
