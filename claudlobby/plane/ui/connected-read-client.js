import { createOwnerTransport, ReadRequestUnavailable, MAX_SAVED_COMPUTERS } from "./owner-api-client.js";
import { actionResponseLimit } from "./browser-owner-transport.js";
import { createSourceActionInterface } from "./connected-actions.js";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const HOST = /^host_[0-9a-f]{32}$/;
const SECRET = /^[A-Za-z0-9_-]{43}$/;
const READS = { summary: [], overview: [], fleets: [], trust: [],
  channel: ['fleet', 'limit'], tasks: ['fleet', 'cursor'], identities: ['fleet'],
  inventory: ['fleet'], org: ['fleet'], utilization: ['fleet'], presence: ['fleet'],
  equipment: ['alias'], search: ['q', 'fleet', 'limit'], grid: ['fleet', 'focus'],
  stream: ['cursor', 'once'] };
const connectedReadFields = suffix => /^tasks\/wi_[0-9a-f]{32}$/.test(suffix) ? ['fleet']
  : Object.hasOwn(READS, suffix) ? READS[suffix] : undefined;
export const isConnectedReadRoute = suffix => connectedReadFields(suffix) !== undefined;
const keys = (v, fields) => v !== null && typeof v === 'object' && !Array.isArray(v)
  && Object.keys(v).sort().join() === [...fields].sort().join();
const uuid = v => typeof v === 'string' && v.length === 36 && UUID.test(v);
const host = v => typeof v === 'string' && v.length === 37 && HOST.test(v);
const positive = v => Number.isSafeInteger(v) && v > 0;
// Absent transport is the historical HTTPS reference; 'mac_openssh' is explicit;
// anything else refuses. An SSH reference is only ever carried by the browser
// owner transport, never by a native HTTPS fetch.
const referenceShape = v => keys(v, ['reference_id', 'endpoint_origin', 'revision'])
  || keys(v, ['reference_id', 'endpoint_origin', 'revision', 'transport']) && v.transport === 'mac_openssh';
const RENEW_WINDOW = 120000;
// Renewal needs no input while a person can see the view. Two bounds stop it when no one is there, both easy to change:
// a hidden view keeps renewing for HIDDEN_GRACE after it was last visible (best effort: some browsers suspend hidden
// pages, and a view seen again reconnects by itself), and a visible view with no input for IDLE_CAP stops renewing
// until its next input. A hidden view renews only after the website confirms the account (confirmAccount), so a
// website sign-out in another tab still stops renewal while the view's own account check is paused.
export const HIDDEN_GRACE = 1800000, IDLE_CAP = 86400000;
const ENDED_NOTE = 'Your connection to this computer ended.'; // the view adds "Reconnecting…" or a Reconnect button
const WEBSITE_REFRESH_WINDOW = 20000, MIN_AUTO_REFRESH_LIFETIME = 40000;
const WEBSITE_READ_ONLY = 'website-read-only';
// The session that begins a sign-in must outlive its conversation, so renew first unless it covers
// 630 s (a ten-minute attempt's conversation) plus 15 s for admission.
const SIGNIN_LIFETIME = 645000;
function origin(v) {
  if (typeof v !== 'string' || v.length > 2048) return false;
  try { const u = new URL(v); return u.protocol === 'https:' && u.origin === v && !u.hostname.includes('*') && !u.username && !u.password; }
  catch { return false; }
}
function secret(v) {
  // Canonical32-byte base64url: the final character's unused two bits are zero.
  return typeof v === 'string' && v.length === 43 && SECRET.test(v)
    && 'AEIMQUYcgkosw048'.includes(v.at(-1));
}
const cursor = v => typeof v === 'string' && /^(0|[1-9][0-9]*)$/.test(v)
  && Number.isSafeInteger(Number(v));

// Each connected source owns its slots. Context is a read despite its POST
// carrier; lifecycle and write requests never enter this queue.
function finiteReadGate() {
  let active = 0;
  const queue = [];
  function drain() {
    while (active < 2 && queue.length) {
      const job = queue.shift();
      job.signal.removeEventListener('abort', job.abort);
      if (job.signal.aborted) { job.reject(new ReadRequestUnavailable()); continue; }
      active++;
      Promise.resolve().then(job.dispatch).then(job.resolve, job.reject).finally(() => {
        active--; drain();
      });
    }
  }
  return (dispatch, signal) => new Promise((resolve, reject) => {
    if (signal.aborted || queue.length >= 8) { reject(new ReadRequestUnavailable()); return; }
    const job = { dispatch, signal, resolve, reject, abort() {
      const index = queue.indexOf(job);
      if (index !== -1) queue.splice(index, 1);
      signal.removeEventListener('abort', job.abort);
      reject(new ReadRequestUnavailable());
    } };
    signal.addEventListener('abort', job.abort, { once: true });
    queue.push(job); drain();
  });
}

/** Trusted document/account boundary in; only a real host handshake admits reads.
 * No credentials, assertion data, global controls or actions are exported.
 */
