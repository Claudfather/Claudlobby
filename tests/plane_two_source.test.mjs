import assert from 'node:assert/strict';
import test from 'node:test';
import { readFile } from 'node:fs/promises';
import { hiddenTeams, setTeamHidden, fleetStatusCopy, fleetStatusCounts, aggregateFleetStatusCopy, aggregateFleetStatusCounts, connectionLabel } from '../claudlobby/plane/ui/workspace-display.js';
const load = text => import(`data:text/javascript;base64,${Buffer.from(text).toString('base64')}`);
const ownerText = (await readFile(new URL('../claudlobby/plane/ui/owner-api-client.js', import.meta.url), 'utf8'))
  .replace('"./action-state.js"', JSON.stringify(new URL('../claudlobby/plane/ui/action-state.js', import.meta.url).href));
const ownerURL = `data:text/javascript;base64,${Buffer.from(ownerText).toString('base64')}`;
const { createOwnerReadHandle } = await import(ownerURL);
const adapterText = await readFile(new URL('../claudlobby/plane/ui/two-source-read.js', import.meta.url), 'utf8');
const { createTwoSourceReadTransport, createWorkspaceReadTransport } = await load(adapterText.replace('"./owner-api-client.js"', JSON.stringify(ownerURL)));
const wi = 'wi_' + '1'.repeat(32), fleet = 'fleet_' + '2'.repeat(32), actor = 'actor_' + '3'.repeat(32);
const ok = data => ({ state: 'ok', provenance: { last_ingest_at: '2026-01-01' }, data });
function deferred() { let resolve; const promise = new Promise(r => resolve = r); return { promise, resolve }; }
async function source(key, n) {
  const host = 'host_' + n.repeat(32), calls = [], streams = [], routes = new Map(), failures = new Map();
  routes.set('/api/fleets', ok({ fleets: [{ alias: 'team', uid: fleet, bots: 1, provisional: 0 }], default: 'team' }));
  const thread = { key: wi, work_item_id: wi, task_link: { task_id: wi, fleet: 'team', fleet_uid: fleet, host_uid: host }, task_events: [], messages: [{ msg_id: 'msg_' + '4'.repeat(32), sender_alias: 'team/lead', recipient_alias: null, sender_short: 'lead', body: '<literal>', work_item_id: wi, tx: [] }] };
  routes.set('/api/channel?limit=120', ok({ threads: [thread], lineage: { unresolved_threads: 1 } }));
  routes.set('/api/channel?limit=120&fleet=team', routes.get('/api/channel?limit=120'));
  routes.set('/api/tasks', ok({ tasks: [], issues: [], issue_count: 0, attention_count: 0, truncated: false, limit: 200 }));
  routes.set(`/api/tasks/${wi}?fleet=team`, ok({ task: { task_id: wi, fleet: 'team', fleet_uid: fleet, title: 'outside board', body: 'literal', current_assignment: null, history: [] } }));
  routes.set('/api/overview', ok({ fleets: [{alias:'team',uid:fleet,bots:1,provisional:0}], host: { rows: 12, daemon_serving: true, spool_files: 0 }, totals: { fleets: 1, bots: 1, provisional: 0, working: 0, attention: 0, overdue: 0, live_poll: 'ok', recorder_gaps: [] } }));
  routes.set('/api/summary', ok({ daemon_serving: true }));
  class Stream { constructor(url) { this.url = url; this.listeners = {}; streams.push(this); } addEventListener(k, cb) { this.listeners[k] = cb; } close() { this.closed = true; } }
  let status = 'ready';
  const reader = createOwnerReadHandle({ EventSource: Stream, location: { replace() { throw new Error('Global redirect forbidden'); } }, async fetch(url, opts) {
    calls.push({ url, opts });
    let data = url === '/api/owner/status' ? { state: status, ...(status === 'ready' ? { read_profile: { version: 1, profile: 'direct-owner-read-v1', host_uid: host } } : {}) } : routes.get(url);
    if (data instanceof Promise) data = await data;
    return { status: 200, json: async () => data };
  } });
  await reader.start();
  return { key, label: key, reader, host, calls, streams, routes, failures, readFailure:url=>failures.get(url), setStatus(value) { status = value; } };
}
async function pair() { const a = await source('a', 'a'), b = await source('b', 'b'); const api = createTwoSourceReadTransport({ sources: [a, b] }); await api.jget('/api/fleets'); return { a, b, api }; }

test('older task pages keep source cursors separate, qualify duplicate IDs and fence changed admission',async()=>{
  const {api,a,b}=await pair();
  const page=(cursor,next,title)=>ok({tasks:[{task_id:wi,fleet:'team',title}],issues:[],issue_count:0,attention_count:0,truncated:!!next,limit:200,task_page:{version:1,cursor,next_cursor:next}});
  a.routes.set('/api/tasks',page(null,'older-a','A recent'));b.routes.set('/api/tasks',page(null,'older-b','B recent'));
  a.routes.set('/api/tasks?cursor=older-a',page('older-a',null,'A older'));b.routes.set('/api/tasks?cursor=older-b',page('older-b',null,'B older'));
  const first=await api.jget('/api/tasks');assert.equal(first.data.task_page.version,1);
  assert.deepEqual(first.data.tasks.map(t=>t.task_id),['a::'+wi,'b::'+wi]);
  const older=await api.jget('/api/tasks?cursor='+encodeURIComponent(first.data.task_page.next_cursor));
  assert.deepEqual(older.data.tasks.map(t=>t.title),['A older','B older']);assert.equal(older.data.task_page.next_cursor,null);
  assert.ok(a.calls.some(c=>c.url==='/api/tasks?cursor=older-a'));assert.ok(!a.calls.some(c=>c.url.includes('older-b')));
  a.setStatus('sign_in_required');await a.reader.start();
  const refused=await api.jget('/api/tasks?cursor='+encodeURIComponent(first.data.task_page.next_cursor));assert.notEqual(refused.state,'ok');
  api.dispose();a.reader.dispose();b.reader.dispose();
});

test('old task hosts remain explicitly limited and an ignored cursor cannot replay the newest page',async()=>{
  const {api,a,b}=await pair();
  a.routes.set('/api/tasks',ok({tasks:[],truncated:true,limit:200,task_page:{version:1,cursor:null,next_cursor:'a-older'}}));
  b.routes.set('/api/tasks',ok({tasks:[],truncated:true,limit:200}));
  const first=await api.jget('/api/tasks');assert.equal(first.data.task_page.unavailable,true);
  a.routes.set('/api/tasks?cursor=a-older',ok({tasks:[{task_id:wi,fleet:'team',title:'wrong newest replay'}],truncated:true,limit:200}));
  const next=await api.jget('/api/tasks?cursor='+encodeURIComponent(first.data.task_page.next_cursor));
  assert.deepEqual(next.data.tasks,[]);assert.equal(next.data.coverage.partial,true);
  assert.equal(next.data.task_page.unavailable,true);assert.ok(!b.calls.some(c=>c.url.includes('cursor=')));
  api.dispose();a.reader.dispose();b.reader.dispose();
});

test('a held older task page cannot survive a changed source team registry',async()=>{
  const {api,a,b}=await pair(),held=deferred();
  a.routes.set('/api/tasks',ok({tasks:[],truncated:true,task_page:{version:1,cursor:null,next_cursor:'older-a'}}));
  const first=await api.jget('/api/tasks');
  a.routes.set('/api/tasks?cursor=older-a',held.promise);
  const reading=api.jget('/api/tasks?cursor='+encodeURIComponent(first.data.task_page.next_cursor));
  a.routes.set('/api/fleets',ok({fleets:[{alias:'team',uid:'fleet_'+'9'.repeat(32)}]}));await api.jget('/api/fleets');
  held.resolve(ok({tasks:[{task_id:wi,fleet:'team',title:'retired owner'}],truncated:false,task_page:{version:1,cursor:'older-a',next_cursor:null}}));
  const result=await reading;
  assert.deepEqual(result.data.tasks,[]);assert.equal(result.data.coverage.partial,true);
  assert.notEqual(result.data.task_page.window,first.data.task_page.window);
  api.dispose();a.reader.dispose();b.reader.dispose();
});

test('accepted source paints before a held peer and rechecks admission before final combination', async () => {
  const {api,a,b}=await pair(), held=deferred();
  b.routes.set('/api/channel?limit=120',held.promise);
  let settled=false, accept;
  const progress=new Promise(resolve=>{accept=resolve;});
  const reading=api.jget('/api/channel?limit=120',accept).then(value=>{settled=true;return value;});
  const partial=await progress;
  assert.equal(settled,false,'a usable source is published without awaiting its peer');
  assert.deepEqual(partial.data.coverage,{total:2,reachable:1,partial:true});
  assert.equal(partial.data.sources[1].state,'checking');
  assert.deepEqual(partial.data.threads.map(t=>t.work_item_id),['a::'+wi]);
  a.setStatus('sign_in_required');await a.reader.start();
  held.resolve(ok({threads:[],lineage:{unresolved_threads:0}}));
  const final=await reading;
  assert.equal(final.data.sources[0].state,'denied');
  assert.equal(final.data.threads.length,0,'the earlier accepted source cannot survive loss of admission');
  api.dispose();a.reader.dispose();b.reader.dispose();
});

test('overview refresh retains only same-admission pending summaries and removes a failed source without hiding its peer',async()=>{
  const {api,a,b}=await pair();await api.jget('/api/overview');
  const {runInNewContext}=await import('node:vm'),app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  const node={innerHTML:'',querySelectorAll:()=>[]},context={fleets:[],currentFleet:'all',hiddenTeams:()=>new Set(),showHiddenTeams:false,esc:String,$:()=>node,interactionApi:{dispose(){}}};
  runInNewContext(app.slice(app.indexOf('function renderFleetTabs()'),app.indexOf('// ONE pick path')),context);
  const tabs=value=>{context.fleets=value.data.fleet_choices;context.renderFleetTabs();return node.innerHTML;};
  const held=deferred(),heldA=deferred();b.routes.set('/api/overview',held.promise);a.routes.set('/api/overview',heldA.promise);
  let accept,acceptA;const progress=new Promise(resolve=>{accept=resolve;}),progressA=new Promise(resolve=>{acceptA=resolve;});
  const reading=api.jget('/api/overview',value=>{accept(value);if(value.data.sources[0].state==='ok')acceptA(value);});
  const checking=await progress;
  assert.equal(checking.data.totals.bots,2);assert.equal(checking.data.coverage.reachable,0);
  assert.ok(checking.data.sources.every(s=>s.state==='checking' && s.overview_retained));
  heldA.resolve(roster('team'));const partial=await progressA;
  assert.equal(partial.data.totals.bots,2);
  assert.equal(partial.data.totals.overview_retained,true);
  assert.deepEqual(partial.data.coverage,{total:2,reachable:1,partial:true});
  assert.equal(partial.data.sources[1].state,'checking');
  assert.equal(partial.data.sources[1].overview_retained,true);
  assert.equal(partial.data.fleets.find(f=>f.alias==='b / team').overview_retained,true);
  assert.equal(partial.data.fleet_choices[1].source_state,'checking');
  assert.equal(partial.data.fleet_choices[1].read_state,'checking');
  assert.equal(partial.data.fleet_choices[1].overview_retained,true);
  assert.match(tabs(partial),/b \/ team <small>Refreshing<\/small>/);
  assert.doesNotMatch(node.innerHTML,/summary unavailable/);
  assert.ok(partial.data.sources[1].overview_read_at);
  held.resolve({state:'unreadable',provenance:null});const failed=await reading;
  assert.deepEqual(failed.data.fleets.map(f=>f.alias),['a / team']);
  assert.equal(failed.data.totals.bots,1);
  assert.equal(failed.data.sources[1].host,null);
  assert.equal(failed.data.totals.overview_retained,false);
  assert.equal(failed.data.fleet_choices[1].overview_retained,false);
  assert.match(tabs(failed),/b \/ team <small>summary unavailable<\/small>/);
  assert.doesNotMatch(node.innerHTML,/Refreshing/);
  // A later admission cannot inherit even an earlier successful summary.
  b.setStatus('sign_in_required');await b.reader.start();
  b.setStatus('ready');await b.reader.start();
  const next=deferred();b.routes.set('/api/overview',next.promise);
  let update;const pending=new Promise(resolve=>{update=resolve;});
  const refresh=api.jget('/api/overview',update),changed=await pending;
  assert.deepEqual(changed.data.fleets.map(f=>f.alias),['a / team']);
  assert.equal(changed.data.sources[1].overview_retained,false);
  assert.match(tabs(changed),/b \/ team <small>summary unavailable<\/small>/);
  assert.doesNotMatch(node.innerHTML,/Refreshing/);
  next.resolve(roster('team'));await refresh;api.dispose();
});

test('ordinary stream opens preserve summaries and sibling admission loss keeps pending peer summaries labelled',async()=>{
  const {api,a,b}=await pair(),h=await appHarness(api);h.c.openStream();await h.refresh();
  const accepted=h.overviewPaints.at(-1),count=h.overviewPaints.length;
  a.streams[0].onopen({});
  assert.equal(h.overviewPaints.length,count);
  assert.equal(h.overviewPaints.at(-1),accepted);
  const held=deferred();b.routes.set('/api/overview',held.promise);
  let accept;const progress=new Promise(resolve=>{accept=resolve;});
  const reading=api.jget('/api/overview',accept);await progress;
  a.setStatus('sign_in_required');await a.reader.start();
  const invalidated=h.overviewPaints.at(-1);
  assert.deepEqual(Array.from(invalidated.data.fleets,f=>f.alias),['b / team']);
  assert.equal(invalidated.data.sources[0].host,null);
  assert.equal(invalidated.data.totals.bots,1);
  assert.equal(invalidated.data.sources[1].state,'checking');
  assert.equal(invalidated.data.sources[1].overview_retained,true);
  assert.equal(invalidated.data.totals.overview_retained,true);
  held.resolve(roster('team'));await reading;
  api.dispose();
});

test('external roster retirement immediately removes only its overview while canonical overview publication still paints',async()=>{
  const {api,a,b}=await pair(),h=await appHarness(api);h.c.openStream();await h.refresh();
  a.routes.set('/api/fleets',ok({fleets:[],default:null}));await api.jget('/api/fleets');
  const retired=h.overviewPaints.at(-1);
  assert.deepEqual(Array.from(retired.data.fleets,f=>f.alias),['b / team']);
  assert.equal(retired.data.sources[0].host,null);assert.equal(retired.data.totals.bots,1);
  const changed=roster('renamed');a.routes.set('/api/overview',changed);
  b.routes.set('/api/overview',roster('team'));
  await h.c.refreshOverview();await h.settle();const refreshed=h.overviewPaints.at(-1);
  assert.deepEqual(Array.from(refreshed.data.fleets,f=>f.alias),['a / renamed','b / team']);
  assert.equal(refreshed.data.totals.bots,2);api.dispose();
});

