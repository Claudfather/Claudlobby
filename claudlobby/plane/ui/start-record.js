// Starting a team or linking Claude is saved before it is sent, so a closed tab can pick it up, and a second start is
// refused. This is that rule and nothing else: no page, no words for a screen, no calls. The caller gives it storage and a
// clock, sends what it hands out, and gives it the computer's answers.
//
// What is saved: identifiers only. Never a sign-in code, link or token, a goal, a plan or an approval.
//   <key>         the team request {version, pending, conflicts, legacy}
//   <key>:launch  a note that the computer took that request's Launch
//   <key>:claude  the one Claude sign-in attempt this browser follows
// When: before the identifiers are handed out. launch() and start() return them only once the save succeeded, so a caller
// has nothing to send until then. A Preview is the exception: the computer makes its identifiers, so they are saved from
// its answer (prepared), and one whose answer was lost is found by asking the computer again.
// What a returning page does: it follows what was kept, by asking the computer about those same identifiers. It never
// launches from the record alone, and never replaces a sign-in the computer has not said may be tried again.
// Why a second start is refused: previewRefusal, launchRefusal and startRefusal each name the reason, or null. A page
// offers Preview, Launch or sign-in only where that is null, and otherwise a check of what it kept (pending, attempt).
// An approval read is given in this order: the sign-in's setAside(approval), its answer(approval.signin_attempt) if there is
// one, follow(approval), then offer() with the plan, if it shows one. A read refused on the way changes nothing after it.
// One call at a time: these records cannot tell that an answer is old. While a start or sign-in call is open send no other,
// and drop the answer to an approval read sent before preview(), launch() or start(), or to any call sent before the
// connection changed (which also ends Launch: dropPlan). An old read used here could offer the same start again.
// Storage is read once, when a record is made. A page already open learns of another tab's start from the computer. It
// refuses a second Preview or sign-in, and answers a repeated Launch of the same request with how that launch stands: it
// takes effect once, so that answer does not say which tab started it.
export const uuid = value => typeof value === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(value);
const keys = (value, fields) => value && typeof value === 'object' && !Array.isArray(value)
  && Object.keys(value).sort().join() === [...fields].sort().join();
export const revision = value => typeof value === 'string' && /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(value);
const fingerprint = value => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);
const bindingFields = ['generation','request_id','config_fingerprint','source_revision'];
// A team request: the four identifiers a Launch is sent and followed by.
export const request = value => keys(value,bindingFields) && uuid(value.generation) && uuid(value.request_id)
  && fingerprint(value.config_fingerprint) && revision(value.source_revision);
// One kept by an older, sealed setup. It cannot be launched or followed here, only shown.
const historical = value => keys(value,['generation','plan_id','request_id']) && uuid(value.generation)
  && uuid(value.request_id) && typeof value.plan_id === 'string' && /^p-[0-9a-f]{64}$/.test(value.plan_id);
export const same = (left,right) => bindingFields.every(key => left?.[key] === right?.[key]);
export const binding = value => Object.freeze(Object.fromEntries(bindingFields.map(key => [key,value[key]])));
export const continuation = value => value === undefined || typeof value === 'string' && value.length > 0
  && value.length <= 16384 && !/[\x00-\x1f\x7f]/.test(value);
// The computer's own no. Any other failure is a lost or unknown answer, which proves nothing.
export const refusal = error => [400,401,403,409].includes(error?.status);
const phases = ['unknown','prepare','quiesce','git','environment','publish','migrate','commit','restore','done'];

