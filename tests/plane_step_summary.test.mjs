// Team chat shows bot-to-bot traffic as one plain line per step, with the message itself one press away
// (plane/ui/workspace-display.js stepSummary, recheckLine, taskEventLine; app.js roomRow). People's own messages and
// a bot's replies to a person stay as written. No line carries a task id, a commit hash, a branch or a git command.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { runInNewContext } from 'node:vm';
import { plainSentence, stepSummary, recheckLine, keyNoticeLine, taskEventLine, permissionDecisionLine }
  from '../claudlobby/plane/ui/workspace-display.js';

const WI = 'wi_' + '7c49237648024792b1601909d10f6d6a', ASG = 'asg_' + 'fb9c2a0d49d34e6294fc8c570bd36f4b';
const HASH = 'ffb46d3a9e1b2c3d4e5f60718293a4b5c6d7e8f9';
const PLUMBING = /wi_|asg_|msg_|actor_|[0-9a-f]{7,40}|claude\/checklist|git |\{"format"/;
const message = (extra = {}) => ({
  msg_id: 'msg_' + '1'.repeat(32), emitter: 'claudlobby.message.v1', message_class: 'chat', command_type: null,
  sender_alias: 'bot:team/engineer', sender_short: 'engineer', recipient_alias: 'bot:team/lead', recipient_short: 'lead',
  body: 'Hello.', body_words: 'Hello.', occurred_at: '2026-12-15T12:00:00Z', ingest_seq: 5, tx: [], delivery: null, ...extra });

test('the first sentence keeps the words and hides ids, hashes, branches and git commands', () => {
  assert.equal(plainSentence(`Fixed all 5 in commit ${HASH}; pushed to claude/checklist.`), 'Fixed all 5 in a new version; pushed.');
  assert.equal(plainSentence('Approved ffb46d3. No further findings.'), 'Approved a new version.');
  assert.equal(plainSentence(`Task ${WI}: write CHECKLIST.md at the repo root on branch claude/checklist. Run it.`),
    'The task: write CHECKLIST.md at the repo root.');
  assert.equal(plainSentence('Merged the branch feature-x after review.'), 'Merged a branch after review.');
  assert.equal(plainSentence('Pushed fix/1234-short-name and release/2.1.'), 'Pushed a branch and a branch.');
  // Words that only look like a branch, and paths, stay.
  for (const words of ['Update the prefix/suffix handling.', 'Added a bug fix/feature toggle.', 'Read /dev/null safely.'])
    assert.equal(plainSentence(words), words);
  assert.equal(plainSentence('Ran git push origin main and tests passed.'), 'Ran and tests passed.');
  assert.equal(plainSentence('Test e.g. the login works. Then more.'), 'Test e.g. the login works.');
  assert.equal(plainSentence('Run `git fetch origin && git switch -c claude/x origin/main`, then report.'), 'Run, then report.');
  assert.equal(plainSentence(`Review commit ${HASH} on claude/checklist for ${WI}. Diff: git diff origin/main...x`),
    'Review a new version.');
  assert.equal(plainSentence('## Findings\n- **Two** missing steps'), 'Findings');
  assert.equal(plainSentence('Opened https://github.com/example/project/pull/12 for review.'), 'Opened a pull request for review.');
  assert.equal(plainSentence(`(${ASG}) ${WI}`), '');
  assert.equal(plainSentence('{"a":1}'), '', 'structured text is not a sentence');
  assert.equal(plainSentence(null), '');
  const long = plainSentence('word '.repeat(80));
  assert.ok(long.length <= 161 && long.endsWith('…'));
  // Ordinary words and numbers that only look like hex stay.
  assert.equal(plainSentence('Added 1234567 rows and a decade of facade notes.'), 'Added 1234567 rows and a decade of facade notes.');
});

test('a bot-to-bot report reads as role, status and its summary', () => {
  const report = status => ({ state: 'captured', status, percent: null, pr_url: null, artifacts: [], issues: [] });
  const done = stepSummary(message({ message_class: 'report', emitter: 'claudlobby.tasks.v1', report: report('completed'),
    sender_alias: 'bot:team/reviewer', sender_short: 'reviewer',
    body: '{"format":"claudlobby.report"}', body_words: 'Approved 257453e with 5 findings: two missing steps.' }));
  assert.deepEqual({ route: done.route, kind: done.kind, text: done.text },
    { route: 'Reviewer → Lead', kind: 'Done', text: 'Approved a new version with 5 findings: two missing steps.' });
  assert.equal(done.line, 'Reviewer → Lead · Done: Approved a new version with 5 findings: two missing steps.');
  assert.equal(stepSummary(message({ report: report('progress'), body_words: `Wrote CHECKLIST.md on claude/checklist (commit ${HASH}). Ready.` })).line,
    'Engineer → Lead · Update: Wrote CHECKLIST.md.');
  assert.equal(stepSummary(message({ report: report('blocked') })).kind, 'Blocked');
  assert.equal(stepSummary(message({ report: report('failed') })).kind, 'Could not finish');
  assert.equal(stepSummary(message({ report: { state: 'withheld' }, body: null, body_words: null })).line,
    'Engineer → Lead · Report: the report\'s content is not shown here.');
});

test('a dispatch names the task by its title; free text is its first plain sentence', () => {
  const dispatch = stepSummary(message({ emitter: 'claudlobby.tasks.v1', message_class: 'task_request', command_type: 'task',
    sender_alias: 'bot:team/lead', sender_short: 'lead', recipient_alias: 'bot:team/engineer', recipient_short: 'engineer',
    body: `Task ${WI}: write it on branch claude/checklist.`, body_words: `Task ${WI}: write it.` }),
    { title: 'Write CHECKLIST.md for release checks' });
  assert.equal(dispatch.line, 'Lead → Engineer · New task: Write CHECKLIST.md for release checks');
  const fix = stepSummary(message({ sender_alias: 'bot:team/lead', sender_short: 'lead', recipient_alias: 'bot:team/engineer',
    recipient_short: 'engineer', body_words: `Please fix the 5 findings on claude/checklist, then push.\n1) Add the rollback step\nTask: ${WI}` }));
  assert.equal(fix.line, 'Lead → Engineer: Please fix the 5 findings, then push.');
  assert.equal(stepSummary(message({ message_class: 'question', body_words: 'Which file? Asking.' })).line, 'Engineer → Lead · Question: Which file?');
  assert.equal(stepSummary(message({ body: null, body_words: null })).line, 'Engineer → Lead: Content not recorded.');
  assert.equal(stepSummary(message({ body_words: WI })).line, 'Engineer → Lead: Sent a message.');
  // A fleet-qualified or source-labelled name keeps only the role.
  assert.equal(stepSummary(message({ sender_short: 'Example team / engineer', recipient_short: 'eng/lead' })).route, 'Engineer → Lead');
  for (const line of [dispatch.line, fix.line]) assert.doesNotMatch(line, PLUMBING);
});

test('a step that did not arrive says so in words', () => {
  assert.equal(stepSummary(message({ tx: [{ event: 'failed' }] })).line, 'Engineer → Lead: Hello. (Not delivered)');
  assert.equal(stepSummary(message({ tx: [{ event: 'failed' }], delivery: 'delivered' })).trouble, null);
  assert.equal(stepSummary(message({ delivery: 'altered' })).trouble, 'Arrived incomplete');
});

test('people\'s messages and replies to people stay as written', () => {
  assert.equal(stepSummary(message({ sender_alias: 'human:owner' })), null);
  assert.equal(stepSummary(message({ recipient_alias: 'human:owner' })), null);
  assert.equal(stepSummary(message({ sender_alias: 'north::human:owner' })), null);
  assert.equal(stepSummary(message({ recipient_alias: null, recipient_short: 'Telegram' })), null);
  assert.equal(stepSummary(null), null);
  assert.ok(stepSummary(message({ sender_alias: 'north::bot:team/engineer', recipient_alias: 'north::bot:team/lead' })));
});

test('a recheck is an event line about the task, never a message from a person', () => {
  const recheck = message({ emitter: 'claudlobby.tasks.v1', message_class: 'task_request', command_type: 'query',
    sender_alias: 'human:owner', sender_short: 'owner',
    body: `[Claudlobby task recheck] team: 1 open task(s) past deadline; task ${WI} (Review; assignment ${ASG}).` });
  assert.equal(recheckLine(recheck, { title: 'Review CHECKLIST.md' }), 'Lead was asked for an update on “Review CHECKLIST.md”.');
  assert.equal(recheckLine({ ...recheck, body: `Bookkeeping ask in digest msg_${'2'.repeat(32)}: ${WI}` }, {}),
    'Lead was asked for an update on an open task.');
  assert.equal(recheckLine({ ...recheck, emitter: 'claudlobby.message.v1' }, {}), null, 'only the task door records a recheck');
  assert.equal(recheckLine({ ...recheck, body: '{"kind":"task_nudge"}' }, {}), null);
  assert.equal(recheckLine({ ...recheck, command_type: 'task' }, {}), null);
});

test('a recheck that could not be sent says so on the line of every task in its digest', () => {
  const thread = { title: 'Review CHECKLIST.md' };
  const digest = message({ emitter: 'claudlobby.tasks.v1', message_class: 'task_request', command_type: 'query',
    body: '[Claudlobby task recheck] team: 2 open task(s) past deadline.' });
  const other = { ...digest, body: `Bookkeeping ask in digest msg_${'2'.repeat(32)}: ${WI}` };
  for (const m of [digest, other]) {
    assert.equal(recheckLine({ ...m, recheck: { state: 'not_sent' } }, thread), 'Lead could not be asked for an update on “Review CHECKLIST.md”.');
    // Not sure is never failed.
    for (const state of ['sent', 'unknown'])
      assert.equal(recheckLine({ ...m, recheck: { state } }, thread), 'Lead was asked for an update on “Review CHECKLIST.md”.');
  }
  // An older computer's answer has no `recheck`; the digest's own sending row still says it failed.
  assert.equal(recheckLine({ ...digest, tx: [{ event: 'failed' }] }, {}), 'Lead could not be asked for an update on an open task.');
});

test('task events read as plain lines: an escalation names who asks and the question', () => {
  const escalated = { event: 'escalated', detail: JSON.stringify({ by: 'bot:team/lead',
    question: `OK to merge ${HASH} into main? Reply here.` }) };
  assert.deepEqual(taskEventLine(escalated, 'Write CHECKLIST.md'), { label: 'Lead is asking you', text: 'OK to merge a new version into main?' });
  assert.deepEqual(taskEventLine({ ...escalated, detail: 'not json' }, 'Write CHECKLIST.md'),
    { label: 'The team is asking you', text: 'Write CHECKLIST.md' });
  assert.equal(taskEventLine({ ...escalated, detail: JSON.stringify({ by: 'human:owner', question: 'Q?' }) }, 'T').label,
    'The team is asking you');
  assert.deepEqual(taskEventLine({ event: 'accepted' }, `Write it (${WI})`), { label: 'Task accepted', text: 'Write it' });
  assert.deepEqual(taskEventLine({ event: 'reassigned' }, 'Write it'), { label: 'Task handed to another bot', text: 'Write it' });
  assert.deepEqual(taskEventLine({ event: 'completed' }, 'Write it'), { label: 'Task completed', text: 'Write it' });
});

// The room's own renderer, run on a small DOM.
const source = await readFile(new URL('../claudlobby/plane/ui/app.js', import.meta.url), 'utf8');
const esc = v => String(v ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
function room() {
  const make = () => ({ children: [], dataset: {}, attrs: {}, set innerHTML(v) { this.html = v; }, get innerHTML() { return this.html; },
    append(...n) { this.children.push(...n); }, setAttribute(k, v) { this.attrs[k] = v; } });
  const c = { document: { createElement: make }, permissionDecisionLine, stepSummary, recheckLine, keyNoticeLine, taskEventLine, ago: () => 'now',
    nudgeReason: () => null, humanSender: m => /^(?:[a-z][a-z0-9-]{0,31}::)?human:/.test(m.sender_alias), roomParticipant: (m, side, proof, label) => esc(label),
    roomAddress: (m, side) => m[side + '_short'], viewerSide: () => false, bodyBlock: m => `<div class="body">${esc(m.body_words)}</div>`, deliveryLine: () => '',
    esc, threadTitle: t => t.title || '', renderSafeMarkdownIn: () => {}, openSteps: new Set() };
  const start = source.indexOf('function roomRow(entry, proof)'), end = source.indexOf('let roomInfo = null');
  runInNewContext(source.slice(start, end) + '\nthis.roomRow = roomRow;', c);
  return c;
}
const visibleLine = html => html.replace(/<div class="room-step-full"[\s\S]*$/, '');

test('the room draws a bot-to-bot step as one line with the full message hidden in place', () => {
  const c = room();
  const m = message({ body_words: `Fixed all 5 in commit ${HASH}; pushed to claude/checklist.` });
  const row = c.roomRow({ id: 'message:x', message: m, thread: {} }, null);
  assert.match(row.className, /\broom-step\b/);
  assert.match(row.className, /\broom-message\b/, 'message info still opens from the row');
  assert.equal(row.dataset.humanSender, undefined);
  assert.match(row.html, /<b class="room-step-route">Engineer → Lead<\/b>: Fixed all 5/);
  const done = c.roomRow({ id: 'message:d', thread: {}, message: message({ report: { state: 'captured', status: 'completed' },
    body_words: 'Approved.', tx: [{ event: 'failed' }] }) }, null);
  assert.match(done.html, /Lead<\/b> · <span class="room-step-kind">Done<\/span>: Approved\. <span class="room-step-trouble">Not delivered<\/span>/);
  assert.match(row.html, /Fixed all 5 in a new version; pushed\./);
  assert.match(row.html, /<button class="room-step-toggle" type="button" aria-expanded="false" aria-label="Full message: Engineer → Lead: Fixed all 5 in a new version; pushed\.">Show message<\/button>/);
  assert.match(row.html, /<div class="room-step-full" hidden><\/div>/, 'a closed step draws no message until it opens');
  assert.match(row.html, /data-message-info/);
  assert.doesNotMatch(visibleLine(row.html), PLUMBING);
  c.openSteps.add(m.msg_id);
  const open = c.roomRow({ id: 'message:x', message: m, thread: {} }, null);
  assert.match(open.html, /aria-expanded="true"[^>]*>Hide message<\/button>/);
  assert.match(open.html, /<div class="room-step-full"><div class="body">Fixed all 5 in commit ffb46d3a9e/);
});

test('the room keeps people\'s messages as bubbles and draws a recheck as an event', () => {
  const c = room();
  const owner = c.roomRow({ id: 'message:o', message: message({ sender_alias: 'human:owner', sender_short: 'owner' }), thread: {} }, null);
  assert.equal(owner.className, 'msg room-message');
  assert.equal(owner.dataset.humanSender, 'true');
  const reply = c.roomRow({ id: 'message:r', message: message({ sender_alias: 'bot:team/lead', recipient_alias: 'human:owner' }), thread: {} }, null);
  assert.equal(reply.className, 'msg room-message');
  const recheck = c.roomRow({ id: 'message:k', thread: { title: 'Review CHECKLIST.md' }, message: message({
    emitter: 'claudlobby.tasks.v1', message_class: 'task_request', command_type: 'query', sender_alias: 'human:owner',
    body: `[Claudlobby task recheck] team: task ${WI}` }) }, null);
  assert.match(recheck.className, /room-decision-event/);
  assert.equal(recheck.dataset.humanSender, undefined, 'a machine notice is never a person');
  assert.equal(recheck.children[0].textContent, 'Lead was asked for an update on “Review CHECKLIST.md”.');
});

test('the room draws an escalation as an event line with the question', () => {
  const c = room();
  const row = c.roomRow({ id: 'task::9', thread: { title: 'Write CHECKLIST.md' }, event: { event: 'escalated', occurred_at: '',
    detail: JSON.stringify({ actor: 'bot:team/lead', question: 'OK to merge into main?' }) } }, null);
  assert.equal(row.className, 'room-task-event');
  assert.match(row.html, /<span class="tag">Lead is asking you<\/span>\s*<span>OK to merge into main\?<\/span>/);
});

test('Rooms admits escalations and handovers once each, and completions only on a completed task', () => {
  const c = { conversationFocus: { bot: '' }, conversationTaskLink: () => ({}), Date };
  runInNewContext(source.slice(source.indexOf('const ROOM_TASK_EVENTS'), source.indexOf('function roomParticipant(')) + '\nthis.roomEntries = roomEntries;', c);
  const ev = (event, seq, extra = {}) => ({ event, work_item_id: WI, assignment_id: ASG, ingest_seq: seq, occurred_at: '', ...extra });
  const thread = terminal => ({ key: WI, work_item_id: WI, terminal, messages: [],
    task_events: [ev('accepted', 1), ev('escalated', 2), ev('escalated', 3), ev('reassigned', 4), ev('progress', 5), ev('completed', 6), ev('nudged', 7)] });
  assert.deepEqual(Array.from(c.roomEntries([thread(null)]), e => e.event.event), ['accepted', 'escalated', 'escalated', 'reassigned']);
  assert.deepEqual(Array.from(c.roomEntries([thread('completed')]), e => e.event.event), ['accepted', 'escalated', 'escalated', 'reassigned', 'completed']);
});