test('overview deadline pauses only its source leg until explicit retry, preserving other reads and timestamps',async()=>{
  const {api,a,b}=await pair();
  const first=await api.jget('/api/overview'),lastRead=first.data.sources[1].overview_read_at;
  b.failures.set('/api/overview','timed_out');b.routes.set('/api/overview',null);
  const timed=await api.jget('/api/overview'),sourceB=timed.data.sources[1];
  assert.equal(sourceB.overview_retry_paused,true);assert.equal(sourceB.overview_read_at,lastRead);
  assert.equal(sourceB.overview_failure_boundary,'carrier_deadline');
  assert.equal(sourceB.connection_state,'ready');assert.equal(timed.data.coverage.reachable,1);
  const counts=()=>[a,b].map(s=>s.calls.filter(c=>c.url==='/api/overview').length),before=counts();
  await b.reader.start(); // Ordinary authenticated status does not retry the aggregate.
  const again=await api.jget('/api/overview');
  assert.deepEqual(counts(),[before[0]+1,before[1]]);
  assert.equal(again.data.sources[1].overview_checked_at,sourceB.overview_checked_at);
  assert.equal((await api.jget('/api/channel?limit=120')).data.coverage.reachable,2);
  assert.equal((await api.jget('/api/tasks')).data.coverage.reachable,2);
  assert.equal((await api.jget('/api/summary')).data.coverage.reachable,2);
  assert.equal(api.retryOverview('missing'),false);
  assert.equal(api.retryOverview('a'),true);
  await api.jget('/api/overview');assert.equal(counts()[1],before[1],'retrying a peer cannot clear this source');
  b.failures.clear();b.routes.set('/api/overview',roster('team'));
  assert.equal(api.retryOverview('b'),true);
  const restored=await api.jget('/api/overview');
  assert.equal(restored.data.coverage.reachable,2);assert.equal(restored.data.sources[1].overview_retry_paused,false);
  api.dispose();assert.equal(api.retryOverview('b'),false);a.reader.dispose();b.reader.dispose();
});

test('exact server query timeout pauses only that overview without releasing its data',async()=>{
  const {api,a,b}=await pair();
  for (const failure of [{state:'unavailable',reason:'query_timeout'}, {state:'unreadable',reason:'other'}]) {
    b.routes.set('/api/overview',failure);
    assert.equal((await api.jget('/api/overview')).data.sources[1].overview_retry_paused,false,
      'other states or reasons must not latch');
  }
  const poison=roster('unaccepted');poison.data.totals.bots=999;
  b.routes.set('/api/overview',{state:'unreadable',reason:'query_timeout',provenance:null,data:poison.data});
  const timed=await api.jget('/api/overview');
  assert.equal(timed.data.sources[1].state,'unreadable');
  assert.equal(timed.data.sources[1].overview_failure_boundary,'server_query_budget');
  assert.equal(timed.data.sources[1].overview_retry_paused,true);
  assert.equal(timed.data.sources[1].connection_state,'ready');
  assert.equal(timed.data.sources[1].host,null);
  assert.equal(timed.data.totals.bots,1);
  assert.deepEqual(timed.data.fleets.map(f=>f.alias),['a / team']);
  const counts=()=>[a,b].map(s=>s.calls.filter(c=>c.url==='/api/overview').length),before=counts();
  await api.jget('/api/overview');
  assert.deepEqual(counts(),[before[0]+1,before[1]],'healthy peer refreshes while server timeout is paused');
  assert.equal((await api.jget('/api/channel?limit=120')).data.coverage.reachable,2);
  b.routes.set('/api/overview',roster('team'));
  assert.equal(api.retryOverview('b'),true);
  const recovered=await api.jget('/api/overview');
  assert.equal(recovered.data.coverage.reachable,2);
  assert.equal(recovered.data.sources[1].overview_retry_paused,false);
  api.dispose();a.reader.dispose();b.reader.dispose();
});

test('overview diagnostics allowlist boundary evidence and retain it without additional reads',async()=>{
  for (const [state,reason,carrier,expected] of [
    ['unreadable','query_timeout',null,'server_query_budget'],
    ['unavailable',null,'timed_out','carrier_deadline'],
    ['unreadable','query_timeout','timed_out','unknown'],
    ['unavailable','query_timeout',null,'unknown'],
    ['unreadable','<private reason>',null,'unknown'],
    ['ok','query_timeout',null,null],
  ]) {
    const {api,a,b}=await pair();
    b.routes.set('/api/overview',state === 'ok' ? {...b.routes.get('/api/overview'),reason} :
      {state,reason,overview_failure_boundary:'<untrusted>',private:'must not project'});
    if (carrier) b.failures.set('/api/overview',carrier);
    const response=await api.jget('/api/overview'),facts=response.data.sources[1];
    assert.equal(facts.overview_failure_boundary,expected);
    assert.equal(response.data.sources[0].overview_failure_boundary,null,'healthy source has no failed boundary');
    assert.equal(facts.reason,undefined);assert.equal(facts.private,undefined);
    if (facts.overview_retry_paused) {
      const before=b.calls.filter(c=>c.url==='/api/overview').length;
      const retained=await api.jget('/api/overview');
      assert.equal(b.calls.filter(c=>c.url==='/api/overview').length,before,'diagnostic projection does not retry paused source');
      assert.equal(retained.data.sources[1].overview_failure_boundary,expected);
      assert.equal(retained.data.sources[1].overview_checked_at,facts.overview_checked_at);
    }
    api.dispose();a.reader.dispose();b.reader.dispose();
  }
});

test('overview query details admit only static finite server diagnostics without new reads',async()=>{
  const good={version:1,phase:'reports_since',statement:'_REPORTS_SINCE_SQL',elapsed_ms:10000,phase_elapsed_ms:7500,progress_callbacks:12};
  for (const [detail,carrier,expected] of [
    [good,null,good], [{...good,phase:'task_summary',statement:null},null,{...good,phase:'task_summary',statement:null}],
    [undefined,null,null], [{...good,private:'must not project'},null,null],
    [{...good,phase:'<private>'},null,null], [{...good,statement:'SELECT private'},null,null],
    [{...good,elapsed_ms:'10000'},null,null], [{...good,elapsed_ms:Infinity},null,null],
    [{...good,elapsed_ms:NaN},null,null], [{...good,elapsed_ms:true},null,null],
    [{...good,phase_elapsed_ms:10001},null,null], [{...good,progress_callbacks:1000001},null,null],
    [good,'timed_out',null],
  ]) {
    const {api,a,b}=await pair();
    b.routes.set('/api/overview',{state:'unreadable',reason:'query_timeout',query_diagnostic:detail});
    if (carrier) b.failures.set('/api/overview',carrier);
    const response=await api.jget('/api/overview');
    assert.deepEqual(response.data.sources[1].overview_query_diagnostic,expected);
    assert.equal(response.data.sources[0].overview_query_diagnostic,null);
    const count=b.calls.filter(c=>c.url==='/api/overview').length;
    assert.deepEqual((await api.jget('/api/overview')).data.sources[1].overview_query_diagnostic,expected);
    assert.equal(b.calls.filter(c=>c.url==='/api/overview').length,count);
    api.dispose();a.reader.dispose();b.reader.dispose();
  }
});

test('rejected overview projection never becomes the last successful summary timestamp',async()=>{
  const {api,a,b}=await pair();
  b.routes.set('/api/overview',ok({fleets:[{alias:'team',uid:fleet,bots:1}],totals:{bots:1}})); // Missing required host.
  const invalid=await api.jget('/api/overview');
  assert.equal(invalid.data.sources[1].state,'unavailable');
  b.failures.set('/api/overview','timed_out');b.routes.set('/api/overview',null);
  const timed=await api.jget('/api/overview');
  assert.equal(timed.data.sources[1].overview_retry_paused,true);
  assert.equal(timed.data.sources[1].overview_read_at,null,'no rejected payload may claim a successful read');
  assert.ok(timed.data.sources[1].overview_checked_at,'the real timeout attempt still has its timestamp');
  api.dispose();a.reader.dispose();b.reader.dispose();
});

test('ordinary overview failures remain retryable automatically and stale timeout cannot relatch an explicit retry',async()=>{
  const {api,a,b}=await pair();b.routes.set('/api/overview',null);
  await api.jget('/api/overview');const before=b.calls.filter(c=>c.url==='/api/overview').length;
  assert.equal((await api.jget('/api/overview')).data.sources[1].overview_retry_paused,false);
  assert.equal(b.calls.filter(c=>c.url==='/api/overview').length,before+1);
  const held=deferred();b.routes.set('/api/overview',held.promise);
  const old=api.jget('/api/overview');await new Promise(r=>setImmediate(r));
  assert.equal(api.retryOverview('b'),true);b.failures.set('/api/overview','timed_out');held.resolve(null);await old;
  b.failures.clear();b.routes.set('/api/overview',roster('team'));
  assert.equal((await api.jget('/api/overview')).data.coverage.reachable,2);
  api.dispose();a.reader.dispose();b.reader.dispose();
});

test('room presence facts accept actual scoped connected projection and reject a peer identity', async () => {
  const {api,a,b}=await pair();
  const value={...ok({bots:[{alias:'bot:team/lead',live:'up',presence:'idle'}],sampler_available:true}),provenance:{checked_at:'2026-01-01'}};
  a.routes.set('/api/presence?fleet=team',value);
  const scoped=await api.jget('/api/presence?fleet=a%20%2F%20team');
  assert.equal(scoped.data.sources,undefined);
  const app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  const {runInNewContext}=await import('node:vm'),context={PRESENCE_WORD:{idle:'idle'}};
  runInNewContext(app.slice(app.indexOf('function botPresenceFacts('),app.indexOf('function agentDirectoryCard(')),context);
  const identity={uid:'a::'+actor,alias:'a::bot:team/lead',fleet:'a / team',fleet_uid:'a::'+fleet};
  const facts=context.botPresenceFacts(identity,scoped);
  assert.equal(facts.live,'up');assert.equal(facts.heartbeat,'idle');assert.equal(facts.checked,'2026-01-01');
  assert.equal(context.botPresenceFacts({...identity,uid:'b::'+actor},scoped).live,'unknown');
  assert.equal(context.botPresenceFacts({...identity,alias:'b::bot:team/lead'},scoped).heartbeat,'unknown');
  api.dispose();a.reader.dispose();b.reader.dispose();
});

test('directory presence keeps colliding aliases source-qualified and retires lost-source reads', async () => {
  const {api,a,b}=await pair();
  for(const item of [a,b])item.routes.set('/api/presence',ok({bots:[{alias:'bot:team/lead',live:'sampling',presence:'working'}],sampler_available:item===a}));
  const result=await api.jget('/api/presence');
  assert.deepEqual(result.data.bots.map(x=>x.alias),['a::bot:team/lead','b::bot:team/lead']);
  assert.deepEqual(result.data.sources.map(x=>x.sampler_available),[true,false]);
  assert.notEqual((await api.jget('/api/grid')).state,'ok');
  assert.ok([...a.calls,...b.calls].every(x=>!x.url.startsWith('/api/grid')));
  const held=deferred();b.routes.set('/api/presence',held.promise);
  const reading=api.jget('/api/presence');await new Promise(r=>setImmediate(r));
  a.setStatus('sign_in_required');await a.reader.start();
  held.resolve(ok({bots:[{alias:'bot:team/lead',live:'up',presence:'idle'}],sampler_available:true}));
  const partial=await reading;
  assert.equal(partial.data.coverage.reachable,1);
  assert.deepEqual(partial.data.bots.map(x=>x.alias),['b::bot:team/lead']);
  api.dispose();a.reader.dispose();b.reader.dispose();
});

test('duplicate saved labels win over host names without changing source, task or actor identities',async()=>{
  const a=await source('a','a'),b=await source('b','b'),savedLabel='Same <computer>';
  a.routes.get('/api/overview').data.host.display_name='Another host name';
  const api=createTwoSourceReadTransport({sources:[{...a,savedLabel},{...b,savedLabel}]});
  const overview=await api.jget('/api/overview');
  assert.deepEqual(overview.data.sources.map(s=>s.label),[savedLabel,savedLabel]);
  assert.deepEqual(overview.data.fleets.map(f=>f.alias),['a / team','b / team']);
  assert.deepEqual(overview.data.fleets.map(f=>f.display_label),[savedLabel+' / team',savedLabel+' / team']);
  const channel=await api.jget('/api/channel?limit=120');
  assert.equal(channel.data.threads[0].work_item_id,'a::'+wi);
  assert.equal(channel.data.threads[0].messages[0].sender_short,savedLabel+' / lead');
  assert.equal(channel.data.threads[1].messages[0].sender_short,savedLabel+' / lead');
  assert.equal(channel.data.threads[1].task_link.host_uid,'b::'+b.host);
  api.dispose();a.reader.dispose();b.reader.dispose();
});

