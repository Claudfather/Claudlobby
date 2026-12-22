// app.js — the story-first operator plane (Phase-4 walk + its gauntlet).
// Acceptance criterion (operator feedback 2026-08-28): someone who has never
// seen the schema can look at the channel and say what the fleet is doing.
// Names not identifiers; conversations not a flat list; plain-language
// delivery states; machinery demoted behind a toggle.
//
// SEMANTICS COME FROM THE SERVER (gauntlet): threads arrive stamped with
// `delivered`/`terminal` and each tx with `activated`, derived from
// queries.py's one-definition constants — this file renders facts and owns
// only presentation labels. The first version's copied vocabularies already
// disagreed live with the SQL reducer.

import { clip, esc, ago, renderState, stateBlock } from "./panel-state.js";
import { jget, createEventSource } from "./api-client.js";
import * as interactionApi from "./api-client.js";
import { mountMissionForm } from "./mission-form.js";
import { taskPermissionSummary } from "./permission-panel.js";
import { mountWorkLoop, conversationTaskLink } from "./work-loop.js";
import { hiddenTeams, setTeamHidden, fleetStatusCopy, aggregateFleetStatusCopy, connectionLabel, permissionDecisionLine, stepSummary, recheckLine, keyNoticeLine, taskEventLine } from "./workspace-display.js";
import { mountPhoneLayout, mountWorkspaceTabs, markViewControls } from "./phone-layout.js";
import { createTeamBots } from "./team-bots.js";

const $ = (id) => document.getElementById(id);
// The tabs' names and Filter's ▾ mark, before anything reads them (phone-layout.js markViewControls).
try { markViewControls(document); } catch (error) { console.error("view controls", error); }
// The Bots tab's cards (team-bots.js), under the team's bots: read only, from the inventory read, while the tab shows.
// Mounted just before the workspace tabs, near the end of this module; until then a refresh draws nothing.
let teamBots = null;
function syncTeamBots() {
  if (!teamBots || sessionPaused) return;
  teamBots.refresh({ fleet: activeRoom(), shown: document.documentElement.dataset.workspaceTab === "bots" });
}
// A selector value only. Bot aliases and even source-qualified aliases cannot begin with "thread/".
const THREAD_OPTION = "thread/";
let conversationFocus = {bot:"", other:""}, conversationSnapshot = null;
function roomAddress(message, side, proof) {
  const name = speakerName(message, side, proof);
  return typeof name === "string" && name.trim() && !name.endsWith(" / ")
    ? name : side === "sender" ? "Sender not recorded" : "Recipient not recorded";
}
// The signed-in owner's own side reads "You". The viewer is the actor named by the host's message grant
// (currentRoomViewer), never page text; everyone else keeps the recorded name.
const viewerSide = (message, side, proof) => !!proof?.alias && message[side + "_alias"] === proof.alias;
const speakerName = (message, side, proof) => viewerSide(message, side, proof) ? "You" : message[side + "_short"];
const humanSender = message => /^(?:[a-z][a-z0-9-]{0,31}::)?human:/.test(message.sender_alias);
let directConversation = null, directNotice = "", directProofStamp = "";
const actorSource = alias => /^([a-z][a-z0-9-]{0,31})::/.exec(alias)?.[1] || "";
const botAlias = alias => typeof alias === "string" && /^(?:[a-z][a-z0-9-]{0,31}::)?bot:.+/.test(alias);
function currentRoomViewer() {
  const proof = typeof workLoop !== "undefined" && workLoop?.messageHistoryContext?.();
  if (!proof || proof.scope.fleet !== activeRoom()) return null;
  const source = actorSource(proof.scope.host);
  const actor = roomHumans.get(proof.viewerActorUid);
  if (!actor || actorSource(actor.uid) !== source || actorSource(actor.alias) !== source
      || actor.fleet != null && actor.fleet !== proof.scope.fleet) return null;
  return {...proof, alias:actor.alias, source, stamp:JSON.stringify([
    proof.scope.workspace, proof.scope.host, proof.scope.fleet, proof.scope.viewer, actor.uid, actor.alias])};
}
function directBot(proof, uid) {
  const bot = proof && rosterMessageRecipient(uid);
  return bot && botAlias(bot.alias) && actorSource(bot.uid) === proof.source
    && actorSource(bot.alias) === proof.source ? bot : null;
}
function directPeerByAlias(proof, alias) {
  if (!proof || !botAlias(alias)) return null;
  const matches = [...rosterIdentities.values()].filter(bot => bot.alias === alias && bot.fleet === proof.scope.fleet);
  return matches.length === 1 ? directBot(proof, matches[0].uid) : null;
}
function directRows(threads, proof, view) {
  if (!view || !proof || proof.stamp !== view.stamp) return [];
  const peer = view.uid ? directBot(proof, view.uid) : null;
  if (view.uid && !peer) return [];
  const scopedBots = view.uid ? new Set([peer.alias])
    : new Set([...rosterIdentities.values()].filter(bot => !bot.provisional && bot.fleet === proof.scope.fleet
      && actorSource(bot.uid) === proof.source && actorSource(bot.alias) === proof.source && botAlias(bot.alias)).map(bot => bot.alias));
  const matches = m => viewerSide(m, "sender", proof) && scopedBots.has(m.recipient_alias)
    || viewerSide(m, "recipient", proof) && scopedBots.has(m.sender_alias);
  return threads.map(thread => ({...thread, messages:thread.messages.filter(matches)}))
    .filter(thread => thread.messages.length);
}
function paintDirectView(proof = currentRoomViewer()) {
  const button = $("room-history-view"), status = $("room-history-status"), title = $("room-type");
  if (!button || !status || !title) return;
  button.textContent = directConversation ? "Team chat" : "My messages";
  const hideFilters = !!directConversation || typeof currentView !== "undefined" && currentView !== "channel";
  const search = $("search"), filters = $("room-focus");
  if (search) search.hidden = hideFilters;
  if (filters) filters.hidden = hideFilters;
  title.textContent = directConversation ? directConversation.label : "Team chat";
  const text = directConversation && proof?.stamp !== directConversation.stamp
    ? "Personal history is unavailable until this browser’s identity is verified." : directNotice;
  if (status.textContent !== text) status.textContent = text;
}
function setDirectView(view, notice = "") {
  if (directConversation && !view) conversationFocus = {bot:"",other:""};
  directConversation = view;
  directNotice = notice;
  if (view && $("search")?.value) clearRoomSearch();
  if (conversationSnapshot) renderChannel(conversationSnapshot);
  else paintDirectView();
}
function selectPersonalHistory() {
  if (directConversation) { setDirectView(null); return; }
  const proof = currentRoomViewer();
  if (proof) setDirectView({stamp:proof.stamp, label:"My messages"});
  else setDirectView(null, "This computer couldn’t verify your personal history. Team chat is still available.");
}
function personalHistoryEscape(event) {
  if (event.key === "Escape" && !event.defaultPrevented && !event.isComposing && directConversation && currentView === "channel"
      && !document.querySelector("dialog[open]") && $("focus-overlay").hidden) {
    event.preventDefault();
    setDirectView(null);
  }
}
function activateRoomRecipient({id, scope}) {
  if (currentView !== "channel") {
    if (directConversation?.uid && directConversation.uid !== id) setDirectView(null);
    return false;
  }
  const proof = currentRoomViewer();
  const peer = proof?.scope === scope && directBot(proof, id);
  if (!peer) {
    setDirectView(null, "This computer couldn’t verify your personal conversation. You can still address your message here.");
    return false;
  }
  setDirectView({uid:id, stamp:proof.stamp, label:`Chat with ${peer.short || "this bot"}`});
  return true;
}

function focusedThreads(threads) {
  const {bot, other, thread} = conversationFocus;
  if (thread) return threads.filter(t => t.key === thread);
  if (!bot) return threads;
  return threads.filter(t => t.messages.some(m => other
    ? m.sender_alias === bot && m.recipient_alias === other || m.sender_alias === other && m.recipient_alias === bot
    : m.sender_alias === bot || m.recipient_alias === bot));
}
function retireRoomRead() {
  conversationSnapshot = null;
  roomMessages.clear(); closeRoomInfo(false);
  renderedRoom = ""; roomTail = ""; latestUnseen = false;
  roomControls($("channel"));
  paintDirectView();
}
function resetConversationFocus() {
  if (directConversation) $("channel").replaceChildren();
  directConversation = null; directNotice = ""; directProofStamp = "";
  conversationFocus = {bot:"", other:""};
  retireRoomRead();
  paintConversationFocus();
}
function roomProofStamp(proof) {
  return JSON.stringify([proof?.stamp, proof?.recipientIds, typeof rosterGeneration === "undefined" ? 0 : rosterGeneration]);
}
function syncRoomProof() {
  if (!conversationSnapshot || currentView !== "channel") return;
  const proof = currentRoomViewer();
  if (roomProofStamp(proof) === directProofStamp) return;
  if (proof) directNotice = "";
  renderChannel(conversationSnapshot);
}
function updateRoomHeading() {
  const heading = $("room-title");
  if (heading?.id !== "room-title") return;
  const selected = activeRoom(), team = fleets.find(f => f.alias === selected);
  heading.textContent = team?.display_label || (selected === "all" ? "All teams" : selected);
}
function clearRoomSearch() {
  clearTimeout(searchTimer); searchTimer = null;
  $("search").value = ""; $("search-results").hidden = true; $("channel").hidden = false;
}
function paintConversationFocus() {
  const root = $("room-focus");
  if (root?.id !== "room-focus") return;
  const identities = typeof rosterIdentities === "undefined" ? [] : [...rosterIdentities.values()]
    .filter(a => conversationIdentity(a.uid));
  if (conversationFocus.bot && !identities.some(a => a.alias === conversationFocus.bot)) conversationFocus = {bot:"",other:""};
  const threads = conversationSnapshot?.data?.threads || [], proof = currentRoomViewer();
  const participants = new Map();
  for (const thread of threads) for (const m of thread.messages)
    for (const side of ["sender","recipient"]) if (m[side + "_alias"])
      participants.set(m[side + "_alias"], speakerName(m, side, proof) || m[side + "_alias"]);
  if (conversationSnapshot && !participants.has(conversationFocus.other)) conversationFocus.other = "";
  const options = (rows, selected) => rows.map(([id,label]) => `<option value="${esc(id)}"${id === selected ? ' selected' : ''}>${esc(label)}</option>`).join("");
  const recorded = threads.map(t => {
    const first = t.messages[0];
    const title = threadTitle(t, first ? nudgeReason(first, t) : null);
    const at = new Date(first?.occurred_at || "");
    const when = Number.isNaN(at.getTime()) ? "" : ` · ${at.toLocaleString()}`;
    const label = first ? `${title} · ${roomAddress(first, "sender", proof)} → ${roomAddress(first, "recipient", proof)}${when}` : title;
    return [THREAD_OPTION + t.key, label];
  });
  const selected = conversationFocus.thread ? THREAD_OPTION + conversationFocus.thread : conversationFocus.bot;
  if (conversationFocus.thread && !recorded.some(([key]) => key === selected))
    recorded.unshift([selected, "Conversation outside this recent window"]);
  const bots = identities.map(a => [a.alias, a.short || participants.get(a.alias) || a.alias]);
  const group = (label, rows) => rows.length ? `<optgroup label="${label}">${options(rows, selected)}</optgroup>` : "";
  const focused = document.activeElement?.id;
  root.innerHTML = `<label>Conversation <select id="room-bot"><option value="">All recent conversations</option>
    ${group("Recorded conversations", recorded)}${group("Filter by bot", bots)}</select></label>
    <label>With <select id="room-participant"${conversationFocus.bot ? '' : ' disabled'}><option value="">Anyone</option>${options([...participants].filter(([id])=>id !== conversationFocus.bot),conversationFocus.other)}</select></label>
    ${interactionApi.readOnlyWorkspaceEntry ? "" : `<button id="room-message-bot" class="pill ghost" type="button"${conversationFocus.bot ? '' : ' hidden'}>Message bot</button>`}
    <small>Recent recorded conversations only. Bot filters can include other participants.</small>`;
  const repaint = () => { if (conversationSnapshot) renderChannel(conversationSnapshot); };
  $("room-bot").onchange = event => {
    const value = event.target.value;
    if (value.startsWith(THREAD_OPTION)) {
      const thread = value.slice(THREAD_OPTION.length);
      if (!conversationSnapshot?.data.threads.some(t => t.key === thread)) return;
      conversationFocus = {bot:"",other:"",thread};
      clearRoomSearch();
    } else conversationFocus = {bot:value,other:""};
    repaint();
  };
  $("room-participant").onchange = event => {conversationFocus.other = event.target.value;repaint();};
  const messageButton = $("room-message-bot");
  if (messageButton) {
    const recipient = identities.find(a => a.alias === conversationFocus.bot);
    messageButton.disabled = !(recipient && rosterMessageRecipient(recipient.uid));
    messageButton.onclick = () => {
      const current = recipient && rosterMessageRecipient(recipient.uid);
      if (current?.alias === recipient.alias && current.fleet === recipient.fleet
          && messageButton.isConnected && workLoop.selectMessageRecipient(current)) $("work-loop").scrollIntoView({block:"nearest"});
    };
  }
  if (["room-bot","room-participant"].includes(focused)) $(focused)?.focus();
}

// Plain-language transmission states — PRESENTATION ONLY (the ok/pend/bad
// coloring of a tx rides its server-stamped `activated` + failed check).
const TX = {
  pane_submitted: "delivered",
  carrier_accepted: "sent to Telegram",
  recipient_acknowledged: "acknowledged",
  carrier_queued: "queued — bot was mid-turn",
  send_attempted: "sending…",
  unknown: "delivery unknown",
  duplicate_suppressed: "duplicate suppressed",
  failed: "FAILED to deliver",
};

const TASK_STATUS = {
  queued: { label: "queued", cls: "s-pend" },
  assigned: { label: "assigned", cls: "s-open" },
  active: { label: "active", cls: "s-open" },
  blocked: { label: "blocked", cls: "s-pend" },
  completed: { label: "completed", cls: "s-done s-completed" },
  failed: { label: "failed", cls: "s-bad" },
  cancelled: { label: "cancelled", cls: "s-done" },
};

// The conversation ladder still displays historical assignment terminal acts;
// a Task card uses the canonical reducer lifecycle above.
const THREAD_TERMINAL_STATUS = {
  completed: "completed", failed: "failed", cancelled: "cancelled",
  returned_blocked: "returned blocked", superseded: "superseded",
  reassigned: "reassigned", expired: "expired",
};

const CLASS_TAGS = new Set(["task_request", "report", "question", "answer",
  "alert", "notice", "briefing", "nudge", "acknowledgement", "chat",
  "config_change", "raw_control"]);

// Signed deadline label (gauntlet, 3 reviewers: the old ago()+replace made
// every NOT-yet-due task read "due 0s past").
function dueLabel(iso) {
  if (!iso) return "";
  const s = (Date.parse(iso) - Date.now()) / 1000;
  if (Number.isNaN(s)) return "";
  const mag = Math.abs(s);
  const unit = mag < 60 ? `${mag | 0}s` : mag < 3600 ? `${(mag / 60) | 0}m`
    : mag < 86400 ? `${(mag / 3600) | 0}h` : `${(mag / 86400) | 0}d`;
  return s >= 0 ? `due in ${unit}` : `overdue ${unit}`;
}


function latestTx(msg) {
  return msg.tx && msg.tx.length ? msg.tx[msg.tx.length - 1] : null;
}

function deliveryLine(msg, nudge = false) {
  if (nudge) {
    // A submitted prompt is not receiver proof, and says nothing about work.
    const delivered = msg.delivery === "delivered";
    const warning = msg.delivery === "altered" ? "The request arrived altered. "
      : msg.delivery === "truncated" ? "The request arrived short. " : "";
    const failed = !delivered && !warning && latestTx(msg)?.event === "failed";
    return `<div class="delivery ${delivered ? "ok" : failed || warning ? "bad" : "pend"}">`
      + esc(delivered ? "The lead received this update request."
        : failed ? "The update request failed to reach the lead."
        : `${warning}Delivery to the lead is unconfirmed.`) + `</div>`;
  }
  // chunk P fold F4: prefer the SERVER's receiver-proven verdict. delivery_state
  // is the plain-language rendering of the delivery JOIN (the receiver's own
  // `received` proof vs the sender's wire proof) — the honest replacement for
  // reading the sender's pane_submitted as "delivered". Only when there is no
  // such verdict (a non-tmux carrier, e.g. a Telegram carrier_accepted) do we
  // fall back to the latest transmission's carrier state.
  if (msg.delivery_state) {
    const cls = msg.delivery === "delivered" ? "ok"
      : (msg.delivery === "truncated" || msg.delivery === "altered") ? "bad"
      : "pend"; // unconfirmed
    return `<div class="delivery ${cls}">${esc(msg.delivery_state)}</div>`;
  }
  const t = latestTx(msg);
  if (!t) return "";
  const cls = t.event === "failed" ? "bad" : t.activated ? "ok" : "pend";
  return `<div class="delivery ${cls}">${esc(TX[t.event] || t.event)}</div>`;
}

// A body past CLAMP_LINES lines is clamped with a "show more" toggle (chunk
// L, #1479): a thirty-line dispatch made everything below it unscannable.
// The toggle is delegated on #channel. The number lives HERE and only here —
// the stylesheet reads it as a custom property, so the clamp height and the
// decision to clamp can never be two different eights.
const CLAMP_LINES = 8, CLAMP_CHARS = 900;
document.documentElement.style.setProperty("--clamp-lines", String(CLAMP_LINES));

// Which bodies the operator opened, by msg_id. A card is rebuilt whenever
// its thread gains a message, and the open state used to live only on that
// DOM node — so the reply that arrived while you were reading re-collapsed
// the message you had expanded (fold F8).
const openBodies = new Set();
// Which team-chat steps show their full message, by msg_id, kept across the same rebuilds.
const openSteps = new Set();

