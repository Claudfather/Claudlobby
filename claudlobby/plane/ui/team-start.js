// The Bots step's team start, in the order a first visit takes: see the bots, link Claude, then the goal and Start team.
// It also says where a team start stands, from the parts read's team.start (plane/team_start.py team_state).
// Nothing here starts anything. Start team and Send the goal only ask the embedding page (request-run with run 'team'),
// which shows the computer's own card; the computer decides. The goal a person types is kept as a draft in this
// browser's storage, for this computer, until the computer reports a start, so a reload never loses it.
// Every string is set with textContent, so nothing read from the computer can become markup.
export const TEAM_START_TEXT = Object.freeze({
  link:'Link Claude to start your team',
  goal:'What should your team work on?',
  start:'Start team',
  later:'You can change this later.',
  // While the page shows the computer's card as a dialog, for Start team and Send the goal alike.
  waiting:'Waiting for your OK on this page…',
  stop:'Stop waiting',
  paragraph:'Keep it to one paragraph.', repair:'Make one paragraph',
  unsupported:'Remove hidden or unsupported characters.', strip:'Remove them',
  long:'That’s longer than 2000 characters.',
  send:'Send the goal',
  details:'Details', copy:'Copy details', copied:'Copied.', notCopied:'Couldn’t copy. Select the details to copy them.'});
// What each team.start state says (core's names); the Bots row's short status beside it.
export const TEAM_STATE_TEXT = Object.freeze({
  planning:'Getting your team ready…',
  launching:'Starting your team… This can take a few minutes. You can leave this page.',
  slow:'This is taking longer than usual. You can leave this page and check back later.',
  goal_unsent:'Your team is running, but it hasn’t received your goal yet.',
  failed:'Your team couldn’t start.',
  failedHelp:'This page can’t fix it yet. Copy the details below; you’ll need them to get help.',
  running:'Your team is working on your goal.',
  runningOnly:'Your team is running.',
  started:'Your team was started.',
  unknown:'Your computer reports a state this page doesn’t know yet.',
  unknownNext:'Reload this page. If it stays, update your computer.'});
export const TEAM_STATUS = Object.freeze({planning:'Getting ready', launching:'Starting', goal_unsent:'Goal not sent',
  failed:'Needs help', running:'Running', unknown:'Unknown state'});
// How the page's team run ended (its run-ended answer): one line, or none where the next read says it. A run that
// would send the goal of a team that runs (Send the goal) has its own lines for the person's own ending.
export const TEAM_OUTCOME_TEXT = Object.freeze({declined:'Your team wasn’t started.',
  timed_out:'That took too long. Press Start team again.'});
export const SEND_OUTCOME_TEXT = Object.freeze({declined:'Your goal wasn’t sent.',
  timed_out:'That took too long. Press Send the goal again.'});
export const TEAM_REASON_TEXT = Object.freeze({
  not_linked:'Link Claude first, then start your team.',
  team_exists:'Your team is already set up.',
  busy:'Your computer is finishing an update. Try again in a few minutes.',
  use_full_guide:'This computer was set up the older way. Start its team from setup.',
  setup_denied:'Your access to this computer changed. Open your workspace again.',
  preview_lapsed:'That took too long. Press Start team again.',
  project_exists:'A folder your team needs is already on your computer.',
  project_unavailable:'Your computer couldn’t make the project. Nothing was started. Press Start team to try again.',
  not_here:'Starting a team from the website works on Linux computers for now.',
  not_started:'Your computer isn’t set up yet.',
  goal_format:'Keep your goal to one paragraph, then press Start team again.',
  sender_name_refused:'That team name can’t be used. Press Start team again and choose another.',
  // The run's own admission, before any intent (the same as for Link Claude).
  revision_differs:'Your computer needs an update before it can start a team. Use Update on this page.',
  installation_changed:'Your computer needs an update before it can start a team. Use Update on this page.',
  // Core refuses the finish once a later update replaced the start's own; nothing on this page can send it then.
  goal_unsendable:'Your computer was updated after your team started, so this page can’t send its goal anymore. This page can’t fix that yet.',
  // The page takes a team run only on the workspace opened from the Workspace link.
  other:'Open your workspace from the Workspace link to start your team.'});
export const PROJECT_EXISTS_HELP = 'Rename or move it, then press Start team again.';
// Every reason a team run may end refused with: core's refusal names for the team intent, and the page's own. The
// read shows team_start_failed and no_team, so they have no line here.
export const TEAM_RUN_REASONS = Object.freeze([...Object.keys(TEAM_REASON_TEXT), 'team_start_failed', 'no_team']);
const GOAL_WORDS = Object.freeze({sent:'Goal: sent to your team.', pending:'Goal: waiting to be sent.',
  not_sent:'Goal: not sent.', unknown:'Goal: not confirmed.'});

