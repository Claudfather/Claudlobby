// The Claude sign-in step on its own: its four calls (begin, status, code, cancel), its status lines and its markup, so
// that the team road and any other road that signs in to Claude share one step. Which attempt it follows, when that is
// saved, why a second is refused and what a failed call proves are start-record.js's (createSigninRecord).
// It is given: the four calls, a storage policy (where the one kept attempt lives, or nowhere) and a host that
// answers about the approval it belongs to (its generation and end) and the page around it.
import { createSigninRecord, refusal, retryableEnding, SIGNIN_ENDED } from "./start-record.js";
// Skips unchanged writes, so a status region is not re-announced on every two-second check.
const setText = (node, text) => { if (node.textContent !== text) node.textContent = text; };
// Presentation only: the step that shows each operation's progress, and its text.
export const SIGNIN_PROGRESS = {'signin-begin':['signin','Starting Claude sign-in…'],
  'signin-retry':['signin','Starting a new Claude sign-in…'],
  'signin-status':['signin','Checking sign-in…'],'signin-code':['signin','Sending your code…'],'signin-cancel':['signin','Cancelling sign-in…']};
// The one progress line that is a note, not a wait: every other shown progress line turns a ring.
export const POLL_NOTE = 'This page checks for progress automatically.';
// One plain sentence for each finite host reason (provider_signin.py); unknown reasons fall back by state.
const sameFiles = 'Setup files on this computer changed during sign-in.', unreadable = 'Claude replied in a way this computer did not recognize.';
const SIGNIN_REASONS = {timeout:'The sign-in took too long.', provider_failed:'Claude stopped before sign-in finished.',
  effect_uncertain:'Sign-in was stopped before it finished; a sign-in Claude had already finished stays saved.',
  interrupted:'This computer restarted or stopped during sign-in.',
  unsupported_provider:'The Claude app on this computer changed or is not a supported version.',
  unsupported_output:unreadable, ambiguous_output:unreadable, output_limit:unreadable,
  credential_already_present:'This computer already has a saved Claude sign-in.',
  environment_format:'A settings file on this computer could not be read.',
  environment_changed:'A settings file on this computer changed during sign-in.',
  storage_uncertain:'The sign-in may not have been saved on this computer.',
  artifact_copy_failed:'Claude could not be prepared on this computer.',
  private_path_changed:sameFiles, file_binding_changed:sameFiles, profile_changed:sameFiles, scope_changed:sameFiles,
  boundary_or_process_failure:'Sign-in stopped unexpectedly on this computer.',
  child_quiet_unproven:'This computer could not confirm that the sign-in process stopped.'};
const signinOutcome = (state, reason) => typeof reason === 'string' && Object.hasOwn(SIGNIN_REASONS, reason) ? SIGNIN_REASONS[reason]
  : state === 'cancelled' ? 'Sign-in was cancelled; a sign-in Claude had already finished stays saved.'
  : state === 'unknown' ? 'This computer could not confirm how sign-in ended.' : 'Sign-in did not finish.';
// The host keeps one attempt per setup and refuses another attempt ID, except after an ending it
// reports as retryable: a sign-in that timed out before its code reached Claude (provider_signin.py).
const NO_RETRY = 'Trying again needs setup to be recovered on the computer itself.';
const RETRY = 'Choose Try again for a new sign-in link.';
const NOT_SAVED = 'This browser could not save the new sign-in, so nothing was sent. Choose Try again.';
// The host's CODE_MARGIN + MIN_CODE_WINDOW (provider_signin.py): with less approval left it starts no new sign-in.
const SIGNIN_APPROVAL_ROOM = 50;
const lostNotice='The sign-in link was cleared because this connection or approval changed. Check setup approval, then check sign-in progress.';
// One status check at a time, about every two seconds, well inside the conversation's call
// bound (CALL_LIMIT in owner_api_stdio.py), so the manual checks offered once it stops still fit.
// While this page is hidden (Claude's tab in front), a slower read-only check keeps the owning
// conversation inside its 45-second idle bound, so it is not drained and cancelled meanwhile.
const SIGNIN_POLL_MS=2000, SIGNIN_HIDDEN_POLL_MS=25000;