// Interpret only the canonical task/communication pair, never ordinary JSON
// prose. The channel projects both facts; ambiguous or partial capture stays raw.
function nudgeReason(m, thread) {
  const qualifier = typeof m.work_item_id === 'string' && m.work_item_id.includes('::')
    ? m.work_item_id.split('::')[0] : null;
  if (qualifier !== null && (!/^[a-z][a-z0-9-]{0,31}$/.test(qualifier) || qualifier.trim() !== qualifier)) return null;
  const bare = (value, prefix) => {
    if (typeof value !== 'string') return undefined;
    const raw = qualifier === null ? value : value.startsWith(qualifier + '::') ? value.slice(qualifier.length + 2) : '';
    return raw.length === prefix.length + 33 && new RegExp(`^${prefix}_[0-9a-f]{32}$`).test(raw) ? raw : undefined;
  };
  const id = (value, prefix) => bare(value, prefix) !== undefined;
  if (m.emitter !== "claudlobby.tasks.v1" || m.message_class !== "task_request"
      || m.command_type !== "query" || !id(m.msg_id, "msg")
      || !id(m.work_item_id, "wi") || m.work_item_id !== thread.work_item_id
      || !(m.assignment_id === null || id(m.assignment_id, "asg"))
      || !Number.isSafeInteger(m.ingest_seq) || m.ingest_seq < 2
      || (m.truncated !== 0 && m.truncated !== false)
      || typeof m.body !== "string" || m.body.length > 102400) return null;
  try {
    const body = JSON.parse(m.body);
    if (!body || Array.isArray(body) || Object.keys(body).sort().join() !== "assignment_id,by,kind,reason,task_id"
        || body.kind !== "task_nudge" || body.task_id !== bare(m.work_item_id, "wi")
        || body.assignment_id !== (m.assignment_id === null ? null : bare(m.assignment_id, "asg")) || typeof body.by !== "string" || !body.by.trim() || body.by.length > 240
        || typeof body.reason !== "string" || !body.reason.trim() || body.reason.length > 16384
        || [body.by, body.reason].some(text => /\u0000|[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u.test(text))) return null;
    // Match nudge_body's sorted, ASCII JSON, including exact authored text.
    // This also refuses duplicate JSON keys and malformed Unicode evidence.
    const canonical = JSON.stringify({ assignment_id: body.assignment_id, by: body.by,
      kind: body.kind, reason: body.reason, task_id: body.task_id })
      .replace(/[\u007f-\uffff]/g, char => `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`);
    if (canonical !== m.body) return null;
    const matches = thread.task_events.filter(event => {
      if (event.event !== "nudged" || event.work_item_id !== m.work_item_id
          || event.assignment_id !== m.assignment_id || event.ingest_seq !== m.ingest_seq - 1
          || typeof event.detail !== "string") return false;
      const detail = JSON.parse(event.detail);
      // Since #1053 the row may also name the task's workstream, in any form a door minted
      // (#2871): an imported or older registry can hold any string. The ID is never shown,
      // so any non-empty string passes; the key set and the by and reason matches decide.
      const keys = detail && Object.keys(detail).sort().join();
      return detail && (keys === "by,reason" || (keys === "by,reason,workstream_id"
          && typeof detail.workstream_id === "string" && detail.workstream_id !== ""))
        && detail.by === body.by && detail.reason === body.reason;
    });
    return matches.length === 1 ? body.reason : null;
  } catch { return null; }
}

function reportLink(label, value) {
  // Report evidence also allows non-web URLs (for example s3:); keep those text-only.
  let clickable = false;
  try {
    const url = new URL(value);
    clickable = /^https?:\/\//i.test(value) && !/[\s\\]/u.test(value)
      && ["http:", "https:"].includes(url.protocol) && !url.username && !url.password;
  } catch { /* Unusable URLs remain readable evidence. */ }
  const text = esc(value);
  return `<li><span>${esc(label)}:</span> ${clickable
    ? `<a href="${text}" target="_blank" rel="noopener noreferrer">${text}</a>` : text}</li>`;
}

function reportEvidence(report) {
  if (report?.state !== "captured") return "";
  const links = [report.pr_url ? reportLink(report.pr_role === "reviewed"
    ? "PR reviewed (reported)" : "PR authored (reported)", report.pr_url) : "",
    ...report.artifacts.map(url => reportLink("Artifact", url)),
    ...report.issues.map(url => reportLink("Issue", url))].join("");
  return links ? `<ul class="report-evidence">${links}</ul>` : "";
}

function bodyBlock(m, prose = null) {
  const report = m.report;
  const unavailable = {withheld: "Report content was withheld by capture policy.",
    truncated: "Report content is incomplete; structured evidence is unavailable.",
    invalid: "This report could not be read. Inspect its recorded content in machinery.",
    unsupported: "This report uses an unsupported format version."};
  if (report && Object.hasOwn(unavailable, report.state)) {
    return `<div class="body redacted">${esc(unavailable[report.state])}</div>`;
  }
  const labels = {progress: "Progress reported", blocked: "Blocker reported",
    completed: "Completion reported", failed: "Failure reported"};
  const status = report?.state === "captured"
    ? `<div class="report-status ${esc(report.status)}">${esc(labels[report.status])}`
      + `${report.percent !== null ? ` · ${esc(report.percent)}%` : ""}</div>` : "";
  const words = prose ?? (m.body_words || m.body);
  if (words) {
    const long = words.split("\n").length > CLAMP_LINES || words.length > CLAMP_CHARS;
    const open = long && openBodies.has(m.msg_id);
    return status + `<div class="body${long ? " clamp" : ""}${open ? " open" : ""}" data-md>`
      + `${esc(words)}</div>`
      + (long ? `<button class="more" type="button">`
                + `${open ? "show less" : "show more"}</button>` : "") + reportEvidence(report);
  }
  return `<div class="body redacted">message captured as metadata only`
       + ` (${esc(m.body_bytes)} bytes${m.truncated ? ", truncated" : ""})</div>`;
}

function machineryBlock(m, prose = null, disclosure = true) {
  const t = latestTx(m);
  const parts = [
    `msg ${esc(m.msg_id)}`,
    m.work_item_id ? `work item ${esc(m.work_item_id)}` : "",
    m.assignment_id ? `assignment ${esc(m.assignment_id)}` : "",
    `seq ${esc(m.ingest_seq)}`,
    t ? `tx ${esc(t.event)} via ${esc(t.carrier)}#${t.attempt_no}` : "",
    `class ${esc(m.message_class)}`,
    `sender ${esc(m.sender_alias)}`,
    `emitter ${esc(m.emitter)}`,
    prose !== null && m.delivery_state ? `receipt ${esc(m.delivery_state)}` : "",
  ].filter(Boolean).join(" · ");
  // The verbatim wire body (framing included) lives here — the prose above
  // renders body_words; this expand is the raw-text view of truth.
  const raw = m.body && (m.report && m.report.state !== "legacy"
    || m.body !== (prose ?? (m.body_words || "")))
    ? `<div class="machinery raw">${esc(m.body)}</div>` : "";
  const data = `<div class="machinery">${parts}</div>${raw}`;
  return disclosure ? `<details><summary>Technical detail</summary>${data}</details>` : data;
}

// Task-linked conversation delivery cannot establish assignment delivery.
function ladder(thread, conversation) {
  if (!thread.work_item_id) return "";
  if (conversation) {
    // Nudges and comments can be received before any worker is assigned.
    // Render recorded task acts, independently of conversation delivery.
    const history = thread.task_events.filter(e => e.event === "accepted" || e.event === "progress"
      || Object.hasOwn(THREAD_TERMINAL_STATUS, e.event));
    const labels = [...new Set(history.map(e => THREAD_TERMINAL_STATUS[e.event] || e.event))];
    return labels.length ? `<div class="t-ladder">Task history: ` + labels.map(label =>
      `<span class="step done">${esc(label)}</span>`).join("") + `</div>` : "";
  }
  const events = thread.task_events.map((e) => e.event);
  const steps = [{ label: "dispatched", on: true }];
  const dispatches = thread.messages.filter(m => m.message_class === "task_request" && m.command_type === "task");
  // The thread-wide stamp can describe a received reply or comment. Only the
  // dispatch's own receiver verdict establishes delivery of the task request.
  const delivered = dispatches.some(m => m.delivery === "delivered");
  const anyTx = dispatches.some((m) => latestTx(m));
  steps.push({ label: delivered ? "delivered" : "delivery unconfirmed", on: delivered,
               now: anyTx && !delivered });
  if (events.includes("accepted")) steps.push({ label: "accepted", on: true });
  if (events.includes("progress")) steps.push({ label: "progress", on: true });
  if (thread.terminal) {
    steps.push({ label: THREAD_TERMINAL_STATUS[thread.terminal] || thread.terminal,
                 on: true });
  } else if (events.includes("accepted") || events.includes("progress")) {
    steps.push({ label: "working…", on: false, now: true });
  }
  return `<div class="t-ladder">` + steps.map((s) =>
    `<span class="step ${s.on ? "done" : ""} ${s.now ? "now" : ""}">`
    + `${esc(s.label)}</span>`).join("") + `</div>`;
}

function threadTitle(t, reason) {
  if (t.title) return clip(t.title, 100);
  const first = t.messages[0];
  if (reason != null) return clip(reason.split("\n")[0], 100);
  if (first?.report && !["captured", "legacy"].includes(first.report.state)) {
    return `Report unavailable from ${first.sender_short}`;
  }
  if (first && (first.body_words || first.body)) {
    return clip((first.body_words || first.body).split("\n")[0], 100);
  }
  const cls = first ? first.message_class.replace("_", " ") : "conversation";
  return `${cls}${first ? ` from ${first.sender_short}` : ""}`;
}

function channelReceiptKey(t) {
  // Receipt and transmission facts can change without another message/task event.
  return JSON.stringify([t.messages.map(m => [m.msg_id, m.delivery, m.delivery_state, m.tx]), t.task_link || null]);
}

// A safe subset of Markdown for message text: **bold**, `inline code`, bullet lines ("- ", "* " or "• ") and line
// breaks. It reads the literal text of an element marked data-md and rebuilds that element's children from
// createElement and textContent only, so no message text is ever parsed as HTML. Everything else stays literal text.
const MD_INLINE = /\*\*([^*\n]+?)\*\*|`([^`\n]+)`/g;
const MD_BULLET = /^\s{0,3}(?:[-*•])\s+(.*)$/;
function mdInline(document, parent, text) {
  let last = 0;
  for (const match of text.matchAll(MD_INLINE)) {
    if (match.index > last) parent.append(document.createTextNode(text.slice(last, match.index)));
    const node = document.createElement(match[1] !== undefined ? 'strong' : 'code');
    node.textContent = match[1] ?? match[2];
    parent.append(node);
    last = match.index + match[0].length;
  }
  if (last < text.length) parent.append(document.createTextNode(text.slice(last)));
}
function renderSafeMarkdown(document, el) {
  const text = el.textContent ?? '';
  const out = [];
  let list = null, needBreak = false;
  for (const line of text.split('\n')) {
    const bullet = MD_BULLET.exec(line);
    if (bullet) {
      if (!list) { list = document.createElement('ul'); list.className = 'md-list'; out.push(list); }
      const item = document.createElement('li'); mdInline(document, item, bullet[1]); list.append(item);
      needBreak = false;
      continue;
    }
    list = null;
    const holder = document.createElement('span'); holder.className = 'md-line';
    mdInline(document, holder, line);
    if (needBreak) out.push(document.createElement('br'));
    out.push(holder); needBreak = true;
  }
  el.replaceChildren(...out);
  el.removeAttribute('data-md');
}
function renderSafeMarkdownIn(document, root) {
  for (const el of [...(root.querySelectorAll?.('[data-md]') ?? [])]) renderSafeMarkdown(document, el);
}

function threadArticle(t, taskOpener = true) {
  const first = t.messages[0], proof = currentRoomViewer();
  const attribution = first
    ? `${speakerName(first, "sender", proof)} → ${speakerName(first, "recipient", proof) || "—"}`
      + ` · ${ago(first.occurred_at)}`
    : "";
  // One recognition per message; the kicker, title, ribbon and rows share it.
  const reasons = t.messages.map((m) => nudgeReason(m, t));
  const nudgeOnly = reasons.length > 0 && reasons.every((r) => r !== null);
  // The recent window may contain only a reply, with its dispatch or comment
  // parent outside it. A task link alone cannot establish a dispatch ladder.
  const conversation = reasons.some((r) => r !== null) || t.messages.some(m => m.message_class === "chat")
    || !t.messages.some(m => m.message_class === "task_request" && m.command_type === "task");
  const kicker = nudgeOnly ? "task update request" : t.work_item_id
    ? `work item${t.repo ? ` · ${esc(t.repo)}` : ""}` : "conversation";
  // U2: a cross-fleet thread carries a visible mark; its names arrive
  // fleet-qualified from the server (`eng/erlich → data/samir`) in every
  // room, while intra-fleet names stay short in their own room
  const xfleet = t.cross_fleet
    ? `<span class="tag xfleet" title="sender and recipient are on`
      + ` different fleets">cross-fleet</span>` : "";
  const title = threadTitle(t, reasons[0]);
  const taskButton = taskOpener ? roomTaskButton(t, title) : "";
  const msgs = t.messages.map((m, i) => {
    const reason = reasons[i];
    const decisionLine = permissionDecisionLine(m);
    return `
    <div class="msg" data-msg-id="${esc(m.msg_id)}">
      <div class="who"><b>${esc(speakerName(m, "sender", proof))}</b>
        <span class="to">→ ${esc(speakerName(m, "recipient", proof) || "—")}</span>
        ${CLASS_TAGS.has(m.message_class)
          ? `<span class="tag ${esc(m.message_class)}">`
            + `${reason !== null ? "task update request" : esc(m.message_class.replace("_", " "))}</span>` : ""}
        <time>${esc(ago(m.occurred_at))}</time></div>
      ${decisionLine ? `<div class="body">${esc(decisionLine)}</div>` : bodyBlock(m, reason)}
      ${deliveryLine(m, reason !== null)}
      ${machineryBlock(m, reason)}
    </div>`;
  }).join("");
  const el = document.createElement("article");
  el.className = "thread";
  el.dataset.key = t.key;
  el.dataset.seq = String(t.latest_seq);
  el.dataset.receipts = channelReceiptKey(t);
  el.dataset.room = currentFleet || "all";   // the room this card's names were rendered for
  el.innerHTML = `
    <div class="t-kicker">${kicker}</div>
    <div class="t-head"><span class="t-title">${esc(title)}</span>
      ${taskButton}${xfleet}<span class="t-meta">${esc(attribution)}</span></div>
    ${ladder(t, conversation)}
    ${msgs}`;
  renderSafeMarkdownIn(document, el);
  return el;
}

// The task records Rooms shows as event lines (their words: workspace-display.js taskEventLine).
const ROOM_TASK_EVENTS = new Set(["accepted", "escalated", "reassigned", "completed"]);
const roomSource = key => /^([a-z][a-z0-9-]{0,31})::/.exec(key)?.[1] || "";
function roomEntries(threads, includeTaskEvents = true) {
  const entries = new Map(), statuses = new Map();
  for (const thread of threads) {
    const source = roomSource(thread.key);
    for (const message of thread.messages) if (message.msg_id && !entries.has("message:" + message.msg_id)) {
      entries.set("message:" + message.msg_id, {id:"message:" + message.msg_id, source, thread, message,
        seq: message.ingest_seq, at: Date.parse(message.occurred_at)});
    }
    // A person filter describes recorded participants. Task events have no
    // participant attribution in the channel projection.
    if (!includeTaskEvents || conversationFocus.bot || !conversationTaskLink(thread)) continue;
    for (const event of thread.task_events || []) {
      if (!ROOM_TASK_EVENTS.has(event.event) || !Number.isSafeInteger(event.ingest_seq) || event.ingest_seq <= 0
          || event.work_item_id !== thread.work_item_id
          || (event.event === "accepted" ? !event.assignment_id
            : event.event === "completed" && thread.terminal !== "completed")) continue;
      // One accepted line per assignment and one completion per task; each escalation and handover is its own step.
      const once = event.event === "accepted" ? event.assignment_id : event.event === "completed" ? null : event.ingest_seq;
      const status = JSON.stringify([source, thread.work_item_id, event.event, once]);
      if (statuses.get(status)?.seq <= event.ingest_seq) continue;
      statuses.set(status, {id:`task:${source}:${event.ingest_seq}`, source, thread, event,
        seq: event.ingest_seq, at: Date.parse(event.occurred_at)});
    }
  }
  for (const entry of statuses.values()) entries.set(entry.id, entry);
  const groups = new Map();
  const byTime = (a, b) => (a.at || 0) - (b.at || 0) || a.id.localeCompare(b.id);
  for (const entry of entries.values()) {
    if (!groups.has(entry.source)) groups.set(entry.source, []);
    groups.get(entry.source).push(entry);
  }
  const queues = [...groups.values()].map(rows => ({
    rows: rows.sort((a,b) => (Number.isSafeInteger(a.seq) ? a.seq : Infinity)
      - (Number.isSafeInteger(b.seq) ? b.seq : Infinity) || byTime(a,b)),
    index: 0,
  }));
  // Hosts have independent record sequences. Merge their heads by recorded
  // time without changing the ledger order within any host.
  const ordered = [];
  while (queues.length) {
    queues.sort((a,b) => byTime(a.rows[a.index], b.rows[b.index]));
    const head = queues[0];
    ordered.push(head.rows[head.index++]);
    if (head.index === head.rows.length) queues.shift();
  }
  return ordered;
}
function roomParticipant(message, side, proof, label = roomAddress(message, side, proof)) {
  const peer = directPeerByAlias(proof, message[side + "_alias"]);
  return peer ? `<button class="room-participant-name" type="button" data-room-peer="${esc(peer.uid)}"
    aria-label="Open your chat with ${esc(label)}">${esc(label)}</button>` : esc(label);
}
function roomRow(entry, proof) {
  const {thread, message:m, event} = entry;
  const row = document.createElement("article");
  row.dataset.key = entry.id;
  if (event) {
    row.className = "room-task-event";
    const {label, text} = taskEventLine(event, threadTitle(thread, null));
    row.innerHTML = `<span class="tag">${esc(label)}</span>
      <span>${esc(text)}</span><time>${esc(ago(event.occurred_at))}</time>`;
    return row;
  }
  // A decision, a recheck or a key notice is a machine notice: a plain event line, never a person's bubble.
  const decisionLine = permissionDecisionLine(m) || recheckLine(m, thread) || keyNoticeLine(m);
  if (decisionLine) {
    // An event, not a chat bubble. The ids stay in message info.
    row.className = "room-task-event room-decision-event room-message";
    row.dataset.msgId = m.msg_id;
    const text = document.createElement("span"); text.textContent = decisionLine;
    const time = document.createElement("time"); time.textContent = ago(m.occurred_at);
    const info = document.createElement("button");
    info.className = "room-message-info-button"; info.type = "button"; info.dataset.messageInfo = "";
    info.setAttribute("aria-label", `Message info for: ${decisionLine}`); info.textContent = "ⓘ";
    row.append(text, time, info);
    return row;
  }
  const reason = nudgeReason(m, thread);
  const step = reason === null ? stepSummary(m, thread) : null;
  if (step) {
    // Bot-to-bot traffic: one plain line, the full message in place behind Show message.
    const open = openSteps.has(m.msg_id);
    row.className = "msg room-message room-step";
    row.dataset.msgId = m.msg_id;
    const route = `${roomParticipant(m, "sender", proof, step.sender)} → ${roomParticipant(m, "recipient", proof, step.recipient)}`;
    const kind = step.kind ? ` · <span class="room-step-kind">${esc(step.kind)}</span>` : "";
    const trouble = step.trouble ? ` <span class="room-step-trouble">${esc(step.trouble)}</span>` : "";
    row.innerHTML = `<div class="room-step-line"><span class="room-step-text"><b class="room-step-route">${route}</b>${kind}: ${esc(step.text)}${trouble}</span>
      <time>${esc(ago(m.occurred_at))}</time>
      <button class="room-step-toggle" type="button" aria-expanded="${open}" aria-label="Full message: ${esc(step.line)}">${open ? "Hide message" : "Show message"}</button>
      <button class="room-message-info-button" type="button" data-message-info aria-label="Message info for: ${esc(step.line)}">ⓘ</button></div>
    <div class="room-step-full"${open ? `>${stepMessage(m)}` : " hidden>"}</div>`;
    renderSafeMarkdownIn(document, row);
    return row;
  }
  const human = humanSender(m), mine = viewerSide(m, "sender", proof);
  row.className = "msg room-message";
  row.dataset.msgId = m.msg_id;
  if (human) row.dataset.humanSender = "true";
  row.innerHTML = `<div class="who"><span class="message-route"><b>${roomParticipant(m, "sender", proof)}</b>
      ${human && !mine ? '<small class="message-origin">Human</small>' : ""}
      <span class="to">→ ${roomParticipant(m, "recipient", proof)}</span></span><time>${esc(ago(m.occurred_at))}</time>
      <button class="room-message-info-button" type="button" data-message-info
        aria-label="Message info from ${esc(roomAddress(m, "sender", proof))} to ${esc(roomAddress(m, "recipient", proof))}">ⓘ</button></div>
    ${bodyBlock(m, reason)}
    ${deliveryLine(m, reason !== null)}`;
  renderSafeMarkdownIn(document, row);
  return row;
}
// A step's full message, drawn only when it is opened.
function stepMessage(m) {
  return bodyBlock(m) + deliveryLine(m);
}
let roomInfo = null, roomMessages = new Map();
function roomTaskButton(thread, title) {
  const link = conversationTaskLink(thread);
  return link ? `<button class="pill ghost" type="button" data-task-open="${esc(link.task_id)}"
    data-task-fleet="${esc(link.fleet)}" data-task-host="${esc(link.host_uid)}"
    data-task-fleet-uid="${esc(link.fleet_uid)}" data-task-thread="${esc(thread.key)}"
    aria-label="View task: ${esc(title)}">View task</button>` : "";
}
function closeRoomInfo(restoreFocus = true) {
  const dialog = $("room-message-info");
  if (!roomInfo || !dialog?.open) return;
  roomInfo.restoreFocus = restoreFocus;
  dialog.close();
}
function roomMessageStamp({message:m, thread}) {
  return JSON.stringify([m.ingest_seq,m.sender_short,m.recipient_short,m.delivery,m.delivery_state,m.tx,
    conversationTaskLink(thread)]);
}
function selectedRoomText(node) {
  const selection = document.getSelection?.();
  return !!selection && !selection.isCollapsed && selection.containsNode?.(node, true);
}
function messageInfoTrigger(key) {
  const channel = $("channel");
  return !channel.hidden && [...channel.children].find(node => node.dataset.key === key)?.querySelector("[data-message-info]");
}
function paintRoomInfo() {
  if (!roomInfo) return;
  const entry = roomMessages.get(roomInfo.key);
  if (!entry) return closeRoomInfo();
  const {message:m,thread} = entry, reason = nudgeReason(m, thread);
  const link = conversationTaskLink(thread), title = link ? threadTitle(thread, null) : "";
  const at = new Date(m.occurred_at), proof = currentRoomViewer();
  const content = `<dl class="room-info-facts">
    <dt>From</dt><dd>${esc(roomAddress(m, "sender", proof))}</dd>
    <dt>To</dt><dd>${esc(roomAddress(m, "recipient", proof))}</dd>
    <dt>Time</dt><dd>${esc(!m.occurred_at || Number.isNaN(at.getTime()) ? "Time not recorded" : at.toLocaleString())}</dd>
    <dt>Delivery</dt><dd>${deliveryLine(m, reason !== null) || "No delivery status recorded"}</dd>
    ${link ? `<dt>Related task</dt><dd>${esc(title)} ${roomTaskButton(thread, title)}</dd>` : ""}
    </dl>
    <details><summary>Technical details</summary>${machineryBlock(m, reason, false)}</details>`;
  if (roomInfo.content === content) return;
  const body = $("room-message-info-body");
  if (selectedRoomText(body)) return;
  const technical = body.querySelector("details")?.open;
  const active = document.activeElement;
  const control = body.contains(active) && (active?.closest?.("[data-task-open]") ? "[data-task-open]"
    : active?.closest?.("summary") ? "summary" : null);
  roomInfo.content = content;
  body.innerHTML = content;
  const details = body.querySelector("details");
  if (details) details.open = !!technical;
  if (control) (body.querySelector(control) || $("room-message-info-close")).focus();
}
function openRoomInfo(event) {
  const target = event.target;
  const row = target?.closest?.(".room-message");
  const peerButton = target?.closest?.("[data-room-peer]");
  if (row && peerButton && roomMessages.has(row.dataset.key)) {
    const proof = currentRoomViewer();
    const peer = directBot(proof, peerButton.dataset?.roomPeer);
    const message = roomMessages.get(row.dataset.key).message;
    if (peer && (message.sender_alias === peer.alias || message.recipient_alias === peer.alias)
        && workLoop.selectMessageRecipient(peer, {focus:false})) {
      const history = $("channel");
      history.tabIndex = -1;
      history.focus({preventScroll:true});
    }
    return;
  }
  const trigger = target?.closest?.("[data-message-info]");
  if (!row || !roomMessages.has(row.dataset.key)
      || !trigger && target.closest("button,a,input,textarea,select,summary")) return;
  if (!trigger && selectedRoomText(row)) return;
  const dialog = $("room-message-info");
  if (!dialog || dialog.open) return;
  roomInfo = {key:row.dataset.key, restoreFocus:true};
  paintRoomInfo();
  dialog.showModal();
  $("room-message-info-close").focus();
}
function roomInfoClosed() {
  if ($("room-message-info").open) return;
  const state = roomInfo;
  roomInfo = null;
  $("room-message-info-body").replaceChildren();
  if (!state?.restoreFocus) return;
  const channel = $("channel");
  const trigger = messageInfoTrigger(state.key);
  if (trigger) trigger.focus();
  else if (!channel.hidden) { channel.tabIndex = -1; channel.focus(); }
}

let renderedRoom = "", roomTail = "", latestUnseen = false;
let roomFollowing = true, roomControlsBound = null, roomScrollTop = 0;
const roomAtLatest = el => el.scrollHeight - el.clientHeight - el.scrollTop <= 40;
function showRoomLatest(el) {
  roomFollowing = true;
  el.scrollTop = el.scrollHeight;
  roomScrollTop = el.scrollTop;
  latestUnseen = false;
}
function roomControls(el) {
  const latest = $("room-latest");
  const notice = $("room-latest-status");
  if (latest?.id !== "room-latest" || !notice) return;
  latest.hidden = !roomTail;
  const text = latestUnseen ? "New activity" : "";
  if (notice.textContent !== text) notice.textContent = text;
  if (roomControlsBound === el) return;
  roomControlsBound = el;
  latest.onclick = () => { showRoomLatest(el); roomControls(el); };
  el.onscroll = () => {
    if (el.hidden) return;
    if (el.scrollTop < roomScrollTop || !roomFollowing) roomFollowing = roomAtLatest(el);
    roomScrollTop = el.scrollTop;
    if (latestUnseen && roomFollowing) { latestUnseen = false; roomControls(el); }
  };
  // A late change to the dock’s height should keep the end in view only
  // while the reader is following it.
  if (typeof ResizeObserver === "function") new ResizeObserver(() => {
    if (roomFollowing && roomTail && !el.hidden) {
      showRoomLatest(el);
      roomControls(el);
    }
  }).observe(el);
}
function placeRoomRows(el, rows) {
  const nodes = new Set(rows);
  for (const child of [...el.children]) if (!nodes.has(child)) child.remove();
  let next = el.firstElementChild;
  for (const row of rows) {
    if (row === next) next = next.nextElementSibling;
    else el.insertBefore(row, next);
  }
}

// Keyed render: unchanged threads keep their existing DOM node (open
// machinery <details>, text selection, layout) — a full innerHTML rebuild
// collapsed all of it every refresh (gauntlet; §16 preserved-focus).
const CHECKIN_TITLES = {ask:'Asked for your input', dispatch:'Selected work to dispatch', nothing:'Chose not to start more work'};
const checkinTitle = row => CHECKIN_TITLES[row.action] || 'Decision unavailable';
// The header names the team only: a computer's internal id before the team name ("c-1a2b3c4d / web-app") is dropped.
// A connected view keys each computer as 'c-' plus its reference id in base 36 (connected-workspace.js); people see the team.
const checkinTeam = fleet => String(fleet ?? '').replace(/^c-[0-9a-z]{20,25}\s*\/\s*/, '');
// Consecutive check-ins with the same title become one entry: the newest, with how many earlier ones it repeats. A
// request for input is never folded away, and only the same bot on the same team folds.
function foldCheckins(rows) {
  const sorted = rows.map((row, index) => ({row, index}))
    .sort((a, b) => (Date.parse(b.row.occurred_at) || 0) - (Date.parse(a.row.occurred_at) || 0) || a.index - b.index).map(x => x.row);
  const out = [];
  for (const row of sorted) {
    const last = out.at(-1);
    if (last && row.action !== 'ask' && last.row.action === row.action && checkinTitle(last.row) === checkinTitle(row)
        && last.row.actor_uid === row.actor_uid && checkinTeam(last.row.fleet) === checkinTeam(row.fleet)) last.earlier++;
    else out.push({row, earlier:0});
  }
  return out;
}
function checkinArticle(data) {
  const rows = data.checkins || [], asks = rows.filter(row => row.action === 'ask').length;
  const el = document.createElement('article'); el.className = 'thread';
  el.dataset.key = 'lead-checkins'; el.dataset.receipts = JSON.stringify([rows, data.checkins_state, data.checkins_truncated, rows.map(row => ago(row.occurred_at))]);
  el.innerHTML = `<details${asks ? ' open' : ''}><summary>Recent check-ins${asks ? ` · ${asks} asked for input` : ''}</summary>
    <p>Recorded decisions, not a list of unanswered requests. Message the lead to follow up.</p>
    ${data.checkins_state === 'unavailable' ? '<p>Some check-in history is unavailable. Other activity may still be available.</p>' : ''}
    ${foldCheckins(rows).map(({row, earlier}) => `<div class="msg"><div class="who"><b>${esc(row.actor_short)}</b><span>${esc(checkinTeam(row.fleet))}</span>
      <time>${esc(ago(row.occurred_at))}</time></div>
      <strong>${esc(checkinTitle(row))}</strong>${earlier ? `<p class="note">Same as ${earlier} earlier check-in${earlier === 1 ? '' : 's'}</p>` : ''}
      <pre class="task-record-body">${esc(row.reason || 'The reason was not captured.')}</pre>
      ${row.rationale && row.rationale !== row.reason ? `<p>${esc(row.rationale)}</p>` : ''}
      ${row.truncated ? '<p>The recorded detail was cut short.</p>' : ''}
      ${row.actor_uid ? `<button class="pill ghost" type="button" data-bot-inspect="${esc(row.actor_uid)}" data-checkin-bot="${esc(row.actor_uid)}"
        data-checkin-alias="${esc(row.actor_alias)}" data-checkin-fleet="${esc(row.fleet)}">View bot and message</button>` : ''}</div>`).join('')}
    ${data.checkins_truncated ? '<p>Showing recent check-ins only. Older decisions remain in the host record.</p>' : ''}</details>`;
  return el;
}