// Starting a team, for one computer and approval road (storageKey).
// storage(): the browser's storage, or null; called once, here. It may throw, and then nothing can be started.
// now(): seconds. goal, below, is the text a Preview was asked for: only that text's plan may be launched.
export function createStartRecord({storage:open, storageKey, now = () => Date.now()/1000}) {
  let storage, unreadable = false, pending = null, conflicts = [], legacy = [], seen = null;
  // launchable: only beside the plan of the very request kept (prepared, offer); an approval read ends both (follow).
  let plan = null, planGoal = '', launchable = false, launchedFor = null;
  // asking: the Preview handed out and not answered yet. held: the computer has a Preview for this approval, or may have.
  // reserved: its latest word on the kept request is that a Launch was taken.
  let asking = null, held = false, reserved = false;
  function retain(value, collection) {
    if (collection.some(item => request(item) && request(value) ? same(item,value)
        : historical(item) && historical(value) && ['generation','plan_id','request_id'].every(key => item[key] === value[key]))) return;
    if (collection.length >= 16) throw new Error('Inspect retained conflicting identifiers locally.');
    collection.push(Object.freeze({...value}));
  }
  try {
    storage = open();
    try { const value = JSON.parse(storage?.getItem(storageKey+':launch') ?? 'null'); if (request(value)) seen = binding(value); }
    catch { /* unreadable: nothing is known about a launch */ }
    const text = storage?.getItem(storageKey);
    if (text) {
      if (text.length >= 8192) throw new Error();
      const value = JSON.parse(text);
      if (request(value)) pending = binding(value);
      else if (historical(value)) retain(value,legacy);
      else if ((keys(value,['pending','conflicts']) || keys(value,['version','pending','conflicts','legacy']) && value.version === 2)
          && (value.pending === null || request(value.pending) || historical(value.pending))
          && Array.isArray(value.conflicts) && value.conflicts.length <= 16 && value.conflicts.every(item => request(item) || historical(item))
          && (value.legacy === undefined || Array.isArray(value.legacy) && value.legacy.length <= 16 && value.legacy.every(historical))) {
        if (request(value.pending)) pending = binding(value.pending);
        else if (value.pending) retain(value.pending,legacy);
        for (const item of value.conflicts) retain(item,request(item) ? conflicts : legacy);
        for (const item of value.legacy || []) retain(item,legacy);
      } else throw new Error();
    }
  } catch { unreadable = true; }
  // The request is only what this browser kept from an earlier visit: it still blocks a second launch, but the computer has
  // said nothing about it in this one, and may have been reset since.
  let unconfirmed = !!pending;
  const blocked = () => unreadable || legacy.length > 0;
  function save(value, kept = conflicts) {
    try {
      if (unreadable || !storage || typeof storage.setItem !== 'function') throw new Error();
      storage.setItem(storageKey,JSON.stringify({version:2,pending:value,conflicts:kept,legacy}));
    } catch { throw Object.assign(new Error('Setup identifiers not saved.'), {code:'setup_storage_unavailable'}); }
  }
  // The kept request belongs to another approval, which the computer no longer holds: it joins the conflicting ones. Saved
  // first, and only then changed here, so a browser that cannot save keeps it as before. Conflicting identifiers gate
  // nothing, so a full list drops its oldest one here, instead of a computer set up again many times stopping at the cap.
  function setAside() {
    const next = conflicts.some(item => same(item,pending)) ? conflicts : [...conflicts.slice(-15),pending];
    save(null,next); conflicts = next; pending = null;
  }
  function keepPlan(value, goal) {
    if (!value || !request(binding(value)) || !Number.isFinite(value.expires_at)) throw new Error('This is not a prepared team.');
    plan = Object.freeze({...value}); planGoal = goal;
  }
  // The note is a convenience for a page opened again: a failed write changes nothing.
  function see(value) {
    if (value === seen || value && seen && same(value,seen)) return;
    seen = value; try { storage?.setItem(storageKey+':launch',JSON.stringify(value)); } catch {}
  }
  // held: the page's own reason to wait, such as a read of what became of a Preview that failed.
  function previewRefusal({approval, signinReady, held:waiting = false}, time = now()) {
    return blocked() ? 'blocked'
      : pending || approval?.launch_reserved ? 'already_started'
      : !approval ? 'no_approval' : !(approval.expires_at > time) ? 'approval_ended'
      : held || waiting ? 'preview_held' : !signinReady ? 'signin_open' : null;
  }
  function launchRefusal({approval, goal, signinReady}, time = now()) {
    return blocked() ? 'blocked' : !pending ? 'not_prepared'
      : !launchable || approval?.launch_reserved ? 'already_started'
      : !approval ? 'no_approval' : plan.generation !== approval.generation ? 'not_prepared'
      : !(approval.expires_at > time) ? 'approval_ended' : plan.expires_at <= time ? 'preview_ended'
      : !signinReady ? 'signin_open' : planGoal !== goal ? 'goal_changed' : null;
  }
  return Object.freeze({
    get pending() { return pending; }, get conflicts() { return conflicts; }, get legacy() { return legacy; },
    get plan() { return plan; }, get goal() { return planGoal; }, get launchable() { return launchable; },
    get seen() { return seen; }, get unconfirmed() { return unconfirmed; }, get blocked() { return blocked(); },
    // Where createSigninRecord keeps its attempt, beside this record.
    signinStore:Object.freeze({read:() => storage?.getItem(storageKey+':claude'), write:text => storage.setItem(storageKey+':claude',text)}),
    previewRefusal, launchRefusal,
    // The one Preview: {generation, goal} to send, or null when it is refused. It is not handed out again, whatever becomes
    // of the answer, until an approval read (follow) says the computer holds none.
    preview(asked) {
      if (previewRefusal(asked) !== null) return null;
      held = true; asking = Object.freeze({generation:asked.approval.generation,goal:asked.goal});
      return asking;
    },
    // That Preview's own answer: its identifiers are saved before Launch is offered. Throws on one that is not its plan, or
    // that comes after its Launch was handed out or taken (an approval read may have shown the plan first).
    prepared(value) {
      if (!asking || reserved || value?.generation !== asking.generation || value.goal !== undefined && value.goal !== asking.goal
          || pending && !same(value,pending)) throw new Error('This is not the plan that was asked for.');
      keepPlan(value,asking.goal); asking = null; pending = binding(value); unconfirmed = false;
      save(pending); launchable = true;
    },
    // The computer's approval read: the request it holds, or null, whether its Launch was taken, and what it says of a
    // Preview (preview_state). It ends any plan shown before it: only offer(), for the plan this read shows, launches again.
    // True when an earlier request was set aside. A null request under the same approval never proves that the kept one
    // vanished. Throws, and changes nothing, on any other answer. When the save fails it throws too, and nothing can be
    // launched from what it then follows: launch() saves again first.
    follow({generation, request:named, launch_reserved:taken, preview_state:preview = 'none'}) {
      if (typeof taken !== 'boolean' || (named === null ? taken : !request(named) || named.generation !== generation)) throw new Error('This names no request of this approval.');
      plan = null; launchable = false; reserved = taken; held = preview !== 'none';
      if (asking?.generation !== generation) asking = null; // its answer would be for an approval that is gone
      const reset = named === null && !!pending && pending.generation !== generation;
      if (reset) setAside();
      if (named) {
        if (pending && !same(pending,named)) retain(pending,conflicts);
        pending = binding(named); save(pending);
      }
      unconfirmed = false; if (reserved) see(pending);
      return reset;
    },
    // The plan the approval read showed for the request it named. The computer shows one only while nothing was launched, so
    // any note that it was goes. Throws on any other plan, and beside a Launch that was taken.
    offer(value, goal) {
      if (reserved || !pending || !same(value,pending)) throw new Error('This is not a plan to launch.');
      keepPlan(value,goal); launchable = true; see(null);
    },
    // Launch is no longer offered; dropPlan also forgets the plan. The request stays.
    retire() { launchable = false; },
    dropPlan() { plan = null; launchable = false; },
    // The one Launch: the request to send, saved again first, or null when it is refused. Throws, and hands out nothing,
    // when it cannot be saved. Once handed out it is not handed out again, whatever becomes of the answer, unless the
    // computer itself then shows its plan as not launched (offer).
    launch(asked) {
      if (launchRefusal(asked) !== null) return null;
      save(pending); launchable = false; asking = null;
      return pending;
    },
    // The computer's launch status for this request. Throws, and changes nothing, on any other answer.
    status(value, approval) {
      if (!value || ![2,3].includes(value.version) || approval && value.version !== approval.version || !pending || !same(value,pending) || !phases.includes(value.state)
          || !continuation(value.continuation) || typeof value.launch_reserved !== 'boolean' || typeof value.config_committed !== 'boolean'
          || !value.health_errors || typeof value.health_errors !== 'object' || Array.isArray(value.health_errors)
          || value.managed_owner !== undefined && value.managed_owner !== true
          || 'plan_id' in value || 'release_id' in value || 'release_seal' in value) throw new Error();
      unconfirmed = false;
      if (value.launch_reserved || value.state === 'unknown') launchable = false;
      if (value.launch_reserved) { reserved = true; see(pending); }
      launchedFor = value.state === 'done' && value.config_committed && Object.keys(value.health_errors).length === 0 ? pending : null;
    },
    // The computer said this very request finished cleanly.
    launched:() => !!launchedFor && !!pending && same(launchedFor,pending),
    // The computer said it has no team, so the note that it took a Launch is no longer true.
    forgetSeen() { see(null); },
    // Another of the computer's answers spoke for the kept request.
    confirm() { unconfirmed = false; },
  });
}