// Where the one kept attempt lives. A road that keeps nothing in the browser passes NO_STORAGE: it reads nothing,
// and writes nothing (a write is neither sent anywhere nor refused).
export const NO_STORAGE = Object.freeze({read:() => null, write:() => {}});

// calls(action, input): the four sign-in calls, action 'begin' | 'status' | 'code' | 'cancel'.
// store: {read():string|null, write(text)}; a write may throw, and then the sign-in is not sent.
// host: {approval, pending, busy, busyOperation, active, disposed, epoch, changed, run}, each a function.
//   approval() is the live approval {generation, expires_at, provider_signin} or null; pending() is true while
//   the page's own launch request holds the step; run(operation, {quiet}) runs a page operation.
export function createClaudeSignin({calls, store, host, now = () => Date.now()/1000, visible = () => true,
  setTimeout = globalThis.setTimeout, clearTimeout = globalThis.clearTimeout, copyText}) {
  let refs = null, codeHad; // the nodes this step drew (see mount), and whether its code field held text at the last paint
  const record = createSigninRecord({store, launchKept:() => host.pending(), now});
  let signinNotice='', signinCancelledHere=null; // signinCancelledHere: the attempt ID this page's own Cancel sign-in press named
  // signinCopy {url,kind,n} is live only while url is the current link; n counts repeats of one result.
  let signinTimer=null, signinHalted=false, signinCopy=null, copySeq=0;
  // The host keeps a waiting state until its worker consumes an accepted code, so remember that
  // this attempt's code was taken; and whether the computer refused (not merely missed) a code or the attempt.
  let signinCodeSent=null, signinRefusal=null; // signinRefusal: null | 'code' | 'attempt'
  const codeSent = () => !!record.attempt && signinCodeSent===record.attempt.attempt_id;
  const signinPolling = () => record.attempt && ['starting','waiting'].includes(record.state) && !signinHalted;
  // The computer is finishing on its own (starting, or a code was taken): nothing to press, and its line turns a ring.
  const signinWorking = () => (record.state === 'starting' || signinSent()) && !signinHalted;
  // This page's own Sign in to Claude or Try again is on its way and the computer has not answered yet.
  // Its line says so above the buttons from the click on, so nothing moves when the answer arrives.
  const signinSending = () => record.state === null && ['signin-begin','signin-retry'].includes(host.busyOperation());
  // The same with its attempt already kept (a session renewal before it re-renders): nothing is known to check.
  const signinUnanswered = () => !!record.attempt && signinSending();
  // The line only: a Try again says so from its click, while the ended attempt it replaces is still the one kept.
  const signinLineSending = () => signinSending() || host.busyOperation() === 'signin-retry' && signinRetryOffered();
  const signinRetryOffered = () => record.retryOffered(host.approval());
  function clearSignin(notice) {
    record.clearLink(); if (refs) refs.code.value='';
    if (notice) signinNotice=notice;
  }
  // Copy is a fallback beside the new-tab link. Where the clipboard is blocked, show the link to copy by hand.
  async function copySigninLink() {
    const url=record.url, seq=++copySeq; if (!url) return;
    let copied=true; try { await copyText(url); } catch { copied=false; }
    if (host.disposed() || seq!==copySeq || url!==record.url) return; // a later click, a new link or a cleared one wins
    const kind=copied ? 'copied' : 'manual';
    signinCopy={url,kind,n:signinCopy?.url===url && signinCopy.kind===kind ? signinCopy.n+1 : 1}; host.changed();
    if (!copied) { // iOS ignores select() on a read-only field; an explicit range selects it there too.
      const field=refs?.signinField; field?.focus?.(); field?.select?.(); field?.setSelectionRange?.(0,url.length);
    }
  }
  function stopSigninPoll() { clearTimeout(signinTimer); signinTimer=null; }
  function scheduleSigninPoll() {
    stopSigninPoll();
    if (host.disposed() || !signinPolling() || !host.approval()?.provider_signin || host.pending() || record.blocked || !host.active()) return;
    const ticket=host.epoch(), delay=visible() ? SIGNIN_POLL_MS : SIGNIN_HIDDEN_POLL_MS;
    signinTimer=setTimeout(() => {
      signinTimer=null;
      if (host.disposed() || ticket!==host.epoch() || !signinPolling()) return;
      if (host.approval()?.expires_at<=now()) { clearSignin(lostNotice); host.changed(); return; }
      if (host.busy()) { scheduleSigninPoll(); return; } // never overlaps another call
      void host.run('signin-status',{quiet:true}); // its completion schedules the next check
    },delay);
  }
  // A sign-in kept under another approval than the one just read (the record's setAside) is no longer followed: nothing of
  // it stays on this page.
  function setAside(approval) {
    if (!record.setAside(approval)) return;
    stopSigninPoll(); signinCancelledHere=signinRefusal=signinCodeSent=signinCopy=null;
    signinHalted=false; signinNotice=''; if (refs) refs.code.value='';
  }
  // One sign-in operation of the page's run: begin, retry, status, code or cancel. Returns what run returns for it.
  async function operate(operation, ticket) {
    const context=host.approval();
    if (!context?.provider_signin || host.pending() || record.blocked) return false;
    const action=operation.slice(7);
    if (action==='begin' || action==='retry') {
      // Try again is a new attempt ID, sent only from its explicit click; nothing retries automatically. The record saves
      // the attempt before it is sent, and hands out none that is refused; an uncertain one is never sent again.
      if (!record.start(context,{again:action==='retry'})) return false;
      signinCancelledHere=null;
      if (action==='retry') { // nothing of the ended attempt carries over to the new one
        signinRefusal=signinCodeSent=signinCopy=null; signinHalted=false; signinNotice='';
      }
    }
    if (!record.attempt || record.attempt.generation!==context.generation) return false;
    if (action==='cancel') signinCancelledHere=record.attempt.attempt_id;
    let input={...record.attempt};
    if (action==='code') {
      if (codeSent()) return false; // the computer already took this attempt's code
      const code=refs?.code.value || '';
      if (refs) refs.code.value=''; // Never retain in model/storage/debug output.
      if (!code || code.length>2305 || /[\r\n\x00]/.test(code)) return false;
      input.code=code;
    }
    const result=await calls(action==='retry' ? 'begin' : action,input); input=null;
    if (host.disposed() || ticket!==host.epoch() || !host.active()) return false;
    signinReceipt(result);
    if (action==='code') { signinRefusal=null; if (record.state==='waiting') signinCodeSent=record.attempt.attempt_id; }
    return true;
  }
  // The failure side of operate, for a sign-in operation whose run threw. restored: what restoreRetry said (below).
  // Always false: a sign-in call that failed never counts as run.
  function failed(operation, error, restored, ticket) {
    if (restored) { clearSignin(restored); return false; }
    const proved=record.failed(operation.slice(7),error), refused=proved==='refused';
    if (proved==='code_refused') { signinRefusal ??= 'code'; return false; } // its link and checks stay
    if (proved==='reread') { // one context read lets this browser follow whichever attempt the host now names
      signinHalted=true; queueMicrotask(() => { if (!host.disposed() && ticket===host.epoch()) void host.run('context'); });
      return false;
    }
    signinHalted=true; // no automatic retry after an error; Check sign-in progress resumes it
    signinRefusal = refused ? 'attempt' : signinRefusal === 'attempt' ? null : signinRefusal;
    clearSignin(refused ? `This computer refused this browser’s Claude sign-in. ${NO_RETRY}`
      : 'Could not check sign-in on this computer. Choose Check sign-in progress to look again; it never starts a second sign-in.');
    return false;
  }
  // The notice for a Try again that was undone (the record follows the ended attempt again), or '' if it was not.
  function restoreRetry(error) {
    if (host.disposed() || record.failed('retry',error)!=='undone') return '';
    return refusal(error) ? 'This computer refused the new Claude sign-in. Choose Check sign-in progress to look again.'
      : error.unsaved ? NOT_SAVED : error.message; // the client's own text for a begin it never sent
  }
  function signinReceipt(value) {
    record.answer(value,host.approval());
    signinHalted=false; signinNotice='';
    if (signinRefusal==='attempt' || value.state!=='waiting') signinRefusal=null;
    if (value.state!=='waiting') { signinCodeSent=null; if (refs) refs.code.value=''; }
  }
  const signinSent = () => record.state === 'waiting' && codeSent();
  const signinLinkLive = () => record.state === 'waiting' && !!record.url && !signinSent();
  // The host's own deadline in this viewer's local time (minutes, never rounded up); no client-side timer.
  const pasteTime = () => record.deadline === null ? ''
    : new Date(record.deadline*1000).toLocaleTimeString(undefined,{hour:'numeric',minute:'2-digit'});
  function signinStatusLine() { // [text, tone]
    const context=host.approval(), {attempt:signinAttempt, state:signinState, reason:signinReason} = record;
    if (record.blocked) return ['This browser cannot keep track of a Claude sign-in. Allow site storage for this page, then reopen it.','attention'];
    if (signinState === 'connected') return ['Claude connected','done'];
    // The same words the computer's 'starting' answer shows, so the line neither changes nor is announced twice.
    if (signinLineSending()) return ['Starting Claude sign-in…','working']; // over any earlier attempt's note
    if (signinNotice) return [signinNotice,'attention'];
    if (SIGNIN_ENDED.includes(signinState)) {
      const retry = signinRetryOffered(); // a replaceable cancel stopped before any code reached Claude
      // Too little approval left for the host to start another sign-in; a new approval keeps this retained attempt.
      const ending = !retry && retryableEnding(signinState,signinReason) && !!context && context.expires_at-now() < SIGNIN_APPROVAL_ROOM;
      const why = !ending ? '' : context.expires_at <= now() ? 'Setup approval expired. ' : 'Setup approval ends too soon for a new sign-in. ';
      // A cancel the person pressed on this page is their own choice, not a fault: an ordinary note, with Try again the one
      // filled action. The host also reports a retryable cancel for a drained or idle conversation and a service shutdown:
      // those the person did not choose, so they keep the attention style.
      const chosen = retry && signinState === 'cancelled' && !!signinAttempt && signinCancelledHere === signinAttempt.attempt_id;
      return [`${retry && signinState === 'cancelled' ? 'The sign-in stopped before a code was sent.' : signinOutcome(signinState,signinReason)} ${retry ? RETRY : why+NO_RETRY}`,chosen ? '' : 'attention'];
    }
    if (!signinAttempt) return ['Connect your Claude account.',''];
    if (signinSent()) return ['Code sent, finishing sign-in…',signinWorking() ? 'working' : ''];
    if (signinRefusal === 'code' && signinState === 'waiting') return [`The computer did not accept that code. Copy the whole code Claude shows you and submit it again; if a code was already sent, wait while sign-in finishes.${pasteTime() && ` Paste the code by ${pasteTime()}.`}`,'attention'];
    // One short line, so Open Claude sign-in takes the held button's place without moving down.
    if (signinLinkLive()) return [`Open Claude sign-in, then paste the code here${pasteTime() && ` by ${pasteTime()}`}.`,''];
    if (signinState === 'starting') return ['Starting Claude sign-in…',signinWorking() ? 'working' : ''];
    return ['A sign-in was already started in this browser. Check its progress.',''];
  }
  // What the page's render needs to know before it paints: which action leads, and which checks are offered.
  function flags() {
    const ended = SIGNIN_ENDED.includes(record.state), sent = signinSent(), waitingLink = signinLinkLive();
    codeHad = !!refs.code.value; const typed = codeHad && !sent;
    // While this page checks by itself a manual check only repeats it, so it is offered once automatic checks stop.
    // Nor beside Try again: the computer already said the ended attempt may be replaced, so there is nothing to check,
    // unless an earlier Try again's ID was set aside and a check may find the computer took it after all.
    const manualCheck = !!record.attempt && record.state !== 'connected' && !signinPolling() && !signinUnanswered()
      && !(signinRetryOffered() && !record.unsettled);
    return {ended, sent, waitingLink, typed, manualCheck, retryOffered:signinRetryOffered(), refusal:signinRefusal};
  }
  // Paints the step's own nodes. shown: whether the step is current or done; filled(name, quiet): the page's one filled action.
  function paint({live, busy, shown, filled, flags:{ended, sent, waitingLink, manualCheck, typed}}) {
    const m = refs, {attempt:signinAttempt, state:signinState, url:signinUrl, blocked:signinBlocked} = record;
    const [text,tone] = signinStatusLine();
    m.signinStatus.hidden = !shown;
    setText(m.signinStatus,text);
    if (tone) m.signinStatus.dataset.tone = tone; else delete m.signinStatus.dataset.tone;
    const {begin,status:check,code:submit,cancel} = m.signinControls;
    // While sign-in starts, Sign in to Claude stays in place, held and quiet, so a second click lands on it, never on Cancel sign-in.
    const beginHeld = signinState === 'starting' && signinPolling() || signinUnanswered();
    begin.hidden = signinBlocked || !!signinAttempt && !beginHeld;
    begin.className = beginHeld ? 'pill ghost' : 'pill setup-primary';
    check.hidden = !manualCheck;
    cancel.hidden = !signinAttempt || ended;
    m.codeRow.hidden = signinState !== 'waiting';
    m.signinLink.className = filled('link','pill ghost');
    submit.className = filled('code','pill ghost');
    check.className = filled('status','pill ghost');
    m.signinLink.hidden = !waitingLink; if (signinUrl) m.signinLink.setAttribute('href',signinUrl); else m.signinLink.removeAttribute?.('href');
    m.signinCopyButton.hidden = !waitingLink;
    const copy = waitingLink && signinCopy?.url === signinUrl ? signinCopy : null;
    // A repeated result toggles a trailing no-break space so the status region announces it again.
    setText(m.signinCopyNote,!copy ? '' : (copy.kind === 'copied' ? 'Link copied. Paste it into a new tab.'
      : 'Copying is blocked here. Copy the link from the box below.') + (copy.n % 2 ? '' : ' '));
    m.signinField.hidden = copy?.kind !== 'manual'; m.signinField.value = m.signinField.hidden ? '' : signinUrl;
    m.code.disabled = !live || signinState !== 'waiting' || sent; // not held while busy, so typing keeps focus during a check
    for (const [operation,button] of Object.entries(m.signinControls)) button.disabled=!live || busy || signinBlocked
      || operation==='begin' && !!signinAttempt || operation!=='begin' && !signinAttempt
      || operation==='code' && (signinState!=='waiting' || !typed);
    // Try again shows, filled, only where the host said a new attempt may replace the ended one.
    const retry = m.steps.signin.retry, retryShown = signinRetryOffered();
    retry.hidden = !retryShown; retry.className = filled('retry','pill ghost');
    retry.disabled = !live || busy || !retryShown;
  }
  // The step's markup. step(before) draws its list entry (before: nodes shown above its body) and returns it;
  // make, action and row are the page's own builders; repaint draws the page again.
  function mount({make, action, row, step, repaint}) {
    const signinStatus = make('p','setup-signin-status'); signinStatus.setAttribute('role','status');
    const signin = step([signinStatus]);
    const begin = action('Sign in to Claude','pill setup-primary','signin-begin');
    const retry = signin.retry = action('Try again','pill ghost','signin-retry'); // held on its step for render
    const signinLink = make('a','pill setup-primary','Open Claude sign-in'); signinLink.setAttribute('target','_blank'); signinLink.setAttribute('rel','noreferrer noopener');
    const signinCopyButton = make('button','pill ghost','Copy link'); signinCopyButton.type = 'button';
    signinCopyButton.addEventListener('click',() => { void copySigninLink(); });
    const signinCopyNote = make('span','signin-copy-note'); signinCopyNote.setAttribute('role','status');
    const signinField = make('input','signin-link-field'); signinField.type = 'text'; signinField.readOnly = true; signinField.setAttribute('aria-label','Claude sign-in link');
    const code = make('input','setup-input'); code.type = 'password'; code.maxLength = 2305; code.dataset.field = 'signin-code';
    for (const [name,value] of [['autocomplete','off'],['autocapitalize','off'],['spellcheck','false']]) code.setAttribute(name,value);
    // Update the submit button when the field turns empty or non-empty.
    code.addEventListener('input',() => { if (!!code.value !== codeHad) repaint(); });
    const codeLabel = make('label','setup-field'), submit = action('Submit code','pill ghost','signin-code'), codeRow = make('form','setup-code');
    submit.type = 'submit'; // Enter activates the same button as a click.
    codeRow.addEventListener('submit',event => event.preventDefault());
    codeLabel.append(make('span','setup-field-label','Code from Claude'),code); codeRow.append(codeLabel,submit);
    const check = action('Check sign-in progress','pill ghost','signin-status'), cancel = action('Cancel sign-in','pill ghost','signin-cancel');
    signin.body.append(row(begin,retry,signinLink,signinCopyButton,signinCopyNote),signinField,codeRow,row(check,cancel));
    return refs = {signinStatus,signinLink,signinCopyButton,signinCopyNote,signinField,code,codeRow,
      signinControls:{begin,status:check,code:submit,cancel},steps:{signin}};
  }
  // load: the record reads what was kept when it is made; workspace-parts.js still calls this.
  return Object.freeze({load() {},setAside,operate,failed,restoreRetry,receipt:signinReceipt,flags,paint,mount,
    schedule:scheduleSigninPoll,stopPoll:stopSigninPoll,
    // The connection or approval changed: nothing of a live link carries over.
    lost() { stopSigninPoll(); clearSignin(['starting','waiting'].includes(record.state) ? lostNotice : undefined); },
    // The page is gone: no code, no link.
    dispose() { if (refs) refs.code.value=''; record.clearLink(); refs=null; },
    ready:() => record.ready(host.approval()), polling:signinPolling, lineSending:signinLineSending, state:() => record.state, reason:() => record.reason, retryable:() => record.retryable, attempt:() => record.attempt});
}