let activityRecovery = null;
function renderActivityRecovery(env, restoreFocus) {
  const sources = env?.data?.sources;
  const unavailable = value => ['unavailable', 'disconnected'].includes(value);
  const retryable = Array.isArray(sources)
    ? sources.some(source => source.connection_state === 'ready' && unavailable(source.state))
    : !env || unavailable(env.state);
  const el = $("channel");
  if (!retryable || sessionPaused) {
    if (activityRecovery) { activityRecovery.retryable = false; activityRecovery.root.remove(); }
    if (!sessionPaused && env?.state === 'ok' && env.data.coverage?.partial
        && !env.data.threads.length && !env.data.checkins?.length && env.data.checkins_state !== 'unavailable') {
      const note = document.createElement('p'); note.className = 'note';
      note.textContent = 'No activity in readable sources. Other computers are not currently readable.'; el.append(note);
    }
    if (restoreFocus && !sessionPaused) { el.tabIndex = -1; el.focus(); }
    return;
  }
  if (!activityRecovery) {
    const root = document.createElement('div'), button = document.createElement('button'), note = document.createElement('p');
    root.className = 'card'; button.className = 'pill ghost'; button.type = 'button';
    note.className = 'note'; note.setAttribute('role', 'status'); note.setAttribute('aria-live', 'polite');
    root.append(button, note);
    activityRecovery = {root, button, note, busy:false, retryable:true,
      paint() {
        root.hidden = sessionPaused || !this.retryable;
        button.textContent = this.busy ? 'Refreshing reads…' : 'Retry activity';
        button.setAttribute('aria-disabled', String(this.busy));
        note.textContent = this.busy ? 'Refreshing activity, tasks and team reads…'
          : this.notice || 'Refreshes activity, tasks and team reads.';
      }};
    button.onclick = () => { void retryActivity(); };
  }
  activityRecovery.retryable = true;
  activityRecovery.room = currentFleet; activityRecovery.epoch = sessionEpoch;
  activityRecovery.notice = Array.isArray(sources) ? 'Some activity could not be read. Refreshes activity, tasks and team reads.' : '';
  activityRecovery.paint(); el.append(activityRecovery.root);
  if (restoreFocus) activityRecovery.button.focus();
}
function renderChannel(env) {
  env = rideChannel(env);
  paintRideLine();
  if (env?.state === "ok") conversationSnapshot = env;
  else conversationSnapshot = null;
  const proof = currentRoomViewer();
  directProofStamp = roomProofStamp(proof);
  if (directConversation?.uid && proof && (proof.stamp !== directConversation.stamp
      || proof.recipientIds && !proof.recipientIds.includes(directConversation.uid))) {
    // A new grant can choose another default recipient. Retire the old DM
    // heading before that composer is available, and let the user pick again.
    directConversation = null;
    conversationFocus = {bot:"",other:""};
  }
  paintConversationFocus();
  if (typeof refreshRoomBot === "function") refreshRoomBot();
  const el = $("channel");
  const retryFocused = !!activityRecovery && activityRecovery.button === document.activeElement;
  // One team's empty chat says what will appear in it; All teams keeps the general words.
  const idleCopy = activeRoom() !== "all"
    ? {label:"No messages yet", detail:"Your team’s messages appear here. A new team’s lead says hello first."} : null;
  if (renderState(el, env, { idleCopy, idleWhenEmpty: (d) => !directConversation && !conversationFocus.thread && !d.coverage?.partial && !d.threads.length && !d.checkins?.length && d.checkins_state !== 'unavailable' })) {
    retireRoomRead();
    if (env?.state === "ok") conversationSnapshot = env;
    renderActivityRecovery(env, retryFocused); return;
  }
  const existing = new Map([...el.children].map(node => [node.dataset.key, node]));
  const room = currentFleet || "all";
  paintDirectView(proof);
  const scope = JSON.stringify([room, conversationFocus.bot, conversationFocus.other, conversationFocus.thread,
    directConversation?.stamp, directConversation?.uid]);
  const changedScope = scope !== renderedRoom;
  // A resized dock can move the end before this read paints. Only a
  // scroll away from the end changes the reader’s follow intent.
  const atLatest = !el.hidden && roomFollowing;
  const source = directConversation ? directRows(env.data.threads, proof, directConversation)
    : focusedThreads(env.data.threads);
  const entries = roomEntries(source, !directConversation);
  if (changedScope) closeRoomInfo(false);
  roomMessages = new Map(entries.filter(entry => entry.message).map(entry => [entry.id,entry]));
  let restoreInfoFocus;
  const rows = entries.map(entry => {
    const previous = existing.get(entry.id);
    const m = entry.message;
    // The relative label comes from the record's own time. A kept row is rebuilt when that label moves on,
    // so no row keeps the age it had when the page first saw it.
    const recorded = m ? JSON.stringify([roomMessageStamp(entry), directPeerByAlias(proof, m.sender_alias)?.uid,
      directPeerByAlias(proof, m.recipient_alias)?.uid, proof?.alias, ago(m.occurred_at)])
      : JSON.stringify([entry.event.event, entry.thread.title, ago(entry.event.occurred_at)]);
    if (previous && previous.dataset.room === room && previous.dataset.receipts === recorded) return previous;
    // A refresh won't replace selected text or a control being used.
    if (previous && !changedScope) {
      if (selectedRoomText(previous)) return previous;
      if (previous.contains(document.activeElement)) {
        if (!document.activeElement.matches?.("[data-message-info]")) return previous;
        restoreInfoFocus = entry.id;
      }
    }
    const row = roomRow(entry, proof);
    row.dataset.room = room;
    row.dataset.receipts = recorded;
    return row;
  });
  if (!entries.length && (directConversation || conversationFocus.bot || conversationFocus.thread)) {
    const empty = document.createElement("p"); empty.className = "dim";
    empty.textContent = directConversation
      ? proof?.stamp !== directConversation.stamp || directConversation.uid && !directBot(proof,directConversation.uid)
        ? "Personal history isn’t available for this selection." : "No direct messages in this recent window."
      : "No matching conversation in this recent window.";
    rows.push(empty);
  }
  if (!directConversation && !conversationFocus.thread && (env.data.checkins?.length || env.data.checkins_state === 'unavailable')) {
    let article = checkinArticle(env.data);
    const prev = existing.get('lead-checkins');
    if (prev?.dataset.room === room) {
      if (prev.dataset.receipts === article.dataset.receipts) article = prev;
      else article.querySelector('details').open = prev.querySelector('details').open;
    }
    article.dataset.room = room;
    for (const button of article.querySelectorAll('[data-checkin-bot]')) {
      const current = () => {
        const identity = rosterIdentities.get(button.dataset.checkinBot);
        return identity && !identity.provisional && identity.alias === button.dataset.checkinAlias
          && identity.fleet === button.dataset.checkinFleet ? identity : null;
      };
      button.disabled = !current();
      button.onclick = () => { if (!button.disabled && button.isConnected && !sessionPaused && current()) inspectBot(current()); };
    }
    rows.unshift(article);
  }
  placeRoomRows(el, rows);
  if (restoreInfoFocus) messageInfoTrigger(restoreInfoFocus)?.focus({preventScroll:true});
  if ($("room-message-info")?.open) paintRoomInfo();
  const tail = entries.at(-1)?.id || "";
  const newActivity = !!tail && (tail !== roomTail || entries.some(entry => !existing.has(entry.id)));
  if (!el.hidden) {
    if (changedScope || atLatest && !el.contains(document.activeElement)) {
      showRoomLatest(el);
    } else {
      roomFollowing = atLatest;
      latestUnseen ||= newActivity;
    }
    renderedRoom = scope;
  } else if (!changedScope && !roomFollowing) latestUnseen ||= newActivity;
  roomTail = tail;
  roomControls(el);
  renderActivityRecovery(env, retryFocused);
}
// An update restarts the computer's services, the chat's server last and briefly. Meanwhile connected-workspace.js
// checks the connection again by itself (its ride): the chat keeps the conversation it last read for this room, and one
// plain line says what is happening, until a read answers again. Nothing is sent or approved from the kept copy: the
// composer still follows the real reads (workLoop.updateChannel). Each copy names its room; a pause drops both (onPause).
let rideWords = "", keptChannel = null, lastChannelEnv = null, rideLine = null;
function rideChannel(env) {
  if (env !== keptChannel?.env) lastChannelEnv = {room:activeRoom(), env}; // a repaint of the kept copy is not a read
  if (env?.state === "ok") { keptChannel = {room:activeRoom(), env}; return env; }
  return rideWords && !sessionPaused && keptChannel?.room === activeRoom() ? keptChannel.env : env;
}
function paintRideLine() {
  if (!rideWords && !rideLine) return;
  const shown = !!rideWords && !sessionPaused, channel = $("channel");
  if (shown && channel?.parentNode && rideLine?.parentNode !== channel.parentNode) {
    if (!rideLine) {
      rideLine = document.createElement("p"); rideLine.className = "note room-ride"; rideLine.setAttribute("role", "status");
    }
    channel.parentNode.insertBefore(rideLine, channel);
  }
  if (rideLine) { rideLine.hidden = !shown; rideLine.textContent = shown ? rideWords : ""; }
}
// The interaction API's snapshot: "Restarting your team…" while a ride follows a change the computer said restarts the
// team, "Reconnecting…" for any other ride, "" for none. A ride that ends ready leaves the kept conversation until the
// next read replaces it; one that gives up shows the last read as it was. Only this room's last read is painted again.
// With several computers, one still ready leaves the kept copy until the next read: reads go on for it.
function connectionRideChanged(snapshot) {
  const computers = snapshot?.computers || [];
  const words = computers.some(c => c.restarting) ? "Restarting your team…" : computers.some(c => c.riding) ? "Reconnecting…" : "";
  if (words === rideWords) return;
  rideWords = words;
  if (typeof workLoop !== "undefined") workLoop?.setRide?.(words);
  if (lastChannelEnv?.room === activeRoom() && (words || !computers.some(c => c.state === "ready"))) renderChannel(lastChannelEnv.env);
  else paintRideLine();
}

// WHY a card needs you, and what clears it — assignment arms plus the
// canonical work-level escalation projected by the server. Reason and
// remedy are separated by a real dash; every magnitude is the server's
// instant through ago(), never re-derived here — reading it off the deadline
// printed "overdue due in 5m" whenever the two clocks disagreed (fold F7).
// A reducer blocker is rendered separately by taskIssueNote.
//
// A card has one attention timestamp. A delivery warning can sit behind an
// escalation, so it has no independent send or queue time to display.
const WHY = {
  permission_pending: (r) => [
    taskPermissionSummary(r), "open the task for its status"],
  permission_unavailable: (r) => r.permission_incomplete && r.attention_reason.includes("permission_pending") ? null : [
    "permission history is incomplete",
    "open this task to inspect permission status; more requests may need a decision"],
  escalated: (r) => [
    r.attention_question
      ? `needs you: ${r.attention_question}`
      : "needs you — the question was not recorded",
    `asked by ${r.attention_by || "the manager"} ${ago(r.attention_since)}`],
  send_failed: () => ["The send attempt failed", "Open the task to see who is assigned."],
  never_activated: () => ["The send attempt is unconfirmed", "Open the task to check its recorded delivery status."],
  // the nudge's own reason, when the operator gave one and the capture kept
  // it: "why did somebody poke this" is the first thing the reader asks, and
  // the server already stamps it for the leading arm (fold F10)
  nudged: (r) => [`nudged ${ago(r.attention_since)} by`
                  + ` ${r.attention_by || "the operator"}, no act yet`
                  + (r.attention_act_reason ? `: ${r.attention_act_reason}` : ""),
                  "the manager should inspect the task, then reassign, withdraw, or escalate"],
  // the deadline in force: a manager's move (#2469) is read, not the dispatch's
  overdue: (r) => [`overdue ${ago(r.current_assignment?.expected_by || r.attention_since)}`,
                   "Check the deadline and latest update in the task."],
  // chunk U — a bot that REPORTED it is blocked and waiting: its newest task
  // event is `blocked_waiting` (non-terminal; the task stays open until the
  // block clears and the worker records progress or completion). `attention_since`
  // is when it blocked. Leads a stale row,
  // which excludes it — so an aged block reads this, never "no progress".
  blocked_waiting: (r) => [
    r.attention_reason[0] === "blocked_waiting" && r.attention_since
      ? `Work paused ${ago(r.attention_since)}` : "Work paused",
    "Open the task to read the latest update."],
  // chunk T — a task the bot is HOLDING but not moving on: open, delivered,
  // aging, no progress, and (the crux) the assignee is not working right now.
  // Tiered by age; `stale_tier` (amber|red) makes the card read louder as it
  // ages. `attention_since` is the last activity — dispatch, or newest progress.
  stale_task: (r) => [
    `no progress — last moved ${ago(r.attention_since)}`
      + (r.stale_tier === "red" ? " (badly stale)" : ""),
    "check the worker; reassign or withdraw explicitly if the assignment must change"],
};

function attentionWhy(r) {
  if (!r.attention) return "";
  const parts = (r.attention_reason || []).flatMap((k) => {
    const description = WHY[k]?.(r);
    if (!description) return [];
    const [reason, fix] = description;
    return [`${esc(reason)} — <small>${esc(fix)}</small>`];
  });
  if (!parts.length) return "";
  return `<div class="why">⚠ ${parts.join(" · ")}</div>`;
}

// An OUTSTANDING nudge that is not (yet) an alarm — the fold's F11. The
// `nudged` arm fires only once the grace has passed; for the thirty minutes
// before that, "somebody poked this two minutes ago" is the most useful thing
// the card can say about the row, and it is information rather than a
// warning, so it gets its own quiet line. Suppressed once the arm leads, or
// the same fact would print twice in two voices ("nudged 2m ago by chris" and
// "⚠ nudged 40m ago by chris, no act yet").
function nudgeNote(r) {
  if (!r.nudged_at) return "";
  if ((r.attention_reason || [])[0] === "nudged") return "";
  return `<div class="note">nudged ${esc(ago(r.nudged_at))} by`
    + ` ${esc(r.nudged_by || "the operator")}</div>`;
}

// The roster still groups actors by their server-stamped fleet. Task cards
// are already one per canonical Task and never infer a broadcast from words.
function groupBy(rows, keyOf) {
  const out = [], byKey = new Map();
  for (const r of rows) {
    const k = keyOf(r);
    const seen = k == null ? null : byKey.get(k);
    if (seen) { seen.push(r); continue; }
    const group = [r];
    if (k != null) byKey.set(k, group);
    out.push(group);
  }
  return out;
}

const assignmentRecovery = [
  {reasons: ["send_failed"], label: "Withdraw the task", command: "claudlobby --json task withdraw TASK_ID --reason TEXT --request-id UUID"},
  {reasons: ["overdue"], label: "Change the deadline", command: "claudlobby --json assignment reschedule ASSIGNMENT_ID --expected-by RFC3339|none --reason TEXT --request-id UUID"},
  {reasons: ["never_activated", "overdue"], label: "Reassign the task", command: "claudlobby --json task reassign TASK_ID --bot BOT --reason TEXT --request-id UUID"},
];

function assignmentCommands(reasons) {
  if (!Array.isArray(reasons) || !reasons.length) return "";
  const receipt = reasons.includes("send_failed") || reasons.includes("never_activated")
    ? '<div class="note">Check the original message receipt before retrying delivery.</div>' : "";
  return receipt + assignmentRecovery.filter(action => action.reasons.some(reason => reasons.includes(reason)))
    .map(({label, command}) => `<div class="note">${esc(label)}: <code>${esc(command)}</code></div>`).join("");
}

function taskIssueNote(r) {
  if (r.resolved) return "";
  const codes = (r.issues || []).filter((x) => x.blocking).map((x) => x.code);
  return `<div class="why">⚠ Task history unresolved: ${esc(codes.join(", ") || "unknown link")}`
    + ` — inspect ${esc(r.task_id)}</div>`;
}

