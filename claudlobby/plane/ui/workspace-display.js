// Presentation preferences never change source routing or write authority.
const HIDDEN_TEAMS = "plane.hidden-teams.v1";
export function hiddenTeams(storage) {
  try {
    const value = JSON.parse((storage || globalThis.localStorage).getItem(HIDDEN_TEAMS));
    return new Set(Array.isArray(value) ? value.filter(v => typeof v === "string" && v.trim() && v.length <= 320).slice(0, 300) : []);
  } catch { return new Set(); }
}
export function setTeamHidden(uid, hidden, storage) {
  const next = hiddenTeams(storage);
  if (typeof uid !== "string" || !uid.trim() || uid.length > 320) return next;
  if (hidden) next.add(uid); else next.delete(uid);
  try { (storage || globalThis.localStorage).setItem(HIDDEN_TEAMS, JSON.stringify([...next])); } catch { /* local convenience only */ }
  return next;
}
export function fleetStatusCounts(fleet) {
  const recorded = Number.isSafeInteger(fleet.bots) && fleet.bots >= 0 ? fleet.bots : null;
  const counts = fleet.presence?.counts;
  const states = ["working", "idle", "down", "stale", "unknown", "sampling"];
  if (recorded === null || fleet.presence?.live_poll !== "ok" || !counts
      || !states.every(k => Number.isSafeInteger(counts[k]) && counts[k] >= 0)
      || states.reduce((n, k) => n + counts[k], 0) !== recorded)
    return { recorded, running: null, stopped: null, unconfirmed: recorded };
  return { recorded, running: counts.working + counts.idle, stopped: counts.down,
    unconfirmed: counts.stale + counts.unknown + counts.sampling };
}
export function fleetStatusCopy(fleet) {
  const c = fleetStatusCounts(fleet);
  return `${c.running ?? "unknown"} running · ${c.stopped ?? "unknown"} not running · ${c.unconfirmed ?? "unknown"} unconfirmed`;
}
export function aggregateFleetStatusCounts(fleets, recorded) {
  const unknown = {recorded, running:null, stopped:null, unconfirmed:recorded};
  if (!Number.isSafeInteger(recorded) || recorded < 0)
    return {recorded:null, running:null, stopped:null, unconfirmed:null};
  const rows = fleets.map(fleetStatusCounts);
  const represented = rows.reduce((n, row) => n + (row.recorded ?? 0), 0);
  if (!Number.isSafeInteger(represented) || represented > recorded) return unknown;
  const running = rows.reduce((n, row) => n + (row.running ?? 0), 0);
  const stopped = rows.reduce((n, row) => n + (row.stopped ?? 0), 0);
  if (!Number.isSafeInteger(running + stopped) || running + stopped > recorded) return unknown;
  // Invalid/missing fleet samples contribute no confirmed state. The host's
  // authoritative recorded total still accounts for every remaining identity.
  return {recorded, running, stopped, unconfirmed:recorded - running - stopped};
}
export function aggregateFleetStatusCopy(fleets, recorded) {
  const c = aggregateFleetStatusCounts(fleets, recorded);
  const qualifier = c.unconfirmed > 0 ? "confirmed " : "";
  return `${c.running ?? "unknown"} ${qualifier}running · ${c.stopped ?? "unknown"} ${qualifier}not running · ${c.unconfirmed ?? "unknown"} unconfirmed`;
}
export function connectionLabel(state) {
  return ({ready:"Connected", not_connected:"Not connected", denied:"Access denied", disconnected:"Disconnected",
    signed_out:"Disconnected", checking:"Checking connection", unavailable:"Connection unavailable",
    renewing:"Keeping connected", logout:"Disconnecting"})[state] || "Connection unconfirmed";
}

// A permission-decision notice is told apart by its recorded emitter, never by its text. It is for the bot, so the
// owner reads an event in plain words instead: the decision and the bot's name, with the ids left in message info.
const DECISION_EMITTER = "claudlobby.permission.notice.v1";
const DECISION_WORDS = {approve:"You allowed", decline:"You declined", revoke:"You revoked"};
// Only the owner decides, so a notice counts only from a human sender; a bot that claims the emitter stays a message.
// The same test as app.js's humanSender.
const humanSender = message => /^(?:[a-z][a-z0-9-]{0,31}::)?human:/.test(message.sender_alias);
export function permissionDecisionLine(message) {
  if (!message || message.emitter !== DECISION_EMITTER || message.message_class !== "notice" || !humanSender(message)) return null;
  const recipient = typeof message.recipient_short === "string" ? message.recipient_short.split(" / ").pop().trim() : "";
  const bot = recipient && recipient !== "—" ? recipient : "the bot";
  const decision = typeof message.body === "string" ? /^Decision: (approve|decline|revoke)$/m.exec(message.body)?.[1] : null;
  if (decision === "revoke") return `You revoked ${bot}'s permission.`;
  return decision ? `${DECISION_WORDS[decision]} ${bot}'s request.` : `You decided ${bot}'s permission request.`;
}

