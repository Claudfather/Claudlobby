import { validViewerActorUid, runtimeFields, ActionState, rowKey, scopeKey, validContext, validTaskActionContext, validTaskActionTarget } from "./action-state.js";
import { createPermissionPanel, taskPermissionSummary } from "./permission-panel.js";
import { esc, ago, graphemePrefix, stateBlock } from "./panel-state.js";

// One presentation for direct and embedded Plane. No transport is constructed
// here: the default read-only client never supplies a write capability.
// Additive channel navigation metadata, not action authority or an actor alias.
// Direct-host reads use bare IDs; injected demo transports use one shared
// task qualifier; host/fleet UIDs may be bare or share that same qualifier.
// The injected transport must serve that exact qualified detail route.
const LINK_TASK = /^(?:([a-z][a-z0-9-]*)::)?wi_[0-9a-f]{32}$/;
const LINK_FLEET = /^(?:([a-z][a-z0-9-]*)::)?fleet_[0-9a-f]{32}$/;
const LINK_HOST = /^(?:([a-z][a-z0-9-]*)::)?host_[0-9a-f]{32}$/;
const LEGACY_TASK_RETURN_KEY = "claudlobby:last-task:v1";
const TASK_RETURN_KEY = "claudlobby:last-task:v2";
const BARE_TASK_ID = /^wi_[0-9a-f]{32}$/;
const taskDetailURL = (id, fleet) => `/api/tasks/${encodeURIComponent(id)}?fleet=${encodeURIComponent(fleet)}`;
async function taskReturnDigest(identity) {
  try {
    const input = new TextEncoder().encode(TASK_RETURN_KEY + "\0" + identity);
    const bytes = await globalThis.crypto.subtle.digest("SHA-256", input);
    return Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2, "0")).join("");
  } catch { return null; }
}
export function conversationTaskLink(thread) {
  const link = thread?.task_link;
  if (!link || typeof thread.key !== "string" || !thread.key || thread.key.length > 240
      || typeof link.fleet !== "string" || !link.fleet || link.fleet === "all" || link.fleet.length > 240) return null;
  const task = typeof link.task_id === "string" && link.task_id.match(LINK_TASK);
  const fleet = typeof link.fleet_uid === "string" && link.fleet_uid.match(LINK_FLEET);
  const host = typeof link.host_uid === "string" && link.host_uid.match(LINK_HOST);
  if (!task || !fleet || !host || link.task_id !== thread.work_item_id
      || (fleet[1] && task[1] !== fleet[1]) || (host[1] && task[1] !== host[1])) return null;
  return link;
}

// The page's own timers unless a caller injects others (tests drive message-access rechecks with their own).
const pageTimers = { setTimeout: (run, ms) => globalThis.setTimeout(run, ms), clearTimeout: id => globalThis.clearTimeout(id) };
// Right after launch a team's message grant can still be being written, so its first read finds nothing. While this
// page is visible it reads again after about 3, 10 and 30 seconds and then each minute, for about ten minutes in all.
const RECHECK_DELAYS = Object.freeze([3000, 10000, 30000, ...Array(9).fill(60000)]);
// After this many answers in a row with no message access, no refusal and no "not yet" while the team reads fine, the
// page stops saying it is checking: it says so plainly and offers Check again, and keeps reading quietly on its schedule.
const NO_ANSWER_LIMIT = 3;
// A send the computer recorded but has not yet confirmed is looked at once more after this long.
const RECEIPT_FOLLOW_MS = 1500;