let taskFilters = {status:"",assignee:"",objective:""}, taskSnapshot = null;
let taskObjectiveScope = null;
let taskHistoryHeld = false, taskHistoryBusy = false, taskHistoryVersion = 0, taskHistoryNotice = "";
function taskWindowIdentity(env) {
  return JSON.stringify([env?.data?.task_page?.window || null, env?.data?.coverage || null]);
}
function clearTaskHistory(env = {state:"loading"}) {
  if (typeof workLoop !== "undefined") workLoop?.clearTaskReturn?.();
  taskHistoryHeld = taskHistoryBusy = false; taskHistoryVersion++; taskHistoryNotice = "";
  taskSnapshot = null;
  renderTasks(env);
}
function refreshTaskHistory() {
  clearTaskHistory();
  void refreshBoards();
}
function acceptTaskPoll(env, settled = true, recordState) {
  if (taskHistoryHeld) {
    if (!settled) return taskSnapshot;
    if (env?.state === "ok" && taskWindowIdentity(env) === taskWindowIdentity(taskSnapshot)) return taskSnapshot;
    taskHistoryHeld = taskHistoryBusy = false; taskHistoryVersion++; taskHistoryNotice = "";
  }
  if (settled && typeof workLoop !== "undefined") workLoop?.updateTaskReturn?.(env);
  renderTasks(env, settled, recordState);
  return env;
}
function canLoadOlderTasks(data) {
  return data?.task_page?.version === 1 && Boolean(data.task_page.next_cursor);
}
function paintTaskHistory(env) {
  const more = $("task-load-older"), refresh = $("task-refresh"), count = $("task-history-count");
  const data = env?.state === "ok" ? env.data : null;
  const unsupported = data?.task_page?.unavailable || data?.truncated && data?.task_page?.version !== 1;
  if (more) {
    more.hidden = !canLoadOlderTasks(data);
    more.disabled = taskHistoryBusy;
    more.textContent = taskHistoryBusy ? "Loading older work…" : "Load older work";
    more.onclick = loadOlderTasks;
  }
  if (refresh) { refresh.disabled = taskHistoryBusy; refresh.onclick = refreshTaskHistory; }
  if (count) {
    count.hidden = !data;
    count.textContent = data ? `${data.tasks.length} ${data.tasks.length === 1 ? "task" : "tasks"} loaded. `
      + (data.coverage?.partial || data.truncated || data.task_page?.unavailable ? "History coverage is incomplete. " : "Reached the oldest recorded work in the selected sources. ")
      + (unsupported ? "A source needs an update to load older work. " : "")
      + (taskHistoryHeld ? "Browsing loaded history; Refresh tasks returns to newest records. " : "") + taskHistoryNotice : "";
  }
}
async function loadOlderTasks() {
  const previous = taskSnapshot, token = previous?.data?.task_page?.next_cursor;
  if (!canLoadOlderTasks(previous?.data) || taskHistoryBusy
      || typeof sessionPaused !== "undefined" && sessionPaused) return;
  taskHistoryHeld = taskHistoryBusy = true; taskHistoryNotice = "";
  const version = ++taskHistoryVersion, room = currentFleet, session = sessionEpoch;
  paintTaskHistory(previous);
  try {
    const q = fleetQuery();
    const next = await jget(`/api/tasks${q}${q ? '&' : '?'}cursor=${encodeURIComponent(token)}`);
    if (version !== taskHistoryVersion || sessionPaused || room !== currentFleet || session !== sessionEpoch) return;
    if (next?.state !== "ok" || next.data?.task_page?.version !== 1 || next.data.task_page.cursor !== token
        || taskWindowIdentity(next) !== taskWindowIdentity(previous)) {
      clearTaskHistory({state:"unavailable",remediation:"Task history changed or could not be continued. Refresh tasks to read current records."});
      return;
    }
    const rows = new Map(previous.data.tasks.map(t => [JSON.stringify([t.fleet,t.task_id]),t]));
    for (const task of next.data.tasks) {
      const key = JSON.stringify([task.fleet,task.task_id]);
      if (!rows.has(key)) rows.set(key,task);
    }
    const tasks = [...rows.values()];
    const issues = [...new Map([...(previous.data.issues || []),...(next.data.issues || [])].map(i => [JSON.stringify(i),i])).values()];
    const loaded = {...next,data:{...next.data,tasks,issues,
      issue_count:(previous.data.issue_count || 0) + (next.data.issue_count || 0),
      issues_truncated:previous.data.issues_truncated || next.data.issues_truncated,
      issue_scope:"loaded_tasks",attention_count:tasks.filter(t => t.attention).length}};
    if (typeof workLoop !== "undefined") workLoop?.updateTaskReturn?.(loaded);
    renderTasks(loaded);
  } catch { taskHistoryNotice = "Older work could not be read. Retry or refresh tasks."; }
  finally { if (version === taskHistoryVersion) { taskHistoryBusy = false; paintTaskHistory(taskSnapshot); } }
}
function taskAssigneeKey(task) {
  const assignment = task.current_assignment || task.assignment_history?.at(-1);
  if (!assignment) return "unassigned";
  const identity = assignment.assignee_uid || assignment.assignee_alias;
  return identity ? JSON.stringify([task.fleet || "",identity]) : "unknown";
}
function taskHasResolvedCompletion(task) {
  return task.state === "completed" && task.resolved === true;
}
function taskNeedsDecision(task) {
  const reasons = task.attention_reason;
  return Array.isArray(reasons) && (reasons.includes("escalated") || reasons.includes("permission_pending"));
}
function resetTaskFilters() {
  taskHistoryHeld = taskHistoryBusy = false; taskHistoryVersion++; taskHistoryNotice = "";
  taskFilters = {status:"",assignee:"",objective:""}; taskSnapshot = null;
  taskObjectiveScope = null;
  for (const rail of [$("attention"), $("tasks")]) {
    for (const summary of openTaskSummaries(rail)) summary.parentElement.open = false;
  }
  paintTaskFilters([],false);
  paintTaskObjective(null);
  paintTaskHistory(null);
}
function paintTaskObjective(data) {
  const field = $("task-objective-filter"), select = $("task-filter-objective"), progress = $("task-objective-progress");
  if (!field || !select || !progress) return null;
  const room = typeof activeRoom === "function" ? activeRoom() : "all";
  const team = room !== "all" && fleets.find(fleet => fleet.alias === room);
  const scope = team?.uid ? JSON.stringify([room, team.uid]) : null;
  if (scope !== taskObjectiveScope) taskFilters.objective = "";
  taskObjectiveScope = scope;
  const inScope = task => scope !== null && task.fleet === room && task.fleet_uid === team.uid;
  const rows = data?.tasks.filter(inScope) || [];
  const groups = [["Projects", "project", "project_key"], ["Workstreams", "workstream", "workstream_id"]];
  const key = (type, value) => JSON.stringify([type, value]);
  const choices = new Map();
  const groupsMarkup = groups.map(([label, type, property]) => {
    const values = [...new Set(rows.map(task => task[property]).filter(value => typeof value === "string" && value.trim()))].sort();
    if (!values.length) return "";
    const options = values.map(value => {
      const id = key(type, value);
      choices.set(id, [property, value]);
      return `<option value="${esc(id)}">${esc(value)}</option>`;
    }).join("");
    return `<optgroup label="${label}">${options}</optgroup>`;
  }).join("");
  const selected = data && scope ? taskFilters.objective : "";
  const missing = selected && !choices.has(selected);
  const options = '<option value="">All recorded work</option>' + groupsMarkup
    + (missing ? `<option value="${esc(selected)}">Selected objective (outside this window)</option>` : "");
  if (select.innerHTML !== options) select.innerHTML = options;
  select.value = selected;
  field.hidden = !choices.size && !selected;
  select.onchange = () => {
    if (!taskSnapshot || select.value && !choices.has(select.value)) return;
    taskFilters.objective = select.value;
    renderTasks(taskSnapshot);
  };
  progress.hidden = !selected;
  if (!selected) { progress.textContent = ""; return null; }

  const [property, value] = choices.get(selected) || [];
  const matches = task => property !== undefined && inScope(task) && task[property] === value;
  const shown = rows.filter(matches);
  const completed = shown.filter(taskHasResolvedCompletion).length;
  const decisions = shown.filter(taskNeedsDecision).length;
  const blocked = shown.filter(task => task.state === "blocked" || task.attention_reason?.includes("blocked_waiting")).length;
  const incomplete = data.coverage?.partial || data.truncated || data.task_page?.unavailable || data.task_page?.next_cursor;
  const summary = `${shown.length} loaded ${shown.length === 1 ? "task" : "tasks"} · ${completed} completed · ${decisions} awaiting a decision · ${blocked} blocked. `
    + (incomplete ? "History coverage is incomplete." : "Counts cover recorded tasks in this window.")
    + (shown.some(task => task.permission_incomplete) ? " Permission records are incomplete." : "");
  if (progress.textContent !== summary) progress.textContent = summary;
  return matches;
}
function paintTaskFilters(rows, available) {
  const status = $("task-filter-status"), assignee = $("task-filter-assignee"), reset = $("task-filter-reset");
  if (!status || !assignee || !reset) return;
  const count = $("task-filter-count");
  if (count && (!available || !taskFilters.status && !taskFilters.assignee && !taskFilters.objective)) { count.hidden = true; count.textContent = ""; }
  const choices = new Map();
  for (const task of rows) {
    const key = taskAssigneeKey(task), actor = task.current_assignment || task.assignment_history?.at(-1);
    const team = typeof fleets !== "undefined" ? fleets.find(fleet => fleet.alias === task.fleet)?.display_label : null;
    choices.set(key,key === "unassigned" ? "Unassigned" : key === "unknown" ? "Unknown assignee"
      : `${actor.assignee_short || actor.assignee_alias || actor.assignee_uid} · ${team || task.fleet || "Team not recorded"}`);
  }
  if (taskFilters.assignee && !choices.has(taskFilters.assignee))
    choices.set(taskFilters.assignee,"Selected assignee — not in this snapshot");
  const options = '<option value="">All assignees</option>' + [...choices].sort((a,b)=>a[1].localeCompare(b[1]))
    .map(([value,label]) => `<option value="${esc(value)}">${esc(label)}</option>`).join("");
  if (assignee.innerHTML !== options) assignee.innerHTML = options;
  status.value = taskFilters.status; assignee.value = taskFilters.assignee;
  status.disabled = assignee.disabled = !available;
  reset.disabled = !available || !taskFilters.status && !taskFilters.assignee && !taskFilters.objective;
  const repaint = () => { if (taskSnapshot) renderTasks(taskSnapshot); };
  status.onchange = () => { taskFilters.status = status.value; repaint(); };
  assignee.onchange = () => { taskFilters.assignee = assignee.value; repaint(); };
  reset.onclick = () => { taskFilters = {status:"",assignee:"",objective:""}; repaint(); };
}
function openTaskSummaries(rail) {
  return rail?.querySelectorAll?.(".task-record[open] > summary[data-task-record]") || [];
}
function renderTasks(env, settled = true, recordState) {
  const attEl = $("attention"), taskEl = $("tasks"), badge = $("attn-count");
  const rails = [attEl, taskEl];
  const ok = env?.state === "ok";
  const carried = recordState?.version === taskHistoryVersion ? recordState : null;
  const sameBoard = taskSnapshot || carried;
  const expanded = new Set(carried?.expanded);
  if (taskSnapshot) {
    for (const rail of rails) {
      for (const summary of openTaskSummaries(rail)) expanded.add(summary.dataset.taskRecord);
    }
  }
  const recordKey = (fleet, id) => JSON.stringify([fleet || "", id]);
  const focused = document.activeElement;
  const focusedRail = rails.find(el => el.contains?.(focused));
  const summaryKey = (focusedRail && focused?.dataset?.taskRecord) || (carried?.rail === focused ? carried?.focus : null);
  const identity = summaryKey || (focusedRail && focused?.dataset?.taskOpen
    ? recordKey(focused.dataset.taskFleet, focused.dataset.taskOpen) : null);

  // One aggregate read draws checking sources as they settle. Carry only keys
  // for those sources. Every displayed task still comes from the current reply.
  const checking = settled ? [] : (env?.data?.sources || []).filter(s => s.state === "checking").map(s => s.key + "::");
  const sourceStillChecking = key => {
    if (!checking.length) return false;
    const [, taskId] = JSON.parse(key);
    return typeof taskId === "string" && checking.some(prefix => taskId.startsWith(prefix));
  };
  if (recordState) {
    recordState.version = taskHistoryVersion;
    recordState.expanded = [...expanded].filter(sourceStillChecking);
    recordState.focus = recordState.rail = null;
  }
  taskSnapshot = ok ? env : null;
  paintTaskHistory(env);
  const objectiveMatches = paintTaskObjective(taskSnapshot?.data);
  paintTaskFilters(ok ? env.data.tasks : [], ok);
  const restoreFocus = () => {
    if (!identity) return;
    const available = el => el?.isConnected && !el.hidden && !el.disabled && !el.closest("[hidden]");
    const button = rails.flatMap(el => [...el.querySelectorAll("[data-task-open]")])
      .find(button => recordKey(button.dataset.taskFleet, button.dataset.taskOpen) === identity && available(button));
    const replacement = summaryKey ? sameBoard && button?.parentElement.querySelector(".task-record > summary") : button;
    const destination = replacement || [focusedRail, ...rails].find(available);
    if (!destination) return;
    if (!replacement) {
      destination.tabIndex = -1;
      if (summaryKey && recordState && sourceStillChecking(summaryKey)) { recordState.focus = summaryKey; recordState.rail = destination; }
    }
    destination.focus();
  };
  const coverage = ok ? env.data?.coverage : null;
  const partial = coverage?.partial === true;
  if (renderState(taskEl, env,
                  { idleWhenEmpty: (d) => !taskFilters.status && !taskFilters.assignee && !objectiveMatches && !partial && !d.tasks.length && !d.issue_count && !d.truncated })) {
    renderState(attEl, env, { idleWhenEmpty: () => true });
    badge.hidden = true;
    restoreFocus();
    return;
  }
  const rows = env.data.tasks;
  const statusMatches = taskFilters.status === "review"
    ? task => taskHasResolvedCompletion(task) || taskNeedsDecision(task)
    : task => !taskFilters.status || task.state === taskFilters.status;
  const matches = row => statusMatches(row)
    && (!taskFilters.assignee || taskAssigneeKey(row) === taskFilters.assignee) && (!objectiveMatches || objectiveMatches(row));
  const filtered = Boolean(taskFilters.status || taskFilters.assignee || objectiveMatches);
  const attn = rows.filter((r) => r.attention);
  const visible = rows.filter(matches);
  const filterCount = $("task-filter-count");
  if (filterCount) {
    filterCount.hidden = !filtered;
    const summary = !visible.length && canLoadOlderTasks(env.data)
      ? `0 of ${rows.length} match. Choose Load older work to keep looking.`
      : `${visible.length} of ${rows.length} loaded task records match.`;
    filterCount.textContent = filtered ? summary + " Filters don’t change the attention count for loaded tasks." : "";
  }
  const issueCount = env.data.issue_count || 0;
  badge.hidden = !attn.length && !issueCount && !env.data.truncated && !partial;
  badge.textContent = attn.length || "!";
  badge.title = partial || env.data.truncated ? "Task attention covers loaded records in readable sources only." : "";
  const card = (r) => {
    const st = TASK_STATUS[r.state] || { label: "state unknown", cls: "s-bad" };
    const a = r.current_assignment;
    const ended = r.terminal_event?.occurred_at;
    const when = ended ? `${st.label} ${ago(ended)}`
      : a?.expected_by ? dueLabel(a.expected_by)
      : r.state === "queued" ? `in intake since ${ago(r.created_at)}` : "";
    const last = r.assignment_history?.at(-1);
    const who = a ? (a.assignee_short || a.assignee_uid)
      : r.state === "queued" ? "fleet intake"
      : last ? `last assigned to ${last.assignee_short || last.assignee_uid}` : "fleet work";
    const delivered = r.delivery?.integrity;
    const delivery = a?.dispatch_message_id
      ? `<div class="note">Message delivery: ${esc(delivered || "unconfirmed")}</div>` : "";
    const lastAct = r.last_event?.event
      ? `<div class="note">Last act: ${esc(r.last_event.event)}`
        + ` ${esc(ago(r.last_event.occurred_at))}</div>` : "";
    const priorCount = r.assignment_count - (a ? 1 : 0);
    const prior = priorCount > 0
      ? `<div class="note">${priorCount} prior assignment(s)</div>` : "";
    const key = recordKey(r.fleet, r.task_id);
    return `<div class="card ${r.attention ? "attn" : ""}">
      <span class="st ${st.cls}">${esc(st.label)}</span>
      <button class="task-open" type="button" data-task-open="${esc(r.task_id)}" data-task-fleet="${esc(r.fleet || "")}">${esc(clip(r.title || "", 160) || "Untitled task")}</button>
      <div class="sub">${esc(who)}`
      + `${when ? ` · ${esc(when)}` : ""}</div>`
      + `<details class="task-record"${expanded.has(key) ? " open" : ""}><summary data-task-record="${esc(key)}">Record details</summary><div>task ${esc(r.task_id)}</div>${delivery}${lastAct}${prior}${assignmentCommands(r.attention_reason)}</details>`
      + taskIssueNote(r) + attentionWhy(r) + nudgeNote(r)
      + `</div>`;
  };
  const limited = env.data.truncated
    ? `<div class="card attn"><div class="why">⚠ ${taskHistoryHeld ? 'Showing loaded task history' : `Showing the newest ${esc(env.data.limit || 200)} tasks`}. Older work may still need attention.</div></div>` : "";
  const issues = issueCount
    ? `<div class="card attn"><div class="why">⚠ ${esc(issueCount)} task-history issue(s)`
      + `${env.data.issues_truncated ? " (first 50 shown)" : ""}`
      + `${env.data.issue_scope === "displayed_tasks" ? " in displayed tasks" : ""};`
      + ` inspect Plane state before treating this board as clear.</div></div>`
    : "";
  const coverageNote = partial
    ? `<div class="card attn"><div class="why">Task records are available from ${esc(coverage.reachable)}/${esc(coverage.total)} sources. Attention status is incomplete.</div></div>` : "";
  attEl.innerHTML = coverageNote + (attn.length || issues || limited
    ? limited + issues + visible.filter(r => r.attention).map(card).join("")
      + (filtered && !visible.some(r => r.attention) ? stateBlock("idle",null,null,{label:"no matching recorded tasks in this section"}) : "")
    : stateBlock("idle", null, null, { label: filtered ? "no matching recorded tasks in this section" : partial ? "no tasks need attention in readable sources" : "no tasks need attention" }));
  taskEl.innerHTML = visible.filter((r) => !r.attention).map(card).join("")
    || stateBlock("idle", null, null, { label: filtered ? "no matching recorded tasks in this section" : partial ? "no other tasks in readable sources" : "no other tasks" });
  restoreFocus();
}

function railRow(a) {
  const live = a.last_seen && (Date.now() - Date.parse(a.last_seen)) < 36e5;
  return `<div class="actor" title="${esc(a.alias)}">
    <span class="dot ${live ? "live" : ""}"></span>
    ${a.kind === "actor" && a.fleet ? `<button class="bot-inspect" type="button" data-bot-inspection="presence" data-bot-inspect="${esc(a.uid)}" aria-label="Inspect ${esc(a.short)} in ${esc(a.fleet)}">${esc(a.short)}</button>` : `<span>${esc(a.short)}</span>`}
    ${a.kind === "actor" && a.fleet ? `<button class="pill ghost" type="button" data-bot-message="${esc(a.uid)}" aria-label="Message ${esc(a.short)} in ${esc(a.fleet)}" disabled>Message ${esc(a.short)}</button>` : ""}
    ${a.provisional ? `<span class="prov-badge" title="provisional`
      + ` identity — unconfirmed by the registry">?</span>` : ""}
    <small>${esc(a.kind)} · ${esc(ago(a.last_seen))}</small></div>`;
}

// Selection uses only the current readable roster and an already admitted
// message context. It never navigates rooms or probes for write authority.
function rosterMessageRecipient(uid) {
  if (sessionPaused || typeof workLoop === "undefined" || !workLoop) return null;
  const identity = rosterIdentities.get(uid);
  if (!identity || identity.fleet !== activeRoom()
      || fleets.find(fleet => fleet.alias === identity.fleet)?.uid !== identity.fleet_uid) return null;
  const current = { ...identity, current: true };
  return workLoop.canSelectMessageRecipient(current) ? current : null;
}
function refreshRosterActions() {
  $("fleet")?.querySelectorAll("[data-bot-message]").forEach(button => {
    button.disabled = !rosterMessageRecipient(button.dataset.botMessage);
    button.title = button.disabled ? "Choose this bot’s team. Messaging also needs access on that computer." : "Compose a message to this bot";
  });
}

// The roster (item 6, #1479). In a fleet ROOM the read holds one fleet and
// the rail is the flat last-seen list it has always been. Under `all` that
// list interleaved every fleet, so the rail groups under a small header —
// the fleet's alias and its bot count — while KEEPING the recency order the
// operator reads it by: rows arrive last-seen first, so a group's first row
// is its most recent, and the groups sort by that. Names are the server's
// `short` (fleet-qualified under `all`), and no row is dropped: the header
// is added, nothing it names is taken away.
//
// WHICH fleet a row belongs to is the SERVER's stamp (`fleet`, fold F5 — a
// fleet identity is its own fleet, a bot's is read off its alias through
// inventory.fleet_of, a human's is null because it is a participant of every
// room). The page had a third spelling of that rule and no longer parses an
// alias at all. Nothing here asks which room the page thinks it is in —
// whether the READ spans fleets is what decides the grouping, and only the
// `all` read ever does.
const humanAlias = alias => typeof alias === "string" && /^(?:[a-z][a-z0-9-]{0,31}::)?human:.+/.test(alias);
let roomHumans = new Map();
function renderFleet(env) {
  roomHumans = new Map();
  const el = $("fleet");
  const focused = [...el.querySelectorAll("[data-bot-inspect]"), ...el.querySelectorAll("[data-bot-message]")]
    .find(button => button === document.activeElement);
  const focusKind = focused?.dataset.botMessage ? "botMessage" : "botInspect";
  const focusedIdentity = focused && rosterIdentities.get(focused.dataset[focusKind]);
  if (renderState(el, env,
                  { idleWhenEmpty: (d) => !d.identities.length })) {
    adoptRoster(new Map()); return;
  }
  const rows = env.data.identities;
  for (const actor of rows) if (actor.kind === "actor" && !actor.provisional && humanAlias(actor.alias)) {
    if (roomHumans.has(actor.uid)) roomHumans.set(actor.uid, null);
    else roomHumans.set(actor.uid, {uid:actor.uid, alias:actor.alias, fleet:actor.fleet});
  }
  adoptRoster(new Map(rows.filter(a => a.kind === "actor" && a.fleet)
    .map(a => [a.uid, Object.freeze({ uid: a.uid, alias: a.alias, short: a.short, fleet: a.fleet,
      fleet_uid: fleets.find(f => f.alias === a.fleet)?.uid, provisional: !!a.provisional })])));
  const groups = new Set(rows.map((a) => a.fleet).filter(Boolean));
  el.innerHTML = groups.size < 2 ? rows.map(railRow).join("") : groupBy(rows, (a) => a.fleet || "")
    .sort((x, y) => (y[0].last_seen || "").localeCompare(
      x[0].last_seen || ""))
    .map((members) => {
      const f = members[0].fleet;
      // the count is BOTS — the fleet's own identity row is not one of them
      // — and the un-fleeted group counts HUMANS, which is what it holds
      const n = members.filter((m) => m.kind === "actor").length;
      const count = `${n} ${f ? "bot" : "human"}${n === 1 ? "" : "s"}`;
      return `<div class="rail-head"><b>${esc(f || "humans")}</b>`
        + `<small>${esc(count)}</small></div>`
        + members.map(railRow).join("");
    }).join("");
  el.querySelectorAll("[data-bot-inspect]").forEach(button => {
    const identity = rosterIdentities.get(button.dataset.botInspect), version = rosterGeneration, epoch = sessionEpoch;
    button.addEventListener("click", () => {
      if (!button.isConnected || sessionPaused || epoch !== sessionEpoch || version !== rosterGeneration) return;
      inspectBot({...identity,last_seen:rows.find(a => a.uid === identity.uid)?.last_seen});
    });
  });
  el.querySelectorAll("[data-bot-message]").forEach(button => {
    const version = rosterGeneration, epoch = sessionEpoch;
    button.addEventListener("click", () => {
      if (!button.isConnected || button.disabled || sessionPaused || epoch !== sessionEpoch || version !== rosterGeneration
          || !el.contains(button)) return;
      const identity = rosterMessageRecipient(button.dataset.botMessage);
      if (identity && workLoop.selectMessageRecipient(identity)) $("work-loop").scrollIntoView({ block: "nearest" });
      else refreshRosterActions();
    });
  });
  refreshRosterActions();
  if (focusedIdentity) {
    const current = rosterIdentities.get(focusedIdentity.uid);
    if (current && Object.keys(focusedIdentity).every(key => focusedIdentity[key] === current[key])) {
      const selector = focusKind === "botMessage" ? "[data-bot-message]" : "[data-bot-inspect]";
      const replacement = [...el.querySelectorAll(selector)].find(button => button.dataset[focusKind] === current.uid);
      if (replacement) {
        if (equipmentFocus?.origin === focused) equipmentFocus.origin = replacement;
        replacement.focus();
      }
    }
  }
}
// The roster generation moves only when an inspectable identity changed: an
// unchanged refresh keeps the open equipment panel instead of refetching it,
// while any changed join still fences every button minted against the old one.
function adoptRoster(next) {
  const same = next.size === rosterIdentities.size && [...next].every(([uid, a]) => {
    const b = rosterIdentities.get(uid);
    return !!b && Object.keys(a).every(key => a[key] === b[key]);
  });
  if (!same) { rosterIdentities = next; ++rosterGeneration; }
  if (!same && typeof roomBotInspection !== "undefined" && roomBotInspection) {
    const selected = roomBotInspection.identity, replacement = next.get(selected.uid);
    if (replacement && ["uid","alias","fleet","fleet_uid","provisional"].every(key => replacement[key] === selected[key]))
      roomBotInspection.roster = rosterGeneration;
    refreshRoomBot();
  }
  if (typeof paintConversationFocus === "function") paintConversationFocus();
  if (!same && equipmentAlias && currentView === "fleet") void openEquipment(equipmentAlias);
  else refreshEquipmentAction();
}

// The header in the operator's language (chunk L, #1479): the host's totals
// — bots, working now, needing you, overdue — WITH the disclosures the cards
// carry. The page used to sum the fleet rows itself and dropped both of them
// on the way (fold F5): the unconfirmed share of the bot count, and a live
// poll that was degraded or gone. The totals are the server's now, summed in
// one place; this renders them and adds nothing.
function renderHeader(env) {
  const el = $("fleet-totals");
  if (!el) return;
  if (!env || env.state !== "ok" || !env.data || !env.data.totals) {
    el.innerHTML = `<b>—</b> bots${env?.data?.sources ? ' · <small class="warn">team summary unavailable</small>' : ''}`;
    return;
  }
  const t = env.data.totals;
  const coverage = env.data.coverage;
  const coverageCopy = t.overview_retained ? ' · <small class="warn">Refreshing summaries; totals include the last read for pending computers</small>'
    : coverage?.partial ? ` · <small class="warn">Team summaries: ${esc(coverage.reachable)}/${esc(coverage.total)} readable; totals cover readable sources</small>` : '';
  if (!t.fleets) {
    el.innerHTML = `<span class="dim">${t.overview_retained ? "no fleet recorded in last summaries" : coverage ? "no fleet recorded in readable sources" : "no fleet recorded"}</span>` + coverageCopy;
    return;
  }
  const status = env.data.fleets?.length
    ? aggregateFleetStatusCopy(env.data.fleets, t.bots) : 'session counts unavailable';
  el.innerHTML = `<b>${esc(t.bots)}</b> recorded bots · ${esc(status)}`
    + (t.provisional ? ` <small title="actors no registry scan has confirmed`
        + ` yet — a mistyped dispatch target mints one">(${esc(t.provisional)}`
        + ` unconfirmed identities)</small>` : "")
    + ` · <b>${esc(t.working)}</b> working`
    + ` · <b class="${t.attention ? "warn" : ""}">${esc(t.attention)}</b> need you`
    + ` · <b class="${t.overdue ? "warn" : ""}">${esc(t.overdue)}</b> overdue`
    + (t.live_poll !== "ok"
       ? ` <small class="warn" title="the pane sampler is not answering — the`
         + ` working count is the recorded half only">live poll`
         + ` ${esc(t.live_poll)}</small>` : "")
    // the recorder failing to RECORD is the worst gap (it makes an empty board
    // a lie), so it rides the header, not just the trust tab. Detail is on
    // Trust; here it is a loud one-liner naming the gap(s).
    + ((t.recorder_gaps && t.recorder_gaps.length)
       ? ` · <b class="warn" title="the recorder itself is failing — see the`
         + ` Trust tab for detail">⚠ recorder: `
         + `${t.recorder_gaps.map((g) => esc(g.label)).join(", ")}</b>` : "") + coverageCopy;
}

// The machinery rail's host line — from the OVERVIEW's host block, the same
// envelope the host card renders (fold F6: the rail read /api/summary and the
// card /api/overview, so the two could disagree by an instant, and the value
// also sat in a module variable nothing else read). `null` blanks it, for the
// stream's source-failure path: a stale number is worse than none (§16).
function renderHostFacts(env) {
  const el = $("host-facts");
  if (!el) return;
  if (env?.data?.sources) {
    el.textContent = env.data.sources.map(s => `${s.label}: ${(s.state === 'ok' || s.overview_retained) && s.host
      ? `${s.overview_retained ? 'last summary, refreshing · ' : ''}ingest ${s.host.last_ingest_at ? ago(s.host.last_ingest_at) : 'never'}${Number.isSafeInteger(s.host.rows) ? ` · rows ${s.host.rows}` : ''} · spool ${s.host.spool_files}`
      : s.connection_state === 'not_connected' ? 'not connected'
      : s.connection_state === 'ready' ? 'team summary unavailable' : s.state}`).join(' | ');
    return;
  }
  const h = env && env.state === "ok" && env.data ? env.data.host : null;
  el.textContent = h
    ? `host ingest ${h.last_ingest_at ? ago(h.last_ingest_at) : "never"}`
      + `${Number.isSafeInteger(h.rows) ? ` · rows ${h.rows}` : ''} · spool ${h.spool_files}`
    : "host ingest — · rows — · spool —";
}