export function createConnectedReadClient({ reference, documentContext, currentContext,
  obtainSessionAssertion, fetch = globalThis.fetch.bind(globalThis),
  documentOrigin = globalThis.location?.origin, requireReadOnly = false,
  monotonicNow = () => globalThis.performance.now(), wallNow = () => Date.now(),
  onContinuityChange = () => {}, confirmAccount = null,
  setTimeout = globalThis.setTimeout, clearTimeout = globalThis.clearTimeout } = {}) {
  const browserTransport = fetch.browserOwnerTransport === true;
  if (!referenceShape(reference) || reference.transport !== undefined && !browserTransport
      || !uuid(reference.reference_id)
      || !origin(reference.endpoint_origin) || !positive(reference.revision)
      || !keys(documentContext, ['issuer', 'operational_origin', 'subject', 'workspace_id', 'context_generation'])
      || !origin(documentContext.issuer) || !origin(documentContext.operational_origin)
      || documentOrigin !== documentContext.operational_origin
      || ![documentContext.subject, documentContext.workspace_id, documentContext.context_generation].every(uuid)
      || typeof currentContext !== 'function' || typeof obtainSessionAssertion !== 'function')
    throw new Error('A current authenticated Plane document and exact saved reference are required.');
  const ref = Object.freeze({ ...reference }), doc = Object.freeze({ ...documentContext });
  let token = null, pending = null, binding = null, hostUID = null, expires = 0;
  let epoch = 0, disposed = false, ended = false, busy = false, lastNow = null, expiryTimer = null;
  let changed = false; // ended because the account, workspace, saved computer or its binding changed
  let continuityTimer = null, visible = false, hiddenSince = null, lastInput = null, autoAttempted = false;
  { const created = monotonicNow(); if (Number.isFinite(created) && created >= 0) lastInput = created; } // never touched: renews up to IDLE_CAP
  let renewalUnknown = false, continuityPaused = false, actionRequests = 0;
  let renewing = false, disconnectRequested = false, reconnectRequired = false;
  // renewUnconfirmed: a renewal, or a status check of this session, got no answer, so the computer may already have
  // rotated this token away (the old row is deleted before its reply is sent). A refusal of that token then means a fresh
  // Connect, not a refusal of access.
  let accessRejected = false, connectIncomplete = false, renewUnconfirmed = false, connectFailedAt = null;
  // The session's end by the wall clock, beside the monotonic `expires`: the earlier of the two counts (see left()).
  let wallExpires = Infinity;
  let sessionMode = null, refreshFailure = null, autoRefreshEligible = false;
  const readOnly = () => requireReadOnly || sessionMode === WEBSITE_READ_ONLY;
  // While a sign-in conversation is admitted or live, no renewal may rotate the begin-time
  // bearer. ``renewalRun`` lets begin wait for a renewal already in flight.
  let signinAdmitting = false, signinLive = false, renewalPermit = false, renewalRun = null, signinRenewing = false;
  // signinHold: the begin {generation, attempt_id} that holds the session, when known; signinLost: that same begin
  // while its answer is lost, until the computer answers for it.
  let signinHold = null, signinLost = null;
  const signinHeld = () => signinAdmitting || signinLive;
  const trackRenewal = run => {
    const clear = () => { if (renewalRun === run) renewalRun = null; };
    renewalRun = run; run.then(clear, clear); return run;
  };
  const readFailures = new Map();
  const requests = new Set(), cursors = new Map();
  let setupOnly = false, setupSignedOut = false; const setupListeners = new Set();
  // While begin's own preflight renewal runs, snapshots say so, so the panel keeps its approved context.
  const renewalNote = signinRenewing => signinRenewing ? {signinRenewal:true} : {};
  const snapshot = () => setupOnly ? Object.freeze({...handle.snapshot(),state:"setup_only",epoch,remediation:"First-team setup only; dashboard reads are not admitted.",...renewalNote(signinRenewing)})
    : setupSignedOut ? Object.freeze({...handle.snapshot(),state:"signed_out",epoch}) : signinRenewing ? Object.freeze({...handle.snapshot(),...renewalNote(true)}) : readOnly() ? Object.freeze({...handle.snapshot(),readOnly:true}) : handle.snapshot();
  const notify = () => { for (const listener of setupListeners) { try { listener(snapshot()); } catch {} } };
  let owner, handle, actions = null, actionEpoch = 0, actionSourceChanged = () => {}, unsubscribe = () => {};
  function now() {
    const value = monotonicNow();
    if (!Number.isFinite(value) || value < 0 || (lastNow !== null && value < lastNow)) {
      stop('The browser clock is unavailable. Reopen Plane before continuing.', true);
      throw new Error('Connected reads unavailable.');
    }
    lastNow = value;
    return value;
  }
  function wipe() {
    token = null; pending = null; expires = 0; wallExpires = Infinity; renewalUnknown = false; setupOnly = false; setupSignedOut = false;
    signinLive = false; signinHold = signinLost = null; // expiry, disconnect, loss and disposal end the hold; the host attempt is retained
    clearTimeout(expiryTimer); expiryTimer = null;
    clearTimeout(continuityTimer); continuityTimer = null;
    for (const request of requests) request.abort();
  }
  function stop(note, permanent = false, identity = false) {
    epoch++; ended ||= permanent; changed ||= permanent && identity; wipe();
    if (permanent) { reconnectRequired = false; connectIncomplete = false; } // Presentation cannot override a terminal refusal.
    owner?.sessionControls.suspend(note); notify();
  }
  function contextMatches() {
    let c;
    try { c = currentContext(); } catch { return null; }
    if (c == null) return null;
    if (!keys(c, ['version', 'user', 'workspace', 'context_generation', 'references']) || c.version !== 2
        || !keys(c.user, ['id']) || !keys(c.workspace, ['id', 'name'])
        || c.user.id !== doc.subject || c.workspace.id !== doc.workspace_id
        || c.context_generation !== doc.context_generation || !Array.isArray(c.references) || c.references.length > MAX_SAVED_COMPUTERS) return false;
    const matches = c.references.filter(r => r?.reference_id === ref.reference_id);
    return matches.length === 1 && referenceShape(matches[0])
      && matches[0].endpoint_origin === ref.endpoint_origin && matches[0].revision === ref.revision
      && matches[0].transport === ref.transport;
  }
  const wallTime = () => { const value = wallNow(); return Number.isFinite(value) ? value : null; };
  // Time left on the session: the earlier of its monotonic and wall-clock ends, so a laptop woken from sleep (where some
  // browsers pause the monotonic clock) knows its session ended. The wall clock can only shorten it: moved back, it changes nothing.
  function left(time = now()) {
    const wall = wallTime();
    return Math.min(expires - time, wall === null ? Infinity : wallExpires - wall);
  }
  function valid(requireToken = false) {
    if (disposed || ended) return false;
    const matches = contextMatches();
    if (matches === null) {
      stop('Current authenticated workspace metadata is unavailable. Check it before signing in again.');
      return false;
    }
    if (!matches) {
      stop('The authenticated account, workspace or saved computer changed. Reopen Plane.', true, true);
      return false;
    }
    let time;
    try { time = now(); } catch { return false; }
    if (requireToken && (!token || left(time) <= 0)) {
      reconnectRequired ||= !!token && left(time) <= 0;
      // Ended by the wall clock while the monotonic clock still counts it: sign that token out, best effort, in case
      // the computer still counts it too.
      if (token && expires - time > 0) signOutDropped(token);
      stop(ENDED_NOTE);
      return false;
    }
    return true;
  }
  function signOutDropped(bearer) {
    try {
      void Promise.resolve(fetch(ref.endpoint_origin + '/api/owner/connected/logout', { method: 'POST', body: '{}',
        credentials: 'omit', cache: 'no-store', redirect: 'error',
        headers: { Authorization: 'Bearer ' + bearer, 'Content-Type': 'application/json', 'X-Claudlobby-Owner': '1' } }))
        .catch(() => {});
    } catch { /* best effort */ }
  }
  function armExpiry() {
    clearTimeout(expiryTimer);
    const gen = epoch;
    expiryTimer = setTimeout(() => {
      if (!disposed && gen === epoch) {
        reconnectRequired = true;
        stop(ENDED_NOTE);
      }
    }, Math.max(0, left()));
  }
  const renewWindow = () => readOnly() ? WEBSITE_REFRESH_WINDOW : RENEW_WINDOW;
  function continuity() {
    const remaining = token ? Math.max(0, left()) : 0;
    return Object.freeze({ warning: !!token && remaining <= renewWindow(),
      ...(readOnly() ? {refreshFailure} : {}),
      // An incomplete Connect needs a new explicit handshake, not a status probe.
      // Keep that recovery separate from known expiry and terminal refusals.
      connectRequired: connectIncomplete && !token && !ended && !accessRejected && handle.snapshot().state === 'unavailable',
      renewalUnknown, reconnectRequired, remainingSeconds: Math.ceil(remaining / 1000),
      // A renewal under way, before its outcome is recorded; and an end no Connect or check in this page can undo.
      renewing, ended, changed,
      // For a view's own reconnect: the computer refused this session (only an explicit Connect may try again), a Claude
      // sign-in holds the session, and where the last Connect stopped ('challenge': the computer was not reached).
      refused: accessRejected, held: signinHeld(), connectFailedAt,
      // The computer answered for another host or a release this page cannot verify (owner-api-client.js).
      mismatch: handle.mismatch?.() ?? null,
      // No input for IDLE_CAP: renewal stopped, and only the next input or a tab shown again reconnects it.
      idle: lastNow !== null && idle(lastNow) }); // the last good clock reading: presentation never stops the session
  }
  function continuityChanged() {
    try { onContinuityChange(); } catch { /* presentation cannot change admission */ }
  }
  function scheduleContinuity() {
    clearTimeout(continuityTimer); continuityTimer = null;
    if (disposed || ended || !token || continuityPaused || renewalUnknown) return;
    if (signinHeld()) { continuityChanged(); return; } // released sign-in calls scheduleContinuity again
    const remaining = left(), gen = epoch;
    const lead = renewWindow();
    if (remaining <= 0) return; // The existing expiry gate owns termination.
    if (readOnly() && !autoRefreshEligible) { continuityChanged(); return; }
    // Renews with no input while someone can see the view: ready (read-only too) and first-team setup sessions alike.
    const eligible = () => present() && !autoAttempted && !busy && !actionRequests
      && ['ready','setup_only'].includes(snapshot().state);
    if (remaining <= lead) {
      continuityChanged();
      if (!eligible()) return;
    }
    continuityTimer = setTimeout(() => {
      continuityTimer = null;
      if (disposed || gen !== epoch || !valid(true)) return;
      if (left() > lead) { scheduleContinuity(); return; }
      continuityChanged();
      if (signinHeld()) return; // never consumes the one automatic attempt
      if (eligible()) {
        autoAttempted = true;
        // Hidden, a host-local renewal waits for the website to confirm the account. A read-only refresh needs a fresh
        // website statement anyway. Not confirmed (signed out, changed, or unreachable): the session runs out.
        if (visible || readOnly() || typeof confirmAccount !== 'function') void renew();
        else void confirmThenRenew(gen);
      }
    }, Math.max(0, remaining - lead));
  }
  async function confirmThenRenew(gen) {
    let confirmed = false;
    try { confirmed = await confirmAccount() === true; } catch {}
    if (confirmed && !disposed && gen === epoch) void renew();
  }
  const idle = (time = now()) => lastInput !== null && time - lastInput > IDLE_CAP;
  // Visible now, or hidden for less than HIDDEN_GRACE; and some input within IDLE_CAP.
  function present() {
    const time = now();
    return !idle(time) && (visible || hiddenSince !== null && time - hiddenSince <= HIDDEN_GRACE);
  }
  function activity({ visible: isVisible, userInput = false }) {
    if (disposed || ended) return;
    let time;
    try { time = now(); } catch { return; }
    const shown = isVisible === true && hiddenSince !== null; // a tab switched back to: someone is here
    visible = isVisible === true;
    if (visible) hiddenSince = null; else hiddenSince ??= time;
    if (visible && (userInput || shown)) lastInput = time;
    // Timers may have slept with the laptop: a session past its end ends now, so the view can reconnect.
    if (token && left(time) <= 0) { valid(true); return; }
    scheduleContinuity();
  }
  function readRoute(url, streaming = false) {
    if (typeof url !== 'string' || !url.startsWith('/api/') || url.startsWith('//')) throw new Error();
    const u = new URL(url, ref.endpoint_origin);
    if (u.origin !== ref.endpoint_origin || u.hash || u.username || u.password) throw new Error();
    const suffix = u.pathname.slice(5);
    const fields = connectedReadFields(suffix);
    if (!fields || (streaming && suffix !== 'stream') || (!streaming && suffix === 'stream')) throw new Error();
    const names = [...u.searchParams.keys()];
    if (names.length !== new Set(names).size || names.some(k => !fields.includes(k))) throw new Error();
    if (suffix === 'stream' && u.searchParams.has('cursor') && !cursor(u.searchParams.get('cursor'))) throw new Error();
    return { url: ref.endpoint_origin + '/api/owner/connected/read/' + suffix + u.search, key: u.pathname + u.search };
  }
  async function boundedJSON(response, limit) {
    // A synthetic fetch used by tests may supply json(), but shipped Fetch uses
    // a bounded streaming body rather than an unbounded Response.json().
    if (!response.body?.getReader) {
      const data = await response.json();
      if (new TextEncoder().encode(JSON.stringify(data)).length > limit) throw new Error();
      return data;
    }
    const reader = response.body.getReader(), decoder = new TextDecoder('utf-8', { fatal: true });
    let text = '', bytes = 0;
    try {
      for (;;) {
        const chunk = await reader.read();
        if (chunk.done) break;
        bytes += chunk.value.byteLength;
        if (bytes > limit) throw new Error();
        text += decoder.decode(chunk.value, { stream: true });
      }
      return JSON.parse(text + decoder.decode());
    } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
  }
  async function http(path, { method = 'GET', body, signal, timeout = 15000, bearer = token,
    limit = 16384 } = {}) {
    const start = now(), wallStart = wallTime();
    const controller = new AbortController(), relay = () => controller.abort(signal?.reason);
    if (signal?.aborted) controller.abort();
    signal?.addEventListener('abort', relay, { once: true });
    requests.add(controller);
    const timer = setTimeout(() => controller.abort(new DOMException('Read request timed out.', 'TimeoutError')), timeout), gen = epoch;
    try {
      const response = await fetch(path, { method, credentials: 'omit', cache: 'no-store', redirect: 'error',
        signal: controller.signal, headers: { ...(bearer ? { Authorization: 'Bearer ' + bearer } : {}),
          ...(body !== undefined ? { 'Content-Type': 'application/json', 'X-Claudlobby-Owner': '1' } : {}) },
        ...(body !== undefined ? { body: JSON.stringify(body) } : {}) });
      let data;
      if (response.status !== 204) {
        try { data = await boundedJSON(response, limit); }
        catch { if (response.status === 403) data = { state: 'denied' }; else throw new Error(); }
      }
      if (controller.signal.aborted || disposed || gen !== epoch || (bearer && bearer !== token) || !valid()) throw new Error();
      if ([401,403].includes(response.status) && /\/connected\/(challenge|issue|status|renew)$/.test(path)) {
        // A session past its end, or our own renewal whose answer was lost (the computer may have rotated this token
        // away), needs a fresh Connect. Refusals at challenge or issue, and any other refusal, stay final.
        if (/\/(status|renew)$/.test(path) && (renewUnconfirmed || !!bearer && left() <= 0)) reconnectRequired = true;
        else accessRejected = true;
      }
      return { status: response.status, data, start, wallStart };
    } catch (error) {
      if (controller.signal.reason?.name === 'TimeoutError') {
        const failure = new Error('Read request timed out.'); failure.readTimedOut = true; throw failure;
      }
      throw error;
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener('abort', relay);
      requests.delete(controller);
    }
  }
  function admission(data, start, needsToken, wallStart = null) {
    const setup = data?.state === 'setup_only';
    const mode = data?.session_mode;
    const connector = mode === WEBSITE_READ_ONLY;
    const fields = ['version', 'state', 'expires_in', setup ? 'setup_profile' : 'read_profile', 'session_context',
      ...(needsToken ? ['token'] : []), ...(connector ? ['session_mode'] : [])];
    const c = data?.session_context;
    if (!keys(data, fields) || data.version !== 1 || !['ready','setup_only'].includes(data.state)
        || connector && setup || requireReadOnly && !connector || sessionMode !== null && (mode ?? 'native') !== sessionMode
        || !Number.isSafeInteger(data.expires_in) || data.expires_in <= 0 || data.expires_in > (connector ? 120 : 900)
        || !keys(c, ['issuer', 'subject', 'workspace_id', 'binding_revision', 'binding_generation', 'operational_origin'])
        || c.issuer !== doc.issuer || c.subject !== doc.subject || c.workspace_id !== doc.workspace_id
        || c.operational_origin !== doc.operational_origin || c.binding_revision !== binding?.binding_revision
        || c.binding_generation !== binding?.binding_generation
        || (!setup && data.read_profile?.host_uid !== hostUID)
        || (needsToken && !secret(data.token)) || !valid() || start + data.expires_in * 1000 <= now()) {
      stop('Connected session compatibility or bound identity could not be verified. Reopen Plane.', true);
      throw new Error();
    }
    if (setup && (!keys(data.setup_profile,['version','profile','host_uid']) || data.setup_profile.version !== 2
        || data.setup_profile.profile !== 'first-team-setup-v2' || data.setup_profile.host_uid !== hostUID)) {
      stop('This computer has an incompatible setup profile. Update local setup before connecting again.', true);
      throw new Error();
    }
    // The single canonical owner checker still validates and pins read_profile.
    // Both ends count from the request's start, so a slow answer never lengthens the session.
    pending = { data, token: needsToken ? data.token : token, expires: start + data.expires_in * 1000,
      wallExpires: wallStart === null ? Infinity : wallStart + data.expires_in * 1000, setup, mode: mode ?? 'native' };
    return data;
  }
  function commitSetup() {
    if (!pending?.setup || !valid()) throw new Error();
    if (token !== pending.token) autoAttempted = false; // one automatic attempt per token, as onReadAdmitted
    sessionMode = pending.mode; token = pending.token; expires = pending.expires; wallExpires = pending.wallExpires;
    pending = null; setupOnly = true; renewUnconfirmed = false; armExpiry(); notify(); scheduleContinuity();
  }
  async function carrier(url, options) {
    // A read-only probe cannot expire/abort an explicit sign-in before issue.
    // The pending issued response still goes through the canonical checker.
    if (url === '/api/owner/status' && busy && !token && !pending) throw new Error();
    if (!valid()) throw new Error();
    if (url === '/api/owner/status' && pending) return { status: 200, json: async () => pending.data };
    const action = { '/api/owner/status': 'status', '/api/owner/renew': 'renew', '/api/owner/logout': 'logout' }[url];
    if (action) {
      // No session has expired before the first admitted host challenge.
      // Retained binding/uncertain issuance still follows normal expiry handling.
      if ((action === 'status' && !token && !binding) || !valid(true)) return { status: 403, json: async () => ({ state: 'denied' }) };
      if (action === 'renew' && (readOnly() || signinHeld() && !renewalPermit)) throw new Error(); // last line of defence
      const result = await http(ref.endpoint_origin + '/api/owner/connected/' + action,
        { method: action === 'status' ? 'GET' : 'POST', ...(action !== 'status' ? { body: {} } : {}), signal: options.signal });
      if (result.status === 200 && action !== 'logout') admission(result.data, result.start, action === 'renew', result.wallStart);
      if (result.status === 200 && action === 'logout'
          && (!keys(result.data, ['version', 'state']) || result.data.version !== 1 || result.data.state !== 'signed_out')) throw new Error();
      return { status: result.status, json: async () => result.data };
    }
    if (!valid(true)) throw new Error();
    const actionPath = /^\/api\/owner\/actions\/(context|prepare|send|receipt|mission-(?:read|preview|recompose|status))$/.exec(url);
    if (actionPath) {
      if (readOnly()) return { status: 403, json: async () => ({ state: 'denied' }) };
      if (options.method !== 'POST') throw new Error();
      actionRequests++;
      try {
        const result = await http(ref.endpoint_origin + '/api/owner/connected/actions/' + actionPath[1],
          {method:'POST',body:JSON.parse(options.body),signal:options.signal,timeout:['send','mission-recompose'].includes(actionPath[1]) ? 45000 : 15000,limit:actionResponseLimit(actionPath[1])});
        return {status:result.status,json:async () => result.data};
      } finally { actionRequests--; scheduleContinuity(); }
    }
    const route = readRoute(url), dispatchedToken = token;
    const replacing = () => readOnly() && (renewing || dispatchedToken !== token);
    const unsettled = () => ({status:409, json:async () => ({state:'unavailable'})});
    try {
      const result = await http(route.url, { signal: options.signal, limit: 8 * 1024 * 1024 });
      // The host may already have retired the predecessor while its successor
      // is still in flight. A predecessor failure cannot check or pause the new session.
      if (result.status !== 200 && replacing()) return unsettled();
      readFailures.delete(url);
      return { status: result.status, json: async () => result.data };
    } catch (error) {
      if (replacing()) return unsettled();
      readFailures.set(url, error.readTimedOut === true ? 'timed_out' : 'unavailable');
      throw new ReadRequestUnavailable();
    }
  }

  class FetchStream {
    constructor(url) {
      this.listeners = new Map(); this.closed = false; this.controller = null;
      this.live = () => false;
      this.onopen = null; this.onmessage = null; this.onerror = null;
      this.done = this.run(url);
    }
    addEventListener(name, fn) {
      if (!this.listeners.has(name)) this.listeners.set(name, new Set());
      this.listeners.get(name).add(fn);
    }
    close() { this.closed = true; this.controller?.abort(); }
    emit(name, event, delivered = () => {}) {
      if (!this.live(name === 'error')) return false;
      delivered(); // Commit only this admitted frame, before consumer callbacks.
      this['on' + name]?.(event);
      for (const fn of this.listeners.get(name) || []) {
        if (!this.live()) break;
        fn(event);
      }
      return true;
    }
    async run(url, ticketRotation = false) {
      let reader, replaceTicket = false;
      try {
        if (!valid(true)) throw new Error();
        const route = readRoute(url, true), gen = epoch, controller = new AbortController();
        this.controller = controller; requests.add(controller);
        this.live = (allowAborted = false) => !this.closed && (allowAborted || !controller.signal.aborted) && gen === epoch
          && handle.snapshot().state === 'ready' && valid(true);
        const timer = setTimeout(() => controller.abort(), 15000);
        const resumeCursor = cursors.get(route.key);
        let response;
        try {
          response = await fetch(route.url, { method: 'GET', credentials: 'omit', cache: 'no-store', redirect: 'error',
            signal: controller.signal, headers: { Authorization: 'Bearer ' + token,
              ...(resumeCursor !== undefined ? { 'Last-Event-ID': resumeCursor } : {}) } });
        } finally { clearTimeout(timer); }
        if (!this.live()
            || response.status !== 200 || !/^text\/event-stream(?:;|$)/i.test(response.headers.get('content-type') || '')
            || !response.body?.getReader) throw new Error();
        reader = response.body.getReader();
        const openedAt = requireReadOnly ? now() : 0;
        if (!ticketRotation || resumeCursor === undefined) this.emit('open', { type: 'open', resumedFromCursor: resumeCursor !== undefined });
        const decoder = new TextDecoder('utf-8', { fatal: true });
        let buffer = '', data = [], event = 'message', id = null, size = 0;
        const line = text => {
          size += new TextEncoder().encode(text).length;
          if (size > 8 * 1024 * 1024) throw new Error();
          if (!text) {
            if (data.length) this.emit(event, { type: event, data: data.join('\n'), lastEventId: id ?? cursors.get(route.key) ?? '' },
              () => {
                if (id !== null) cursors.set(route.key, id);
                if (event === 'source') {
                  try { if (['absent','unreadable'].includes(JSON.parse(data.join('\n')).state)) { actionEpoch++; actions?.invalidate(); actionSourceChanged(); } } catch {}
                }
              });
            else if (id !== null && this.live()) cursors.set(route.key, id);
            data = []; event = 'message'; id = null; size = 0;
            return;
          }
          if (text.startsWith(':')) return; // canonical ping, no new recovery loop
          const colon = text.indexOf(':'), field = colon < 0 ? text : text.slice(0, colon);
          let value = colon < 0 ? '' : text.slice(colon + 1); if (value.startsWith(' ')) value = value.slice(1);
          if (field === 'data') data.push(value);
          else if (field === 'id') { if (!cursor(value)) throw new Error(); id = value; }
          else if (field === 'event') { if (!['message', 'source'].includes(value)) throw new Error(); event = value; }
          else if (field === 'retry' && (!cursor(value) || Number(value) > 60000)) throw new Error();
        };
        const lines = final => {
          while (this.live()) {
            const match = /[\r\n]/.exec(buffer); if (!match) break;
            const index = match.index;
            if (!final && buffer[index] === '\r' && index === buffer.length - 1) break;
            const width = buffer[index] === '\r' && buffer[index + 1] === '\n' ? 2 : 1;
            line(buffer.slice(0, index)); buffer = buffer.slice(index + width);
          }
        };
        while (this.live()) {
          const chunk = await reader.read();
          if (!this.live()) return;
          if (chunk.done) {
            buffer += decoder.decode(); lines(true); // never dispatch an incomplete frame
            // Entry tickets end the gateway stream after at most 30 seconds.
            // A clean late EOF can continue at the last fully delivered ID.
            replaceTicket = requireReadOnly && this.live() && now() - openedAt >= 20000;
            break;
          }
          if (chunk.value.byteLength > 8 * 1024 * 1024) throw new Error();
          buffer += decoder.decode(chunk.value, { stream: true });
          if (buffer.length > 8 * 1024 * 1024) throw new Error();
          lines(false);
        }
        if (!replaceTicket && !this.closed && gen === epoch) throw new Error();
      } catch {
        // A successful replacement closes this stream and opens another with
        // its last cursor. Let that finish before treating EOF as an outage.
        if (readOnly() && renewing) await renewalRun?.catch(() => {});
        if (!this.closed && !disposed) this.emit('error', { type: 'error' });
      } finally {
        await reader?.cancel().catch(() => {}); reader?.releaseLock();
        if (this.controller) requests.delete(this.controller);
      }
      if (replaceTicket && this.live()) this.done = this.run(url, true);
    }
  }

  owner = createOwnerTransport({ fetch: carrier, EventSource: FetchStream,
    monotonicNow, setTimeout, clearTimeout, requestTimeout: 15000, actionTimeout:15000,
    readGate: finiteReadGate(),
    verifyReadFailures: true, onAccessEnded: () => {},
    onActionPause:(scope,kind,recipient) => actions?.pause(scope,kind,recipient),
    onDispose() {
      disposed = true; epoch++; wipe(); actions?.invalidate(); cursors.clear(); binding = null; unsubscribe();
    },
    onReadAdmitted() {
      if (!pending || !valid()) throw new Error();
      if (token !== pending.token) {
        autoAttempted = false; refreshFailure = null;
        autoRefreshEligible = pending.data.expires_in * 1000 >= MIN_AUTO_REFRESH_LIFETIME;
      }
      sessionMode = pending.mode;
      token = pending.token; expires = pending.expires; wallExpires = pending.wallExpires; pending = null;
      connectIncomplete = false; renewUnconfirmed = false; armExpiry();
      // A rotating token is retained only long enough to sign it out. Do not
      // publish a ready session after an explicit disconnect during renewal.
      if (disconnectRequested) throw new Error('Disconnect requested.');
      scheduleContinuity();
    } });
  handle = owner.readHandle();
  unsubscribe = handle.subscribe(state => {
    if (['denied', 'signed_out'].includes(state.state)) { epoch++; wipe(); }
    else if (state.state === 'unavailable') pending = null;
    if (state.state === 'ready') scheduleContinuity();
    notify();
  });
  async function issueSession(gen, phase, refresh = false) {
    const result = await http(ref.endpoint_origin + '/api/owner/connected/challenge', { method: 'POST', body: {}, bearer: null });
    const c = result.data;
    if (result.status !== 202 || !keys(c, ['version', 'state', 'nonce', 'issuer', 'host_uid', 'operational_origin',
        'binding_revision', 'binding_generation', 'expires_at']) || c.version !== 1 || c.state !== 'awaiting_session_assertion'
        || !secret(c.nonce) || c.issuer !== doc.issuer || c.operational_origin !== doc.operational_origin
        || !host(c.host_uid) || !positive(c.binding_revision) || !uuid(c.binding_generation) || !positive(c.expires_at)) throw new Error();
    // A well-formed challenge from another computer or binding at this address is final, as it is at admission:
    // this page stays bound to what it first reached, so another Connect here cannot reach that again.
    if ((hostUID !== null && hostUID !== c.host_uid)
        || (binding && (binding.binding_revision !== c.binding_revision || binding.binding_generation !== c.binding_generation))) {
      stop('Connected session compatibility or bound identity could not be verified. Reopen Plane.', true, true);
      throw new Error();
    }
    hostUID = c.host_uid;
    binding = { binding_revision: c.binding_revision, binding_generation: c.binding_generation };
    phase('assertion');
    const signing = new AbortController(); requests.add(signing);
    const timer = setTimeout(() => signing.abort(), 15000);
    let evidence;
    try {
      evidence = await Promise.race([
        obtainSessionAssertion({ workspace_id: doc.workspace_id, host_uid: hostUID, nonce: c.nonce,
          operational_origin: doc.operational_origin, ...binding, reference_id: ref.reference_id,
          expected_context_generation: doc.context_generation }, { signal: signing.signal }),
        new Promise((_, reject) => signing.signal.addEventListener('abort', () => reject(new Error()), { once: true })),
      ]);
    } finally { clearTimeout(timer); requests.delete(signing); }
    if (disposed || gen !== epoch || !valid(refresh) || !keys(evidence, ['version', 'assertion', 'expires_at'])
        || evidence.version !== 1 || typeof evidence.assertion !== 'string' || evidence.assertion.length > 8192
        || !/^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(evidence.assertion)
        || !positive(evidence.expires_at)) throw new Error();
    phase('issue');
    const issued = await http(ref.endpoint_origin + '/api/owner/connected/issue', { method: 'POST',
      body: { nonce: c.nonce, assertion: evidence.assertion, ...(refresh ? {replace_token:token} : {}) },
      bearer: null, timeout: 35000 });
    if (issued.status !== 200 || disposed || gen !== epoch || refresh && !valid(true)) throw new Error();
    admission(issued.data, issued.start, true, issued.wallStart);
  }
  async function connect() {
    if (disposed || ended || busy || !valid()) return false;
    busy = true; disconnectRequested = false; continuityPaused = false; renewalUnknown = false; autoAttempted = false; reconnectRequired = false;
    accessRejected = false; connectIncomplete = false; refreshFailure = null; renewUnconfirmed = false; connectFailedAt = null;
    stop('Signing in to the selected computer…');
    const gen = epoch;
    let stage = 'challenge';
    try {
      await issueSession(gen, phase => { stage = phase; });
      if (pending.setup) commitSetup();
      else await handle.start(); // Only a real read profile reaches the canonical checker.
      return ['ready','setup_only'].includes(snapshot().state);
    } catch {
      if (!disposed && gen === epoch) {
        connectIncomplete = !ended && !accessRejected;
        connectFailedAt = connectIncomplete ? stage : null;
        if (stage === 'challenge') {
          const next = browserTransport
            ? 'Check the browser connection in setup, then choose Connect to try again.'
            : 'If your workspace offers “Choose a computer in browser setup”, use it to connect through this browser. For local access, open Connection options and first-time setup, choose Set up computer access if approval is needed, then choose Connect.';
          stop(`Couldn’t connect to this computer. No session was requested. ${next}`);
        } else {
          stop(stage === 'assertion'
            ? 'Website access check did not complete. No session issue was sent. Check your account, then choose Connect explicitly.'
            : 'Sign-in did not complete after requesting a session. Its host outcome is unknown; choose Connect again explicitly.');
        }
      }
      return false;
    } finally { busy = false; scheduleContinuity(); }
  }
  async function renew(internal = false) {
    if (!internal && signinHeld()) { continuityChanged(); return false; }
    // A redundant request while a call holds the session is refused here, so it can never
    // replace the promise of the renewal actually in flight (begin waits on that one).
    if (busy) return false;
    return trackRenewal(readOnly() ? refreshWebsiteSession() : renewOnce(internal));
  }
  // A Disconnect asked for during a renewal signs out whatever token that renewal left.
  async function settleRenewal() {
    busy = false; renewing = false;
    if (disconnectRequested) await logout();
    else { continuityChanged(); scheduleContinuity(); }
  }
  async function refreshWebsiteSession() {
    if (handle.snapshot().state !== 'ready' || !valid(true)) return false;
    busy = true; renewing = true; autoAttempted = true;
    const gen = epoch;
    let stage = 'challenge';
    try {
      await issueSession(gen, phase => { stage = phase; }, true);
      if (!owner.sessionControls.refresh(pending.data)) throw new Error();
      return true;
    } catch {
      if (!disposed && gen === epoch) {
        pending = null;
        if (accessRejected) stop('This computer refused the website access check. Choose Connect to check again.');
        // Once the replacing issue was sent, the computer may already have deleted the token this view holds: never
        // offer it again (Keep connected would be refused). The session runs out, or a refusal of it means reconnect.
        else if (stage === 'issue') { renewUnconfirmed = true; renewalUnknown = true; }
        else refreshFailure = 'Couldn’t extend this connection. Choose Keep connected.';
      }
      return false;
    } finally { await settleRenewal(); }
  }
  async function renewOnce(internal) {
    if (setupOnly) return lifecycle('renew', internal);
    if (busy || !valid(true)) return false;
    busy = true; renewing = true;
    try {
      await owner.sessionControls.renew();
      // Unknown only when no answer settled it: a refusal the computer confirmed (denied) is a known outcome.
      const state = handle.snapshot().state;
      renewalUnknown = state === 'unavailable';
      if (renewalUnknown && !accessRejected) renewUnconfirmed = true;
      return state === 'ready';
    } finally { await settleRenewal(); }
  }
  async function check() {
    if (readOnly() && renewing) return;
    if (setupOnly) return lifecycle('status');
    await handle.start();
    if (handle.snapshot().state === 'ready') {
      renewalUnknown = false; continuityPaused = false; if (!readOnly()) autoAttempted = false;
      scheduleContinuity(); continuityChanged();
    }
  }
  async function logout() {
    // Asked for first, so a first-team renewal or check in flight signs out what it leaves (lifecycle) and nothing renews.
    disconnectRequested = true; continuityPaused = true; renewUnconfirmed = false;
    clearTimeout(continuityTimer); continuityTimer = null;
    if (setupOnly) return lifecycle('logout');
    if (renewing) return; // The renewal completion signs out its rotated token.
    if (busy) { stop('Disconnected. Choose Connect again to return.'); return; }
    if (!valid(true)) return;
    busy = true;
    try { await owner.sessionControls.logout(); }
    finally {
      busy = false;
      if (handle.snapshot().state !== 'signed_out')
        stop('Disconnected in this view. Host sign-out was not confirmed. Choose Connect again to return.');
    }
  }
  async function lifecycle(action, internal = false) {
    if (!setupOnly && action === 'status') return handle.start();
    if (action === 'renew' && !internal && signinHeld()) { continuityChanged(); return false; }
    if (busy || !valid(true)) return false;
    // A first-team renewal is under way like any other: a lapse the view sees meanwhile waits for its end.
    busy = true; renewing = action === 'renew';
    try {
      if (!setupOnly) return await (action === 'renew' ? owner.sessionControls.renew() : owner.sessionControls.logout());
      const result = await http(ref.endpoint_origin + '/api/owner/connected/' + action,
        {method:action === 'status' ? 'GET' : 'POST',...(action === 'status' ? {} : {body:{}})});
      if (result.status !== 200) { lifecycleEnded(action, 'Connection could not be confirmed. Check again explicitly.'); return false; }
      if (action === 'logout') {
        if (!keys(result.data,['version','state']) || result.data.version !== 1 || result.data.state !== 'signed_out') throw new Error();
        stop('Disconnected. Connect again explicitly.');
        setupSignedOut = true; notify(); return true;
      }
      admission(result.data,result.start,action === 'renew',result.wallStart);
      if (pending.setup) commitSetup();
      else { setupOnly = false; await handle.start(); notify(); }
      return ['ready','setup_only'].includes(snapshot().state);
    } catch { lifecycleEnded(action, 'Connection outcome unknown. Check again explicitly.'); return false; }
    finally {
      busy = false; renewing = false;
      // A Disconnect asked for while this call held the session signs out whatever session it left.
      if (disconnectRequested && action !== 'logout') {
        if (token) await logout();
        else { reconnectRequired = false; stop('Disconnected. Choose Connect again to return.'); }
      } else if (action === 'renew') continuityChanged(); // the renewal's end, as settleRenewal reports it
    }
  }
  // A first-team session keeps no token through a failed renewal, so only a fresh Connect can continue it: a renewal
  // that got no answer, or one answered without a refusal, ends the connection; a refusal stays a refusal.
  function lifecycleEnded(action, note) {
    if (action === 'renew' && !ended && !accessRejected) { reconnectRequired = true; stop(ENDED_NOTE); }
    else stop(note);
  }
  // A begin refused before it was sent (at most a check of the held attempt went first): the caller may keep
  // following the attempt it had.
  const notStarted = message => Object.assign(new Error(message), {code: 'signin_not_started'});
  // A completed refusal is the computer's answer; a lost or unknown answer proves nothing.
  const refused = error => [400, 401, 403, 409].includes(error?.status);
  // The endings a status can name (core's _TERMINAL, provider_signin.py: unknown too, as after a restart mid-sign-in);
  // starting and waiting are live.
  const SIGNIN_ENDED = ['connected', 'needs_attention', 'cancelled', 'unknown'];
  const releaseSignin = () => { signinLive = false; signinHold = signinLost = null; scheduleContinuity(); };
  // `hold` still holds the session, in the epoch `at`; and whether an answer names that attempt under its approval.
  const holding = (hold, at) => signinLive && !!hold && hold === signinHold && at === epoch;
  const names = (value, hold) => !!hold && !!value && typeof value === 'object'
    && value.attempt_id === hold.attempt_id && value.generation === hold.generation;
  async function signinBegin(input) {
    if (readOnly()) throw notStarted('This connection allows workspace reads only.');
    if (signinAdmitting || signinLive && !signinHold || disposed || ended) throw notStarted('A Claude sign-in is already open.');
    signinAdmitting = true; // from here no renewal path can start
    try {
      // A hold never refuses a begin without asking the computer once about the held attempt (checkHold), so two
      // begins are never in flight for a live attempt and no hold outlives its attempt.
      if (signinLive) {
        await checkHold();
        if (signinLive) throw notStarted('A Claude sign-in is already open.');
      }
      if (renewalRun) await renewalRun.catch(() => {});
      if (!valid(true)) throw notStarted('Sign-in was not started. Connect again first.');
      if (left() < SIGNIN_LIFETIME) {
        // Not enough session left for the whole attempt: renew once, now, before begin.
        renewalPermit = true; signinRenewing = true;
        let renewed = false;
        try { renewed = (await renew(true)) === true; }
        catch { renewed = false; } finally { renewalPermit = false; signinRenewing = false; }
        if (!renewed || !valid(true) || left() < SIGNIN_LIFETIME)
          throw notStarted('Sign-in was not started. The session could not be renewed first.');
      }
      signinLive = true; // live from the moment begin is sent; an unknown outcome keeps it held
      signinHold = uuid(input?.generation) && uuid(input?.attempt_id)
        ? Object.freeze({generation: input.generation, attempt_id: input.attempt_id}) : null;
      signinLost = null;
      const epochAtBegin = epoch;
      try { return settleSignin(await setupRequest('signin-begin', input)); }
      catch (error) {
        // A completed refusal means no attempt was admitted. A lost or unknown answer keeps the hold, and its attempt.
        if (epochAtBegin === epoch && refused(error)) releaseSignin();
        else if (epochAtBegin === epoch && signinLive) signinLost = signinHold;
        throw error;
      }
    } finally { signinAdmitting = false; }
  }
  // The one check a begin makes while a hold stands: a status of the held attempt, with its own attempt and approval.
  // An ending (unknown too: interrupted by a restart), or a refused check, frees the hold; a live answer (starting or
  // waiting), an answer for something else, or no answer keeps it.
  async function checkHold() {
    const hold = signinHold, at = epoch;
    let result;
    try { result = await setupRequest('signin-status', hold); }
    catch (error) { if (refused(error) && holding(hold, at)) releaseSignin(); return; }
    if (!holding(hold, at) || !names(result, hold)) return;
    if (SIGNIN_ENDED.includes(result.state)) releaseSignin();
    else signinLost = null;
  }
  function settleSignin(result) {
    // Only a delivered body naming an ending (unknown included) releases the hold; the transport
    // releases that body only after its own drain. Anything else leaves it held.
    if (signinLive && result && typeof result === 'object' && SIGNIN_ENDED.includes(result.state)) releaseSignin();
    else if (signinLive && names(result, signinHold)) signinLost = null; // that begin reached the computer
    return result;
  }
  // Status, code or cancel. The computer refusing a check or cancel of the attempt of a begin whose answer was lost
  // refused that check, which also stops this browser following that attempt: nothing is left to hold the session for.
  function signinCall(operation, input) {
    const lost = signinLost, at = epoch;
    return setupRequest('signin-' + operation, input).then(settleSignin, error => {
      if (lost && lost === signinLost && at === epoch && ['status', 'cancel'].includes(operation) && refused(error)
        && names(input, lost)) releaseSignin();
      throw error;
    });
  }
  // A parts read sent while `hold` held the session frees that hold when it names the attempt, under its approval, as
  // ended: core names this approval's current attempt (provider.signin, owner_setup.py) and reads it ended only once it
  // is terminal or its sign-in lease is free, so no worker runs it. Or when Claude is linked: core then leaves
  // provider.signin out and refuses every begin while a credential is saved, and the worker that saved it never admits
  // another. A read naming no attempt, or another, frees nothing.
  function readFrees(value, hold) {
    const provider = value?.version === 1 ? value.provider : null;
    if (!provider || typeof provider !== 'object') return false;
    return provider.signin?.phase === 'ended' && names(provider.signin, hold) || provider.state === 'linked';
  }
  // The parts read.
  function setupState() {
    const hold = signinHold, at = epoch;
    return setupRequest('state', {}).then(value => {
      if (holding(hold, at) && readFrees(value, hold)) releaseSignin();
      return value;
    });
  }
  // limit and timeout: only the starter team's instructions read sets them (setupInstructions below).
  async function setupRequest(operation, input, {limit = 131072, timeout} = {}) {
    if (readOnly()) throw Object.assign(new Error('This connection allows workspace reads only.'), {status:403});
    if (!valid(true)) throw new Error('Setup outcome unknown. Check the original update receipt.');
    // Preview waits 95 s: the listener gives it 90 (owner_setup_http.py), and this side must never give up first.
    // Like an action, a setup call in flight holds automatic renewal: a rotated bearer would discard its answer.
    actionRequests++;
    let result;
    try {
      result = await http(ref.endpoint_origin + '/api/owner/connected/setup/' + operation,
        {method:'POST',body:input,timeout:timeout ?? (operation === 'launch' ? 45000 : operation === 'preview' ? 95000 : 15000),limit});
    } finally { actionRequests--; scheduleContinuity(); }
    if (result.status !== 200) {
      const error = new Error('Setup unavailable or refused. A lost launch must be inspected, never repeated.');
      error.status = result.status; throw error;
    }
    return result.data;
  }
  function dispose() {
    if (disposed) return;
    handle.dispose(); setupListeners.clear();
  }
  return Object.freeze({ connect, start: () => setupOnly ? lifecycle('status') : handle.start(), check, activity, continuity,
    renew, logout,
    setupContext: () => setupRequest('context',{}), setupState, setupPreview: input => setupRequest('preview',input),
    // The starter team the website will start, before Claude and before Launch (owner_setup.py SetupEngine.team), and
    // one bot's full instructions. Reads only. The instructions answer has its own 512 KiB bound and 45 s wait on every
    // hop (core caps its serialized body at 256 KiB); every other setup answer keeps 128 KiB.
    setupTeam: () => setupRequest('team',{},{limit:32768}),
    // The team's waiting requests (team_answer.py waiting): at most 20 rows, session only. Reads only.
    setupRequests: () => setupRequest('requests',{}),
    // Each team's projects, each bot's copy and the repositories on the computer (projects_read.py): session only. Reads only.
    setupProjects: () => setupRequest('projects',{}),
    setupInstructions: bot => setupRequest('instructions',{bot},{limit:524288,timeout:45000}),
    setupLaunch: input => setupRequest('launch',input), setupReceipt: input => setupRequest('receipt',input),
    setupSignin: (operation,input) => {
      if (!['begin','status','code','cancel'].includes(operation)) throw new Error('Unsupported sign-in action');
      return operation === 'begin' ? signinBegin(input) : signinCall(operation,input);
    },
    createActions({key,onPause,onSourceChange = () => {}} = {}) {
      if (disposed || actions) throw new Error('The selected source action interface is unavailable.');
      actionSourceChanged = onSourceChange;
      actions = createSourceActionInterface({key,owner,snapshot:handle.snapshot,
        stamp:() => `${epoch}:${actionEpoch}:${handle.snapshot().epoch}`,onPause});
      return actions;
    },
    // Presentation only: the original read handle remains the admission owner.
    connectionState() {
      if (setupOnly) return 'setup_only';
      const state = snapshot().state;
      if (state === 'ready') return 'ready';
      if (accessRejected) return 'denied';
      if (reconnectRequired && state === 'denied') return 'unavailable'; // our own lost renewal, not a refusal
      if (state === 'signed_out') return 'disconnected';
      return state === 'denied' && !binding ? 'not_connected' : state;
    },
    readFailure: url => readFailures.get(url),
    dispose, readHandle: handle, snapshot, subscribe(listener) { setupListeners.add(listener); return () => setupListeners.delete(listener); } });
}
