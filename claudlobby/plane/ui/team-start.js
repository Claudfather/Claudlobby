// The Bots step's team start, in the order a first visit takes: see the bots, then, once Claude is linked (the Claude
// part's own Link Claude, on the Connectors tab), Start team. Start team takes no goal: the team's lead asks the person
// what to work on, in the team's chat (core's TEAM_KICKOFF), and the view goes to Rooms once the start is handed over.
// It also says where a team start stands, from the parts read's team.start (plane/team_start.py team_state).
// Nothing here starts anything. Start team, Send the goal and Finish starting only ask the embedding page (request-run
// with run 'team' and no goal), which shows the computer's own card; the computer decides what the run does by its own
// state, and says so on its card.
// Every string is set with textContent, so nothing read from the computer can become markup.
export const TEAM_START_TEXT = Object.freeze({
  start:'Start team',
  // Under Start team: what it does, so the card it opens holds no surprise.
  explain:'Starts your three bots. Your lead will ask you in Rooms what to work on.',
  // While the page shows the computer's card as a dialog, for every press here alike.
  waiting:'Waiting for your OK on this page…',
  stop:'Stop waiting',
  send:'Send the goal',
  finish:'Finish starting',
  details:'Details', copy:'Copy details', copied:'Copied.', notCopied:'Couldn’t copy. Select the details to copy them.'});
// What each team.start state says (core's names); the Bots row's short status beside it.
export const TEAM_STATE_TEXT = Object.freeze({
  planning:'Getting your team ready…',
  launching:'Starting your team… This can take a few minutes. You can leave this page.',
  slow:'This is taking longer than usual. You can leave this page and check back later.',
  // A team started with a goal (an older page, or setup's first-team step) whose goal has not reached it.
  goal_unsent:'Your team is running, but it hasn’t received your goal yet.',
  // A team started with no goal whose start did not finish: the person and the team cannot message each other yet.
  unfinished:'Your team is running, but you can’t message it yet.',
  failed:'Your team couldn’t start.',
  failedHelp:'This page can’t fix it yet. Copy the details below; you’ll need them to get help.',
  running:'Your team is working on your goal.',
  runningOnly:'Your team is running.',
  started:'Your team was started.',
  unknown:'Your computer reports a state this page doesn’t know yet.',
  unknownNext:'Reload this page. If it stays, update your computer.'});
export const TEAM_STATUS = Object.freeze({planning:'Getting ready', launching:'Starting', goal_unsent:'Goal not sent',
  unfinished:'Not finished', failed:'Needs help', running:'Running', unknown:'Unknown state'});
// How the page's team run ended (its run-ended answer): one line, or none where the next read says it. Send the goal
// and Finish starting have their own lines for the person's own ending.
export const TEAM_OUTCOME_TEXT = Object.freeze({declined:'Your team wasn’t started.',
  timed_out:'That took too long. Press Start team again.'});
export const SEND_OUTCOME_TEXT = Object.freeze({declined:'Your goal wasn’t sent.',
  timed_out:'That took too long. Press Send the goal again.'});
export const FINISH_OUTCOME_TEXT = Object.freeze({declined:'Nothing changed. Press Finish starting when you’re ready.',
  timed_out:'That took too long. Press Finish starting again.'});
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
  // A goal only an older page sends; kept so its refusal still has a line.
  goal_format:'Keep your goal to one paragraph, then press Start team again.',
  sender_name_refused:'That team name can’t be used. Press Start team again and choose another.',
  // The run's own admission, before any intent (the same as for Link Claude).
  revision_differs:'Your computer needs an update before it can start a team. Use Update on this page.',
  installation_changed:'Your computer needs an update before it can start a team. Use Update on this page.',
  // Core refuses the finish once a later update replaced the start's own; nothing on this page can send it then.
  goal_unsendable:'Your computer was updated after your team started, so this page can’t finish it anymore. This page can’t fix that yet.',
  // The page takes a team run only on the workspace opened from the Workspace link.
  other:'Open your workspace from the Workspace link to start your team.'});
export const PROJECT_EXISTS_HELP = 'Rename or move it, then press Start team again.';
// Every reason a team run may end refused with: core's refusal names for the team intent, and the page's own. The
// read shows team_start_failed and no_team, so they have no line here.
export const TEAM_RUN_REASONS = Object.freeze([...Object.keys(TEAM_REASON_TEXT), 'team_start_failed', 'no_team']);
const GOAL_WORDS = Object.freeze({sent:'Goal: sent to your team.', pending:'Goal: waiting to be sent.',
  not_sent:'Goal: not sent.', unknown:'Goal: not confirmed.'});