// Core's rule for the goal a team run carries (team_start.py _one_paragraph): one paragraph of 1 to 2000 code points,
// with no white space at either end and no character of these kinds: controls (C0, DEL, C1), line and paragraph
// separators, format characters (bidi controls included) except U+200D, the zero-width joiner that keeps emoji
// sequences whole, private use, unassigned code points and surrogates, so a lone surrogate too. The view trims the
// ends itself. Property escapes are already needed by the trim, as in guided-setup.js.
export const GOAL_MAX = 2000;
export const COUNT_FROM = 1800; // the counter shows from here
const BREAKS = /[\t\n\v\f\r\u0085\u2028\u2029]/;
const trimGoal = value => value.replace(/^\p{White_Space}+|\p{White_Space}+$/gu, '');
// In Unicode mode a lone surrogate is a code point of its own (Cs), so no isWellFormed is needed.
const UNCARRIED = /(?!\u200d)[\p{Cc}\p{Zl}\p{Zp}\p{Cf}\p{Co}\p{Cn}\p{Cs}]/gu;
export function teamGoal(value) {
  const goal = trimGoal(typeof value === 'string' ? value : ''), length = [...goal].length;
  UNCARRIED.lastIndex = 0;
  const problem = !goal ? 'empty' : length > GOAL_MAX ? 'long' : BREAKS.test(goal) ? 'paragraph'
    : UNCARRIED.test(goal) ? 'unsupported' : null;
  return {goal:problem ? null : goal, length, problem};
}
export const withoutUncarried = value => value.replace(UNCARRIED, '');
const REPAIRS = Object.freeze({paragraph:value => oneParagraph(value), unsupported:value => withoutUncarried(value)});
export const oneParagraph = value => value.split(/[\t\n\v\f\r\u0085\u2028\u2029]+/).map(trimGoal).filter(Boolean).join(' ');

// A start the computer reports as handed over: the draft has done its job.
const DISPATCHED = Object.freeze(['launching','goal_unsent','failed','running']);
// With a team on the computer its own view says the rest: these starts still need the person (and running, until its
// goal is sent).
const NEEDS_PERSON = Object.freeze(['launching','goal_unsent','failed','unknown']);
const KNOWN = Object.freeze(['none','planned','planning',...DISPATCHED]);
// none and planned (a card nobody answered, which a new start replaces) both draw the Bots step.
export const stateKind = start => !start ? 'none' : !KNOWN.includes(start.state) ? 'unknown' : start.state === 'planned' ? 'none' : start.state;
// Running is said only while the computer's live poll sees the team's bots up (team.start.live): a start that
// finished says nothing of a team stopped since.
export const seenRunning = start => start?.state === 'running' && start.live === 'up';
export const SLOW_AFTER = 900; // seconds of launching before "taking longer than usual"
const DRAFT_LIMIT = 8192; // UTF-16 units kept in storage; a longer field is still shown, only not saved
let fields = 0; // each goal field's hint has its own id in the document

