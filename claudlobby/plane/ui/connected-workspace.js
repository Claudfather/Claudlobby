// Account metadata selects navigation; only host-issued core handles admit reads.
import { createConnectedReadClient, isConnectedReadRoute } from "./connected-read-client.js";
import { createWorkspaceEnrollment, jwt } from "./workspace-enrollment.js";
import { createGuidedSetup } from "./guided-setup.js";
import { createWorkspaceParts, partNames, FLEET_NAME, PROJECT_INTENTS, PROJECT_NAME, PROJECT_RUN_REASONS, TEAM_RUN_REASONS } from "./workspace-parts.js";
import { createWorkspaceReadTransport, MAX_SAVED_COMPUTERS, MAX_WORKSPACE_CONTEXT_BYTES } from "./two-source-read.js";

export { MAX_WORKSPACE_CONTEXT_BYTES };
// The connected publisher checks this export before enabling selected native tickets.
export const NATIVE_TARGET_VERSION = 1;

const uuid = value => typeof value === 'string' && value.length === 36 && /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(value);
const keys = (value, fields) => value && typeof value === 'object' && !Array.isArray(value)
  && Object.keys(value).sort().join() === [...fields].sort().join();
function origin(value) {
  try {
    if (typeof value !== 'string' || value.length > 2048) return false;
    const url = new URL(value);
    return url.protocol === 'https:' && url.origin === value && !url.hostname.includes('*');
  }
  catch { return false; }
}
function references(value) {
  return Array.isArray(value) && value.length <= MAX_SAVED_COMPUTERS && value.every(ref => (keys(ref, ['reference_id', 'endpoint_origin', 'revision'])
      || keys(ref, ['reference_id', 'endpoint_origin', 'revision', 'transport']) && ref.transport === 'mac_openssh')
    && uuid(ref.reference_id) && origin(ref.endpoint_origin) && Number.isSafeInteger(ref.revision) && ref.revision > 0)
    && new Set(value.map(ref => ref.reference_id)).size === value.length
    && new Set(value.map(ref => ref.endpoint_origin)).size === value.length;
}
// Legacy references keep their historical key; an explicit transport is part of identity.
const referenceKey = refs => JSON.stringify(refs.map(ref => [ref.reference_id, ref.endpoint_origin, ref.revision,
  ...(ref.transport === undefined ? [] : [ref.transport])]).sort());
const computerLabel = reference => {
  const name = new URL(reference.endpoint_origin).hostname;
  const label = name.length <= 80 ? name : name.slice(0, 77) + '…';
  return reference.transport === 'mac_openssh' ? label + ' (SSH)' : label;
};
// The setup page's answer to a request-run (plan N8): exactly these keys, and only these outcomes and reasons. An
// update request is only ever answered stopped or refused/other. A team run is refused with core's names for the
// team intent (team-start.js), a project run with core's names for the project intent (PROJECT_RUN_REASONS,
// team-projects.js). Anything else is not a message to this view.
const RUN_OUTCOMES = ['approved','declined','timed_out','refused','stopped'];
// An answer run's refusals (core's names for the answer intent, and the page's own).
const ANSWER_RUN_REASONS = ['not_here','not_started','no_team','request_gone','not_waiting','no_alias','request_unreadable','branch_moved',
  'busy','use_full_guide','setup_denied','preview_lapsed','revision_differs','installation_changed','other'];
const RUN_REASONS = ['revision_differs','installation_changed','not_started','already_linked','signin_live','signin_unconfirmed',
  'busy','credential_present','environment_format','install_failed','use_full_guide','other'];
const RUNS = ['link','update','team','answer','project'];
// A project run's press (team-projects.js): exactly {intent, fleet, name}, in core's own forms.
const projectAsk = value => keys(value, ['intent','fleet','name']) && PROJECT_INTENTS.includes(value.intent)
  && typeof value.fleet === 'string' && FLEET_NAME.test(value.fleet) && typeof value.name === 'string' && PROJECT_NAME.test(value.name);
function runEndedMessage(data) {
  if (!keys(data, ['type','version','run','outcome','reason']) || data.type !== 'claudfather.workspace.run-ended' || data.version !== 1
    || !RUNS.includes(data.run) || !RUN_OUTCOMES.includes(data.outcome)
    || (data.outcome === 'refused' ? !(data.run === 'team' ? TEAM_RUN_REASONS : data.run === 'answer' ? ANSWER_RUN_REASONS
      : data.run === 'project' ? PROJECT_RUN_REASONS : RUN_REASONS).includes(data.reason) : data.reason !== null)
    || data.run === 'update' && !(data.outcome === 'stopped' || data.outcome === 'refused' && data.reason === 'other')) return null;
  return Object.freeze({run:data.run, outcome:data.outcome, reason:data.reason});
}
// The browser carrier's frame mode, from the document address (the website's publisher serves this view at exactly four
// addresses): 'saved' for the saved return (saved_workspace=1, read as it always was), 'workspace' for the website's
// workspace page, only at the exact query ?owner_transport=browser-v1&workspace_page=1 (another key, a repeated key or
// another value leaves it off), else 'setup'.
export function frameMode(search) {
  const query = new URLSearchParams(search);
  if (query.getAll('saved_workspace').join(',') === '1') return 'saved';
  return JSON.stringify([...query].sort()) === '[["owner_transport","browser-v1"],["workspace_page","1"]]' ? 'workspace' : 'setup';
}
const CONNECTED_PATH = '/api/owner/connected/';
function entryRoute(path, options, endpoint) {
  const url = new URL(path);
  if (url.origin !== endpoint || url.username || url.password || url.hash || !url.pathname.startsWith(CONNECTED_PATH))
    throw new Error('Workspace entry route refused.');
  const route = url.pathname.slice(CONNECTED_PATH.length);
  const allowed = options.method === 'POST' && !url.search && ['challenge','issue','logout'].includes(route)
    || options.method === 'GET' && (route === 'status' && !url.search || route.startsWith('read/') && isConnectedReadRoute(route.slice(5)));
  if (!allowed) throw new Error('Workspace entry route refused.');
  return url.pathname + url.search;
}
const failure = (state = 'unavailable', remediation = 'Open this workspace again to check its connection.') => ({state, provenance:null, remediation});
// The website answered 401 (Sign in required): the view clears as for any account change, but says why.
const SIGNED_OUT = 'You’re signed out. Sign in on this page to continue.';
// A view seen again reconnects a lapsed connection by itself: two tries per lapse, the second this long after a first
// that could not reach the computer (Tailscale still waking), then a Reconnect button.
const RECONNECT_RETRY = 10000;
// A reconnect that admits a session with at least this long left starts a new two-try budget (the read client's
// shortest automatically refreshed lifetime).
const SETTLED_SESSION = 40000;
// A session that went unavailable by itself (a read lost its answer and the status check it asked for got none: the
// computer restarting its owner and view services, as a team start does), or the workspace page's Connect on open that
// could not reach the computer, is tried again after each of these waits, while the view is visible, saying it is
// reconnecting or connecting. 45 s in all, since a team start's restart has been seen to last about 30 s: two quick
// tries for a short blip, then one every 12 s, so a restart is seen within about 12 s of its end. Still unanswered
// after the last, it offers Check connection (Connect for the page's first Connect).
export const RIDE_CHECKS = Object.freeze([3000, 6000, 12000, 12000, 12000]);
const sshOnlyNote = 'This view cannot open Mac computers over SSH. Choose Sign in again on the saved computer in your workspace.';