// Exactly the computer's RETRYABLE endings (provider_signin.py); it also requires that no code was sent.
export const retryableEnding = (state, reason) => state === 'needs_attention' && reason === 'timeout'
  || state === 'cancelled' && reason === 'effect_uncertain';
export const SIGNIN_ENDED = Object.freeze(['connected','needs_attention','cancelled','unknown']);

// Linking Claude: the one sign-in attempt this browser follows. It is never given the code a person pastes.
// store: {read():string|null, write(text)}; a write may throw, and then nothing is handed out to send.
// launchKept(): whether a team request is kept, whose sign-in is then over (the start record's pending). It has no default:
// a caller that does not say cannot start a sign-in.
// approval, below: the computer's approval read {generation, request, expires_at, provider_signin}, or null.
export function createSigninRecord({store, launchKept, now = () => Date.now()/1000, newId = () => globalThis.crypto.randomUUID()}) {
  // retryable: the computer's latest answer said it would admit a new attempt ID.
  // deadline: the computer's expires_at beside the current link (whole seconds on its clock), else null.
  // retryFrom: while a Try again is in flight, the ended attempt it replaces, restored if nothing was admitted.
  // While a Try again is unsettled, the other ID is kept (also in storage) until the computer names the new one:
  // predecessor, the ended ID it replaces (this browser follows the new one); successor, the unanswered new ID this
  // browser set aside after the computer named the ended one. At most one is set.
  let attempt = null, state = null, reason = null, retryable = false, url = null, deadline = null, blocked = false;
  let retryFrom = null, predecessor = null, successor = null;
  const write = () => store.write(JSON.stringify({...attempt,...(predecessor ? {replaces:predecessor} : {}),
    ...(successor ? {replaced_by:successor} : {})}));
  function forget() { state = reason = url = deadline = null; retryable = false; }
  // The attempt this browser kept, if any. A record it cannot read blocks the step: it may hold one.
  try {
    const text = store.read();
    if (text) {
      const value = JSON.parse(text), other = 'replaces' in value ? 'replaces' : 'replaced_by' in value ? 'replaced_by' : null;
      if (!keys(value,['generation','attempt_id',...(other ? [other] : [])]) || !uuid(value.generation) || !uuid(value.attempt_id)
          || other && (!uuid(value[other]) || value[other] === value.attempt_id)) throw new Error();
      attempt = Object.freeze({generation:value.generation,attempt_id:value.attempt_id});
      predecessor = value.replaces ?? null; successor = value.replaced_by ?? null;
    }
  } catch { blocked = true; }
  // again: a Try again, only for an ended attempt that the computer said a new one may replace.
  function startRefusal(approval, {again = false} = {}) {
    return !approval?.provider_signin ? 'no_approval' : launchKept() ? 'launch_kept' : blocked ? 'blocked'
      : !(approval.expires_at > now()) ? 'approval_ended'
      : again ? retryable && approval.provider_signin === true ? null : 'not_retryable' : attempt ? 'already_started' : null;
  }
  return Object.freeze({
    get attempt() { return attempt; }, get state() { return state; }, get reason() { return reason; }, get retryable() { return retryable; },
    get url() { return url; }, get deadline() { return deadline; }, get blocked() { return blocked; },
    // A Try again whose outcome is not known: the computer may name either ID.
    get unsettled() { return !!(predecessor || successor); },
    startRefusal, retryOffered:approval => startRefusal(approval,{again:true}) === null,
    // The attempt to begin, saved first, or null when it is refused. Throws, and changes nothing, when it cannot be saved.
    // again: a Try again. It is a new ID, so the one it replaces is kept beside it, and any later page can tell which is
    // current; an ID set aside by an earlier unsettled Try again is dropped (restored if this one is undone).
    start(approval, {again = false} = {}) {
      if (startRefusal(approval,{again}) !== null) return null;
      retryFrom = again ? {attempt,state,reason,retryable,successor} : null;
      const value = {generation:approval.generation,attempt_id:newId()}, replaces = again ? attempt.attempt_id : null;
      try { store.write(JSON.stringify(replaces ? {...value,replaces} : value)); }
      catch { throw Object.assign(new Error('Sign-in attempt not saved.'), {code:'signin_not_started', unsaved:true}); }
      predecessor = replaces; successor = null; attempt = Object.freeze(value);
      forget(); // nothing of an ended attempt carries over to the new one
      return attempt;
    },
    // What a failed call proves. action: 'begin', 'retry' (a begin after start with again), 'status', 'code' or 'cancel'.
    //   'undone'        a Try again that the computer refused, and so rolled back, or that was never sent
    //                   ('signin_not_started'): the ended attempt is still the current one, and is followed again
    //   'code_refused'  the attempt still waits for a code
    //   'reread'        while a Try again is unsettled the computer may hold the other ID: read the approval, which names
    //                   the one it holds. Never begin another
    //   'refused'       the computer's own no
    //   'unknown'       a lost answer, which proves nothing: check again; it is never sent again by itself
    // After the last two only a later answer offers Try again.
    failed(action, error) {
      const from = action === 'retry' ? retryFrom : null, refused = refusal(error);
      if (from) retryFrom = null;
      if (from && (refused || error?.code === 'signin_not_started')) {
        attempt = from.attempt; predecessor = null; successor = from.successor; state = from.state; reason = from.reason;
        retryable = !refused && from.retryable; // after a refusal only the computer's next answer offers it again
        try { write(); } catch { blocked = true; }
        return 'undone';
      }
      if (refused && action === 'code') return 'code_refused';
      if (refused && action === 'status' && (predecessor || successor)) return 'reread';
      retryable = false;
      return refused ? 'refused' : 'unknown';
    },
    // The computer's answer about this attempt. Throws on any other. While a Try again is unsettled it may name either ID.
    // Naming the ended one means the new one is not admitted yet (a begin may still be committing); admitting it retires
    // the ended one for good. Either is safe to follow, and only an answer naming the new ID settles which is current.
    answer(value, approval) {
      retryFrom = null; // the computer answered: a Try again can no longer be undone
      const other = predecessor ?? successor;
      const follows = !!attempt && !!other && value?.attempt_id === other && value.generation === attempt.generation;
      if (!approval || !keys(value,['attempt_id','generation','state','reason',...['url','expires_at','retryable'].filter(key => key in value)])
          || !uuid(value.attempt_id) || value.generation !== approval.generation
          || attempt && !follows && (value.attempt_id !== attempt.attempt_id || value.generation !== attempt.generation)
          || !['starting','waiting',...SIGNIN_ENDED].includes(value.state)
          || value.reason !== null && (typeof value.reason !== 'string' || !/^[a-z_]{1,64}$/.test(value.reason))
          // retryable comes only as true, and only on an attempt that ended without a saved sign-in.
          || 'retryable' in value && (value.retryable !== true || !retryableEnding(value.state,value.reason))
          // expires_at comes only beside a link, as whole positive seconds.
          || 'expires_at' in value && (!('url' in value) || !Number.isSafeInteger(value.expires_at) || value.expires_at <= 0)) throw new Error();
      let selected = null;
      if (value.url !== undefined) {
        const link = new URL(value.url);
        if (value.state !== 'waiting' || link.origin !== 'https://claude.com' || link.pathname !== '/cai/oauth/authorize'
            || link.hash || link.searchParams.get('redirect_uri') !== 'https://platform.claude.com/oauth/code/callback'
            || link.searchParams.get('scope') !== 'user:inference' || value.url.length > 8192) throw new Error();
        selected = value.url;
      }
      if (follows && predecessor) { successor = attempt.attempt_id; predecessor = null; } // set the new ID aside
      else if (follows) successor = null; // the computer named the new ID: settled
      else predecessor = null; // an answer for the ID held: settled if it was the new one; an ended one keeps its successor
      attempt = Object.freeze({generation:value.generation,attempt_id:value.attempt_id});
      write();
      state = value.state; reason = value.reason; url = selected; retryable = value.retryable === true;
      deadline = selected !== null && value.expires_at !== undefined ? value.expires_at : null;
    },
    clearLink() { url = deadline = null; },
    // An approval read that asks for a sign-in and holds no request. An attempt kept under another approval is one no call
    // can follow under this one (each names its approval), and the computer holds none of it: it refuses that read while its
    // current attempt belongs to another approval (provider_signin.py _row). So it is no longer followed, and this approval's
    // own sign-in may start. Its record stays until that one replaces it. True when one was set aside.
    setAside(approval) {
      if (approval?.provider_signin !== true || approval.request !== null || !attempt || attempt.generation === approval.generation) return false;
      attempt = predecessor = successor = null; forget();
      return true;
    },
    // A team whose approval asks for a sign-in starts only once this approval's own attempt is confirmed connected; a
    // missing, unknown, cancelled or needs_attention attempt is not readiness. Not asked for: no guard.
    ready:approval => approval?.provider_signin !== true
      || !!attempt && attempt.generation === approval.generation && state === 'connected',
  });
}
