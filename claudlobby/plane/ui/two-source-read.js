// Bounded trusted core-issued read handles. Carrier/session provisioning is external.
import { isOwnerReadHandle, MAX_SAVED_COMPUTERS, MAX_WORKSPACE_CONTEXT_BYTES } from "./owner-api-client.js";

const slug = /^[a-z][a-z0-9-]{0,31}$/;
const taskID = /^wi_[0-9a-f]{32}$/;
const failed = (state = 'unavailable', remediation = 'This read is unavailable in the workspace view.') =>
  ({ state: state === 'ok' ? 'unavailable' : state, provenance: null, remediation });
const sum = (rows, key) => rows.every(r => Number.isSafeInteger(r[key]) && r[key] >= 0)
  ? rows.reduce((n, r) => n + r[key], 0) : null;

// A response may contain private fields; project only the fixed timeout shape.
function overviewQueryDiagnostic(value) {
  const statements = {
    "query_start": null,
    "overview": null,
    "capture_config": null,
    "heartbeat": null,
    "bot_directories": null,
    "fleet_actors": null,
    "reader_module": null,
    "fleets": null,
    "presence": null,
    "open_assignments": "OPEN_ASSIGNMENTS_AT_SQL",
    "task_summary": null,
    "newest_report": "_NEWEST_REPORT_SQL",
    "reports_since": "_REPORTS_SINCE_SQL",
    "newest_ack": null,
    "post_ack_report_rows": null,
    "post_ack_reduce": null,
    "provenance": null,
    "host_samples": null,
    "recorder_state": null
  };
  if (!value || typeof value !== 'object' || Array.isArray(value) ||
      Object.keys(value).sort().join() !== 'elapsed_ms,phase,phase_elapsed_ms,progress_callbacks,statement,version' ||
      value.version !== 1 || typeof value.phase !== 'string' || !Object.hasOwn(statements,value.phase) ||
      value.statement !== statements[value.phase]) return null;
  for (const [key,max] of [['elapsed_ms',86400000],['phase_elapsed_ms',86400000],['progress_callbacks',1000000]]) {
    if (!Number.isSafeInteger(value[key]) || value[key] < 0 || value[key] > max) return null;
  }
  if (value.phase_elapsed_ms > value.elapsed_ms) return null;
  return {version:1,phase:value.phase,statement:value.statement,elapsed_ms:value.elapsed_ms,
    phase_elapsed_ms:value.phase_elapsed_ms,progress_callbacks:value.progress_callbacks};
}

export { MAX_SAVED_COMPUTERS, MAX_WORKSPACE_CONTEXT_BYTES };

export function createTwoSourceReadTransport({ sources }) {
  if (!Array.isArray(sources) || sources.length !== 2) throw new Error('Exactly two core read handles are required.');
  return createWorkspaceReadTransport({ sources });
}