// Characters core never shows as text from the computer (controls, separators, format characters except U+200D, the
// joiner that keeps emoji sequences whole, private use, unassigned code points and surrogates), for workspace-parts.js.
const UNCARRIED = /(?!‍)[\p{Cc}\p{Zl}\p{Zp}\p{Cf}\p{Co}\p{Cn}\p{Cs}]/gu;
export const withoutUncarried = value => value.replace(UNCARRIED, '');

// A start the computer reports as handed over: the press has done its job.
const DISPATCHED = Object.freeze(['launching','goal_unsent','unfinished','failed','running']);
// With a team on the computer its own view says the rest: these starts still need the person (and running, until its
// goal is sent).
const NEEDS_PERSON = Object.freeze(['launching','goal_unsent','unfinished','failed','unknown']);
// The two states a team that runs is offered its finish in: Send the goal (a goal to send) or Finish starting (none).
const FINISHING = Object.freeze({goal_unsent:'send', unfinished:'finish'});
const KNOWN = Object.freeze(['none','planned','planning',...DISPATCHED]);
// none and planned (a card nobody answered, which a new start replaces) both draw the Bots step.
export const stateKind = start => !start ? 'none' : !KNOWN.includes(start.state) ? 'unknown' : start.state === 'planned' ? 'none' : start.state;
// Running is said only while the computer's live poll sees the team's bots up (team.start.live): a start that
// finished says nothing of a team stopped since.
export const seenRunning = start => start?.state === 'running' && start.live === 'up';
// A running start whose goal settled: sent, or none at all (a start with no goal, whose lead asks for one).
const goalSettled = start => ['sent','none'].includes(start?.goal?.state);
export const SLOW_AFTER = 900; // seconds of launching before "taking longer than usual"