test('only core admitted read handles; distinct hosts; no action or mutation capability', async () => {
  assert.throws(() => createTwoSourceReadTransport({ sources: [{ key: 'a', label: 'a', reader: { snapshot: () => ({ state: 'ready' }) } }, {}] }));
  const a = await source('a','a'), b = await source('b','a');
  assert.throws(() => createTwoSourceReadTransport({ sources: [a,b] }), /independently/);
  const { api, a: x } = await pair();
  assert.deepEqual(Object.keys(api).sort(), ['createEventSource','dispose','jget','presentationChanged','retryOverview','roomLabel','routeRoom']);
  for (const path of ['/api/owner/actions/send','/api/tasks?fleet=unregistered','/api/channel?limit=999','/api/tasks?fleet=a%20%2F%20team&fleet=b','https://wrong/api/tasks','/api/inventory']) assert.notEqual((await api.jget(path)).state, 'ok');
  assert.ok(x.calls.every(c => !c.opts.method || c.opts.method === 'GET'));
});
test('colliding identities stay distinct; all and selected activity preserve canonical link and literal body', async () => {
  const { api, a, b } = await pair();
  for (const item of [a,b]) Object.assign(item.routes.get('/api/channel?limit=120').data,
    {checkins:[{checkin_id:'ck_'+'5'.repeat(32),actor_uid:actor,actor_alias:'bot:team/lead',
      actor_short:'lead',fleet:'team',action:'ask',reason:'Which goal next?',
      occurred_at:item===a?'2026-01-01T00:00:00Z':'2026-01-02T00:00:00Z'}],checkins_state:'ok'});
  const all = await api.jget('/api/channel?limit=120');
  assert.deepEqual(all.data.checkins.map(r=>r.actor_uid),['b::'+actor,'a::'+actor]);
  assert.deepEqual(all.data.checkins.map(r=>r.fleet),['b / team','a / team']);
  assert.equal(all.data.checkins[0].actor_alias,'b::bot:team/lead');
  assert.equal(all.data.checkins[0].reason,'Which goal next?');
  assert.equal(all.data.checkins_state,'ok');
  assert.deepEqual(all.data.threads.map(t => t.work_item_id), ['a::'+wi,'b::'+wi]);
  assert.equal(all.data.threads[0].task_link.host_uid, 'a::'+a.host);
  assert.equal(all.data.threads[0].messages[0].body, '<literal>');
  assert.equal(all.data.lineage.unresolved_threads, 2);
  const selected = await api.jget('/api/channel?limit=120&fleet=a%20%2F%20team');
  assert.equal(selected.data.threads.length, 1);
  assert.equal(selected.data.checkins.length,1);
  assert.equal(b.calls.filter(c => c.url.includes('&fleet=')).length, 0);
  a.routes.get('/api/channel?limit=120').data.threads[0].task_link.host_uid = b.host;
  assert.equal((await api.jget('/api/channel?limit=120')).data.threads[0].task_link, null);
});
test('outside-board detail routes by exact source/team and refuses mismatched ownership', async () => {
  const { api, a, b } = await pair();
  const url = `/api/tasks/${encodeURIComponent('a::'+wi)}?fleet=a%20%2F%20team`;
  a.routes.get(`/api/tasks/${wi}?fleet=team`).data.task.report_threads = a.routes.get('/api/channel?limit=120').data.threads;
  const detail = await api.jget(url);
  const recorded = detail.data.task.report_threads[0];
  assert.equal(recorded.work_item_id, 'a::'+wi);
  assert.equal(recorded.task_link.host_uid, 'a::'+a.host);
  assert.ok(recorded.messages[0].msg_id.startsWith('a::'));
  assert.equal(recorded.messages[0].body, '<literal>');
  assert.equal(detail.data.task.task_id, 'a::'+wi);
  assert.equal(detail.data.task.fleet_uid, 'a::'+fleet);
  assert.equal(b.calls.filter(c => c.url.startsWith('/api/tasks/')).length, 0);
  assert.equal((await api.jget(url.replace('a%20','b%20'))).state, 'invalid');
  a.routes.get(`/api/tasks/${wi}?fleet=team`).data.task.fleet_uid = 'fleet_'+'f'.repeat(32);
  assert.equal((await api.jget(url)).state, 'denied');
});
test('source refusal fences held detail without clearing other source, keeps admitted fleet labels and honest windows', async () => {
  const { api, a } = await pair();
  const hold = deferred(); a.routes.set(`/api/tasks/${wi}?fleet=team`, hold.promise);
  const pending = api.jget(`/api/tasks/${encodeURIComponent('a::'+wi)}?fleet=a%20%2F%20team`);
  await new Promise(r => setImmediate(r));
  a.setStatus('sign_in_required'); await a.reader.start();
  hold.resolve(ok({ task: { task_id: wi, fleet: 'team', fleet_uid: fleet, body: 'stale private body' } }));
  assert.notEqual((await pending).state, 'ok');
  const overview = await api.jget('/api/overview');
  assert.deepEqual(overview.data.coverage, { total: 2, reachable: 1, partial: true });
  assert.equal(overview.data.sources[0].host, null);
  assert.equal(overview.data.totals.bots, 1);
  assert.equal((await api.jget('/api/fleets')).data.fleets.length, 2);
  const tasks = await api.jget('/api/tasks'); assert.equal(tasks.data.windows[0].state, 'denied');
});
test('independent native streams preserve local cursors and source errors become scoped refresh, not global source events', async () => {
  const { api, a, b } = await pair(); const events = []; let globalLoss = 0;
  await api.jget('/api/overview');
  const stream = api.createEventSource('/api/stream'); stream.onmessage = e => events.push(JSON.parse(e.data)); stream.addEventListener('source', () => globalLoss++);
  a.streams[0].onmessage({ data: JSON.stringify({ cursor: 9, rows: [{ ingest_seq: 9 }] }) });
  b.streams[0].onmessage({ data: JSON.stringify({ cursor: 2, rows: [{ ingest_seq: 2 }] }) });
  assert.deepEqual(events.map(e => [e.source,e.cursor]), [['a',9],['b',2]]);
  a.streams[0].listeners.source({ data: JSON.stringify({ state: 'unreadable' }) });
  assert.equal(globalLoss, 0); assert.equal(events.at(-1).coverage_changed, true);
  assert.deepEqual(events.at(-1).overview.data.fleets.map(f=>f.alias),['b / team']);
  assert.equal(events.at(-1).overview.data.totals.bots,1);
  let error;stream.onerror=event=>{error=event;};
  a.streams[0].onerror({type:'error'});
  assert.equal(error.source,'a');assert.ok(events.some(e=>e.stream_changed && !e.coverage_changed));
  assert.equal((await api.jget('/api/overview')).data.sources[1].state,'ok');
  stream.close(); assert.ok(a.streams[0].closed && b.streams[0].closed);
});

test('source window truncation and assignment/actor references remain source scoped', async () => {
  const { api, a, b } = await pair();
  const asg = 'asg_'+'5'.repeat(32);
  a.routes.set('/api/tasks', ok({ tasks: [{ task_id: wi, fleet_uid: fleet, fleet: 'team', current_assignment: { assignment_id: asg, assignee_uid: actor, assignee_alias: 'team/worker', assignee_short: actor, dispatch_message_id: 'msg_'+'6'.repeat(32), terminal_event: { actor_uid: actor, assignment_id: asg } }, delivery: { message_id: 'msg_'+'6'.repeat(32) } }], issues: [], issue_count: 0, attention_count: 0, truncated: true, limit: 200 }));
  const result = await api.jget('/api/tasks');
  assert.equal(result.data.truncated, true);
  assert.equal(result.data.windows.length, 2);
  const t = result.data.tasks[0];
  assert.equal(t.current_assignment.assignee_uid, 'a::'+actor);
  assert.equal(t.current_assignment.assignee_short, t.current_assignment.assignee_uid);
  assert.equal(t.current_assignment.terminal_event.assignment_id, 'a::'+asg);
  assert.equal(t.delivery.message_id, t.current_assignment.dispatch_message_id);
  b.routes.set('/api/identities', ok({ identities: [{ uid: actor, alias: 'team/worker', short: actor, fleet: 'team', fleet_uid: fleet }] }));
  a.routes.set('/api/identities', ok({ identities: [{ uid: actor, alias: 'human', short: 'Human', fleet: null }] }));
  const ids = (await api.jget('/api/identities')).data.identities;
  assert.equal(ids[0].fleet, null); assert.notEqual(ids[0].uid, ids[1].uid);
  assert.equal(ids[1].fleet_uid, 'b::' + fleet);
  const selectedFleet = (await api.jget('/api/fleets')).data.fleets.find(row => row.alias === ids[1].fleet);
  assert.equal(ids[1].fleet_uid, selectedFleet.uid);
});