// storage: this browser's storage on the view's own origin (localStorage when left out); storageKey: this computer's
// key in it, or null to keep nothing. request(goal): asks the page to run the team intent with that goal, or with none
// (null) to send the goal of a team that runs; true when it was sent. onLink(): the parts view's own Link Claude press.
export function createTeamStart({storage, storageKey = null, request = () => false, onLink = () => {},
  copyText = async () => {}, now = () => Date.now()/1000, stopAfter = 10000,
  setTimeout = globalThis.setTimeout, clearTimeout = globalThis.clearTimeout, onChange = () => {}} = {}) {
  let store = storage;
  if (store === undefined) try { store = globalThis.localStorage ?? null; } catch { store = null; }
  const get = key => { try { const value = store?.getItem(key); return typeof value === 'string' ? value : null; } catch { return null; } };
  const put = (key, value) => { try { if (!store) return;
    if (value === null) { if (typeof store.removeItem === 'function') store.removeItem(key); else store.setItem(key, ''); } else store.setItem(key, value); } catch {} };
  let draft = storageKey ? (get(storageKey) ?? '').slice(0, DRAFT_LIMIT) : '';
  // waiting: 'start' or 'send' while the page has not answered this view's press; stopShown once it has lasted.
  let waiting = null, stopShown = false, stopTimer = null, slowTimer = null, disposed = false;
  // ending: the page's answer to the last team run, shown while the read's state is the one it came with.
  // notHere: the page answered refused (other): it takes no team run here, until a new connection.
  // asked: what this view's last press asked for ('start' or 'send'), so a late answer is still read as its own.
  // since: when the current launch was first seen; sinceCleared: its stored marker was dropped for a read that is not launching.
  let ending = null, notHere = false, copied = null, since = null, sinceCleared = false, last = null, mount = null, drawnLines = '', asked = 'start';
  function save() { if (storageKey && draft.length <= DRAFT_LIMIT) put(storageKey, draft || null); }
  // The goal's check, for the draft it was last run on: a render that leaves the draft alone runs none.
  let checked = null;
  const check = () => checked?.draft === draft ? checked.value : (checked = {draft, value:teamGoal(draft)}).value;
  function wait(kind) {
    clearTimeout(stopTimer); stopTimer = null; stopShown = false; waiting = kind;
    if (kind) stopTimer = setTimeout(() => { stopTimer = null; if (!disposed && waiting) { stopShown = true; onChange(); } }, stopAfter);
  }
  // kind: 'start' (with the goal) or 'send' (none: the goal of a team that runs).
  function press(kind) {
    if (waiting || notHere || !last?.canRun) return;
    const goal = kind === 'start' ? check().goal : null;
    if (kind === 'start' && !goal) return;
    ending = null;
    if (goal && draft !== goal) { draft = goal; if (mount) mount.area.value = goal; save(); } // the field shows what is sent
    if (request(goal) === true) { asked = kind; wait(kind); }
    onChange();
  }
  // The page's answer (the entry checked who sent it and its exact keys). The host reads the parts once after it.
  function runEnded(message) {
    if (disposed) return;
    wait(null);
    if (message.outcome === 'refused' && message.reason === 'other') notHere = true;
    const lapsed = message.outcome === 'timed_out' || message.reason === 'preview_lapsed';
    const text = asked === 'send' && (lapsed || message.outcome === 'declined')
      ? SEND_OUTCOME_TEXT[lapsed ? 'timed_out' : 'declined']
      : message.outcome === 'refused' ? TEAM_REASON_TEXT[message.reason] : TEAM_OUTCOME_TEXT[message.outcome];
    ending = text ? {text, help:message.reason === 'project_exists' ? PROJECT_EXISTS_HELP : null, kind:stateKind(last?.start)} : null;
    onChange();
  }
  // A new connection: the page is asked again.
  function connectionChanged() { notHere = false; }
  // The time a launch was first seen here, kept with the draft so a page opened again still knows it. A launch with
  // no request id cannot be told from another, so its time is kept in this page only.
  const sinceKey = storageKey && storageKey + ':launching';
  function launchSince(requestId) {
    if (since && since.request_id === requestId) return since.at;
    const stored = requestId !== null && sinceKey;
    let kept = null; if (stored) try { kept = JSON.parse(get(sinceKey) ?? 'null'); } catch {}
    since = kept && kept.request_id === requestId && Number.isFinite(kept.at) && kept.at <= now() ? kept : {request_id:requestId, at:now()};
    if (stored) put(sinceKey, JSON.stringify(since));
    return since.at;
  }

  function build(document, chart) {
    const make = (tag, className, text) => { const node = document.createElement(tag); if (className) node.className = className;
      if (text !== undefined) node.textContent = text; return node; };
    const button = (label, className, onClick) => { const node = make('button', className, label); node.type = 'button';
      node.addEventListener('click', () => { if (!node.disabled) onClick(); }); return node; };
    const row = (...nodes) => { const node = make('div', 'setup-actions'); node.append(...nodes); return node; };
    const stopButton = () => button(TEAM_START_TEXT.stop, 'pill ghost part-team-button', () => { wait(null); onChange(); });
    const root = make('div', 'part-team-start'); root.hidden = true;
    const form = make('div', 'part-team-form');
    const link = button(TEAM_START_TEXT.link, 'pill setup-primary part-team-button', () => onLink());
    const linkRow = row(link);
    const goal = make('div', 'part-team-goal'), field = make('label', 'setup-field'), area = make('textarea', 'setup-input part-team-field');
    area.rows = 3; area.value = draft;
    area.addEventListener('input', () => { draft = area.value; ending = null; save(); onChange(); });
    // On a phone the keyboard must not cover Start team: once the field has focus the button is brought into view.
    area.addEventListener('focus', () => setTimeout(() => { if (!disposed && mount) mount.start.scrollIntoView?.({block:'nearest'}); }, 300));
    field.append(make('span', 'setup-field-label', TEAM_START_TEXT.goal), area);
    const start = button(TEAM_START_TEXT.start, 'pill setup-primary part-team-button', () => press('start')), stop = stopButton();
    const hint = make('p', 'setup-hint part-team-hint'); hint.id = 'part-team-hint-' + ++fields; hint.setAttribute('role', 'status');
    area.setAttribute('aria-describedby', hint.id);
    // One fix for the problem shown: line breaks to one paragraph, or hidden characters removed.
    const repair = button(TEAM_START_TEXT.repair, 'pill ghost part-team-button', () => {
      const {problem} = check();
      if (area.disabled || !REPAIRS[problem]) return;
      draft = REPAIRS[problem](draft); area.value = draft; save(); onChange(); area.focus?.(); });
    const counter = make('p', 'part-team-counter'), later = make('p', 'part-team-later', TEAM_START_TEXT.later);
    goal.append(field, row(start, stop), hint, repair, counter, later);
    form.append(linkRow, goal);
    const note = make('p', 'part-team-line'); note.setAttribute('role', 'status');
    const noteDetails = make('details', 'part-team-details'), noteHelp = make('p', 'part-team-detail');
    noteDetails.append(make('summary', '', TEAM_START_TEXT.details), noteHelp);
    // The start's state: its line, a second line, at most one button, and its details in a drawer.
    const state = make('div', 'part-team-state'), line = make('p', 'part-team-line'), extra = make('p', 'part-team-line part-team-extra');
    line.setAttribute('role', 'status');
    const send = button(TEAM_START_TEXT.send, 'pill setup-primary part-team-button', () => press('send')), sendStop = stopButton();
    const details = make('details', 'part-team-details'), detailLines = make('div', 'part-team-detail-lines');
    const copy = button(TEAM_START_TEXT.copy, 'pill ghost part-team-button', () => {
      const text = detailText(); if (!text) return;
      copied = null;
      Promise.resolve().then(() => copyText(text)).then(() => { copied = 'yes'; }, () => { copied = 'no'; })
        .then(() => { if (!disposed) onChange(); });
    });
    const copyNote = make('p', 'part-team-detail'), copyRow = row(copy); copyNote.setAttribute('role', 'status');
    details.append(make('summary', '', TEAM_START_TEXT.details), detailLines, copyRow, copyNote);
    state.append(line, extra, row(send, sendStop), details);
    root.append(...(chart ? [chart] : []), form, state, note, noteDetails);
    mount = {root, form, linkRow, link, goal, area, start, stop, hint, repair, counter, note, noteDetails, noteHelp,
      state, line, extra, send, sendStop, details, detailLines, copyRow, copyNote, make};
    return root;
  }
  // The details a failed start can copy: what the computer said, and its request id.
  function detailText() {
    const start = last?.start;
    return start ? [TEAM_STATE_TEXT.failed, start.line, start.request_id ? 'Request: ' + start.request_id : null].filter(Boolean).join('\n') : '';
  }
  const set = (node, text) => { if (node.textContent !== text) node.textContent = text; node.hidden = !text; };

  // input: start, the parts read's team.start (null from a core with none); teams, the computer's team count; step,
  // whether the Bots step is drawn here (a started computer with no team and no Launch under way); offerLink, whether
  // its Link Claude is the one this view offers; linked, Claude is linked; canRun, this page may be asked to run the
  // team intent; live, the connection reads; chart, the starter team is shown above.
  function render(input) {
    last = input;
    if (!mount) return;
    const m = mount, kind = stateKind(input.start);
    if (DISPATCHED.includes(kind)) {
      // The computer has the goal now: the draft is done, and so is a wait for its start card. A wait to send the
      // goal ends once the team no longer waits for it.
      if (draft) { draft = ''; m.area.value = ''; save(); }
      if (waiting && (waiting === 'start' || kind !== 'goal_unsent')) wait(null);
    }
    if (kind !== 'launching') {
      clearTimeout(slowTimer); slowTimer = null;
      // The marker belongs to that launch: once a read says something else it goes, here and in storage.
      if (since || !sinceCleared && input.start) { since = null; sinceCleared = true; if (sinceKey) put(sinceKey, null); }
    } else sinceCleared = false;
    const formShown = kind === 'none' && input.step && (input.offerLink || input.linked && input.canRun);
    const stateShown = kind !== 'none' && (!input.teams || NEEDS_PERSON.includes(kind)
      || kind === 'running' && input.start.goal?.state !== 'sent');
    m.root.hidden = !formShown && !stateShown && !input.chart;
    m.form.hidden = !formShown;
    m.linkRow.hidden = !(formShown && input.offerLink && !input.linked);
    m.link.disabled = !!input.linkDisabled || !input.live;
    m.goal.hidden = !(formShown && input.linked && input.canRun);
    if (!m.goal.hidden) {
      const value = check();
      if (m.area.value !== draft) m.area.value = draft;
      m.start.hidden = notHere; m.start.disabled = !!waiting || !!value.problem || !input.live;
      m.stop.hidden = !(waiting === 'start' && stopShown);
      const hint = value.problem && value.problem !== 'empty' ? TEAM_START_TEXT[value.problem] : '';
      set(m.hint, hint);
      m.area.setAttribute('aria-invalid', String(!!hint));
      m.repair.hidden = !REPAIRS[value.problem];
      const fix = value.problem === 'unsupported' ? TEAM_START_TEXT.strip : TEAM_START_TEXT.repair;
      if (m.repair.textContent !== fix) m.repair.textContent = fix;
      set(m.counter, value.length >= COUNT_FROM ? `${value.length.toLocaleString('en-US')} of ${GOAL_MAX.toLocaleString('en-US')} characters` : '');
    }
    // The waiting line, or the page's answer while the read still says what it said when the answer came.
    const shownEnding = ending && ending.kind === kind ? ending : null;
    set(m.note, waiting === 'start' && formShown || waiting === 'send' && kind === 'goal_unsent' ? TEAM_START_TEXT.waiting
      : shownEnding && (formShown || stateShown) ? shownEnding.text : '');
    set(m.noteHelp, !waiting && shownEnding?.help && (formShown || stateShown) ? shownEnding.help : '');
    m.noteDetails.hidden = m.noteHelp.hidden;
    m.state.hidden = !stateShown;
    if (stateShown) renderState(kind, input);
  }
  function renderState(kind, input) {
    const m = mount, start = input.start;
    let main = TEAM_STATE_TEXT[kind] ?? '', second = '', lines = [];
    if (kind === 'launching') {
      const slow = now() - launchSince(start.request_id ?? null) >= SLOW_AFTER;
      if (slow) second = TEAM_STATE_TEXT.slow;
      else if (!slowTimer) {
        const left = Math.max(0, Math.min(SLOW_AFTER, since.at + SLOW_AFTER - now()));
        slowTimer = setTimeout(() => { slowTimer = null; if (!disposed) onChange(); }, left * 1000 + 50);
      }
    }
    if (kind === 'failed') { second = TEAM_STATE_TEXT.failedHelp; if (start.line) lines.push(start.line); }
    if (kind === 'running') {
      main = !seenRunning(start) ? TEAM_STATE_TEXT.started
        : start.goal?.state === 'sent' ? TEAM_STATE_TEXT.running : TEAM_STATE_TEXT.runningOnly;
      const words = GOAL_WORDS[start.goal?.state];
      if (words) lines.push(words);
      if (start.goal?.reason) lines.push('Reason: ' + start.goal.reason);
    }
    if (kind === 'unknown') { second = TEAM_STATE_TEXT.unknownNext; lines.push('State: ' + String(start.state).slice(0, 60)); }
    if (start?.request_id && kind !== 'planning') lines.push('Request: ' + start.request_id);
    set(m.line, main); set(m.extra, second);
    const offerSend = kind === 'goal_unsent' && input.canRun && !notHere;
    m.send.hidden = !offerSend; m.send.disabled = !!waiting || !input.live;
    m.sendStop.hidden = !(offerSend && waiting === 'send' && stopShown);
    if (drawnLines !== lines.join('\n')) {
      drawnLines = lines.join('\n');
      m.detailLines.replaceChildren(...lines.map(text => m.make('p', 'part-team-detail', text)));
    }
    m.details.hidden = !lines.length;
    m.copyRow.hidden = kind !== 'failed';
    set(m.copyNote, kind !== 'failed' ? '' : copied === 'yes' ? TEAM_START_TEXT.copied : copied === 'no' ? TEAM_START_TEXT.notCopied : '');
  }
  return Object.freeze({build, render, runEnded, connectionChanged,
    get root() { return mount?.root ?? null; },
    dispose() { disposed = true; clearTimeout(stopTimer); clearTimeout(slowTimer); stopTimer = slowTimer = null; mount = null; }});
}