// storage: this browser's storage on the view's own origin (localStorage when left out); storageKey: this computer's
// key in it (where an older view kept the goal's draft, cleared here, and the launch's first sight is kept), or null to
// keep nothing. request(): asks the page to run the team intent (with no goal); true when it was sent. onHanded(): the
// page answered this view's Start team approved, so the computer has the start (the view goes to Rooms).
export function createTeamStart({storage, storageKey = null, request = () => false, onHanded = () => {},
  copyText = async () => {}, now = () => Date.now()/1000, stopAfter = 10000,
  setTimeout = globalThis.setTimeout, clearTimeout = globalThis.clearTimeout, onChange = () => {}} = {}) {
  let store = storage;
  if (store === undefined) try { store = globalThis.localStorage ?? null; } catch { store = null; }
  const get = key => { try { const value = store?.getItem(key); return typeof value === 'string' ? value : null; } catch { return null; } };
  const put = (key, value) => { try { if (!store) return;
    if (value === null) { if (typeof store.removeItem === 'function') store.removeItem(key); else store.setItem(key, ''); } else store.setItem(key, value); } catch {} };
  // A goal an older view kept as a draft has no field any more: it does not stay in this browser.
  if (storageKey && get(storageKey) !== null) put(storageKey, null);
  // waiting: 'start', 'send' or 'finish' while the page has not answered this view's press; stopShown once it has lasted.
  let waiting = null, stopShown = false, stopTimer = null, slowTimer = null, disposed = false;
  // ending: the page's answer to the last team run, shown while the read's state is the one it came with.
  // notHere: the page answered refused (other): it takes no team run here, until a new connection.
  // asked: what this view's last press asked for, so a late answer is still read as its own.
  // since: when the current launch was first seen; sinceCleared: its stored marker was dropped for a read that is not launching.
  let ending = null, notHere = false, copied = null, since = null, sinceCleared = false, last = null, mount = null, drawnLines = '', asked = 'start';
  function wait(kind) {
    clearTimeout(stopTimer); stopTimer = null; stopShown = false; waiting = kind;
    if (kind) stopTimer = setTimeout(() => { stopTimer = null; if (!disposed && waiting) { stopShown = true; onChange(); } }, stopAfter);
  }
  function press(kind) {
    if (waiting || notHere || !last?.canRun) return;
    ending = null;
    if (request() === true) { asked = kind; wait(kind); }
    onChange();
  }
  // The page's answer (the entry checked who sent it and its exact keys). The host reads the parts once after it.
  function runEnded(message) {
    if (disposed) return;
    wait(null);
    if (message.outcome === 'refused' && message.reason === 'other') notHere = true;
    const lapsed = message.outcome === 'timed_out' || message.reason === 'preview_lapsed';
    const own = asked === 'send' ? SEND_OUTCOME_TEXT : asked === 'finish' ? FINISH_OUTCOME_TEXT : null;
    const text = own && (lapsed || message.outcome === 'declined') ? own[lapsed ? 'timed_out' : 'declined']
      : message.outcome === 'refused' ? TEAM_REASON_TEXT[message.reason] : TEAM_OUTCOME_TEXT[message.outcome];
    ending = text ? {text, help:message.reason === 'project_exists' ? PROJECT_EXISTS_HELP : null, kind:stateKind(last?.start)} : null;
    onChange();
    // Start team, approved: the computer has the start, so the person goes where the team will talk.
    if (message.outcome === 'approved' && asked === 'start') onHanded();
  }
  // A new connection: the page is asked again.
  function connectionChanged() { notHere = false; }
  // The time a launch was first seen here, kept in this browser so a page opened again still knows it. A launch with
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
    const start = button(TEAM_START_TEXT.start, 'pill setup-primary part-team-button', () => press('start')), stop = stopButton();
    form.append(row(start, stop), make('p', 'part-team-later', TEAM_START_TEXT.explain));
    const note = make('p', 'part-team-line'); note.setAttribute('role', 'status');
    const noteDetails = make('details', 'part-team-details'), noteHelp = make('p', 'part-team-detail');
    noteDetails.append(make('summary', '', TEAM_START_TEXT.details), noteHelp);
    // The start's state: its line, a second line, at most one button, and its details in a drawer.
    const state = make('div', 'part-team-state'), line = make('p', 'part-team-line'), extra = make('p', 'part-team-line part-team-extra');
    line.setAttribute('role', 'status');
    const send = button(TEAM_START_TEXT.send, 'pill setup-primary part-team-button', () => press(FINISHING[stateKind(last?.start)] ?? 'send'));
    const sendStop = stopButton();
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
    mount = {root, form, start, stop, note, noteDetails, noteHelp,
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
  // whether the Bots step is drawn here (a started computer with no team and no Launch under way); linked, Claude is
  // linked; canRun, this page may be asked to run the team intent; live, the connection reads; chart, the starter team
  // is shown above.
  function render(input) {
    last = input;
    if (!mount) return;
    const m = mount, kind = stateKind(input.start);
    // The computer has the start now: a wait for its start card is done, and a wait to finish it ends once the team
    // no longer waits for that.
    if (DISPATCHED.includes(kind) && waiting && (waiting === 'start' || !FINISHING[kind])) wait(null);
    if (kind !== 'launching') {
      clearTimeout(slowTimer); slowTimer = null;
      // The marker belongs to that launch: once a read says something else it goes, here and in storage.
      if (since || !sinceCleared && input.start) { since = null; sinceCleared = true; if (sinceKey) put(sinceKey, null); }
    } else sinceCleared = false;
    const formShown = kind === 'none' && input.step && input.linked && input.canRun;
    const stateShown = kind !== 'none' && (!input.teams || NEEDS_PERSON.includes(kind)
      || kind === 'running' && !goalSettled(input.start));
    m.root.hidden = !formShown && !stateShown && !input.chart;
    m.form.hidden = !formShown;
    if (formShown) {
      m.start.hidden = notHere; m.start.disabled = !!waiting || !input.live;
      m.stop.hidden = !(waiting === 'start' && stopShown);
    }
    // The waiting line, or the page's answer while the read still says what it said when the answer came.
    const shownEnding = ending && ending.kind === kind ? ending : null;
    set(m.note, waiting === 'start' && formShown || waiting && waiting !== 'start' && FINISHING[kind] ? TEAM_START_TEXT.waiting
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
    const offer = FINISHING[kind] && input.canRun && !notHere ? FINISHING[kind] : null;
    m.send.hidden = !offer; m.send.disabled = !!waiting || !input.live;
    const label = offer === 'finish' ? TEAM_START_TEXT.finish : TEAM_START_TEXT.send;
    if (m.send.textContent !== label) m.send.textContent = label;
    m.sendStop.hidden = !(offer && waiting === offer && stopShown);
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