function renderSummary(env) {
  const beat = $("beat"), label = $("beat-label");
  if (env?.data?.sources) {
    const c = env.data.coverage;
    const health = s => {
      if (s.state === 'checking') return 'checking recorder status';
      if (s.state !== 'ok') return s.connection_state === 'not_connected' ? 'not connected'
        : s.connection_state === 'disconnected' ? 'disconnected'
        : s.connection_state === 'ready' ? 'recorder status unavailable' : s.state;
      if (s.summary?.daemon_serving === false) return 'recorder DOWN';
      if (s.summary?.daemon_serving !== true) return 'recorder unknown';
      const at = Date.parse(s.provenance?.last_ingest_at);
      return Number.isFinite(at) && Date.now() - at < 12e4 ? 'recording' : 'recorder up, quiet';
    };
    beat.className = `dot ${!c.partial && env.data.sources.every(s => health(s) === 'recording') ? 'ok' : 'warn'}`;
    label.textContent = `Recorder status: ${c.reachable}/${c.total} readable · `
      + env.data.sources.map(s => `${s.label}: ${health(s)}`).join(' · ');
    return;
  }
  if (!env || env.state !== "ok") {
    beat.className = "dot";
    label.textContent = env ? `source ${env.state}` : "view daemon unreachable";
    return;
  }
  const d = env.data, prov = env.provenance;
  // the recorder's numbers moved off the header (chunk L, #1479): the header
  // answers "how is my fleet", not "how is the recorder" — the host card and
  // the machinery rail keep the latter (the rail's line is renderHostFacts,
  // off the same overview envelope as the card)
  const fresh = prov.last_ingest_at
    && (Date.now() - Date.parse(prov.last_ingest_at)) < 12e4;
  beat.className = "dot " + (d.daemon_serving ? (fresh ? "ok" : "warn") : "");
  label.textContent = d.daemon_serving
    ? (fresh ? "recording" : "recorder up, quiet") : "recorder DOWN";
}

// The two-fleet overview strip (U3): one card per fleet, one host card.
// Every figure is a server fact through the door that defines it; a
// figure the server could not source arrives null + a reason and renders
// as "unknown (reason)", never as a zero (§16). A fleet card is the tab
// switch when the host has a fleet dimension.
const OV_PRESENCE_ORDER = ["working", "idle", "stale", "unknown", "sampling",
                           "down"];
const overviewDetails = new Set(); // Tab-only presentation, keyed by canonical team UID.
function ovPresence(p) {
  const c = p.counts || {};
  const parts = OV_PRESENCE_ORDER.filter((s) => c[s] > 0)
    .map((s) => `<span class="pres pres-${s}">${c[s]} ${s}</span>`);
  if (p.live_poll !== "ok") {
    parts.push(`<span class="ov-warn">live poll ${esc(p.live_poll)}</span>`);
  }
  return parts.length ? parts.join(" ") : `<span>no presence recorded</span>`;
}
function ovNum(n, word, bad = true) {
  if (n === null || n === undefined) return `<span class="ov-warn">${esc(word)} unknown</span>`;
  return `<span class="${n > 0 && bad ? "ov-bad" : ""}">${esc(n)} ${esc(word)}</span>`;
}
function overviewQueryDiagnosticHTML(source) {
  if (source.overview_failure_boundary !== 'server_query_budget') return '';
  const value = source.overview_query_diagnostic;
  const phases = {
    "query_start": [
      null,
      "Query startup"
    ],
    "overview": [
      null,
      "Overview reduction"
    ],
    "capture_config": [
      null,
      "Capture configuration"
    ],
    "heartbeat": [
      null,
      "Heartbeat read"
    ],
    "bot_directories": [
      null,
      "Bot directories"
    ],
    "fleet_actors": [
      null,
      "Fleet actors"
    ],
    "reader_module": [
      null,
      "Reader loading"
    ],
    "fleets": [
      null,
      "Fleet read"
    ],
    "presence": [
      null,
      "Presence reduction"
    ],
    "open_assignments": [
      "OPEN_ASSIGNMENTS_AT_SQL",
      "Open assignments"
    ],
    "task_summary": [
      null,
      "Task summary"
    ],
    "newest_report": [
      "_NEWEST_REPORT_SQL",
      "Newest report"
    ],
    "reports_since": [
      "_REPORTS_SINCE_SQL",
      "Report count"
    ],
    "newest_ack": [
      null,
      "Newest acknowledgement"
    ],
    "post_ack_report_rows": [
      null,
      "Post-acknowledgement reports"
    ],
    "post_ack_reduce": [
      null,
      "Post-acknowledgement reduction"
    ],
    "provenance": [
      null,
      "Provenance read"
    ],
    "host_samples": [
      null,
      "Host samples"
    ],
    "recorder_state": [
      null,
      "Recorder state"
    ]
  };
  if (!value || typeof value !== 'object' || Array.isArray(value) ||
      Object.keys(value).sort().join() !== 'elapsed_ms,phase,phase_elapsed_ms,progress_callbacks,statement,version' ||
      value.version !== 1 || typeof value.phase !== 'string' || !Object.hasOwn(phases,value.phase) ||
      value.statement !== phases[value.phase][0]) return '';
  for (const [key,max] of [['elapsed_ms',86400000],['phase_elapsed_ms',86400000],['progress_callbacks',1000000]]) {
    if (!Number.isSafeInteger(value[key]) || value[key] < 0 || value[key] > max) return '';
  }
  if (value.phase_elapsed_ms > value.elapsed_ms) return '';
  const [statement,label] = phases[value.phase];
  return `<div class="ov-line">Active at budget check: ${label} (${statement === null ? 'helper' : 'statement'}). Request elapsed: ${value.elapsed_ms} ms; active phase: ${value.phase_elapsed_ms} ms. SQLite progress callbacks: ${value.progress_callbacks}. Wall time does not isolate SQL cost; a helper may contain several statements.</div>`;
}

function renderOverview(env) {
  const el = $("overview");
  if (!el) return;
  for (const details of el.querySelectorAll('[data-team-details]')) {
    if (details.open) overviewDetails.add(details.dataset.teamDetails);
    else overviewDetails.delete(details.dataset.teamDetails);
  }
  if (!env || (env.state !== "ok" && !env.data?.sources)) {
    el.innerHTML = stateBlock(env ? env.state : "disconnected",
                              env && env.provenance, env && env.remediation);
    return;
  }
  const d = env.data;
  const dimension = fleets.length >= 2;
  const hidden = hiddenTeams();
  const cards = d.fleets.map((f) => `
    <div class="ov-card ov-team ${
        dimension && f.alias === currentFleet ? "on" : ""}"
         data-fleet="${esc(f.alias)}" ${!showHiddenTeams && hidden.has(f.uid) && f.alias !== currentFleet && !(fleets.length === 1 && currentFleet === null) ? 'hidden' : ''}>
      <div class="ov-head"><b>${esc(f.display_label || f.alias)}</b>
        ${dimension ? `<button type="button" class="pill ghost" data-overview-fleet="${esc(f.alias)}" aria-label="Open team ${esc(f.display_label || f.alias)}">Open team</button>` : ''}</div>
      ${f.overview_retained ? `<div class="ov-line ov-warn">Refreshing · last summary ${esc(f.overview_read_at ? ago(f.overview_read_at) : 'at an unknown time')}</div>` : ''}
      <div class="ov-line ov-status-counts">${esc(fleetStatusCopy(f))}</div>
      <div class="ov-line">${ovNum(f.open, "open", false)} ·
        ${ovNum(f.attention, "need you")} · ${ovNum(f.overdue, "overdue")}</div>
      <details class="ov-team-details"${typeof f.uid === "string" && f.uid ? ` data-team-details="${esc(f.uid)}"${overviewDetails.has(f.uid) ? ' open' : ''}` : ''}>
        <summary>Team details</summary>
      <div class="ov-line">
        <span>${esc(f.bots)} recorded bot${f.bots === 1 ? "" : "s"}${
          f.provisional ? ` <small title="actors no registry scan has confirmed yet — a mistyped dispatch target mints one">(${esc(f.provisional)} unconfirmed identities)</small>` : ""}</span>
        <small>${esc(f.capture)} capture</small></div>
      <div class="ov-line">${ovPresence(f.presence)}</div>
      <div class="ov-line">
        <span title="${esc(f.orphaned_reason || "")}">${
          ovNum(f.orphaned, "orphaned")}</span></div>
      <div class="ov-line">
        <span>${f.newest_report_at
          ? `last report ${esc(ago(f.newest_report_at))}` : "no reports"}${
          f.reports_24h ? ` · ${esc(f.reports_24h)} in 24h` : ""}${
          f.unacked === null || f.unacked === undefined
            ? ` · <span class="ov-warn" title="${esc(f.unacked_reason || "")}">no ack recorded</span>`
            : ` · ${ovNum(f.unacked, "unacked")} <small title="${esc(f.acked_at || "")}">acked by ${
                esc(f.acked_by)} ${esc(ago(f.acked_at))}</small>`}</span> ·
        <span>active ${esc(ago(f.last_activity_at))}</span></div>
      </details>
    </div>`).join("");
  if (d.sources) {
    el.innerHTML = cards + d.sources.map(s => `<div class="ov-card ov-host">
      <div class="ov-head"><b>${esc(s.label)}</b><span>${esc(connectionLabel(s.connection_state))}</span></div>
      <div class="ov-line">Team summary: ${s.overview_retained ? `refreshing; showing the last read ${esc(s.overview_read_at ? ago(s.overview_read_at) : 'at an unknown time')}` : s.state === 'ok' ? 'readable' : esc(s.state)}. Connection and reads are checked separately.</div>
      <div class="ov-line">${(s.state === 'ok' || s.overview_retained) && s.host
        ? `${Number.isSafeInteger(s.host.rows) ? `${s.host.rows} rows · ` : ''}${esc(s.host.spool_files ?? 'unknown')} spooled · recorder ${s.host.daemon_serving === true ? 'up' : s.host.daemon_serving === false ? 'DOWN' : 'unknown'}`
        : s.connection_state === 'not_connected' ? 'Choose Connect above to read this computer. Its teams and bot states have not been checked.'
        : esc(s.remediation || 'Team summary unavailable. Activity and tasks are read separately.')}</div>
      <div class="ov-line">${s.overview_retained ? 'Summary refresh is in progress; activity and tasks refresh independently.' : s.connection_state === 'ready' && s.state !== 'ok'
        ? 'Team summary unavailable; activity and task records remain independent.' : 'Separate source snapshot; recent windows are per source.'}</div>
      ${s.overview_retry_paused ? `<div class="ov-line">Automatic summary retries paused. Timeout recorded ${esc(s.overview_checked_at || 'at an unknown time')}.${s.overview_read_at ? ` Last successful summary ${esc(s.overview_read_at)}.` : ' No successful summary recorded in this connection.'}</div>
        <details class="ov-team-details"><summary>Summary diagnostics</summary><div class="ov-line">${s.overview_failure_boundary === 'server_query_budget'
          ? 'Computer query budget expired. The server returned a timeout response.'
          : s.overview_failure_boundary === 'carrier_deadline'
          ? 'Browser read deadline expired. No server timeout response was established.'
          : 'Timeout boundary not identified.'} This does not identify the slow query or imply a connection failure.</div>${overviewQueryDiagnosticHTML(s)}</details>
        ${typeof interactionApi.retryOverview === 'function' && s.connection_state === 'ready' ? `<button type="button" class="pill ghost" data-overview-retry="${esc(s.key)}" aria-label="Retry summary for ${esc(s.label)}">Retry summary</button>` : ''}` : ''}
    </div>`).join('');
    return;
  }
  const h = d.host;
  // the lag STATE is the API's (ingest_lag_state) — the page only renders it
  const lag = h.ingest_lag_state === "none"
    ? `<span class="ov-warn">nothing ingested yet</span>`
    : `<span class="${h.ingest_lag_state === "warn" ? "ov-warn" : ""}">ingest lag ${
        h.ingest_lag_s | 0}s</span>`;
  const sm = h.samples;
  const facet = (k, label, fmt) => sm && sm[k] ? `${label} ${esc(fmt(sm[k].value))}` : null;
  const facets = sm ? [
    // the probe records the load TRIPLET as an object ({one, five, fifteen});
    // a scalar (an older or a foreign emitter) renders as itself
    facet("host.load", "load", (v) => v && typeof v === "object"
      ? [v.one, v.five, v.fifteen].filter((x) => x !== undefined).join(" ")
      : String(v)),
    facet("host.mem_available_mb", "free RAM", (v) => `${Math.round(v / 1024 * 10) / 10} GB`),
    facet("host.disk_free_gb", "free disk", (v) => `${v} GB`),
    facet("host.undervoltage", "undervoltage", (v) => v ? "YES" : "no"),
    facet("host.thermal_flags", "thermal", (v) => String(v)),
    // the WAL (#1905): the ceiling verdict is the API's wal_state
    sm["host.plane_wal_bytes"] ? `<span class="${h.wal_state === "over" ? "ov-warn" : ""}" title="the recorder's write-ahead log; over 4 MB, a reader is holding a snapshot or the checkpoint is not running — claudlobby plane doctor says which">WAL ${
      esc(((v) => v >= 1048576 ? `${(v / 1048576).toFixed(1)} MB` : `${Math.round(v / 1024)} KB`)(
        Number(sm["host.plane_wal_bytes"].value)))}</span>` : null,
  ].filter(Boolean).join(" · ") : `<span class="ov-warn" title="arm the plane-host-probe host timer (PLANE_EMIT_ENABLED=1) to record load, RAM, disk and thermal facets">host probe not armed</span>`;
  const spool = h.spool_state === "unreadable"
    ? `<span class="ov-bad">spool unreadable</span>`
    : ovNum(h.spool_files, "spooled");
  const host = `
    <div class="ov-card ov-host" title="the host's recorder — every fleet on this host writes here">
      <div class="ov-head"><b>host</b>
        <span class="${h.daemon_serving ? "ov-ok" : "ov-bad"}">${
          h.daemon_serving ? "recorder up" : "recorder DOWN"}</span>
        ${Number.isSafeInteger(h.rows) ? `<small>${h.rows} rows</small>` : ''}</div>
      <div class="ov-line">${spool} · ${lag}</div>
      <div class="ov-line">${facets}</div>
      ${d.capture_config === "malformed"
        ? `<div class="ov-line ov-bad">capture.json malformed — policies shown are defaults</div>` : ""}
    </div>`;
  el.innerHTML = cards + host;
}

function toggleMessageBody(e) {
  const b = e.target.closest("button.more");
  if (!b) return;
  // by STRUCTURE, not by sibling order: anything rendered between a body and
  // its button (a delivery line, a tag) breaks a walk to the button's
  // previous sibling, and breaks it SILENTLY — the toggle just stops working
  const msg = b.closest(".msg");
  const body = msg && msg.querySelector(".body");
  if (!body) return;
  const open = body.classList.toggle("open");
  b.textContent = open ? "show less" : "show more";
  if (msg.dataset.msgId) {
    if (open) openBodies.add(msg.dataset.msgId);
    else openBodies.delete(msg.dataset.msgId);
  }
}
$("channel").addEventListener("click", toggleMessageBody);
// Show message opens a summarised step's full message in place; the choice outlives the row's rebuilds.
$("channel").addEventListener("click", (e) => {
  const button = e.target.closest("button.room-step-toggle");
  const row = button?.closest(".room-step");
  const full = row?.querySelector(".room-step-full");
  if (!full) return;
  const open = full.hidden, entry = roomMessages.get(row.dataset.key);
  if (open && !full.firstElementChild) {
    if (!entry) return;
    full.innerHTML = stepMessage(entry.message);
    renderSafeMarkdownIn(document, full);
  }
  full.hidden = !open;
  button.setAttribute("aria-expanded", String(open));
  button.textContent = open ? "Hide message" : "Show message";
  if (open) openSteps.add(row.dataset.msgId); else openSteps.delete(row.dataset.msgId);
});
$("task-detail").addEventListener("click", toggleMessageBody);

// ONE delegated listener for the strip's cards (re-rendered on every refresh;
// per-card listeners were re-attached each time — simplify lens)
$("overview").addEventListener("click", (e) => {
  const retry = e.target.closest("[data-overview-retry]");
  if (retry) { void retryOverviewSummary(retry); return; }
  const button = e.target.closest("[data-overview-fleet]");
  if (button) pickFleet(button.dataset.overviewFleet);
});

// Debug rail: a ring buffer rendered ONLY while visible (the hidden rail
// used to receive DOM churn for every ledger row regardless — gauntlet).
const debugRing = [];
function pushDebugRow(row) {
  debugRing.push(row);
  if (debugRing.length > 120) debugRing.shift();
  if (!$("rail-debug").hidden) renderDebugRail();
}
function renderDebugRail() {
  $("debug").innerHTML = [...debugRing].reverse().map((row) =>
    `<div class="evt"><span>${esc(ago(row.ingested_at))}</span>`
    + `<b>${esc(row.family)}</b><span>seq ${esc(row.ingest_seq)}</span></div>`
  ).join("");
}

// ---------------------------------------------------------------------------
let refreshTimer = null;
let safetyTimer = null;
let refreshInFlight = false;
let refreshPending = false;
let generation = 0;
let sessionPaused = false;
let sessionEpoch = 0;
let overviewTimer = null;
let overviewInFlight = false;
let overviewEpoch = 0;
let overviewDueAt = 0;
const OVERVIEW_INTERVAL = 60000;

function invalidateOverview(snapshot = null) {
  ++overviewEpoch;
  overviewDueAt = 0;
  clearTimeout(overviewTimer); overviewTimer = null;
  const env = !sessionPaused && snapshot?.data?.sources ? snapshot : {state: "unavailable", provenance: null, remediation: sessionPaused
    ? "Team summary is paused until access resumes." : "Team summary is refreshing."};
  renderHeader(env); renderHostFacts(env); renderOverview(env);
}

function paintOverviewRetry(busy) {
  for (const button of $("overview")?.querySelectorAll?.('[data-overview-retry]') || []) {
    button.disabled = busy;
    button.textContent = busy ? 'Reading summary…' : 'Retry summary';
  }
}
async function retryOverviewSummary(button) {
  if (sessionPaused || agentDirectoryVisible() || overviewInFlight || !button.isConnected
      || button.disabled || button.closest('[hidden]') || typeof interactionApi.retryOverview !== 'function') return;
  if (!interactionApi.retryOverview(button.dataset.overviewRetry)) return;
  overviewDueAt = 0;
  await refreshOverview();
}
async function refreshOverview() {
  if (sessionPaused || agentDirectoryVisible() || overviewInFlight || Date.now() < overviewDueAt) return;
  overviewInFlight = true;
  paintOverviewRetry(true);
  const epoch = overviewEpoch, session = sessionEpoch;
  overviewDueAt = Date.now() + OVERVIEW_INTERVAL;
  clearTimeout(overviewTimer); overviewTimer = null;
  try {
    const paint = ov => {
      if (sessionPaused || session !== sessionEpoch || epoch !== overviewEpoch) return;
      adoptFleets(ov);
      if (syncWorkRoom()) { ++generation; scheduleRefresh(); }
      renderHeader(ov); renderHostFacts(ov); renderFleetTabs(); renderOverview(ov);
      const note = ov?.data?.sources
        ? "Computer summaries are separate snapshots. Available summaries refresh about once a minute; activity and tasks refresh independently."
        : ov?.state === "ok" ? `Team summary read at ${new Date(Date.now()).toLocaleTimeString()}; updates about once a minute.`
        : "Team summary unavailable. Retrying within a minute; activity and tasks refresh separately.";
      const el = $("overview");
      if (el) el.innerHTML = `<div class="ov-line dim">${esc(note)}</div>` + el.innerHTML;
      paintOverviewRetry(true);
    };
    paint(await jget("/api/overview", paint));
  } finally {
    overviewInFlight = false;
    paintOverviewRetry(false);
    if (!sessionPaused && !agentDirectoryVisible()) overviewTimer = setTimeout(() => {
      overviewTimer = null; void refreshOverview();
    }, Math.max(0, overviewDueAt - Date.now()));
  }
}

async function retryActivity() {
  const control = activityRecovery;
  if (!control?.retryable || control.busy || sessionPaused || !control.button.isConnected
      || control.room !== currentFleet || control.epoch !== sessionEpoch
      || control.root.hidden || $("channel").hidden || control.root.closest('[hidden]')) return;
  // Reuse an in-flight/scheduled read; repeated clicks never queue another one.
  if (refreshInFlight || refreshTimer) { control.busy = true; control.paint(); return; }
  const epoch = sessionEpoch, room = currentFleet;
  control.busy = true; control.notice = ''; control.paint();
  try { await refreshBoards(); }
  catch {
    if (!sessionPaused && epoch === sessionEpoch && room === currentFleet)
      control.notice = 'Reads could not be refreshed. Try again.';
  } finally { control.busy = false; control.paint(); }
}

async function refreshBoards() {
  if (sessionPaused || agentDirectoryVisible() && document.visibilityState === "hidden") return;
  if (refreshInFlight) { refreshPending = true; return; }
  refreshInFlight = true;
  refreshPending = false;
  clearTimeout(refreshTimer); refreshTimer = null;
  try {
  const gen = ++generation, epoch = sessionEpoch; // every paint belongs to this session
  if (!fleetsSeen) {
    // The FIRST paint learns the fleet dimension before it fetches a board:
    // every per-fleet board below is fetched IN the room, so the room must
    // be known first — the old flow fetched the firehose, discovered the
    // fleets from the roster, and refetched (one wasted round trip and one
    // flash of the wrong room on every load).
    let firstSource;
    const usable = new Promise(resolve => { firstSource = resolve; });
    const discovery = jget("/api/fleets", value => {
      if (value?.state === "ok" && value.data?.coverage?.reachable > 0) firstSource(value);
    });
    const env = await Promise.race([discovery, usable]);
    if (sessionPaused || epoch !== sessionEpoch || gen !== generation) return;
    adoptFleets(env);
    // Continue discovering the held peer without holding the first usable board.
    void discovery.then(value => {
      if (sessionPaused || epoch !== sessionEpoch || gen !== generation) return;
      adoptFleets(value);
      if (syncWorkRoom()) { ++generation; scheduleRefresh(); }
      renderFleetTabs();
    });
  }
  syncWorkRoom();
  if (agentDirectoryVisible()) {
    // Identity pushes may refresh the directory; live sampling stays on the
    // minute safety cadence (or an explicit refresh), never every ledger row.
    const readPresence = !agentPresence || Date.now() >= agentPresenceDue;
    if (readPresence) agentPresenceDue = Date.now() + 60000;
    const [identities, presence] = await Promise.all([
      jget("/api/identities"), readPresence ? jget("/api/presence") : agentPresence,
    ]);
    if (sessionPaused || epoch !== sessionEpoch || gen !== generation || !agentDirectoryVisible()) return;
    if (readPresence) agentPresence = presence || { state: "unavailable" };
    renderFleet(identities); renderAgentDirectory(identities, agentPresence);
    restartSafety();
    return;
  }
  const q = fleetQuery();
  void refreshOverview(); // the expensive summary never holds conversation rendering
  const current = () => !sessionPaused && epoch === sessionEpoch && gen === generation;
  const panel = async (url, paint) => {
    const accepted = value => { if (current()) paint(value); };
    const value = await jget(url, accepted);
    accepted(value);
    return value;
  };
  const conversation = Promise.all([
    panel(channelUrl(), value => { renderChannel(value); workLoop.updateChannel(value); }),
    (async () => {
      const recordState = {};
      const value = await jget("/api/tasks" + q, partial => { if (current()) acceptTaskPoll(partial,false,recordState); });
      return current() ? acceptTaskPoll(value,true,recordState) : value;
    })(),
  ]).then(([ch, tk]) => {
    // Partial paints never replace the work-loop's paired canonical snapshots.
    if (current()) workLoop.update(tk, ch);
  });
  await Promise.all([
    conversation,
    panel("/api/identities" + q, value => {
      renderFleet(value); renderFleetTabs();
      if (typeof syncRoomProof === "function") syncRoomProof();
      if (typeof syncTeamBots === "function") syncTeamBots();
    }),
    panel("/api/summary", renderSummary),
  ]);
  if (!current()) return;
  renderFleetTabs();
  restartSafety();
  } finally {
    refreshInFlight = false;
    if (activityRecovery) {
      activityRecovery.busy = false; activityRecovery.paint();
    }
    if (refreshPending) scheduleRefresh();
  }
}