// The link road's ending lines (plan section 6, "Endings"): what a person reads, and the one button, for each way a
// link approval's sign-in can end. signin is the parts read's provider.signin once its phase is "ended" (state,
// reason, code_sent, retryable, unconfirmed). Buttons: 'try_again' (a new attempt under the same approval),
// 'link' (Link Claude: ask the card again) and 'check_again' (read once; it never starts anything).
const LINK_ENDING_LINES = Object.freeze({
  timeout:'The sign-in took too long.', // B12
  cancelled:'The sign-in was cancelled.', // B12
  interrupted:'The sign-in was interrupted on this computer.', // B12
  notAccepted:'Claude did not accept the code.', // B12
  unfinished:'The sign-in did not finish on this computer.', // B12
  unreadable:'Claude replied in a way this computer could not read. Try again later.', // N10
  settings:'A settings file on this computer needs fixing on the computer itself before Claude can be linked.', // N9
  unconfirmed:'This computer could not confirm that the last Claude sign-in stopped. Restart this computer, then check again.', // N8
  closing:'The sign-in could not start yet. Wait a moment, then choose Link Claude.'}); // B12
export const LINK_ENDING_BUTTONS = Object.freeze({try_again:'Try again', link:'Link Claude', check_again:'Check again'});
export const LINK_CLOSING = LINK_ENDING_LINES.closing;
export function linkEnding({state, reason, code_sent:sent, retryable, unconfirmed}) {
  const end = (line, button) => ({line, button});
  // Restart and Check again only while the computer still holds that sign-in (unconfirmed). Once it no longer does
  // (the person restarted it) the sign-in simply did not finish, and Link Claude starts a new one.
  if (unconfirmed || state === 'unknown' && reason === 'child_quiet_unproven')
    return unconfirmed ? end(LINK_ENDING_LINES.unconfirmed,'check_again') : end(LINK_ENDING_LINES.unfinished,'link');
  if (['credential_already_present','environment_format'].includes(reason)) return end(LINK_ENDING_LINES.settings,'check_again');
  if (state === 'needs_attention' && reason === 'timeout') return end(LINK_ENDING_LINES.timeout,retryable ? 'try_again' : 'link');
  if (state === 'cancelled' && reason === 'effect_uncertain') return end(LINK_ENDING_LINES.cancelled,!sent && retryable ? 'try_again' : 'link');
  if (reason === 'service_stopped' || state === 'unknown' && reason === 'interrupted') return end(LINK_ENDING_LINES.interrupted,'link');
  if (['unsupported_output','ambiguous_output','output_limit'].includes(reason)) return end(LINK_ENDING_LINES.unreadable,'link');
  if (reason === 'provider_failed' && sent) return end(LINK_ENDING_LINES.notAccepted,'link');
  if (['unsupported_provider','artifact_copy_failed','environment_changed','storage_uncertain','private_path_changed',
    'file_binding_changed','profile_changed','scope_changed'].includes(reason)) return end(SIGNIN_REASONS[reason],'link');
  return end(LINK_ENDING_LINES.unfinished,'link'); // provider_failed with no code, boundary_or_process_failure, anything unknown
}