export function mountWorkLoop({ api, renderThread, refresh, onActionsChange = () => {}, onMessageRecipientActivate, timers = pageTimers }) {
  const root = document.getElementById("work-loop");
  const dialog = document.getElementById("task-detail");
  const readOnlyWorkspaceEntry = api.readOnlyWorkspaceEntry === true;
  let storage;
  try { storage = sessionStorage; } catch { storage = null; }
  const state = new ActionState(storage);
  const permissions = createPermissionPanel({api, storage, onSummaryChange: paintPermissionSummary});
  const contextsByKind = new Map(), checkingReceipts = new Set();
  const actionRefreshEpochs = new Map(), deniedContexts = new Set(), checkingTaskContexts = new Set();
  const deniedNote = 'Action access is not authorized for this team. Reading remains available. The computer’s owner must approve action access.';
  const taskContextReader = action => action === "nudge" ? api.nudgeContext : action === "feedback" ? api.feedbackContext : null;
  const retainContext = value => Object.freeze({ ...value, scope: Object.freeze({ ...value.scope }),
    recipients: Object.freeze(value.recipients.map(recipient => Object.freeze({ ...recipient }))), actions: Object.freeze([...value.actions]) });
  const messageRecipients = new Map(); // Tab memory only, bound to the full authorized scope.
  // Presentation only: retained scopes and text never authorize a transport call.
  const retainedScopes = new Set();
  let retainedComposition = null;
  let context = null, room = null, epoch = 0, board = null, channel = null;
  let detailEpoch = 0, pendingDetail = null, compositionEpoch = 0, detailSnapshot = null, targetTitle = null, composerTask = null;
  let conversation = null;
  let selected = null, target = null, kind = "message", sending = false, opener = null, openerIdentity = null, readsPaused = false;
  // While the connection rides through a restart (app.js setRide): its plain words, said instead of a connection check.
  let ride = "";
  let view = "channel";
  let returnBoard = null, returnEpoch = 0, returnBusy = false, returnNotice = "";
  let notice = "Choose a team to see its available actions.";
  let showTaskComposer = false;
  let recheck = null; // This room selection's message-access rechecks: {epoch, step, timer, waiting, done}.
  let messagePending = false; // The last message context answer was the host's "not yet" (messages_pending).
  // Message reads in a row for one team that found no access, no refusal and no "not yet" while its reads were fine.
  // It outlives a refresh of the same team (a connection change re-reads it), so the page cannot say "Checking…" forever.
  let noAnswers = 0, noAnswerRoom = null, manualCheck = false;
  let recheckCarry = null; // A refreshed team keeps its place in the recheck schedule: {room, step}.
  // The person's own sends in this tab, by request ID: {request, body, status, note}. Each is shown at once as their
  // bubble while its one request runs in the background. Bodies stay in memory; the saved row holds metadata only.
  const outbox = new Map(), inFlight = new Set();
  let recipientMarkup = "", shownRecipient = null;
  root.innerHTML = `<div id="work-composer">
    <div class="work-composer-heading"><h3 id="work-composer-label" tabindex="-1">Message</h3><span id="work-composer-status"></span>
      <button id="work-composer-toggle" class="pill ghost" type="button" aria-controls="work-composer-content" hidden>Show messages and receipts</button></div>
    <div id="work-composer-content">
    <div class="work-loop-head"><p id="work-scope"></p><span id="work-mode" class="tag"></span></div>
    <button id="work-manager" class="pill ghost" type="button" hidden>Talk to manager</button>
    <p id="work-unavailable" class="note"></p>
    <button id="work-check-access" class="pill ghost" type="button" hidden>Check again</button>
    <div id="work-access-help" hidden>
      <p id="work-access-room" class="note" hidden></p><p id="work-access-status" class="note"></p>
    </div>
    <div id="work-pending" class="work-outbox" aria-live="polite"></div>
    <form id="work-form" hidden>
      <div class="work-target"><fieldset id="work-recipient"><legend>To</legend>
        <div id="work-recipient-choices"></div></fieldset><span id="work-task"></span>
        <button id="work-open-task" class="pill ghost" type="button" hidden>Open task</button>
        <button id="work-reset" class="pill ghost" type="button" hidden>New message</button></div>
      <p id="work-mode-note" class="note task-mode-note"></p>
      <label id="work-label" for="work-body">Message</label>
      <textarea id="work-body" maxlength="2000" rows="1" placeholder="Write a message…"></textarea>
      <div class="work-controls"><span class="note">Drafts stay in this tab. Refreshing clears unsent text.</span>
        <button id="work-send" type="submit" class="pill">Send message</button></div>
    </form>
    <p id="work-notice" role="status" aria-live="polite"></p>
    <details id="work-receipts" hidden><summary id="work-receipt-label">Saved requests</summary>
    <div class="work-receipt-records">
    <div id="work-retained" hidden>
      <p id="work-retained-label" class="note"></p>
      <textarea id="work-retained-body" rows="3" readonly aria-label="Retained draft"></textarea>
    </div>
    <div id="work-recoverable"></div>
    <button id="work-clear-saved" class="pill ghost" type="button" hidden>Clear unreadable saved requests</button></div></details></div></div>`;
  const $ = id => document.getElementById(id);
  const returnButton = $("task-return"), returnStatus = $("task-return-status");
  let bookmarkStorage = null;
  if (returnButton && typeof api.taskReturnScope === "function") {
    try {
      const stored = globalThis.localStorage;
      // The first format contained readable scope identifiers. Discard it without reading it.
      stored.removeItem(LEGACY_TASK_RETURN_KEY);
      bookmarkStorage = stored;
    } catch { /* Browser storage is optional. */ }
  }
  const returnScope = () => !readsPaused && room && room !== "all" && api.taskReturnScope?.(room) || null;
  const sameReturnScope = (scope, current) => scope && current
    && scope.identity === current.identity && scope.epoch === current.epoch;
  function matchesReturnTask(task, id, scope, fleet) {
    return typeof id === "string" && id.length <= 70 && LINK_TASK.exec(id)?.[1] === scope.key
      && task?.task_id === id && task.fleet === fleet && task.fleet_uid === scope.fleetUid;
  }
  function boardAdmitsSource(envelope, scope) {
    const sources = envelope?.data?.sources;
    return envelope?.state === "ok" && Array.isArray(sources)
      && sources.some(source => source.key === scope.key && source.state === "ok"
        && (source.host_uid === undefined || source.host_uid === scope.hostUid));
  }
  function boardProvesTask(envelope, id, scope, fleet) {
    const tasks = envelope?.data?.tasks;
    return boardAdmitsSource(envelope, scope) && Array.isArray(tasks)
      && tasks.filter(task => matchesReturnTask(task, id, scope, fleet)).length === 1;
  }
  function returnCandidate(scope) {
    if (!returnBoard?.digest || !sameReturnScope(returnBoard, scope)) return null;
    try {
      const value = JSON.parse(bookmarkStorage.getItem(TASK_RETURN_KEY));
      if (value?.scope !== returnBoard.digest || Object.keys(value).length !== 2
          || typeof value.id !== "string" || !BARE_TASK_ID.test(value.id)) return null;
      const id = `${scope.key}::${value.id}`;
      return boardProvesTask(returnBoard.envelope, id, scope, room) ? id : null;
    } catch { return null; }
  }
  function paintTaskReturn() {
    if (!returnButton) return;
    const scope = view === "tasks" ? returnScope() : null;
    returnButton.hidden = !returnCandidate(scope);
    returnButton.disabled = returnBusy;
    returnButton.textContent = returnBusy ? "Checking task…" : "Reopen last task";
    returnStatus.hidden = !scope || !returnNotice;
    returnStatus.textContent = returnStatus.hidden ? "" : returnNotice;
  }
  function clearTaskReturn() {
    ++returnEpoch; returnBoard = null; returnBusy = false; returnNotice = "";
    paintTaskReturn();
  }
  function taskReturnChanged() {
    if (returnBoard && !sameReturnScope(returnBoard, returnScope())) clearTaskReturn();
  }
  function updateTaskReturn(envelope) {
    const scope = returnScope();
    if (!bookmarkStorage || envelope?.state !== "ok" || !scope) { clearTaskReturn(); return; }
    if (sameReturnScope(returnBoard, scope)) returnBoard.envelope = envelope;
    else {
      const binding = { identity:scope.identity, epoch:scope.epoch, envelope, digest:null };
      returnBoard = binding;
      binding.pendingDigest = taskReturnDigest(scope.identity).then(digest => {
        if (returnBoard !== binding || !sameReturnScope(binding, returnScope())) return null;
        binding.digest = digest;
        paintTaskReturn();
        return digest;
      });
    }
    paintTaskReturn();
  }
  async function rememberTaskReturn(task, selection, scope) {
    const binding = returnBoard, detailVersion = detailEpoch;
    const stillCurrent = () => returnBoard === binding && detailVersion === detailEpoch && selected === selection
      && selection.fleet === room && sameReturnScope(scope, returnScope())
      && boardProvesTask(binding.envelope, selection.id, scope, room);
    if (!sameReturnScope(binding, scope) || (selection.hostUid && selection.hostUid !== scope.hostUid)
        || !matchesReturnTask(task, selection.id, scope, room) || !stillCurrent()) return;
    const digest = binding.digest ?? await binding.pendingDigest;
    if (!digest || !stillCurrent()) return;
    // The route qualifier encodes the reference ID. Recover it from the live source on return.
    const id = selection.id.slice(scope.key.length + 2);
    try { bookmarkStorage.setItem(TASK_RETURN_KEY, JSON.stringify({ scope:digest, id })); }
    catch { return; }
    paintTaskReturn();
  }
  if (returnButton) returnButton.onclick = async () => {
    const scope = returnScope(), id = returnCandidate(scope), fleet = room, detailVersion = detailEpoch;
    if (view !== "tasks" || !id || returnBusy || typeof api.checkTaskReturnScope !== "function") return;
    const ticket = ++returnEpoch;
    const stillCurrent = () => ticket === returnEpoch && detailVersion === detailEpoch && view === "tasks" && room === fleet
      && sameReturnScope(scope, returnScope());
    returnBusy = true; returnNotice = ""; paintTaskReturn();
    try {
      const admitted = await api.checkTaskReturnScope(fleet);
      if (!stillCurrent() || !sameReturnScope(scope, admitted)) return;
      const fresh = await api.jget(`/api/tasks?fleet=${encodeURIComponent(fleet)}`);
      if (!stillCurrent()) return;
      // A verified history continuation can cover a task outside the newest page.
      // Keep that coverage only while its source is readable and the admitted window is current.
      const inFreshBoard = boardProvesTask(fresh, id, scope, fleet);
      const currentSourceWithNoMatch = boardAdmitsSource(fresh, scope) && Array.isArray(fresh.data.tasks)
        && !fresh.data.tasks.some(task => task.task_id === id);
      const inLoadedHistory = () => currentSourceWithNoMatch && sameReturnScope(returnBoard, scope)
        && returnBoard.envelope.data?.task_page?.cursor && boardProvesTask(returnBoard.envelope, id, scope, fleet);
      if (!inFreshBoard && !inLoadedHistory()) throw new Error();
      const result = await api.jget(taskDetailURL(id, fleet));
      if (!stillCurrent()) return;
      if (!inFreshBoard && !inLoadedHistory()) throw new Error();
      const task = result?.state === "ok" ? result.data?.task : null;
      if (!matchesReturnTask(task, id, scope, fleet)) throw new Error();
      ++compositionEpoch;
      selected = { id, fleet, fleetUid:scope.fleetUid, hostUid:scope.hostUid };
      opener = returnButton; openerIdentity = { ...selected };
      renderDetail(task, false);
      $("task-detail-refresh").hidden = false;
      dialog.showModal(); $("task-detail-close").focus();
    } catch {
      if (stillCurrent()) returnNotice = "Couldn’t reopen that task. Refresh tasks to check current records.";
    } finally {
      if (ticket === returnEpoch) { returnBusy = false; paintTaskReturn(); }
    }
  };
  function revealNotice() {
    const line = $("work-notice");
    if (line.textContent && root.contains(document.activeElement)) line.scrollIntoView?.({block:"nearest"});
  }
  const row = () => context && target ? { ...(context.version === 2 ? { version: 2 } : {}), scope: context.scope, kind, target } : null;
  const requestContext = request => {
    const value = contextsByKind.get(request.kind);
    return value && (request.version === 2 ? value.version === 2 : value.version === 1)
      && scopeKey(value.scope) === scopeKey(request.scope) ? value : null;
  };
  const visibleRequest = request => requestContext(request) || (request.version === 2 && [...contextsByKind.values()].some(value =>
    ["workspace", "host", "fleet"].every(field => value.scope[field] === request.scope[field])))
    || retainedScopes.has(scopeKey(request.scope));
  const selectionKey = () => row() ? rowKey(row()) : "";
  // The lead: the one this context marks, else the one this team's task contexts name; otherwise its first bot.
  const leadId = c => (c.recipients.find(r => r.lead) || c.recipients.find(r => r.id === managerRecipient()) || c.recipients[0]).id;
  // A message target this view chose (the lead, else the first bot) until the person chooses a bot or writes.
  // Only a bot the person chose or wrote to is remembered for the team; a default is chosen again each time.
  let defaultTarget = null;
  function messageTarget(value) {
    const remembered = messageRecipients.get(scopeKey(value.scope));
    if (value.recipients.some(r => r.id === remembered)) return { recipient: remembered, task_id: null };
    return defaultTarget = { recipient: leadId(value), task_id: null };
  }
  const rememberRecipient = scope => target === defaultTarget ? messageRecipients.delete(scopeKey(scope))
    : messageRecipients.set(scopeKey(scope), target.recipient);
  const readDraft = () => row() ? state.draft(row()) : "";
  const roomLabel = value => api.roomLabel?.(value) || value;
  function paintComposer() {
    $("work-composer-label").textContent = target?.task_id ? kind === "feedback" ? "Task feedback" : "Ask team lead" : "Message";
    const inTasks = view === "tasks";
    // Rooms always keeps the message box's place at the bottom; where nothing can be sent it holds one line saying why.
    root.hidden = readOnlyWorkspaceEntry ? view !== "channel" : view !== "channel" && !inTasks;
    const toggle = $("work-composer-toggle");
    toggle.hidden = !inTasks;
    toggle.textContent = showTaskComposer ? "Hide messages and receipts" : "Show messages and receipts";
    toggle.setAttribute?.("aria-expanded", String(showTaskComposer));
    $("work-composer-content").hidden = inTasks && !showTaskComposer;
    $("work-composer-status").textContent = [$("work-body").value || retainedComposition?.text ? "Draft kept" : "",
      state.corruptStorage ? "Saved requests need attention" : state.storageError ? "Sending disabled" : ""].filter(Boolean).join(" · ");
  }
  function setView(next) {
    if (view === next) return;
    view = next;
    if (next !== "tasks") { ++returnEpoch; returnBusy = false; returnNotice = ""; }
    paintTaskReturn();
    showTaskComposer = false;
    paintComposer();
    paintAccess();
    if (view === "tasks" && root.contains(document.activeElement)) $("work-composer-toggle").focus();
  }
  $("work-composer-toggle").onclick = () => {
    if (view !== "tasks") return;
    showTaskComposer = !showTaskComposer;
    paintComposer();
  };
  const accessReaders = () => typeof api.sendAction === "function" && typeof api.actionReceipt === "function"
    ? [["message", api.interactionContext], ["nudge", typeof api.prepareAction === "function" ? api.nudgeContext : null],
      ["feedback", typeof api.prepareAction === "function" ? api.feedbackContext : null]].filter(([, read]) => typeof read === "function") : [];
  const missingAccess = () => accessReaders().filter(([action]) => !contextsByKind.has(action));
  const readsUnavailable = () => (channel && channel.state !== "ok") || (board && board.state !== "ok");
  const canRead = () => !!room && room !== "all" && !readsPaused && !readsUnavailable() && !sending;
  const canCheckAll = () => canRead() && !inFlight.size && !checkingReceipts.size && pendingDetail === null
    && !checkingTaskContexts.size && missingAccess().length > 0;
  // A message-access read needs only one readable team, no send and no message read already out. A receipt, a task
  // detail or a nudge or feedback read in flight has nothing to do with it, so none of them holds it up.
  const canCheckMessages = () => canRead() && !checkingTaskContexts.has("message")
    && missingAccess().some(([action]) => action === "message");
  const canCheckAccess = () => canCheckAll() || canCheckMessages();
  // Message access this page is still waiting for: one team, readable, neither granted nor refused.
  const messageWaiting = () => !!room && room !== "all" && !readsPaused
    && accessReaders().some(([action]) => action === "message")
    && !contextsByKind.has("message") && !deniedContexts.has("message");
  const rechecking = () => !!recheck && recheck.epoch === epoch && !recheck.done && messageWaiting();
  // Enough plain answers that "Checking…" would no longer be true: the 403 and 409 words keep their own lines.
  const answeredPlainly = () => noAnswerRoom === room && noAnswers >= NO_ANSWER_LIMIT && messageWaiting()
    && !messagePending && !manualCheck;
  const waitingNotice = () => !rechecking() || answeredPlainly() ? "Choose Check again to look once more."
    : messagePending ? "This page checks again on its own while your team gets ready."
    : "This page checks again on its own for a few minutes.";
  // Where messages stand in the Rooms view. "Turning on" only when the host said its grant is still being
  // written (messages_pending); a plain unavailable answer never claims messages are on their way.
  function messageStatus() {
    if (answeredPlainly()) return "Messages aren’t available for this team right now.";
    if (checkingTaskContexts.has("message"))
      return messagePending ? "Turning on messages for this team…" : "Checking for messages on this team…";
    if (deniedContexts.has("message"))
      return "Messages from this browser aren’t allowed for this team. Approve messages on the team’s computer, then choose Check again.";
    if (messagePending) return rechecking() ? "Turning on messages for this team…" : "Messages aren’t on for this team yet.";
    return rechecking() ? "Checking for messages on this team…" : "Messages aren’t available for this team right now.";
  }
  function paintAccess() {
    const readers = accessReaders(), missing = missingAccess();
    const messageSupported = readers.some(([action]) => action === "message");
    const messageAvailable = contextsByKind.has("message");
    const needsCheck = view === "channel" ? messageSupported && !messageAvailable : missing.length > 0;
    const riding = !!ride && !readsPaused && readsUnavailable();
    // The person gets the button only once the automatic rechecks have run out.
    $("work-check-access").hidden = (!needsCheck || rechecking() && !answeredPlainly())
      && document.activeElement !== $("work-check-access");
    $("work-check-access").disabled = !canCheckAccess();
    $("work-check-access").textContent = checkingTaskContexts.size && !answeredPlainly() ? "Checking…" : "Check again";
    $("work-access-help").hidden = readOnlyWorkspaceEntry || !room || room === "all" || view === "channel" && messageAvailable;
    $("work-access-room").textContent = `Current team: ${roomLabel(room || "All teams")}`;
    $("work-access-status").textContent = view === "channel"
      ? !messageSupported ? "Messaging isn’t supported in this view."
        : riding ? ride
        : readsPaused || readsUnavailable() ? "Check your team connection before checking message access."
        : messageStatus()
      : !room || room === "all" ? "Choose one team to check its action access."
      : riding ? ride
      : readsPaused ? "Session access is paused. Check your session in Hosts first."
      : readsUnavailable() ? "Team reads are disconnected or unavailable. This does not prove local approval is missing. Check Hosts first."
      : !readers.length ? "This view does not support browser actions. Reading does not grant action access."
      : [["message", "Messages"], ["nudge", "Nudges"], ["feedback", "Task feedback"]].map(([action, label]) =>
        `${label}: ${contextsByKind.has(action) ? "available" : checkingTaskContexts.has(action) ? "checking" : deniedContexts.has(action) ? "not authorized" : readers.some(([key]) => key === action) ? "unavailable" : "not supported in this view"}.`).join(" ");
    paintAvailability();
  }
  // The composer's tag and its "unavailable" line. In Rooms, while messages are not available for one team, the
  // access status line alone says where they stand; other actions' refusals (a messages-only approval refuses
  // nudges and feedback) are not news there.
  function paintAvailability() {
    const usable = !!context && !!target;
    const messageExplained = view === "channel" && !!room && room !== "all" && !contextsByKind.has("message")
      && accessReaders().some(([action]) => action === "message");
    $("work-mode").textContent = context?.simulation ? "EXAMPLE · NO REAL BOT DELIVERY"
      : messageExplained && !deniedContexts.has("message") ? ""
      : !contextsByKind.size && checkingTaskContexts.size ? "CHECKING ACTION ACCESS" : !contextsByKind.size && deniedContexts.size ? "ACTION NOT AUTHORIZED" : "";
    $("work-unavailable").textContent = usable ? "" : readOnlyWorkspaceEntry ? "This view is read-only. Messages can’t be sent from here."
      : contextsByKind.has("feedback")
      ? "Open a task to give feedback to the lead. This does not approve or change the task."
      : contextsByKind.has("nudge") ? "Open a task to ask its team lead about it. This does not approve or complete work."
      : messageExplained ? ""
      : checkingTaskContexts.size ? "Checking task action access…"
      : deniedContexts.size ? deniedNote
      : "Browser actions are unavailable for this view. Check the task and activity panels for read status.";
  }
  const recipientLabel = request => requestContext(request)?.recipients.find(r => r.id === request.target.recipient)?.label || request.target.recipient;
  function saveDraft() {
    if (!row()) return;
    try { state.draft(row(), $("work-body").value); }
    catch (error) { notice = error.message; }
  }
  function retainPresentation() {
    for (const value of contextsByKind.values()) retainedScopes.add(scopeKey(value.scope));
    const selection = row();
    if (selection && $("work-body").value) retainedComposition = {
      row: selection, text: $("work-body").value,
      label: `${kind} to ${context.recipients.find(r => r.id === target.recipient)?.label || target.recipient}${target.task_id ? ` · task ${targetTitle || target.task_id}` : ""}`,
    };
  }
  // Selection only: authority must already be admitted for this exact room.
  // No context probe, task preparation, submission or receipt lookup lives here.
  function canSelectMessageRecipient(identity) {
    const message = contextsByKind.get("message");
    const actor = typeof identity?.uid === "string" && identity.uid.match(/^(?:([a-z][a-z0-9-]{0,31})::)?actor_[0-9a-f]{32}$/);
    const fleet = typeof identity?.fleet_uid === "string" && identity.fleet_uid.match(/^(?:([a-z][a-z0-9-]{0,31})::)?fleet_[0-9a-f]{32}$/);
    // Connected roster and action identities keep the same source qualifier.
    // Never strip it to compare a bot from another computer with this grant.
    const source = actor?.[1];
    return !!message && message.version === 1 && message.actions.includes("message")
      && identity?.current === true && identity.provisional === false
      && !!actor && !!fleet && source === fleet[1]
      && (!source || typeof identity.fleet === "string" && identity.fleet.startsWith(source + " / ")
        && message.scope.host.startsWith(source + "::host_"))
      && typeof identity.alias === "string" && identity.alias.length > 0
      && identity.fleet === room && message.room === room && message.scope.fleet === room
      && message.recipients.some(recipient => recipient.id === identity.uid);
  }
  function selectMessageRecipient(identity, options) {
    if (!canSelectMessageRecipient(identity)) return false;
    const scope = contextsByKind.get("message").scope;
    const composed = composeMessage(identity.uid, options);
    if (composed) onMessageRecipientActivate?.({id:identity.uid, scope});
    return composed;
  }
  function managerRecipient() {
    const message = contextsByKind.get("message");
    if (!message?.actions.includes("message")) return null;
    const leads = [...new Set(["feedback","nudge"].flatMap(action => {
      const value = contextsByKind.get(action);
      return value?.version === 2 && ["workspace","host","fleet"].every(key => value.scope[key] === message.scope[key])
        ? value.recipients.filter(r => r.lead === true).map(r => r.id) : [];
    }))];
    return leads.length === 1 && message.recipients.some(r => r.id === leads[0]) ? leads[0] : null;
  }
  function composeMessage(recipient, {focus = true} = {}) {
    saveDraft(); ++compositionEpoch;
    context = contextsByKind.get("message"); kind = "message"; targetTitle = null;
    target = { recipient, task_id: null };
    messageRecipients.set(scopeKey(context.scope), recipient);
    opener = null; openerIdentity = null;
    closeDetail(); notice = ""; showTaskComposer = true;
    paint({ restoreDraft: true });
    if (focus) $("work-body").focus();
    return true;
  }
  // The person's sends as their own bubbles: Sending, then Sent, then Delivered; Not sent with Try again; or an
  // unknown outcome with Check. A saved request from before a reload has no text here and can be checked or discarded.
  const MARKS = { sending: ["Sending", "pend"], sent: ["Sent", "pend"], delivered: ["Delivered", "ok"],
    not_sent: ["Not sent", "bad"], unknown: ["Outcome unknown", "bad"] };
  let pendingMarkup = null;
  function pendingRows() {
    const busy = id => inFlight.has(id) || checkingReceipts.has(id);
    const button = (data, id, text, disabled = busy(id)) =>
      `<button class="pill ghost" type="button" data-${data}="${esc(id)}"${disabled ? " disabled" : ""}>${text}</button>`;
    const saved = new Set(state.pending.map(p => p.request_id));
    const mine = [...outbox.values()].filter(entry => entry.request.scope.fleet === room);
    const earlier = state.pending.filter(p => visibleRequest(p) && !outbox.has(p.request_id));
    const markup = mine.map(({ request, body, status, note }) => {
      const id = request.request_id;
      const [label, tone] = checkingReceipts.has(id) ? ["Checking…", "pend"] : MARKS[status] || MARKS.unknown;
      const check = button("request", id, "Check", busy(id) || !requestContext(request));
      const actions = status === "not_sent" ? button("retry", id, "Try again")
        : (status === "unknown" || status === "sent") && saved.has(id) ? check + button("discard", id, "Discard")
        : status === "unknown" ? check : "";
      return `<div class="pending-action outbox-message outbox-${status}" data-outbox="${esc(id)}"><div>
        <p class="outbox-body">${esc(body)}</p><small class="delivery ${tone}">${esc(`${label} · to ${recipientLabel(request)}`)}</small>
        ${note ? `<p class="note">${esc(note)}</p>` : ""}${(status === "unknown" || status === "sent") && !requestContext(request)
          ? '<p class="note">Outcome remains unknown; reconnect with the same access to check it. Nothing was resent.</p>' : ""}</div>${actions}</div>`;
    }).join("") + earlier.map(p => `<div class="pending-action outbox-message outbox-unknown"><div>
        <p class="outbox-body">An earlier ${esc(p.kind)} to ${esc(recipientLabel(p))}${p.target.task_id ? ` · task ${esc(p.target.task_id)}` : ""}</p>
        <small class="delivery bad">Outcome unknown · sent ${esc(ago(p.submitted_at))}</small>
        ${!requestContext(p) ? '<p class="note">Retained request from prior access. Outcome remains unknown; reconnect with the same access to check it. Nothing was resent.</p>' : ""}</div>
      ${button("request", p.request_id, "Check", busy(p.request_id) || !requestContext(p))}${button("discard", p.request_id, "Discard")}</div>`).join("")
      + [...state.discarded.values()].filter(p => requestContext(p))
        .map(p => `<p class="note">Discarded locally · ${esc(p.kind)} to ${esc(recipientLabel(p))}${p.target.task_id ? ` · task ${esc(p.target.task_id)}` : ""} · ${esc(p.request_id)}. Outcome unknown; this ID is retained only until this tab reloads.</p>`).join("");
    // Unchanged rows are left alone, so a repaint keeps focus on their buttons.
    if (markup !== pendingMarkup) $("work-pending").innerHTML = pendingMarkup = markup;
  }
  // A retained read reference is presentation only: never rebuild an action
  // target or refresh its preconditions when opening context from the composer.
  const canOpenComposerTask = () => !!composerTask && !readsPaused
    && composerTask.epoch === epoch && composerTask.room === room
    && composerTask.context === context && composerTask.target === target
    && (!channel || channel.state === "ok");
  function paintRecipients(usable) {
    const picker = $("work-recipient"), choices = $("work-recipient-choices");
    const recipients = usable ? context.recipients : [];
    const label = r => r.label + (r.lead && r.label.toLowerCase() !== "lead" ? " · lead" : "");
    const markup = recipients.map(r => `<label class="work-recipient-pill" title="${esc(label(r))}">
        <input type="radio" name="work-recipient" data-recipient-choice="true" value="${esc(r.id)}">
        <span>${esc(label(r))}</span></label>`).join("");
    const changed = markup !== recipientMarkup;
    const restoreFocus = changed && document.activeElement && choices.contains(document.activeElement);
    if (changed) { choices.innerHTML = markup; recipientMarkup = markup; }
    picker.disabled = !usable || kind !== "message";
    for (const choice of choices.querySelectorAll("[data-recipient-choice]")) {
      choice.checked = choice.value === target.recipient;
      if (!choice.checked || picker.disabled) continue;
      if (restoreFocus) choice.focus({preventScroll:true});
      if ((changed || shownRecipient !== choice.value) && choice.parentElement) {
        // Keep the selection visible by moving only the chip strip.
        const pill = choice.parentElement.getBoundingClientRect();
        const strip = choices.getBoundingClientRect();
        if (pill.left < strip.left) choices.scrollLeft += pill.left - strip.left;
        else if (pill.right > strip.right) choices.scrollLeft += pill.right - strip.right;
      }
    }
    shownRecipient = usable && kind === "message" ? target.recipient : null;
  }
  function paint({ restoreDraft = false } = {}) {
    const usable = !!context && !!target;
    paintAccess();
    $("work-manager").hidden = !managerRecipient();
    $("work-form").hidden = !usable;
    $("work-open-task").hidden = !usable || !target.task_id;
    $("work-open-task").disabled = !canOpenComposerTask();
    $("work-scope").textContent = roomLabel(context ? context.scope.fleet : (room || "All teams"));
    paintRecipients(usable);
    if (usable) {
      $("work-task").textContent = target.task_id ? `Task: ${targetTitle || target.task_id}` : "";
      $("work-reset").hidden = !target.task_id || !contextsByKind.has("message");
      $("work-label").textContent = kind === "feedback" ? "Feedback on this task" : kind === "nudge" ? "Ask the team lead about this task (not approval)" : "Message";
      const recipient = context.recipients.find(r => r.id === target.recipient)?.label || target.recipient;
      $("work-mode-note").textContent = kind === "message" ? ""
        : kind === "feedback" ? `Feedback to ${recipient} about ${targetTitle || target.task_id}. This does not approve, reopen or change the task.`
        : `Question to ${recipient} about ${targetTitle || target.task_id}. This does not approve or complete the task.`;
      $("work-send").textContent = sending ? "Sending…" : kind === "nudge" ? "Ask team lead" : kind === "feedback" ? "Send feedback" : "Send message";
      $("work-send").disabled = sending || !context.actions.includes(kind) || !!state.unresolved(row()) || state.storageError;
      if (restoreDraft) $("work-body").value = readDraft();
    } else $("work-send").disabled = true;
    if (retainedComposition && usable && rowKey(retainedComposition.row) === selectionKey()) retainedComposition = null;
    const retained = retainedComposition;
    const showingRetained = !!retained;
    $("work-retained").hidden = !showingRetained;
    $("work-retained-label").textContent = showingRetained
      ? `Retained ${retained.label} draft. Reconnect and select its recipient or task again before any new submission. Check any pending request's receipt first.` : "";
    $("work-retained-body").value = showingRetained ? retained.text : "";
    $("work-notice").textContent = usable && state.storageError
      ? "This tab cannot safely save or read pending receipts. Sending is disabled; existing requests were not resent."
      : notice;
    $("work-recoverable").innerHTML = state.corruptStorage && state.recoverable.length
      ? '<p class="note">Readable saved request IDs from this tab. Copy any needed IDs before clearing the damaged records.</p>'
        + state.recoverable.map(p => `<p class="note">${esc(roomLabel(p.scope.fleet))} · ${esc(p.kind)} to ${esc(recipientLabel(p))}${p.target.task_id ? ` · task ${esc(p.target.task_id)}` : ""} · ${esc(p.request_id)}</p>`).join("")
      : "";
    $("work-clear-saved").hidden = !state.corruptStorage;
    pendingRows();
    const receipts = $("work-receipts");
    receipts.hidden = !showingRetained && !state.corruptStorage && !$("work-recoverable").innerHTML;
    if (receipts.hidden) receipts.open = false;
    $("work-receipt-label").textContent = showingRetained ? "Saved draft and requests" : "Saved requests";
    paintComposer();
    onActionsChange();
  }
  function closeDetail() {
    permissions.close();
    ++detailEpoch; pendingDetail = null; detailSnapshot = null; conversation = null;
    paintAccess();
    $("task-detail-content").innerHTML = "";
    if (dialog.open) dialog.close();
    selected = null;
  }
  function invalidate(message = "Message access is unavailable. Your draft is kept. Check the task and activity panels for read status.", expectedScope, affectedKind, expectedRecipient) {
    if (affectedKind === "permission") { permissions.pause(expectedScope); return; }
    if (affectedKind) {
      const affected = contextsByKind.get(affectedKind);
      if (!affected || (expectedScope && scopeKey(expectedScope) !== scopeKey(affected.scope))
        || (expectedRecipient && !affected.recipients.some(recipient => recipient.id === expectedRecipient))) return;
      retainPresentation();
      if (kind === affectedKind) {
        saveDraft(); ++compositionEpoch;
        if (kind === "message" && target?.task_id === null) rememberRecipient(affected.scope);
        context = null; target = null; targetTitle = null; $("work-body").value = "";
        // Restore the independent message draft without retargeting a task action.
        if (["nudge", "feedback"].includes(affectedKind)) {
          kind = "message";
          const messageContext = contextsByKind.get("message");
          if (messageContext) {
            context = messageContext;
            target = messageTarget(context);
            $("work-body").value = readDraft();
          }
        }
      }
      contextsByKind.delete(affectedKind); deniedContexts.delete(affectedKind);
      const readContext = taskContextReader(affectedKind);
      if (typeof readContext === "function") checkingTaskContexts.add(affectedKind);
      notice = affectedKind === "feedback" ? "Task feedback access is unavailable. Your comment is kept. Check the task panel for read status." : affectedKind === "nudge" ? "Task nudge access is unavailable. Your reason is kept. Check the task panel for read status." : message || "Message access is unavailable. Your draft is kept. Check the task panel for read status.";
      updateDetailActions(); paint();
      if (typeof readContext === "function") {
        const token = epoch, retry = (actionRefreshEpochs.get(affectedKind) || 0) + 1, selectedRoom = room;
        actionRefreshEpochs.set(affectedKind, retry);
        // One read-only recovery per scoped refusal. Context refusals do not
        // call invalidate, and this result never restores a task target or sends.
        Promise.resolve().then(() => token === epoch && retry === actionRefreshEpochs.get(affectedKind)
          ? readContext(selectedRoom) : null).then(value => {
          if (token !== epoch || retry !== actionRefreshEpochs.get(affectedKind) || contextsByKind.has(affectedKind)) return;
          if (!validTaskActionContext(value, affectedKind) || value.room !== selectedRoom || value.scope.fleet !== selectedRoom
              || typeof api.prepareAction !== "function" || typeof api.sendAction !== "function"
              || typeof api.actionReceipt !== "function") return;
          contextsByKind.set(affectedKind, retainContext(value));
          updateDetailActions();
          if (selected) $("task-detail-refresh").hidden = false;
          paint(); // Do not overwrite a message composed while recovery was pending.
        }).catch(() => {}).finally(() => {
          if (token !== epoch || retry !== actionRefreshEpochs.get(affectedKind)) return;
          checkingTaskContexts.delete(affectedKind); updateDetailActions(); paint();
        });
      }
      return;
    }
    if (expectedScope && (!context || scopeKey(expectedScope) !== scopeKey(context.scope))) return;
    saveDraft();
    retainPresentation();
    if (context?.actions.includes("message") && kind === "message" && target?.task_id === null)
      rememberRecipient(context.scope);
    ++epoch; stopRechecks(); messagePending = false;
    contextsByKind.clear(); deniedContexts.clear(); checkingTaskContexts.clear(); ++compositionEpoch;
    context = null; target = null; targetTitle = null;
    closeDetail();
    $("work-body").value = "";
    notice = message;
    paint();
  }
  function pause() {
    readsPaused = true;
    clearTaskReturn();
    invalidate("Session access is paused. Actions are disabled until your session is checked again; your draft is kept.");
  }
  function acceptContext(value, taskKind, error, token, selectedRoom) {
    if (token !== epoch) return;
    const action = taskKind || "message";
    checkingTaskContexts.delete(action);
    if (error?.code === "action_not_authorized") deniedContexts.add(action);
    else deniedContexts.delete(action);
    if (!taskKind) messagePending = error?.code === "messages_pending";
    const valid = selectedRoom !== "all" && (taskKind ? validTaskActionContext(value, taskKind) : validContext(value))
      && value.room === selectedRoom && value.scope.fleet === selectedRoom
      && typeof api.sendAction === "function" && typeof api.actionReceipt === "function"
      && (!taskKind || typeof api.prepareAction === "function");
    if (!taskKind && valid) stopRechecks(); // Access arrived, by a person's check or the schedule: nothing left to read.
    if (!taskKind) {
      // Only a plain empty answer while the team reads fine counts; access, a refusal or "not yet" starts the count over.
      const refusal = ["action_not_authorized", "messages_pending"].includes(error?.code);
      const counts = !readsPaused && !readsUnavailable() && noAnswerRoom === selectedRoom;
      noAnswers = valid || refusal ? 0 : counts ? noAnswers + 1 : noAnswers;
    }
    if (valid) {
      value = retainContext(value);
      retainedScopes.add(scopeKey(value.scope));
      for (const action of value.actions) if (taskKind || value.simulation || action === "message") contextsByKind.set(action, value);
      if (kind === "message" && contextsByKind.has("message") && !target) {
        context = contextsByKind.get("message");
        target = messageTarget(context);
        paint({ restoreDraft: true });
      } else if (taskKind && kind === "message" && target && target === defaultTarget && context === contextsByKind.get("message")
          && !$("work-body").value && !sending && leadId(context) !== target.recipient) {
        // A lead first named by a task context takes over a default the person has not changed or written to.
        ++compositionEpoch; target = defaultTarget = { recipient: leadId(context), task_id: null };
        paint({ restoreDraft: true });
      }
      notice = value.simulation ? "Example actions are recorded only by the test service. No real agents receive them." : "";
    } else {
      // No message access and no refusal (the host's "not yet", or a plain unavailable answer): read again
      // on a bounded schedule rather than waiting for a click.
      if (!taskKind && error?.code !== "action_not_authorized") startRechecks();
      if (!contextsByKind.size) notice = selectedRoom === "all" ? "Choose a team to see its available actions."
        : checkingTaskContexts.size && !rechecking() ? "Checking available actions…"
        : messageWaiting() || !deniedContexts.size ? waitingNotice() : "";
    }
    if (selected) { $("task-detail-refresh").hidden = false; updateDetailActions(); }
    paint(); // An unrelated context result must not replace an authored draft.
  }
  function setRoom(fleet, {keepDetail = false} = {}) {
    saveDraft();
    if (room === (fleet || "all")) retainPresentation();
    else { retainedScopes.clear(); retainedComposition = null; $("work-receipts").open = false; }
    if (context?.actions.includes("message") && kind === "message" && target?.task_id === null)
      rememberRecipient(context.scope);
    const token = ++epoch, selectedRoom = fleet || "all";
    // The same team read again (a refreshed connection) keeps its place in the bounded schedule and its count of
    // empty answers, so repeated refreshes can neither restart the schedule nor bring "Checking…" back each time.
    // A carry not yet taken up (no empty answer since the last refresh) stays for this team.
    recheckCarry = room !== selectedRoom ? null
      : recheck ? { room: selectedRoom, step: recheck.done ? RECHECK_DELAYS.length : recheck.step }
      : recheckCarry?.room === selectedRoom ? recheckCarry : null;
    if (noAnswerRoom !== selectedRoom) { noAnswerRoom = selectedRoom; noAnswers = 0; }
    stopRechecks(); messagePending = false;
    ++compositionEpoch; room = selectedRoom; readsPaused = false;
    contextsByKind.clear(); deniedContexts.clear(); checkingTaskContexts.clear(); context = null; target = null; targetTitle = null; kind = "message";
    if (typeof api.interactionContext === "function") checkingTaskContexts.add("message");
    if (selectedRoom !== "all") for (const action of ["nudge", "feedback"])
      if (typeof taskContextReader(action) === "function") checkingTaskContexts.add(action);
    if (!keepDetail) { board = null; channel = null; clearTaskReturn(); closeDetail(); }
    else if (pendingDetail) { ++detailEpoch; pendingDetail = null; detailSnapshot = null; conversation = null; showDetailUnavailable(null); } $("work-body").value = "";
    notice = "Checking available actions…"; paint();
    if (keepDetail && detailSnapshot) void permissions.show($("task-permissions"),detailSnapshot.task);
    Promise.resolve().then(() => token === epoch ? api.interactionContext?.(selectedRoom) : null)
      .then(value => acceptContext(value, null, null, token, selectedRoom)).catch(error => acceptContext(null, null, error, token, selectedRoom));
    // Keep one task-context read in flight per room alongside the message read.
    Promise.resolve().then(async () => {
      for (const action of ["nudge", "feedback"]) {
        if (token !== epoch) return;
        const readContext = taskContextReader(action);
        if (typeof readContext !== "function") continue;
        try { acceptContext(await readContext(selectedRoom), action, null, token, selectedRoom); }
        catch (error) { acceptContext(null, action, error, token, selectedRoom); }
      }
    });
  }
  function showDetailUnavailable(...block) {
    paintAccess();
    permissions.close();
    $("task-detail-content").innerHTML = '<h2 id="task-detail-title">Task details are unavailable</h2>' + stateBlock(...block);
  }
  function detail() {
    if (!selected) return;
    permissions.close();
    const token = ++detailEpoch, selection = selected; pendingDetail = null; detailSnapshot = null; conversation = null;
    const content = $("task-detail-content");
    // Read at call time: a late reply must see the board as it is then.
    const boardTask = () => board?.state === "ok" ? board.data.tasks.find(t => t.task_id === selection.id && (t.fleet || "") === selection.fleet) : null;
    if (!selection.fleet) {
      const task = boardTask();
      if (task && typeof api.mountSessionControls !== "function") renderDetail(task, true);
      else showDetailUnavailable("unknown", null, "This task has no recorded team. Full detail cannot be authorized in this view.");
      return;
    }
    if (typeof api.jget !== "function") {
      // Older injected transports can show their board snapshot, explicitly
      // labelled. Never fall back after a real detail request was refused.
      const task = boardTask();
      if (task && !selection.fleetUid) renderDetail(task, true);
      else showDetailUnavailable("unavailable");
      return;
    }
    content.innerHTML = '<h2 id="task-detail-title">Task details</h2>' + stateBlock("loading");
    const url = taskDetailURL(selection.id, selection.fleet);
    const scope = returnScope();
    pendingDetail = token;
    paintAccess();
    Promise.resolve().then(() => token === detailEpoch && selected === selection ? api.jget(url) : null).then(envelope => {
      if (token !== detailEpoch || selected !== selection) return;
      pendingDetail = null;
      const task = envelope?.state === "ok" ? envelope.data?.task : null;
      if (!task || task.task_id !== selection.id || task.fleet !== selection.fleet
          || (selection.fleetUid && task.fleet_uid !== selection.fleetUid)) {
        const previous = boardTask();
        // Legacy/synthetic read transports may not implement this route yet.
        // A protected transport refusal must never redisplay stale private data.
        const fallback = !selection.fleetUid && !task && previous && typeof api.mountSessionControls !== "function"
          && !["denied", "not_found", "invalid", "unknown"].includes(envelope?.state);
        if (fallback) renderDetail(previous, true, envelope || {state:"disconnected"});
        else showDetailUnavailable(task ? "unknown" : envelope?.state || "disconnected",
          envelope?.provenance, envelope?.remediation);
        return;
      }
      renderDetail(task, false);
      void rememberTaskReturn(task, selection, scope);
    }).catch(() => {
      if (token !== detailEpoch || selected !== selection) return;
      pendingDetail = null;
      showDetailUnavailable("disconnected");
    });
  }
  function historyWindow(label, window) {
    return window?.truncated ? `<p class="note">${esc(label)}: showing ${esc(window.shown)} most recent of ${esc(window.total)} recorded entries.</p>` : "";
  }
  function recordIds(entries) {
    const visible = entries.filter(([, value]) => value);
    if (!visible.length) return "";
    return `<details class="task-record-details"><summary>Record identifiers</summary><dl class="task-facts">${visible
      .map(([label, value]) => `<dt>${esc(label)}</dt><dd>${esc(value)}</dd>`).join("")}</dl></details>`;
  }
  function eventDetails(event) {
    if (typeof event.detail !== "string") return "";
    let fields = null;
    try { const value = JSON.parse(event.detail); if (value && typeof value === "object" && !Array.isArray(value)) fields = value; } catch {}
    const prose = ["summary", "reason", "question"].filter(key => typeof fields?.[key] === "string")
      .map(key => `<p class="note">${esc(key[0].toUpperCase() + key.slice(1))}</p><pre class="task-record-body">${esc(fields[key])}</pre>`).join("");
    return prose + `<details class="task-record-details"><summary>Recorded event details</summary><pre class="task-record-body">${esc(event.detail)}</pre></details>`;
  }
  function events(rows) {
    return (rows || []).map(e => {
      const actor = e.actor_short && e.actor_short !== e.actor_uid ? e.actor_short : e.actor_alias || (e.actor_uid ? "Actor not resolved" : "");
      return `<li><b>${esc((e.event || "Recorded event").replaceAll("_", " "))}</b> · ${esc(ago(e.occurred_at))}
        ${actor ? ` · ${esc(actor)}` : ""}${eventDetails(e)}
        ${recordIds([["Event", e.event_id], ["Actor", e.actor_uid], ["Assignment", e.assignment_id]])}</li>`;
    }).join("");
  }
  function assigneeLabel(assignment) {
    if (!assignment) return "No current assignment";
    return assignment.assignee_short && assignment.assignee_short !== assignment.assignee_uid
      ? assignment.assignee_short : assignment.assignee_alias || "Assignee not resolved";
  }
  function recordedResult(task) {
    const closed = ["completed", "failed", "cancelled"].includes(task.state);
    const event = closed ? task.terminal_event : task.last_event || task.history?.at(-1);
    const prose = row => {
      let fields;
      try { fields = JSON.parse(row?.detail); } catch {}
      if (!fields || typeof fields !== "object" || Array.isArray(fields)) return null;
      return [fields.summary, fields.reason].find(text => typeof text === "string" && text.trim()) || null;
    };
    let text = prose(event);
    if (!text && closed && typeof event?.event_id === "string" && event.event_id) {
      // A terminal projection can omit detail. Only that exact frozen event's
      // history row can supply it; later progress is never a terminal result.
      const same = row => row.event_id === event.event_id
        && ["event", "task_id", "assignment_id"].every(key => !Object.hasOwn(event, key)
          || !Object.hasOwn(row, key) || row[key] === event[key])
        && [event, row].every(value => !Object.hasOwn(value, "task_id") || value.task_id === task.task_id);
      text = prose(task.history?.find(same));
    }
    if (!text) return `<p class="detail-empty">${closed ? "Result" : "Update"} text is not available in this snapshot. Check the recorded reports and history.</p>`;
    const preview = graphemePrefix(text, 1000);
    if (preview === text) return `<pre class="task-record-body task-result">${esc(text)}</pre>`;
    return `<details class="task-record-details task-result-disclosure"><summary>Read full ${closed ? "result" : "update"}</summary><pre class="task-record-body task-result">${esc(text)}</pre></details>
      <div class="task-result-preview"><p class="note">${closed ? "Result" : "Update"} excerpt (first 1,000 characters).</p>
      <pre class="task-record-body task-result">${esc(preview)}…</pre></div>`;
  }
  function paintPermissionSummary(summary) {
    const status = $("task-permission-summary");
    if (!status) return;
    if (status.textContent !== summary) status.textContent = summary;
    status.hidden = !summary;
  }
  function renderDetail(task, boardOnly, unavailable = null) {
    paintAccess();
    const content = $("task-detail-content");
    const lastEvent = task.last_event || task.history?.at(-1);
    const assignment = task.current_assignment;
    const factsAfterResult = task.state === "completed" && task.resolved === true && !boardOnly && !unavailable;
    const assignmentFacts = `<dl class="task-facts"><dt>Assigned to</dt><dd>${esc(assigneeLabel(assignment))}</dd>
      <dt>Last recorded action</dt><dd>${esc(lastEvent?.event || "No action recorded")} · ${esc(ago(lastEvent?.occurred_at))}</dd>
      <dt>Current assignment delivery</dt><dd>${esc(!assignment ? "No current assignment to check."
        : task.delivery?.integrity || "Delivery of the current assignment is not confirmed in this view.")}</dd></dl>`;
    content.innerHTML = `<p class="eyebrow">${esc(roomLabel(task.fleet || "Team not recorded"))} · TASK</p>
      <h2 id="task-detail-title">${esc(task.title || "Recorded task")}</h2>
      <p class="task-state"><b>${esc(task.state || "State unknown")}</b></p>
      <p id="task-permission-summary" class="task-question" role="status" hidden></p>
      ${unavailable ? stateBlock(unavailable.state || "unavailable", unavailable.provenance, unavailable.remediation) : ""}
      ${factsAfterResult ? "" : assignmentFacts}
      ${task.attention_question || task.attention_reason?.includes("escalated") ? `<div class="task-question"><b>Needs your input</b><pre class="task-record-body">${esc(task.attention_question || "The question was not recorded.")}</pre></div>` : ""}
      ${task.resolved === false ? '<p class="task-question">Task history has unresolved links. Its result cannot be treated as confirmed.</p>' : ""}
      ${boardOnly ? '<p class="note">Showing a limited board snapshot. Full task detail is unavailable in this view.</p>' : `
      <h3>${["completed", "failed", "cancelled"].includes(task.state) ? "Recorded result" : "Latest recorded update"}</h3>${recordedResult(task)}
      <h3>Review evidence</h3>
      <p><b>Review status: Unknown</b></p>
      <p class="note">Verification requires a recorded link between the exact result version and an independent reviewer.</p>
      ${task.reports_window?.truncated ? '<p class="note">Some recorded reports are outside this bounded view.</p>' : ""}
      <div id="task-recorded-reports"></div>`}
      ${factsAfterResult ? assignmentFacts : ""}
      <h3>Feedback and conversation</h3><p class="note">Comments and replies appear first; recorded reports follow. This is the recent channel window, not a complete task history.</p>
      <button id="task-conversation-update" class="pill ghost" type="button" hidden>New conversation available</button>
      <p id="task-lineage-note" class="note" hidden></p>
      <div id="task-reports"></div>
      ${readOnlyWorkspaceEntry ? "" : `<div class="task-detail-actions"><button class="pill" type="button" data-kind="feedback">Give feedback</button>
      <button class="pill ghost" type="button" data-kind="nudge">Nudge task</button></div>`}
      <p class="note" id="task-action-note"></p>
      ${boardOnly ? "" : `<div id="task-permissions"></div>
      <details class="task-record-details"><summary>Task details and history</summary>
      ${recordIds([["Task", task.task_id], ["Team", task.fleet_uid], ["Created by", task.created_by_alias || task.created_by_uid]])}
      <h3>Task description</h3>${task.body === null || task.body === undefined ? '<p class="detail-empty">A separate task description is not available in this snapshot. Use the title, recorded result and conversation for context.</p>' : `<pre class="task-record-body">${esc(task.body)}</pre>`}
      <h3>Assignments</h3>${historyWindow("Assignments", task.assignments_window)}
      ${(task.assignments || []).map(a => `<details class="task-assignment"><summary>${esc(assigneeLabel(a))} · ${esc(a.state)}</summary>
        ${recordIds([["Assignment", a.assignment_id], ["Assignee", a.assignee_uid], ["Assigned by", a.assigned_by_uid], ["Dispatch message", a.dispatch_message_id]])}
        <p class="note">Assigned by ${esc(a.assigned_by_short && a.assigned_by_short !== a.assigned_by_uid ? a.assigned_by_short : a.assigned_by_alias || "an unresolved actor")} · expected by ${esc(a.expected_by || "not recorded")}</p>
        ${historyWindow("Assignment history", a.history_window)}<ol class="task-history">${events(a.history)}</ol></details>`).join("") || '<p class="detail-empty">No assignment was recorded.</p>'}
      <h3>Task history</h3>${historyWindow("Task history", task.history_window)}<ol class="task-history">${events(task.history)}</ol>
      ${(task.issues || []).length ? `<h3>History issues</h3><ul>${task.issues.map(i => `<li>${esc(i.code)}${i.blocking ? " · unresolved" : " · historical"}</li>`).join("")}</ul>` : ""}
      ${task.issues_window?.truncated ? '<p class="note">Additional history issues are omitted from this bounded view.</p>' : ""}</details>`}
      <p class="note">Task state, history, recorded reports and action selection are a snapshot. Use Refresh to read them again.</p>`;
    paintPermissionSummary(taskPermissionSummary(task));
    detailSnapshot = { task: Object.freeze({ ...task, ...(Object.hasOwn(task, "current_assignment")
      ? { current_assignment: task.current_assignment && Object.freeze({ ...task.current_assignment }) } : {}) }), boardOnly };
    if (!boardOnly) void permissions.show($("task-permissions"),task);
    const recorded = $("task-recorded-reports");
    if (recorded) {
      const threads = task.report_threads?.filter(t => t.work_item_id === task.task_id);
      if (threads?.length) recorded.replaceChildren(...threads.map(t => renderThread(t)));
      else recorded.innerHTML = `<p class="detail-empty">${threads ? "No recorded reports are available in this view." : "Recorded reports are unavailable in this response."}</p>`;
    }
    const selection = selected, token = detailEpoch;
    $("task-conversation-update").onclick = () => {
      if (selected !== selection || token !== detailEpoch) return;
      updateConversation(true);
    };
    updateConversation();
    updateDetailActions();
  }
  function updateConversation(explicit = false) {
    if (!selected || !detailSnapshot || detailSnapshot.task.task_id !== selected.id
        || (detailSnapshot.task.fleet || "") !== selected.fleet) return;
    const reports = $("task-reports"), button = $("task-conversation-update"), lineageNote = $("task-lineage-note");
    // The channel is the admitted current-room read. Task IDs are opaque,
    // shared across that room's cross-fleet threads; never infer from aliases.
    const ok = channel?.state === "ok";
    const threads = ok ? channel.data.threads.filter(t => t.work_item_id === selected.id).map(thread => {
      const followup = message => ["chat", "answer", "question"].includes(message.message_class);
      return { ...thread, messages: [...thread.messages.filter(followup), ...thread.messages.filter(message => !followup(message))] };
    }) : [];
    // These diagnostics describe the entire admitted room window. They do not
    // identify an affected task, and numeric detail/reasons do not change copy.
    const unresolved = ok && Number.isSafeInteger(channel.data.lineage?.unresolved_threads)
      && channel.data.lineage.unresolved_threads > 0;
    // A thread names the message viewer's own side "You" (app.js speakerName), so a changed viewer redraws it.
    const viewer = messageHistoryContext()?.viewerActorUid ?? null;
    const signature = JSON.stringify(ok ? [threads, unresolved, viewer] : [channel?.state, channel?.provenance, channel?.remediation]);
    const active = document.activeElement, held = active === button || reports.contains(active) || lineageNote.contains(active);
    // Hiding the focused button or clearing a focused message would drop focus
    // to the page. Keep it on the region; never take it from elsewhere.
    const settle = keepFocus => {
      button.hidden = true;
      if (keepFocus && document.activeElement !== reports) { reports.tabIndex = -1; reports.focus(); }
    };
    if (conversation?.signature === signature) { settle(active === button); return; }
    // Focus on the region itself (left there by an explicit update) survives
    // replacement; only focus or selected text inside it would be lost.
    const reading = (active !== reports && (reports.contains(active) || lineageNote.contains(active)))
      || selectionTouches(reports) || selectionTouches(lineageNote);
    // Source loss clears stale text even during interaction. Healthy updates
    // wait for explicit consent when focus or a text selection would be lost.
    if (!explicit && ok && reading) { button.hidden = false; return; }
    const previous = conversation?.threads || new Map(), next = new Map();
    if (!ok) reports.innerHTML = stateBlock(channel?.state || "disconnected", channel?.provenance, channel?.remediation);
    else if (!threads.length) reports.innerHTML = '<p class="detail-empty">No linked conversation or result is available in the recent channel window.</p>';
    else {
      const articles = threads.map(thread => {
        const stamp = JSON.stringify([thread, viewer]), old = previous.get(thread.key);
        const article = old?.stamp === stamp ? old.article : renderThread(thread);
        if (old && article !== old.article) {
          const expanded = new Map([...old.article.querySelectorAll(".msg[data-msg-id]")].map(message =>
            [message.dataset.msgId, [...message.querySelectorAll("details")].map(detail => detail.open)]));
          for (const message of article.querySelectorAll(".msg[data-msg-id]")) {
            const open = expanded.get(message.dataset.msgId);
            if (open) [...message.querySelectorAll("details")].forEach((detail, index) => { detail.open = !!open[index]; });
          }
        }
        next.set(thread.key, { stamp, article });
        return article;
      });
      reports.replaceChildren(...articles);
    }
    lineageNote.textContent = unresolved
      ? `Some recent replies ${room === "all" ? "across teams" : "in this team"} couldn’t be linked. Task conversations may be incomplete.` : "";
    lineageNote.hidden = !unresolved;
    conversation = { signature, threads: next };
    settle(explicit || held);
  }
  // Endpoints inside the node, or a range reaching it from outside (select all).
  function selectionTouches(node) {
    const selection = document.getSelection();
    if (!selection || selection.isCollapsed) return false;
    if (node.contains(selection.anchorNode) || node.contains(selection.focusNode)) return true;
    for (let index = 0; index < (selection.rangeCount || 0); index++) {
      const range = selection.getRangeAt(index);
      if (!range.collapsed && range.intersectsNode(node)) return true;
    }
    return false;
  }
  function frozenTaskTarget(task, value, boardOnly, action) {
    if (boardOnly || task.resolved !== true || !Object.hasOwn(task, "body")
        || !Object.hasOwn(task, "current_assignment")) return null;
    const assignment = task.current_assignment, live = ["assigned", "active", "blocked"];
    // Only feedback may select terminal work, and only with no current assignment.
    const unassigned = action === "feedback" ? ["queued", "completed", "failed", "cancelled"] : ["queued"];
    if (assignment === null ? !unassigned.includes(task.state) : !live.includes(task.state) || !assignment || assignment.task_id !== task.task_id
        || !live.includes(assignment.state) || assignment.terminal_event !== null) return null;
    const result = { recipient: leadId(value), task_id: task.task_id,
      assignment_id: assignment === null ? null : assignment.assignment_id, ...runtimeFields(value) };
    return validTaskActionTarget(result) ? result : null;
  }
  function updateDetailActions() {
    if (!detailSnapshot) return;
    const { task, boardOnly } = detailSnapshot, content = $("task-detail-content");
    const capability = action => {
      if (action === "nudge" && ["completed", "failed", "cancelled"].includes(task.state)) return null;
      const value = contextsByKind.get(action);
      if (!value || value.scope.fleet !== task.fleet) return null;
      if (value.version === 2 && !frozenTaskTarget(task, value, boardOnly, action)) return null;
      return value;
    };
    for (const button of content.querySelectorAll("[data-kind]")) {
      button.disabled = !capability(button.dataset.kind);
      button.onclick = () => {
        const nextKind = button.dataset.kind, nextContext = capability(nextKind);
        if (!nextContext) return;
        saveDraft(); ++compositionEpoch;
        if (kind === "message" && target?.task_id === null) rememberRecipient(context.scope);
        kind = nextKind; context = nextContext; targetTitle = task.title;
        target = context.version === 2 ? frozenTaskTarget(task, context, boardOnly, kind) : { recipient: leadId(context), task_id: task.task_id };
        composerTask = { selection: Object.freeze({ ...selected }), room, epoch, context, target };
        opener = null; openerIdentity = null;
        closeDetail(); notice = context.simulation ? "Example task action. No real bot delivery."
          : kind === "feedback" ? "Send a comment about this task to the lead. This does not approve or change the task." : "This asks the team lead about the selected task. It does not approve or complete work. Refresh and select again if its assignment or release changes.";
        showTaskComposer = true; paint({ restoreDraft: true }); $("work-body").focus();
      };
    }
    const feedback = capability("feedback"), nudge = capability("nudge");
    const closed = ["completed", "failed", "cancelled"].includes(task.state);
    const availability = (action, value) => {
      const label = action === "feedback" ? "Task feedback" : "Nudges";
      if (value) return action === "feedback" ? "Task feedback goes to this team’s lead." : "Task nudges go to this team’s lead.";
      if (checkingTaskContexts.has(action)) return `Checking ${action === "feedback" ? "task feedback" : "nudge"} access…`;
      if (deniedContexts.has(action)) return `${label} ${action === "feedback" ? "is" : "are"} not authorized for this team.`;
      return `${label} ${action === "feedback" ? "is" : "are"} unavailable in this view.`;
    };
    const taskActions = readOnlyWorkspaceEntry ? "Read-only workspace."
      : task.resolved === false ? "Task history is unresolved. Refresh and resolve its links before using task actions."
      : boardOnly ? "Full task detail is unavailable. Task actions require a fresh canonical task selection."
      : closed ? `This task is ${task.state === "completed" ? "complete" : "closed"}; it cannot be nudged. ${feedback ? "Use feedback to comment to the team lead without reopening it." : availability("feedback", feedback)}`
      : `${availability("feedback", feedback)} ${availability("nudge", nudge)}`;
    $("task-action-note").textContent = taskActions + (feedback?.version === 2 ? " Feedback is a linked comment, not approval or a task change." : "") + (nudge?.version === 2 ? " A nudge asks about this task; it is not approval." : "")
      + (capability("message") ? " Close this task and use the composer to send an ordinary message." : "");
  }
  function update(tasks, messages) {
    board = tasks; updateChannel(messages);
  }
  // A channel-only read (stream source loss) leaves the board snapshot as read.
  function updateChannel(messages) {
    channel = messages;
    retireDelivered();
    paintAccess();
    $("work-open-task").disabled = !canOpenComposerTask();
    // Source loss also retires an unfinished detail read. Keep an already
    // displayed lifecycle snapshot, but never admit a held old response.
    if (selected && pendingDetail !== null && channel?.state !== "ok") {
      ++detailEpoch; pendingDetail = null;
      showDetailUnavailable(channel?.state || "disconnected", channel?.provenance, channel?.remediation);
    }
    // Lifecycle and action preconditions stay frozen until explicit Refresh.
    // Only the admitted recent conversation read may update in place.
    if (selected) { $("task-detail-refresh").hidden = false; updateConversation(); }
  }
  function openTask(event, mainChannel = false, returnFocus) {
    const button = event.target.closest("[data-task-open]");
    if (!button) return;
    let link = null;
    if (mainChannel) {
      if (readsPaused || channel?.state !== "ok") return;
      const thread = channel.data.threads.find(t => t.key === button.dataset.taskThread);
      link = conversationTaskLink(thread);
      if (!link || link.task_id !== button.dataset.taskOpen || link.fleet !== button.dataset.taskFleet
          || link.host_uid !== button.dataset.taskHost || link.fleet_uid !== button.dataset.taskFleetUid) return;
    }
    ++compositionEpoch; selected = { id: button.dataset.taskOpen, fleet: button.dataset.taskFleet || "",
      ...(link ? {fleetUid:link.fleet_uid,hostUid:link.host_uid} : {}) };
    opener = button; openerIdentity = { ...selected, panel: mainChannel ? "channel" : button.closest("#attention, #tasks")?.id,
      ...(mainChannel ? {thread:button.dataset.taskThread, returnFocus} : {}) };
    detail(); $("task-detail-refresh").hidden = true;
    dialog.showModal(); $("task-detail-close").focus();
    return true;
  }
  document.getElementById("rail-right").addEventListener("click", event => openTask(event));
  $("channel").addEventListener("click", event => openTask(event, true));
  $("work-open-task").onclick = () => {
    if (!canOpenComposerTask()) return;
    selected = composerTask.selection;
    opener = $("work-open-task"); openerIdentity = { ...selected };
    detail(); $("task-detail-refresh").hidden = true;
    dialog.showModal(); $("task-detail-close").focus();
  };
  $("task-detail-close").onclick = closeDetail;
  $("task-detail-refresh").onclick = () => { ++compositionEpoch; detail(); $("task-detail-refresh").hidden = true; };
  dialog.addEventListener("close", () => {
    permissions.close();
    ++detailEpoch; pendingDetail = null;
    paintAccess();
    $("task-detail-content").innerHTML = "";
    selected = null; detailSnapshot = null; conversation = null;
    if (!openerIdentity) return;
    const rail = $("rail-right"), buttons = [...rail.querySelectorAll("[data-task-open]")];
    const matches = button => button.dataset.taskOpen === openerIdentity.id
      && (button.dataset.taskFleet || "") === openerIdentity.fleet
      && (!openerIdentity.thread || button.dataset.taskThread === openerIdentity.thread
        && button.dataset.taskHost === openerIdentity.hostUid && button.dataset.taskFleetUid === openerIdentity.fleetUid);
    const panelButtons = openerIdentity.panel
      ? [...($(openerIdentity.panel)?.querySelectorAll("[data-task-open]") || [])] : [];
    const replacement = panelButtons.find(matches) || buttons.find(matches);
    const fallback = openerIdentity.panel === "channel" ? $("channel") : buttons[0] || rail;
    const openerAvailable = opener?.isConnected && !opener.hidden && !opener.disabled
      && (opener !== $("work-open-task") || !$("work-form").hidden);
    const focusTarget = openerIdentity.returnFocus?.() || (openerAvailable ? opener : replacement || fallback);
    if (focusTarget === rail || focusTarget === $("channel")) focusTarget.tabIndex = -1;
    focusTarget.focus(); opener = null; openerIdentity = null;
  });
  $("work-body").addEventListener("input", () => { ++compositionEpoch; defaultTarget = null; saveDraft(); paintComposer(); });
  function stopRechecks() {
    if (recheck?.timer != null) timers.clearTimeout(recheck.timer);
    recheck = null;
  }
  function startRechecks() {
    if (recheck?.epoch === epoch || !messageWaiting()) return; // One bounded series per room selection.
    const step = recheckCarry?.room === room ? recheckCarry.step : 0;
    stopRechecks(); recheckCarry = null;
    recheck = { epoch, step, timer: null, waiting: false, done: false };
    scheduleRecheck(recheck);
  }
  function scheduleRecheck(series) {
    if (recheck !== series || series.epoch !== epoch) return;
    if (!messageWaiting()) { stopRechecks(); paint(); return; }
    if (series.step < RECHECK_DELAYS.length) {
      series.timer = timers.setTimeout(() => void recheckTick(series), RECHECK_DELAYS[series.step++]);
      return;
    }
    series.done = true; series.timer = null;
    if (!contextsByKind.size && !deniedContexts.size) notice = waitingNotice();
    paint();
  }
  async function recheckTick(series) {
    series.timer = null;
    if (recheck !== series || series.epoch !== epoch) return;
    // A hidden page reads nothing; it picks the schedule up where it left off when shown again.
    if (document.visibilityState === "hidden") { series.waiting = true; return; }
    // Only a send or a message read already out skips this read; the schedule still ends on time.
    if (messageWaiting() && canCheckMessages()) await recheckMissing({ automatic: true });
    scheduleRecheck(series);
  }
  document.addEventListener?.("visibilitychange", () => {
    if (!recheck?.waiting || document.visibilityState === "hidden") return;
    recheck.waiting = false; void recheckTick(recheck);
  });
  $("work-check-access").onclick = () => recheckMissing();
  // A person's Check again reads every missing capability; an automatic recheck reads only messages,
  // and never one this room already refused.
  async function recheckMissing({ automatic = false } = {}) {
    // A busy page still lets a person check messages; the other capabilities wait for a quiet moment.
    const all = !automatic && canCheckAll();
    if (!all && !canCheckMessages()) return;
    const token = epoch, selectedRoom = room;
    const missing = missingAccess().filter(([action]) => all
      || action === "message" && !(automatic && deniedContexts.has(action)));
    if (!missing.length) return;
    for (const [action] of missing) checkingTaskContexts.add(action);
    if (!automatic) manualCheck = true;
    paintAccess();
    // Recheck only absent capabilities. Existing contexts, composition, task
    // preconditions, drafts and saved request IDs are not refreshed or rebuilt.
    for (const [action, read] of missing) {
      if (token !== epoch || readsPaused || readsUnavailable()) break;
      let value = null, error = null;
      try { value = await read(selectedRoom); } catch (caught) { error = caught; }
      if (action === "message") manualCheck = false; // The person's message check has its answer.
      if (!readsPaused && !readsUnavailable()) acceptContext(value, action === "message" ? null : action, error, token, selectedRoom);
    }
    manualCheck = false;
    if (token === epoch) {
      for (const [action] of missing) checkingTaskContexts.delete(action);
      paint();
    }
  }
  $("work-manager").onclick = () => {
    const recipient = managerRecipient();
    if (!recipient) return;
    composeMessage(recipient);
    onMessageRecipientActivate?.({id:recipient, scope:context.scope});
  };
  function currentRecipientChoice(event) {
    const picker = $("work-recipient"), choice = event.target;
    return !picker.disabled && kind === "message" && !readsPaused && target &&
      event.currentTarget.contains(choice) && choice.dataset?.recipientChoice === "true" &&
      choice.checked &&
      context?.recipients.some(recipient => recipient.id === choice.value) ? choice : null;
  }
  $("work-recipient-choices").addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.isComposing) event.preventDefault();
  });
  $("work-recipient-choices").onchange = event => {
    const choice = currentRecipientChoice(event);
    if (!choice || choice.value === target.recipient) return;
    const scope = context.scope;
    saveDraft(); ++compositionEpoch; target = { ...target, recipient: choice.value };
    notice = ""; paint({ restoreDraft: true });
    onMessageRecipientActivate?.({id:choice.value, scope});
  };
  // A click on the checked radio has no change event. On a new choice the
  // native change event also serves arrow-key selection and handles it once.
  $("work-recipient-choices").onclick = event => {
    const choice = currentRecipientChoice(event);
    if (choice && choice.value === target.recipient)
      onMessageRecipientActivate?.({id:choice.value, scope:context.scope});
  };
  $("work-reset").onclick = () => {
    const message = contextsByKind.get("message"); if (!message) return;
    saveDraft(); ++compositionEpoch; context = message; kind = "message"; targetTitle = null;
    target = messageTarget(context);
    notice = ""; paint({ restoreDraft: true }); $("work-body").focus();
    onMessageRecipientActivate?.({id:target.recipient, scope:context.scope});
  };
  const requestLabel = request => `${request.kind} to ${recipientLabel(request)}${request.target.task_id ? ` · task ${request.target.task_id}` : ""}`;
  function receiptNotice(status, simulation, actionKind) {
    const prefix = simulation ? "Example receipt: " : "";
    return prefix + ({ delivered: simulation ? "simulated delivery confirmed. No real bot received this." : actionKind === "feedback" ? "The lead received this feedback." : actionKind === "nudge" ? "nudge received by the team lead; no task result or approval is implied." : "delivery confirmed by the host.",
      recorded: actionKind === "feedback" && !simulation ? "Feedback is recorded; delivery to the lead is unconfirmed. Check this request’s receipt." : actionKind === "nudge" && !simulation ? "task nudge recorded; delivery to the lead is unconfirmed. Check this original receipt again."
        : "recorded; delivery is not yet confirmed. Check this receipt again.",
      rejected: "request refused. Nothing was delivered. You may edit a new request." })[status];
  }
  $("work-form").onsubmit = async event => {
    event.preventDefault();
    if (!context || !target || sending) return;
    saveDraft(); const originContext = context, token = epoch, composition = compositionEpoch, selection = selectionKey(), body = $("work-body").value;
    let request;
    try {
      if (typeof globalThis.crypto?.randomUUID !== "function")
        throw new Error("A safe request ID is unavailable. Nothing was sent.");
      let requestId;
      try { requestId = globalThis.crypto.randomUUID(); }
      catch { throw new Error("A safe request ID is unavailable. Nothing was sent."); }
      if (state.pending.some(p => p.request_id === requestId) || state.discarded.has(requestId) || outbox.has(requestId))
        throw new Error("This request ID was already used. Nothing was sent; check its original receipt.");
      sending = true;
      if (originContext.version === 2) {
        const preparation = state.prepare(originContext, target, body, requestId);
        notice = `Checking the selected task ${preparation.kind}…`; paint();
        const prepared = await api.prepareAction(preparation);
        if (token !== epoch || composition !== compositionEpoch || selection !== selectionKey() || $("work-body").value !== body
            || requestContext(preparation) !== originContext) throw new Error("Task action selection changed. Nothing was sent; select it again.");
        request = state.beginPrepared(originContext, preparation, prepared);
      } else request = state.begin(originContext, kind, target, body, requestId);
    } catch (error) {
      sending = false;
      if (token === epoch) notice = originContext.version === 2 ? originContext.actions[0] === "feedback" ? "Task feedback was not sent. Your comment is kept; refresh the task and select feedback again." : "Task nudge was not sent. Your reason is kept; refresh the task and select its nudge again." : error.message;
      paint(); revealNotice();
      return;
    }
    // The saved row exists, so the request ID is kept whatever happens next. A message becomes the person's own
    // bubble at once and the box is free for the next one while its one request runs in the background. A task
    // nudge or feedback keeps its text in its box until the lead has it, as before.
    const entry = { request, body, status: "sending", note: "", shownBefore: shownBodies().get(body) || 0 };
    outbox.set(request.request_id, entry); inFlight.add(request.request_id);
    if (request.version !== 2) {
      state.draft(request, "");
      if (selection === selectionKey()) $("work-body").value = "";
      sending = false; ++compositionEpoch;
    }
    notice = ""; paint();
    try { await deliver(entry, originContext); }
    finally {
      if (request.version === 2) {
        sending = false;
        paint({ restoreDraft: entry.status === "delivered" && selection === selectionKey() });
      }
    }
  };
  // The one send of a saved request: its answer moves the bubble on, and nothing here ever sends it again.
  async function deliver(entry, originContext) {
    const { request } = entry, id = request.request_id;
    const say = text => { if (room === originContext.room) notice = text; };
    try {
      const status = state.accept(request, await api.sendAction(request));
      settle(entry, status);
      // Recorded, not yet confirmed: look at its receipt again shortly, once, then leave Check to the person.
      if (entry.status === "sent") timers.setTimeout(() => void checkReceipt(request, { automatic: true }), RECEIPT_FOLLOW_MS);
      say(`${requestLabel(request)}: ${receiptNotice(status, originContext.simulation, request.kind)}`);
      refresh();
    } catch (error) {
      if (error.effect === "not_started") {
        // Only this fresh, owned send row is resolved. Receipt lookups never
        // clear older IDs merely because a new invocation did not start.
        try {
          state.accept(request, { ...state.metadata(request), version: request.version || 1, status: "rejected" });
          entry.status = "not_sent";
          say(request.version === 2
            ? "This submission was refused before delivery; your draft is kept."
            : "This submission was refused before delivery. Try again sends it as a new message.");
        } catch {
          entry.status = "unknown";
          say("This submission was refused before delivery, but its saved row could not be updated. Check it before sending again.");
        }
      } else {
        entry.status = "unknown";
        say(`${requestLabel(request)}: Outcome unknown.${request.version === 2 ? " Your draft is kept." : ""} Check the original receipt before sending again; nothing was resent.`);
      }
    } finally {
      inFlight.delete(id);
      paint(); revealNotice();
    }
  }
  // A delivered bubble steps aside once the conversation itself shows that text; the newest few stay otherwise.
  // How many times each text shows in the conversation: a bubble steps aside only once its text shows more often
  // than it did when it was sent, so an earlier identical "ok" never takes its place.
  function shownBodies() {
    const counts = new Map();
    if (channel?.state === "ok") for (const thread of channel.data?.threads || []) for (const message of thread.messages || [])
      if (typeof message.body === "string") counts.set(message.body, (counts.get(message.body) || 0) + 1);
    return counts;
  }
  function retireDelivered() {
    const delivered = [...outbox.values()].filter(entry => entry.status === "delivered");
    if (!delivered.length) return;
    const shown = shownBodies();
    for (const [index, entry] of delivered.entries())
      if ((shown.get(entry.body) || 0) > entry.shownBefore || index < delivered.length - 5) outbox.delete(entry.request.request_id);
    pendingRows();
  }
  function settle(entry, status) {
    entry.status = status === "delivered" ? "delivered" : status === "rejected" ? "not_sent" : "sent";
    entry.note = status === "rejected" ? "The computer refused it. Nothing was delivered." : "";
    if (status === "delivered" && retainedComposition && rowKey(entry.request) === rowKey(retainedComposition.row)) retainedComposition = null;
  }
  async function checkReceipt(request, { automatic = false } = {}) {
    const id = request.request_id, entry = outbox.get(id);
    if (!requestContext(request) || inFlight.has(id) || checkingReceipts.has(id)
        || automatic && (!entry || entry.status !== "sent" || !state.pending.some(p => p.request_id === id))) return;
    const token = epoch, simulation = requestContext(request).simulation, selection = selectionKey();
    const label = requestLabel(request);
    checkingReceipts.add(id);
    paintAccess(); pendingRows();
    try {
      const status = state.accept(request, await api.actionReceipt(request));
      if (entry) settle(entry, status);
      else if (status === "delivered" && retainedComposition && rowKey(request) === rowKey(retainedComposition.row)) retainedComposition = null;
      if (token === epoch && !(automatic && status === "recorded")) notice = `${label}: ${receiptNotice(status, simulation, request.kind)}`;
      refresh();
    } catch {
      if (token === epoch && !automatic) notice = `${label}: Receipt unavailable or mismatched. Outcome remains unknown; nothing was resent.`;
    } finally { checkingReceipts.delete(id); if (token === epoch) paint({ restoreDraft: selection === selectionKey() }); }
  }
  $("work-clear-saved").onclick = () => {
    if (!state.corruptStorage || !globalThis.confirm("Saved request records cannot be read. They may include requests already delivered or still awaiting delivery. Copy any readable IDs shown above first. Clearing them removes their saved receipt IDs and allows new requests; it does not cancel or resend anything. Clear these unreadable records?")) return;
    try { state.clearCorruptStorage(); notice = "Unreadable saved requests cleared. Nothing was sent or cancelled."; }
    catch (error) { notice = error.message; }
    paint();
  };
  $("work-pending").onclick = async event => {
    const retryButton = event.target.closest("[data-retry]");
    if (retryButton) return retry(retryButton.dataset.retry);
    const discardButton = event.target.closest("[data-discard]");
    const button = discardButton || event.target.closest("[data-request]");
    if (!button) return;
    const id = discardButton ? button.dataset.discard : button.dataset.request;
    const saved = state.pending.find(p => p.request_id === id && visibleRequest(p));
    const request = discardButton ? saved : saved || outbox.get(id)?.request;
    if (!request || inFlight.has(id) || checkingReceipts.has(id)) return;
    if (discardButton) {
      if (!globalThis.confirm(`Request ${id} may already have been delivered or may still be delivered. Copy this ID before discarding: it is retained only until this tab reloads. Discarding stops saving its receipt and lets you send a new request, which could duplicate the original. Nothing will be cancelled or resent. Discard this saved request?`)) return;
      try { state.discard(request); outbox.delete(id); notice = `Discarded saved request ${id}. Its outcome remains unknown; nothing was cancelled or resent.`; }
      catch (error) { notice = error.message; }
      paint(); return;
    }
    await checkReceipt(request);
  };
  // Not sent: put the original text back and, once the person agrees, send it as a new request.
  async function retry(id) {
    const entry = outbox.get(id);
    if (!entry || entry.status !== "not_sent" || inFlight.has(id)) return;
    const { request, body } = entry, message = contextsByKind.get("message"), typed = $("work-body").value;
    // Never over the person's own typing or another send: say what to do and keep the bubble.
    if (sending || typed.trim() && typed !== body) {
      notice = sending ? "Another send is still running. Press Try again when it finishes."
        : "Send or clear the text in the box first, then press Try again.";
      paint(); revealNotice(); return;
    }
    if (!globalThis.confirm("This message was not sent. Send it again as a new message?")) return;
    outbox.delete(id);
    if (request.version !== 2 && message && scopeKey(message.scope) === scopeKey(request.scope)
        && message.recipients.some(recipient => recipient.id === request.target.recipient)) {
      saveDraft(); ++compositionEpoch; context = message; kind = "message"; targetTitle = null;
      target = { recipient: request.target.recipient, task_id: null };
      $("work-body").value = body; state.draft(row(), body); paint();
      return $("work-form").onsubmit({ preventDefault() {} });
    }
    // A task action is checked again before it is sent: the text waits in its box.
    state.draft(request, body);
    if (selectionKey() === rowKey(request)) $("work-body").value = body;
    notice = "Your text is back in the box. Send it when you are ready."; paint();
  }
  paint();
  function messageHistoryContext() {
    const message = contextsByKind.get("message"), uid = message?.viewer_actor_uid;
    const parts = typeof uid === "string" ? uid.split("::") : [];
    if (readsPaused || !message || message.room !== room || !message.actions.includes("message")
        || parts.length > 2 || !validViewerActorUid(parts.at(-1)) || parts.length === 2 && !/^[a-z][a-z0-9-]{0,31}$/.test(parts[0])) return null;
    return {viewerActorUid:uid, scope:message.scope, recipientIds:message.recipients.map(recipient => recipient.id)};
  }
  return { setRoom, setView, messageHistoryContext, openRoomTask: (event, returnFocus) => openTask(event, true, returnFocus),
    refreshActions(source) { if (room.startsWith(source + " / ")) setRoom(room,{keepDetail:true}); },
    update, updateChannel, updateTaskReturn, clearTaskReturn, taskReturnChanged, invalidate, pause, canSelectMessageRecipient, selectMessageRecipient,
    setRide(words) { if (words !== ride) { ride = words; paintAccess(); } } };
}