function scheduleRefresh() { // one active read, then one refetch for intervening changes
  if (sessionPaused) return;
  if (refreshInFlight) { refreshPending = true; return; }
  if (refreshTimer) return;
  refreshTimer = setTimeout(() => { refreshTimer = null; refreshBoards(); },
                            400);
}

function restartSafety() {  // relative times re-render; missed pushes heal
  clearTimeout(safetyTimer);
  if (!sessionPaused) safetyTimer = setTimeout(refreshBoards, 60000);
}

function openStream() {
  const es = createEventSource("/api/stream");  // server starts at HEAD;
  es.onmessage = (ev) => {                    // reconnects ride Last-Event-ID
    try {
      const payload = JSON.parse(ev.data);
      for (const row of payload.rows) pushDebugRow(row);
      if (payload.rows.length || payload.coverage_changed || payload.routing_changed || payload.stream_changed) {
        if (payload.coverage_changed || payload.routing_changed || payload.stream_changed) clearTaskHistory();
        // Learning rooms schedules another board read without retiring the
        // canonical overview that just supplied those same room identities.
        if (payload.coverage_changed || payload.routing_retired) ++generation;
        if (payload.coverage_changed || payload.routing_retired) resetAgentPresence();
        if (payload.coverage_changed || payload.overview_invalidated)
          invalidateOverview(payload.overview || payload.overview_invalidated);
        scheduleRefresh();
      }
    } catch { /* malformed push — the next board refresh corrects */ }
  };
  es.addEventListener("source", (ev) => {
    if (sessionPaused) return;
    // The RECORDER's source went absent/unreadable mid-stream — typed, not
    // silence (the first version pushed these frames to no listener). The
    // header and the host line are CLEARED, not left standing: the numbers
    // they hold came from a source that has stopped answering (§16).
    try {
      const env = JSON.parse(ev.data);
      clearTaskHistory(env);
      // A refresh already in flight read the source BEFORE this loss: retire
      // it, or its older text repaints what is cleared below. The retired
      // read would have re-armed the safety timer, so the coalesced refetch
      // takes its place — the same door a pushed row uses, never a new one.
      ++generation;
      resetAgentPresence();
      invalidateOverview();
      scheduleRefresh();
      renderSummary(env);
      renderChannel(env);
      workLoop.updateChannel(env);
    } catch { /* next refresh corrects */ }
  });
  es.onerror = (event) => {
    if (event?.source) { scheduleRefresh(); return; }
    // The page cannot reach its own API — say so; never fake health.
    $("beat").className = "dot";
    $("beat-label").textContent = "reconnecting…";
    // EventSource retries itself (server sent retry: 3000)
  };
}

$("debug-toggle").addEventListener("click", () => {
  const rail = $("rail-debug");
  rail.hidden = !rail.hidden;
  if (!rail.hidden) renderDebugRail();
  $("debug-toggle").setAttribute("aria-pressed", String(!rail.hidden));
});


// ---------------------------------------------------------------------------
// Grid view + fleet tabs (Phase-4 chunk 2)
// ---------------------------------------------------------------------------

// Minimal ANSI SGR -> HTML. Every TEXT run routes through esc(); only
// class names of our own minting enter markup. Non-SGR escapes (cursor,
// OSC titles) are stripped first.
function ansiToHtml(text) {
  const cleaned = (text || "")
    .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, "")   // OSC
    .replace(/\x1b\[[0-9;?]*[@-ln-~]/g, "");   // CSI non-SGR (keeps m)
  let out = "", cls = [];
  for (const part of cleaned.split(/(\x1b\[[0-9;]*m)/)) {
    const m = part.match(/^\x1b\[([0-9;]*)m$/);
    if (!m) { if (part) out += span(cls, part); continue; }
    const codes = (m[1] || "0").split(";").map(Number);
    for (let i = 0; i < codes.length; i++) {
      const code = codes[i];
      if (code === 0) cls = [];
      else if (code === 1) cls.push("a-b");
      else if (code === 39) cls = cls.filter((c) => !/^a-\d+$/.test(c));
      else if (code === 38 || code === 48) {
        // Extended color: 38;5;N (256) or 38;2;R;G;B (truecolor) — Claude
        // panes are truecolor-heavy, so CONSUME the args (do not re-read
        // them as basic SGR codes) rather than render them. i advances past
        // the argument sequence; a nearest-basic mapping is a later polish.
        i += (codes[i + 1] === 5) ? 2 : (codes[i + 1] === 2) ? 4 : 1;
      } else if ((code >= 30 && code <= 37) || (code >= 90 && code <= 97)) {
        cls = cls.filter((c) => !/^a-\d+$/.test(c));
        cls.push(`a-${code}`);
      }
    }
  }
  return out;
  function span(c, t) {
    return c.length ? `<span class="${c.join(" ")}">${esc(t)}</span>` : esc(t);
  }
}

let currentView = "channel";
let equipmentAlias = null;
let equipmentGeneration = 0, equipmentSelection = null, equipmentFocus = null, inventoryAliases = new Set();
let roomBotInspection = null, roomBotEpoch = 0;
let rosterGeneration = 0, rosterIdentities = new Map();
let inventoryGeneration = 0;
let currentFleet = null;   // null = auto (single fleet, or no pick yet)
let gridTimer = null;
let focusTimer = null;

// The fleet DIMENSION (U1): the host's fleets come from /api/fleets — the
// registry's fleet identities — never from the roster rail, whose LIMIT-200
// last-seen window silently dropped a quiet fleet's tab on a two-fleet host.
let fleets = [];          // [{alias, bots, last_comm_at, ...}], alphabetical
let fleetsSeen = false;   // the first /api/fleets answer has landed
const PICK_KEY = "plane.fleet";
let showHiddenTeams = false;

function loadPick() {   // per-viewer convenience — may be absent or throw
  try { return localStorage.getItem(PICK_KEY); } catch { return null; }
}
function savePick(f) {
  try { localStorage.setItem(PICK_KEY, f); } catch { /* not persisted */ }
}

// Adopt a /api/fleets answer: keep the list, and settle `currentFleet` —
// the viewer's remembered pick when it still names a fleet (or "all"),
// else the server's default (the room that moved most recently), else the
// first fleet. One fleet = no dimension at all (null, no tabs).
function adoptFleets(env) {
  if (!env || !env.data || (env.state !== "ok" && !Array.isArray(env.data.fleet_choices))) return;
  fleets = env.data.fleet_choices || env.data.fleets;   // the server's order (ORDER BY alias) is the tab order
  if (typeof refreshRoomBot === "function") refreshRoomBot();
  // An empty unreadable first snapshot is not discovery. A later degraded
  // overview must not erase a dimension already learned from a readable reply.
  fleetsSeen ||= env.data.coverage?.reachable !== 0 || fleets.length > 0;
  const names = fleets.map((f) => f.alias);
  if (names.length < 2) { currentFleet = null; return; }
  if (currentFleet && (currentFleet === "all" || names.includes(currentFleet))) return;
  const stored = loadPick();
  const visible = fleets.filter(f => !hiddenTeams().has(f.uid)).map(f => f.alias);
  currentFleet = stored && (stored === "all" || names.includes(stored))
    ? stored : (visible.includes(env.data.default) ? env.data.default : visible[0] || "all");
}

function fleetQuery(sep = "?") {   // the per-fleet routes' `fleet=` axis
  return currentFleet && currentFleet !== "all"
    ? `${sep}fleet=${encodeURIComponent(currentFleet)}` : "";
}

function channelUrl() {
  return `/api/channel?limit=120${fleetQuery("&")}`;
}

// One team on one computer: workspace.css folds the teams list and the computer's parts to one line each under
// main[data-teams="1"][data-computers="1"]. markTeams marks how many teams the view has, hidden ones included, while
// connected-workspace.js marks the computers it lists; a view that lists none (before its account check, or once it
// has retired) has neither mark.
// The Computers & status drawer opens itself when its computer asks for attention (onConnectionAttention below).
// In the fold, a drawer the page opened that way closes again once connected-workspace.js says that attention
// cleared (onConnectionAttentionCleared below), or, if the fold is not showing yet then, as soon as it is. It stays
// open once the person has used it: a pointer press, a wheel or trackpad scroll or keyboard focus in it, or a close of
// their own. A drawer the person opened is never closed for them, and outside the fold nothing closes it.
// The Hosts page holds that drawer (phone-layout.js mountWorkspaceTabs); its tab says in words, " · Check", while the
// computer asks for attention.
let computersAttention = null;   // null, or "raised"/"cleared" for a drawer the page opened for attention
function markHostsAttention(raised) {
  const mark = $("view-nav")?.querySelector?.('[data-tab="hosts"] .tab-attention');
  if (mark) mark.hidden = !raised;
}
function openComputersForAttention() {
  markHostsAttention(true);
  const details = $("computers-details");
  if (details && !details.open) { details.open = true; computersAttention = "raised"; }
  else if (computersAttention === "cleared") computersAttention = "raised";
}
// The person used the drawer, so it is theirs. toggle also fires after the page's own opening: only a close counts.
function keepComputersOpen() { computersAttention = null; }
// In the fold the line scrolls to show the drawer's card: a wheel there, or a press on the line itself (its scrollbar), is use too.
function keepComputersOpenOnLine(event) { if (event.type === "wheel" || event.target === event.currentTarget) keepComputersOpen(); }
function computersToggled(event) { if (!event.target.open) computersAttention = null; else showComputerCard(); }
// In the fold on a wide screen the line scrolls inside itself, and an opened Computers & status drops below it: bring
// its computer's card, from its name to its Connect, Check connection or Disconnect, into view by scrolling the line
// itself (never scrollIntoView, which can move the page around the frame). When the line cannot show all of that, the
// buttons win. A phone's line does not scroll, so nothing moves there.
function showComputerCard() {
  const main = typeof document === "undefined" ? null : document.querySelector?.("main");
  const line = $("rail-fleet"), details = $("computers-details");
  if (main?.dataset?.teams !== "1" || main?.dataset?.computers !== "1" || !line || !details?.open) return;
  if (!(line.scrollHeight > line.clientHeight)) return;
  const card = [...(details.querySelectorAll?.(".connection-card") || [])].find(node => !node.hidden);
  if (!card) return;
  const origin = line.getBoundingClientRect().top + (line.clientTop || 0) - line.scrollTop;
  const top = card.getBoundingClientRect().top - origin, view = line.clientHeight;
  const end = (card.querySelector?.(".connection-actions") || card).getBoundingClientRect().bottom - origin;
  if (end - top > view) line.scrollTop = end - view;
  else if (end > line.scrollTop + view) line.scrollTop = Math.min(top, end - view + 8);
  else if (top < line.scrollTop) line.scrollTop = top;
}
function closeComputersAfterAttention() {
  const main = typeof document === "undefined" ? null : document.querySelector?.("main");
  const details = $("computers-details"), teams = Number(main?.dataset?.teams || 0);
  if (computersAttention !== "cleared") return;
  // More computers or teams keep today's layout, where the drawer stays as it is; with no team yet, wait for the fold.
  if (!details?.open || main?.dataset?.computers !== "1" || teams > 1) { computersAttention = null; return; }
  if (teams !== 1) return;
  computersAttention = null;
  if (!details.contains(document.activeElement)) details.open = false;
}
function attentionCleared() {
  markHostsAttention(false);
  if (computersAttention === "raised") computersAttention = "cleared";
  closeComputersAfterAttention();
}
function markTeams() {
  const main = typeof document === "undefined" ? null : document.querySelector?.("main");
  if (!main?.dataset) return;
  if (main.dataset.computers === undefined) delete main.dataset.teams;
  else main.dataset.teams = String(fleets.length);
  closeComputersAfterAttention();
}

function renderFleetTabs() {
  if (typeof updateRoomHeading === "function") updateRoomHeading();
  if (typeof markTeams === "function") markTeams();
  const el = $("fleet-tabs");
  if (!fleets.length) { el.innerHTML = ""; return; }
  const hidden = hiddenTeams(), hiddenCount = fleets.filter(f => hidden.has(f.uid)).length;
  // Per-team rooms are the DEFAULT (operator ruling): a fleet tab is always
  // selected; the merged host view is the explicit last resort.
  el.innerHTML = [...fleets.filter(f => showHiddenTeams || !hidden.has(f.uid) || f.alias === currentFleet || fleets.length === 1 && currentFleet === null).map((f) => f.alias), "all"].map((f) => {
    const meta = fleets.find((x) => x.alias === f);
    const refreshing = meta?.overview_retained && meta.source_state === 'checking' && meta.connection_state === 'ready';
    const n = meta ? `<small>${esc(refreshing ? 'Refreshing' : meta.source_state && meta.source_state !== "ok"
      ? meta.connection_state === 'ready' ? 'summary unavailable'
      : meta.connection_state === 'not_connected' ? 'not connected' : meta.source_state : `${meta.bots} recorded`)}</small>`
      : `<small>${typeof interactionApi.dispose === "function" ? "sources" : "host"}</small>`;
    return `<span class="fleet-tab-choice"><button class="pill ghost ${f === currentFleet || currentFleet === null && fleets.length === 1 && meta ? "on" : ""}"`
      + ` data-fleet="${esc(f)}" data-label="${esc(meta?.display_label || f)}"${meta && hidden.has(meta.uid) && f !== currentFleet && !(fleets.length === 1 && currentFleet === null) ? ' data-team-hidden="true"' : ''} type="button">${esc(meta?.display_label || f)} ${n}</button>`
      + (meta && typeof meta.uid === 'string' && meta.uid.trim() ? `<button class="pill ghost fleet-hide" data-hide-team="${esc(meta.uid)}" type="button" aria-label="${hidden.has(meta.uid) ? 'Show' : 'Hide'} ${esc(meta.display_label || f)} in my view">${hidden.has(meta.uid) ? 'Unhide' : 'Hide'}</button>` : '') + '</span>';
  }).join("") + (hiddenCount ? `<button class="pill ghost fleet-visibility" type="button" aria-pressed="${showHiddenTeams}">${showHiddenTeams ? 'Hide hidden teams' : 'Show hidden teams'} (${hiddenCount})</button><small class="fleet-visibility-note">Hidden only in this browser; the selected team stays visible. Combined activity and totals still include hidden teams.</small>` : '');
  el.querySelectorAll("[data-fleet]").forEach((b) =>
    b.addEventListener("click", () => pickFleet(b.dataset.fleet)));
  el.querySelectorAll("[data-hide-team]").forEach(b => b.addEventListener("click", () => {
    setTeamHidden(b.dataset.hideTeam, !hidden.has(b.dataset.hideTeam));
    renderFleetTabs(); applyFleetVisibility();
    focusFleetControl(b.dataset.hideTeam);
  }));
  el.querySelector?.('.fleet-visibility')?.addEventListener('click', () => {
    showHiddenTeams = !showHiddenTeams; renderFleetTabs(); applyFleetVisibility();
    focusFleetControl();
  });
}

// Only explicit visibility actions move focus; background reads never call it.
function focusFleetControl(uid) {
  const el = $("fleet-tabs");
  const hide = uid && [...el.querySelectorAll("[data-hide-team]")].find(b => b.dataset.hideTeam === uid);
  const selected = [...el.querySelectorAll("[data-fleet]")].find(b => b.dataset.fleet === currentFleet)
    || el.querySelectorAll("[data-fleet]")[0];
  (hide || el.querySelector?.('.fleet-visibility') || selected)?.focus?.();
}

function applyFleetVisibility() {
  const hidden = hiddenTeams();
  for (const card of $("overview")?.querySelectorAll?.(".ov-card[data-fleet]") || []) {
    const team = fleets.find(f => f.alias === card.dataset.fleet);
    card.hidden = !showHiddenTeams && hidden.has(team?.uid) && team?.alias !== currentFleet && !(fleets.length === 1 && currentFleet === null);
  }
}

// ONE pick path — the tab row and the overview strip's cards (U3) both
// land here, so a card click can never drift from a tab click.
function pickFleet(f) {
  const pickChanged = currentFleet !== f;
  if (pickChanged) {
    if (typeof closeRoomBot === "function") closeRoomBot();
    if (typeof resetConversationFocus === "function") resetConversationFocus();
    ++generation;
    closeEquipment();
  }
  currentFleet = f;
  // An explicit pick can select the same room the roster already inferred.
  if (!syncWorkRoom() && pickChanged && typeof resetTaskFilters === "function") resetTaskFilters();
  savePick(currentFleet);
  renderFleetTabs();
  applyFleetVisibility();
  for (const card of $("overview")?.querySelectorAll?.(".ov-card.ov-team") || []) {
    card.classList.toggle("on", card.dataset.fleet === currentFleet);
  }
  if (currentView === "fleet") pollFleet();   // the tab follows the pick
  if (currentView === "grid" && !agentDirectoryVisible()) pollGrid();
  refreshBoards();               // guarded path (generation stale-guard)
  if (!$("search-results").hidden) {
    // active search: re-fire in the NEW room — otherwise the visible
    // hits stay scoped to the old room under the new tab's highlight
    $("search").dispatchEvent(new Event("input"));
  }
}

let agentPresence = null, agentPresenceDue = 0;
function agentDirectoryVisible() {
  return typeof interactionApi.dispose === "function" && currentView === "grid";
}
function resetAgentPresence() {
  agentPresence = null; agentPresenceDue = 0;
  if (typeof closeRoomBot === "function") closeRoomBot();
  if (agentDirectoryVisible()) renderState($("grid"), { state: "loading" });
}
function botPresenceFacts(actor, presence) {
  const sources = presence?.data?.sources;
  const observed = presence?.data?.bots?.find(b => b.alias === actor.alias);
  const qualifier = actor.uid.match(/^([a-z][a-z0-9-]{0,31})::/)?.[1];
  // Scoped connected reads omit sources; their exact bot alias is still projected.
  const scoped = !actor.uid.includes("::") || qualifier && observed
    && actor.alias.startsWith(qualifier + "::") && actor.fleet_uid?.startsWith(qualifier + "::")
    && actor.fleet?.startsWith(qualifier + " / ");
  const source = sources ? sources.find(s => actor.uid.startsWith(s.key + "::") && actor.alias.startsWith(s.key + "::"))
    : scoped && presence?.data ? {...presence.data,state:presence.state,provenance:presence.provenance} : null;
  const live = source?.state === "ok" && source.sampler_available
    && ["up", "down"].includes(observed?.live) ? observed.live : "unknown";
  const heartbeat = source?.state === "ok" && !source.recorded_unavailable
    && observed ? PRESENCE_WORD[observed.presence] || "unknown" : "unknown";
  return {live,heartbeat,checked:source?.state === "ok" ? source.provenance?.checked_at : null};
}
function agentDirectoryCard(actor, presence) {
  const {live,heartbeat,checked} = botPresenceFacts(actor,presence);
  const team = fleets.find(f => f.alias === actor.fleet);
  return `<article class="agent-card"><h3>${esc(actor.short || actor.alias)}</h3>`
    + `<p>${esc(team?.display_label || actor.fleet)}</p>`
    + `<dl><dt>Recorded activity</dt><dd>${esc(ago(actor.last_seen))}</dd>`
    + `<dt>Live session</dt><dd>${esc(live)}</dd>`
    + `<dt>Recorded heartbeat</dt><dd>${esc(heartbeat)}</dd></dl>`
    + (checked ? `<small>Presence checked ${esc(ago(checked))}</small>` : "")
    + (actor.provisional ? `<p class="dim">Unconfirmed identity; messaging is unavailable.</p>` : "")
    + `<button class="pill ghost" type="button" data-agent-team="${esc(actor.uid)}"`
    + ` ${!team || actor.provisional ? "disabled" : ""}>Open team</button></article>`;
}
function openAgentTeam(uid) {
  if (sessionPaused || !agentDirectoryVisible()) return;
  const identity = rosterIdentities.get(uid);
  if (!identity || identity.provisional
      || fleets.find(f => f.alias === identity.fleet)?.uid !== identity.fleet_uid) return;
  // Opening a room admits its normal composer separately. Never retain a
  // recipient to select later when authority arrives, and never send here.
  setView("channel"); pickFleet(identity.fleet);
  $("fleet").scrollIntoView({ block: "nearest" });
}
function renderAgentDirectory(env, presence) {
  const el = $("grid");
  if (!env || env.state !== "ok") { renderState(el, env); return; }
  const focused = document.activeElement?.dataset?.agentTeam;
  const rows = env.data.identities.filter(a => a.kind === "actor" && a.fleet);
  const sources = env.data.sources || [];
  el.innerHTML = `<div class="agent-directory-note"><h2>Recorded agents</h2>`
    + `<p>${rows.length} agents in readable records. Open a team, then use Message beside an agent to choose the recipient. Nothing sends automatically.</p>`
    + `<p class="dim">Up to 200 recorded identities per computer; older agents may be omitted. Recorded activity does not prove a live session.</p>`
    + `<button class="pill ghost" type="button" id="agent-directory-refresh">Refresh agents and presence</button></div>`
    + sources.filter(s => s.state !== "ok").map(s => `<p class="agent-directory-note">${esc(s.label)}: ${esc(s.state)}. Its agents are not shown.</p>`).join("")
    + rows.map(a => agentDirectoryCard(a, presence)).join("")
    + (!rows.length ? `<p class="agent-directory-note">No recorded agents in the readable sources.</p>` : "");
  const epoch = sessionEpoch, version = rosterGeneration;
  el.querySelectorAll("[data-agent-team]").forEach(button => {
    button.addEventListener("click", () => {
      if (button.isConnected && !button.disabled && epoch === sessionEpoch && version === rosterGeneration)
        openAgentTeam(button.dataset.agentTeam);
    });
    if (button.dataset.agentTeam === focused && !button.disabled) button.focus();
  });
  $("agent-directory-refresh").addEventListener("click", () => {
    if (!sessionPaused && agentDirectoryVisible()) { agentPresenceDue = 0; void refreshBoards(); }
  });
}

const STATUS_DOT = { up: "live", down: "", sampling: "warn" };
const STATUS_NOTE = { down: "session down", sampling: "sampling…" };

// Presence is the DERIVED verdict (working/idle/down/stale/unknown/
// sampling) the /api/presence join computes — the plain-language word
// #1361 is about, not the raw liveness poll. The card badges it; the raw
// status still drives the terminal-frame styling below.
const PRESENCE_WORD = {
  working: "working", idle: "idle", down: "down", stale: "stale",
  unknown: "unknown", sampling: "sampling…",
};

function renderPaneCard(el, p) {
  el.className = "pane-card" + (p.status === "up" ? "" : ` s-${p.status}`);
  el._lines = p.lines;   // JS property, not a multi-KB DOM attribute
  const pr = p.presence;
  const badge = pr
    ? `<span class="pres pres-${pr}">${esc(PRESENCE_WORD[pr] || pr)}` +
      (pr === "working" && p.marker_age_s != null
        ? ` ${esc(p.marker_age_s)}s` : "") + `</span>`
    : "";
  el.innerHTML = `
    <div class="p-head"><span class="dot ${STATUS_DOT[p.status] || ""}"></span>
      ${badge}
      <b>${esc(p.bot)}</b><span class="tag">${esc(p.fleet)}</span>
      <small class="age">${p.captured_ago_s != null
        ? esc(p.captured_ago_s) + "s" : "—"}</small></div>
    <pre>${ansiToHtml(p.lines)}</pre>
    ${STATUS_NOTE[p.status]
      ? `<div class="dead-note">${esc(STATUS_NOTE[p.status])}</div>` : ""}`;
}

function paneCard(p) {
  const el = document.createElement("div");
  el.dataset.bot = p.bot;
  el.dataset.fleet = p.fleet;
  el.tabIndex = 0;                       // §16: keyboard-navigable
  el.setAttribute("role", "button");
  el.setAttribute("aria-label", `focus ${p.fleet}/${p.bot}`);
  const open = () => openFocus(p.bot, p.fleet);
  el.addEventListener("click", open);
  el.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); }
  });
  renderPaneCard(el, p);
  return el;
}

