import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { runInNewContext } from "node:vm";
import { permissionDecisionLine, stepSummary, recheckLine, keyNoticeLine, taskEventLine } from "../claudlobby/plane/ui/workspace-display.js";

const notice = (decision, extra = {}) => ({
  emitter: "claudlobby.permission.notice.v1", message_class: "notice", recipient_short: "lead",
  sender_short: "Owner", sender_alias: "human:owner", msg_id: "msg_" + "1".repeat(32), occurred_at: "2026-12-13T10:00:00Z",
  body: `[Claudlobby permission decision]\nDecision: ${decision}\nPermission: perm_x\nTask: wi_x\nAssignment: asg_x\nDecision request: r\nCheck permission again.`,
  ...extra });

test("a decision notice reads as one plain sentence per decision", () => {
  assert.equal(permissionDecisionLine(notice("approve")), "You allowed lead's request.");
  assert.equal(permissionDecisionLine(notice("decline")), "You declined lead's request.");
  assert.equal(permissionDecisionLine(notice("revoke")), "You revoked lead's permission.");
  assert.equal(permissionDecisionLine(notice("other")), "You decided lead's permission request.");
});

test("the bot name drops a source label and the ids never reach the sentence", () => {
  const line = permissionDecisionLine(notice("approve", { recipient_short: "Example team / lead" }));
  assert.equal(line, "You allowed lead's request.");
  assert.doesNotMatch(line, /perm_|wi_|asg_|Decision request/);
  assert.equal(permissionDecisionLine(notice("approve", { recipient_short: null })), "You allowed the bot's request.");
});

test("an ordinary message is unchanged, even one that copies the notice text", () => {
  assert.equal(permissionDecisionLine({ ...notice("approve"), emitter: "claudlobby.message.v1" }), null);
  assert.equal(permissionDecisionLine({ ...notice("approve"), message_class: "chat" }), null);
  assert.equal(permissionDecisionLine({ message_class: "chat", body: "hello" }), null);
  assert.equal(permissionDecisionLine(null), null);
  // A non-owner emitter claiming the marker and class stays an ordinary message.
  assert.equal(permissionDecisionLine({ ...notice("approve"), sender_alias: "bot:example/lead" }), null);
  assert.equal(permissionDecisionLine({ ...notice("approve"), sender_alias: undefined }), null);
});

test("the room draws the notice as an event row with text only and message info", async () => {
  const source = await readFile(new URL("../claudlobby/plane/ui/app.js", import.meta.url), "utf8");
  const start = source.indexOf("function roomRow(entry, proof)"), end = source.indexOf("let roomInfo = null");
  const make = () => { const node = { children: [], dataset: {}, attrs: {}, set innerHTML(v) { this.html = v; },
    append(...n) { this.children.push(...n); }, setAttribute(k, v) { this.attrs[k] = v; } }; return node; };
  const c = { document: { createElement: make }, permissionDecisionLine, stepSummary, recheckLine, keyNoticeLine, taskEventLine, openSteps: new Set(), ago: () => "now", nudgeReason: () => null,
    humanSender: () => true, roomParticipant: () => "x", roomAddress: () => "x", viewerSide: () => false, bodyBlock: () => "", deliveryLine: () => "",
    esc: x => x, threadTitle: () => "", renderSafeMarkdownIn: () => {} };
  runInNewContext(source.slice(start, end) + "\nthis.roomRow = roomRow;", c);
  const row = c.roomRow({ id: "message:1", message: notice("decline"), thread: {} }, null);
  assert.match(row.className, /room-decision-event/);
  assert.equal(row.html, undefined, "no innerHTML for the notice");
  assert.equal(row.children[0].textContent, "You declined lead's request.");
  assert.equal(row.children[2].dataset.messageInfo, "");
  const plain = c.roomRow({ id: "message:2", message: { ...notice("approve"), emitter: "claudlobby.message.v1", sender_alias: "human:x" }, thread: {} }, null);
  assert.equal(plain.className, "msg room-message");
});