// Team chat shows bot-to-bot traffic as one plain line per step, the message itself one press away. Each line comes
// from recorded structure (a report's status and summary, the message class, the sender and recipient roles) and the
// first sentence of the text, with task ids, commit hashes, branch names and git commands taken out. No model reads it.
// A person's own messages, and a bot's to a person, are never summarised.
const botSide = alias => typeof alias === "string" && /^(?:[a-z][a-z0-9-]{0,31}::)?bot:./.test(alias);
const ID = String.raw`(?:\b[a-z][a-z0-9-]{0,31}::)?\b(?:wi|asg|as|msg|ev|perm|actor|fleet|host|req)_[0-9a-f]{32}\b`;
const UUID = String.raw`\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b`;
// A commit hash: 7 to 40 hex characters with at least one digit and one letter, so words and plain numbers stay.
const HASH = String.raw`\b(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b`;
// A branch name starts a word. An agent's own prefix (claude/, codex/) is always a branch; a prefix that is also an
// English word (fix/, feature/, release/) is one only when the name carries a dash, underscore or digit, so
// "prefix/suffix", "fix/feature" and "/dev/null" stay as written.
const BRANCH = String.raw`\x60?(?<![\w/.-])(?:origin\/)?(?:(?:claude|codex)\/[\w./-]*\w|(?:feat|feature|fix|bugfix|hotfix|chore|release|dev|wip)\/[\w./]*[-_0-9][\w./-]*\w)\x60?`;
// A git command and its arguments, up to a joining word or punctuation, so the rest of the sentence stays.
const GIT = /\bgit\s+(?:add|am|apply|branch|checkout|cherry-pick|clone|commit|diff|fetch|log|merge|pull|push|rebase|reset|restore|show|stash|status|switch|tag|worktree)\b(?:\s+(?!(?:and|then|but|so|or)\b)[^\s.;,!?]+)*/gi;
const PLAIN = [
  [/https?:\/\/\S+/g, url => /\/pull\/\d+/.test(url) ? "a pull request" : "a link"],
  [new RegExp(String.raw`\b(task|assignment|message|work item)\s+${ID}`, "gi"), (_, noun) => "the " + noun.toLowerCase()],
  [new RegExp(String.raw`\s*\b(?:for|in|on|of|to|from|at)\s+(?:${ID}|${UUID})`, "gi"), ""],
  [new RegExp(String.raw`\(\s*(?:commit\s+)?${HASH}\s*\)`, "gi"), ""],
  [new RegExp(`${ID}|${UUID}`, "gi"), ""],
  [new RegExp(String.raw`(?:\bcommits?\s+)?\x60?${HASH}\x60?`, "gi"), "a new version"],
  [new RegExp(String.raw`\s*\b(?:on|to|onto|into|from|in|at)\s+(?:the\s+)?(?:branch\s+)?${BRANCH}`, "gi"), ""],
  [new RegExp(String.raw`\b(?:the\s+)?branch\s+\x60?[\w./-]+\x60?|${BRANCH}`, "gi"), "a branch"],
  [GIT, ""],
];
export function plainSentence(text, limit = 160) {
  if (typeof text !== "string") return "";
  const trimmed = text.trim();
  if (/^[{[]/.test(trimmed)) { try { JSON.parse(trimmed); return ""; } catch { /* prose that starts with a bracket */ } }
  // Only the first sentence is kept, so only the start of a long body is read.
  const prose = trimmed.slice(0, 4000).replace(/```[\s\S]*?(?:```|$)/g, " ")
    .replace(/`([^`\n]*)`/g, (_, code) => /^\s*git\s/.test(code) ? " " : code)
    .replace(/\[([^\]\n]+)\]\([^)\s]+\)/g, "$1").replace(/\*\*|__/g, "");
  for (const raw of prose.split("\n")) {
    let line = raw.replace(/^\s*(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s*)/, "");
    for (const [pattern, words] of PLAIN) line = line.replace(pattern, words);
    line = line.replace(/\(\s*[,;]?\s*\)/g, "").replace(/\s+([,.;:!?])/g, "$1").replace(/([,;:])(?=[,;:.!?])/g, "")
      .replace(/\s{2,}/g, " ").replace(/^[\s,;:.!?–—-]+/, "").trim();
    if (!/[\p{L}\p{N}]/u.test(line)) continue;
    let sentence = (/^(.+?(?<!\b(?:e\.g|i\.e|vs))[.!?])(?=\s|$)/.exec(line)?.[1] || line).replace(/:$/, "");
    if (sentence.length > limit) sentence = sentence.slice(0, limit).replace(/\s+\S*$/, "") + "…";
    return sentence[0].toUpperCase() + sentence.slice(1);
  }
  return "";
}
// A task's name inside a line: its first plain sentence, without a closing stop.
const taskName = title => plainSentence(title, 100).replace(/[.!?]$/, "");
// The role a bot plays: the last part of its shown name, capitalised ("Example team / lead" and "eng/lead": "Lead").
const role = name => {
  const last = typeof name === "string" ? name.split("/").map(part => part.trim()).filter(Boolean).pop() : "";
  return last && last !== "—" ? last[0].toUpperCase() + last.slice(1) : "A bot";
};
const REPORT_KIND = {progress:"Update", completed:"Done", blocked:"Blocked", failed:"Could not finish"};
const CLASS_KIND = {question:"Question", answer:"Answer"};
// Nothing shows the message as delivered, and its last sending row says the sending failed.
const sendingFailed = message => message.delivery !== "delivered"
  && Array.isArray(message.tx) && message.tx[message.tx.length - 1]?.event === "failed";
export function stepSummary(message, thread = null) {
  if (!message || !botSide(message.sender_alias) || !botSide(message.recipient_alias)) return null;
  const sender = role(message.sender_short), recipient = role(message.recipient_short), route = `${sender} → ${recipient}`;
  const words = message.body_words ?? message.body;
  const report = message.report;
  let kind, text;
  if (report?.state === "captured") [kind, text] = [REPORT_KIND[report.status] || "Report", plainSentence(words)];
  else if (report && report.state !== "legacy") [kind, text] = ["Report", "the report's content is not shown here."];
  else if (message.message_class === "task_request" && message.command_type === "task") {
    [kind, text] = ["New task", plainSentence(thread?.title) || plainSentence(words)];
  } else [kind, text] = [CLASS_KIND[message.message_class] || null, plainSentence(words)];
  if (!text) text = words ? "Sent a message." : "Content not recorded.";
  const trouble = ["truncated", "altered"].includes(message.delivery) ? "Arrived incomplete"
    : sendingFailed(message) ? "Not delivered" : null;
  return {sender, recipient, route, kind, text, trouble, line: `${route}${kind ? ` · ${kind}` : ""}: ${text}${trouble ? ` (${trouble})` : ""}`};
}
// A recheck is the core asking the lead about overdue work: an event about the task, never a message from a person.
// Told apart by its recording door (the task emitter's query) and the fixed opening the door writes.
export function recheckLine(message, thread = null) {
  if (!message || message.emitter !== "claudlobby.tasks.v1" || message.message_class !== "task_request"
      || message.command_type !== "query" || typeof message.body !== "string"
      || !/^(?:\[Claudlobby task recheck\] |Bookkeeping ask in digest )/.test(message.body)) return null;
  const title = taskName(thread?.title);
  // Only the digest is sent, so the read gives its result to every ask in it. An older computer's read has no
  // `recheck`; there the digest's own sending row still says that it failed.
  const failed = message.recheck ? message.recheck.state === "not_sent" : sendingFailed(message);
  return `${role(message.recipient_short)} ${failed ? "could not be" : "was"} asked for an update on ${title ? `“${title}”` : "an open task"}.`;
}
// A key notice is the hourly key check telling a bot to pause work or take it up again: an event, never a message from
// a person. Its recording door alone tells it apart, so a notice whose text is not shown is an event line too.
export function keyNoticeLine(message) {
  if (message?.emitter !== "key-check" || message.message_class !== "notice") return null;
  const [, ended, key] = /^\[key problem( ended)?\] (.+?) \(/.exec(message.body ?? "") ?? [];
  const what = !key ? "about a key problem" : ended ? `that the problem with ${key} is over` : `that ${key} does not work`;
  return `${role(message.recipient_short)} ${sendingFailed(message) ? "could not be told" : "was told"} ${what}.`;
}
const TASK_EVENT = {accepted:"Task accepted", reassigned:"Task handed to another bot", completed:"Task completed"};
export function taskEventLine(event, title) {
  const subject = taskName(title);
  if (event?.event !== "escalated") return {label: TASK_EVENT[event?.event] || "Task update", text: subject};
  let detail = null;
  try { detail = JSON.parse(event.detail); } catch { /* the title still says which task */ }
  // The record names who asked as `by` (the escalation door also stores it as the event's actor).
  const by = detail?.by ?? detail?.actor;
  const asker = botSide(by) ? role(by) : "The team";
  return {label: `${asker} is asking you`, text: plainSentence(detail?.question) || subject};
}