test('renderer shows per-host availability and partial totals without inventing recorder failure', async () => {
  const { runInNewContext } = await import('node:vm');
  const app = await readFile(new URL('../claudlobby/plane/ui/app.js', import.meta.url), 'utf8');
  const nodes = new Map(['fleet-totals','host-facts','beat','beat-label','overview','fleet-tabs'].map(k => [k, {innerHTML:'',textContent:'',className:'',querySelectorAll:()=>[]}]));
  const context = { hiddenTeams, setTeamHidden, fleetStatusCopy, aggregateFleetStatusCopy, connectionLabel, showHiddenTeams:false, $: id => nodes.get(id), fleets: [], currentFleet: null, interactionApi:{dispose(){}},
    esc: v => String(v ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;'),
    ago: () => 'recently', stateBlock: () => 'unavailable' };
  runInNewContext(app.slice(app.indexOf('function renderHeader('), app.indexOf('function toggleMessageBody(')), context);
  const env = ok({ coverage: {total:2,reachable:1,partial:true}, fleets: [], totals:{fleets:1,bots:2,working:1,attention:0,overdue:0,live_poll:'ok'},
    sources:[{key:'a',label:'<Host A>',state:'denied',host:null,remediation:'Sign in to this source.'},{key:'b',label:'Host B',state:'ok',host:{rows:12,spool_files:0,daemon_serving:true}}] });
  context.renderOverview(env); context.renderHeader(env); context.renderHostFacts(env); context.renderSummary(env);
  assert.match(nodes.get('overview').innerHTML, /&lt;Host A&gt;/);
  assert.match(nodes.get('overview').innerHTML, /Sign in to this source/);
  assert.match(nodes.get('overview').innerHTML,/12 rows/);
  env.data.sources[1].host.rows=null;
  context.renderOverview(env);context.renderHostFacts(env);
  assert.doesNotMatch(nodes.get('overview').innerHTML,/null rows|unknown rows|0 rows/);
  assert.doesNotMatch(nodes.get('host-facts').textContent,/rows (null|unknown|0)/);
  env.data.sources[1].host.rows=12;
  assert.doesNotMatch(nodes.get('overview').innerHTML, /recorder DOWN/);
  env.data.sources[1].state='checking';env.data.sources[1].overview_retained=true;
  env.data.sources[1].overview_read_at='2026-01-01T00:00:00Z';env.data.totals.overview_retained=true;
  env.data.fleets=[{alias:'b / team',bots:2,presence:{counts:{},live_poll:'ok'},overview_retained:true,overview_read_at:'2026-01-01T00:00:00Z'}];
  context.renderOverview(env);context.renderHeader(env);context.renderHostFacts(env);
  assert.match(nodes.get('overview').innerHTML,/Refreshing · last summary/);
  assert.match(nodes.get('overview').innerHTML,/refreshing; showing the last read/);
  assert.doesNotMatch(nodes.get('overview').innerHTML,/Team summary unavailable; activity/);
  assert.match(nodes.get('fleet-totals').innerHTML,/totals include the last read for pending computers/);
  assert.match(nodes.get('host-facts').textContent,/last summary, refreshing/);
  env.data.sources[1].state='ok';env.data.sources[1].overview_retained=false;
  env.data.totals.overview_retained=false;env.data.fleets=[];
  context.renderHeader(env);context.renderHostFacts(env);
  env.data.sources[1].host.daemon_serving=null;context.renderOverview(env);
  assert.match(nodes.get('overview').innerHTML,/recorder unknown/);
  assert.doesNotMatch(nodes.get('overview').innerHTML,/recorder DOWN/);
  env.data.sources[1].host.daemon_serving=false;context.renderOverview(env);
  assert.match(nodes.get('overview').innerHTML,/recorder DOWN/);
  env.data.sources[1].host.daemon_serving=true;
  assert.match(nodes.get('fleet-totals').innerHTML, /totals cover readable sources/);
  assert.match(nodes.get('fleet-totals').innerHTML, /Team summaries: 1\/2 readable/);
  assert.match(nodes.get('beat-label').textContent, /Recorder status: 1\/2 readable/);
  assert.match(nodes.get('host-facts').textContent, /<Host A>: denied/);
  runInNewContext(app.slice(app.indexOf('function renderFleetTabs()'), app.indexOf('// ONE pick path')), context);
  context.fleets=[{alias:'a / team',bots:99,source_state:'denied'},{alias:'b / team',bots:2,source_state:'ok'}];
  context.renderFleetTabs(); assert.match(nodes.get('fleet-tabs').innerHTML, /denied/);
  assert.doesNotMatch(nodes.get('fleet-tabs').innerHTML, /99/);
  env.state='unavailable'; env.data.fleets=[]; env.data.sources[1].state='unavailable'; env.data.sources[1].host=null;
  context.renderOverview(env); assert.match(nodes.get('overview').innerHTML, /Host B/);
  env.data.sources[0].connection_state='not_connected';env.data.sources[0].state='not_connected';
  env.data.sources[1].connection_state='ready';env.data.sources[1].remediation='Team summary timed out. Other reads and the computer connection are independent.';
  env.data.sources[1].overview_retry_paused=true;
  env.data.sources[1].overview_checked_at='2026-10-28T19:00:00Z';
  env.data.sources[1].overview_read_at='2026-10-28T18:00:00Z';
  let diagnosticRetries=0;context.interactionApi.retryOverview=()=>{diagnosticRetries++;return true;};
  env.data.sources[1].overview_failure_boundary='server_query_budget';
  context.renderOverview(env);context.renderHeader(env);context.renderSummary(env);
  assert.match(nodes.get('overview').innerHTML,/Automatic summary retries paused/);
  assert.match(nodes.get('overview').innerHTML,/<details[^>]*><summary>Summary diagnostics<\/summary>/);
  assert.match(nodes.get('overview').innerHTML,/Computer query budget expired/);
  env.data.sources[1].overview_query_diagnostic={version:1,phase:'reports_since',statement:'_REPORTS_SINCE_SQL',elapsed_ms:10000,phase_elapsed_ms:7000,progress_callbacks:12};
  context.renderOverview(env);
  assert.match(nodes.get('overview').innerHTML,/Active at budget check: Report count \(statement\)/);
  assert.match(nodes.get('overview').innerHTML,/10000 ms/);
  assert.match(nodes.get('overview').innerHTML,/7000 ms/);
  assert.match(nodes.get('overview').innerHTML,/SQLite progress callbacks: 12/);
  env.data.sources[1].overview_query_diagnostic={version:1,phase:'task_summary',statement:null,elapsed_ms:10000,phase_elapsed_ms:7000,progress_callbacks:12};
  context.renderOverview(env);assert.match(nodes.get('overview').innerHTML,/Task summary \(helper\)/);
  env.data.sources[1].overview_query_diagnostic.phase={toString(){throw new Error('must not stringify diagnostic');}};
  context.renderOverview(env);assert.doesNotMatch(nodes.get('overview').innerHTML,/Active at budget check:/);
  env.data.sources[1].overview_query_diagnostic={version:1,phase:'reports_since',statement:'_REPORTS_SINCE_SQL',elapsed_ms:'<private>',phase_elapsed_ms:7000,progress_callbacks:12};
  context.renderOverview(env);assert.doesNotMatch(nodes.get('overview').innerHTML,/Active at budget check:|<private>/);
  env.data.sources[1].overview_failure_boundary='carrier_deadline';context.renderOverview(env);
  assert.match(nodes.get('overview').innerHTML,/Browser read deadline expired/);
  env.data.sources[1].overview_failure_boundary='<script>private<\/script>';context.renderOverview(env);
  assert.match(nodes.get('overview').innerHTML,/Timeout boundary not identified/);
  assert.doesNotMatch(nodes.get('overview').innerHTML,/<script>private/);
  assert.equal(diagnosticRetries,0,'rendering diagnostics cannot request a retry');
  assert.match(nodes.get('overview').innerHTML,/data-overview-retry="b"/);
  assert.match(nodes.get('overview').innerHTML,/Retry summary for Host B/);
  assert.match(nodes.get('overview').innerHTML,/2026-10-28T18:00:00Z/);
  assert.match(nodes.get('overview').innerHTML,/Not connected/);
  assert.match(nodes.get('overview').innerHTML,/Connected/);
  assert.match(nodes.get('overview').innerHTML,/Team summary timed out/);
  assert.doesNotMatch(nodes.get('overview').innerHTML,/recorder DOWN/);
  assert.match(nodes.get('fleet-totals').innerHTML,/team summary unavailable/);
  assert.match(nodes.get('beat-label').textContent,/not connected/);
  context.fleets=[{alias:'b / team',display_label:'Host B / team',source_state:'unavailable',connection_state:'ready'},{alias:'a / team',source_state:'not_connected',connection_state:'not_connected'}];
  context.renderFleetTabs();assert.match(nodes.get('fleet-tabs').innerHTML,/summary unavailable/);

});

test('scoped stream errors refresh coverage without replacing healthy peer status with global reconnect',async()=>{
  const {runInNewContext}=await import('node:vm');
  const app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  const nodes=new Map([['beat',{className:'dot warn'}],['beat-label',{textContent:'1/2 sources readable · b: recording'}]]);
  const stream={addEventListener(){}};let refreshes=0;
  const context={createEventSource:()=>stream,$:id=>nodes.get(id),scheduleRefresh(){refreshes++;}};
  runInNewContext(app.slice(app.indexOf('function openStream()'),app.indexOf('$("debug-toggle").addEventListener')),context);
  context.openStream();stream.onerror({type:'error',source:'a'});
  assert.equal(refreshes,1);assert.equal(nodes.get('beat-label').textContent,'1/2 sources readable · b: recording');
  stream.onerror({type:'error'});assert.equal(nodes.get('beat-label').textContent,'reconnecting…');
});

test('initially unavailable source does not hide usable host; later admission recovers without invented profile', async () => {
  const a = await source('a','a'), b = await source('b','b');
  b.setStatus('sign_in_required'); await b.reader.start();
  const api = createTwoSourceReadTransport({sources:[a,b]});
  const first = await api.jget('/api/fleets');
  assert.deepEqual(first.data.coverage, {total:2,reachable:1,partial:true});
  assert.equal(first.data.fleets.length,1); assert.equal(first.data.sources[1].host_uid,null);
  assert.equal(b.calls.filter(c => c.url === '/api/fleets').length,0);
  b.setStatus('ready'); await b.reader.start();
  const next = await api.jget('/api/fleets');
  assert.equal(next.data.fleets.length,2); assert.equal(next.data.coverage.partial,false);
});

test('later duplicate-host admission is refused locally while original source stays readable', async () => {
  const a = await source('a','a'), b = await source('b','a');
  b.setStatus('sign_in_required'); await b.reader.start();
  const api = createTwoSourceReadTransport({sources:[a,b]});
  b.setStatus('ready'); await b.reader.start();
  const result = await api.jget('/api/fleets');
  assert.equal(result.data.coverage.reachable,1);
  assert.equal(b.calls.filter(c => c.url === '/api/fleets').length,0);
  assert.equal(result.data.fleets[0].alias,'a / team');
});

test('repeated unavailable source reads do not create an automatic refresh loop', async () => {
  const { api, a } = await pair();
  const facade = api.createEventSource('/api/stream'); let refreshes = 0;
  facade.onmessage = ev => { if (JSON.parse(ev.data).coverage_changed) refreshes++; };
  a.routes.set('/api/overview', {state:'unreadable',provenance:null});
  await api.jget('/api/overview'); await api.jget('/api/overview');
  assert.equal(refreshes,0); facade.close();
});

test('malformed projection is scoped to its source and cannot hide the other host', async () => {
  const { api, a } = await pair(); a.routes.set('/api/channel?limit=120', ok({threads:null}));
  const result = await api.jget('/api/channel?limit=120');
  assert.equal(result.state,'ok'); assert.equal(result.data.coverage.reachable,1);
  assert.equal(result.data.threads[0].work_item_id,'b::'+wi);
});

test('a source lost after its read completes cannot paint while the other host read is held', async () => {
  const { api, a, b } = await pair(); const held = deferred();
  b.routes.set('/api/channel?limit=120', held.promise);
  const reading = api.jget('/api/channel?limit=120');
  await new Promise(r => setImmediate(r));
  a.setStatus('sign_in_required'); await a.reader.start();
  held.resolve(ok({threads:[],lineage:{unresolved_threads:0}}));
  const result = await reading;
  assert.equal(result.state,'ok'); assert.equal(result.data.coverage.reachable,1);
  assert.equal(result.data.threads.length,0);
  assert.equal(result.data.sources[0].state,'denied');
});


function roster(alias, uid = fleet) {
  return ok({fleets:[{alias,uid,bots:1,provisional:0}],host:{rows:1,daemon_serving:true},totals:{fleets:1,bots:1,provisional:0,working:0,attention:0,overdue:0,live_poll:'ok',recorder_gaps:[]}});
}
async function appHarness(api) {
  const {runInNewContext}=await import('node:vm');
  const app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  const paints=[], timers=[], callbacks=[], overviewPaints=[], summaries=[], nodes=new Map();
  let now=Date.now();
  const c={interactionApi:api,activityRecovery:null,directConversation:null,agentDirectoryVisible:()=>false,resetAgentPresence(){},clearTaskHistory(){},acceptTaskPoll(v){c.renderTasks(v);return v;},Date:class extends Date {static now(){return now;}},esc:value=>String(value),
    $:id=>{if(!nodes.has(id))nodes.set(id,{innerHTML:''});return nodes.get(id);},
    fleets:[],fleetsSeen:false,currentFleet:null,loadPick:()=> 'all',jget:api.jget,hiddenTeams,showHiddenTeams:false,
    syncWorkRoom:()=>false,workLoop:{update(){},updateChannel(){}},setTimeout:(cb,ms)=>{timers.push(ms);callbacks.push({cb,ms});return timers.length;},clearTimeout(){},
    renderChannel:v=>paints.push(v),renderTasks:v=>paints.push(v),renderFleet(){},renderSummary:v=>summaries.push(v),renderHeader(){},renderHostFacts(){},renderFleetTabs(){},renderOverview:v=>overviewPaints.push(v)};
  runInNewContext(app.slice(app.indexOf('function adoptFleets('),app.indexOf('function renderFleetTabs()')),c);
  runInNewContext(app.slice(app.indexOf('function applyFleetVisibility('),app.indexOf('// ONE pick path')),c);
  Object.assign(c,{createEventSource:api.createEventSource,pushDebugRow(){}});
  runInNewContext(app.slice(app.indexOf('let refreshTimer = null;'),app.indexOf('$("debug-toggle")')),c);
  const settle=async()=>{await new Promise(r=>setImmediate(r));await new Promise(r=>setImmediate(r));};
  return {app,c,paints,timers,callbacks,overviewPaints,summaries,nodes,settle,
    advance:ms=>{now+=ms;},
    async refresh(){now+=60000;await c.refreshBoards();await settle();}};
}
test('fast board panels paint independently and accepted channel task links open before paired tasks settle',async()=>{
  const {runInNewContext}=await import('node:vm');
  const {conversationTaskLink}=await import('../claudlobby/plane/ui/work-loop.js');
  const controller=await readFile(new URL('../claudlobby/plane/ui/work-loop.js',import.meta.url),'utf8');
  for (const heldPanel of ['channel','tasks']) {
    const {api}=await pair(),held=deferred(),updates=[];
    const h=await appHarness({...api,jget:(url,progress)=>url.startsWith('/api/'+heldPanel)?held.promise:api.jget(url,progress)});
    h.c.fleetsSeen=true;h.c.currentFleet='all';h.c.workLoop.update=(...values)=>updates.push(values);
    const opening={channel:null,readsPaused:false,compositionEpoch:0,conversationTaskLink,
      selected:null,opener:null,openerIdentity:null,detail:()=>{opening.opened=true;},dialog:{showModal(){}},$:()=>({focus(){}})};
    h.c.workLoop.updateChannel=value=>{opening.channel=value;};
    const reading=h.c.refreshBoards();await h.settle();
    assert.equal(h.paints.length,1,'the unheld panel renders independently');
    assert.ok(h.summaries.length>0,'recording status renders independently too');
    assert.equal(updates.length,0,'partial panels do not change paired action state');
    if (heldPanel==='tasks') {
      const thread=opening.channel.data.threads[0],link=thread.task_link;
      const button={dataset:{taskOpen:link.task_id,taskFleet:link.fleet,taskHost:link.host_uid,
        taskFleetUid:link.fleet_uid,taskThread:thread.key}};
      runInNewContext(controller.slice(controller.indexOf('  function openTask('),controller.indexOf('  document.getElementById("rail-right")')),opening);
      opening.openTask({target:{closest:()=>button}},true);
      assert.equal(opening.opened,true,'the actual task-link handler uses the newly painted channel');
      assert.equal(opening.selected.id,link.task_id);assert.equal(opening.selected.hostUid,link.host_uid);
    }
    held.resolve(heldPanel==='channel'?ok({threads:[],lineage:{unresolved_threads:0}}):ok({tasks:[],issues:[],issue_count:0,attention_count:0}));
    await reading;
    assert.equal(h.paints.length,2);assert.equal(updates.length,1);
    api.dispose();
  }
});

test('initial discovery paints the healthy source before a held peer and fences late progress after pause',async()=>{
  const {api,a,b}=await pair(),held=deferred();
  b.routes.set('/api/fleets',held.promise);
  const h=await appHarness(api);h.c.currentFleet='all';
  let shown;const firstPaint=new Promise(resolve=>{shown=resolve;});
  const paint=h.c.renderTasks;h.c.renderTasks=value=>{paint(value);shown();};
  const reading=h.c.refreshBoards();
  await firstPaint;await h.settle();
  assert.ok(h.paints.length>0,'first usable source reaches the board while peer discovery is held');
  const before=h.paints.length;
  h.c.sessionPaused=true;h.c.sessionEpoch++;
  held.resolve(ok({fleets:[{alias:'team',uid:fleet}],default:'team'}));
  await reading;await h.settle();
  assert.equal(h.paints.length,before,'late discovery and read progress cannot repaint a paused session');
  api.dispose();a.reader.dispose();b.reader.dispose();
});

test('visible directory coalesces identity pushes but refreshes presence only once a minute',async()=>{
  const {api,a,b}=await pair(),h=await appHarness(api),directory=[];
  for(const item of [a,b]) {
    item.routes.set('/api/identities',ok({identities:[]}));
    item.routes.set('/api/presence',ok({bots:[],sampler_available:false}));
  }
  Object.assign(h.c,{document:{visibilityState:'visible'},currentView:'grid',agentPresence:null,agentPresenceDue:0,
    agentDirectoryVisible(){return this.currentView==='grid';},
    renderAgentDirectory:(identities,presence)=>directory.push({identities,presence}),renderState(){}});
  // The page's real invalidator must discard its cache on source/room loss.
  const app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  const {runInNewContext}=await import('node:vm');
  runInNewContext(app.slice(app.indexOf('function resetAgentPresence()'),app.indexOf('function agentDirectoryCard(')),h.c);
  h.c.agentDirectoryVisible=()=>h.c.currentView==='grid';h.c.fleetsSeen=true;
  await h.c.refreshBoards();h.c.openStream();
  assert.equal(a.calls.filter(x=>x.url==='/api/presence').length,1);
  for(let i=0;i<4;i++)a.streams[0].onmessage({data:JSON.stringify({rows:[{family:'metric',ingest_seq:i}]})});
  const refresh=h.callbacks.filter(x=>x.ms===400);assert.equal(refresh.length,1);
  refresh[0].cb();await h.settle();
  assert.equal(a.calls.filter(x=>x.url==='/api/presence').length,1);
  assert.equal(directory.length,2);
  assert.ok(a.calls.every(x=>!['/api/tasks','/api/overview','/api/summary','/api/grid'].includes(x.url)));
  h.advance(60000);await h.c.refreshBoards();
  assert.equal(a.calls.filter(x=>x.url==='/api/presence').length,2);
  const presence=h.c.agentPresence,due=h.c.agentPresenceDue;
  a.streams[0].onopen({});assert.equal(h.c.agentPresence,presence);assert.equal(h.c.agentPresenceDue,due);
  h.c.currentView='channel';await h.c.refreshBoards();await h.settle();
  assert.equal(a.calls.filter(x=>x.url==='/api/presence').length,2,'Activity never requests presence');
  h.c.currentView='grid';h.c.agentPresence=null;h.c.agentPresenceDue=h.c.Date.now()+60000;
  h.c.document.visibilityState='hidden';const calls=a.calls.length;await h.c.refreshBoards();assert.equal(a.calls.length,calls);
  h.c.document.visibilityState='visible';await h.c.refreshBoards();
  assert.equal(a.calls.filter(x=>x.url==='/api/presence').length,3,'missing cache is retried immediately on visible return');
  api.dispose();a.reader.dispose();b.reader.dispose();
});
test('zero-readable first fleet discovery stays eligible after admission without waiting for overview',async()=>{
  const a=await source('a','a'),b=await source('b','b');
  for(const item of [a,b]) { item.setStatus('sign_in_required');await item.reader.start(); }
  const api=createTwoSourceReadTransport({sources:[a,b]}),h=await appHarness(api);h.c.openStream();
  await h.refresh();assert.equal(h.c.fleetsSeen,false);assert.equal(h.c.fleets.length,0);
  const held=deferred();a.routes.set('/api/overview',held.promise);
  a.setStatus('ready');await a.reader.start();await h.refresh();
  assert.equal(a.calls.filter(c=>c.url==='/api/fleets').length,1);
  assert.equal(h.c.fleetsSeen,true);assert.deepEqual(Array.from(h.c.fleets,f=>f.alias),['a / team']);
  held.resolve(roster('team'));await h.settle();api.dispose();
});
for(const fallback of [false,true]) test(`first overview room discovery paints its own response (fallback: ${fallback})`,async()=>{
  const a=await source('a','a'),b=await source('b','b');
  if(fallback)b.routes.set('/api/overview',{state:'unreadable',provenance:null});
  const api=createTwoSourceReadTransport({sources:[a,b]}),h=await appHarness(api);
  h.c.fleetsSeen=true;h.c.openStream();
  await h.c.refreshOverview();await h.settle();
  assert.equal(h.overviewPaints.at(-1).state,'ok');
  assert.match(h.nodes.get('overview').innerHTML,/Computer summaries are separate snapshots\. Available summaries refresh about once a minute/);
  assert.deepEqual(Array.from(h.c.fleets,f=>f.alias),['a / team','b / team']);
  assert.equal(h.overviewPaints.at(-1).data.coverage.reachable,fallback?1:2);
  assert.ok(h.callbacks.some(t=>t.ms===400),'routing discovery still coalesces a board refresh');
  api.dispose();
});
for(const painted of [false,true]) test(`actual source loss still retires a held overview after routing discovery (peer partial painted first: ${painted})`,async t=>{
  const {api,a,b}=await pair(),h=await appHarness(api);h.c.fleetsSeen=true;h.c.openStream();
  t.mock.timers.enable({apis:['setTimeout']}); // The adapter's partial paint runs on a real timer; this test chooses when it fires.
  const held=deferred();a.routes.set('/api/overview',held.promise);
  const reading=h.c.refreshOverview();await h.settle();
  if(painted){
    t.mock.timers.tick(1);
    assert.equal(h.overviewPaints.at(-1).state,'ok','a live peer paints before its held source');
    assert.deepEqual(h.overviewPaints.at(-1).data.sources.map(s=>s.state),['checking','ok']);
  }
  const atLoss=h.overviewPaints.length;
  b.setStatus('sign_in_required');await b.reader.start();
  if(!painted)t.mock.timers.tick(1);
  held.resolve(roster('team'));await reading;await h.settle();
  assert.equal(h.overviewPaints.at(-1).state,'unavailable');
  assert.ok(h.overviewPaints.slice(atLoss).every(v=>v.state!=='ok'),'old private response cannot repaint after real access loss');
  api.dispose();
});
for(const retirement of ['replacement','removal']) test(`All teams board cannot repaint retired room tasks after ${retirement}`,async()=>{
  const {api,a,b}=await pair();let tasksReturned=false;
  const h=await appHarness({...api,jget:async path=>{const value=await api.jget(path);if(path==='/api/tasks')tasksReturned=true;return value;}});
  h.c.fleetsSeen=true;h.c.currentFleet='all';h.c.openStream();
  a.routes.set('/api/tasks',ok({tasks:[{task_id:wi,fleet:'team',fleet_uid:fleet,title:'old room task'}],issues:[],attention_count:0}));
  const held=deferred();for(const item of [a,b])item.routes.set('/api/channel?limit=120',held.promise);
  const board=h.c.refreshBoards();await h.settle();
  assert.equal(tasksReturned,true,'old task leg finishes while channel keeps the batch pending');
  assert.equal(h.paints.length,1,'the accepted task panel paints before retirement');
  assert.equal(h.paints[0].data.tasks[0].title,'old room task');
  const beforeRetirement=h.paints.slice();
  const next=roster('team','fleet_'+'9'.repeat(32));if(retirement==='removal')next.data.fleets=[];
  a.routes.set('/api/overview',next);h.advance(60000);await h.c.refreshOverview();await h.settle();
  assert.equal(h.overviewPaints.at(-1).state,'ok','new canonical overview survives its own routing retirement');
  assert.notEqual(h.c.fleets.find(f=>f.alias==='a / team')?.uid,'a::'+fleet);
  assert.deepEqual(h.paints,beforeRetirement,'retirement cannot repaint the old board');
  held.resolve(ok({threads:[],lineage:{unresolved_threads:0}}));await board;await h.settle();
  assert.deepEqual(h.paints,beforeRetirement,'held completion cannot add any paint after retirement');
  api.dispose();
});
test('real app overview-only refresh admits new teams, retains unavailable selection, and routes renamed teams',async()=>{
  const a=await source('a','a'), b=await source('b','b');
  a.setStatus('sign_in_required');await a.reader.start();
  const api=createTwoSourceReadTransport({sources:[a,b]}),h=await appHarness(api);
  await h.refresh();
  a.setStatus('ready');await a.reader.start();
  await h.refresh();
  assert.deepEqual(Array.from(h.c.fleets,f=>f.alias),['a / team','b / team']);
  h.c.currentFleet='a / team';await h.refresh();
  assert.equal(h.paints.at(-2).state,'ok');
  assert.equal(a.calls.filter(c=>c.url==='/api/fleets').length,0);
  assert.equal(b.calls.filter(c=>c.url==='/api/fleets').length,1);
  a.setStatus('sign_in_required');await a.reader.start();
  await h.refresh();
  assert.equal(h.c.currentFleet,'a / team');
  assert.equal(h.c.fleets[0].source_state,'denied');
  const partial=await api.jget('/api/overview');
  assert.equal(partial.data.fleets.length,1);assert.equal(partial.data.totals.bots,1);
  a.setStatus('ready');await a.reader.start();
  a.routes.set('/api/overview',roster('renamed'));
  a.routes.set('/api/channel?limit=120&fleet=renamed',a.routes.get('/api/channel?limit=120'));
  await h.refresh();
  assert.equal((await api.jget('/api/channel?limit=120&fleet=a%20%2F%20renamed')).state,'ok');
  assert.equal((await api.jget('/api/channel?limit=120&fleet=a%20%2F%20team')).state,'unknown');
  api.dispose();
});
test('newer overview roster fences old roster publication and held detail ownership',async()=>{
  const {api,a}=await pair(),old=deferred(),detail=deferred();
  a.routes.set('/api/fleets',old.promise);
  const pending=api.jget('/api/fleets');
  a.routes.set(`/api/tasks/${wi}?fleet=team`,detail.promise);
  const reading=api.jget(`/api/tasks/${encodeURIComponent('a::'+wi)}?fleet=a%20%2F%20team`);
  await new Promise(r=>setImmediate(r));
  a.routes.set('/api/overview',roster('renamed'));await api.jget('/api/overview');
  old.resolve(ok({fleets:[{alias:'team',uid:fleet}],default:'team'}));await pending;
  detail.resolve(ok({task:{task_id:wi,fleet:'team',fleet_uid:fleet,body:'old'}}));
  assert.notEqual((await reading).state,'ok');
  assert.equal((await api.jget('/api/tasks?fleet=a%20%2F%20team')).state,'unknown');
  api.dispose();
});
test('interleaved endpoint failures stay local while app paints healthy peer without coverage refresh loops',async()=>{
  const {api,a}=await pair(),facade=api.createEventSource('/api/stream');let refreshes=0;
  facade.onmessage=()=>refreshes++;
  a.routes.set('/api/tasks',{state:'unreadable',provenance:null});
  const h=await appHarness(api);h.c.fleetsSeen=true;h.c.currentFleet='all';
  for(let i=0;i<3;i++)await h.refresh();
  assert.equal(refreshes,0);
  assert.equal(h.paints.length,6);
  assert.ok(h.paints.every(v=>v.state==='ok'));
  assert.equal(h.paints.at(-1).data.coverage.reachable,1);
  assert.equal((await api.jget('/api/channel?limit=120')).data.coverage.reachable,2);
  facade.close();api.dispose();
});
test('slow overview does not block activity and stream traffic respects its minute cadence',async()=>{
  const {api,a,b}=await pair(),h=await appHarness(api);
  h.c.fleetsSeen=true;h.c.currentFleet='all';h.c.openStream();
  const held=deferred();
  for(const source of [a,b])source.routes.set('/api/overview',held.promise);
  await h.c.refreshBoards();await h.settle();
  assert.equal(h.paints.length,2,'activity and tasks paint while overview remains unresolved');
  let fired=0;
  for(let i=0;i<4;i++) {
    a.streams[0].onmessage({data:JSON.stringify({rows:[{family:'metric',ingest_seq:i}]})});
    const timers=h.callbacks.filter(x=>x.ms===400);
    if(timers.length>fired)timers[fired++].cb();
    await h.settle();
  }
  assert.equal(a.calls.filter(c=>c.url==='/api/overview').length,1);
  assert.equal(h.paints.length,10,'ordinary activity keeps painting independently');
  held.resolve(roster('team'));await h.settle();
  assert.equal(h.overviewPaints.at(-1).state,'ok');
  assert.match(h.nodes.get('overview').innerHTML,/Computer summaries are separate snapshots\. Available summaries refresh about once a minute/);
  h.advance(59999);await h.c.refreshBoards();await h.settle();
  assert.equal(a.calls.filter(c=>c.url==='/api/overview').length,1);
  h.advance(1);await h.c.refreshBoards();await h.settle();
  assert.equal(a.calls.filter(c=>c.url==='/api/overview').length,2);
  api.dispose();
});
async function roomSwitchHarness(api) {
  const h = await appHarness(api);
  const {runInNewContext} = await import('node:vm');
  const {app} = h;
  Object.assign(h.c, {closeEquipment(){}, savePick(){}, currentView:'overview', $:()=>({hidden:true})});
  runInNewContext(app.slice(app.indexOf('function pickFleet('), app.indexOf('let agentPresence =')), h.c);
  h.c.fleetsSeen = true;
  h.c.currentFleet = 'all';
  return h;
}

test('fleet selection immediately retires the held board before the queued new-room refresh',async()=>{
  const {api,a,b}=await pair(), h=await roomSwitchHarness(api);
  const held=deferred();for(const source of [a,b])source.routes.set('/api/channel?limit=120',held.promise);
  const reading=h.c.refreshBoards();await new Promise(r=>setImmediate(r));
  assert.equal(h.paints.length,1,'the available task panel paints before selection changes');
  const beforeRetirement=h.paints.slice();
  h.c.pickFleet('a / team');
  assert.deepEqual(h.paints,beforeRetirement,'changing selection cannot repaint the prior board');
  held.resolve(ok({threads:[],lineage:{unresolved_threads:0}}));await reading;await new Promise(r=>setImmediate(r));
  assert.deepEqual(h.paints,beforeRetirement,'the old room cannot paint after the selected room changed');
  assert.equal(a.calls.filter(c=>c.url==='/api/overview').length,1,'new room waits for the active batch');
  const trailing=h.callbacks.filter(x=>x.ms===400).at(-1);assert.ok(trailing);
  trailing.cb();await new Promise(r=>setImmediate(r));await new Promise(r=>setImmediate(r));
  assert.ok(a.calls.some(c=>c.url==='/api/channel?limit=120&fleet=team'));
  assert.ok(a.calls.some(c=>c.url==='/api/tasks?fleet=team'));
  assert.equal(h.paints.length,beforeRetirement.length+2,'only the queued new-room panels add paints');
  api.dispose();
});

test('a fleet pick drops the final reply from a partial task read', {timeout: 3000}, async () => {
  const {api, a, b} = await pair(), h = await roomSwitchHarness(api);
  const held = deferred(), partial = deferred(), calls = [];
  const ready = ok({tasks:[{task_id:wi, fleet:'team', title:'Ready task'}]});
  a.routes.set('/api/tasks', ready);
  a.routes.set('/api/tasks?fleet=team', ready);
  b.routes.set('/api/tasks', held.promise);
  h.c.acceptTaskPoll = (env, settled) => {
    calls.push(env);
    if (!settled) partial.resolve();
    return env;
  };
  const reading = h.c.refreshBoards();
  await partial.promise;
  const [first] = calls;
  assert.equal(first.data.sources.find(s => s.key === 'b').state, 'checking');
  h.c.pickFleet('a / team');
  held.resolve(ok({tasks:[{task_id:wi, fleet:'team', title:'Retired task'}]}));
  await reading;
  assert.deepEqual(calls, [first], 'the old room cannot paint its final reply');
  h.callbacks.filter(x => x.ms === 400).at(-1).cb();
  await h.settle();
  assert.notEqual(calls.at(-1), first);
  assert.deepEqual(Array.from(calls.at(-1).data.tasks, task => task.task_id), ['a::' + wi]);
  api.dispose();
});

test('disconnect retires held overview and fast summary before either can repaint',async()=>{
  const {api}=await pair(),overview=deferred(),summary=deferred();
  const h=await appHarness({...api,jget:path=>path==='/api/overview'?overview.promise:path==='/api/summary'?summary.promise:api.jget(path)});
  h.c.fleetsSeen=true;h.c.currentFleet='all';
  const reading=h.c.refreshBoards();await h.settle();
  assert.equal(h.paints.length,2,'available activity and tasks paint before pause');
  const beforePause=h.paints.slice();
  const {runInNewContext}=await import('node:vm');
  const app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  const pause=app.match(/onPause\(\) \{([\s\S]*?)\n\s*\},\n\s*onResume/)[1];
  Object.assign(h.c,{trustGen:0,searchTimer:null,workRoom:undefined});h.c.workLoop.pause=()=>{};
  runInNewContext(`function pause(){${pause}};pause()`,h.c);
  assert.equal(h.overviewPaints.at(-1).state,'unavailable');
  assert.deepEqual(h.paints,beforePause,'pause cannot repaint the old board');
  overview.resolve(roster('team'));summary.resolve(ok({daemon_serving:true}));
  await reading;await h.settle();
  assert.equal(h.overviewPaints.length,1,'late success cannot overwrite paused summary');
  assert.equal(h.summaries.length,0,'late recording status cannot overwrite paused status');
  assert.deepEqual(h.paints,beforePause,'held reads cannot add paints after pause');
  assert.equal(h.nodes.get('beat-label').textContent,'session access paused');
  api.dispose();
});
test('source coverage change retires a completed held overview and selection updates without another read',async()=>{
  const {api,a}=await pair(),held=deferred();let hold=true;
  const h=await appHarness({...api,jget:async path=>{const value=await api.jget(path);if(path==='/api/overview'&&hold){hold=false;await held.promise;}return value;}});
  h.c.fleetsSeen=true;h.c.currentFleet='all';h.c.openStream();
  await h.c.refreshBoards();await h.settle();
  a.setStatus('sign_in_required');await a.reader.start();
  assert.equal(h.overviewPaints.at(-1).state,'ok');
  assert.deepEqual(Array.from(h.overviewPaints.at(-1).data.fleets,f=>f.alias),['b / team']);
  const before=h.overviewPaints.length;held.resolve();await h.settle();
  assert.equal(h.overviewPaints.length,before,'pre-disconnect aggregate cannot repaint Connected');
  const {runInNewContext}=await import('node:vm');
  const app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  const highlighted=new Map(),cards=['a / team','b / team'].map(fleet=>({dataset:{fleet},classList:{toggle:(name,on)=>highlighted.set(fleet,on)}}));
  Object.assign(h.c,{closeEquipment(){},savePick(){},currentView:'overview',refreshBoards(){},$:id=>id==='overview'?{querySelectorAll:selector=>selector==='.ov-card.ov-team'?cards:[]}:{hidden:true}});
  runInNewContext(app.slice(app.indexOf('function pickFleet('),app.indexOf('const STATUS_DOT')),h.c);
  const reads=a.calls.length;h.c.pickFleet('b / team');
  assert.equal(highlighted.get('b / team'),true);assert.equal(highlighted.get('a / team'),false);
  h.c.pickFleet('a / team');
  assert.equal(highlighted.get('a / team'),true);assert.equal(highlighted.get('b / team'),false);
  assert.equal(a.calls.length,reads,'selection highlight never triggers an expensive read');
  api.dispose();
});
test('board assignment history and last event use the same qualified references as current assignment',async()=>{
  const {api,a}=await pair(),asg='asg_'+'5'.repeat(32),ev='evt_'+'6'.repeat(32);
  a.routes.set('/api/tasks',ok({tasks:[{task_id:wi,fleet:'team',fleet_uid:fleet,current_assignment:{assignment_id:asg},assignment_history:[{assignment_id:asg,assignee_uid:actor,dispatch_message_id:'msg_'+'7'.repeat(32),terminal_event:{event_id:ev,assignment_id:asg,actor_uid:actor}}],last_event:{event_id:ev,assignment_id:asg,actor_uid:actor}}],issues:[],issue_count:0,attention_count:0}));
  const t=(await api.jget('/api/tasks')).data.tasks[0];
  assert.equal(t.assignment_history[0].assignment_id,t.current_assignment.assignment_id);
  assert.equal(t.assignment_history[0].assignee_uid,'a::'+actor);
  assert.equal(t.assignment_history[0].terminal_event.event_id,t.last_event.event_id);
  assert.equal(t.last_event.assignment_id,'a::'+asg);
});
test('canonical paired nudge keeps exact wire body and plain reason after source qualification',async()=>{
  const {api,a}=await pair(),app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  const {runInNewContext}=await import('node:vm');const c={};
  runInNewContext(app.slice(app.indexOf('function nudgeReason('),app.indexOf('function bodyBlock(')),c);
  const reason='Please check <literal>',by='human',asg='asg_'+'5'.repeat(32);
  const body=JSON.stringify({assignment_id:asg,by,kind:'task_nudge',reason,task_id:wi});
  const t={work_item_id:wi,key:wi,task_events:[{event:'nudged',work_item_id:wi,assignment_id:asg,ingest_seq:3,detail:JSON.stringify({by,reason})}],messages:[{msg_id:'msg_'+'4'.repeat(32),work_item_id:wi,assignment_id:asg,emitter:'claudlobby.tasks.v1',message_class:'task_request',command_type:'query',ingest_seq:4,truncated:false,body,tx:[]}]};
  a.routes.set('/api/channel?limit=120',ok({threads:[t]}));
  const projected=(await api.jget('/api/channel?limit=120')).data.threads[0];
  assert.equal(projected.messages[0].body,body);assert.equal(c.nudgeReason(projected.messages[0],projected),reason);
  projected.messages[0].assignment_id='b::'+asg;assert.equal(c.nudgeReason(projected.messages[0],projected),null);
  projected.messages[0].assignment_id='a::'+asg;projected.messages[0].message_class='chat';assert.equal(c.nudgeReason(projected.messages[0],projected),null);
});
test('summary preserves actual per-source recorder down, unknown and quiet evidence',async()=>{
  const {runInNewContext}=await import('node:vm'),app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  const nodes=new Map(['fleet-totals','beat','beat-label'].map(k=>[k,{innerHTML:'',className:'',textContent:''}]));
  const c={$:id=>nodes.get(id),esc:String,ago:()=> 'now',aggregateFleetStatusCopy,interactionApi:{dispose(){}},stateBlock:()=>''};
  runInNewContext(app.slice(app.indexOf('function renderHeader('),app.indexOf('function toggleMessageBody(')),c);
  const a=await source('a','a'),b=await source('b','b'),offline=await source('c','c');
  offline.setStatus('sign_in_required');await offline.reader.start();
  const api=createWorkspaceReadTransport({sources:[a,b,offline]});
  for(const source of [a,b])source.routes.set('/api/summary',{...ok({daemon_serving:source===b}),provenance:{last_ingest_at:new Date().toISOString()}});
  const env=await api.jget('/api/summary');
  c.renderSummary(env);assert.match(nodes.get('beat-label').textContent,/recorder DOWN/);assert.equal(nodes.get('beat').className,'dot warn');
  env.data.sources[0].summary.daemon_serving=null;c.renderSummary(env);assert.match(nodes.get('beat-label').textContent,/recorder unknown/);
  env.data.sources[0].summary.daemon_serving=true;env.data.sources[0].provenance.last_ingest_at='2020-01-01';c.renderSummary(env);assert.match(nodes.get('beat-label').textContent,/quiet/);assert.equal(nodes.get('beat').className,'dot warn');
  const overview=await api.jget('/api/overview');c.renderHeader(overview);
  a.routes.set('/api/summary',{state:'unreadable',provenance:null,remediation:'Recorder status timed out. Retry this read.'});
  const failed=await api.jget('/api/summary');c.renderSummary(failed);
  assert.match(nodes.get('fleet-totals').innerHTML,/Team summaries: 2\/3 readable/);
  assert.match(nodes.get('beat-label').textContent,/Recorder status: 1\/3 readable/);
  assert.match(nodes.get('beat-label').textContent,/a: recorder status unavailable · b: recording/);
  assert.match(nodes.get('beat-label').textContent,/b: recording/);
  assert.match(nodes.get('beat-label').textContent,/c: denied/);
  assert.equal(a.reader.snapshot().state,'ready','a failed recorder read does not remove its connection');
  const held=deferred();a.routes.set('/api/summary',held.promise);
  let accept;const progress=new Promise(resolve=>{accept=resolve;});
  const reading=api.jget('/api/summary',accept);
  const pending=await progress;c.renderSummary(pending);
  assert.match(nodes.get('beat-label').textContent,/Recorder status: 1\/3 readable/);
  assert.match(nodes.get('beat-label').textContent,/a: checking recorder status/);
  assert.doesNotMatch(nodes.get('beat-label').textContent,/a: (?:recording summary|recorder status) unavailable/);
  assert.match(nodes.get('fleet-totals').innerHTML,/Team summaries: 2\/3 readable/);
  held.resolve({...ok({daemon_serving:true}),provenance:{last_ingest_at:new Date().toISOString()}});
  c.renderSummary(await reading);
  assert.match(nodes.get('beat-label').textContent,/Recorder status: 2\/3 readable/);
  assert.match(nodes.get('beat-label').textContent,/a: recording/);
  api.dispose();
});
test('direct-host empty-header wording remains unchanged',async()=>{
  const {runInNewContext}=await import('node:vm'),app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  const node={innerHTML:''},c={$:()=>node,esc:String};
  runInNewContext(app.slice(app.indexOf('function renderHeader('),app.indexOf('function renderHostFacts(')),c);
  c.renderHeader(ok({fleets:[],totals:{fleets:0}}));assert.equal(node.innerHTML,'<span class="dim">no fleet recorded</span>');
});


test('same stream loss after quiet recovery fences a completed leg while its peer is held',async()=>{
  const {api,a,b}=await pair(),stream=api.createEventSource('/api/stream');let refreshes=0;
  stream.onmessage=e=>{if(JSON.parse(e.data).coverage_changed)refreshes++;};
  const loss=()=>a.streams[0].listeners.source({data:JSON.stringify({state:'absent'})});
  loss();assert.equal(refreshes,1);
  // Canonical quiet recovery sends comment pings, not a source:ok event.
  assert.equal((await api.jget('/api/channel?limit=120')).data.coverage.reachable,2);
  const held=deferred();b.routes.set('/api/channel?limit=120',held.promise);
  const read=api.jget('/api/channel?limit=120');await new Promise(r=>setImmediate(r));
  loss();held.resolve(ok({threads:[],lineage:{unresolved_threads:0}}));
  const result=await read;
  assert.equal(result.data.coverage.reachable,1);assert.equal(result.data.threads.length,0);
  assert.equal(refreshes,2);
  assert.equal(result.data.sources[0].state,'absent');
  a.streams[0].listeners.source({data:JSON.stringify({state:'ok'})});
  assert.equal(refreshes,2); // Recovery is not inferred from a fabricated source frame.
  stream.close();api.dispose();
});
test('real renderer refreshes later-admission task links when channel combines before overview ownership',async()=>{
  const a=await source('a','a'),b=await source('b','b');a.setStatus('sign_in_required');await a.reader.start();
  const api=createTwoSourceReadTransport({sources:[a,b]}),h=await appHarness(api);
  await h.refresh();h.c.openStream();h.paints.length=0;
  a.setStatus('ready');await a.reader.start();
  const held=deferred();a.routes.set('/api/overview',held.promise);
  // The actual 400ms coalesced callback starts the five-read app batch.
  h.callbacks.find(x=>x.ms===400).cb();await new Promise(r=>setImmediate(r));
  held.resolve(roster('team'));await new Promise(r=>setImmediate(r));await new Promise(r=>setImmediate(r));
  assert.equal(h.paints.length,2); // Activity is independent; later roster admission refreshes its links.
  const refreshes=h.callbacks.filter(x=>x.ms===400);assert.equal(refreshes.length,2);
  refreshes[1].cb();await new Promise(r=>setImmediate(r));await new Promise(r=>setImmediate(r));
  const channel=h.paints.findLast(v=>v.data?.threads);
  assert.equal(channel.data.threads.find(t=>t.work_item_id==='a::'+wi).task_link.task_id,'a::'+wi);
  assert.equal(a.calls.filter(c=>c.url==='/api/fleets').length,0);
  assert.equal(h.callbacks.filter(x=>x.ms===400).length,2); // Stable roster does not loop.
  api.dispose();
});

test('workspace transport accepts one to eight distinct core-issued handles; old factory stays exactly two',async()=>{
  const a=await source('a','a'),b=await source('b','b');
  for(const sources of [[],Array(9).fill(a),[a,{...b,key:'a'}],[a,{...b,reader:a.reader}],
    [{key:'forged',label:'forged',reader:{snapshot:()=>a.reader.snapshot()}}]])
    assert.throws(()=>createWorkspaceReadTransport({sources}));
  assert.throws(()=>createTwoSourceReadTransport({sources:[a]}),/Exactly two/);
  const api=createWorkspaceReadTransport({sources:[a]});
  assert.deepEqual(Object.keys(api).sort(),['createEventSource','dispose','jget','presentationChanged','retryOverview','roomLabel','routeRoom']);
  assert.notEqual((await api.jget('/api/owner/actions/context')).state,'ok');
  assert.notEqual((await api.jget('/api/owner/actions/send')).state,'ok');
  assert.ok(a.calls.every(c=>!c.opts.method||c.opts.method==='GET'));
  api.dispose();
});

test('actual app supports one ready host, zero-of-one loss and recovery without an empty healthy board',async()=>{
  const a=await source('a','a'),api=createWorkspaceReadTransport({sources:[a]}),h=await appHarness(api);
  await h.refresh();
  let overview=await api.jget('/api/overview');
  assert.deepEqual(overview.data.coverage,{total:1,reachable:1,partial:false});
  assert.deepEqual(Array.from(h.c.fleets,f=>f.alias),['a / team']);
  assert.ok(h.paints.some(v=>v.data?.threads?.[0]?.work_item_id==='a::'+wi));
  a.setStatus('sign_in_required');await a.reader.start();
  await h.refresh();
  overview=await api.jget('/api/overview');
  assert.equal(overview.state,'unavailable');
  assert.deepEqual(overview.data.coverage,{total:1,reachable:0,partial:true});
  assert.match(overview.remediation,/a: .*Open Hosts/);
  assert.equal(h.c.currentFleet,null); // Canonical single-fleet auto selection is unchanged.
  assert.equal(h.c.fleets[0].source_state,'denied');
  assert.ok(h.paints.slice(-2).every(v=>v.state!=='ok'));
  a.setStatus('ready');await a.reader.start();await h.refresh();
  assert.equal((await api.jget('/api/overview')).data.coverage.reachable,1);
  assert.ok(h.paints.slice(-2).every(v=>v.state==='ok'));
  assert.equal(h.c.currentFleet,null); // Canonical single-fleet auto selection is unchanged.
  api.dispose();
});

test('one initially unavailable computer is admitted later by its core controller through real app refresh',async()=>{
  const a=await source('a','a');a.setStatus('sign_in_required');await a.reader.start();
  const api=createWorkspaceReadTransport({sources:[a]}),h=await appHarness(api);
  await h.refresh();
  const unavailable=await api.jget('/api/fleets');
  assert.deepEqual(unavailable.data.coverage,{total:1,reachable:0,partial:true});
  assert.equal(unavailable.data.sources[0].host_uid,null);
  assert.equal(a.calls.filter(c=>c.url==='/api/overview').length,0);
  h.c.openStream();h.paints.length=0;
  a.setStatus('ready');await a.reader.start();
  h.callbacks.find(x=>x.ms===400).cb();
  await new Promise(r=>setImmediate(r));await new Promise(r=>setImmediate(r));
  const refreshes=h.callbacks.filter(x=>x.ms===400);
  assert.equal(refreshes.length,2); // Newly learned roster retires an unlinked paint.
  refreshes[1].cb();
  await new Promise(r=>setImmediate(r));await new Promise(r=>setImmediate(r));
  assert.deepEqual(Array.from(h.c.fleets,f=>f.alias),['a / team']);
  assert.equal((await api.jget('/api/fleets')).data.coverage.partial,false);
  assert.ok(h.paints.some(v=>v.data?.threads?.[0]?.task_link?.host_uid==='a::'+a.host));
  api.dispose();
});

test('one computer routes offboard task and channel with unchanged canonical qualification',async()=>{
  const a=await source('mini','a'),api=createWorkspaceReadTransport({sources:[a]});
  await api.jget('/api/fleets');
  assert.equal((await api.jget('/api/tasks')).data.tasks.length,0);
  const channel=await api.jget('/api/channel?limit=120&fleet=mini%20%2F%20team');
  const link=channel.data.threads[0].task_link;
  assert.equal(link.task_id,'mini::'+wi);assert.equal(link.fleet_uid,'mini::'+fleet);
  const detail=await api.jget(`/api/tasks/${encodeURIComponent(link.task_id)}?fleet=${encodeURIComponent(link.fleet)}`);
  assert.equal(detail.data.task.title,'outside board');assert.equal(detail.data.task.fleet,'mini / team');
  assert.equal(a.calls.filter(c=>c.url.startsWith('/api/tasks/')).length,1);
  assert.equal((await api.jget(`/api/tasks/${wi}?fleet=mini%20%2F%20team`)).state,'invalid');
  api.dispose();
});

test('app recovers canonical teams after Connect while overview stays unavailable, with one fallback per batch',async()=>{
  const a=await source('mini','a');a.setStatus('sign_in_required');await a.reader.start();
  a.routes.set('/api/overview',{state:'unreadable',provenance:null});
  a.routes.set('/api/identities',ok({identities:[{uid:actor,alias:'team/lead',short:'lead',fleet:'team',fleet_uid:fleet}]}));
  const api=createWorkspaceReadTransport({sources:[a]}),reads=[];
  const h=await appHarness({...api,jget:path=>{reads.push(path);return api.jget(path);}});
  const {runInNewContext}=await import('node:vm');
  const app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  Object.assign(h.c,{workRoom:undefined,showLoading(){}});
  const rooms=[];h.c.workLoop.setRoom=room=>rooms.push(room);
  runInNewContext(app.slice(app.indexOf('function syncWorkRoom('),app.indexOf('const ownerSession =')),h.c);
  await h.refresh();
  assert.deepEqual(Array.from(h.c.fleets),[]);
  assert.equal(reads.filter(path=>path==='/api/fleets').length,1,'unadmitted source does not trigger a registry fallback');
  a.setStatus('ready');await a.reader.start();
  const before=a.calls.length;await h.refresh();
  assert.equal(a.calls.slice(before).filter(c=>c.url==='/api/fleets').length,2,'fast initial discovery plus one failed-overview fallback');
  assert.deepEqual(Array.from(h.c.fleets,f=>f.alias),['mini / team']);
  assert.equal(h.c.fleets[0].uid,'mini::'+fleet);
  assert.equal(rooms.at(-1),'mini / team','discovery rebinds the action room through the existing room path');
  assert.deepEqual(api.routeRoom('mini / team'),{key:'mini',fleet:'team'});
  assert.equal(h.callbacks.filter(x=>x.ms===400).length,0,'direct discovery already selected the correct first board room');
  const next=a.calls.length;await h.c.refreshBoards();await h.settle();
  assert.equal(a.calls.slice(next).filter(c=>c.url==='/api/fleets').length,0,'fast refresh does not repeat overview discovery');
  const channel=h.paints.findLast(v=>v.data?.threads);
  assert.equal(channel.data.threads[0].task_link.host_uid,'mini::'+a.host);
  const link=channel.data.threads[0].task_link;
  const detail=await api.jget(`/api/tasks/${encodeURIComponent(link.task_id)}?fleet=${encodeURIComponent(link.fleet)}`);
  assert.equal(detail.data.task.fleet,'mini / team');
  assert.equal((await api.jget(`/api/tasks/${wi}?fleet=mini%20%2F%20team`)).state,'invalid');
  assert.equal(h.callbacks.filter(x=>x.ms===400).length,0,'stable recovered teams do not add a refresh loop');
  api.dispose();
});

test('successful partial empty overview remains authoritative without a stream-driven roster loop',async()=>{
  const a=await source('a','a'),b=await source('b','b');
  b.setStatus('sign_in_required');await b.reader.start();
  const empty=roster('team');empty.data.fleets=[];
  a.routes.set('/api/overview',empty);
  const api=createWorkspaceReadTransport({sources:[a,b]}),reads=[];
  const h=await appHarness({...api,jget:path=>{reads.push(path);return api.jget(path);}});
  h.c.openStream();
  await h.refresh();
  let driven=0;
  while(driven<4) {
    const pending=h.callbacks.filter(x=>x.ms===400)[driven];
    if(!pending)break;
    driven++;pending.cb();
    await new Promise(r=>setImmediate(r));await new Promise(r=>setImmediate(r));
  }
  assert.equal(driven,1,'routing discovery coalesces one refresh without retiring its own batch');
  assert.equal(h.callbacks.filter(x=>x.ms===400).length,1);
  assert.equal(a.calls.filter(c=>c.url==='/api/fleets').length,1,'first registry publication stays usable');
  assert.equal(reads.slice(reads.indexOf('/api/overview')+1).includes('/api/fleets'),false,'healthy empty ownership is not contradicted by a fallback');
  assert.deepEqual(Array.from(h.c.fleets),[]);
  assert.equal(h.paints.length,2,'only the board with current room ownership paints');
  assert.equal(api.routeRoom('a / team'),null);
  assert.equal((await api.jget(`/api/tasks/${encodeURIComponent('a::'+wi)}?fleet=a%20%2F%20team`)).state,'unknown');
  assert.equal(api.routeRoom('b / team'),null);
  assert.equal(b.calls.filter(c=>c.url==='/api/fleets').length,0);
  api.dispose();
});

test('held discovery fallback cannot paint or adopt teams after its app generation retires',async()=>{
  const a=await source('mini','a');a.setStatus('sign_in_required');await a.reader.start();
  const api=createWorkspaceReadTransport({sources:[a]}),h=await appHarness(api);
  await h.refresh();h.paints.length=0;
  a.setStatus('ready');await a.reader.start();
  a.routes.set('/api/overview',{state:'unreadable',provenance:null});
  const held=deferred();a.routes.set('/api/fleets',held.promise);
  h.advance(60000);const reading=h.c.refreshBoards();await new Promise(r=>setImmediate(r));
  assert.equal(a.calls.filter(c=>c.url==='/api/fleets').length,1);
  const {runInNewContext}=await import('node:vm');runInNewContext('++generation; invalidateOverview()',h.c);h.paints.length=0;
  held.resolve(ok({fleets:[{alias:'team',uid:fleet,bots:1,provisional:0}],default:'team'}));
  await reading;await h.settle();
  assert.deepEqual(Array.from(h.c.fleets),[]);
  assert.equal(h.paints.length,0);
  assert.equal(h.callbacks.filter(x=>x.ms===400).length,0);
  api.dispose();
});

test('failed overview leg discovers teams while healthy empty peer stays authoritative and streaming settles',async()=>{
  const a=await source('a','a'),b=await source('b','b');
  const empty=roster('team');empty.data.fleets=[];
  a.routes.set('/api/overview',empty);
  b.routes.set('/api/overview',{state:'unreadable',provenance:null});
  const api=createWorkspaceReadTransport({sources:[a,b]}),h=await appHarness(api);
  h.c.openStream();await h.refresh();
  let driven=0;
  while(driven<4) {
    const pending=h.callbacks.filter(x=>x.ms===400)[driven];
    if(!pending)break;
    driven++;pending.cb();
    await new Promise(r=>setImmediate(r));await new Promise(r=>setImmediate(r));
  }
  assert.equal(driven,1);assert.equal(h.callbacks.filter(x=>x.ms===400).length,1);
  assert.equal(h.paints.length,2,'room retirement fences the already pending board');
  assert.deepEqual(Array.from(h.c.fleets,f=>f.alias),['b / team']);
  assert.equal(api.routeRoom('a / team'),null);
  assert.deepEqual(api.routeRoom('b / team'),{key:'b',fleet:'team'});
  assert.equal(a.calls.filter(c=>c.url==='/api/fleets').length,1,'healthy source only receives initial discovery, never overview fallback');
  assert.equal(b.calls.filter(c=>c.url==='/api/fleets').length,2,'failed source receives initial discovery plus one fallback per overview batch');
  const overview=await api.jget('/api/overview');
  assert.equal(overview.data.coverage.partial,true);
  assert.equal(overview.data.sources[1].state,'unreadable');
  assert.equal(overview.data.sources[1].host,null);
  assert.equal(overview.data.fleet_choices[0].source_state,'unreadable');
  assert.equal((await api.jget(`/api/tasks/${encodeURIComponent('b::'+wi)}?fleet=b%20%2F%20team`)).state,'ok');
  api.dispose();
});

test('held overview fallback rechecks peer admission and cannot supersede a newer registry ticket',async()=>{
  const {api,a,b}=await pair();
  b.routes.set('/api/overview',{state:'unreadable',provenance:null});
  const held=deferred();b.routes.set('/api/fleets',held.promise);
  const reading=api.jget('/api/overview');await new Promise(r=>setImmediate(r));
  a.setStatus('sign_in_required');await a.reader.start();
  b.routes.set('/api/fleets',ok({fleets:[{alias:'renamed',uid:fleet,bots:1}],default:'renamed'}));
  await api.jget('/api/fleets');
  held.resolve(ok({fleets:[{alias:'team',uid:fleet,bots:1}],default:'team'}));
  const overview=await reading;
  assert.equal(overview.state,'unavailable');
  assert.equal(overview.data.coverage.reachable,0);
  assert.equal(overview.data.sources[0].state,'denied');
  assert.equal(overview.data.sources[0].host,null);
  assert.equal(overview.data.totals.bots,0);
  assert.equal(api.routeRoom('b / team'),null);
  assert.deepEqual(api.routeRoom('b / renamed'),{key:'b',fleet:'renamed'});
  api.dispose();
});

test('one computer owns one read stream and disposal stops its child and subscriptions',async()=>{
  const a=await source('a','a'),api=createWorkspaceReadTransport({sources:[a]});
  const stream=api.createEventSource('/api/stream'),events=[];
  stream.onmessage=e=>events.push(JSON.parse(e.data));
  assert.equal(a.streams.length,1);
  a.streams[0].onmessage({data:JSON.stringify({cursor:7,rows:[{ingest_seq:7}]})});
  assert.equal(events[0].source,'a');assert.equal(events[0].cursor,7);
  api.dispose();assert.equal(a.streams[0].closed,true);
  const count=events.length;
  a.setStatus('sign_in_required');await a.reader.start();
  a.streams[0].onmessage({data:JSON.stringify({cursor:8,rows:[{ingest_seq:8}]})});
  assert.equal(events.length,count);
  assert.equal((await api.jget('/api/overview')).state,'invalid');
});

test('held old one-source detail cannot paint private bytes after disposal or contaminate a new two-source app',async()=>{
  const a=await source('a','a'),old=createWorkspaceReadTransport({sources:[a]});await old.jget('/api/fleets');
  const hold=deferred();a.routes.set(`/api/tasks/${wi}?fleet=team`,hold.promise);
  const pending=old.jget(`/api/tasks/${encodeURIComponent('a::'+wi)}?fleet=a%20%2F%20team`);
  await new Promise(r=>setImmediate(r));old.dispose();
  const b=await source('b','b'),fresh=createWorkspaceReadTransport({sources:[a,b]}),h=await appHarness(fresh);
  await h.refresh();
  hold.resolve(ok({task:{task_id:wi,fleet:'team',fleet_uid:fleet,body:'stale private body'}}));
  const result=await pending;
  assert.notEqual(result.state,'ok');assert.equal(result.data,undefined);
  assert.ok(h.paints.every(v=>!JSON.stringify(v).includes('stale private body')));
  assert.equal((await fresh.jget('/api/overview')).data.coverage.total,2);
  fresh.dispose();
});

// Deploying the unchanged graph below a release path must never load the
// public demo's root adapter, or create a second owner-handle module instance.
test('canonical module graph stays inside its release directory', async () => {
  const files = ['app.js', 'panel-state.js', 'bot-text.js', 'api-client.js', 'browser-owner-transport.js', 'work-loop.js', 'permission-panel.js', 'mission-form.js',
    'action-state.js', 'connected-actions.js', 'owner-api-client.js', 'two-source-read.js', 'connected-read-client.js', 'connected-workspace.js', 'workspace-enrollment.js', 'workspace-display.js', 'phone-layout.js', 'guided-setup.js', 'claude-signin.js', 'start-record.js', 'workspace-parts.js', 'team-chart.js', 'team-start.js', 'team-projects.js', 'team-bots.js'];
  files.push('message-sends.js', 'decision-facts.js');
  for (const prefix of ['https://plane.example.test/', 'https://plane.example.test/connected-assets/release/']) {
    for (const name of files) {
      const source = await readFile(new URL('../claudlobby/plane/ui/' + name, import.meta.url), 'utf8');
      for (const [, specifier] of source.matchAll(/^import .*? from ["']([^"']+)["'];/gm)) {
        const target = new URL(specifier, prefix + name);
        assert.ok(target.href.startsWith(prefix), `${name} escapes its release`);
        assert.ok(files.includes(target.href.slice(prefix.length)));
        assert.ok(specifier.startsWith('./'));
      }
    }
  }
});

test('overview details survive refresh by team UID while explicit buttons retain exact routing identity',async()=>{
  const {runInNewContext}=await import('node:vm'),app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  const key='c-abcdefghijklmnopqrstuvwxy / team',nodes=new Map(['overview','fleet-tabs'].map(k=>[k,{innerHTML:'',querySelectorAll:()=>[]}]));
  const fleet={uid:'a::'+('fleet_'+'1'.repeat(32)),alias:key,display_label:'Computer 1 / <team>',bots:1,presence:{counts:{},live_poll:'ok'}},context={hiddenTeams,setTeamHidden,fleetStatusCopy,connectionLabel,showHiddenTeams:false,$:id=>nodes.get(id),fleets:[fleet,{alias:'other'}],currentFleet:key,interactionApi:{dispose(){}},esc:v=>String(v??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;'),ago:()=>'',stateBlock:()=>''};
  runInNewContext(app.slice(app.indexOf('function renderHeader('),app.indexOf('function toggleMessageBody(')),context);
  context.renderOverview(ok({fleets:[fleet],sources:[]}));
  runInNewContext(app.slice(app.indexOf('function renderFleetTabs()'),app.indexOf('// ONE pick path')),context);context.renderFleetTabs();
  for(const node of nodes.values()){
    assert.match(node.innerHTML,/Computer 1 \/ &lt;team&gt;/);assert.ok(node.innerHTML.includes(`data-fleet="${key}"`));
    assert.ok(!node.innerHTML.includes('>'+key));assert.doesNotMatch(node.innerHTML,/<team>/);
  }
  const overview=nodes.get('overview'),details={dataset:{teamDetails:fleet.uid},open:true};
  assert.match(overview.innerHTML,/<button[^>]*data-overview-fleet=/);
  assert.doesNotMatch(overview.innerHTML,/role="button"|tabindex=/);
  assert.ok(overview.innerHTML.indexOf('ov-status-counts')<overview.innerHTML.indexOf('<details'));
  assert.ok(overview.innerHTML.indexOf('recorded bot')>overview.innerHTML.indexOf('<summary>Team details'));
  overview.querySelectorAll=()=>[details];
  context.renderOverview(ok({fleets:[{...fleet,alias:'renamed team'}],sources:[]}));
  assert.ok(overview.innerHTML.includes(`data-team-details="${fleet.uid}" open`));
  overview.querySelectorAll=()=>[];
  context.renderOverview(ok({fleets:[{...fleet,uid:'b::'+('fleet_'+'1'.repeat(32))}],sources:[]}));
  assert.doesNotMatch(overview.innerHTML,/<details[^>]* open/,'another source cannot inherit disclosure state');
  overview.querySelectorAll=()=>[details];details.open=false;
  context.renderOverview(ok({fleets:[fleet],sources:[]}));
  assert.doesNotMatch(overview.innerHTML,/<details[^>]* open/);
  const handlers=new Map(),picks=[];
  overview.addEventListener=(name,handler)=>handlers.set(name,handler);context.pickFleet=key=>picks.push(key);
  runInNewContext(app.slice(app.indexOf('$("overview").addEventListener("click"'),app.indexOf('// Debug rail:')),context);
  handlers.get('click')({target:{closest:selector=>selector==='[data-overview-fleet]'?{dataset:{overviewFleet:key}}:null}});
  handlers.get('click')({target:{closest:()=>null}}); // Native summary toggle never selects a team.
  assert.deepEqual(picks,[key]);assert.equal(handlers.has('keydown'),false);
});

test('recorded actors are separate from sampled running, stopped and unconfirmed states',()=>{
  const fleet={bots:14,provisional:1,presence:{live_poll:'ok',counts:{working:3,idle:2,down:7,stale:1,unknown:1,sampling:0}}};
  assert.deepEqual(fleetStatusCounts(fleet),{recorded:14,running:5,stopped:7,unconfirmed:2});
  assert.equal(fleetStatusCopy(fleet),'5 running · 7 not running · 2 unconfirmed');
  assert.deepEqual(fleetStatusCounts({...fleet,presence:{...fleet.presence,live_poll:'unavailable'}}),
    {recorded:14,running:null,stopped:null,unconfirmed:14});
  assert.equal(fleetStatusCounts({...fleet,bots:15}).running,null,'inconsistent samples never imply running');
});

test('aggregate retains confirmed fleet counts while malformed or unavailable peers remain unconfirmed',()=>{
  const ready={bots:9,presence:{live_poll:'ok',counts:{working:0,idle:9,down:0,stale:0,unknown:0,sampling:0}}};
  const unknown={bots:10,presence:{live_poll:'ok',counts:{working:0,idle:9,down:0,stale:0,unknown:0,sampling:0}}};
  for(const peer of [unknown,{bots:10},{...unknown,presence:{...unknown.presence,live_poll:'unavailable'}},
    {...unknown,presence:{live_poll:'ok',counts:{...unknown.presence.counts,down:-1}}}]) {
    const rows=[ready,peer,{bots:3}],before=JSON.stringify(rows);
    assert.deepEqual(aggregateFleetStatusCounts(rows,22),{recorded:22,running:9,stopped:0,unconfirmed:13});
    assert.equal(aggregateFleetStatusCopy(rows,22),'9 confirmed running · 0 confirmed not running · 13 unconfirmed');
    assert.equal(JSON.stringify(rows),before);
  }
  assert.deepEqual(aggregateFleetStatusCounts([ready],22),{recorded:22,running:9,stopped:0,unconfirmed:13},'missing rows remain in the recorded remainder');
  assert.deepEqual(aggregateFleetStatusCounts([ready],8),{recorded:8,running:null,stopped:null,unconfirmed:8},'contradictory inventory never overstates confirmed counts');
});

test('header uses validated per-fleet evidence even when the aggregate poll is degraded, including hidden teams',async()=>{
  const {runInNewContext}=await import('node:vm'),app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  const node={innerHTML:''},c={$:()=>node,esc:String,aggregateFleetStatusCopy};
  runInNewContext(app.slice(app.indexOf('function renderHeader('),app.indexOf('function renderHostFacts(')),c);
  const ready={bots:9,presence:{live_poll:'ok',counts:{working:0,idle:9,down:0,stale:0,unknown:0,sampling:0}}};
  const malformed={bots:10,presence:{live_poll:'ok',counts:{working:0,idle:9,down:0,stale:0,unknown:0,sampling:0}}};
  const hidden={uid:'hidden-team',bots:3,presence:{live_poll:'ok',counts:{working:2,idle:0,down:1,stale:0,unknown:0,sampling:0}}};
  c.hiddenTeams=()=>new Set([hidden.uid]);
  c.renderHeader(ok({fleets:[ready,malformed,hidden],totals:{fleets:3,bots:22,working:11,attention:0,overdue:0,live_poll:'unavailable'}}));
  assert.match(node.innerHTML,/<b>22<\/b> recorded bots/);
  assert.match(node.innerHTML,/11 confirmed running · 1 confirmed not running · 10 unconfirmed/);
  assert.equal(fleetStatusCopy(ready),'9 running · 0 not running · 0 unconfirmed');
  c.renderHeader(ok({fleets:[ready,{bots:10},{bots:3}],totals:{fleets:3,bots:22,working:9,attention:0,overdue:0,live_poll:'unavailable'}}));
  assert.match(node.innerHTML,/9 confirmed running · 0 confirmed not running · 13 unconfirmed/);
});

test('hidden teams are an explicit local preference, with reveal and a safe visible default',async()=>{
  const {runInNewContext}=await import('node:vm');
  const app=await readFile(new URL('../claudlobby/plane/ui/app.js',import.meta.url),'utf8');
  const values=new Map(),storage={getItem:k=>values.get(k),setItem:(k,v)=>values.set(k,v)};
  const first={alias:'source / test',uid:'source::fleet_a',bots:2},second={alias:'source / team',uid:'source::fleet_b',bots:4};
  assert.equal(hiddenTeams(storage).size,0,'no name-based automatic hiding');
  setTeamHidden(first.uid,true,storage);
  let focused=null,buttons=[];
  const node={html:'',get innerHTML(){return this.html;},set innerHTML(value){
    this.html=value;if(buttons.includes(focused))focused=null;
    buttons=[...value.matchAll(/<button([^>]*)>/g)].map(([,attrs])=>{
      const dataset={};for(const [attribute,key] of [['data-fleet','fleet'],['data-hide-team','hideTeam'],['data-message-team','messageTeam']]){
        const match=attrs.match(new RegExp(attribute+'="([^"]*)"'));if(match)dataset[key]=match[1];
      }
      return {dataset,visibility:attrs.includes('fleet-visibility"'),handlers:{},
        addEventListener(name,fn){this.handlers[name]=fn;},focus(){focused=this;}};
    });
  },querySelectorAll(selector){const key={'[data-fleet]':'fleet','[data-hide-team]':'hideTeam','[data-message-team]':'messageTeam'}[selector];return key?buttons.filter(b=>key in b.dataset):[];},
  querySelector(selector){return selector==='.fleet-visibility'?buttons.find(b=>b.visibility):null;}},c={fleets:[],fleetsSeen:false,currentFleet:null,
    hiddenTeams:()=>hiddenTeams(storage),setTeamHidden:(...args)=>setTeamHidden(...args,storage),showHiddenTeams:false,
    loadPick:()=>null,$:()=>node,esc:String,interactionApi:{dispose(){}}};
  runInNewContext(app.slice(app.indexOf('function adoptFleets('),app.indexOf('function fleetQuery(')),c);
  const env=ok({fleets:[first,second],default:first.alias});c.adoptFleets(env);
  assert.equal(c.currentFleet,second.alias,'automatic selection avoids hidden teams');
  runInNewContext(app.slice(app.indexOf('function renderFleetTabs()'),app.indexOf('// ONE pick path')),c);c.renderFleetTabs();
  assert.match(node.innerHTML,/Show hidden teams.*\(1\)/);assert.doesNotMatch(node.innerHTML,/data-fleet="source \/ test"/);
  c.currentFleet=null;c.loadPick=()=>first.alias;c.adoptFleets(env);c.renderFleetTabs();
  assert.equal(c.currentFleet,first.alias);assert.match(node.innerHTML,/data-fleet="source \/ test"/,'explicit remembered room remains reachable');
  c.currentFleet=null;c.loadPick=()=>null;setTeamHidden(second.uid,true,storage);c.adoptFleets(env);
  assert.equal(c.currentFleet,'all','all-hidden preferences never create a blank default');
  c.showHiddenTeams=true;c.renderFleetTabs();assert.match(node.innerHTML,/data-fleet="source \/ test"/);
  assert.doesNotMatch(node.innerHTML,/Message a bot/,'room bot controls replace repetitive per-team message shortcuts');
  // Exercise the real explicit handlers; a background render must not steal focus.
  values.clear();c.showHiddenTeams=false;c.currentFleet=second.alias;c.renderFleetTabs();
  const hideFirst=buttons.find(b=>b.dataset.hideTeam===first.uid);hideFirst.focus();hideFirst.handlers.click();
  assert.equal(focused.visibility,true,'hiding an unselected team focuses its visible reveal control');
  focused.handlers.click();assert.equal(focused.visibility,true,'revealing keeps focus on the replacement toggle');
  const unhideFirst=buttons.find(b=>b.dataset.hideTeam===first.uid);unhideFirst.focus();unhideFirst.handlers.click();
  assert.equal(focused.dataset.hideTeam,first.uid,'unhiding retains a visible replacement control');
  const untouched={};focused=untouched;c.renderFleetTabs();assert.equal(focused,untouched,'background refresh never redirects keyboard focus');
  c.fleets=[{alias:'legacy',bots:1},{alias:'empty',uid:'',bots:0}];c.renderFleetTabs();
  assert.equal(buttons.some(b=>'hideTeam' in b.dataset),false,'missing stable UIDs have no ineffective hide controls');
  const before=values.size;setTeamHidden(undefined,true,storage);setTeamHidden('',true,storage);assert.equal(values.size,before);
  assert.equal(hiddenTeams({getItem(){throw new Error('blocked storage');}}).size,0);
});

 test('explicit summary retry reuses the app single-flight and ignores hidden or duplicate clicks',async()=>{
  const {api,a,b}=await pair();b.failures.set('/api/overview','timed_out');b.routes.set('/api/overview',null);
  await api.jget('/api/overview');
  const held=deferred();b.routes.set('/api/overview',held.promise);b.failures.clear();
  const h=await appHarness(api),button={dataset:{overviewRetry:'b'},isConnected:true,disabled:false,closest:()=>null};
  h.nodes.set('overview',{innerHTML:'',querySelectorAll:()=>[button]});
  const before=b.calls.filter(c=>c.url==='/api/overview').length;
  const reading=h.c.retryOverviewSummary(button);await h.settle();
  assert.equal(button.disabled,true);assert.equal(button.textContent,'Reading summary…');
  await h.c.retryOverviewSummary(button);
  assert.equal(b.calls.filter(c=>c.url==='/api/overview').length,before+1);
  held.resolve(roster('team'));await reading;
  assert.equal(button.disabled,false);assert.equal(button.textContent,'Retry summary');
  button.closest=()=>({hidden:true});await h.c.retryOverviewSummary(button);
  assert.equal(b.calls.filter(c=>c.url==='/api/overview').length,before+1);
  api.dispose();a.reader.dispose();b.reader.dispose();
});


test('generic workspace admits eight independent sources, refuses nine, and scopes an unavailable peer', async () => {
  const rows = await Promise.all(Array.from({length:8}, (_,i) => source('h'+i, String(i+1))));
  assert.throws(() => createWorkspaceReadTransport({sources:[]}), /One to eight/);
  assert.throws(() => createWorkspaceReadTransport({sources:[...rows,rows[0]]}), /One to eight/);
  assert.throws(() => createTwoSourceReadTransport({sources:rows}), /Exactly two/);
  const api = createWorkspaceReadTransport({sources:rows});
  try {
    assert.equal((await api.jget('/api/fleets')).data.fleets.length,8);
    rows[7].setStatus('sign_in_required');await rows[7].reader.start();
    const result=await api.jget('/api/channel?limit=120');
    assert.deepEqual(result.data.coverage,{total:8,reachable:7,partial:true});
    assert.equal(result.data.threads.length,7);
    assert.ok(result.data.threads.every(t=>!t.work_item_id.startsWith('h7::')));
    assert.equal(api.routeRoom('h0 / team').key,'h0');
  } finally { api.dispose();rows.forEach(row=>row.reader.dispose()); }
});

test('a source the entry does not show is left out of aggregate facts, coverage and blocker text; admission is unchanged',async()=>{
  const rows=await Promise.all(['a','b','c'].map(n=>source(n,n)));let only=null;
  assert.throws(()=>createWorkspaceReadTransport({sources:[{...rows[0],shown:true}]}),/core read handle/);
  const api=createWorkspaceReadTransport({sources:rows.map(row=>({...row,shown:()=>only===null||only===row.key}))});
  const stream=api.createEventSource('/api/stream'),events=[];stream.onmessage=e=>events.push(JSON.parse(e.data));
  try {
    assert.deepEqual((await api.jget('/api/overview')).data.coverage,{total:3,reachable:3,partial:false},'every source is shown by default');
    only='a';
    for(const path of ['/api/overview','/api/fleets','/api/tasks','/api/channel?limit=120']) {
      const value=await api.jget(path);
      assert.deepEqual(value.data.sources.map(s=>s.key),['a'],path);
      assert.deepEqual(value.data.windows.map(w=>w.source),['a'],path);
      assert.deepEqual(value.data.coverage,{total:1,reachable:1,partial:false},path);
    }
    assert.deepEqual((await api.jget('/api/fleets')).data.fleets.map(f=>f.alias),['a / team']);
    assert.equal(api.routeRoom('b / team').key,'b','routing and admission of a hidden source are unchanged');
    for(const row of rows){row.setStatus('sign_in_required');await row.reader.start();}
    const blocked=await api.jget('/api/tasks');
    assert.equal(blocked.state,'unavailable');assert.match(blocked.remediation,/^a: /);
    assert.doesNotMatch(blocked.remediation,/(?:^| )[bc]: /,'blocker text names only the shown computer');
    assert.deepEqual((await api.jget('/api/overview')).data.sources.map(s=>s.key),['a']);
    const pushed=events.length;api.presentationChanged();
    assert.equal(events.length,pushed+1);assert.equal(events.at(-1).coverage_changed,true);
    assert.deepEqual(events.at(-1).overview.data.sources.map(s=>s.key),['a'],'the pushed summary uses the same presentation');
    only='nobody';
    assert.equal((await api.jget('/api/tasks')).data.coverage.total,3,'with nothing shown every source is presented');
  } finally { api.dispose();rows.forEach(row=>row.reader.dispose()); }
  const after=events.length;api.presentationChanged();assert.equal(events.length,after,'a disposed transport pushes nothing');
});