// Keyed render (§16 preserved-focus + text selection — the class the channel
// was pinned against): unchanged frames keep their DOM node so an operator
// can actually copy a bot's terminal out.
function renderGrid(env) {
  const el = $("grid");
  if (!env || env.state !== "ok") {
    el.innerHTML = stateBlock(env ? env.state : "disconnected",
                              env && env.provenance,
                              env && env.remediation);
    return;
  }
  const panes = env.data.panes;
  if (!panes.length) {
    el.innerHTML = stateBlock("idle", env.provenance,
                              "no bots discovered on this host");
    return;
  }
  const existing = new Map(
    [...el.querySelectorAll(".pane-card")].map(
      (n) => [`${n.dataset.fleet}/${n.dataset.bot}`, n]));
  const frag = document.createDocumentFragment();
  if (env.data.sampler_running === false) {
    // The one signal separating "sampler crashed, frames aging" from
    // "all well" — surfaced, never silent (§16).
    const warn = document.createElement("div");
    warn.className = "panel-state st-unreadable";
    warn.innerHTML = `<div class="label">sampler stopped — frames are` +
      ` aging</div><div class="remedy">restart the view daemon</div>`;
    frag.appendChild(warn);
  }
  for (const p of panes) {
    const prev = existing.get(`${p.fleet}/${p.bot}`);
    if (prev && prev._lines === p.lines) {
      const age = prev.querySelector(".age");
      if (age) age.textContent = p.captured_ago_s != null
        ? p.captured_ago_s + "s" : "—";
      frag.appendChild(prev);
    } else if (prev) {
      renderPaneCard(prev, p);
      frag.appendChild(prev);
    } else {
      frag.appendChild(paneCard(p));
    }
  }
  el.replaceChildren(frag);
}

// Presence rides alongside the frames: /api/grid is the terminal thumbnails
// (liveness + lines), /api/presence is the derived verdict per bot. Merge by
// alias so each card carries its working/idle/down word, and roll the counts
// into the header strip. A presence-fetch failure never blanks the grid —
// the frames still render; the badges just go absent (the recorded half is
// the degradable one).
async function pollGrid() {
  if (sessionPaused || currentView !== "grid" || agentDirectoryVisible()) return;
  const epoch = sessionEpoch, fleet = currentFleet;
  const q = fleetQuery();   // the tab's panes and verdicts (U4/U1)
  const [gridEnv, presEnv] = await Promise.all([
    jget("/api/grid" + q), jget("/api/presence" + q).catch(() => null),
  ]);
  if (sessionPaused || epoch !== sessionEpoch || currentView !== "grid" || currentFleet !== fleet) return;
  const byAlias = {};
  if (presEnv && presEnv.data) {
    for (const b of presEnv.data.bots) byAlias[b.alias] = b;
    // the recorded half can fail while the live half still answers — the
    // server discloses it (state !== ok / recorded_unavailable); surface
    // that, never swallow it into a badge-less grid with no hint
    renderPresenceStrip(presEnv.data.counts,
                        presEnv.state !== "ok" || presEnv.data.recorded_unavailable);
  }
  if (gridEnv && gridEnv.data && gridEnv.data.panes) {
    for (const p of gridEnv.data.panes) {
      const pr = byAlias[`bot:${p.fleet}/${p.bot}`];
      if (pr) { p.presence = pr.presence; p.marker_age_s = pr.marker_age_s; }
    }
  }
  renderGrid(gridEnv);
}

const PRESENCE_ORDER = ["working", "idle", "stale", "unknown", "sampling",
                        "down"];

function renderPresenceStrip(counts, recordedDown) {
  const el = $("presence-strip");
  if (!el || !counts) return;
  // only the states actually present, in a stable order — a zero is real
  // (presence_counts always carries every key) but a header of six zeros is
  // noise; the trust view is where the full breakdown lives
  const parts = PRESENCE_ORDER
    .filter((s) => counts[s] > 0)
    .map((s) => `<span class="pres pres-${s}">${counts[s]} ${s}</span>`);
  if (parts.length) {
    // whose counts these are: the room's under a tab, the host's under
    // "all" — the header is otherwise host-level, so say which
    parts.unshift(`<span>${esc(currentFleet && currentFleet !== "all"
      ? currentFleet : "host")}</span>`);
  }
  if (recordedDown) {
    // the activity half is dark — say so, never a badge-less grid with no
    // hint (the disclosure the server sent must reach the operator)
    parts.push(`<span class="pres pres-stale">activity half unavailable</span>`);
  }
  el.innerHTML = parts.join(" ");
  el.hidden = parts.length === 0;
}

function setRoomOptions(open) {
  document.body.classList.toggle("room-options-open", open);
  $("room-options")?.setAttribute?.("aria-expanded", String(open));
  if (open || $("owner-session")?.dataset?.reconnectRequired === undefined) return;
  const details = $("computers-details");
  if (details) details.open = true;
}

function setView(view) {
  if (view !== "channel" && typeof closeRoomBot === "function") closeRoomBot();
  const wasDirectory = agentDirectoryVisible();
  if (view !== "fleet") closeEquipment();
  currentView = view;
  if (view !== "channel" && typeof closeRoomInfo === "function") closeRoomInfo(false);
  setRoomOptions(false);
  if (workLoop) workLoop.setView(view);
  document.body.classList.toggle("rooms-view", view === "channel");
  document.body.classList.toggle("agent-directory-view", agentDirectoryVisible());
  $("channel").hidden = view !== "channel";
  if (view === "channel" && typeof syncRoomProof === "function") syncRoomProof();
  $("rail-right").hidden = view !== "tasks";
  $("room-focus").hidden = view !== "channel" || typeof directConversation !== "undefined" && !!directConversation;
  $("search").hidden = view !== "channel" || typeof directConversation !== "undefined" && !!directConversation;
  $("search-results").hidden = true;   // any view switch closes results
  if (view !== "channel") $("search").value = "";
  $("grid").hidden = view !== "grid";
  $("trust").hidden = view !== "trust";
  $("fleet-room").hidden = view !== "fleet";
  if (view === "fleet") pollFleet();
  // The tabs (Rooms, Tasks and the pages) are marked by phone-layout.js mountWorkspaceTabs; here only More's views.
  document.querySelectorAll("#view-nav button[data-view]:not([data-tab])").forEach((b) =>
    b.classList.toggle("on", b.dataset.view === view));
  clearInterval(gridTimer);
  if (agentDirectoryVisible()) {
    ++generation;
    clearTimeout(overviewTimer); overviewTimer = null;
    renderState($("grid"), { state: "loading" });
    void refreshBoards();
  } else if (view === "grid") {
    renderState($("grid"), { state: "loading" });
    pollGrid();
    gridTimer = setInterval(pollGrid, 5000);
  }
  if (wasDirectory && view !== "grid") { ++generation; scheduleRefresh(); }
  clearInterval(trustTimer);
  if (view === "trust") {
    renderState($("trust"), { state: "loading" });
    pollTrust();
    // A one-shot snapshot froze green while events quarantined behind it
    // (external review): filesystem-only changes add no ledger row, so SSE
    // cannot carry them — a bounded poll while the tab is visible is the
    // floor. 15s: trust is a slow surface; ages re-render each pass.
    trustTimer = setInterval(pollTrust, 15000);
  }
}

let trustTimer = null;
let trustGen = 0;   // monotonic request generation — the view check alone
                    // loses the ABA race (leave trust, return, and an OLD
                    // in-flight response lands while the view is trust
                    // again, overwriting the newer state — external round
                    // 2, probed with deferred responses)
async function pollTrust() {
  if (currentView !== "trust" || document.hidden) return;
  const gen = ++trustGen;
  const env = await jget("/api/trust");
  if (gen !== trustGen || currentView !== "trust" || document.hidden) return;
  renderTrust(env);
}
$("room-options")?.setAttribute("aria-controls", "room-focus search");
setRoomOptions(false);
$("room-options")?.addEventListener("click", event => setRoomOptions(event.currentTarget.getAttribute("aria-expanded") !== "true"));
document.querySelectorAll("#view-nav button[data-view]").forEach((b) =>
  b.addEventListener("click", () => setView(b.dataset.view)));

function openFocus(bot, fleet) {
  if (!bot) { closeFocus(); return; }   // never a titleless empty void
  clearInterval(focusTimer);   // no prior timer bleeds into this overlay
  clearInterval(gridTimer);    // pause the full-grid poll behind the overlay
  $("focus-overlay").hidden = false;
  $("focus-title").textContent = fleet ? `${bot} · ${fleet}` : bot;
  $("focus-title").dataset.bot = bot;
  $("focus-title").dataset.fleet = fleet || "";
  $("focus-pane").innerHTML = stateBlock("loading", null, null,
    { label: `opening ${bot}…`, detail: "" });   // never blank while fetching
  const q = `/api/grid?focus=${encodeURIComponent(bot)}`
    + (fleet ? `&fleet=${encodeURIComponent(fleet)}` : "");
  let lastSig = null;
  const tick = async () => {
    const env = await jget(q);   // server ships ONLY this pane
    if ($("focus-title").dataset.bot !== bot) return;  // overlay moved on
    if (!env || env.state !== "ok") {
      $("focus-pane").innerHTML = stateBlock(
        env ? env.state : "disconnected", env && env.provenance,
        env && env.remediation);
      lastSig = null;
      return;
    }
    const pane = (env.data.panes || [])[0];
    if (!pane) {   // ghost focus: a state, never "opening…" forever
      $("focus-pane").innerHTML = stateBlock("idle", null, null,
        { label: `no such pane: ${bot}`, detail: "" });
      lastSig = null;
      return;
    }
    // ONE signature over status+frame: an unchanged frame never re-renders
    // (preserved selection — including on a DOWN pane, where copying the
    // last screen matters most), and a status flip always does.
    const sig = pane.status + "\u0000" + pane.lines;
    if (sig === lastSig) return;
    lastSig = sig;
    $("focus-pane").innerHTML = (pane.status === "up" ? "" : stateBlock(
      "idle", null, null, { label: STATUS_NOTE[pane.status] || pane.status,
                            detail: "" }))
      + ansiToHtml(pane.lines);
  };
  tick();
  focusTimer = setInterval(tick, 1000);
}
function closeFocus() {
  $("focus-overlay").hidden = true;
  clearInterval(focusTimer);
  if (currentView === "grid" && !agentDirectoryVisible()) {   // resume the direct grid poll
    gridTimer = setInterval(pollGrid, 5000);
    pollGrid();
  }
}
$("focus-close").addEventListener("click", closeFocus);
$("focus-overlay").addEventListener("click", (e) => {
  if (e.target.id === "focus-overlay") closeFocus();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("focus-overlay").hidden) closeFocus();
});
document.addEventListener("visibilitychange", () => {
  // A hidden tab's open overlay must not pin the server at 1s focus cadence
  // (each tick renews the 30s TTL) — §14 honesty (reviewer finding).
  // Coming back, relative times are re-read from each record before the next poll lands.
  if (!document.hidden && conversationSnapshot && currentView === "channel") renderChannel(conversationSnapshot);
  if (document.hidden) {
    clearInterval(focusTimer); clearInterval(gridTimer);
    clearInterval(trustTimer);
    if (agentDirectoryVisible()) clearTimeout(safetyTimer);
  } else if (!$("focus-overlay").hidden && $("focus-title").dataset.bot) {
    openFocus($("focus-title").dataset.bot,
              $("focus-title").dataset.fleet || null);
  } else if (agentDirectoryVisible()) {
    scheduleRefresh();
  } else if (currentView === "grid") {
    gridTimer = setInterval(pollGrid, 5000); pollGrid();
  } else if (currentView === "trust") {
    trustTimer = setInterval(pollTrust, 15000); pollTrust();
  }
});

// ---------------------------------------------------------------------------
// Trust/gaps surface + channel search (Phase-4 final chunk)
// ---------------------------------------------------------------------------

function trustNum(n, nonzero = "trust-bad") {
  return `<span class="trust-num ${n === 0 ? "trust-ok" : nonzero}">${n}</span>`;
}

function renderTrust(env) {
  const el = $("trust");
  if (renderState(el, env)) return;
  const d = env.data;
  const emitters = d.emitters.map((e) => `
    <div class="trust-row"><b>${esc(e.emitter)}</b>
      <span>${esc(ago(e.last_at))}</span>
      <small>${e.events} events</small></div>`).join("")
    || `<div class="trust-row"><small>no emitters have fired yet</small></div>`;
  const fleets = d.fleets.map((f) => `
    <div class="trust-row"><b>${esc(f.fleet)}</b>
      <span class="tag">${esc(f.capture)} capture</span>
      <span>${f.last_comm_at ? esc(ago(f.last_comm_at)) : "no comms ever"}</span>
      <small>${f.comms} messages${f.note ? " · " + esc(f.note) : ""}</small>
    </div>`).join("");
  const reasons = d.quarantine_reasons.map((r) =>
    `<div class="reason">${esc(r.event)} — ${esc(r.reason)}</div>`).join("");
  el.innerHTML = `
    <div class="trust-block"><h3>gaps — what the recorder refused</h3>
      ${d.quarantine_state === "unreadable"
        ? `<div class="trust-row trust-bad"><b>quarantine dir unreadable</b>
             <small>cannot count refusals — this is a gap in the gap
             counter, not a zero</small></div>` : ""}
      <div class="trust-row">${trustNum(d.quarantined)}
        <b>quarantined events</b>
        <small>arrived and were refused — each is a recording gap</small></div>
      ${reasons}
      ${d.spool_state === "unreadable"
        ? `<div class="trust-row trust-bad"><b>spool unreadable</b>
             <small>cannot count pending — a gap, not a zero</small></div>`
        : `<div class="trust-row">${trustNum(d.spool_pending)}
             <b>spooled, not yet ingested</b>
             <small>${d.spool_oldest_at
               ? "oldest " + esc(ago(d.spool_oldest_at)) : ""}</small></div>`}
    </div>
    <div class="trust-block"><h3>staged — waiting for daemon recording</h3>
      ${!d.staged || d.staged.state === "unreadable"
        ? `<div class="trust-row trust-bad"><b>staged queue unavailable</b>
             <small>cannot count pending batches — a gap, not a zero</small></div>`
        : `<div class="trust-row">${trustNum(d.staged.pending)}
             <b>pending batches, not committed</b>
             <small>${esc(d.staged.bytes)} bytes${d.staged.oldest_age_s === null
               ? "" : ", oldest " + esc(d.staged.oldest_age_s) + "s"}${d.staged.full
               ? " — FULL: new emits refused" : ""}</small></div>`}
    </div>
    <div class="trust-block"><h3>doors — per-emitter freshness</h3>
      ${emitters}
    </div>
    <div class="trust-block"><h3>fleets — capture policy + liveness</h3>
      ${d.capture_config === "malformed"
        ? `<div class="trust-row trust-bad"><b>capture.json is malformed</b>
             <small>policy unreadable — modes shown are defaults</small></div>`
        : ""}
      ${fleets}
    </div>
    <div class="trust-block"><h3>identities</h3>
      <div class="trust-row">${trustNum(d.provisional_actor_suspects, "trust-warn")}
        <b>unconfirmed bot actors</b>
        <small>not confirmed by the registry — excludes external humans</small></div>
      <div class="trust-row"><span class="trust-num">${d.provisional_identities}</span>
        <b>provisional identities in total</b>
        <small>external humans can remain provisional</small></div>
    </div>`;
}

function renderSearch(env) {
  const el = $("search-results");
  if (renderState(el, env)) return;
  const hits = env.data.results;
  // §11 completeness: say what the search CANNOT see — a metadata-capture
  // room answering "no matches" alone is a false idle.
  const un = Number(env.data.unsearchable);   // server-typed ints; belt
  const part = Number(env.data.partially_indexed);
  const unsearchable = (un > 0 || part > 0)
    ? `<div class="panel-state st-idle"><div class="detail">`
      + [un > 0 ? `${un} message${un === 1 ? " has" : "s have"} no recorded`
                  + ` words here (metadata capture, or sent body-less)` : "",
         part > 0 ? `${part} message${part === 1 ? " is" : "s are"} only`
                    + ` partially indexed (body truncated at capture — a`
                    + ` term past the cap is unfindable)` : ""]
        .filter(Boolean).join(" · ")
      + `</div></div>` : "";
  if (!hits.length) {
    el.innerHTML = stateBlock("idle", null, null,
      { label: `no matches for “${env.data.query}”`, detail: "" })
      + unsearchable;  // stateBlock escapes its label
    return;
  }
  el.innerHTML = hits.map((h) => {
    // esc() the WHOLE snippet, then swap the server's PER-REQUEST random
    // markers for <mark> — markup never rides in from bot-authored text,
    // and a body carrying literal marker bytes cannot forge a highlight
    // (it cannot predict the token).
    const snip = esc(h.snip)
      .replaceAll(env.data.marker_open, "<mark>")
      .replaceAll(env.data.marker_close, "</mark>");
    return `<div class="hit">
      <b>${esc(h.sender_short)}</b>
      <span class="to">→ ${esc(h.recipient_short || "—")}</span>
      <small> · ${esc(ago(h.occurred_at))}${h.work_item_id
        ? " · work item" : ""}</small>
      <div class="snip">${snip}</div></div>`;
  }).join("") + unsearchable;
}

let searchTimer = null;
$("search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  const q = directConversation ? "" : $("search").value.trim();
  if (!q) {
    $("search-results").hidden = true;
    $("channel").hidden = false;
    return;
  }
  searchTimer = setTimeout(async () => {
    if (sessionPaused) return;
    const epoch = sessionEpoch;
    const fleetAtFire = currentFleet;   // room captured at fetch time —
    const f = fleetAtFire && fleetAtFire !== "all"
      ? `&fleet=${encodeURIComponent(fleetAtFire)}` : "";
    const env = await jget(`/api/search?q=${encodeURIComponent(q)}${f}`);
    // stale if the QUERY or the ROOM moved on (two rapid tab clicks raced
    // the old room's hits under the new tab — round 2, probed)
    if (sessionPaused || epoch !== sessionEpoch || $("search").value.trim() !== q || currentFleet !== fleetAtFire) return;
    $("channel").hidden = true;
    $("search-results").hidden = false;
    renderSearch(env);
  }, 250);
});

function resumeOwnerReads() {
  sessionPaused = false;
  invalidateOverview();
  refreshBoards();
  if (currentView === "fleet") void pollFleet();
  if ($("search").value.trim()) $("search").dispatchEvent(new Event("input"));
}

// Bootstrap LAST — after every top-level `let` (currentFleet, currentView…)
// has initialized. Placed mid-file it read those bindings in their temporal
// dead zone and threw on first load, freezing the page at its loading markup.
$("focus-overlay").hidden = true;   // a restored-open modal never survives a load
function showLoading() {
  ["channel", "tasks", "attention", "fleet"].forEach((id) =>
    renderState($(id), { state: "loading" }));
}
showLoading();
let workLoop = null;
workLoop = mountWorkLoop({ api: interactionApi, renderThread: thread => threadArticle(thread, false), refresh: scheduleRefresh,
  onMessageRecipientActivate: activateRoomRecipient,
  onActionsChange() {
    refreshEquipmentAction(); refreshRosterActions(); paintConversationFocus(); refreshRoomBot(); syncRoomProof();
  }
});
$("room-history-view").onclick = selectPersonalHistory;
document.addEventListener("keydown", personalHistoryEscape);
$("channel").addEventListener("click", openRoomInfo);
$("room-message-info-close").addEventListener("click", () => closeRoomInfo());
$("room-message-info").addEventListener("close", roomInfoClosed);
$("room-message-info-body").addEventListener("click", event => {
  const key = roomInfo?.key;
  if (key && event.target.closest("[data-task-open]")
      && workLoop.openRoomTask(event, () => messageInfoTrigger(key))) closeRoomInfo(false);
});

workLoop.missionForm = mountMissionForm(document, interactionApi.missionOperation);
let workRoom;
function syncWorkRoom() {
  const room = activeRoom();
  if (workRoom === room) return false;
  if (directConversation) resetConversationFocus();
  if (typeof resetTaskFilters === "function") resetTaskFilters();
  workRoom = room;
  workLoop.missionForm?.select(room);
  workLoop.setRoom(room);
  showLoading();
  return true;
}
function activeRoom() {
  return currentFleet || (fleets.length === 1 ? fleets[0].alias : "all");
}
const ownerSession = typeof interactionApi.mountSessionControls === "function"
  ? interactionApi.mountSessionControls({ document, element: $("owner-session"),
      onConnectionAttention: openComputersForAttention,
      onConnectionAttentionCleared: attentionCleared,
      onPause() {
        sessionPaused = true;
        keptChannel = lastChannelEnv = null; // a kept conversation never outlives its session
        if (typeof resetConversationFocus === "function") resetConversationFocus();
        if (typeof resetTaskFilters === "function") resetTaskFilters();
        activityRecovery?.paint();
        ++sessionEpoch;
        ++generation; ++trustGen;
        resetAgentPresence();
        invalidateOverview();
        // Invalidate the action context as well as reads. pause saves the
        // current draft in memory; resume must fetch fresh authority for this room.
        workLoop.pause();
        workLoop.missionForm?.select(null);
        workRoom = undefined;
        clearTimeout(refreshTimer); refreshTimer = null;
        clearTimeout(safetyTimer);
        clearTimeout(searchTimer);
        $("beat").className = "dot";
        $("beat-label").textContent = "session access paused";
      },
      onResume: resumeOwnerReads,
      onActionPause(scope, kind, recipient) { workLoop.invalidate(undefined, scope, kind, recipient); },
      onActionSourceChange(source) { workLoop.refreshActions(source); },
      // A team start finished (its goal is recorded, its team has rooms): the summary that names the rooms and the chat
      // read now, not at their next minute.
      onTeamStarted() { overviewDueAt = 0; scheduleRefresh(); },
      // Start team was approved: the view goes to Rooms in place (its tab's own press), which says the team is starting
      // until its chat opens and the lead asks what to work on.
      onTeamHanded() { const rooms = $("tab-rooms"); if (rooms && !rooms.hidden && !rooms.disabled) rooms.click(); },
      onTaskReturnChange() { workLoop.taskReturnChanged(); },
    }) : null;
if (ownerSession && typeof interactionApi.subscribe === "function") interactionApi.subscribe(connectionRideChanged);
// Rooms is the chat alone at every width, and each of the workspace's other parts is a page of its own behind a tab;
// on a phone the tabs sit behind Menu. Both are presentation only: if either fails, the page keeps its plain layout
// and everything else still runs.
try {
  teamBots = createTeamBots({ document, read: fleet => jget("/api/inventory?fleet=" + encodeURIComponent(fleet)) });
  const roster = $("fleet");
  if (roster?.parentNode) roster.parentNode.insertBefore(teamBots.element, roster.nextSibling);
} catch (error) { teamBots = null; console.error("team bots", error); }
// The Bots tab reads as it opens; each board refresh (identities) checks it again for the team chosen.
try { mountWorkspaceTabs({ document, onTab: syncTeamBots }); } catch (error) { console.error("workspace tabs", error); }
try { mountPhoneLayout({ document }); } catch (error) { console.error("phone layout", error); }
for (const [type, handler] of [["toggle", computersToggled], ["pointerdown", keepComputersOpen], ["wheel", keepComputersOpen],
  ["focusin", keepComputersOpen]]) $("computers-details")?.addEventListener(type, handler, { passive: true });