export function createWorkspaceReadTransport({ sources }) {
  if (!Array.isArray(sources) || sources.length < 1 || sources.length > MAX_SAVED_COMPUTERS) throw new Error('One to eight core read handles are required.');
  const rooms = new Map(), streams = new Set();
  let disposed = false;
  const entries = sources.map(({ key, label, savedLabel, reader, connectionState, readFailure, shown, connectionRemediation }) => {
    if (typeof key !== 'string' || !slug.test(key) || key.trim() !== key || typeof label !== 'string' || !label || label.length > 80 ||
        savedLabel !== undefined && (typeof savedLabel !== 'string' || !savedLabel.trim() || savedLabel.length > 80
          || !savedLabel.isWellFormed() || savedLabel.includes('\0')) ||
        !isOwnerReadHandle(reader) || shown !== undefined && typeof shown !== 'function') throw new Error('A named core read handle is required.');
    return { key, label:savedLabel || label, savedLabel, reader, connectionState, readFailure, shown, connectionRemediation, epoch: 0, readerEpoch: null, host: null, state: 'checking', fleets: [], rosterRequest: 0, routingRevision: 0, overviewTimeout: null, overviewRevision: 0, overviewReadAt: null, overviewSnapshot: null, overviewPending: null, unsubscribe: null };
  });
  // Presentation only: aggregate reads, facts, coverage and blocker text cover the sources the entry
  // shows (a browser carrier serves one computer). Admission, routing and per-source reads are unchanged,
  // and with nothing shown every source is presented.
  function presented() {
    const shown = entries.filter(e => { try { return e.shown?.() !== false; } catch { return true; } });
    return shown.length ? shown : entries;
  }
  if (new Set(entries.map(e => e.key)).size !== entries.length || new Set(entries.map(e => e.reader)).size !== entries.length)
    throw new Error('Sources must be distinct.');
  const admittedHosts = entries.map(e => e.reader.snapshot().read_profile?.host_uid).filter(Boolean);
  if (new Set(admittedHosts).size !== admittedHosts.length)
    throw new Error('Distinct independently admitted hosts are required.');
  function sourceFailure(e) {
    const note = e.connectionRemediation?.() || e.reader.snapshot().remediation;
    return failed(e.state, note || (e.state === 'not_connected'
      ? 'Not connected. Rooms and Tasks need this computer’s connection. Open Computers & status and choose Connect; for first-time owner pairing, use Set up computer access. Teams have not been checked.'
      : 'Open Computers & status and check this computer’s connection.'));
  }
  const blockers = (sources, values) => sources.map((e,i) =>
    `${e.label}: ${values[i].remediation || sourceFailure(e).remediation}`).join(' ');
  function notify(change) { for (const stream of streams) stream.refresh(change); }
  function adopt(e, snapshot) {
    const host = snapshot.read_profile?.host_uid;
    let state = snapshot.state === 'ready' ? 'ok' :
      e.connectionState?.() === 'not_connected' ? 'not_connected' :
      e.connectionState?.() === 'denied' ? 'denied' :
      snapshot.state === 'signed_out' ? 'disconnected' : snapshot.state === 'denied' ? 'denied' : 'unavailable';
    if (state === 'ok' && (e.host && host !== e.host || entries.some(other => other !== e && other.host === host)))
      state = 'unavailable';
    if (state === 'ok') e.host = host; // Issued by the one authenticated owner admission routine.
    if (e.readerEpoch !== snapshot.epoch || e.state !== state) {
      e.epoch++; e.overviewSnapshot = null; e.readerEpoch = snapshot.epoch; e.state = state;
      if (streams.size) notify({coverage_changed:true, overview:overviewSnapshot()});
    }
  }
  for (const e of entries) { adopt(e, e.reader.snapshot()); e.unsubscribe = e.reader.subscribe(s => adopt(e, s)); }
  const qualified = (e, value) => value == null ? value : `${e.key}::${value}`;
  const room = (e, value) => value == null ? value : `${e.key} / ${value}`;
  function fields(e, value, ids = [], aliases = [], fleetFields = []) {
    if (!value) return value;
    const out = { ...value };
    for (const k of ids) if (Object.hasOwn(out, k)) out[k] = qualified(e, out[k]);
    for (const k of aliases) if (Object.hasOwn(out, k)) out[k] = qualified(e, out[k]);
    for (const k of fleetFields) if (Object.hasOwn(out, k)) out[k] = room(e, out[k]);
    for (const k of ['short', 'actor_short', 'assignee_short', 'assigned_by_short', 'sender_short', 'recipient_short']) {
      if (typeof out[k] === 'string') out[k] = /^(actor|fleet|host)_[0-9a-f]{32}$/.test(out[k])
        ? qualified(e, out[k]) : `${e.label} / ${out[k]}`;
    }
    return out;
  }
  function event(e, v) { return fields(e, v, ['event_id', 'task_id', 'work_item_id', 'assignment_id', 'actor_uid', 'successor_id'], ['actor_alias']); }
  function assignment(e, v) {
    if (!v) return v;
    return { ...fields(e, v, ['assignment_id', 'task_id', 'assignee_uid', 'assigned_by_uid', 'dispatch_message_id'], ['assignee_alias', 'assigned_by_alias']),
      ...(v.history ? { history: v.history.map(x => event(e, x)) } : {}), terminal_event: event(e, v.terminal_event) };
  }
  function task(e, v) {
    return { ...fields(e, v, ['task_id', 'fleet_uid', 'created_by_uid'], ['created_by_alias', 'attention_by', 'nudged_by'], ['fleet']),
      current_assignment: assignment(e, v.current_assignment),
      ...(v.assignment_history ? { assignment_history: v.assignment_history.map(x => assignment(e, x)) } : {}),
      ...(v.last_event ? { last_event: event(e, v.last_event) } : {}),
      ...(v.assignments ? { assignments: v.assignments.map(x => assignment(e, x)) } : {}),
      ...(v.history ? { history: v.history.map(x => event(e, x)) } : {}), terminal_event: event(e, v.terminal_event),
      ...(v.report_threads ? { report_threads: v.report_threads.map(t => thread(e, t)) } : {}),
      ...(v.issues ? { issues: v.issues.map(x => event(e, x)) } : {}),
      ...(v.display_ids ? { display_ids: v.display_ids.map(x => qualified(e, x)) } : {}),
      delivery: fields(e, v.delivery, ['message_id']) };
  }
  function link(e, t) {
    const v = t.task_link;
    const owning = v && e.fleets.find(f => f.alias === v.fleet && f.uid === v.fleet_uid);
    if (!owning || (typeof v.task_id !== 'string' || v.task_id.length !== 35 || !taskID.test(v.task_id)) || v.task_id !== t.work_item_id || v.host_uid !== e.host) return null;
    return { task_id: qualified(e, v.task_id), fleet: room(e, v.fleet), fleet_uid: qualified(e, v.fleet_uid), host_uid: qualified(e, v.host_uid) };
  }
  function thread(e, t) {
    return { ...fields(e, t, ['key', 'work_item_id']), task_link: link(e, t),
      task_events: (t.task_events || []).map(x => event(e, x)),
      messages: t.messages.map(m => ({ ...fields(e, m, ['msg_id', 'work_item_id', 'assignment_id', 'reply_to_msg_id'], ['sender_alias', 'recipient_alias'], ['sender_fleet', 'recipient_fleet']),
        tx: (m.tx || []).map(x => fields(e, x, ['msg_id'])) })) };
  }
  function admitted(e) {
    const snapshot = e.reader.snapshot();
    return !disposed && snapshot.state === 'ready' && e.host &&
      snapshot.read_profile.host_uid === e.host && !entries.some(other => other !== e && other.host === e.host);
  }
  async function read(e, url) {
    if (!admitted(e)) return sourceFailure(e);
    const overview = url === '/api/overview';
    if (overview && e.overviewTimeout) return e.overviewTimeout;
    const epoch = e.epoch, revision = e.overviewRevision;
    let value;
    try { value = await e.reader.jget(url); } catch { value = null; }
    if (epoch !== e.epoch || !admitted(e) || overview && revision !== e.overviewRevision) return sourceFailure(e);
    const carrierTimeout = e.readFailure?.(url) === 'timed_out';
    const serverTimeout = value?.state === 'unreadable' && value.reason === 'query_timeout';
    const timedOut = carrierTimeout || serverTimeout;
    if (!value || typeof value.state !== 'string' || value.state === 'ok' && (!value.data || typeof value.data !== 'object'))
      value = failed('unavailable', 'This panel could not be read. Other reads and the computer connection are independent.');
    if (value.state !== 'ok' && timedOut) value = {...value,
      remediation:`${overview ? 'Team summary' : 'This panel'} timed out. Other reads and the computer connection are independent.`};
    if (overview) {
      const checkedAt = new Date().toISOString();
      value = {...value, overview_checked_at:checkedAt, overview_read_at:e.overviewReadAt,
        overview_failure_boundary:value.state === 'ok' ? null : carrierTimeout === serverTimeout ? 'unknown'
          : serverTimeout ? 'server_query_budget' : 'carrier_deadline',
        overview_retry_paused:value.state !== 'ok' && timedOut};
      // Only this endpoint's deadline is latched. Stream activity, status checks
      // and automatic renewal cannot turn it into another aggregate request.
      if (value.overview_retry_paused) e.overviewTimeout = value;
    }
    return value;
  }
  function retryOverview(key) {
    const entry = entries.find(e => e.key === key);
    if (!entry || !admitted(entry)) return false;
    ++entry.overviewRevision; // A pre-retry timeout cannot relatch this source.
    entry.overviewTimeout = null;
    return true;
  }
  function publishFleets(e, data, path, ticket) {
    if (ticket !== e.rosterRequest) throw new Error('A newer roster read superseded this snapshot.');
    const rows = data.fleets;
    if (!Array.isArray(rows) || rows.some(f => !f || typeof f.alias !== 'string' || !f.alias || f.alias.length > 240 ||
        typeof f.uid !== 'string' || f.uid.length !== 38 || !/^fleet_[0-9a-f]{32}$/.test(f.uid)) ||
        new Set(rows.map(f => f.alias)).size !== rows.length || new Set(rows.map(f => f.uid)).size !== rows.length ||
        path === '/api/overview' && (!data.host || !data.totals)) throw new Error('Invalid source fleet projection.');
    const next = rows.map(({alias, uid, bots, provisional}) => ({alias, uid, bots, provisional}));
    const identity = rows => JSON.stringify(rows.map(f => [f.alias, f.uid]).sort((a,b) => a[0].localeCompare(b[0])));
    const changed = identity(next) !== identity(e.fleets);
    const retired = e.fleets.some(old => !next.some(f => f.alias === old.alias && f.uid === old.uid));
    const invalidatesOverview = changed && !!e.overviewSnapshot && path === '/api/fleets';
    if (changed) { ++e.routingRevision; e.overviewSnapshot = null; }
    e.fleets = next;
    rooms.clear();
    for (const entry of entries) for (const f of entry.fleets) rooms.set(room(entry, f.alias), { e: entry, raw: f });
    // A channel leg may have combined before this newly learned ownership.
    if (changed) notify({ routing_changed: true, routing_retired: retired,
      ...(invalidatesOverview ? {overview_invalidated:overviewSnapshot()} : {}) });
  }
  function fleetChoices(list, values) {
    return list.flatMap((e, i) => e.fleets.map(f => ({ ...f, alias: room(e, f.alias),
      uid: qualified(e, f.uid), display_label: `${e.label} / ${f.alias}`, source_state: values[i].state,
      overview_retained: values[i].state === 'checking' && values[i].overview_retained === true,
      connection_state: e.connectionState?.() || (admitted(e) ? 'ready' : e.state),
      read_state: values[i].state })));
  }
  function coverage(list, values) {
    const reachable = values.filter(v => v.state === 'ok').length;
    return { total: list.length, reachable, partial: reachable !== list.length };
  }
  function sourceFacts(list, values, path) {
    return list.map((e, i) => ({ key: e.key, label: e.label, host_uid: qualified(e, e.host), state: values[i].state,
      connection_state: e.connectionState?.() || (admitted(e) ? 'ready' : e.state),
      provenance: values[i].provenance, remediation: values[i].remediation,
      ...(path === '/api/overview' ? { host: values[i].state === 'ok' || values[i].overview_retained ? values[i].data.host : null,
        overview_retained:values[i].overview_retained === true,
        overview_failure_boundary:values[i].overview_failure_boundary ?? null,
        overview_query_diagnostic:values[i].overview_failure_boundary === 'server_query_budget'
          ? overviewQueryDiagnostic(values[i].query_diagnostic) : null,
        overview_retry_paused:values[i].overview_retry_paused === true, overview_checked_at:values[i].overview_checked_at, overview_read_at:values[i].overview_read_at } : {}),
      ...(path === '/api/summary' ? { summary: values[i].state === 'ok' ? { daemon_serving: values[i].data.daemon_serving ?? null } : null } : {}),
      ...(path === '/api/presence' ? { sampler_available: values[i].state === 'ok' && values[i].data.sampler_available === true,
        recorded_unavailable: values[i].data?.recorded_unavailable === true } : {}) }));
  }
  // Only the last accepted summary of this admission may bridge a pending read.
  // This is presentation data; it never admits routing or action authority.
  function pendingOverview(e) {
    const saved = e.overviewSnapshot;
    return saved && saved.epoch === e.epoch && admitted(e)
      ? {...saved.value, state:'checking', overview_retained:true}
      : failed('checking', 'This source read is still in progress.');
  }
  function combineOverview(list, values) {
    const good = list.flatMap((e, i) => values[i].state === 'ok' || values[i].overview_retained
      ? [{e, v:project(e, '/api/overview', values[i])}] : []);
    const totals = good.map(x => x.v.data.totals);
    const data = {sources:sourceFacts(list, values, '/api/overview'), coverage:coverage(list, values),
      windows:list.map((e,i) => ({source:e.key,state:values[i].state,
        limit:values[i].data?.limit,truncated:values[i].data?.truncated,lineage:values[i].data?.lineage})),
      fleet_choices:fleetChoices(list, values), default:null,
      fleets:good.flatMap(x => x.v.data.fleets.map(f => ({...f,
        overview_retained:x.v.overview_retained === true, overview_read_at:x.v.overview_read_at}))),
      totals:Object.fromEntries(['fleets','bots','provisional','working','attention','overdue'].map(k => [k,sum(totals,k)]))};
    data.totals.live_poll = totals.some(t => t.live_poll !== 'ok') ? 'unavailable' : 'ok';
    data.totals.recorder_gaps = totals.flatMap(t => t.recorder_gaps || []);
    data.totals.overview_retained = values.some(v => v.overview_retained);
    return {state:good.length ? 'ok' : 'unavailable', provenance:null, data,
      ...(!good.length ? {remediation:blockers(list, values)} : {})};
  }
  function overviewSnapshot() {
    const list = presented();
    return combineOverview(list, list.map(e => e.overviewSnapshot?.epoch === e.epoch && admitted(e)
      ? e.overviewPending === null ? e.overviewSnapshot.value : pendingOverview(e) : sourceFailure(e)));
  }
  // Optional accepted partial snapshots; the Promise still settles with the full read.
  async function jget(input, onUpdate) {
    try {
    if (disposed || typeof input !== 'string' || !input.startsWith('/api/') || input.includes('#')) return failed('invalid');
    const url = new URL(input, 'https://plane.invalid');
    if (url.origin !== 'https://plane.invalid') return failed('invalid');
    const path = url.pathname, detail = /^\/api\/tasks\/([^/]+)$/.exec(path);
    const roster = ['/api/fleets', '/api/channel', '/api/tasks', '/api/identities', '/api/overview', '/api/summary', '/api/presence'];
    if (!detail && !roster.includes(path)) return failed();
    const allowed = path === '/api/channel' ? ['fleet', 'limit'] : path === '/api/tasks' ? ['fleet', 'cursor'] : detail || ['/api/identities', '/api/presence'].includes(path) ? ['fleet'] : [];
    if ([...url.searchParams.keys()].some(k => !allowed.includes(k) || url.searchParams.getAll(k).length !== 1)) return failed('invalid');
    if (path === '/api/channel' && url.searchParams.has('limit') && url.searchParams.get('limit') !== '120') return failed('invalid');
    const selected = url.searchParams.get('fleet');
    const owning = selected && rooms.get(selected);
    if (selected && !owning) return failed('unknown', 'Select an admitted source team.');
    if (detail) {
      let id;
      try { id = decodeURIComponent(detail[1]); } catch { return failed('invalid'); }
      if (!owning || id !== `${owning.e.key}::${id.split('::')[1]}` || (id.split('::')[1]?.length !== 35 || !taskID.test(id.split('::')[1]))) return failed('invalid');
      const raw = id.split('::')[1], revision = owning.e.routingRevision, result = await read(owning.e, `/api/tasks/${raw}?fleet=${encodeURIComponent(owning.raw.alias)}`);
      if (result.state !== 'ok') return result;
      if (revision !== owning.e.routingRevision) return failed('unavailable', 'The source team mapping changed; refresh this task.');
      const t = result.data.task;
      if (!t || t.task_id !== raw || t.fleet !== owning.raw.alias || t.fleet_uid !== owning.raw.uid) return failed('denied', 'Task ownership did not match the selected source team.');
      return { ...result, data: { ...result.data, task: task(owning.e, t) } };
    }
    const chosen = owning ? [owning.e] : presented();
    const taskCursor = path === '/api/tasks' ? url.searchParams.get('cursor') : null;
    const taskWindow = () => JSON.stringify([selected, chosen.map(e => [e.key, e.host, e.epoch, e.routingRevision, e.state])]);
    let continuation = null;
    if (taskCursor !== null) {
      try {
        if (taskCursor.length > 65536 || !/^tasks1\.[A-Za-z0-9_-]+$/.test(taskCursor)) throw new Error();
        const raw = taskCursor.slice(7).replace(/-/g, '+').replace(/_/g, '/');
        continuation = JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(raw), c => c.charCodeAt(0))));
        if (continuation.window !== taskWindow() || !Array.isArray(continuation.cursors)
            || continuation.cursors.length !== chosen.length || !continuation.cursors.some(c => c !== null)
            || continuation.cursors.some(c => c !== null && (typeof c !== 'string' || !c || c.length > 4096))
            || !Array.isArray(continuation.states) || continuation.states.length !== chosen.length
            || continuation.states.some(s => typeof s !== 'string' || s.length > 40)
            || !Array.isArray(continuation.limited) || continuation.limited.length !== chosen.length
            || continuation.limited.some(v => typeof v !== 'boolean')) throw new Error();
      } catch { return failed('invalid', 'This task history window changed; refresh tasks.'); }
    }
    const requestedTaskWindow = taskWindow();
    const epochs = chosen.map(e => e.epoch), revisions = chosen.map(e => e.routingRevision);
    const rosterRead = path === '/api/fleets' || path === '/api/overview';
    const tickets = chosen.map(e => rosterRead ? ++e.rosterRequest : null);
    if (path === '/api/overview') chosen.forEach((e,i) => {e.overviewPending = tickets[i];});
    const values = chosen.map(e => path === '/api/overview' ? pendingOverview(e)
      : failed('checking', 'This source read is still in progress.'));
    const projected = new Map();
    function combine() {
      // A settled source can lose admission while a peer is still pending.
      chosen.forEach((e, i) => {
        if (epochs[i] !== e.epoch || !admitted(e) || (owning || continuation) && revisions[i] !== e.routingRevision
            || rosterRead && tickets[i] !== e.rosterRequest) {
          values[i] = sourceFailure(e); projected.delete(e);
        }
      });
      if (owning && path !== '/api/tasks') return values[0].state === 'ok' ? projected.get(owning.e) : values[0];
      if (path === '/api/overview') return combineOverview(chosen, values);
      const good = chosen.flatMap((e, i) => {
        if (!projected.has(e)) return [];
        try { return [{e, v:project(e, path, values[i])}]; }
        catch { values[i] = failed('unavailable'); return []; }
      });
      const data = { sources: owning ? [{key:owning.e.key,state:values[0].state}] : sourceFacts(chosen, values, path),
        coverage: owning ? {total:1,reachable:values[0].state === 'ok' ? 1 : 0,partial:values[0].state !== 'ok'} : coverage(chosen, values),
        windows: chosen.map((e, i) => ({ source: e.key, state: values[i].state, limit: values[i].data?.limit, truncated: values[i].data?.truncated, lineage: values[i].data?.lineage })) };
      if (rosterRead) Object.assign(data, { fleet_choices: fleetChoices(chosen, values), default: null });
      if (path === '/api/fleets') data.fleets = data.fleet_choices;
      if (path === '/api/channel') Object.assign(data, { threads: good.flatMap(x => x.v.data.threads),
        checkins: good.flatMap(x => x.v.data.checkins || []).sort((a,b) =>
          (Date.parse(b.occurred_at) || 0) - (Date.parse(a.occurred_at) || 0)),
        checkins_state: good.length && good.every(x => x.v.data.checkins_state === 'ok') ? 'ok' : 'unavailable',
        checkins_truncated: good.some(x => x.v.data.checkins_truncated),
        lineage: { unresolved_threads: sum(good.map(x => ({ unresolved_threads: x.v.data.lineage?.unresolved_threads || 0 })), 'unresolved_threads') } });
      if (path === '/api/identities') data.identities = good.flatMap(x => x.v.data.identities);
      if (path === '/api/presence') data.bots = good.flatMap(x => x.v.data.bots);
      if (path === '/api/tasks') {
        const cursors = chosen.map((e,i) => values[i].state === 'ok' ? values[i].data.task_page?.next_cursor || null : null);
        const limited = values.map(v => v.state === 'ok' && !!v.data.truncated
          && (v.data.task_page?.version !== 1 || v.data.task_page?.unavailable === true));
        const token = cursors.some(c => c !== null) && requestedTaskWindow === taskWindow()
          ? 'tasks1.' + btoa(String.fromCharCode(...new TextEncoder().encode(JSON.stringify({window:requestedTaskWindow,cursors,
            states:values.map(v => v.state),limited}))))
            .replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'') : null;
        Object.assign(data, { tasks: good.flatMap(x => x.v.data.tasks), issues: good.flatMap(x => x.v.data.issues || []), issue_count: sum(good.map(x => x.v.data), 'issue_count'), truncated: good.some(x => x.v.data.truncated), issues_truncated: good.some(x => x.v.data.issues_truncated), limit: 200, attention_count: sum(good.map(x => x.v.data), 'attention_count'),
          task_page: {version:1,cursor:taskCursor,next_cursor:token,
            window:taskWindow() + JSON.stringify(values.map(v => v.state)),
            unavailable:limited.some(Boolean)} });
      }
      // Partial ok is deliberate and disclosed. With no readable source, do not show an empty board.
      return { state: good.length || path === '/api/fleets' ? 'ok' : 'unavailable', provenance: null, data,
        ...(!good.length ? { remediation: blockers(chosen, values) } : {}) };
    }
    let progressTimer = null, complete = false;
    function progress() {
      if (typeof onUpdate !== 'function' || progressTimer !== null || complete) return;
      // Coalesce peers settling in the same turn; this schedules paints, never reads.
      progressTimer = setTimeout(() => {
        progressTimer = null;
        if (!complete && !disposed) { try { onUpdate(combine()); } catch { /* presentation cannot fail a read */ } }
      }, 0);
    }
    if (path === '/api/overview' && values.some(v => v.overview_retained)) progress();
    try {
      await Promise.all(chosen.map(async (e, i) => {
        if (continuation && continuation.cursors[i] === null) {
          values[i] = continuation.states[i] !== 'ok' ? failed(continuation.states[i])
            : {state:'ok',data:{tasks:[],issues:[],issue_count:0,attention_count:0,truncated:continuation.limited[i],
              task_page:{version:1,cursor:null,next_cursor:null,unavailable:continuation.limited[i]}}};
        } else {
          const query = new URLSearchParams();
          if (path === '/api/channel') query.set('limit','120');
          if (owning) query.set('fleet',owning.raw.alias);
          if (continuation) query.set('cursor',continuation.cursors[i]);
          values[i] = await read(e, path + (query.size ? '?' + query : ''));
          if (path === '/api/tasks' && values[i].state === 'ok') {
            const page = values[i].data?.task_page, expected = continuation?.cursors[i] || null;
            if (expected !== null && (!page || page.version !== 1 || page.cursor !== expected)
                || page && (page.version !== 1 || page.cursor !== expected || page.next_cursor !== null
                  && (typeof page.next_cursor !== 'string' || !page.next_cursor || page.next_cursor.length > 4096)))
              values[i] = failed('unavailable', 'Task history continuation is unsupported; refresh tasks.');
          }
        }
        if (epochs[i] !== e.epoch || !admitted(e) || (owning || continuation) && revisions[i] !== e.routingRevision) values[i] = sourceFailure(e);
        if (values[i].state === 'ok') {
          try {
            const label = values[i].data.host?.display_name;
            if (!e.savedLabel && typeof label === 'string' && label.trim() && label.length <= 80) e.label = label;
            const value = project(e, path, values[i]);
            if (rosterRead) publishFleets(e, values[i].data, path, tickets[i]);
            if (path === '/api/overview') {
              // Retain only a projection whose roster publication was accepted.
              e.overviewReadAt = values[i].overview_checked_at;
              values[i] = {...values[i], overview_read_at:e.overviewReadAt};
              e.overviewSnapshot = {epoch:e.epoch, value:values[i]};
            }
            projected.set(e, value);
          } catch {
            values[i] = failed('unavailable', 'This source returned an unsupported or superseded read projection.');
          }
        }
        if (path === '/api/overview' && values[i].state !== 'ok' && epochs[i] === e.epoch && tickets[i] === e.rosterRequest)
          e.overviewSnapshot = null;
        if (path === '/api/overview' && e.overviewPending === tickets[i]) e.overviewPending = null;
        progress();
        // Discover routing independently of an unavailable summary. A slow
        // fallback must not hold an already accepted peer's display.
        if (path === '/api/overview' && values[i].state !== 'ok' && epochs[i] === e.epoch && admitted(e)) {
          const fallback = await read(e, '/api/fleets');
          if (fallback.state === 'ok' && epochs[i] === e.epoch && admitted(e)) {
            try { publishFleets(e, fallback.data, '/api/fleets', tickets[i]); }
            catch { /* malformed or superseded registry cannot grant a room */ }
          }
          progress();
        }
      }));
      return combine();
    } finally {
      complete = true;
      clearTimeout(progressTimer);
      if (path === '/api/overview') chosen.forEach((e,i) => {
        if (e.overviewPending === tickets[i]) e.overviewPending = null;
      });
    }
  }
    catch { return failed('unavailable', 'This source returned an unsupported read projection.'); }
  }
  function project(e, path, v) {
    const d = v.data;
    if (path === '/api/channel') return { ...v, data: { ...d, threads: d.threads.map(t => thread(e, t)),
      ...(d.checkins === undefined ? {} : {checkins: d.checkins.map(x => fields(e, x,
        ['checkin_id', 'actor_uid'], ['actor_alias'], ['fleet']))}) } };
    if (path === '/api/tasks') return { ...v, data: { ...d, tasks: d.tasks.map(t => task(e, t)), issues: (d.issues || []).map(x => event(e, x)) } };
    if (path === '/api/identities') return { ...v, data: { ...d, identities: d.identities.map(x => fields(e, x, ['uid', 'fleet_uid'], ['alias'], ['fleet'])) } };
    if (path === '/api/presence') return { ...v, data: { ...d, bots: d.bots.map(x => fields(e, x, [], ['alias'])) } };
    if (path === '/api/overview' && (!d.totals || !d.host)) throw new Error('Missing source facts.');
    if (path === '/api/overview') return { ...v, data: { ...d, fleets: d.fleets.map(x => ({...fields(e, x, ['uid'], ['acked_by'], ['alias']),display_label:`${e.label} / ${x.alias}`})) } };
    return v;
  }
  function createEventSource(url) {
    if (url !== '/api/stream') throw new Error('Only the canonical read stream is supported.');
    const listeners = new Map(), children = [];
    const facade = { onmessage: null, onopen: null, onerror: null,
      addEventListener(name, cb) { if (!listeners.has(name)) listeners.set(name, new Set()); listeners.get(name).add(cb); },
      removeEventListener(name, cb) { listeners.get(name)?.delete(cb); },
      refresh(change = { coverage_changed: true }) {
        facade.onmessage?.({ data: JSON.stringify({ rows: [], ...change }) }); },
      close() { children.forEach(s => s.close()); streams.delete(facade); } };
    for (const e of entries) {
      const child = e.reader.createEventSource(url); children.push(child);
      child.onmessage = ev => {
        if (!admitted(e)) return;
        try { const payload = JSON.parse(ev.data); facade.onmessage?.({ data: JSON.stringify({ ...payload, source: e.key, rows: payload.rows.map(r => ({ ...r, source: e.key })) }) }); } catch { /* next read refresh corrects malformed push */ }
      };
      child.onopen = ev => { facade.onopen?.(ev); facade.refresh({stream_changed:true}); };
      child.onerror = () => {
        // A stream interruption is scoped; canonical reads decide coverage.
        facade.onerror?.({type:'error', source:e.key});
        facade.refresh({stream_changed:true});
      };
      child.addEventListener('source', ev => { try { const state = JSON.parse(ev.data).state; if (['absent', 'unreadable'].includes(state)) { e.state = state; e.epoch++; e.overviewSnapshot = null; notify({coverage_changed:true, overview:overviewSnapshot()}); } } catch { /* do not infer recovery */ } });
    }
    streams.add(facade); return facade;
  }
  function dispose() { disposed = true; for (const s of [...streams]) s.close(); for (const e of entries) e.unsubscribe(); }
  // The entry changed which sources it shows: boards read again through the existing refresh door.
  function presentationChanged() { if (!disposed && streams.size) notify({coverage_changed:true, overview:overviewSnapshot()}); }
  return Object.freeze({ jget, createEventSource, dispose, retryOverview, presentationChanged,
    roomLabel(value) { const found = rooms.get(value); return found ? `${found.e.label} / ${found.raw.alias}` : value; },
    routeRoom(selected, includeIdentity = false) {
      const value = !disposed && rooms.get(selected);
      if (!value || !admitted(value.e)) return null;
      const {e, raw} = value;
      return Object.freeze({key:e.key, fleet:raw.alias, ...(includeIdentity ? {
        hostUid:qualified(e, e.host), fleetUid:qualified(e, raw.uid), epoch:e.epoch, routingRevision:e.routingRevision,
      } : {})});
    } });
}