export function createConnectedWorkspace({ documentContext, documentOrigin = globalThis.location?.origin,
  fetch = globalThis.fetch.bind(globalThis), mode = 'setup', createClient = createConnectedReadClient,
  createTransport = createWorkspaceReadTransport, createEnrollment = createWorkspaceEnrollment, setTimeout = globalThis.setTimeout,
  clearTimeout = globalThis.clearTimeout, onRetire = () => {}, now = () => Date.now() / 1000,
  monotonicNow = () => globalThis.performance.now(), MutationObserver = globalThis.MutationObserver } = {}) {
  const browserTransport = fetch.browserOwnerTransport === true; // Presentation only; core remains the grant authority.
  // mode (frameMode) applies only to the browser carrier. The saved return and the website's workspace page have a
  // neutral panel and parts reads instead of the guided first-team setup; the workspace page, like the setup frame,
  // connects on open and may ask for runs.
  const returning = browserTransport && mode === 'saved';
  const neutral = returning || browserTransport && mode === 'workspace';
  const reopen = neutral ? 'Reopen your workspace' : 'Reopen setup from your workspace';
  // part_names is optional: the embedding page's names for the parts view. A malformed value is dropped whole
  // (partNames), never the document.
  const documentFields = ['version', 'user_id', 'workspace_id', 'context_generation', 'shell_origin', 'operational_origin', 'references', 'expires_at'];
  if (Object.hasOwn(documentContext ?? {}, 'part_names')) documentFields.push('part_names');
  const nativeTarget = documentContext?.native_target;
  const targetRequested = Object.hasOwn(documentContext ?? {}, 'native_target');
  if (targetRequested) documentFields.push('native_target');
  const entry = documentContext?.workspace_entry;
  const entryRequested = Object.hasOwn(documentContext ?? {}, 'workspace_entry');
  if (entryRequested) documentFields.push('workspace_entry');
  const validDocument = keys(documentContext, documentFields)
    && documentContext.version === 1 && [documentContext.user_id, documentContext.workspace_id, documentContext.context_generation].every(uuid)
    && origin(documentContext.shell_origin) && origin(documentContext.operational_origin)
    && documentContext.operational_origin === documentOrigin && documentContext.shell_origin !== documentOrigin
    && references(documentContext.references) && Number.isSafeInteger(documentContext.expires_at) && documentContext.expires_at > 0
    // Each targeted document selects exactly one carrier.
    && (!targetRequested || !entryRequested && !browserTransport && keys(nativeTarget, ['reference_id', 'revision'])
      && documentContext.references.some(ref => ref.transport === undefined
        && ref.reference_id === nativeTarget.reference_id && ref.revision === nativeTarget.revision))
    && (!entryRequested || !browserTransport && keys(entry, ['reference_id', 'connector_origin']) && origin(entry.connector_origin)
        && ![documentOrigin, documentContext.shell_origin].includes(entry.connector_origin)
        && documentContext.references.some(ref => ref.reference_id === entry.reference_id && ref.transport === undefined));
  // Copy before asynchronous work; callers cannot retarget a live document.
  const doc = validDocument ? JSON.parse(JSON.stringify(documentContext)) : null;
  const entryMode = !!doc?.workspace_entry;
  const partLabels = doc ? partNames(doc.part_names) : null;
  let current = null, transport = null, clients = [], unsubscribes = [], mount = null;
  let phase = doc ? 'checking' : 'denied', accountUnavailable = false, disposed = false, signedOut = false;
  let sequence = 0, loading = null, refreshTimer = null, paused = true;
  let clearEntryTicket = () => {};
  let framedWorking = false; // the browser carrier's frame shows its working form (render)
  // The view asks the setup page or the workspace page (the frame's parent, at the exact shell origin) to run something;
  // only a press in the parts view calls this, never a read, a timer or a render. 'link': the permission card for
  // linking Claude. 'update': only to bring the page's own update offer into view; the page starts nothing from it.
  // 'team', on the workspace page only: the computer run with the team intent, whose card the page shows. The Bots step
  // sends none: the computer starts the first team with no goal (its lead asks for one in Rooms), or finishes a team
  // that runs, by its own state. A goal (a string) is still carried for a caller that has one.
  // Exactly these keys: {type, version, run} and, for a team start, goal.
  // 'answer', on the workspace page only: the person's press on a waiting request (workspace-parts.js). Its argument is
  // exactly {permission_id, decision}; the page shows the card for approve, and the computer records. The message is
  // {type, version, run, permission_id, decision} and nothing else.
  // 'project', on the workspace page only: the person's press to add, start or remove one of the team's projects
  // (team-projects.js). Its argument is exactly {intent, fleet, name}; the page shows the computer's card, and the
  // computer decides. The message is {type, version, run, fleet, intent, name} and nothing else.
  function requestRun(run, goal = null) {
    const view = mount?.document.defaultView;
    const answer = run === 'answer' && keys(goal, ['permission_id','decision']) && /^perm_[0-9a-f]{32}$/.test(goal.permission_id)
      && ['approve','decline'].includes(goal.decision);
    if (!browserTransport || returning || !doc || disposed || !view || view.parent === view || !RUNS.includes(run)
      || run === 'team' && (mode !== 'workspace' || goal !== null && typeof goal !== 'string')
      || run === 'answer' && (mode !== 'workspace' || !answer) || run === 'project' && (mode !== 'workspace' || !projectAsk(goal))
      || !['team','answer','project'].includes(run) && goal !== null) return false;
    const message = {type:'claudfather.workspace.request-run',version:1,run,
      ...(run === 'answer' ? {permission_id:goal.permission_id, decision:goal.decision}
        : run === 'project' ? {fleet:goal.fleet, intent:goal.intent, name:goal.name} : typeof goal === 'string' ? {goal} : {})};
    try { view.parent.postMessage(message, doc.shell_origin); return true; }
    catch { return false; }
  }
  const requests = new Set(), streams = new Set(), listeners = new Set(), pending = new Map();
  // Presentation only: the browser carrier serves the one saved reference its parent bound, so only
  // that computer is shown. Before the offer, or for a carrier that never bound, every computer is shown.
  function boundReference() {
    if (!browserTransport || !doc) return null;
    let id; try { id = fetch.browserOwnerReference; } catch { return null; }
    return doc.references.some(ref => ref.reference_id === id) ? id : null;
  }
  const shown = reference => { const id = boundReference(); return id === null || id === reference.reference_id; };
  // Opened from the website's setup or its workspace page (the browser carrier, not a saved return), the person's Open
  // workspace, or loading that page, is their request to connect: the bound computer gets one Connect, sent as its
  // panel's Connect would be, once the account check admitted it and the carrier bound it. Core still decides the grant:
  // a refused Connect leaves the panel's Connect with its reason, and one that could not complete is tried again only by
  // the quiet reconnect below (seen again, two tries per lapse), never by this open; except on the workspace page, where
  // one that could not reach the computer rides (rideChanged): the person may have just come back from a team start
  // that restarts the computer's services. A saved return (saved_workspace=1) keeps
  // its explicit Connect. The Connect belongs to the open: if the first account check does not
  // admit the saved computers, it is dropped, so a later recheck (every 30 s, or when the tab is shown again) never
  // sends it; the person then chooses Connect.
  let connectOnOpen = browserTransport && !returning, firstAccountCheck = true;
  function connectOpened() {
    const id = boundReference(), index = clients.findIndex(({reference}) => reference.reference_id === id);
    if (!connectOnOpen || disposed || phase !== 'ready' || !current || id === null || index === -1) return;
    connectOnOpen = false;
    const row = clients[index], at = sequence;
    const send = () => {
      if (disposed || at !== sequence || phase !== 'ready' || clients[index] !== row || pending.has(index)
        || ['ready','setup_only'].includes(row.client.snapshot().state)) return;
      // The setup frame keeps its explicit Connect with the reason: a computer being set up may simply not be ready.
      const open = () => { row.opening = mode === 'workspace'; return act(index,'connect').finally(() => { row.opening = false; }); };
      if (row.setup?.followConnect) row.setup.followConnect(open);
      else void open();
    };
    // A read-only check of this computer, sent before the carrier bound it, ends first: the two never overlap.
    if (row.starting) void Promise.resolve(row.starting).catch(() => {}).then(send);
    else send();
  }
  // An offer admitted after the account check repaints the computers and asks the boards to read again.
  let bridgeSettled = false;
  const settledMarker = browserTransport ? fetch.browserOwnerSettled : null;
  if (doc && typeof settledMarker?.then === 'function') Promise.resolve(settledMarker).then(() => {
    if (disposed) return;
    bridgeSettled = true;
    if (boundReference() !== null) transport?.presentationChanged?.();
    connectOpened();
    changed();
  }, () => {});
  // The browser carrier's frame is the body of the website's setup step: a setup-only view of the bound
  // computer (workspace.css hides the rest) until that computer is ready with a team, when it becomes the
  // connected view of that one computer (the working form, render below). Its line says, in plain sentences,
  // why no panel shows yet; [text, working]: a line that waits on a check turns a ring beside it.
  function setupOnlyNote() {
    return phase === 'checking' ? ['Checking your workspace…',true]
      : phase === 'unavailable' ? ['Your account could not be checked yet. This page tries again shortly.']
      : phase === 'empty' ? ['No computer is saved in your workspace yet.']
      : phase === 'denied' ? [signedOut ? SIGNED_OUT : 'Your account or saved computers changed. ' + reopen + '.']
      : bridgeSettled ? ['This page could not reach your computer. ' + reopen + '.']
      : ['Opening the connection to your computer…',true];
  }
  // The Connect step's hint in the setup-only view: what happened and what to choose, without builder detail.
  function connectHint(status, connection, continuity, expired) {
    if (connection === 'not_connected' || ['ready','setup_only','checking','renewing','logout'].includes(status.state)) return '';
    // Ended for this page: no Connect or check here can undo it, so the hint says what to do instead of either.
    if (continuity?.ended) return continuity.changed ? 'Your account or saved computers changed. ' + reopen + '.'
      : status.remediation || '';
    if (expired) return 'Your connection to this computer ended. Choose Connect to continue.'; // this panel's button says Connect
    if (continuity?.connectRequired) return neutral
      ? 'Couldn’t confirm a connection to this computer. Make sure it’s online, then choose Connect again.'
      : 'Could not connect to this computer. Make sure it is on and online, then choose Connect again.';
    if (connection === 'denied') return 'This computer did not accept the connection. Make sure this workspace is approved on it, then choose Connect again.';
    if (['disconnected','signed_out'].includes(connection)) return 'Disconnected from this computer. Choose Connect to continue.';
    return 'The connection to this computer could not be confirmed. Choose Check connection to look again.';
  }
  // riding: a session that lost its answers by itself is checked again quietly (the ride below), so the view keeps what
  // it last read. restarting: and the answer it last read said a change that restarts the team was under way (its
  // parts). An inference from that answer, not word from the update itself.
  const snapshot = () => Object.freeze({phase, accountUnavailable,
    computers: clients.map(({reference, client, label, ride, parts}) => {
      const riding = !!ride && !ride.connect;
      return {reference_id:reference.reference_id,
        endpoint_origin:reference.endpoint_origin, ...(reference.transport === undefined ? {} : {transport:reference.transport}),
        label:label || computerLabel(reference), ...client.snapshot(), riding, restarting:riding && parts?.restarting?.() === true};
    })});
  const invoke = (fn, ...args) => { try { fn?.(...args); } catch { /* consumer callbacks cannot change admission */ } };
  function changed() {
    render();
    invoke(mount?.onTaskReturnChange);
    for (const listener of listeners) invoke(listener, snapshot());
  }
  function retire(next) {
    phase = next; current = null; sequence++;
    clearEntryTicket();
    invoke(onRetire);
    clearTimeout(refreshTimer); refreshTimer = null;
    for (const request of requests) request.abort();
    for (const stop of unsubscribes) stop(); unsubscribes = [];
    for (const row of clients) {
      const {client,enrollment,setup,parts} = row;
      clearTimeout(row.lapse?.timer); endRide(row); parts?.dispose(); setup?.dispose(); enrollment?.dispose(); client.dispose();
    }
    transport?.dispose(); transport = null;
    for (const stream of streams) stream.detach();
    paused = true; invoke(mount?.onPause);
    if (mount) {
      // A changed account cannot leave private records in a paused old document. First the phone layout
      // (phone-layout.js RELEASE_EVENT) puts every control it moved out of the main area back, so the wipe takes them.
      const view = mount.document.defaultView;
      if (view?.Event) mount.document.dispatchEvent?.(new view.Event('plane-workspace-cleared'));
      mount.element.replaceChildren(); mount.controls = null; mount.entryControls = null;
      // render below hides the emptied host and leaves the main area as it was; a setup-only view keeps its status line
      mount.setupHost?.replaceChildren(...(mount.setupStatus ? [mount.setupStatus] : []));
      mount.document.querySelector('main')?.replaceChildren(mount.element);
      for (const id of ['fleet-totals', 'presence-strip', 'task-detail-content', 'focus-pane', 'focus-title'])
        mount.document.getElementById(id)?.replaceChildren();
      const title = mount.document.getElementById('focus-title');
      if (title) for (const key of Object.keys(title.dataset)) delete title.dataset[key];
      for (const button of mount.document.querySelectorAll('#view-nav button, #debug-toggle, [data-bot-inspect]')) {
        button.disabled = true; button.title = 'Close this view and open your workspace again.';
      }
      mount.document.getElementById('task-detail')?.close();
      const overlay = mount.document.getElementById('focus-overlay'); if (overlay) overlay.hidden = true;
    }
    changed();
  }
  async function jsonRequest(url, options) {
    const abort = new AbortController(); requests.add(abort);
    const external = options?.signal, cancel = () => abort.abort();
    external?.addEventListener('abort', cancel, {once:true});
    if (external?.aborted) abort.abort();
    let timeout;
    let reader;
    const operation = async () => {
      const response = await fetch(url, {...options, signal:abort.signal, cache:'no-store', redirect:'error', credentials:'include'});
      if (abort.signal.aborted) throw new Error();
      if (!response.ok) return {status:response.status, data:null};
      if (response.headers.get('content-type')?.split(';')[0].trim() !== 'application/json') throw new Error();
      reader = response.body?.getReader(); if (!reader) throw new Error();
      let length = 0; const chunks = [];
      for (;;) {
        const part = await reader.read(); if (part.done) break;
        length += part.value.byteLength; if (length > MAX_WORKSPACE_CONTEXT_BYTES) throw new Error(); chunks.push(part.value);
      }
      if (abort.signal.aborted) throw new Error();
      const bytes = new Uint8Array(length); let offset = 0;
      for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
      return {status:response.status, data:JSON.parse(new TextDecoder('utf-8', {fatal:true}).decode(bytes))};
    };
    try {
      return await Promise.race([operation(), new Promise((_, reject) => {
        const refused = () => reject(new Error('Account request stopped.'));
        abort.signal.addEventListener('abort', refused, {once:true});
        if (abort.signal.aborted) refused();
        timeout = setTimeout(() => { cancel(); reject(new Error('Account request timed out.')); }, 8000);
      })]);
    } finally {
      clearTimeout(timeout); abort.abort(); external?.removeEventListener('abort', cancel); requests.delete(abort);
      if (reader) void reader.cancel().catch(() => {}).finally(() => { try { reader.releaseLock(); } catch {} });
    }
  }
  // Only this client can obtain a live ticket and only its signed connector receives it.
  function entryFetch(reference) {
    const connector = doc.workspace_entry.connector_origin;
    const payload = {workspace_id:doc.workspace_id, reference_id:reference.reference_id,
      expected_context_generation:doc.context_generation, expected_revision:reference.revision};
    let cached = null, started = 0, minting = null;
    clearEntryTicket = () => { cached = null; };
    const ticket = (stream) => {
      const age = monotonicNow() - started;
      if (cached && age >= 0 && age < (stream ? 2000 : 25000)) return Promise.resolve(cached);
      if (minting) return minting;
      started = monotonicNow();
      cached = null;
      minting = accountAssertion('/api/plane/workspace-entry-ticket', payload, {}).then(data => {
        if (!keys(data, ['version','ticket','expires_at','connector_origin']) || data.version !== 1
          || data.connector_origin !== connector || !Number.isSafeInteger(data.expires_at) || data.expires_at <= 0
          || !jwt(data.ticket)) throw new Error('Workspace entry ticket unavailable.');
        cached = data;
        return data;
      }).finally(() => { minting = null; });
      return minting;
    };
    return async (path, options) => {
      const route = entryRoute(path, options, reference.endpoint_origin), at = sequence;
      const signal = options.signal;
      if (disposed || phase !== 'ready' || !current || signal?.aborted) throw new Error('Workspace entry closed.');
      let cancel;
      const aborted = new Promise((_, reject) => { cancel = () => reject(new Error('Workspace entry closed.')); });
      signal?.addEventListener('abort', cancel, {once:true});
      let credential;
      try { credential = await Promise.race([ticket(route.split('?')[0] === CONNECTED_PATH + 'read/stream'), aborted]); }
      finally { signal?.removeEventListener('abort', cancel); }
      if (disposed || sequence !== at || !current || signal?.aborted) throw new Error('Workspace entry closed.');
      const headers = {...options.headers, 'X-Claudlobby-Workspace-Access':credential.ticket};
      const response = await fetch(connector + route, {...options, headers, credentials:'omit', redirect:'error', cache:'no-store'});
      if ([401,403].includes(response.status) && cached === credential) cached = null;
      return response;
    };
  }
  function matches(data) {
    const names = data?.computer_names;
    return keys(data, ['version','user','workspace','context_generation','references',...(names === undefined ? [] : ['computer_names'])]) && data.version === 2
      && keys(data.user, ['id']) && data.user.id === doc.user_id
      && keys(data.workspace, ['id','name']) && data.workspace.id === doc.workspace_id
      && typeof data.workspace.name === 'string' && data.workspace.name.length > 0 && data.workspace.name.length <= 80
      && data.context_generation === doc.context_generation && references(data.references)
      && referenceKey(data.references) === referenceKey(doc.references)
      && (names === undefined || Array.isArray(names) && names.length === data.references.length
        && new Set(names.map(row => row?.reference_id)).size === names.length
        && names.every(row => keys(row, ['reference_id','name'])
          && data.references.some(ref => ref.reference_id === row.reference_id)
          && typeof row.name === 'string' && row.name.trim() && row.name.length <= 80
          && row.name.isWellFormed() && !row.name.includes('\0')));
  }
  async function accountAssertion(path, input, {signal}) {
    if (!current || disposed || phase !== 'ready') throw new Error('Reopen this workspace.');
    const before = sequence;
    const result = await jsonRequest(doc.shell_origin + path, {method:'POST', signal,
      headers:{'Content-Type':'application/json'}, body:JSON.stringify(input)});
    if (disposed || before !== sequence || !current) throw new Error('The workspace changed.');
    if ([401,403,409].includes(result.status)) { signedOut = result.status === 401; retire('denied'); }
    if (result.status !== 200) throw new Error('Sign-in could not be confirmed. Check the account and try again explicitly.');
    return result.data; // The host carrier owns the finite assertion DTO; never expose it through UI.
  }
  function admit(data) {
    // Names are presentation only; the carrier receives the identity-only DTO.
    const {computer_names:names, ...identity} = data;
    const context = Object.freeze({...identity, user:Object.freeze({...data.user}), workspace:Object.freeze({...data.workspace}),
      references:Object.freeze(data.references.map(ref => Object.freeze({...ref})))});
    // Keep the full context above. Only then select the references this carrier can open.
    const selected = doc.workspace_entry ?? doc.native_target;
    const clientReferences = browserTransport ? doc.references : doc.references.filter(ref =>
      ref.transport === undefined && (!selected || ref.reference_id === selected.reference_id));
    if (clients.length || !clientReferences.length) { current = context; return false; }
    const nextClients = [], nextSubscriptions = [];
    let nextTransport = null;
    try {
      for (const reference of clientReferences) {
        const row = {reference,label:names?.find(row => row.reference_id === reference.reference_id)?.name,
        key:'c-' + BigInt('0x' + reference.reference_id.replaceAll('-','')).toString(36), client:createClient({reference,
        documentContext:{issuer:doc.shell_origin, operational_origin:doc.operational_origin, subject:doc.user_id,
          workspace_id:doc.workspace_id, context_generation:doc.context_generation},
        currentContext:() => current, obtainSessionAssertion:(input,options) => accountAssertion('/api/plane/session-assertion',input,options),
        onContinuityChange:() => { changed(); lapseChanged(row); }, monotonicNow, wallNow:() => now() * 1000, documentOrigin,
        confirmAccount:() => checkAccount(), // before a hidden renewal: the 30-second check pauses while hidden
        fetch:entryMode ? entryFetch(reference) : fetch,
        requireReadOnly:entryMode, setTimeout, clearTimeout})};
        nextClients.push(row);
        row.client.activity?.({visible:mount?.document.visibilityState === 'visible'});
        if (entryMode) continue;
        if (!neutral) row.setup = createGuidedSetup({client:row.client,setTimeout,clearTimeout,
          visible:() => !mount || mount.document.visibilityState !== 'hidden',
          storageKey:`claudlobby:first-team:${doc.user_id}:${doc.workspace_id}:${doc.context_generation}:${reference.reference_id}:${reference.revision}`,
          // A followed Launch ends at its clean done receipt: a parts read held back meanwhile is sent then, once.
          onChange:() => { if (browserTransport && row.parts && !row.setup?.following()) void row.parts.release(); }});
        // On a bridged page the panel stays, and nothing is read for the parts, while it follows a launch this page sent.
        row.parts = createWorkspaceParts({client:row.client, key:row.key, names:partLabels, onChange:changed,
          onStartFinished:() => invoke(mount?.onTeamStarted,row.key),
          // Start team was approved: the page shows Rooms, where the team's lead will ask what to work on.
          onStartHanded:() => invoke(mount?.onTeamHanded,row.key),
          mode:browserTransport ? mode : null, request:requestRun, now, setTimeout, clearTimeout,
          // The team start's own storage (a launch's first sight; an older view's goal draft is cleared), on this
          // origin, for this account, workspace and computer: only the workspace page has one.
          teamKey:browserTransport && mode === 'workspace' ? `claudlobby:team-goal:${doc.user_id}:${doc.workspace_id}:${reference.reference_id}` : null,
          visible:() => !mount || mount.document.visibilityState !== 'hidden',
          hold:() => browserTransport && row.setup?.following(), riding:() => !!row.ride, name:() => row.label || computerLabel(reference)});
        row.actions = row.client.createActions({key:row.key,
          onPause:(...args) => invoke(mount?.onActionPause,...args),
          onSourceChange:() => { row.actionRecoveryPending = {}; invoke(mount?.onActionSourceChange,row.key); }});
        row.enrollment = createEnrollment({reference, issuer:doc.shell_origin, operationalOrigin:doc.operational_origin,
          currentContext:() => current, obtainAssertion:(input,options) => accountAssertion('/api/plane/host-assertion',input,options),
          fetch,now,setTimeout,clearTimeout,onChange:changed});
      }
      nextTransport = createTransport({sources:nextClients.map(({client,key,reference,label}) => ({key,
        label:computerLabel(reference), savedLabel:label, reader:client.readHandle, shown:() => shown(reference),
        connectionState:() => client.connectionState?.() || client.snapshot().state,
        readFailure:url => client.readFailure?.(url),
        connectionRemediation:entryMode ? () => entryStatus(client.snapshot(), client.continuity?.(), pending.get(0)).note : undefined}))});
      for (const row of nextClients) {
        const {client,actions,key,setup,parts,reference} = row;
        let previous = client.snapshot();
        nextSubscriptions.push(client.subscribe(state => {
          lapseChanged(row); rideChanged(row, previous.state, state.state);
          if (!state.readOnly) setup?.connectionChanged(state);
          if (shown(reference)) parts?.connectionChanged(state); // a computer the carrier cannot reach is never read
          if (state.epoch !== previous.epoch || state.state !== previous.state) {
            previous = state; actions?.invalidate(); invoke(mount?.onActionSourceChange,key);
          }
          changed();
        }));
      }
      current = context; clients = nextClients; transport = nextTransport; unsubscribes = nextSubscriptions;
      // Source coverage owns board refreshes; account checks only resume a pause.
      for (const stream of streams) stream.attach();
      return true;
    } catch (error) {
      for (const stream of streams) stream.detach();
      for (const stop of nextSubscriptions) invoke(stop);
      invoke(() => nextTransport?.dispose());
      for (const {client,enrollment,setup,parts} of nextClients) {
        invoke(() => parts?.dispose()); invoke(() => setup?.dispose());
        invoke(() => enrollment?.dispose()); invoke(() => client.dispose());
      }
      current = null; clients = []; transport = null; unsubscribes = [];
      throw error;
    }
  }
  async function checkAccount() {
    if (disposed || !doc || phase === 'denied') return false;
    if (loading) return loading;
    const ticket = sequence;
    let admitted = false;
    loading = (async () => {
      try {
        const result = await jsonRequest(doc.shell_origin + '/api/plane/context?workspace_id=' + encodeURIComponent(doc.workspace_id) + '&include=computer_names', {method:'GET'});
        if (disposed || ticket !== sequence) return false;
        if ([401,403,409].includes(result.status) || result.status === 200 && !matches(result.data)) {
          signedOut = result.status === 401; retire('denied'); return false;
        }
        if (result.status !== 200) throw new Error();
        const created = admit(result.data); accountUnavailable = false;
        phase = clients.length ? 'ready' : doc.references.length ? 'unsupported' : 'empty';
        admitted = created;
        if (created) {
          for (const [index,row] of clients.entries()) {
            if (entryMode) void act(index, 'connect');
            // The bound computer of a view opened from the website's setup connects instead (connectOpened).
            else if (!(connectOnOpen && row.reference.reference_id === boundReference())) row.starting = row.client.start();
          }
          connectOpened();
        }
        changed();
        if (paused && mount) { paused = false; invoke(mount.onResume); }
        return true;
      } catch {
        if (disposed || ticket !== sequence) return false;
        accountUnavailable = true;
        if (!current) phase = 'unavailable'; // An outage never creates an empty or authenticated context.
        changed(); return false;
      } finally {
        loading = null;
        if (firstAccountCheck) { firstAccountCheck = false; if (!admitted) connectOnOpen = false; }
        if (!disposed) changed();
        clearTimeout(refreshTimer); refreshTimer = null;
        if (!disposed && doc && phase !== 'denied' && (!mount || mount.document.visibilityState !== 'hidden')) {
          refreshTimer = setTimeout(() => {
            refreshTimer = null;
            if (!mount || mount.document.visibilityState !== 'hidden') void checkAccount();
          }, 30000);
        }
      }
    })();
    changed();
    return loading;
  }
  async function jget(url, onUpdate) {
    if (disposed || phase === 'denied') return failure('denied');
    if (phase === 'empty') return failure('empty', 'Save a computer address in your website workspace, then open it again.');
    if (phase === 'unsupported') return failure('unavailable', sshOnlyNote);
    if (phase !== 'ready' || !transport) return failure('unavailable', 'Check your account before connecting a computer.');
    const ticket = sequence, active = transport, recovery = new Map(clients.map(row => [row.key,row.actionRecoveryPending]));
    const value = await active.jget(url, typeof onUpdate === 'function' ? value => {
      if (!disposed && phase === 'ready' && ticket === sequence && active === transport) onUpdate(value);
    } : undefined);
    if (disposed || phase !== 'ready' || ticket !== sequence || active !== transport) return failure('denied');
    let renamed = false;
    for (const source of value?.data?.sources || []) {
      const row = clients.find(row => row.key === source.key);
      if (row && source.state === 'ok' && typeof source.label === 'string'
          && source.label.trim() && source.label.length <= 80 && row.label !== source.label) {
        row.label = source.label; renamed = true;
      }
    }
    if (renamed) changed();
    // Quiet recorder recovery is observed by the existing board refresh, not
    // a source:ok event. Refresh only once after an admitted healthy overview.
    if (url === '/api/overview') for (const source of value?.data?.sources || []) {
      const row = clients.find(row => row.key === source.key);
      if (row?.actionRecoveryPending && row.actionRecoveryPending === recovery.get(row.key) && source.state === 'ok') {
        row.actionRecoveryPending = false; invoke(mount?.onActionSourceChange,row.key);
      }
    }
    return value;
  }
  function actionSource(room) {
    if (entryMode || disposed || phase !== 'ready' || !current || typeof room !== 'string') return null;
    const route = transport?.routeRoom(room);
    const row = route && clients.find(row => row.key === route.key);
    return row && !row.client.snapshot().readOnly ? {row,fleet:route.fleet} : null;
  }
  function taskReturnScope(room) {
    if (disposed || phase !== 'ready' || accountUnavailable || !current) return null;
    const route = transport?.routeRoom(room, true);
    const row = route && clients.find(row => row.key === route.key);
    if (!row || !shown(row.reference) || !route.hostUid || !route.fleetUid) return null;
    const {reference} = row;
    return Object.freeze({key:route.key, hostUid:route.hostUid, fleetUid:route.fleetUid,
      identity:JSON.stringify([doc.shell_origin, current.user.id, current.workspace.id, current.context_generation,
        reference.reference_id, reference.revision, reference.endpoint_origin, reference.transport || null, route.hostUid, route.fleetUid]),
      epoch:JSON.stringify([sequence, route.epoch, route.routingRevision])});
  }
  async function checkTaskReturnScope(room) {
    return await checkAccount() ? taskReturnScope(room) : null;
  }
  async function actionContext(room,kind,task) {
    const source = actionSource(room); if (!source) return null;
    const ticket = sequence;
    try {
      const value = await source.row.actions[kind](source.fleet,task);
      return disposed || phase !== 'ready' || ticket !== sequence ? null : value;
    } catch (error) {
      if (disposed || phase !== 'ready' || ticket !== sequence) return null;
      throw error;
    }
  }
  async function actionOperation(name,value) {
    const source = actionSource(value?.scope?.fleet);
    if (!source) throw new Error('Action outcome unknown. Check the original receipt.');
    const ticket = sequence, result = await source.row.actions[name](value);
    if (disposed || phase !== 'ready' || ticket !== sequence) throw new Error('Action outcome unknown. Check the original receipt.');
    return result;
  }
  function createEventSource(url) {
    if (url !== '/api/stream') throw new Error('Only the canonical stream is supported.');
    let child = null, closed = false; const handlers = new Map(), attached = new Set();
    const stream = {onmessage:null, onopen:null, onerror:null,
      addEventListener(name, callback) {
        if (!handlers.has(name)) handlers.set(name,new Set());
        handlers.get(name).add(callback); stream.bind(name);
      },
      removeEventListener(name, callback) { handlers.get(name)?.delete(callback); },
      attach() {
        if (closed || child || !transport) return;
        const active = transport, ticket = sequence;
        child = active.createEventSource(url); const source = child;
        const deliver = fn => event => {
          if (!closed && child === source && transport === active && sequence === ticket && phase === 'ready' && !disposed) invoke(fn, event);
        };
        for (const name of ['onmessage','onopen','onerror']) child[name] = deliver(event => stream[name]?.(event));
        for (const name of handlers.keys()) stream.bind(name);
      },
      bind(name) {
        if (!child || attached.has(name)) return;
        attached.add(name); const source = child, active = transport, ticket = sequence;
        child.addEventListener(name,event => {
          if (!closed && child === source && transport === active && sequence === ticket && phase === 'ready' && !disposed)
            for (const callback of handlers.get(name) || []) invoke(callback,event);
        });
      },
      detach() { child?.close(); child = null; attached.clear(); },
      close() { closed = true; stream.detach(); streams.delete(stream); }};
    streams.add(stream); stream.attach(); return stream;
  }
  async function act(index, operation) {
    if (disposed || phase !== 'ready' || !current) return false;
    const row = clients[index];
    if (!row || pending.has(index) || row.enrollment?.snapshot().busy) return false;
    if (entryMode && operation === 'enroll') return false;
    if (!['connect','check','renew','logout','enroll'].includes(operation) && !(neutral && operation === 'parts')) return false;
    // A Connect the person chose (or this view's own Connect on open) starts a new lapse budget; after Disconnect
    // nothing reconnects by itself until they choose Connect.
    if (operation === 'connect' && !row.reconnecting) { resetLapse(row); row.disconnected = false; }
    if (operation === 'logout') { row.disconnected = true; endRide(row); }
    pending.set(index, operation); changed();
    try {
      if (operation === 'parts') return await row.parts.refresh();
      if (operation === 'enroll') {
        if (browserTransport) return false;
        if (['ready','setup_only'].includes(row.client.snapshot().state) || !await checkAccount()) return false;
        return await row.enrollment.start();
      }
      const result = await row.client[operation]();
      if (operation === 'connect' && result) {
        row.enrollment?.cancel();
        transport?.retryOverview?.(row.key);
      }
      return result;
    }
    catch { return false; }
    finally {
      pending.delete(index);
      if (!disposed) {
        changed();
        // A lapse that happened while this operation held the computer (a renewal whose answer was lost) is seen now.
        if (operation !== 'logout') soon(row);
      }
    }
  }
  // Quiet reconnect. A visible view whose connection lapsed (it ran out, our own renewal answer was lost, or a Connect
  // did not complete) connects again by itself: a fresh challenge and website statement, never a replay. One in flight
  // per computer, two tries per lapse (the second 10 s after a first that could not reach the computer), then the
  // Reconnect button. Never while hidden, after a refusal, an end, Disconnect, while a Claude sign-in holds the session,
  // while a renewal is still settling (its end tries instead) or while a ride tries again (below).
  // No quiet recovery for this session: it ended, was refused, a Claude sign-in holds it, or a renewal is settling.
  const stuck = c => !c || c.ended || c.refused || c.held || c.renewing;
  function lapseOf(row) { return row.lapse ??= {tries:0, timer:null, gaveUp:false, lapsed:null}; }
  // After the current call stack, as a lapse seen during an operation or a client callback.
  const soon = row => void Promise.resolve().then(() => maybeReconnect(row, 'lapse'));
  function resetLapse(row) { const lapse = lapseOf(row); clearTimeout(lapse.timer); Object.assign(lapse, {tries:0, timer:null, gaveUp:false}); }
  // A session that ran out, or a renewal whose answer was lost, while this view is open: try once at once if visible.
  // An unconfirmed renewal that later runs out is a new edge, so it is seen too. A lapse seen while a renewal is still
  // settling waits for it: the client is busy until then, and the renewal's end is the edge that tries.
  function lapseChanged(row) {
    const c = row.client?.continuity?.(), lapse = lapseOf(row);
    const lapsed = c?.reconnectRequired ? 'ended' : c?.renewalUnknown ? 'unconfirmed' : null;
    const edge = lapsed && c.renewing ? 'renewing' : lapsed;
    if (edge && edge !== 'renewing' && edge !== lapse.lapsed) soon(row);
    lapse.lapsed = edge;
  }
  // Ride-through. A session that goes unavailable by itself is checked again (RIDE_CHECKS) instead of asking for a press
  // at once: a team start restarts the computer's owner and view services for half a minute or so. It starts at the first
  // unavailable edge no operation of this view caused (an explicit check's answer is the one shown), for a session with
  // time left that needs no new Connect (the quiet reconnect owns those). On the workspace page, the Connect sent on open
  // rides too when it could not reach the computer (no answer to its challenge, a refusal excepted): that Connect is sent
  // again, a fresh challenge each time. Like the quiet reconnect, never while hidden: a try due then waits until the view
  // is seen again. It ends once the connection answers (ready, a refusal, a sign-out, another host or release), when no
  // try can help, on Disconnect, or after the last try, which leaves Check connection (or Connect).
  function rideChanged(row, before, state) {
    if (state === 'checking') return;
    const c = row.client.continuity?.();
    // row.opening: set by connectOpened around its own Connect, so the ride starts inside that Connect's failure and the
    // page never draws the error first.
    const unreached = !!(c?.connectRequired && c.connectFailedAt === 'challenge' && (row.opening || row.ride?.connect));
    if (state !== 'unavailable' || stuck(c) || c.mismatch || c.reconnectRequired || c.renewalUnknown || (c.connectRequired && !unreached)) {
      endRide(row); return;
    }
    // A Connect ride has no session yet, so the session checks below are for the check ride only.
    if (row.ride || !unreached && (before === 'unavailable' || pending.has(clients.indexOf(row)) || row.reconnecting
        || !(c.remainingSeconds > 0))) return;
    row.ride = {checks:0, timer:null, waiting:false, connect:unreached};
    rideNext(row);
  }
  function rideNext(row) {
    const ride = row.ride;
    if (ride.checks >= RIDE_CHECKS.length) { row.ride = null; changed(); return; }
    ride.timer = setTimeout(() => { ride.timer = null; void rideCheck(row, ride); }, RIDE_CHECKS[ride.checks]);
  }
  async function rideCheck(row, ride) {
    const index = clients.indexOf(row);
    if (row.ride !== ride || index === -1) return;
    const before = ride.checks;
    try {
      ride.waiting = !mount || mount.document.visibilityState !== 'visible'; // seen again: resumeRides()
      if (ride.waiting) return;
      ride.checks++;
      await act(index, ride.connect ? 'connect' : 'check');
    } catch {
      // A throw is a failed try: it counts, so the ride goes on to its next try or ends after the last, never stays set.
      if (ride.checks === before) ride.checks++;
      ride.waiting = false;
    }
    if (row.ride === ride) rideNext(row); // an answer ended it (rideChanged)
  }
  function resumeRides() { for (const row of clients) if (row.ride?.waiting) void rideCheck(row, row.ride); }
  function endRide(row) { clearTimeout(row.ride?.timer); row.ride = null; }
  function reconnectAll(trigger = 'seen') { for (const row of clients) void maybeReconnect(row, trigger); }
  // trigger: 'seen' (shown, focused, restored, back online, or the second try): any lapse, an incomplete Connect too.
  // 'lapse' (the lapse itself as it happens, or as the operation that held it ends): a session that ran out or a
  // renewal whose answer was lost. 'input' (the first click or key after the idle cap): a session that ran out.
  // Only 'input' acts after the idle cap (a tab shown again counts as input in the client); a try that gave up waits
  // for Reconnect.
  async function maybeReconnect(row, trigger = 'seen') {
    const index = clients.indexOf(row), lapse = lapseOf(row);
    if (index === -1 || disposed || phase !== 'ready' || accountUnavailable || !current || !mount
        || mount.document.visibilityState !== 'visible' || !shown(row.reference) || row.disconnected
        || row.reconnecting || row.ride || lapse.timer || lapse.gaveUp || lapse.tries >= 2 || pending.has(index)
        || row.enrollment?.snapshot().busy || ['ready','setup_only'].includes(row.client.snapshot().state)) return false;
    let c = row.client.continuity?.();
    if (stuck(c) || trigger !== 'input' && c.idle
        || !(c.reconnectRequired || trigger !== 'input' && c.renewalUnknown || trigger === 'seen' && c.connectRequired)) return false;
    const at = sequence;
    lapse.tries++; lapse.gaveUp = false; clearTimeout(lapse.timer); lapse.timer = null;
    row.reconnecting = true; changed();
    let connected = false;
    try {
      if (c.renewalUnknown && !c.reconnectRequired) {
        // Our renewal's answer was lost: one read-only status check first. The token may still be good.
        await act(index,'check');
        if (at !== sequence || clients[index] !== row) return false;
        if (['ready','setup_only'].includes(row.client.snapshot().state)) return connected = true;
        c = row.client.continuity?.();
        if (!c?.reconnectRequired || c.refused || c.ended || c.held || mount?.document.visibilityState !== 'visible') return false;
      }
      let sent = null;
      const send = () => { sent = act(index,'connect'); return sent; };
      // In the setup view the panel follows this Connect as it follows the one sent on open.
      if (row.setup?.followConnect) row.setup.followConnect(send); else send();
      connected = await (sent ?? false) === true;
      return connected;
    } finally {
      row.reconnecting = false;
      if (!disposed && at === sequence && clients[index] === row) {
        // A new budget only for a session that will last: one admitted near its end (a read-only entry whose website
        // statement is about to expire) still counts as a try, so short sessions cannot loop on statements.
        if (connected) { if ((row.client.continuity?.()?.remainingSeconds ?? 0) * 1000 >= SETTLED_SESSION) resetLapse(row); }
        else {
          const after = row.client.continuity?.();
          if (!after?.refused && !after?.ended) {
            if (lapse.tries < 2 && after?.connectFailedAt === 'challenge')
              lapse.timer = setTimeout(() => { lapse.timer = null; void maybeReconnect(row); }, RECONNECT_RETRY);
            else lapse.gaveUp = true;
          }
        }
        changed();
      }
    }
  }
  function entryStatus(status, continuity, operation) {
    if (phase === 'denied' && signedOut) return {note:SIGNED_OUT, attention:'denied'};
    if (phase === 'denied' || continuity?.ended)
      return {note:'Workspace access ended. Open your workspace again to reconnect.', attention:'denied'};
    if (phase === 'checking') return {note:'Checking your workspace…'};
    if (phase === 'unavailable') return {note:'Your workspace account could not be checked.', attention:'unavailable', account:true};
    if (phase === 'disposed') return {note:'Workspace closed.'};
    if (operation === 'logout' || status?.state === 'logout') return {note:'Disconnecting from your workspace…'};
    if (operation === 'connect') return {note:clients[0]?.reconnecting ? 'Reconnecting…' : 'Connecting to your workspace…'};
    if (operation === 'check' || status?.state === 'checking') return {note:'Checking your workspace connection…'};
    if (operation === 'renew' || continuity?.renewing || status?.state === 'renewing') return {note:'Checking continued access…'};
    if (status?.state === 'ready') {
      // It renews by itself while visible; only a failed renewal asks for Keep connected.
      const note = continuity?.refreshFailure || '';
      return {note, ready:true, attention:note ? 'warning' : null};
    }
    if (status?.state === 'signed_out') return {note:'Disconnected from this workspace.', retry:true};
    if (continuity?.reconnectRequired) {
      return {note:'Your workspace connection expired. Choose Reconnect to continue.', attention:'unavailable', retry:true, expired:true};
    }
    return {note:'Could not connect to your workspace. Open Hosts and choose Reconnect to continue.',
      attention:'unavailable', retry:true};
  }
  function renderEntry({document, element}) {
    if (!mount.entryControls) {
      element.className = 'owner-session connected-session';
      const card = document.createElement('div'); card.className = 'connection-card';
      const note = document.createElement('p'); note.setAttribute('role','status');
      const buttons = document.createElement('div'); buttons.className = 'connection-actions';
      const button = (label, select) => {
        const control = document.createElement('button'); control.type = 'button'; control.className = 'pill ghost';
        control.textContent = label;
        control.addEventListener('click', () => {
          if (control.isConnected && !control.disabled && !control.hidden && control.getAttribute('aria-disabled') !== 'true') select();
        });
        buttons.append(control); return control;
      };
      mount.entryControls = {note, retry:button('Reconnect', () => void act(0,'connect')),
        keep:button('Keep connected', () => void act(0,'renew')), disconnect:button('Disconnect', () => void act(0,'logout')),
        account:button('Check account', () => void checkAccount())};
      card.append(note,buttons); element.replaceChildren(card);
    }
    const controls = mount.entryControls, {note,retry,keep,disconnect,account} = controls;
    const row = clients[0], status = row?.client.snapshot(), continuity = row?.client.continuity?.();
    const operation = pending.get(0);
    const view = entryStatus(status, continuity, operation);
    const wasRecovering = element.dataset.reconnectRequired !== undefined;
    const reconnecting = wasRecovering && operation === 'connect';
    const retrying = wasRecovering && view.retry && view.attention === 'unavailable';
    const showRecovery = view.expired || reconnecting || retrying;
    const lead = status?.state === 'ready' ? (row.label || computerLabel(row.reference)) + ' · Read-only workspace. You can view Rooms and Tasks.' : '';
    const guidance = retrying && !view.expired ? 'Could not reconnect to your workspace. Choose Reconnect to try again.' : view.note;
    const text = [lead,guidance].filter(Boolean).join(' ');
    if (note.textContent !== text) note.textContent = text;
    // A small ring beside the words while a Connect or check waits on the computer. The words are a status line, so
    // "Reconnecting…" is announced; no aria-busy above it, which could hold that announcement back.
    if (['connect','check'].includes(operation)) note.dataset.tone = 'working'; else delete note.dataset.tone;
    if (wasRecovering && !showRecovery && document.activeElement === retry) document.getElementById('room-options')?.focus();
    retry.hidden = !view.retry && !reconnecting;
    retry.setAttribute('aria-disabled', String(reconnecting));
    if (showRecovery) element.dataset.reconnectRequired = '';
    else delete element.dataset.reconnectRequired;
    disconnect.hidden = status?.state !== 'ready';
    keep.hidden = disconnect.hidden || !continuity?.refreshFailure; // needed only after a failed renewal
    keep.disabled = disconnect.disabled = !view.ready;
    account.hidden = !view.account;
    account.disabled = !!loading;
    const main = document.querySelector('main');
    if (main) {
      if (phase === 'ready' && row) main.dataset.computers = '1';
      else { delete main.dataset.computers; delete main.dataset.teams; }
    }
    if (view.attention && view.attention !== controls.attention) {
      controls.attention = view.attention;
      invoke(mount.onConnectionAttention,{source:row?.key,state:view.attention});
    } else if (view.ready && !view.attention && controls.attention) {
      controls.attention = null;
      invoke(mount.onConnectionAttentionCleared,{source:row.key,state:'ready'});
    }
  }
  function render() {
    if (!mount) return;
    const {document, element} = mount; element.hidden = false;
    if (entryMode) { renderEntry(mount); return; }
    if (!mount.controls) {
      element.replaceChildren();
      element.className = 'owner-session connected-session';
      const heading = document.createElement('div'); heading.className = 'connection-heading'; element.append(heading);
      const note = document.createElement('span'); note.setAttribute('role','status');
      note.setAttribute('aria-live','polite'); heading.append(note);
      const check = document.createElement('button'); check.type = 'button'; check.className = 'pill ghost';
      check.textContent = 'Check account'; check.addEventListener('click', () => { if (!check.disabled && !loading) void checkAccount(); }); heading.append(check);
      mount.controls = {note, check, rows:[]};
    }
    const controls = mount.controls, bound = boundReference();
    controls.note.textContent = phase === 'denied' ? signedOut ? SIGNED_OUT : 'Your account or saved computers changed. Close this view and open your workspace again.'
      : phase === 'empty' ? 'No computers saved yet. Add one in your workspace, then reopen this view.'
      : phase === 'unsupported' ? sshOnlyNote
      : phase === 'checking' ? 'Checking your workspace…'
      : phase === 'unavailable' ? 'Account check unavailable. No computer has been connected.'
      : phase === 'disposed' ? 'Workspace closed.'
      : accountUnavailable ? 'Account check unavailable. Existing computer sessions remain independent.'
      : bound ? 'Connect this computer to view its teams.'
      : 'Connect each computer to view its teams.';
    controls.check.hidden = ['denied','disposed'].includes(phase);
    controls.check.disabled = controls.check.hidden;
    controls.check.setAttribute('aria-disabled', String(!!loading || controls.check.hidden));
    if (phase === 'ready' && !controls.rows.length) clients.forEach(({reference}, index) => {
      const row = document.createElement('div'); row.className = 'connection-card'; row.setAttribute('role','group'); row.tabIndex = -1;
      row.setAttribute('aria-label', new URL(reference.endpoint_origin).hostname);
      const label = document.createElement('strong'); label.className = 'connection-name'; row.append(label);
      const actions = document.createElement('div'); actions.className = 'connection-actions'; row.append(actions);
      const primary = document.createElement('button'); primary.type = 'button'; primary.className = 'pill connection-primary';
      primary.addEventListener('click', () => { if (primary.isConnected && !primary.disabled) void act(index,primary.dataset.operation); });
      const goto = document.createElement('button'); goto.type = 'button'; goto.className = 'pill connection-goto'; goto.textContent = 'Go to setup';
      goto.setAttribute('aria-label','Go to setup for ' + new URL(reference.endpoint_origin).hostname); goto.hidden = true;
      actions.append(primary,goto);
      const detail = document.createElement('p'); detail.className = 'connection-detail'; row.append(detail);
      const help = document.createElement('details'); help.className = 'connection-approval';
      const summary = document.createElement('summary'); summary.textContent = 'Connection options and first-time setup'; help.append(summary); row.append(help);
      const steps = document.createElement('p');
      steps.textContent = browserTransport ? 'Use your workspace’s guided setup to approve this computer and workspace, then finish first-team setup in the setup panel.' : 'Already installed? Open computer access first if this computer has not been paired. Prepare local approval for this workspace, confirm its code in the computer’s local terminal, then choose Connect. These steps do not install or restart a team.';
      help.append(steps);
      const access = document.createElement('a'); access.href = reference.endpoint_origin + '/owner';
      access.target = '_blank'; access.rel = 'noopener noreferrer'; access.textContent = 'Set up computer access ↗';
      access.setAttribute('aria-label','Set up access on ' + new URL(reference.endpoint_origin).hostname + ' (opens in a new tab)');
      if (reference.transport === undefined) help.append(access); // An SSH computer has no HTTPS page to open.
      const options = document.createElement('div'); options.className = 'connection-actions'; help.append(options);
      const buttons = [];
      for (const [operation, title] of [['connect','Connect'],['check','Check connection'],['renew','Keep connected'],['logout','Disconnect'],...(!browserTransport ? [['enroll','Prepare local approval']] : [])]) {
        const button = document.createElement('button'); button.type = 'button'; button.className = 'pill ghost'; button.textContent = title;
        button.dataset.operation = operation;
        button.setAttribute('aria-label', title + ' ' + new URL(reference.endpoint_origin).hostname);
        button.addEventListener('click', () => { if (button.isConnected && !button.disabled) void act(index,operation); });
        options.append(button); buttons.push({button,operation});
      }
      const proposal = document.createElement('div'); proposal.setAttribute('role','group');
      proposal.className = 'connection-proposal';
      proposal.setAttribute('aria-label','Local workspace approval ' + new URL(reference.endpoint_origin).hostname);
      const setupPanel = document.createElement('div'); setupPanel.className = 'setup-focus-panel'; setupPanel.setAttribute('role','group');
      setupPanel.setAttribute('aria-label','First-team setup ' + new URL(reference.endpoint_origin).hostname);
      const setupHeading = document.createElement('h2'); setupHeading.className = 'setup-focus-title'; setupHeading.tabIndex = -1;
      const setupBody = document.createElement('div'); setupPanel.append(setupHeading,setupBody); help.append(setupPanel);
      clients[index].parts.mountView(document); // joins the setup host the first time it is shown (below)
      // In the browser carrier the panel is the whole view, and its first step is this computer's explicit Connect.
      let savedControls;
      if (neutral) {
        setupPanel.setAttribute('aria-label','Computer connection');
        setupBody.className = 'setup-panel';
        const status = document.createElement('p'); status.className = 'setup-lede'; status.setAttribute('role','status');
        const actions = document.createElement('div'); actions.className = 'setup-actions';
        const button = document.createElement('button'); button.type = 'button'; button.className = 'pill setup-primary';
        button.addEventListener('click', () => {
          if (button.isConnected && button.getAttribute('aria-disabled') !== 'true') void act(index,button.dataset.operation);
        });
        actions.append(button); setupBody.append(status,actions);
        savedControls = {status,button};
      } else clients[index].setup.mountPanel({document,element:setupBody,...(browserTransport ? {standalone:true,connect:() => {
        const operation = mount?.controls?.rows[index]?.panelOperation;
        if (operation) void act(index,operation);
      }} : {})});
      goto.addEventListener('click', () => {
        if (goto.hidden || !goto.isConnected) return;
        setupPanel.scrollIntoView?.({block:'start'}); setupHeading.focus?.({preventScroll:true});
      });
      if (!browserTransport) {help.append(proposal); clients[index].enrollment.mountPanel({document,element:proposal,
        onForget:() => { if (phase === 'ready') {
          const button = buttons.find(({operation}) => operation === 'enroll').button;
          (button.disabled ? row : button).focus();
        } }}); } element.append(row);
      controls.rows.push({row,label,detail,primary,goto,buttons,help,summary,steps,access,setupPanel,setupHeading,savedControls,focused:false,partsShown:false,working:false,panelPlace:help,approvalState:'idle',setupOnly:false,attentionState:null});
    });
    const attentionCleared = [];
    controls.rows.forEach((controls,index) => {
      const {row,label,detail,primary,goto,buttons,help,summary,steps,access,setupPanel,setupHeading,savedControls} = controls;
      const {reference,client,enrollment} = clients[index], status = client.snapshot();
      row.hidden = phase !== 'ready' || !shown(reference); // a computer the browser carrier cannot reach is not listed
      const continuity = client.continuity?.();
      enrollment.refresh?.(); const approval = enrollment.snapshot();
      const connection = client.connectionState?.() || status.state;
      // Ran out, or our own lost renewal's token was refused (the handle then says denied): either way a fresh Connect.
      const expired = ['unavailable','denied'].includes(status.state) && !!continuity?.reconnectRequired && !continuity?.refused;
      const riding = !!clients[index].ride, reconnecting = clients[index].reconnecting || riding, gaveUp = !!clients[index].lapse?.gaveUp && !['ready','setup_only'].includes(status.state);
      // Its Connect reads Reconnect. A read-only refresh lost while the session still reads leaves it Connected.
      const lapse = expired || !!continuity?.renewalUnknown && status.state !== 'ready' || gaveUp;
      const name = clients[index].label || computerLabel(reference);
      // The workspace page's first Connect riding through: a calm line, not an error, until the ride ends.
      const connectingLine = clients[index].ride?.connect ? `Connecting to ${name}…` : null;
      // A started computer shows its parts: the whole view with no team, a strip above its teams with one. Only a ready
      // session reads them, so a computer in first-team setup keeps today's panel. In the browser carrier the bridged
      // computer's panel is the view whenever the parts read has no answer or says not started, so Connect is its
      // first step; it stays while it follows a launch this page sent or followed (today's guide and its ending), and
      // while the computer says a Launch it dispatched has not finished cleanly, so a reloaded page keeps Check launch
      // status. A Preview nothing launched is not dispatched, so it never holds the panel.
      const {parts,setup} = clients[index], bridged = bound === reference.reference_id;
      const readOnly = status.readOnly === true;
      const held = !readOnly && browserTransport && (setup?.following() || parts.launchUnfinished());
      const partsShown = phase === 'ready' && !!mount.setupHost && !row.hidden && parts.started() && !held
        && (!neutral || status.state !== 'setup_only') && (!returning || parts.teams() !== 0);
      // The working form: in the browser carrier the bound computer, started with a team and showing its parts, is
      // the connected view a direct connection gets, with its parts as a strip above its teams. The same facts as the
      // 'shared' layout below, so a renewal of its session (which keeps the parts shown) does not change the form.
      // With no team the parts stay the setup form in the setup frame, and are the tabs' pages elsewhere (render, below).
      // A computer that showed it in this page keeps it through a lapse of its session, when no parts answer is held:
      // its session ran out (a page left idle is not renewed, and a check of it then ends unavailable), a renewal is
      // under way or its answer was lost (automatic or Keep connected), a Connect or check from its card is under way or
      // a Connect did not reach the computer, or a new session's parts read has not answered or failed. Its card then offers Connect or Check connection.
      // A refusal or a sign-out ends the lapse, even one whose follow-up check was lost. Other ends bring back the
      // setup form too: a check of a live session that does not end ready (its answer lost included), a Connect that
      // finds another computer or binding, and a parts answer with no team.
      const lapsed = pending.has(index) || riding || !['denied','disconnected','signed_out'].includes(connection)
        && (['renewing','checking'].includes(status.state)
          || !!(continuity?.renewing || continuity?.reconnectRequired || continuity?.renewalUnknown || continuity?.connectRequired)
          || status.state === 'ready' && !parts.answered());
      controls.working = browserTransport && bridged && phase === 'ready' && !row.hidden && !held
        && (readOnly ? status.state === 'ready' || controls.working && lapsed
          : partsShown ? parts.teams() !== 0 : controls.working && lapsed);
      // The working form offers no first-time setup in the card: its disclosure holds only the connection options.
      summary.textContent = controls.working || neutral ? 'Connection options' : 'Connection options and first-time setup';
      steps.hidden = readOnly || controls.working || neutral;
      // What the computer says of a Launch is shown in the panel's steps; it sends nothing and resumes nothing.
      if (setup && browserTransport) { setup.showLaunchUnderway?.(parts.launchUnfinished()); if (parts.noTeam()) setup.noTeam?.(); }
      const focused = !readOnly && phase === 'ready' && !!mount.setupHost && !row.hidden && !partsShown && !controls.working
        && (browserTransport ? bridged : status.state === 'setup_only');
      let panelFocus = false; // keyboard focus inside a panel that leaves the main area goes to the parts instead
      for (let node = document.activeElement; node; node = node.parentNode) if (node === setupPanel) { panelFocus = true; break; }
      // The working form's computer already has a team: its first-team panel is not offered anywhere, not even in the
      // card's disclosure. It comes back, in the setup host or the disclosure, whenever the view returns to the setup form.
      const place = readOnly || controls.working ? null : focused ? mount.setupHost : help;
      if (place !== controls.panelPlace) { if (place) place.append(setupPanel); else setupPanel.remove(); controls.panelPlace = place; }
      controls.focused = focused;
      // The parts sit in the setup host ahead of any panel; a host that never showed them has none.
      if (partsShown && parts.root && parts.root.parentNode !== mount.setupHost) mount.setupHost.prepend(parts.root);
      parts.render(partsShown);
      if (partsShown !== controls.partsShown) {
        controls.partsShown = partsShown;
        if (partsShown && panelFocus && !focused) parts.root?.focus?.({preventScroll:true});
      }
      // The saved workspace and workspace page panels never lead into the guide. The guide has a neutral heading before Connect.
      const neutralPanel = neutral || browserTransport && focused && ['not_connected','denied','disconnected','signed_out','unavailable'].includes(connection);
      setupHeading.textContent = neutralPanel ? name : focused ? `Boot up your team on ${name}` : 'First-team setup';
      goto.hidden = neutral || !focused;
      const labels = {ready:readOnly ? 'Connected · Read-only' : 'Connected',setup_only:neutral ? 'Setup access only' : 'First-team setup',not_connected:'Not connected',denied:'Access denied',disconnected:'Disconnected',signed_out:'Disconnected',checking:'Checking connection',unavailable:'Connection unavailable',renewing:'Keeping connected',logout:'Disconnecting'};
      const pendingLabel = connectingLine ? 'Connecting…' : reconnecting ? 'Reconnecting…'
        : {connect:'Connecting',check:'Checking connection',renew:'Keeping connected'}[pending.get(index)]
        || (readOnly && continuity?.renewing ? 'Keeping connected' : null);
      label.textContent = `${name} · ${pendingLabel || (expired ? 'Connection ended' : labels[connection] || 'Connection unconfirmed')}`;
      // A small ring beside the label while a Connect or check waits on the computer; the label's words say so.
      const working = reconnecting || ['connect','check'].includes(pending.get(index));
      if (working) label.dataset.tone = 'working'; else delete label.dataset.tone;
      label.title = new URL(reference.endpoint_origin).hostname;
      row.setAttribute('aria-label', name + ' — ' + new URL(reference.endpoint_origin).hostname);
      const toPanel = neutral ? 'Open the workspace on this computer.' : 'Finish setting up this computer in the setup panel.';
      const retryRefused = connection === 'denied' && status.state === 'unavailable' && !continuity?.ended && !continuity?.renewalUnknown;
      // It renews by itself while visible, so no warning shows; only a failed renewal asks for Keep connected.
      const refreshFailed = !!continuity?.refreshFailure && status.state === 'ready';
      detail.textContent = refreshFailed ? continuity.refreshFailure
        : connectingLine ? connectingLine
        : reconnecting && continuity?.renewalUnknown || riding ? 'Checking the connection…'
        : gaveUp && !continuity?.refused ? 'Couldn’t reconnect. Check that the computer is on, then choose Reconnect.'
        : continuity?.renewalUnknown && status.state === 'unavailable' ? 'Couldn’t confirm the connection. Choose Reconnect.'
        : status.state === 'setup_only' ? focused ? toPanel
          : 'Choose Check setup approval below to continue setting up your first team.'
        : connection === 'not_connected' ? focused ? toPanel : 'Choose Connect to read this computer. Its teams and bot states have not been checked.'
        : retryRefused ? connectHint(status, connection, continuity, expired)
        : status.remediation || (status.state === 'denied'
        ? 'Choose Connect if this workspace is already approved. First time here? Set up computer access, then approve this workspace.'
        : '');
      if (refreshFailed) detail.dataset.tone = 'attention'; else delete detail.dataset.tone;
      if (['awaiting_local_approval','unknown'].includes(approval.state))
        detail.textContent = approval.state === 'unknown'
          ? 'Local approval may have been prepared. Inspect the retained code on this computer; do not prepare it again. Connect only after local approval.'
          : browserTransport ? 'Return to your workspace’s guided setup to inspect the retained approval, then check this connection.' : 'Waiting for local approval on this computer. Confirm the retained code in its terminal, then choose Connect.';
      access.hidden = readOnly || browserTransport || ['ready','setup_only'].includes(status.state);
      // Reveal sidebar setup on entry; later paints preserve the chosen disclosure state.
      if (status.state === 'setup_only' && !controls.setupOnly && !focused
          || approval.state !== 'idle' && approval.state !== controls.approvalState) help.open = true;
      controls.approvalState = approval.state;
      controls.setupOnly = status.state === 'setup_only';
      const primaryOperation = lapse || continuity?.connectRequired || retryRefused ? 'connect' : status.state === 'unavailable' ? 'check'
        : ['ready','setup_only','logout'].includes(status.state) ? 'logout'
        : status.state === 'renewing' ? 'renew' : 'connect';
      const primaryTitle = {connect:lapse ? 'Reconnect' : 'Connect',check:'Check connection',logout:'Disconnect',renew:'Keeping connected'}[primaryOperation];
      primary.dataset.operation = primaryOperation; primary.textContent = primaryTitle;
      primary.classList.toggle('connection-primary-quiet', focused && !neutral); // Go to setup leads instead
      primary.setAttribute('aria-label', primaryTitle + ' ' + new URL(reference.endpoint_origin).hostname);
      // A ride still trying is the one connect in flight: Connect and Check connection wait until it ends and the view asks
      // for a press. Disconnect stays (it ends the ride).
      const disabled = operation => row.hidden || pending.has(index)
        || riding && ['connect','check'].includes(operation) // Disconnect and the rest stay as before
        || ['checking','renewing','logout'].includes(status.state)
        || approval.busy
        || ['connect','enroll'].includes(operation) && ['ready','setup_only'].includes(status.state)
        || operation === 'enroll' && (readOnly || ['awaiting_local_approval','unknown'].includes(approval.state))
        || operation === 'renew' && (!!continuity?.renewing || !['ready','setup_only'].includes(status.state))
        || operation === 'logout' && !['ready','setup_only','unavailable'].includes(status.state)
        || ['connect','check','renew','logout'].includes(operation) && !!continuity?.ended; // nothing left to do here
      primary.disabled = disabled(primaryOperation);
      // A connect or check in flight leaves nothing to press: the button goes, rather than showing greyed out.
      const attempting = pending.has(index) || riding || status.state === 'checking';
      const waiting = operation => attempting && ['connect','check'].includes(operation);
      const hidePrimary = waiting(primaryOperation);
      if (hidePrimary && !primary.hidden && document.activeElement === primary) row.focus?.();
      primary.hidden = hidePrimary;
      for (const {button,operation} of buttons) {
        button.hidden = operation === primaryOperation || readOnly && operation === 'enroll'
          || ['renew','logout'].includes(operation) && !['ready','setup_only','unavailable','renewing','logout'].includes(status.state);
        button.disabled = disabled(operation);
      }
      if (savedControls) {
        const {status:line,button} = savedControls;
        const busy = pending.get(index);
        const connected = status.state === 'ready' || status.state === 'setup_only';
        const reading = parts.checking();
        const operation = connected ? readOnly ? 'check' : 'parts' : primaryOperation === 'check' ? 'check' : 'connect';
        const text = connectingLine ? connectingLine
          : busy === 'connect' && !connected ? 'Connecting…'
          : riding ? 'Reconnecting…'
          : busy === 'check' ? 'Checking connection…'
          : busy || reading ? 'Checking this computer’s workspace…'
          : connected && readOnly ? 'Connected for workspace reads.'
          : connected && !parts.answered() ? 'Couldn’t confirm the workspace on this computer.'
          : status.state === 'setup_only' ? 'This computer currently allows setup access only.'
          : connected ? 'This computer hasn’t reported a workspace ready to open.'
          : connectHint(status, connection, continuity, expired) || 'Connect to open the workspace on this computer.';
        if (line.textContent !== text) line.textContent = text;
        if (riding || busy || reading) line.dataset.tone = 'working'; else delete line.dataset.tone; // a ring beside the words
        button.dataset.operation = operation;
        button.textContent = {parts:'Check workspace',check:'Check connection',connect:'Connect'}[operation];
        button.setAttribute('aria-disabled', String(operation === 'parts' ? !!busy || reading : disabled(operation)));
        const hide = operation === 'parts' && (!!busy || reading) || waiting(operation); // nothing to press while a check or connect runs
        if (hide && !button.hidden && document.activeElement === button) { line.tabIndex = -1; line.focus?.(); } // keep keyboard focus on the words
        button.hidden = hide;
      } else if (browserTransport) {
        // The panel's Connect step mirrors this card's own Connect or Check connection; it adds no other operation.
        const operation = primaryOperation === 'check' ? 'check' : 'connect';
        controls.panelOperation = operation;
        clients[index].setup.showConnect?.({operation, disabled:disabled(operation),
          busy:pending.get(index) || (riding || status.state === 'checking' ? 'check' : null),
          hint:riding ? '' : connectHint(status, connection, continuity, expired)});
      }
      // A computer that is not listed does not ask for attention. One that asked and is now ready says it cleared
      // (below, once the computers are marked).
      if (!row.hidden && connection === 'ready') {
        if (controls.attentionState) attentionCleared.push({source:clients[index].key,state:connection});
        controls.attentionState = null;
      } else if (!row.hidden && !riding && ['setup_only','not_connected','denied','unavailable'].includes(connection)
          && controls.attentionState !== connection) {
        controls.attentionState = connection;
        invoke(mount.onConnectionAttention,{source:clients[index].key,state:connection});
      }
    });
    // The computers this view lists, for workspace.css: with one team (app.js marks how many the view has) on one listed
    // computer, the teams list and that computer's parts fold to one line each. A view that lists none (before its
    // account check, or once it has retired) clears both marks.
    invoke(() => { const main = document.querySelector('main'), listed = controls.rows.filter(({row}) => !row.hidden).length;
      if (main) { if (listed) main.dataset.computers = String(listed); else { delete main.dataset.computers; delete main.dataset.teams; } } });
    for (const event of attentionCleared) invoke(mount.onConnectionAttentionCleared, event);
    // Browser carrier. The working form (the bound computer ready with a team, no Launch followed or unfinished, or the
    // same computer through a lapse of its session) is the connected view of that computer: no setup marker, and its
    // parts sit above its teams (below). Before a team on the workspace page there is no setup marker either: the tabs
    // show its parts (data-setup-focus="start"), while the page is still told the setup form. Otherwise the setup form:
    // <html data-workspace-view="setup">, under which workspace.css shows only the setup host.
    const working = controls.rows.some(row => row.working);
    // Before a team: a started computer whose parts show and say no team yet, and no first-team panel. Its parts are
    // the workspace's pages, under the tabs (phone-layout.js mountWorkspaceTabs), on a direct connection and on the
    // website's workspace page; the setup frame keeps its setup form. The page is still told the setup form (reportForm).
    const focusing = controls.rows.some(row => row.focused);
    const teamless = !focusing && (!browserTransport || mode === 'workspace')
      && controls.rows.some((row,index) => row.partsShown && clients[index].parts.teams() === 0);
    if (browserTransport) {
      invoke(() => { const page = document.documentElement, form = working || teamless ? null : 'setup';
        if (page && page.getAttribute('data-workspace-view') !== form)
          form ? page.setAttribute('data-workspace-view',form) : page.removeAttribute('data-workspace-view'); });
      if (working !== framedWorking) { framedWorking = working; invoke(mount.onFormChange); invoke(mount.onFormPost); }
    }
    if (mount.setupHost) {
      // The rail the host was mounted in: on a phone the host may sit in the menu drawer (phone-layout.js) meanwhile.
      const rail = mount.rail ?? mount.setupHost.parentNode;
      const showing = focusing || controls.rows.some(row => row.partsShown);
      if (mount.setupStatus) {
        // Browser carrier. In the working form the parts are a strip above the teams and the status line is hidden;
        // through a lapse with no parts to show the host is hidden. In the setup form the host is the whole main area,
        // with a plain line until the panel or the parts show.
        // Retirement keeps the line in its host; a closed view writes nothing more to it.
        if (working || teamless) {
          mount.setupStatus.hidden = true;
          mount.setupHost.hidden = !showing; if (rail) rail.dataset.setupFocus = working ? 'shared' : 'start';
        } else {
          if (phase !== 'disposed') {
            const [text,waiting] = showing ? [''] : setupOnlyNote(); mount.setupStatus.hidden = showing;
            if (mount.setupStatus.textContent !== text) mount.setupStatus.textContent = text; // no repeated announcement
            if (waiting) mount.setupStatus.dataset.tone = 'working'; else delete mount.setupStatus.dataset.tone;
          }
          mount.setupHost.hidden = false; if (rail) rail.dataset.setupFocus = 'only';
        }
      } else {
        mount.setupHost.hidden = !showing;
        // Only setup to show: the panel replaces the main area; beside a readable computer it sits above its teams.
        // A started computer with no team has no teams to sit above: its parts are the tabs' pages ('start'), unless a
        // first-team panel takes the view. A computer whose parts show counts by its teams, so a renewal of its session
        // does not move the layout.
        if (showing) rail.dataset.setupFocus = clients.some(({client,reference,parts},index) => shown(reference)
          && (controls.rows[index]?.partsShown ? parts.teams() !== 0 : client.snapshot().state === 'ready')) ? 'shared'
          : teamless ? 'start' : 'only';
        else delete rail.dataset.setupFocus;
      }
    }
  }
  function mountSessionControls({document, element, onPause = () => {}, onResume = () => {}, onActionPause = () => {}, onActionSourceChange = () => {}, onTeamStarted = () => {}, onTeamHanded = () => {}, onTaskReturnChange = () => {}, onConnectionAttention = () => {}, onConnectionAttentionCleared = () => {}}) {
    // While a computer is setup-only, its first-team panel takes the main area instead of the sidebar card.
    const rail = document.getElementById('rail-channel'), setupHost = rail ? document.createElement('section') : null;
    if (setupHost) { setupHost.id = 'setup-focus'; setupHost.className = 'setup-focus'; setupHost.hidden = true; rail.prepend(setupHost); }
    // The browser carrier's frame: render sets <html data-workspace-view="setup"> in its setup form (workspace.css then
    // shows only #setup-focus) and removes it in its working form.
    let setupStatus = null;
    if (browserTransport) {
      if (setupHost) { setupStatus = document.createElement('p'); setupStatus.className = 'setup-only-status';
        setupStatus.setAttribute('role','status'); setupStatus.setAttribute('aria-live','polite'); setupHost.prepend(setupStatus); }
    }
    mount = {document,element,rail,setupHost,setupStatus,onPause,onResume,onActionPause,onActionSourceChange,onTeamStarted,onTeamHanded,onTaskReturnChange,onConnectionAttention,onConnectionAttentionCleared}; paused = true; invoke(onPause); changed();
    // Controls this view cannot offer are left out, not shown disabled. The workspace's pages (a tab with no view of
    // its own: Fleets, Hosts, Projects, Bots, Connectors) only show what this view draws, so they stay.
    const disable = () => {
      for (const button of document.querySelectorAll('#view-nav button, [data-bot-inspect]')) {
        if ((['channel','tasks','grid'].includes(button.dataset.view) || button.dataset.tab && !button.dataset.view
            || button.dataset.botInspect && button.dataset.botInspection === 'presence')
            && !['denied','disposed'].includes(phase)) {
          button.hidden = false; button.disabled = false; button.title = ''; continue;
        }
        button.hidden = true; button.disabled = true;
      }
      const search = document.getElementById('search'); if (search) { search.hidden = true; search.disabled = true; search.value = ''; }
    };
    disable();
    const observer = MutationObserver ? new MutationObserver(disable) : null;
    const roster = document.getElementById('fleet'); if (roster) observer?.observe(roster, {childList:true,subtree:true});
    const channel = document.getElementById('channel'); if (channel) observer?.observe(channel, {childList:true,subtree:true});
    const active = () => {
      clearTimeout(refreshTimer); refreshTimer = null;
      for (const {client,setup} of clients) {
        client.activity?.({visible:document.visibilityState === 'visible'});
        if (document.visibilityState !== 'hidden') setup?.resumeHandoff();
      }
      if (document.visibilityState !== 'hidden') void checkAccount();
      if (document.visibilityState === 'visible') regained();
    };
    let lastReadingInput = null;
    const activity = event => {
      if (!event.isTrusted) return;
      if (['wheel','touchmove'].includes(event.type)) {
        const time = monotonicNow();
        if (lastReadingInput !== null && time - lastReadingInput < 1000) return;
        lastReadingInput = time;
      }
      for (const {client} of clients)
        client.activity?.({visible:document.visibilityState === 'visible',userInput:true});
      // The first click or key after the view stopped renewing (no input for a day) reconnects it.
      if (['pointerdown','keydown'].includes(event.type)) reconnectAll('input');
    };
    document.addEventListener('visibilitychange',active);
    const inputs = ['pointerdown','keydown','input','wheel','touchmove'];
    for (const name of inputs) document.addEventListener(name,activity,true);
    // The parts read is sent again whenever the window regains focus, to each shown computer already connected.
    const frame = document.defaultView;
    const regained = () => {
      if (disposed || phase !== 'ready') return;
      reconnectAll(); // a tab shown again, a window focused, a page restored: a lapsed connection reconnects
      resumeRides(); // and a ride's check that was due while hidden is sent
      for (const {client,parts,reference} of clients) if (shown(reference) && client.snapshot().state === 'ready') void parts?.refresh();
    };
    const online = () => { if (!disposed && phase === 'ready') reconnectAll(); };
    invoke(() => frame?.addEventListener?.('focus',regained));
    invoke(() => frame?.addEventListener?.('online',online));
    // A page shown again (a tab switched back to: active, above; or restored from the back-forward cache: pageshow)
    // reads once, like a focus. These are events, never a timer.
    invoke(() => frame?.addEventListener?.('pageshow',regained));
    // The setup page's answer to a request-run: only from the frame's parent at the shell origin, with exact keys.
    const runEnded = event => {
      if (disposed || !doc || !frame || frame.parent === frame || event.source !== frame.parent || event.origin !== doc.shell_origin) return;
      const message = runEndedMessage(event.data);
      if (message) for (const {parts,reference} of clients) if (shown(reference)) void parts?.runEnded(message);
    };
    invoke(() => frame?.addEventListener?.('message',runEnded));
    mount.cleanup = () => {
      invoke(() => frame?.removeEventListener?.('focus',regained));
      invoke(() => frame?.removeEventListener?.('online',online));
      invoke(() => frame?.removeEventListener?.('pageshow',regained));
      invoke(() => frame?.removeEventListener?.('message',runEnded));
      document.removeEventListener('visibilitychange',active);
      for (const name of inputs) document.removeEventListener(name,activity,true);
      observer?.disconnect();
    }; void checkAccount();
    // Acknowledge the rendered interface, independently of host connection or
    // account availability. No account, host, draft or action metadata crosses
    // this boundary; the shell checks the exact origin and frame source.
    const view = document.defaultView;
    if (doc && !disposed && view && view.parent !== view) {
      // In the website's frame the page above already names the product: workspace.css hides this view's brand heading.
      invoke(() => document.documentElement.setAttribute('data-framed','website'));
      invoke(() => view.parent.postMessage({type:'claudfather.workspace.ready',version:1}, doc.shell_origin));
      if (browserTransport) { reportForm(view); reportSize(document, view); }
    }
    return {dispose};
  }
  // Browser carrier: the parent learns which form the view shows, 'setup' or 'working', so it can size the frame. Only
  // that word crosses, to the exact shell origin: once at mount and again only when the form changes. A failed parts
  // refresh, a session check that ends ready on the same computer or a lapse of the session keeps the form, so it
  // posts nothing.
  function reportForm(view) {
    let posted = null;
    mount.onFormPost = () => {
      const form = framedWorking ? 'working' : 'setup';
      if (disposed || form === posted) return;
      posted = form;
      invoke(() => view.parent.postMessage({type:'claudfather.workspace.form',version:1,form}, doc.shell_origin));
    };
    mount.onFormPost();
  }
  // Browser carrier: the parent sizes the frame. Only the height crosses, to the exact shell origin, and only when it
  // changed. In the setup form the view measures its content: a ResizeObserver on the root element reports at most
  // once per rendering frame. The working form fills the window's height, so a measurement would only return the
  // frame's own height; it posts one fixed height instead, once on entering it, and measures again on leaving it.
  const WORKING_HEIGHT = 640; // the website's setup frame height, proposed for the owner's yes
  function reportSize(document, view) {
    const page = document.documentElement;
    if (!page || typeof view.ResizeObserver !== 'function') return;
    let posted = null, observer = null;
    const post = height => {
      if (disposed || height === posted) return;
      posted = height;
      invoke(() => view.parent.postMessage({type:'claudfather.workspace.size',version:1,height}, doc.shell_origin));
    };
    const measure = () => {
      if (disposed || framedWorking) return;
      let height; try { height = Math.ceil(page.getBoundingClientRect().height); } catch { return; }
      if (!Number.isFinite(height)) return;
      post(Math.min(20000, Math.max(1, height)));
    };
    try { observer = new view.ResizeObserver(measure); observer.observe(page); } catch { observer?.disconnect(); return; }
    mount.onFormChange = () => { if (framedWorking) post(WORKING_HEIGHT); else measure(); };
    if (framedWorking) post(WORKING_HEIGHT);
    const previous = mount.cleanup;
    mount.cleanup = () => { previous?.(); observer.disconnect(); };
  }
  function dispose() {
    if (disposed) return; disposed = true;
    mount?.cleanup?.(); retire('disposed');
    for (const stream of [...streams]) stream.close(); listeners.clear();
  }
  return Object.freeze({readOnlyWorkspaceEntry:entryRequested,jget,retryOverview:key => !disposed && phase === 'ready' && !!current && (transport?.retryOverview?.(key) || false),roomLabel:room => transport?.roomLabel(room) || room,createEventSource,mountSessionControls,dispose,checkAccount,snapshot,act,
    taskReturnScope,checkTaskReturnScope,
    ...(!entryRequested && {interactionContext:room => actionContext(room,'interactionContext'),
    nudgeContext:room => actionContext(room,'nudgeContext'),feedbackContext:room => actionContext(room,'feedbackContext'),
    // No missionOperation: the website's road carries no instruction edit, so Team settings (mission-form.js) stays hidden.
    permissionContext:(room,task) => actionContext(room,'permissionContext',task),
    prepareAction:value => actionOperation('prepareAction',value),sendAction:value => actionOperation('sendAction',value),actionReceipt:value => actionOperation('actionReceipt',value)}),
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); }});
}