for (const type of ["pointerdown", "wheel"]) $("rail-fleet")?.addEventListener(type, keepComputersOpenOnLine, { passive: true });

// Injected multi-source transports own their streams; disposal never signs out a host.
if (typeof interactionApi.dispose === 'function') {
  window.addEventListener('pagehide', () => interactionApi.dispose(), { once: true });
  window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
}

if (!ownerSession) refreshBoards();
openStream();
if (ownerSession) {
  window.addEventListener("pagehide", () => ownerSession.dispose(), { once: true });
  window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });
}


// --- fleet inventory + per-bot equipment (#1405) ---------------------------
// The content the v1 rail demoted (208 library items flooding the participant
// list), given its own room: what is active on the fleet, and what each bot
// is composed of — "a viz over the bot directory / composed config". Pure
// read over the registry doors; alias-first; every value esc()'d.
const EQUIP_ORDER = ["expertise", "skills", "mcp", "integrations", "guardrails",
  "protocols", "resources", "lessons", "principles", "post_actions", "tools",
  "plugins", "voice"];

async function pollFleet() {
  if (sessionPaused || currentView !== "fleet") return;
  const epoch = sessionEpoch, fleet = currentFleet;
  const request = ++inventoryGeneration;
  ++equipmentGeneration; inventoryAliases.clear();
  rememberEquipmentFocus($("equip-detail"), equipmentAlias, equipmentSelection, epoch);
  renderState($("fleet-room"), { state: "loading" });
  // honor the fleet picker (the same fleet= the channel/search use); with
  // "all", every fleet the host records — cross-fleet twins come back
  // fleet-qualified from the server (gauntlet). The org tree FOLLOWS the
  // tab (U4): with a tab picked the server never falls back to its
  // first-alphabetical default.
  const f = fleetQuery();
  // org + utilization ride alongside; either failing never blanks the
  // inventory (the same opposite-failure-modes rule as grid + presence)
  const [inv, org, util] = await Promise.all([
    jget("/api/inventory" + f),
    jget("/api/org" + f).catch(() => null),
    jget("/api/utilization" + f).catch(() => null),
  ]);
  if (sessionPaused || epoch !== sessionEpoch || request !== inventoryGeneration || currentView !== "fleet" || currentFleet !== fleet) return;
  if (inv && inv.data && util && util.data) {
    const by = {};
    for (const u of util.data) by[u.alias] = u;
    for (const b of inv.data.bots) { const u = by[b.alias]; if (u) b.util = u; }
  }
  inventoryAliases = new Set(inv?.state === "ok" ? (inv.data?.bots || []).map(bot => bot.alias) : []);
  renderInventory(inv, org);
  if (equipmentAlias) void openEquipment(equipmentAlias);
}

function orgNode(n) {
  return `<li${n.cycle ? ' class="cycle"' : ""}>${esc(n.bot)}${n.cycle ? " <small>(cycle)</small>" : ""}` +
    (n.reports.length ? `<ul>${n.reports.map(orgNode).join("")}</ul>` : "") + `</li>`;
}

function countsLine(counts) {
  return EQUIP_ORDER.filter((k) => counts[k] > 0)
    .map((k) => `${counts[k]} ${k.replace("_", " ")}`).join(" · ");
}

function renderInventory(env, orgEnv) {
  const el = $("fleet-room");
  if (!env || env.state !== "ok") {
    el.innerHTML = stateBlock(env ? env.state : "disconnected",
                              env && env.provenance, env && env.remediation);
    return;
  }
  const d = env.data;
  if (!d.bots.length) {
    el.innerHTML = stateBlock("idle", env.provenance,
      "no bots keyframed yet — stage `claudlobby --root <data-root> config plan --release <sealed-release-id>` and activate the returned plan with `claudlobby --root <data-root> host activate <plan-id> --install-directory <native-user-unit-dir>`");
    return;
  }
  const bots = d.bots.map((b) => `
    <div class="bot-card" data-alias="${esc(b.alias)}" tabindex="0" role="button"
         aria-label="equipment of ${esc(b.short)}">
      <div class="bc-head"><b>${esc(b.short)}</b>
        <small>${esc(b.model || "")}${b.permissions_mode
          ? ` · ${esc(b.permissions_mode)}` : ""}</small></div>
      <div class="bc-counts">${esc(countsLine(b.counts)) || "no equipment recorded"}</div>
      ${b.util ? `<div class="bc-util">busy ${esc(b.util.busy_pct_24h)}% today · ${esc(b.util.busy_pct_7d)}% 7d</div>` : ""}
      ${b.reports_to ? `<div class="bc-org">reports to ${esc(b.reports_to)}</div>` : ""}
      ${b.manages && b.manages.length
        ? `<div class="bc-org">manages ${esc(b.manages.join(", "))}</div>` : ""}
    </div>`).join("");
  const projects = d.projects.length ? d.projects.map((p) => `
    <div class="proj-row"><b>${esc(p.title || p.key)}</b>
      <small>${esc(p.tier || "")}${p.repos.length
        ? ` · ${esc(p.repos.length)} repo${p.repos.length === 1 ? "" : "s"}` : ""}</small></div>`).join("")
    : `<div class="dim">no projects keyframed</div>`;
  // library grouped by category, collapsed — 208 rows is a wall, not a story
  const byCat = {};
  for (const it of d.library) (byCat[it.category] = byCat[it.category] || []).push(it);
  const library = Object.keys(byCat).sort().map((cat) => {
    const items = byCat[cat];
    const inUse = items.filter((i) => i.used_by.length).length;
    return `<details class="lib-group"><summary>${esc(cat)}
        <small>${items.length} · ${inUse} in use</small></summary>
      ${items.map((i) => `<div class="lib-row${i.used_by.length ? "" : " unused"}">
        <span>${esc(i.name)}${i.tier && i.tier !== "shared" ? ` <small>${esc(i.tier)}</small>` : ""}</span>
        <small>${i.shadowed ? "shadowed by an overlay copy"
          : i.used_by.length ? esc(i.used_by.join(", ")) : "unused"}</small>
      </div>`).join("")}</details>`;
  }).join("");
  const orgHtml = orgEnv && orgEnv.state === "ok" && orgEnv.data
    ? `<details class="org" open><summary>org · ${esc(orgEnv.data.fleet)}${orgEnv.data.manager ? ` · manager ${esc(orgEnv.data.manager)}` : ""}${
        orgEnv.data.cycles.length ? ` · <b>${orgEnv.data.cycles.length} reporting cycle(s)</b>` : ""}${
        orgEnv.data.malformed_edges ? ` · <b>${esc(orgEnv.data.malformed_edges)} malformed edge(s) skipped${
          (orgEnv.data.malformed_bots || []).length ? `: ${esc(orgEnv.data.malformed_bots.join(", "))}` : ""}</b>` : ""}${
        // the org tree is ONE fleet's; under the "all" pick on a multi-fleet
        // host the inventory shows every fleet — say which tree this is
        (orgEnv.data.available || []).length > 1 && (!currentFleet || currentFleet === "all")
          ? ` · <small>1 of ${orgEnv.data.available.length} fleets — pick a fleet for its tree</small>` : ""}</summary>
        <ul class="org-tree">${orgEnv.data.roots.map(orgNode).join("")}</ul></details>`
    : "";
  el.innerHTML = `
    <div id="equip-detail" hidden></div>
    <div class="inv-head">${d.counts.bots} bots · ${d.counts.projects} projects ·
      ${d.counts.library_in_use}/${d.counts.library} library items in use</div>
    ${orgHtml}
    <div class="bot-grid">${bots}</div>
    <h3>projects</h3>${projects}
    <h3>library</h3>${library}`;
  el.querySelectorAll(".bot-card").forEach((c) => {
    const alias = c.dataset.alias, version = inventoryGeneration, epoch = sessionEpoch, fleet = currentFleet;
    const open = () => {
      if (!c.isConnected || sessionPaused || currentView !== "fleet" || epoch !== sessionEpoch || version !== inventoryGeneration || fleet !== currentFleet) return;
      equipmentSelection = [...rosterIdentities.values()].find(identity => identity.alias === alias) || null;
      equipmentFocus = { alias, selection: equipmentSelection, epoch: sessionEpoch, origin: document.activeElement };
      void openEquipment(alias);
    };
    c.addEventListener("click", open);
    c.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); }
    });
  });
}

function closeEquipment() {
  ++equipmentGeneration; equipmentAlias = null; equipmentSelection = null; equipmentFocus = null;
  const box = $("equip-detail"); if (box) box.hidden = true;
}
function inspectBot(identity) {
  if (!identity || sessionPaused) return;
  if (currentView === "channel" || typeof interactionApi.dispose === "function") {
    if (activeRoom() !== "all" && activeRoom() !== identity.fleet) pickFleet(identity.fleet);
    if (currentView !== "channel") setView("channel");
    void openRoomBot(identity); return;
  }
  const origin = document.activeElement;
  const roomChanged = activeRoom() !== identity.fleet, teamOpen = currentView === "fleet";
  if (roomChanged) pickFleet(identity.fleet);
  equipmentSelection = identity; equipmentAlias = identity.alias;
  equipmentFocus = { alias: identity.alias, selection: identity, epoch: sessionEpoch, origin };
  // pickFleet already started the Team inventory read in this case.
  if (roomChanged && teamOpen) return;
  setView("fleet"); // Existing inventory/equipment renderer; never a write path.
}
function equipmentRecipient() {
  if (sessionPaused || !equipmentSelection || !inventoryAliases.has(equipmentAlias)) return null;
  const identity = rosterIdentities.get(equipmentSelection.uid);
  if (!identity || identity.alias !== equipmentAlias
      || fleets.find(fleet => fleet.alias === identity.fleet)?.uid !== identity.fleet_uid
      || ["alias", "fleet", "fleet_uid", "provisional"].some(key => identity[key] !== equipmentSelection[key])) return null;
  return { ...identity, current: true };
}
function refreshEquipmentAction() {
  const box = $("equip-detail"), button = box?.querySelector(".ed-message");
  if (!button) return;
  const identity = equipmentRecipient();
  button.disabled = !workLoop?.canSelectMessageRecipient(identity);
  const explanation = box.querySelector(".ed-message-note");
  if (explanation) explanation.textContent = !button.disabled ? ""
    : sessionPaused ? "Messaging is paused."
    : !inventoryAliases.has(equipmentAlias) ? "This bot is not in the current team. Messaging is unavailable."
    : !identity ? "This bot’s details changed or are unavailable. Select it again after the team refreshes."
    : identity.provisional ? "This bot is unconfirmed. Inspect it again after its identity is confirmed."
    : "Messaging is currently unavailable.";
}
function rememberEquipmentFocus(box, alias, selection, epoch) {
  const focused = document.activeElement;
  if (box?.contains(focused)) equipmentFocus = {
    alias, selection, epoch, origin: focused,
    control: focused.matches(".ed-message") ? ".ed-message" : ".ed-close",
  };
}
async function openEquipment(alias) {
  if (sessionPaused) return;
  const epoch = sessionEpoch, fleet = currentFleet, inventory = inventoryGeneration, roster = rosterGeneration;
  const request = ++equipmentGeneration;
  const selection = equipmentSelection;
  const box = $("equip-detail");
  if (!box) return;
  equipmentAlias = alias;
  rememberEquipmentFocus(box, alias, selection, epoch);
  box.hidden = false;
  renderState(box, { state: "loading" });
  const env = await jget(`/api/equipment?alias=${encodeURIComponent(alias)}`);
  if (sessionPaused || epoch !== sessionEpoch || request !== equipmentGeneration || fleet !== currentFleet
      || currentView !== "fleet" || inventory !== inventoryGeneration || roster !== rosterGeneration
      || equipmentSelection !== selection || equipmentAlias !== alias || box !== $("equip-detail")) return;
  const closeControl = '<button class="pill ghost ed-close" type="button">Close bot inspection</button>';
  if (!env || env.state !== "ok") {
    box.innerHTML = closeControl + stateBlock(env ? env.state : "disconnected",
                               env && env.provenance, env && env.remediation);
    finishInspection(); return;
  }
  const b = env.data;
  if (!b || b.alias !== alias) {
    box.innerHTML = closeControl + stateBlock("unknown", null, "Equipment did not match the selected bot. Inspect it again.");
    finishInspection(); return;
  }
  const chips = (arr) => (arr || []).map((x) => `<span class="chip">${esc(String(x))}</span>`).join("");
  const eq = EQUIP_ORDER.filter((k) => b.equipment[k] && (Array.isArray(b.equipment[k])
      ? b.equipment[k].length : true))
    .map((k) => `<div class="eq-row"><b>${esc(k.replace("_", " "))}</b>
      ${Array.isArray(b.equipment[k]) ? chips(b.equipment[k]) : chips([b.equipment[k]])}</div>`)
    .join("") || `<div class="dim">no equipment recorded</div>`;
  const po = b.posture || {};
  const changes = b.changes.length ? b.changes.slice(0, 20).map((c) => `
    <div class="chg-row"><small>${esc(ago(c.occurred_at) || c.occurred_at || "")}</small>
      ${c.kind && c.kind !== "updated" ? `<b>${esc(c.kind)}</b> ` : ""}${esc((c.fields || []).join(", "))}</div>`).join("")
    : `<div class="dim">no changes across ${esc(b.versions)} keyframe${b.versions === 1 ? "" : "s"}</div>`;
  box.innerHTML = `
    <div class="ed-head"><b>${esc(b.short)}</b>
      <small>${esc(b.model || "")}${b.account ? ` · ${esc(b.account)}` : ""}</small>
      <button class="pill ghost ed-close" type="button" aria-label="Close inspection of ${esc(b.short)}">close</button></div>
    <button class="pill ghost ed-message" type="button" disabled>Message this bot</button>
    <p class="note ed-message-note" role="status"></p>
    ${b.org && b.org.mission ? `<div class="ed-mission">${esc(b.org.mission)}</div>` : ""}
    <div class="ed-cols">
      <div><h4>equipment</h4>${eq}</div>
      <div><h4>posture</h4>
        <div class="eq-row"><b>permissions</b>${chips([po.permissions_mode || "—"])}</div>
        <div class="eq-row"><b>tool allow</b>${chips(po.tool_allow || [])}</div>
        <div class="eq-row"><b>tool deny</b>${chips(po.tool_deny || [])}</div>
        ${po.sandbox ? `<div class="eq-row"><b>sandbox</b>${chips([
          po.sandbox.enabled ? "enabled" : "off"])}</div>` : ""}
        <h4>org</h4>
        ${b.org && b.org.reports_to ? `<div class="eq-row"><b>reports to</b>${chips([b.org.reports_to])}</div>` : ""}
        ${b.org && b.org.manages && b.org.manages.length
          ? `<div class="eq-row"><b>manages</b>${chips(b.org.manages)}</div>` : ""}
        <h4>changes</h4>${changes}
        <details class="machinery"><summary>composed hashes</summary>
          ${Object.entries(b.composed_hashes || {}).map(([k, v]) =>
            `<div class="hash-row"><span>${esc(k)}</span><code>${esc(String(v).slice(0, 12))}</code></div>`).join("")}
        </details>
      </div>
    </div>`;
  finishInspection();
  function finishInspection() {
    const close = box.querySelector(".ed-close");
    close.addEventListener("click", () => {
      // Closing the current visible panel needs no authority. Detached controls
      // cannot close a replacement, and only a current snapshot returns focus.
      if (!close.isConnected || box !== $("equip-detail") || box.querySelector(".ed-close") !== close) return;
      const returnFocus = !sessionPaused && epoch === sessionEpoch && request === equipmentGeneration
        && inventory === inventoryGeneration && roster === rosterGeneration && fleet === currentFleet && currentView === "fleet";
      closeEquipment();
      if (returnFocus) [...$("fleet-room").querySelectorAll(".bot-card")].find(card => card.dataset.alias === alias)?.focus();
    });
    const message = box.querySelector(".ed-message");
    if (message) message.addEventListener("click", () => {
      if (!message.isConnected || box !== $("equip-detail") || request !== equipmentGeneration
          || inventory !== inventoryGeneration || roster !== rosterGeneration || epoch !== sessionEpoch) return;
      if (workLoop.selectMessageRecipient(equipmentRecipient())) {
        closeEquipment(); $("work-loop").scrollIntoView({ block: "nearest" });
      } else refreshEquipmentAction();
    });
    refreshEquipmentAction();
    if (equipmentFocus?.alias === alias && equipmentFocus.selection === selection && equipmentFocus.epoch === epoch) {
      const ticket = equipmentFocus, active = document.activeElement;
      equipmentFocus = null;
      if (!active || active === document.body || active.isConnected === false || active === ticket.origin) {
        const control = ticket.control && box.querySelector(ticket.control);
        (control && !control.disabled ? control : close).focus();
      }
    }
    box.scrollIntoView({ block: "nearest" });
  }
}

// Room inspection is a read-only presence snapshot, separate from equipment.
function roomBotPanel(create = false) {
  let panel = $("room-bot-inspection");
  if (panel?.id === "room-bot-inspection") return panel;
  const anchor = $("room-focus");
  if (!create || !anchor) return null;
  panel = document.createElement("section"); panel.id = "room-bot-inspection";
  panel.className = "room-bot-inspector"; panel.hidden = true;
  panel.setAttribute("aria-label", "Bot inspection"); anchor.after(panel);
  return panel;
}
function closeRoomBot() {
  ++roomBotEpoch; roomBotInspection = null;
  const panel = roomBotPanel();
  if (panel) { panel.innerHTML = ""; panel.hidden = true; }
}
function currentRoomBot(snapshot = roomBotInspection) {
  if (!snapshot || sessionPaused || snapshot.session !== sessionEpoch || snapshot.roster !== rosterGeneration
      || currentView !== "channel" || activeRoom() !== snapshot.room
      || snapshot.room !== "all" && snapshot.room !== snapshot.identity.fleet) return false;
  const current = rosterIdentities.get(snapshot.identity.uid);
  return !!current && !current.provisional
    && ["uid","alias","fleet","fleet_uid"].every(key => current[key] === snapshot.identity[key])
    && fleets.some(f => f.alias === current.fleet && f.uid === current.fleet_uid);
}
function conversationIdentity(uid) {
  if (sessionPaused || conversationSnapshot?.state !== "ok") return null;
  const actor = rosterIdentities.get(uid), sources = conversationSnapshot.data.sources;
  return actor && !actor.provisional && (activeRoom() === "all" || actor.fleet === activeRoom())
    && (!sources || sources.some(source => source.state === "ok" && actor.uid.startsWith(source.key + "::")
      && actor.alias.startsWith(source.key + "::"))) ? actor : null;
}
function roomBotRecipient() {
  return currentRoomBot() ? {...rosterIdentities.get(roomBotInspection.identity.uid),current:true} : null;
}
function refreshRoomBot() {
  if (!roomBotInspection) return;
  if (!currentRoomBot()) { closeRoomBot(); return; }
  const conversation = roomBotPanel()?.querySelector(".rb-conversation");
  if (conversation) conversation.disabled = !conversationIdentity(roomBotInspection.identity.uid);
  const button = roomBotPanel()?.querySelector(".ed-message");
  if (button) button.disabled = !workLoop?.canSelectMessageRecipient(roomBotRecipient());
}
async function openRoomBot(identity) {
  const current = identity && rosterIdentities.get(identity.uid);
  if (!current || current.provisional || ["alias","fleet","fleet_uid"].some(key => current[key] !== identity[key])) return;
  const snapshot = {identity:Object.freeze({...current,last_seen:identity.last_seen}),session:sessionEpoch,roster:rosterGeneration,room:activeRoom()};
  if (!currentRoomBot(snapshot)) return;
  const panel = roomBotPanel(true); if (!panel) return;
  const ticket = ++roomBotEpoch; roomBotInspection = snapshot;
  panel.hidden = false;
  const heading = `<div class="ed-head"><b>${esc(current.short || current.alias)}</b><button type="button" class="pill ghost ed-close">Close inspection</button></div>`;
  const connectClose = () => {
    const close = panel.querySelector(".ed-close");
    close.onclick = () => {
      if (!close.isConnected || ticket !== roomBotEpoch || roomBotInspection !== snapshot) return;
      closeRoomBot();
      [...($("fleet")?.querySelectorAll?.('[data-bot-inspect]') || [])]
        .find(button => button.dataset.botInspect === current.uid)?.focus();
    };
  };
  panel.innerHTML = heading + '<p class="note">Checking recorded heartbeat and live session…</p>';
  connectClose(); panel.querySelector(".ed-close").focus(); panel.scrollIntoView({block:"nearest"});
  let value;
  try { value = await jget(`/api/presence?fleet=${encodeURIComponent(current.fleet)}`); }
  catch { value = {state:"unavailable"}; }
  if (ticket !== roomBotEpoch || roomBotInspection !== snapshot) return;
  if (!currentRoomBot(snapshot)) { closeRoomBot(); return; }
  const focused = panel.contains(document.activeElement);
  const facts = botPresenceFacts(current,value);
  panel.innerHTML = heading + `<dl><dt>Recorded activity</dt><dd>${esc(snapshot.identity.last_seen ? ago(snapshot.identity.last_seen) : "unknown")}</dd>
    <dt>Live session at check</dt><dd>${esc(facts.live)}</dd>
    <dt>Recorded heartbeat</dt><dd>${esc(facts.heartbeat)}</dd>
    <dt>Presence checked</dt><dd>${esc(facts.checked ? ago(facts.checked) : "unconfirmed")}</dd></dl>
    <p class="note">Snapshot only. Refresh to check again; recorded activity alone does not mean idle.</p>
    ${value?.state !== "ok" ? '<p class="note">Presence is unavailable. No running or idle state is inferred.</p>' : ''}
    <div class="room-bot-actions"><button type="button" class="pill ghost rb-refresh">Refresh status</button>
    <button type="button" class="pill ghost rb-conversation" disabled>View conversation</button>
    ${interactionApi.readOnlyWorkspaceEntry ? "" : '<button type="button" class="pill ghost ed-message" disabled>Message this bot</button>'}
    ${typeof interactionApi.dispose !== "function" ? '<button type="button" class="pill ghost rb-equipment">Equipment details</button>' : ''}</div>`;
  connectClose();
  panel.querySelector(".rb-refresh").onclick = () => {
    if (ticket === roomBotEpoch && currentRoomBot(snapshot)) void openRoomBot(snapshot.identity);
  };
  const conversation = panel.querySelector(".rb-conversation");
  conversation.onclick = () => {
    if (!conversation.isConnected || ticket !== roomBotEpoch || !currentRoomBot(snapshot)) return;
    const actor = conversationIdentity(snapshot.identity.uid);
    if (!actor) { refreshRoomBot(); return; }
    directConversation = null; directNotice = "";
    conversationFocus = {bot:actor.alias,other:""};
    clearRoomSearch();
    closeRoomBot(); renderChannel(conversationSnapshot);
    $("room-bot")?.focus(); $("channel").scrollIntoView({block:"nearest"});
  };
  const message = panel.querySelector(".ed-message");
  if (message) message.onclick = () => {
    if (!message.isConnected || ticket !== roomBotEpoch || !currentRoomBot(snapshot)) return;
    if (workLoop.selectMessageRecipient(roomBotRecipient())) { closeRoomBot(); $("work-loop").scrollIntoView({block:"nearest"}); }
    else refreshRoomBot();
  };
  const equipment = panel.querySelector(".rb-equipment");
  if (equipment) equipment.onclick = () => {
    if (ticket !== roomBotEpoch || !currentRoomBot(snapshot)) return;
    setView("fleet"); inspectBot(snapshot.identity);
  };
  refreshRoomBot();
  if (focused) panel.querySelector(".ed-close").focus();
}
