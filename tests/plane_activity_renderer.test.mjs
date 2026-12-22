import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { runInNewContext } from 'node:vm';
import { hasHidden, isWebAddress, messageNodes, opensAsShown, plainText, visibleParts, webLink } from '../claudlobby/plane/ui/bot-text.js';
import { taskPermissionSummary } from '../claudlobby/plane/ui/permission-panel.js';
import { permissionDecisionLine, stepSummary, recheckLine, keyNoticeLine, taskEventLine } from '../claudlobby/plane/ui/workspace-display.js';

const source = await readFile(new URL('../claudlobby/plane/ui/app.js', import.meta.url), 'utf8');

test('room focus keeps whole threads for exact source-qualified participants and clears to the full room',()=>{
  const c={$:()=>null,roomMessages:new Map(),closeRoomInfo(){},roomControls(){}};
  runInNewContext(source.slice(source.indexOf('let conversationFocus ='),source.indexOf('// Plain-language transmission'))+'\nthis.focus=(bot,other="")=>{conversationFocus={bot,other};};',c);
  const bot='north::bot:team/worker',lead='north::bot:team/lead';
  const related={key:'task',messages:[{sender_alias:bot,recipient_alias:lead},{sender_alias:lead,recipient_alias:'north::bot:team/reviewer'}]};
  const twin={key:'other-host',messages:[{sender_alias:'south::bot:team/worker',recipient_alias:'south::bot:team/lead'}]};
  const unrelated={key:'other-bot',messages:[{sender_alias:lead,recipient_alias:'north::bot:team/reviewer'}]};
  const threads=[related,twin,unrelated];
  c.focus(bot);assert.deepEqual(Array.from(c.focusedThreads(threads)),[related]);
  c.focus(bot,lead);assert.deepEqual(Array.from(c.focusedThreads(threads)),[related]);
  assert.equal(c.focusedThreads(threads)[0].messages.length,2,'thread context stays intact');
  c.focus(bot,'south::bot:team/lead');assert.equal(c.focusedThreads(threads).length,0);
  c.resetConversationFocus();assert.equal(c.focusedThreads(threads),threads);
});

test('Rooms and Tasks switch existing main panels while keeping the composer mounted and secondary views accessible',async()=>{
  const html=await readFile(new URL('../claudlobby/plane/ui/index.html',import.meta.url),'utf8');
  assert.match(html,/data-view="channel"[^>]*>Rooms/);assert.match(html,/data-view="tasks"[^>]*>Tasks/);
  for(const id of ['fleet-tabs','attention','tasks','work-loop','channel'])assert.equal((html.match(new RegExp('id="'+id+'"','g'))||[]).length,1);
  assert.ok(html.indexOf('id="fleet-tabs"')>html.indexOf('id="rail-fleet"'));
  assert.ok(html.indexOf('id="fleet-tabs"')<html.indexOf('id="rail-channel"'));
  assert.match(html,/<details id="computers-details"/);assert.doesNotMatch(html,/workspace-intro/);
  const nodes=new Map(),observations=[],c={syncRoomProof(){observations.push(this);}, currentView:'channel',workLoop:null,agentDirectoryVisible:()=>false,closeEquipment(){},clearInterval(){},gridTimer:null,trustTimer:null,
    $:id=>{if(!nodes.has(id))nodes.set(id,{hidden:false,value:''});return nodes.get(id);},document:{body:{classList:{toggle(){}}},querySelectorAll:()=>[]}};
  runInNewContext(source.slice(source.indexOf('function setRoomOptions('),source.indexOf('let trustTimer =')),c);
  c.setView('tasks');assert.equal(nodes.get('channel').hidden,true);assert.equal(nodes.get('rail-right').hidden,false);
  assert.equal(nodes.get('room-focus').hidden,true);c.$('work-loop');assert.equal(nodes.get('work-loop').hidden,false);
  c.setView('channel');assert.equal(nodes.get('channel').hidden,false);assert.equal(nodes.get('rail-right').hidden,true);
  assert.equal(nodes.get('work-loop').hidden,false);
  assert.equal(observations.length,1,'re-entering a room rechecks evidence before revealing existing personal rows');
});

test('roster message entry names the exact bot and remains disabled until existing grant admission',()=>{
  const c={Date,esc:v=>String(v??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;'),ago:()=> 'recently'};
  runInNewContext(source.slice(source.indexOf('function railRow('),source.indexOf('// Selection uses only')),c);
  const html=c.railRow({uid:'north::actor_'+'a'.repeat(32),alias:'north::bot:team/worker',short:'Worker <one>',fleet:'north / team',kind:'actor',provisional:false});
  assert.match(html,/data-bot-message="north::actor_/);assert.match(html,/disabled>Message Worker &lt;one&gt;/);
  assert.match(html,/aria-label="Message Worker &lt;one&gt; in north \/ team"/);
});
test('connected directory separates recorded activity from live evidence and opens only the exact current team',()=>{
  const a={uid:'north::actor_'+'a'.repeat(32),alias:'north::bot:team/worker',short:'Worker <one>',fleet:'north / team',kind:'actor',last_seen:'2026-01-01',provisional:false};
  const b={...a,uid:a.uid.replace('north::','south::'),alias:a.alias.replace('north::','south::'),fleet:'south / team',provisional:true};
  const fleet={alias:a.fleet,uid:'north::fleet_'+'b'.repeat(32),display_label:'North / team'},opened=[];
  const grid={innerHTML:'',querySelectorAll:()=>[]},refresh={addEventListener(){}},roster={scrollIntoView(){}};
  const c={interactionApi:{dispose(){}},currentView:'grid',sessionPaused:false,sessionEpoch:1,rosterGeneration:1,
    document:{activeElement:null},$:id=>id==='grid'?grid:id==='fleet'?roster:refresh,
    fleets:[fleet],rosterIdentities:new Map([[a.uid,{...a,fleet_uid:fleet.uid}],[b.uid,b]]),
    esc:v=>String(v??'').replaceAll('<','&lt;').replaceAll('>','&gt;'),ago:()=> 'recently',
    PRESENCE_WORD:{working:'working',idle:'idle',unknown:'unknown'},
    setView:view=>{opened.push(view);},pickFleet:room=>opened.push(room),renderState(){}};
  runInNewContext(source.slice(source.indexOf('let agentPresence ='),source.indexOf('const STATUS_DOT')),c);
  const presence={data:{sources:[{key:'north',state:'ok',sampler_available:true}],
    bots:[{alias:a.alias,live:'sampling',presence:'working'}]}};
  c.renderAgentDirectory({state:'ok',data:{identities:[a,b,{...a,kind:'actor',fleet:null}],sources:[{key:'north',label:'North',state:'ok'},{key:'south',label:'South',state:'ok'}]}},presence);
  assert.match(grid.innerHTML,/2 agents in readable records/);assert.match(grid.innerHTML,/200 recorded identities/);
  assert.match(grid.innerHTML,/Worker &lt;one&gt;/);assert.match(grid.innerHTML,/Live session<\/dt><dd>unknown/);
  assert.match(grid.innerHTML,/Recorded heartbeat<\/dt><dd>working/);
  assert.match(grid.innerHTML,/Unconfirmed identity/);assert.doesNotMatch(grid.innerHTML,/running|pane-card|<pre/);
  c.renderAgentDirectory({state:'ok',data:{identities:[a],sources:[{key:'north',label:'North',state:'ok'},{key:'south',label:'South',state:'not_connected'}]}},presence);
  assert.match(grid.innerHTML,/South: not_connected/);assert.doesNotMatch(grid.innerHTML,/data-agent-team="south::/);
  c.openAgentTeam(a.uid);assert.deepEqual(opened,['channel',a.fleet]);opened.length=0;
  c.openAgentTeam(b.uid);c.rosterIdentities.get(a.uid).fleet_uid='changed';c.openAgentTeam(a.uid);
  c.sessionPaused=true;c.openAgentTeam(a.uid);assert.equal(opened.length,0);
});
const panelSource = await readFile(new URL('../claudlobby/plane/ui/panel-state.js', import.meta.url), 'utf8');
const panel = await import(`data:text/javascript;base64,${Buffer.from(panelSource).toString('base64')}`);
// Execute the real channel renderer, stopping before unrelated page mounting.
const rendering = source.slice(0, source.indexOf('// WHY a card needs you')).replace(/^import .*;\n/gm, '');
assert.ok(rendering.includes('function threadArticle('));
const channel = { children: [], clientHeight:200, scrollHeight:500, scrollTop:0,
  get firstElementChild() { return this.children[0] || null; },
  querySelectorAll() { return this.children; },
  contains(node) { return this.children.includes(node); },
  focus() { roomDocument.activeElement=this; },
  insertBefore(row, next) {
    row.remove();
    this.children.splice(next === null ? this.children.length : this.children.indexOf(next), 0, row);
  },
  replaceChildren(fragment) { this.children = fragment?.children || []; } };
const workLoop = await readFile(new URL('../claudlobby/plane/ui/work-loop.js', import.meta.url), 'utf8');
const controller = workLoop.replaceAll('from "./action-state.js"', `from "${new URL('../claudlobby/plane/ui/action-state.js', import.meta.url)}"`)
  .replaceAll('from "./permission-panel.js"', `from "${new URL('../claudlobby/plane/ui/permission-panel.js', import.meta.url)}"`)
  .replaceAll('from "./panel-state.js"', `from "${new URL('../claudlobby/plane/ui/panel-state.js', import.meta.url)}"`);
const {conversationTaskLink} = await import(`data:text/javascript;base64,${Buffer.from(controller).toString('base64')}`);
const recipients = new Map(), inspected = [];
const infoTechnical = {open:false};
let infoSelection = null;
const info = {
  open:false, showModal() { this.open=true; },
  close() { this.open=false; api.roomInfoClosed(); },
};
const infoBody = {
  _html:'',
  set innerHTML(value) { this._html=value; infoTechnical.open=false; },
  get innerHTML() { return this._html; },
  querySelector(selector) { return selector === "details" ? infoTechnical : null; },
  contains() { return false; },
  replaceChildren() { this._html=""; },
};
const infoClose = {focus() { roomDocument.activeElement=this; }};
const historyNav = {textContent:""}, historyTitle = {textContent:""}, historyStatus = {textContent:""};
const latestButton = {id:"room-latest"}, latestStatus = {textContent:""};
let resizeChannel;
let viewerProof = null, renderStateForRoom = () => false;
const roomHumans = new Map(), roomPeers = new Map(), selectedPeers = [];
const roomDocument = {
  activeElement:null, documentElement:{style:{setProperty(){}}},
  getElementById(id) {return {"room-message-info":info,"room-message-info-body":infoBody,"room-message-info-close":infoClose,
    "room-latest":latestButton,"room-latest-status":latestStatus,"room-history-view":historyNav,"room-type":historyTitle,"room-history-status":historyStatus,"focus-overlay":{hidden:true}}[id] || channel;},
  querySelector(selector) { return selector === "dialog[open]" && info.open ? info : null; },
  getSelection() {return infoSelection;},

    createElement() {
      const disclosure = {open:false}, trigger = {focus() { roomDocument.activeElement=this; }};
      return { dataset: {}, messages: [], buttons: [],
      get nextElementSibling() { return channel.children[channel.children.indexOf(this)+1] || null; },
      contains(node) { return node === this; },
      remove() { const i=channel.children.indexOf(this); if(i>=0) channel.children.splice(i,1); },
      append(...nodes) { this.children = nodes; }, setAttribute() {},
      set innerHTML(value) {
        this.html = value;
        disclosure.open = value.includes('<details open>');
        this.buttons = [...value.matchAll(/data-checkin-bot="([^"]+)"\s+data-checkin-alias="([^"]+)" data-checkin-fleet="([^"]+)"/g)]
          .map(match=>({dataset:{checkinBot:match[1],checkinAlias:match[2],checkinFleet:match[3]},isConnected:true}));
        this.messages = [...value.matchAll(/<div class="msg" data-msg-id="([^"]+)">/g)].map(match => {
          const details = { open: false };
          return { dataset: { msgId: match[1] }, querySelector(selector) { return selector === 'details' ? details : null; } };
        });
      },
      get innerHTML() { return this.html || ''; },
      querySelector(selector) {
        return selector === 'details' ? disclosure : selector === '[data-message-info]' ? trigger : null;
      },
      querySelectorAll(selector) { return selector === '.msg[data-msg-id]' ? this.messages : selector === '[data-checkin-bot]' ? this.buttons : []; },
    }; },
    createDocumentFragment() { return { children: [], appendChild(node) { this.children.push(node); } }; },
};
const api = runInNewContext(`${rendering}\n({threadArticle, nudgeReason, roomEntries, renderChannel, checkinArticle,
  renderSafeMarkdownIn, openRoomInfo, closeRoomInfo, roomInfoClosed, activateRoomRecipient, selectPersonalHistory, personalHistoryEscape, resetConversationFocus,
  syncRoomProof, view(value) { currentView=value; }, focus(value) { conversationFocus=value; }, pause(value) { sessionPaused=value; }})`, {
  rosterIdentities: recipients, permissionDecisionLine, stepSummary, recheckLine, keyNoticeLine, taskEventLine, sessionPaused:false, inspectBot(identity) { inspected.push(identity); },
  URL, ResizeObserver: class { constructor(resized) { resizeChannel=resized; } observe() {} },
  ...panel, isWebAddress, messageNodes, conversationTaskLink, renderState(...args) { return renderStateForRoom(...args); },
  currentFleet: 'example', currentView:'channel', document: roomDocument,
  roomHumans, activeRoom:()=> 'example',
  rosterMessageRecipient(uid) { return roomPeers.get(uid) || null; },
  workLoop:{messageHistoryContext:()=>viewerProof,
    selectMessageRecipient(peer, options) {
      selectedPeers.push({uid:peer.uid,focus:options?.focus});
      return api.activateRoomRecipient({id:peer.uid,scope:viewerProof.scope});
    }},

});
const wi = `wi_${'1'.repeat(32)}`, msg = `msg_${'2'.repeat(32)}`;
const wire = value => JSON.stringify(value).replace(/[\u007f-\uffff]/g, c => `\\u${c.charCodeAt(0).toString(16).padStart(4, '0')}`);
function thread(reason = 'Any update?') {
  const body = wire({ assignment_id: null, by: 'human:reviewer', kind: 'task_nudge', reason, task_id: wi });
  return { key: wi, work_item_id: wi, title: 'Review fixture', latest_seq: 4, delivered: true, terminal: null,
    task_events: [{ event: 'nudged', work_item_id: wi, assignment_id: null, ingest_seq: 3,
      detail: JSON.stringify({ reason, by: 'human:reviewer' }) }],
    messages: [{ msg_id: msg, emitter: 'claudlobby.tasks.v1', message_class: 'task_request', command_type: 'query',
      sender_alias: 'human:reviewer', sender_short: 'reviewer', recipient_alias: 'bot:example/lead', recipient_short: 'lead',
      work_item_id: wi, assignment_id: null, ingest_seq: 4, truncated: 0, body, body_words: body,
      occurred_at: '2026-01-01T00:00:00Z', delivery: null, delivery_state: null,
      tx: [{ event: 'pane_submitted', carrier: 'tmux', attempt_no: 1, activated: true }] }] };
}
const html = t => api.threadArticle(t).innerHTML;
const visible = text => text.replace(/<details>[\s\S]*?<\/details>/g, '');
const decisionNotice = (extra = {}) => ({ ...thread().messages[0], emitter: 'claudlobby.permission.notice.v1', message_class: 'notice',
  command_type: null, recipient_short: 'lead <i>x</i>', body: '[Claudlobby permission decision]\nDecision: approve\nPermission: perm_x', body_words: 'x', ...extra });
test('the task panel draws a decision notice as one escaped sentence, not its body', () => {
  const out = visible(html({ ...thread(), messages: [decisionNotice()] }));
  assert.match(out, /You allowed lead &lt;i&gt;x&lt;\/i&gt;&#39;s request\./);
  assert.doesNotMatch(out, /perm_x|Decision: approve|<i>x<\/i>/);
});
test('the task panel leaves an ordinary or bot-sent message as it was', () => {
  const ordinary = html({ ...thread(), messages: [decisionNotice({ emitter: 'claudlobby.message.v1' })] });
  const bot = html({ ...thread(), messages: [decisionNotice({ sender_alias: 'bot:example/lead' })] });
  for (const out of [ordinary, bot]) assert.doesNotMatch(out, /You allowed/);
});

for (const outcome of ['healthy','unavailable','mixed','room','session','input','inflight','scheduled','stale','stale-epoch','partial-denied','partial-not_connected'])
test(`explicit activity recovery reuses guarded reads and preserves keyboard focus: ${outcome}`,async()=>{
  const document={activeElement:null,documentElement:{style:{setProperty(){}}}};
  class Node {
    constructor(tag='div'){this.tagName=tag;this.children=[];this.dataset={};this.attributes={};this.hidden=false;this._html='';}
    get firstElementChild(){return this.children[0]||null;}
    get nextElementSibling(){return this.parent?.children[this.parent.children.indexOf(this)+1]||null;}
    insertBefore(node,next){node.remove();node.parent=this;this.children.splice(next===null?this.children.length:this.children.indexOf(next),0,node);}
    get isConnected(){return this===channel || !!this.parent?.isConnected;}
    contains(node){return node===this || this.children.some(c=>c.contains?.(node));}
    get innerHTML(){return this._html;}
    set innerHTML(value){this.replaceChildren();this._html=value;}
    replaceChildren(...nodes){for(const child of this.children){child.parent=null;if(child.contains(document.activeElement))document.activeElement=null;}this.children=[];this.append(...nodes);}
    append(...nodes){for(const node of nodes){if(node.tagName==='fragment'){this.append(...node.children);continue;}node.parent=this;this.children.push(node);}}
    appendChild(node){this.append(node);}
    remove(){if(this.parent)this.parent.children=this.parent.children.filter(n=>n!==this);this.parent=null;}
    setAttribute(k,v){this.attributes[k]=v;}
    closest(){return this.hidden?this:this.parent?.closest()||null;}
    focus(){if(this.isConnected&&!this.closest())document.activeElement=this;}
    querySelectorAll(selector){return selector==='article.thread'?this.children.filter(n=>n.tagName==='article'):[];}
    querySelector(){return null;}
  }
  const channel=new Node(),focusedInput={};
  document.getElementById=()=>channel;document.createElement=tag=>new Node(tag);document.createDocumentFragment=()=>new Node('fragment');
  let resolve;const held=new Promise(r=>{resolve=r;}),reads=[],queued=[];
  const state={...panel,permissionDecisionLine,stepSummary,recheckLine,keyNoticeLine,taskEventLine,document,conversationTaskLink,sessionPaused:false,sessionEpoch:1,generation:0,currentFleet:'north / team',
    refreshInFlight:false,refreshPending:false,refreshTimer:null,fleetsSeen:true,clearTimeout(){},
    syncWorkRoom(){},fleetQuery:()=>'?fleet='+encodeURIComponent(state.currentFleet),channelUrl(){return '/api/channel?limit=120';},refreshOverview(){},
    agentDirectoryVisible:()=>false,activeRoom:()=>state.currentFleet,
    jget(url){reads.push(url);return url.startsWith('/api/channel')?held:Promise.resolve({state:'ok',data:{}});},
    renderFleet(){},renderTasks(){},acceptTaskPoll(v){return v;},renderSummary(){},renderFleetTabs(){},restartSafety(){},scheduleRefresh(){queued.push('refresh');},workLoop:{update(){},updateChannel(){}}};
  const retry=source.slice(source.indexOf('async function retryActivity()'),source.indexOf('async function refreshBoards()'));
  const refresh=source.slice(source.indexOf('async function refreshBoards()'),source.indexOf('function scheduleRefresh()'));
  const view=runInNewContext(`${rendering}\n${retry}\n${refresh}\n({renderChannel,retryActivity,refreshBoards,control:()=>activityRecovery})`,state);
  if(outcome.startsWith('partial-')) {
    view.renderChannel({state:'ok',data:{threads:[],coverage:{partial:true},sources:[{state:'ok',connection_state:'ready'},{state:'unavailable',connection_state:outcome.slice(8)}]}});
    assert.equal(view.control(),null);assert.ok(channel.children.some(node=>node.textContent?.includes('No activity in readable sources.')));return;
  }
  view.renderChannel({state:'unavailable',remediation:'This panel timed out.'});
  const button=view.control().button;assert.equal(button.textContent,'Retry activity');assert.equal(button.isConnected,true);
  if(outcome.startsWith('stale')){if(outcome==='stale')state.currentFleet='other';else state.sessionEpoch++;await view.retryActivity();assert.equal(reads.length,0);return;}
  const existing=outcome==='inflight'?view.refreshBoards():null;
  if(outcome==='scheduled')state.refreshTimer=17;
  button.focus();let reading=view.retryActivity();assert.equal(button.attributes['aria-disabled'],'true');
  assert.equal(button.textContent,'Refreshing reads…');
  if(existing)reading=existing;
  if(outcome==='scheduled'){assert.equal(reads.length,0);reading=view.refreshBoards();}
  await view.retryActivity();await view.retryActivity();assert.equal(reads.length,4);assert.equal(queued.length,0);
  assert.equal(document.activeElement,button,'busy uses aria-disabled without dropping keyboard focus');
  if(outcome==='room'){state.currentFleet='south / team';state.generation++;channel.innerHTML='Other room';}
  if(outcome==='session'){state.sessionPaused=true;state.sessionEpoch++;state.generation++;view.control().paint();}
  if(outcome==='input')document.activeElement=focusedInput;
  const healthy={state:'ok',data:{threads:[]}};
  const response=outcome==='unavailable'?{state:'unavailable'}:outcome==='mixed'
    ?{state:'ok',data:{threads:[thread()],coverage:{partial:true},sources:[{state:'ok',connection_state:'ready'},{state:'unavailable',connection_state:'ready'}]}}:healthy;
  resolve(response);await reading;
  assert.equal(reads.length,4);assert.equal(queued.length,0);
  if(outcome==='healthy') {assert.equal(button.isConnected,false);assert.equal(document.activeElement,channel);assert.equal(channel.tabIndex,-1);}
  if(['unavailable','mixed'].includes(outcome)){assert.equal(button.isConnected,true);assert.equal(button.textContent,'Retry activity');assert.equal(document.activeElement,button);}
  if(outcome==='mixed')assert.ok(channel.children.some(n=>n.tagName==='article'),'healthy activity remains visible');
  if(outcome==='input')assert.equal(document.activeElement,focusedInput);
  if(outcome==='room')assert.equal(channel.innerHTML,'Other room','late rows cannot repaint another room');
  if(outcome==='session'){assert.equal(view.control().root.hidden,true);assert.equal(button.attributes['aria-disabled'],'false');}
});

test('while the connection rides through a restart, the chat keeps its last read for the room and says so in one line',()=>{
  const document={activeElement:null,documentElement:{style:{setProperty(){}}}};
  class Node {
    constructor(tag='div'){this.tagName=tag;this.children=[];this.dataset={};this.attributes={};this.hidden=false;this._html='';this.textContent='';}
    get firstElementChild(){return this.children[0]||null;}
    get nextElementSibling(){return this.parentNode?.children[this.parentNode.children.indexOf(this)+1]||null;}
    insertBefore(node,next){node.remove();node.parentNode=this;this.children.splice(next===null?this.children.length:this.children.indexOf(next),0,node);}
    get isConnected(){return true;}
    contains(node){return node===this || this.children.some(c=>c.contains?.(node));}
    get innerHTML(){return this._html;}
    set innerHTML(value){this.replaceChildren();this._html=value;}
    replaceChildren(...nodes){for(const child of this.children)child.parentNode=null;this.children=[];this.append(...nodes);}
    append(...nodes){for(const node of nodes){if(node.tagName==='fragment'){this.append(...node.children);continue;}node.parentNode=this;this.children.push(node);}}
    appendChild(node){this.append(node);}
    remove(){if(this.parentNode)this.parentNode.children=this.parentNode.children.filter(n=>n!==this);this.parentNode=null;}
    setAttribute(k,v){this.attributes[k]=v;}
    closest(){return null;}
    focus(){document.activeElement=this;}
    querySelectorAll(selector){return selector==='article.thread'?this.children.filter(n=>n.tagName==='article'):[];}
    querySelector(){return null;}
  }
  const page=new Node('section'),channel=new Node();page.append(channel);
  document.getElementById=id=>id==='channel'?channel:new Node();
  document.createElement=tag=>new Node(tag);document.createDocumentFragment=()=>new Node('fragment');
  let room='north / team';const rides=[];
  const view=runInNewContext(`${rendering}\n({renderChannel,connectionRideChanged,pause(){sessionPaused=true;}})`,
    {...panel,permissionDecisionLine,stepSummary,recheckLine,keyNoticeLine,taskEventLine,document,conversationTaskLink,sessionPaused:false,
      currentFleet:null,currentView:'channel',sessionEpoch:1,activeRoom:()=>room,workLoop:{setRide(words){rides.push(words);}}});
  const shown=()=>channel.children.some(n=>n.tagName==='article');
  const line=()=>page.children.find(n=>n.className==='note room-ride');
  const lost={state:'unavailable',remediation:'Open Hosts and check this computer’s connection.'};
  const riding=(restarting,state='unavailable')=>({computers:[{riding:true,restarting,state}]});
  view.renderChannel({state:'ok',data:{threads:[thread()]}});
  assert.ok(shown());assert.equal(line(),undefined,'no line while connected');
  view.connectionRideChanged(riding(true));
  assert.deepEqual(rides,['Restarting your team…'],'the composer hears it too');
  assert.equal(line().textContent,'Restarting your team…');assert.equal(line().hidden,false);assert.equal(line().attributes.role,'status');
  assert.equal(page.children.indexOf(line()),page.children.indexOf(channel)-1,'just above the chat');
  view.renderChannel(lost);
  assert.ok(shown(),'a lost read keeps the conversation');
  assert.doesNotMatch(channel.innerHTML,/unavailable/);
  view.connectionRideChanged(riding(false));
  assert.equal(line().textContent,'Reconnecting…','a ride with no restart said claims none');
  // Another room has no kept copy: the lost read is shown as before.
  room='south / team';view.renderChannel(lost);assert.equal(shown(),false);assert.match(channel.innerHTML,/unavailable/);
  room='north / team';view.renderChannel(lost);assert.ok(shown());
  // Back, ready: the line goes and the conversation stays until the next read replaces it.
  view.connectionRideChanged({computers:[{riding:false,restarting:false,state:'ready'}]});
  assert.equal(line().hidden,true);assert.ok(shown());assert.equal(rides.at(-1),'');
  view.renderChannel(lost);assert.equal(shown(),false,'with no ride, a lost read shows as before');
  // A ride that gives up shows the last read as it was.
  view.renderChannel({state:'ok',data:{threads:[thread()]}});
  view.connectionRideChanged(riding(true));view.renderChannel(lost);assert.ok(shown());
  view.connectionRideChanged({computers:[{riding:false,restarting:false,state:'unavailable'}]});
  assert.equal(shown(),false);assert.match(channel.innerHTML,/unavailable/);assert.equal(line().hidden,true);
  // A paused session keeps nothing and says nothing.
  view.renderChannel({state:'ok',data:{threads:[thread()]}});
  view.connectionRideChanged(riding(true));view.pause();view.renderChannel(lost);
  assert.equal(shown(),false);assert.equal(line().hidden,true);
});
test('a ride that starts before a new room is read never paints the room left behind',()=>{
  const channel={children:[],innerHTML:'',parentNode:null};
  const document={documentElement:{style:{setProperty(){}}},getElementById:()=>channel};
  let room='north / team';const paints={n:0};
  const view=runInNewContext(`${rendering}\nrenderChannel=()=>{paints.n++;};({rideChannel,connectionRideChanged})`,
    {...panel,document,sessionPaused:false,activeRoom:()=>room,workLoop:{setRide(){}},paints});
  const painted=()=>paints.n;
  view.rideChannel({state:'ok',data:{threads:[thread()]}});
  room='south / team';
  view.connectionRideChanged({computers:[{riding:true,restarting:true,state:'unavailable'}]});
  assert.equal(painted(),0,'the north conversation is not drawn under south');
  room='north / team';
  view.connectionRideChanged({computers:[{riding:false,restarting:false,state:'unavailable'}]});
  assert.equal(painted(),1,'its own room is painted again');
});

test('activity recovery does not offer retries for paused, denied or unconnected sources',()=>{
  const document={documentElement:{style:{setProperty(){}}},getElementById:()=>({innerHTML:'',focus(){throw Error('unexpected focus');}})};
  const view=runInNewContext(`${rendering}\n({renderChannel,control:()=>activityRecovery,pause(){sessionPaused=true;}})`,{...panel,document,sessionPaused:false,conversationTaskLink,activeRoom:()=>'all'});
  for(const state of ['denied','not_connected','disconnected']){
    view.renderChannel({state:'unavailable',data:{sources:[{state:'unavailable',connection_state:state}]}});
    assert.equal(view.control(),null);
  }
  view.renderChannel({state:'denied'});assert.equal(view.control(),null);
  view.pause();view.renderChannel({state:'unavailable'});assert.equal(view.control(),null);
});

test('check-ins show recorded requests and reuse current bot inspection without claiming resolution', () => {
  const identity={uid:'actor_'+'7'.repeat(32),alias:'bot:example/lead',fleet:'example',provisional:false};
  const row={actor_uid:identity.uid,actor_alias:identity.alias,actor_short:'lead',fleet:identity.fleet,
    action:'ask',reason:'Choose <one> & explain',rationale:'A decision is needed.',occurred_at:'2026-01-01T00:00:00Z'};
  recipients.set(identity.uid,identity);
  const envelope={data:{threads:[],checkins:[row],checkins_state:'ok',checkins_truncated:true}};
  api.renderChannel(envelope);
  const article=channel.children[0],button=article.buttons[0];
  assert.match(article.innerHTML,/Asked for your input/);
  assert.match(article.innerHTML,/Choose &lt;one&gt; &amp; explain/);
  assert.match(article.innerHTML,/not a list of unanswered requests/);
  assert.match(article.innerHTML,/Older decisions remain/);
  assert.equal(button.disabled,false);button.onclick();assert.equal(inspected.at(-1),identity);
  article.querySelector('details').open=false;
  api.renderChannel(envelope);assert.equal(channel.children[0],article);
  assert.equal(article.querySelector('details').open,false);
  const count=inspected.length;
  button.disabled=true;button.onclick();assert.equal(inspected.length,count);button.disabled=false;
  recipients.set(identity.uid,{...identity,alias:'bot:example/replacement'});
  button.onclick();assert.equal(inspected.length,count);
  recipients.set(identity.uid,identity);api.pause(true);button.onclick();assert.equal(inspected.length,count);api.pause(false);
  api.renderChannel({data:{threads:[],checkins:[],checkins_state:'unavailable'}});
  assert.match(channel.children[0].innerHTML,/history is unavailable/);
  recipients.clear();channel.children=[];
});

test('only validated task owner metadata enables a main-channel opener, never the dialog copy', () => {
  const t=thread();t.task_link={task_id:wi,fleet:'owner-team',fleet_uid:'fleet_'+'4'.repeat(32),host_uid:'host_'+'5'.repeat(32)};
  const rendered=html(t);
  assert.match(rendered,/View task<\/button>/);assert.ok(rendered.includes(`data-task-open="${wi}"`));
  assert.match(rendered,/data-task-fleet="owner-team"/);assert.match(rendered,/data-task-thread=/);
  assert.doesNotMatch(api.threadArticle(t,false).innerHTML,/data-task-open|View task<\/button>/);
  for(const link of [null,{...t.task_link,task_id:'wi_'+'9'.repeat(32)}, {...t.task_link,fleet:'all'},
    {...t.task_link,host_uid:'unverified host'}, {...t.task_link,fleet_uid:''}, {...t.task_link,host_uid:'elsewhere::'+t.task_link.host_uid}]) {
    assert.doesNotMatch(html({...t,task_link:link}),/data-task-open|View task<\/button>/);
  }
  const qualified={...t,work_item_id:'example::'+wi,task_link:{...t.task_link,
    task_id:'example::'+wi,host_uid:'example::'+t.task_link.host_uid,fleet_uid:'example::'+t.task_link.fleet_uid}};
  assert.match(html(qualified),/data-task-open="example::wi_/);
  assert.match(html({...qualified,task_link:{...qualified.task_link,
    fleet_uid:t.task_link.fleet_uid,host_uid:t.task_link.host_uid}}),/data-task-open="example::wi_/);
  for(const field of ['fleet_uid','host_uid'])
    assert.doesNotMatch(html({...qualified,task_link:{...qualified.task_link,[field]:'foreign::'+t.task_link[field]}}),/data-task-open/);
});

function infoEvent(row, {keyboard=false,otherControl=false}={}) {
  return {target:{closest(selector) {
    if (selector === '.room-message') return row;
    if (selector === '[data-room-peer]') return null;
    if (selector === '[data-message-info]') return keyboard ? row.querySelector(selector) : null;
    return otherControl ? {} : null;
  }}};
}
test('shared message info supports the keyboard trigger, current receipts and validated task links', () => {
  const t=thread(), envelope={state:'ok',data:{threads:[t]}};
  api.focus({bot:'',other:''});
  api.renderChannel(envelope);
  const row=channel.children[0];
  assert.match(row.innerHTML,/type="button" data-message-info/);
  assert.match(row.innerHTML,/aria-label="Message info from reviewer to lead"/);
  assert.doesNotMatch(row.innerHTML,/Message details|Technical details|data-task-open/);
  api.openRoomInfo(infoEvent(row,{keyboard:true}));
  assert.equal(info.open,true);
  assert.equal(roomDocument.activeElement,infoClose);
  assert.match(infoBody.innerHTML,/From[\s\S]*reviewer[\s\S]*To[\s\S]*lead/);
  assert.doesNotMatch(infoBody.innerHTML,/data-task-open/);
  assert.equal(infoTechnical.open,false);
  infoTechnical.open=true;
  t.task_link={task_id:wi,fleet:'owner-team',fleet_uid:'fleet_'+'4'.repeat(32),host_uid:'host_'+'5'.repeat(32)};
  t.messages[0].delivery='delivered';
  api.renderChannel(envelope);
  assert.match(infoBody.innerHTML,/The lead received this update request/);
  assert.match(infoBody.innerHTML,/data-task-fleet="owner-team"/);
  assert.match(infoBody.innerHTML,/aria-label="View task: Review fixture"/);
  assert.equal(infoTechnical.open,true);
  api.closeRoomInfo();
  assert.equal(info.open,false);
  assert.equal(roomDocument.activeElement,channel.children[0].querySelector('[data-message-info]'));
  api.openRoomInfo(infoEvent(channel.children[0]));
  api.renderChannel({state:'ok',data:{threads:[]}});
  assert.equal(info.open,false,'a row outside the current scope cannot remain on the page');
  assert.equal(infoBody.innerHTML,'');
});

test('pointer message info does not intercept selected text or other controls', () => {
  api.renderChannel({state:'ok',data:{threads:[thread()]}});
  const row=channel.children[0];
  infoSelection={isCollapsed:false,containsNode:node=>node===row};
  api.openRoomInfo(infoEvent(row));
  assert.equal(info.open,false);
  infoSelection=null;
  api.openRoomInfo(infoEvent(row,{otherControl:true}));
  assert.equal(info.open,false,'Show more and links keep their own click');
  api.openRoomInfo(infoEvent(row));
  assert.equal(info.open,true);
  info.close();
  assert.equal(roomDocument.activeElement,row.querySelector('[data-message-info]'));
});

test('personal history follows the granted viewer UID and exact peer in both directions without including handoffs', () => {
  const viewer = 'actor_'+'a'.repeat(32), stranger = 'actor_'+'b'.repeat(32), bot = 'actor_'+'c'.repeat(32);
  const reviewer = 'actor_'+'d'.repeat(32);
  roomHumans.set(viewer,{uid:viewer,alias:'human:operator'});
  roomHumans.set(stranger,{uid:stranger,alias:'human:other'});
  const engineer = {uid:bot,alias:'bot:example/engineer',short:'Engineer',fleet:'example'};
  const peer = {uid:reviewer,alias:'bot:example/reviewer',short:'Reviewer',fleet:'example'};
  roomPeers.set(bot,engineer); recipients.set(bot,engineer);
  roomPeers.set(reviewer,peer); recipients.set(reviewer,peer);
  const scope={workspace:'test',host:'host_'+'e'.repeat(32),fleet:'example',viewer:'viewer-grant'};
  viewerProof = {viewerActorUid:viewer,scope};
  const rec = (msg_id, ingest_seq, sender_alias, recipient_alias, sender_short, recipient_short) => ({
    msg_id,ingest_seq,sender_alias,recipient_alias,sender_short,recipient_short,
    body_words:msg_id,message_class:'chat',tx:[],
  });
  const records = [
    rec('first',1,'human:operator',engineer.alias,'Chris','Engineer'),
    rec('reply',2,engineer.alias,'human:operator','Engineer','Chris'),
    rec('wrong-human',3,'human:other',engineer.alias,'Chris','Engineer'),
    rec('handoff',4,engineer.alias,peer.alias,'Engineer','Reviewer'),
    rec('another-personal',5,peer.alias,'human:operator','Reviewer','Chris'),
    rec('other-source',6,'north::human:operator','north::bot:example/engineer','Chris','Engineer'),
  ];
  const envelope={state:'ok',data:{threads:[{key:'target',messages:records.slice(0,5)},
    {key:'north::target',messages:[records[5]]}]}};
  const keys = () => channel.children.map(row=>row.dataset.msgId).filter(Boolean);
  renderStateForRoom=panel.renderState;
  api.renderChannel({state:'ok',data:{threads:[]}});
  assert.equal(api.activateRoomRecipient({id:bot,scope}),true);
  assert.match(channel.children[0].textContent,/No direct messages/,'an already healthy empty team jumps directly to empty personal history');
  api.selectPersonalHistory();
  renderStateForRoom=()=>false;
  api.renderChannel(envelope);
  assert.ok(keys().includes('handoff'));
  assert.equal(api.activateRoomRecipient({id:bot,scope}),true);
  assert.deepEqual(keys(),['first','reply']);
  assert.equal(historyTitle.textContent,'Chat with Engineer');
  renderStateForRoom=panel.renderState;
  api.renderChannel({state:'ok',data:{threads:[]}});
  assert.deepEqual(keys(),[]);
  assert.match(channel.children[0].textContent,/No direct messages/);
  assert.equal(historyStatus.textContent,'');
  renderStateForRoom=()=>false;
  api.renderChannel(envelope);
  assert.deepEqual(keys(),['first','reply']);
  const row = channel.children[0];
  api.openRoomInfo(infoEvent(row,{keyboard:true}));
  const escape={key:'Escape',preventDefault(){this.defaultPrevented=true;}};
  api.personalHistoryEscape(escape);
  assert.equal(escape.defaultPrevented,undefined,'overlays own their Escape');
  info.close();
  api.personalHistoryEscape(escape);
  assert.equal(escape.defaultPrevented,true);
  assert.ok(keys().includes('handoff'));
  api.activateRoomRecipient({id:bot,scope});
  api.view('tasks');
  api.activateRoomRecipient({id:reviewer,scope});
  api.view('channel');
  assert.equal(historyTitle.textContent,'Team chat','an explicit task shortcut to another recipient retires the old DM');
  assert.match(channel.children.find(row=>row.dataset.msgId==='handoff').innerHTML,/data-room-peer/);
  const handoff=channel.children.find(row=>row.dataset.msgId==='handoff');
  api.openRoomInfo({target:{closest:selector=>selector==='.room-message' ? handoff
    : selector==='[data-room-peer]' ? {dataset:{roomPeer:reviewer}} : null}});
  assert.equal(info.open,false);
  assert.deepEqual(keys(),['another-personal']);
  assert.equal(selectedPeers.at(-1).uid,reviewer);
  assert.equal(selectedPeers.at(-1).focus,false);
  viewerProof={viewerActorUid:viewer,scope:{...scope,viewer:'renewed-grant'},recipientIds:[bot]};
  api.syncRoomProof();
  assert.equal(historyTitle.textContent,'Team chat','a changed grant cannot leave the old recipient over a reset composer');
  assert.ok(keys().includes('handoff'));
  viewerProof={viewerActorUid:viewer,scope,recipientIds:[bot,reviewer]};
  api.selectPersonalHistory();
  assert.deepEqual(keys(),['first','reply','another-personal']);
  assert.equal(historyNav.textContent,'Team chat');
  roomHumans.delete(viewer);
  api.syncRoomProof();
  assert.deepEqual(keys(),[],'a roster refresh that retires the viewer clears existing personal rows');
  roomHumans.set(viewer,{uid:viewer,alias:'human:operator'});
  api.syncRoomProof();
  assert.deepEqual(keys(),['first','reply','another-personal'],'a current viewer from a new roster read restores only the verified view');
  viewerProof={viewerActorUid:stranger,scope};
  api.syncRoomProof();
  assert.deepEqual(keys(),[],'the other Chris cannot take over an existing personal view');
  viewerProof={viewerActorUid:viewer,scope};
  api.renderChannel(envelope);
  assert.deepEqual(keys(),['first','reply','another-personal']);
  api.resetConversationFocus();
  viewerProof=null;
  assert.deepEqual(keys(),[],'a paused session retires personal rows immediately without waiting for a read');
  assert.equal(historyTitle.textContent,'Team chat');
  api.selectPersonalHistory();
  api.renderChannel(envelope);
  assert.match(historyStatus.textContent,/couldn’t verify/);
  assert.ok(keys().includes('handoff'),'the user explicitly returned to Team chat');
  roomHumans.clear();roomPeers.clear();recipients.clear();viewerProof=null;
});

test('the signed-in owner reads their own messages as You; other people and bots keep their recorded names', () => {
  const viewer = 'actor_'+'a'.repeat(32), stranger = 'actor_'+'b'.repeat(32), bot = 'actor_'+'c'.repeat(32);
  roomHumans.set(viewer,{uid:viewer,alias:'human:operator'});
  roomHumans.set(stranger,{uid:stranger,alias:'human:other'});
  const engineer = {uid:bot,alias:'bot:example/engineer',short:'Engineer',fleet:'example'};
  roomPeers.set(bot,engineer); recipients.set(bot,engineer);
  const scope={workspace:'test',host:'host_'+'e'.repeat(32),fleet:'example',viewer:'viewer-grant'};
  const rec = (msg_id, ingest_seq, sender_alias, recipient_alias, sender_short, recipient_short) => ({
    msg_id,ingest_seq,sender_alias,recipient_alias,sender_short,recipient_short,
    body_words:msg_id,message_class:'chat',tx:[],occurred_at:'2026-01-01T00:00:00Z',
  });
  // The recorded names are what a connected read draws: the computer, then the account.
  const records = [
    rec('mine',1,'human:operator',engineer.alias,'Example computer / operator','Example computer / Engineer'),
    rec('reply',2,engineer.alias,'human:operator','Example computer / Engineer','Example computer / operator'),
    rec('theirs',3,'human:other',engineer.alias,'Example computer / other','Example computer / Engineer'),
    rec('elsewhere',4,'north::human:operator','north::bot:example/engineer','North / operator','North / Engineer'),
  ];
  const envelope={state:'ok',data:{threads:[{key:'target',messages:records.slice(0,3)},{key:'north::target',messages:[records[3]]}]}};
  const row = id => channel.children.find(node => node.dataset.msgId === id);
  const who = id => visible(row(id).innerHTML).split('</div>')[0];
  renderStateForRoom=()=>false;
  channel.children = [];
  api.focus({bot:'',other:''});
  // No verified viewer yet: every name stays as recorded.
  api.renderChannel(envelope);
  assert.match(who('mine'),/Example computer \/ operator/);
  assert.doesNotMatch(who('mine'),/>You</);
  // The verified viewer from the host's message grant: their own side reads You, and the row is rebuilt.
  viewerProof = {viewerActorUid:viewer,scope};
  api.syncRoomProof();
  assert.match(who('mine'),/<b>You<\/b>/);
  assert.doesNotMatch(who('mine'),/Example computer \/ operator|Human/);
  assert.match(who('reply'),/Example computer \/ Engineer/);
  assert.match(who('reply'),/→ You/);
  assert.doesNotMatch(who('reply'),/operator/);
  // Another person, and the same account name on another computer, are not this viewer.
  assert.match(who('theirs'),/Example computer \/ other/);
  assert.match(who('theirs'),/Human/);
  assert.doesNotMatch(who('theirs'),/>You</);
  assert.doesNotMatch(who('elsewhere'),/>You</);
  // The task's conversation, where the owner also writes, says the same.
  const task = visible(api.threadArticle({key:'target',messages:[records[0],records[1]]},false).innerHTML);
  assert.match(task,/You → Example computer \/ Engineer/);
  assert.match(task,/<b>You<\/b>/);
  assert.match(task,/→ You</);
  assert.doesNotMatch(task,/Example computer \/ operator/);
  // Message info says the same.
  api.openRoomInfo(infoEvent(row('mine')));
  assert.match(infoBody.innerHTML,/<dt>From<\/dt><dd>You<\/dd>/);
  assert.match(infoBody.innerHTML,/<dt>To<\/dt><dd>Example computer \/ Engineer<\/dd>/);
  info.close();
  // "You" follows the granted viewer: a changed viewer takes its own side, and none leaves every name as recorded.
  viewerProof = {viewerActorUid:stranger,scope};
  api.syncRoomProof();
  assert.match(who('mine'),/Example computer \/ operator/);
  assert.match(who('theirs'),/<b>You<\/b>/);
  viewerProof = null;
  api.syncRoomProof();
  assert.match(who('mine'),/Example computer \/ operator/);
  assert.doesNotMatch(who('theirs'),/>You</);
  // A viewer on another computer owns only that computer's records, even with the same account name.
  const north = 'north::'+viewer;
  roomHumans.set(north,{uid:north,alias:'north::human:operator'});
  viewerProof = {viewerActorUid:north,scope:{...scope,host:'north::'+scope.host}};
  api.syncRoomProof();
  assert.match(who('elsewhere'),/<b>You<\/b>/);
  assert.match(who('mine'),/Example computer \/ operator/);
  roomHumans.clear();roomPeers.clear();recipients.clear();viewerProof=null;renderStateForRoom=()=>false;
});

test('genuine paired nudge renders authored reason, accurate purpose and full raw machinery', () => {
  const t = thread('  Please check\nthis task — thanks.  '), rendered = html(t);
  assert.match(visible(rendered), /task update request/);
  assert.match(visible(rendered), /  Please check\nthis task — thanks\.  /);
  assert.doesNotMatch(visible(rendered), /task_nudge|dispatched|working…|delivered|approved/);
  assert.match(rendered, /<details><summary>Technical detail/);
  assert.ok(rendered.includes(panel.esc(t.messages[0].body)));
  assert.match(rendered, new RegExp(msg));
});

test('a room heading keeps whole characters from the first message', () => {
  const prefix = 'x'.repeat(99);
  for (const [character, tail] of [['👩🏽‍💻', ' details'], ['e\u0301', ' details'], ['界', ' details'], ['👩🏽‍💻', '']]) {
    const body = prefix + character + tail;
    const t = thread();
    t.title = t.work_item_id = null;
    t.task_events = [];
    Object.assign(t.messages[0], {emitter: 'human', message_class: 'chat', work_item_id: null, body, body_words: body});
    const rendered = html(t);
    const heading = prefix + character + (tail ? '…' : '');
    assert.ok(rendered.includes(`class="t-title">${heading}</span>`));
    assert.ok(rendered.includes(body));
  }
});

test('an assigned task uses its exact original assignment link and a plain title fallback', () => {
  const t = thread('Check this assigned task'), assignment = `asg_${'3'.repeat(32)}`;
  t.title = null; t.messages[0].assignment_id = assignment; t.task_events[0].assignment_id = assignment;
  const body = JSON.parse(t.messages[0].body); body.assignment_id = assignment;
  t.messages[0].body = t.messages[0].body_words = wire(body);
  assert.equal(api.nudgeReason(t.messages[0], t), body.reason);
  assert.match(visible(html(t)), /t-title">Check this assigned task</);
  assert.ok(html(t).includes(assignment));
  assert.doesNotMatch(visible(html(t)), /dispatched|working…/);
});

test('only receiver delivery verdict confirms receipt; submission remains unconfirmed', () => {
  for (const status of [null, 'unconfirmed', 'altered', 'truncated', 'unknown']) {
    const t = thread(); t.messages[0].delivery = status;
    assert.match(visible(html(t)), /Delivery to the lead is unconfirmed\./);
    assert.doesNotMatch(visible(html(t)), /The lead received/);
  }
  const t = thread(); t.messages[0].delivery = 'delivered'; t.messages[0].delivery_state = 'Delivered';
  assert.match(visible(html(t)), /The lead received this update request\./);
  assert.match(html(t), /receipt Delivered/);
});

test('failed transmission remains a visible failure and receiver proof takes precedence', () => {
  const t = thread(); t.messages[0].tx[0].event = 'failed';
  assert.match(visible(html(t)), /delivery bad.*failed to reach the lead/);
  t.messages[0].delivery = 'delivered';
  assert.match(visible(html(t)), /delivery ok.*The lead received/);
  for (const [delivery, warning] of [['altered', 'arrived altered'], ['truncated', 'arrived short']]) {
    t.messages[0].delivery = delivery;
    const rendered = visible(html(t));
    assert.match(rendered, new RegExp(`delivery bad.*${warning}.*Delivery to the lead is unconfirmed`));
    assert.doesNotMatch(rendered, /failed to reach|The lead received/);
  }
});

test('receipt-only refresh replaces only the affected message', () => {
  const t = thread(), otherMsg = `msg_${'3'.repeat(32)}`;
  t.messages[0].ingest_seq = 4;
  t.messages.push({ ...t.messages[0], msg_id: otherMsg, ingest_seq: 5 });
  api.renderChannel({ data: { threads: [t] } });
  const [first, next] = channel.children;
  assert.match(first.innerHTML, /Delivery to the lead is unconfirmed/);
  api.renderChannel({ data: { threads: [t] } });
  assert.equal(channel.children[0], first);
  t.messages[0].delivery = 'delivered';
  t.messages[0].delivery_state = 'confirmed by receiver';
  t.messages.reverse();
  api.renderChannel({ data: { threads: [t] } });
  const [confirmed, retained] = channel.children;
  assert.notEqual(confirmed, first);
  assert.equal(retained, next);
  assert.match(confirmed.innerHTML, /The lead received this update request/);
  api.renderChannel({ data: { threads: [t] } });
  assert.equal(channel.children[0], confirmed);
});

test('Rooms interleaves messages and exact task records in source order without jumping a reader', () => {
  const handoff = thread(), assignment = 'as_'+'a'.repeat(32);
  handoff.task_link = {task_id:wi,fleet:'example',fleet_uid:'fleet_'+'4'.repeat(32),host_uid:'host_'+'5'.repeat(32)};
  handoff.terminal = 'completed';
  const first = {...handoff.messages[0], msg_id:'first', ingest_seq:1, message_class:'chat',
    sender_alias:'human:sample', sender_short:'Sample', recipient_short:'Lead', body_words:'First question'};
  const handoffMessage = {...first,msg_id:'handoff',ingest_seq:3,sender_alias:'bot:example/lead',
    sender_short:'Lead',recipient_short:'Engineer',body_words:'Implement the change'};
  const reply = {...first,msg_id:'reply',ingest_seq:5,sender_alias:'bot:example/engineer',
    sender_short:'Engineer',recipient_short:'Reviewer',body_words:'Please review'};
  handoff.messages = [handoffMessage,reply];
  handoff.task_events = [
    {event:'completed',work_item_id:wi,assignment_id:assignment,ingest_seq:6},
    {event:'accepted',work_item_id:wi,assignment_id:assignment,ingest_seq:4},
    {event:'accepted',work_item_id:wi,assignment_id:assignment,ingest_seq:7},
    {event:'assigned',work_item_id:wi,assignment_id:assignment,ingest_seq:2},
    {event:'completed',work_item_id:wi,assignment_id:assignment,ingest_seq:8},
  ];
  const conversation = {key:'only-chat',messages:[first]};
  channel.children = [];
  api.focus({bot:'',other:''});
  api.renderChannel({state:'ok',data:{threads:[handoff,conversation]}});
  assert.deepEqual(channel.children.map(row=>row.dataset.key),['message:first','message:handoff','task::4','message:reply','task::6']);
  assert.equal(channel.scrollTop,channel.scrollHeight,'initial view at the latest record');
  assert.match(channel.children[0].innerHTML,/Sample.*[\s\S]*Human.*[\s\S]*→ Lead/);
  assert.match(channel.children[1].innerHTML,/Lead.*[\s\S]*→ Engineer/);
  assert.match(channel.children[2].innerHTML,/Task accepted/);
  assert.match(channel.children[4].innerHTML,/Task completed/);
  const original = channel.children[0];
  // Shrinking history after the dock hydrates should follow, even when a
  // refresh paints before the resize callback has a chance to run.
  channel.clientHeight = 140;
  channel.scrollTop = 300;
  latestButton.onclick();
  channel.scrollTop = 360;
  channel.onscroll();
  channel.clientHeight = 92;
  api.renderChannel({state:'ok',data:{threads:[handoff,conversation]}});
  assert.equal(channel.scrollTop,channel.scrollHeight,'hydrated dock keeps the latest record visible');
  channel.scrollTop = 55;
  channel.onscroll();
  conversation.messages.push({...first,msg_id:'new',ingest_seq:9,recipient_short:null});
  api.renderChannel({state:'ok',data:{threads:[handoff,conversation]}});
  assert.equal(channel.children[0],original);
  assert.equal(channel.scrollTop,55);
  resizeChannel();
  assert.equal(channel.scrollTop,55,'late resizing does not move a reader who scrolled back');
  assert.match(channel.children.at(-1).innerHTML,/Recipient not recorded/);
  api.focus({bot:'bot:example/lead',other:''});
  assert.ok(api.roomEntries([handoff]).every(entry=>!entry.event),'actor filter does not attribute task events');
  api.focus({bot:'',other:''});
});

test('a key notice is a plain event line in Rooms, never a message from anyone', () => {
  const room = thread();
  const notice = {...room.messages[0], emitter:'key-check', message_class:'notice', sender_alias:'system:key-check',
    sender_short:'key-check', recipient_alias:'bot:example/engineer', recipient_short:'Engineer'};
  const opened = {...notice, msg_id:'key-open', ingest_seq:1,
    body:'[key problem] EXAMPLE_KEY (fleet) does not work: rejected. Pause the work that needs it; you will be told when it works again.'};
  const ended = {...notice, msg_id:'key-end', ingest_seq:2,
    body:'[key problem ended] EXAMPLE_KEY (fleet) works again. Take up the work you paused for it.'};
  const hidden = {...notice, msg_id:'key-hidden', ingest_seq:3, body:null};
  const unsent = {...opened, msg_id:'key-unsent', ingest_seq:4, delivery:null, delivery_state:null, tx:[{event:'failed'}]};
  room.messages = [opened, ended, hidden, unsent];
  room.task_events = [];
  channel.children = [];
  api.focus({bot:'',other:''});
  api.renderChannel({state:'ok',data:{threads:[room]}});
  const rows = Object.fromEntries(channel.children.map(row=>[row.dataset.key,row]));
  for (const [id, line] of [['key-open', 'Engineer was told that EXAMPLE_KEY does not work.'],
    ['key-end', 'Engineer was told that the problem with EXAMPLE_KEY is over.'],
    ['key-hidden', 'Engineer was told about a key problem.'],
    ['key-unsent', 'Engineer could not be told that EXAMPLE_KEY does not work.']]) {
    const row = rows[`message:${id}`], classes = row.className.split(' ');
    assert.ok(classes.includes('room-task-event') && !classes.includes('msg'), id);
    assert.equal(row.children[0].textContent, line);
    assert.equal(row.innerHTML, '', 'no bubble, and no sender, is drawn');
  }
  assert.equal(keyNoticeLine({...opened, emitter:'claudlobby.message.v1'}), null);
});

test('Rooms relative times come from each record and keep ticking on unchanged rows', () => {
  const handoff = thread(), assignment = 'as_'+'b'.repeat(32), at = Date.parse('2026-01-01T00:00:00Z');
  handoff.task_link = {task_id:wi,fleet:'example',fleet_uid:'fleet_'+'4'.repeat(32),host_uid:'host_'+'5'.repeat(32)};
  handoff.messages = [{...handoff.messages[0], msg_id:'timed', ingest_seq:3, message_class:'chat',
    sender_alias:'bot:example/lead', sender_short:'Lead', recipient_short:'Engineer', body_words:'Hello',
    occurred_at:'2026-01-01T00:00:00Z'}];
  handoff.task_events = [{event:'accepted', work_item_id:wi, assignment_id:assignment, ingest_seq:4,
    occurred_at:'2026-01-01T00:00:00Z'}];
  const now = Date.now;
  try {
    channel.children = [];
    api.focus({bot:'',other:''});
    Date.now = () => at + 8_000;
    api.renderChannel({state:'ok',data:{threads:[handoff]}});
    assert.match(channel.children[0].innerHTML, /8s ago/);
    assert.match(channel.children[1].innerHTML, /8s ago/);
    // The page was idle for minutes, then repainted the same records.
    Date.now = () => at + 5 * 60_000 + 8_000;
    api.renderChannel({state:'ok',data:{threads:[handoff]}});
    assert.match(channel.children[0].innerHTML, /5m ago/, 'bubble follows its own recorded time');
    assert.match(channel.children[1].innerHTML, /5m ago/, 'task row follows its recorded occurred_at');
    // Nothing changed in the next instant: the same rows stay mounted.
    const mounted = [...channel.children];
    api.renderChannel({state:'ok',data:{threads:[handoff]}});
    assert.deepEqual(channel.children, mounted);
  } finally { Date.now = now; api.focus({bot:'',other:''}); }
});

test('Recent check-ins relabel their times when the clock moves on', () => {
  const data = {checkins:[{action:'ask', actor_short:'Lead', fleet:'example', occurred_at:'2026-01-01T00:00:00Z', reason:'r'}]};
  const now = Date.now;
  try {
    Date.now = () => Date.parse('2026-01-01T00:00:08Z');
    const early = api.checkinArticle(data);
    Date.now = () => Date.parse('2026-01-01T00:05:08Z');
    const late = api.checkinArticle(data);
    assert.match(late.innerHTML, /5m ago/);
    assert.notEqual(late.dataset.receipts, early.dataset.receipts, 'a kept check-ins article would otherwise keep its old age');
  } finally { Date.now = now; }
});

test('coming back to a visible tab repaints the chat from its kept snapshot without fetching', () => {
  const start = source.indexOf('document.addEventListener("visibilitychange"');
  const handler = source.slice(start, source.indexOf('\n});', start) + 4);
  let listener, repainted = [], fetched = 0;
  const context = {
    document: {hidden: false, addEventListener: (type, fn) => { if (type === 'visibilitychange') listener = fn; }},
    conversationSnapshot: {state:'ok', data:{threads:[]}}, currentView: 'channel',
    renderChannel: value => repainted.push(value),
    fetch: () => { fetched++; }, jget: () => { fetched++; }, scheduleRefresh: () => { fetched++; }, refreshBoards: () => { fetched++; },
    focusTimer: null, gridTimer: null, trustTimer: null, safetyTimer: null,
    clearInterval() {}, clearTimeout() {}, agentDirectoryVisible: () => false,
    $: () => ({hidden: true, dataset: {}}), setInterval: () => 0, pollGrid() {}, pollTrust() {}, openFocus() {},
  };
  runInNewContext(handler, context);
  const snapshot = context.conversationSnapshot;
  listener();
  assert.deepEqual(repainted, [snapshot]);
  assert.equal(fetched, 0);
  context.document.hidden = true; repainted.length = 0; listener();
  assert.equal(repainted.length, 0, 'a hidden tab does not repaint');
  context.document.hidden = false; context.currentView = 'grid'; listener();
  assert.equal(repainted.length, 0, 'only the chat view repaints');
});

test('maximum bounded escaped reason stays readable, malformed string boundaries stay literal', () => {
  const t = thread('漢'.repeat(16384));
  assert.equal(api.nudgeReason(t.messages[0], t), '漢'.repeat(16384));
  const bad = thread('\udc00');
  const body = JSON.parse(bad.messages[0].body); body.by = 'human:\ud800';
  bad.messages[0].body = wire(body);
  bad.task_events[0].detail = JSON.stringify({ by: body.by, reason: body.reason });
  assert.equal(api.nudgeReason(bad.messages[0], bad), null);
});

test('ordinary JSON text cannot masquerade as a task nudge even with a matching event', () => {
  for (const change of [{ message_class: 'chat' }, { command_type: 'task' }, { emitter: 'other' }]) {
    const t = thread(); Object.assign(t.messages[0], change);
    assert.equal(api.nudgeReason(t.messages[0], t), null);
    assert.ok(visible(html(t)).includes(panel.esc(t.messages[0].body)));
  }
});

test('missing, malformed, ambiguous and wrong linked task facts fall back to literal text', () => {
  const cases = [t => t.task_events = [], t => t.task_events[0].detail = '{broken',
    t => t.task_events.push({ ...t.task_events[0] }), t => t.task_events[0].work_item_id = `wi_${'9'.repeat(32)}`,
    t => t.task_events[0].assignment_id = `asg_${'9'.repeat(32)}`, t => t.task_events[0].ingest_seq--,
    t => t.task_events[0].detail = JSON.stringify({ by: 'human:other', reason: 'Any update?' }),
    t => t.messages[0].truncated = 1, t => delete t.messages[0].assignment_id,
    t => t.messages[0].body = '{broken', t => t.messages[0].work_item_id = 'legacy-task',
    t => t.messages[0].body = t.messages[0].body.replace('Any update?', '\\ud800'),
    t => t.messages[0].body = t.messages[0].body.replace('"kind":', '"kind":"chat","kind":')];
  for (const change of cases) {
    const t = thread(); change(t);
    t.messages[0].body_words = t.messages[0].body;
    assert.equal(api.nudgeReason(t.messages[0], t), null);
    const body = t.messages[0].body_words || t.messages[0].body;
    assert.ok(visible(html(t)).includes(panel.esc(body)));
  }
});

test('a nudged row that also names its workstream pairs for any non-empty ID, in every form a door minted', () => {
  const ws = `ws_${'4'.repeat(32)}`;
  // A task's own workstream (task admit); workstream open's title slug and its next free number;
  // an explicit --id in the CLI's ws- form (a slug never doubles a hyphen); and keys an imported or
  // older registry can hold, which may be any string (#2871).
  const minted = [ws, 'ws-release-review', 'ws-release-review-2', 'ws-q4--plan', 'legacy-ws', 'Q4 Plan'];
  // The ID is never shown, so shapes refused before #2871 only for their form pair too.
  const odd = [`ws_${'4'.repeat(31)}`, `ws_${'4'.repeat(33)}`, ws.toUpperCase(), `ws_${'g'.repeat(32)}`,
    ` ${ws}`, `${ws} `, `${ws}\n`, `${ws}\u0000`];
  for (const workstream_id of [...minted, ...odd]) {
    for (const detail of [{ reason: 'Any update?', by: 'human:reviewer', workstream_id },
      { workstream_id, by: 'human:reviewer', reason: 'Any update?' }]) {
      const t = thread();
      t.task_events[0].detail = JSON.stringify(detail);
      assert.equal(api.nudgeReason(t.messages[0], t), 'Any update?', JSON.stringify(detail));
    }
  }
  // Only a non-empty string names a workstream: any other value, or an empty one, still refuses.
  for (const workstream_id of [4, true, null, [ws], { id: ws }, '']) {
    const t = thread();
    t.task_events[0].detail = JSON.stringify({ reason: 'Any update?', by: 'human:reviewer', workstream_id });
    assert.equal(api.nudgeReason(t.messages[0], t), null, JSON.stringify(workstream_id));
  }
  for (const workstream_id of ['ws-release-review', 'legacy-ws']) {
    const t = thread();
    t.task_events[0].detail = JSON.stringify({ reason: 'Any update?', by: 'human:reviewer', workstream_id });
    const shown = visible(html(t));
    assert.match(shown, /task update request/);
    assert.ok(!shown.includes(panel.esc(t.messages[0].body)), workstream_id);
  }
});

test('a nudged row naming a workstream still pairs only with exactly its keys, its by and reason, and one match', () => {
  const ws = 'ws-release-review', named = { reason: 'Any update?', by: 'human:reviewer' };
  const shapes = [{ ...named, workstream: ws }, { ...named, workstream_id: ws, other: 1 },
    { reason: 'Any update?', workstream_id: ws }, { by: 'human:reviewer', workstream_id: ws },
    { ...named, by: 'human:other', workstream_id: ws }, { ...named, reason: 'Other', workstream_id: ws },
    // Key names built to collide in the sorted, comma-joined key list.
    { 'by,reason,workstream_id': ws }, { by: 'human:reviewer', 'reason,workstream_id': ws },
    { 'by,reason': 'Any update?', workstream_id: ws }];
  const notObjects = ['null', '7', '"by,reason"', '["by","reason"]'];
  for (const detail of [...shapes.map(shape => JSON.stringify(shape)), ...notObjects]) {
    const t = thread();
    t.task_events[0].detail = detail;
    assert.equal(api.nudgeReason(t.messages[0], t), null, detail);
    assert.ok(visible(html(t)).includes(panel.esc(t.messages[0].body)), detail);
  }
  const twice = thread();
  twice.task_events[0].detail = JSON.stringify({ ...named, workstream_id: ws });
  twice.task_events.push({ ...twice.task_events[0] });
  assert.equal(api.nudgeReason(twice.messages[0], twice), null);
});

test('unsafe authored text is escaped in prose, title fallback and raw evidence', () => {
  const t = thread('<img src=x onerror=alert(1)>\n<script>bad()</script>'); t.title = null;
  const rendered = html(t);
  assert.doesNotMatch(rendered, /<img|<script>/);
  assert.match(rendered, /&lt;img/); assert.match(rendered, /&lt;script&gt;/);
});

test('mixed task history shows recorded acts without deriving work from nudge delivery', () => {
  const t = thread(); t.task_events.unshift({ event: 'accepted' }, { event: 'progress' }, { event: 'progress' });
  t.task_events.push({ event: 'completed' }); t.terminal = 'completed';
  assert.match(visible(html(t)), /Task history:.*accepted.*progress.*completed/);
  assert.doesNotMatch(visible(html(t)), /dispatched|working…|>delivered</);
  assert.equal((visible(html(t)).match(/>progress</g) || []).length, 1);
});

test('task-linked chat receipt never implies assignment or work has started', () => {
  const t = thread(); Object.assign(t.messages[0], { message_class: 'chat', body: 'Ordinary <text>', body_words: 'Ordinary <text>',
    delivery: 'delivered', delivery_state: 'Delivered' });
  const rendered = visible(html(t));
  assert.match(rendered, /Ordinary &lt;text&gt;/); assert.match(rendered, /Delivered/);
  assert.doesNotMatch(rendered, /dispatched|working…|>delivered</);
  t.task_events = [{ event: 'accepted' }, { event: 'progress' }, { event: 'completed' }];
  assert.match(visible(html(t)), /Task history:.*accepted.*progress.*completed/);
});

test('captured parent-only answer on a queued task never invents dispatch or work', () => {
  // Shape captured in the 2026-10-10 synthetic browser run after its comment
  // parent left the 120-message window: answer, no direct task/assignment,
  // no command or transmission, and no task acts. IDs and prose are synthetic.
  const t = thread(); t.delivered = false; t.task_events = [];
  Object.assign(t.messages[0], { emitter: 'synthetic-reply-lineage-browser', message_class: 'answer',
    command_type: null, work_item_id: null, assignment_id: null, reply_to_msg_id: `msg_${'3'.repeat(32)}`,
    body: 'Synthetic answer <reply> & no task progress.', body_words: 'Synthetic answer <reply> & no task progress.',
    delivery: null, delivery_state: null, tx: [] });
  let rendered = visible(html(t));
  assert.match(rendered, /Synthetic answer &lt;reply&gt; &amp; no task progress/);
  assert.doesNotMatch(rendered, /t-ladder|dispatched|working…|>delivered</);
  // A later receipt proves this answer only, even if the thread is stamped delivered.
  t.delivered = true; t.messages[0].delivery = 'delivered';
  t.messages[0].delivery_state = 'Delivered';
  rendered = visible(html(t));
  assert.match(rendered, /Delivered/);
  assert.doesNotMatch(rendered, /t-ladder|dispatched|working…|>delivered</);
});

test('task-linked messages without a task dispatch render only recorded task history', () => {
  for (const message_class of ['report', 'question', 'notice', 'briefing', 'acknowledgement', 'task_request']) {
    const t = thread(); t.task_events = [];
    Object.assign(t.messages[0], { message_class, command_type: 'query',
      body: 'Recorded conversation', body_words: 'Recorded conversation',
      delivery: 'delivered', delivery_state: 'Delivered' });
    assert.doesNotMatch(visible(html(t)), /t-ladder|dispatched|working…|>delivered</, message_class);
    t.task_events = [{ event: 'accepted' }, { event: 'progress' }, { event: 'completed' }];
    t.terminal = 'completed';
    const rendered = visible(html(t));
    assert.match(rendered, /Task history:.*accepted.*progress.*completed/, message_class);
    assert.match(rendered, /Delivered/, message_class);
    assert.doesNotMatch(rendered, /dispatched|working…|>delivered</, message_class);
  }
});

test('ordinary task dispatch preserves its ladder alongside a recent answer', () => {
  const t = thread();
  Object.assign(t.messages[0], { command_type: 'task', assignment_id: `asg_${'3'.repeat(32)}`,
    body: 'Do the assigned work', body_words: 'Do the assigned work',
    delivery: 'delivered', delivery_state: 'Delivered' });
  t.messages.push({ ...t.messages[0], msg_id: `msg_${'4'.repeat(32)}`, message_class: 'answer',
    command_type: null, body: 'Reply only', body_words: 'Reply only', tx: [] });
  t.task_events = [{ event: 'accepted' }, { event: 'progress' }];
  let rendered = visible(html(t));
  assert.match(rendered, /step done [^"]*">dispatched/);
  assert.match(rendered, /step done [^"]*">delivered/);
  assert.match(rendered, />accepted<.*>progress<.*>working…</s);
  assert.doesNotMatch(rendered, /Task history:/);
  t.terminal = 'completed'; t.task_events.push({ event: 'completed' });
  rendered = visible(html(t));
  assert.match(rendered, /step done [^"]*">completed/);
  assert.doesNotMatch(rendered, /working…/);
});

test('a received reply cannot confirm an unconfirmed task dispatch', () => {
  const t = thread(); t.task_events = [];
  Object.assign(t.messages[0], { command_type: 'task', assignment_id: `asg_${'3'.repeat(32)}`,
    body: 'Do the assigned work', body_words: 'Do the assigned work',
    delivery: 'unconfirmed', delivery_state: 'delivery unconfirmed' });
  t.messages.push({ ...t.messages[0], msg_id: `msg_${'4'.repeat(32)}`, message_class: 'answer',
    command_type: null, body: 'Received reply', body_words: 'Received reply',
    delivery: 'delivered', delivery_state: 'Delivered',
    tx: [{ event: 'pane_submitted', activated: true, carrier: 'tmux', attempt_no: 1 }] });
  assert.equal(t.delivered, true); // Aggregate thread delivery belongs to the reply.
  const rendered = visible(html(t));
  assert.match(rendered, />dispatched</);
  assert.match(rendered, /delivery unconfirmed/);
  assert.match(rendered, /Received reply.*Delivered/s);
  assert.doesNotMatch(rendered, />delivered<|working…/);
  t.task_events = [{ event: 'accepted' }, { event: 'progress' }];
  assert.match(visible(html(t)), />accepted<.*>progress</s);
  assert.match(visible(html(t)), /working…/); // Recorded work is independent of delivery.
  assert.doesNotMatch(visible(html(t)), />delivered</);
});

test('confirmed task dispatch without recorded work never claims working', () => {
  const t = thread(); t.task_events = [];
  Object.assign(t.messages[0], { command_type: 'task', assignment_id: `asg_${'3'.repeat(32)}`,
    body: 'Do the assigned work', body_words: 'Do the assigned work',
    delivery: 'delivered', delivery_state: 'Delivered' });
  const rendered = visible(html(t));
  assert.match(rendered, />dispatched<.*>delivered</s);
  assert.doesNotMatch(rendered, /working…|>accepted<|>progress</);
});

if (process.env.PLANE_FEEDBACK_FIXTURE) test('canonical queued feedback receipt stays separate from task progress', async () => {
  const t = JSON.parse(await readFile(process.env.PLANE_FEEDBACK_FIXTURE, 'utf8'));
  assert.equal(t.delivered, true); // Canonical thread delivery includes the comment.
  assert.equal(t.messages[0].message_class, 'chat');
  assert.equal(t.messages[0].assignment_id, null);
  const rendered = visible(html(t));
  assert.match(rendered, /Consider &lt;this&gt; next\./);
  assert.doesNotMatch(rendered, /dispatched|working…|>delivered</);
});

if (process.env.PLANE_ACTIVITY_FIXTURE) test('actual canonical query projection renders the paired nudge', async () => {
  const t = JSON.parse(await readFile(process.env.PLANE_ACTIVITY_FIXTURE, 'utf8'));
  assert.equal(api.nudgeReason(t.messages[0], t), 'Check\nfixture <status> — please.');
  assert.match(visible(html(t)), /Check\nfixture &lt;status&gt; — please\./);
  assert.doesNotMatch(visible(html(t)), /task_nudge|dispatched|working…/);
});

function reportedThread(overrides = {}) {
  const t = thread();t.title = null;t.work_item_id = null;t.task_events = [];
  Object.assign(t.messages[0], {message_class:'report', command_type:null, work_item_id:null,
    body:'{"format":"claudlobby.report","summary":"Ready <please>"}', body_words:'Ready <please>',
    report:{state:'captured',status:'completed',percent:null,
      pr_url:'https://github.com/example/project/pull/1',pr_role:'reviewed',
      artifacts:['https://example.org/result?a=1&b=2'],issues:[],skill:null}, ...overrides});
  return t;
}

test('structured report shows readable results and reported evidence, with raw content in machinery', () => {
  const t = reportedThread(), rendered = html(t), prose = visible(rendered);
  assert.match(prose,/Completion reported/);assert.match(prose,/Ready &lt;please&gt;/);
  assert.match(prose,/PR reviewed \(reported\)/);
  assert.match(prose,/href="https:\/\/example.org\/result\?a=1&amp;b=2" target="_blank" rel="noopener noreferrer"/);
  assert.doesNotMatch(prose,/claudlobby.report|approved|verified|dispatched/);
  assert.match(rendered,/machinery raw[^>]*>.*claudlobby.report/);
  assert.equal(api.threadArticle(t,false).innerHTML,rendered);
  t.messages[0].report.status='progress';t.messages[0].report.percent=0;
  assert.match(visible(html(t)),/Progress reported · 0%/);
  t.messages[0].report.status='blocked';t.messages[0].report.percent=null;
  t.messages[0].body_words='Need your decision';
  assert.match(visible(html(t)),/Blocker reported/);assert.match(visible(html(t)),/Need your decision/);
});

test('report evidence never activates unsafe or credential-bearing URLs', () => {
  const t=reportedThread();t.messages[0].report.pr_url=null;
  const unsafe=['javascript:alert(1)','data:text/html,<script>bad</script>','file:///tmp/report',
    'https://user:secret@example.org/result','s3://example/result','https:example.org/result'];
  t.messages[0].report.artifacts=unsafe;
  const rendered=visible(html(t));
  assert.doesNotMatch(rendered,/<a |<script>/);
  for (const value of unsafe) assert.ok(rendered.includes(panel.esc(value)));
});

test('unavailable report content does not become status or evidence, legacy remains prose', () => {
  for (const state of ['withheld','truncated','invalid','unsupported']) {
    const t=reportedThread({report:{state}}), rendered=html(t);
    assert.doesNotMatch(visible(rendered),/Ready|claudlobby.report|Completion reported|<a /);
    assert.match(visible(rendered),/Report unavailable from/);
    assert.match(rendered,/machinery raw/);
  }
  assert.match(visible(html(reportedThread({report:{state:'legacy'},body_words:'Historical report'}))),/Historical report/);
  assert.doesNotMatch(visible(html(reportedThread({report:undefined}))),/Completion reported|PR reviewed/);
});


test('the attention section distinguishes a paused task from a question for the reader', async () => {
  const shell = await readFile(new URL('../claudlobby/plane/ui/index.html', import.meta.url), 'utf8');
  assert.match(shell, /<h2>Needs attention <span id="attn-count"/);
  const reasons = source.slice(source.indexOf('const WHY ='), source.indexOf('// An OUTSTANDING nudge'));
  const describe = runInNewContext(reasons + '\nattentionWhy', {...panel, ago: () => '5m ago'});
  const blocked = {attention: true, attention_reason: ['blocked_waiting']};
  const paused = describe(blocked);
  assert.match(paused, /Work paused — <small>/);
  assert.match(paused, /Open the task to read the latest update\./);
  assert.doesNotMatch(paused, /waiting on you|claudlobby --/);
  assert.match(describe({...blocked, attention_since: '2026-01-01T00:00:00Z'}), /Work paused 5m ago/);
  const overdue = describe({...blocked, attention_reason: ['overdue', 'blocked_waiting'],
    attention_since: '2026-01-01T00:00:00Z'});
  assert.match(overdue, /Work paused — <small>/);
  const asked = describe({attention: true, attention_reason: ['escalated'], attention_question: 'Which step needs review?'});
  assert.match(asked, /needs you: Which step needs review\?/);
});

test('permission attention opens the existing task and clears after a fresh decided read', () => {
  const boardSource = source.slice(source.indexOf('// WHY a card needs you'), source.indexOf('function railRow('));
  const nodes = Object.fromEntries(['attention', 'tasks', 'attn-count'].map(id => [id, {innerHTML: '', hidden: false}]));
  const board = runInNewContext(`${rendering}\n${boardSource}\n({renderTasks})`, {
    ...panel, taskPermissionSummary, renderState: () => false, document: {
      getElementById: id => nodes[id], documentElement: {style: {setProperty() {}}},
    },
  });
  const row = {task_id: 'workshop::' + wi, fleet: 'web', title: 'Release signup', state: 'queued', resolved: true,
    attention: true, attention_reason: ['permission_pending'], permission_pending: 2};
  board.renderTasks({data: {tasks: [row]}});
  assert.match(nodes.attention.innerHTML, /2 permission requests need review/);
  assert.match(nodes.attention.innerHTML, /open the task for its status/);
  assert.match(nodes.attention.innerHTML, /data-task-open="workshop::wi_/);
  assert.match(nodes.attention.innerHTML, /data-task-fleet="web"/);
  assert.equal(nodes['attn-count'].textContent, 1);
  board.renderTasks({data: {tasks: [{...row, permission_incomplete: true,
    attention_reason: ['permission_pending', 'permission_unavailable']}]}});
  assert.match(nodes.attention.innerHTML, /At least 2 permission requests need review\. Permission history is incomplete/i);
  assert.equal((nodes.attention.innerHTML.match(/permission history is incomplete/gi) || []).length, 1);
  assert.equal((nodes.attention.innerHTML.match(/open the task/gi) || []).length, 1);
  board.renderTasks({data: {tasks: [{...row, attention_reason: ['permission_unavailable'], permission_pending: 0}]}});
  assert.match(nodes.attention.innerHTML, /permission history is incomplete/);
  assert.doesNotMatch(nodes.attention.innerHTML, /no tasks need attention/);
  board.renderTasks({data: {tasks: [{...row, attention: false, attention_reason: [], permission_pending: 0}]}});
  assert.match(nodes.attention.innerHTML, /no tasks need attention/);
  assert.doesNotMatch(nodes.tasks.innerHTML, /permission requests need review/);
});

function taskCardHarness() {
  const boardSource = source.slice(source.indexOf('// WHY a card needs you'), source.indexOf('function railRow('));
  const nodes = Object.fromEntries(['attention', 'tasks', 'attn-count'].map(id => [id, {innerHTML: '', hidden: false}]));
  const board = runInNewContext(`${rendering}\n${boardSource}\n({renderTasks})`, {
    ...panel, document: {
      getElementById: id => nodes[id], documentElement: {style: {setProperty() {}}},
    },
  });
  return {board, nodes};
}

test('task card titles keep whole characters at the 160-character boundary', () => {
  const {board, nodes} = taskCardHarness();
  const first = '<note> ' + 'a'.repeat(152) + '👩🏽‍💻';
  for (const tail of ['', ' details']) {
    const row = {task_id:wi, fleet:'example', title:first + tail, state:'queued', resolved:true, attention:false};
    board.renderTasks({state:'ok', data:{tasks:[row], issue_count:0, truncated:false}});
    assert.ok(nodes.tasks.innerHTML.includes('>' + panel.esc(first) + (tail ? '…' : '') + '</button>'));
  }
});

test('without a segmenter plain headings stay short and Unicode and full results are preserved', () => {
  const legacy = runInNewContext(panelSource.replace(/^export /gm, '') + '\n({clip, graphemePrefix})', {Intl:{}});
  const plain = 'a'.repeat(160);
  assert.equal(legacy.clip(plain + ' tail', 160), plain + '…');
  const joined = 'a'.repeat(99) + '👩🏽‍💻 résumé';
  assert.equal(legacy.clip(joined, 100), joined);
  assert.equal(legacy.graphemePrefix(plain + ' tail', 160), plain + ' tail');
});

test('task-specific partial coverage cannot become a clear empty board and preserves readable task rows', () => {
  const {board, nodes} = taskCardHarness();
  // Other endpoints can remain healthy; this envelope alone defines task coverage.
  const env = {state:'ok',data:{tasks:[],issue_count:0,truncated:false,
    coverage:{total:2,reachable:1,partial:true}}};
  board.renderTasks(env);
  assert.match(nodes.attention.innerHTML,/1\/2 sources/);
  assert.match(nodes.attention.innerHTML,/Attention status is incomplete/);
  assert.match(nodes.attention.innerHTML,/no tasks need attention in readable sources/);
  assert.match(nodes.tasks.innerHTML,/no other tasks in readable sources/);
  assert.equal(nodes['attn-count'].hidden,false);
  assert.equal(nodes['attn-count'].textContent,'!');
  const row={task_id:'workshop::'+wi,fleet:'workshop / web',title:'Readable task history',state:'queued',resolved:true,attention:false};
  env.data.tasks=[row];board.renderTasks(env);
  assert.match(nodes.tasks.innerHTML,/Readable task history/);
  assert.match(nodes.tasks.innerHTML,/data-task-open="workshop::wi_/);
  env.data.tasks=[{...row,attention:true}];board.renderTasks(env);
  assert.match(nodes.attention.innerHTML,/Readable task history/);
  assert.match(nodes.attention.innerHTML,/1\/2 sources/);
  assert.equal(nodes['attn-count'].textContent,1);
  env.data.coverage={total:2,reachable:2,partial:false};board.renderTasks(env);
  assert.doesNotMatch(nodes.attention.innerHTML,/Attention status is incomplete|1\/2 sources/);
  assert.equal(nodes['attn-count'].title,'');
  board.renderTasks({state:'unavailable',remediation:'Task records could not be read.'});
  assert.equal(nodes['attn-count'].hidden,true);
  assert.doesNotMatch(nodes.tasks.innerHTML,/st-idle|no other tasks/);
});

test('older task browsing survives polls, deduplicates qualified rows and refreshes explicitly',async()=>{
  const nodes=Object.fromEntries(['attention','tasks','attn-count','task-load-older','task-refresh','task-history-count'].map(id=>[id,{innerHTML:'',hidden:false,disabled:false}]));
  const document={activeElement:null,getElementById:id=>nodes[id],documentElement:{style:{setProperty(){}}}};
  const boardSource=source.slice(source.indexOf('// WHY a card needs you'),source.indexOf('function railRow('));
  const row=(id,title)=>({task_id:id,fleet:'north / web',title,state:'queued',attention:false,current_assignment:null,assignment_count:0});
  const env=(tasks,cursor,next,window='same')=>({state:'ok',data:{tasks,issue_count:0,truncated:!!next,task_page:{version:1,cursor,next_cursor:next,window}}});
  const recent=env([row('north::'+wi,'Recent')],null,'older');let calls=0,refreshes=0,returnBoard=null;
  const board=runInNewContext(`${rendering}\n${boardSource}\n({renderTasks,loadOlderTasks,acceptTaskPoll,refreshTaskHistory})`,{...panel,document,
    workLoop:{updateTaskReturn(value){returnBoard=value;},clearTaskReturn(){returnBoard=null;}},
    sessionPaused:false,sessionEpoch:1,currentFleet:'all',fleetQuery:()=>'',refreshBoards(){refreshes++;},
    async jget(url){calls++;assert.equal(url,'/api/tasks?cursor=older');return env([row('north::'+wi,'Repeated'),row('south::'+wi,'Older peer')],'older',null);}});
  board.renderTasks(recent);assert.equal(nodes['task-load-older'].hidden,false);
  assert.match(nodes['task-history-count'].textContent,/^1 task loaded\./);
  await board.loadOlderTasks();assert.equal(calls,1);
  assert.match(nodes['task-history-count'].textContent,/^2 tasks loaded\./);
  assert.match(nodes.tasks.innerHTML,/Recent/);assert.match(nodes.tasks.innerHTML,/Older peer/);assert.doesNotMatch(nodes.tasks.innerHTML,/Repeated/);
  assert.deepEqual(Array.from(returnBoard.data.tasks, task => task.title), ['Recent','Older peer']);
  const loaded = returnBoard;
  board.acceptTaskPoll(env([row('north::new','Polled')],null,'newer'),true);
  assert.equal(returnBoard,loaded);
  assert.match(nodes.tasks.innerHTML,/Older peer/);assert.doesNotMatch(nodes.tasks.innerHTML,/Polled/);
  assert.match(nodes['task-history-count'].textContent,/Browsing loaded history/);
  board.refreshTaskHistory();assert.equal(refreshes,1);assert.equal(returnBoard,null);assert.doesNotMatch(nodes.tasks.innerHTML,/Older peer/);
  board.renderTasks(recent);await board.loadOlderTasks();board.acceptTaskPoll(env([row('north::new','New admission')],null,null,'changed'),true);
  assert.doesNotMatch(nodes.tasks.innerHTML,/Older peer/);assert.match(nodes.tasks.innerHTML,/New admission/);
});

test('task filters use exact assignees locally, preserve warning/count truth and keep missing selections explicit',()=>{
  const nodes=Object.fromEntries(['attention','tasks','attn-count','task-filter-status','task-filter-assignee','task-filter-reset','task-filter-count'].map(id=>[id,{innerHTML:'',value:'',hidden:false,disabled:false}]));
  const document={activeElement:nodes['task-filter-assignee'],getElementById:id=>nodes[id],documentElement:{style:{setProperty(){}}}};
  const boardSource=source.slice(source.indexOf('// WHY a card needs you'),source.indexOf('function railRow('));
  const board=runInNewContext(`${rendering}\n${boardSource}\n({renderTasks,taskAssigneeKey,resetTaskFilters})`,{...panel,document,fleets:[{alias:'north / web',display_label:'Workshop / Web app'}]});
  const row={task_id:'north::'+wi,fleet:'north / web',title:'North active',state:'active',attention:true,current_assignment:{assignee_uid:'north::actor_1',assignee_short:'Engineer'}};
  const peer={...row,task_id:'south::'+wi,fleet:'south / web',title:'South active',current_assignment:{assignee_uid:'south::actor_1',assignee_short:'Engineer'}};
  const complete={...row,task_id:'north::done',title:'North result',state:'completed',attention:false,current_assignment:null,assignment_history:[row.current_assignment]};
  const env={state:'ok',data:{tasks:[row,peer,complete],issue_count:1,truncated:true,limit:200,coverage:{total:3,reachable:2,partial:true}}};
  board.renderTasks(env);
  const assignee=nodes['task-filter-assignee'],status=nodes['task-filter-status'];
  assert.match(assignee.innerHTML,/Engineer · Workshop \/ Web app/);assert.doesNotMatch(assignee.innerHTML,/>Engineer · north \/ web</);
  assignee.value=board.taskAssigneeKey(row);assignee.onchange();
  assert.match(nodes.attention.innerHTML,/North active/);assert.doesNotMatch(nodes.attention.innerHTML,/South active/);
  assert.match(nodes.tasks.innerHTML,/North result/);assert.equal(nodes['attn-count'].textContent,2);
  assert.match(nodes['task-filter-count'].textContent,/2 of 3 loaded task records/);assert.match(nodes['task-filter-count'].textContent,/Filters don’t change the attention count for loaded tasks/);
  env.data.task_page = {version:1, next_cursor:'older'};
  board.renderTasks(env);
  assert.doesNotMatch(nodes['task-filter-count'].textContent,/Choose Load older work/);
  assert.match(nodes.attention.innerHTML,/2\/3 sources|Showing the newest 200/);assert.match(nodes.attention.innerHTML,/task-history issue/);
  status.value='blocked';status.onchange();
  assert.match(nodes['task-filter-count'].textContent,/0 of 3 match\. Choose Load older work/);
  for (const page of [{version:1, next_cursor:null}, {version:2, next_cursor:'older'}]) {
    env.data.task_page = page;
    board.renderTasks(env);
    assert.doesNotMatch(nodes['task-filter-count'].textContent,/Choose Load older work/);
  }
  assert.match(nodes.attention.innerHTML,/no matching recorded tasks/);assert.match(nodes.tasks.innerHTML,/no matching recorded tasks/);
  assert.doesNotMatch(nodes.attention.innerHTML,/no tasks need attention/);
  const selected=assignee.value;env.data.tasks=[peer];board.renderTasks(env);
  assert.equal(assignee.value,selected);assert.match(assignee.innerHTML,/Selected assignee — not in this snapshot/);
  assert.equal(status.value,'blocked');assert.equal(document.activeElement,assignee);
  env.data.tasks=[];board.renderTasks(env);assert.match(nodes.tasks.innerHTML,/no matching recorded tasks/);
  nodes['task-filter-reset'].onclick();assert.equal(nodes['task-filter-count'].hidden,true);
  env.data.tasks=[peer];board.renderTasks(env);
  nodes['task-filter-reset'].onclick();assert.equal(assignee.value,'');assert.equal(status.value,'');assert.match(nodes.attention.innerHTML,/South active/);
  board.renderTasks({state:'unavailable',remediation:'Task records unavailable'});
  assert.equal(assignee.disabled,true);assert.equal(status.disabled,true);assert.match(nodes.tasks.innerHTML,/Task records unavailable/);
  assert.doesNotMatch(nodes.tasks.innerHTML,/no matching recorded tasks|no other tasks/);
  board.renderTasks(env);assignee.value=board.taskAssigneeKey(peer);assignee.onchange();board.resetTaskFilters();
  assert.equal(assignee.value,'');assert.equal(status.value,'');assert.equal(assignee.disabled,true);
});

test('objective progress uses recorded membership in one team and stays honest about the loaded window', () => {
  const ids = ['attention', 'tasks', 'attn-count', 'task-filter-status', 'task-filter-assignee', 'task-filter-reset',
    'task-filter-count', 'task-objective-filter', 'task-filter-objective', 'task-objective-progress'];
  const nodes = Object.fromEntries(ids.map(id => [id, {innerHTML:'', value:'', hidden:true}]));
  const document = {activeElement:null, getElementById:id => nodes[id], documentElement:{style:{setProperty(){}}}};
  const fleet = {alias:'north / web', uid:'north::web-uid'};
  const otherFleet = {alias:'south / web', uid:'south::web-uid'};
  let room = 'all';
  const boardSource = source.slice(source.indexOf('// WHY a card needs you'), source.indexOf('function railRow('));
  const board = runInNewContext(`${rendering}\n${boardSource}\n({renderTasks})`, {
    ...panel, document, fleets:[fleet, otherFleet], activeRoom:() => room,
  });
  const completed = {task_id:'north::done', fleet:fleet.alias, fleet_uid:fleet.uid,
    project_key:'shared', workstream_id:'release', title:'Finished work', state:'completed', resolved:true};
  const decision = {...completed, task_id:'north::ask', title:'A recorded decision', state:'active', attention:true,
    attention_reason:['escalated']};
  const blocked = {...decision, task_id:'north::blocked', title:'Waiting on a blocker', workstream_id:'next',
    attention_reason:['blocked_waiting']};
  const foreign = {...decision, task_id:'south::ask', fleet:otherFleet.alias, fleet_uid:otherFleet.uid, title:'Other computer'};
  const stale = {...decision, task_id:'north::stale', fleet_uid:'north::old-uid', title:'Old identity for the same alias'};
  const env = {state:'ok', data:{tasks:[completed,decision,blocked,foreign,stale], truncated:true,
    task_page:{version:1,next_cursor:'older'}, coverage:{total:2,reachable:1,partial:true}}};
  const filter = nodes['task-filter-objective'], progress = nodes['task-objective-progress'];
  board.renderTasks(env);
  assert.equal(nodes['task-objective-filter'].hidden, true);

  room = fleet.alias;
  board.renderTasks(env);
  assert.equal(nodes['task-objective-filter'].hidden, false);
  filter.value = JSON.stringify(['project','shared']);
  filter.onchange();
  assert.match(progress.textContent, /3 loaded tasks.*1 completed.*1 awaiting a decision.*1 blocked/i);
  assert.match(progress.textContent, /incomplete/i);
  assert.match(nodes.attention.innerHTML, /A recorded decision|Waiting on a blocker/);
  assert.doesNotMatch(nodes.attention.innerHTML, /Other computer|Old identity for the same alias/);

  filter.value = JSON.stringify(['workstream','release']);
  filter.onchange();
  assert.match(progress.textContent, /2 loaded tasks.*1 completed.*1 awaiting a decision.*0 blocked/i);
  assert.doesNotMatch(nodes.attention.innerHTML, /Waiting on a blocker/);
  board.renderTasks({state:'unavailable'});
  assert.equal(progress.hidden, true);

  room = otherFleet.alias;
  board.renderTasks(env);
  assert.equal(filter.value,'');
  assert.equal(progress.hidden,true);
});

test('review and decisions shows resolved results and recorded asks within the selected objective', () => {
  const ids = ['attention', 'tasks', 'attn-count', 'task-filter-status', 'task-filter-assignee', 'task-filter-reset',
    'task-filter-count', 'task-objective-filter', 'task-filter-objective', 'task-objective-progress'];
  const nodes = Object.fromEntries(ids.map(id => [id, {innerHTML:'', value:'', hidden:true}]));
  const document = {activeElement:null, getElementById:id => nodes[id], documentElement:{style:{setProperty(){}}}};
  const team = {alias:'Workshop / Web app', uid:'north::web'};
  const boardSource = source.slice(source.indexOf('// WHY a card needs you'), source.indexOf('function railRow('));
  const board = runInNewContext(`${rendering}\n${boardSource}\n({renderTasks})`, {
    ...panel, document, taskPermissionSummary, fleets:[team], activeRoom:() => team.alias,
  });
  const base = {fleet:team.alias, fleet_uid:team.uid, project_key:'signup', resolved:true};
  const tasks = [
    {...base, task_id:'done', title:'Recorded result', state:'completed'},
    {...base, task_id:'ask', title:'Audience choice', state:'active', attention:true, attention_reason:['escalated']},
    {...base, task_id:'permission', title:'Requested access', state:'active', attention:true,
      attention_reason:['permission_pending'], permission_pending:1},
    {...base, task_id:'blocked', title:'Routine blocker', state:'blocked', attention:true, attention_reason:['blocked_waiting']},
    {...base, task_id:'incomplete', title:'Access state unavailable', state:'active', attention:true,
      attention_reason:['permission_unavailable'], permission_incomplete:true},
    {...base, task_id:'ambiguous', title:'Unresolved result', state:'completed', resolved:false},
    {...base, task_id:'other-project', title:'Other project result', state:'completed', project_key:'billing'},
    {...base, task_id:'other-computer', title:'Other computer result', state:'completed', fleet_uid:'south::web'},
  ];
  board.renderTasks({state:'ok',data:{tasks}});
  const objective = nodes['task-filter-objective'], status = nodes['task-filter-status'];
  objective.value = JSON.stringify(['project','signup']);
  objective.onchange();
  status.value = 'review';
  status.onchange();
  assert.match(nodes.tasks.innerHTML, /Recorded result/);
  assert.match(nodes.attention.innerHTML, /Audience choice/);
  assert.match(nodes.attention.innerHTML, /Requested access/);
  assert.doesNotMatch(nodes.tasks.innerHTML + nodes.attention.innerHTML,
    /Routine blocker|Access state unavailable|Unresolved result|Other project result|Other computer result/);
  assert.match(nodes['task-filter-count'].textContent, /3 of 8 loaded task records match/);
});

const visibleText = html => html.replace(/<[^>]*>/g, ' ').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
  .replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, '&');

function taskBoardFocusHarness(change) {
  let room = 'all';
  const document = {activeElement:null, documentElement:{style:{setProperty(){}}}};
  const body = {}; document.activeElement = body;
  const nodes = Object.fromEntries(['attention','tasks','attn-count'].map(id => [id, {
    children:[], hidden:false, isConnected:true,
    contains(node) { return this === node || this.children.some(button => button === node || button.summary === node); },
    closest() { return this.hidden ? this : null; },
    focus() { if (!this.hidden) document.activeElement=this; },
    querySelectorAll(selector) {
      return selector === '[data-task-open]' ? this.children : this.children.filter(button => button.record.open).map(button => button.summary);
    },
    set innerHTML(value) {
      for (const button of this.children) {
        button.isConnected = false;
        if (document.activeElement === button || document.activeElement === button.summary) document.activeElement = body;
      }
      const records = [...value.matchAll(/<details class="task-record"( open)?><summary data-task-record="([^"]+)"/g)];
      this.children=[...value.matchAll(/data-task-open="([^"]+)" data-task-fleet="([^"]*)"/g)].map((match, index) => {
        const card = {querySelector: () => button.summary};
        const record = {open: Boolean(records[index][1])};
        const button = {
          dataset:{taskOpen:match[1],taskFleet:match[2]}, isConnected:true,hidden:false,disabled:false,
          closest:() => this.hidden ? this : null, parentElement:card,
          focus() { if (this.isConnected && !this.hidden && !this.disabled) document.activeElement=this; },
          record,
          summary:{
            dataset:{taskRecord: visibleText(records[index][2])},
            parentElement:record,
            focus() { document.activeElement=this; },
          },
        };
        return button;
      });
      if (change==='disabled') for (const child of this.children) child.disabled=true;
    },
  }]));
  document.getElementById=id=>nodes[id];
  const boardSource=source.slice(source.indexOf('// WHY a card needs you'),source.indexOf('function railRow('));
  const syncRoom=source.slice(source.indexOf('function syncWorkRoom()'),source.indexOf('function activeRoom()'));
  const board=runInNewContext(`${rendering}\n${boardSource}\n${syncRoom}\n({renderTasks,acceptTaskPoll,resetTaskFilters,syncWorkRoom,snapshot:()=>taskSnapshot})`, {
    ...panel, document, workRoom:room, activeRoom:()=>room, workLoop:{setRoom(){}},
    showLoading() { nodes.tasks.innerHTML = ""; nodes.attention.innerHTML = ""; },
  });
  const row={task_id:'north::'+wi,fleet:'north / web',title:'Review release',state:'queued',attention:false};
  const env=tasks=>({state:'ok',data:{tasks}});
  board.renderTasks(env([row]));
  return {board, document, nodes, env, row, selectRoom: value => { room = value; }};
}

for (const change of ['same', 'lane', 'removed', 'source', 'unavailable', 'hidden', 'disabled', 'elsewhere', 'modal',
    'record-open', 'record-lane', 'record-closed', 'record-peer', 'record-reset', 'record-unavailable', 'record-elsewhere'])
test(`task board refresh preserves exact keyboard position without stealing focus: ${change}`, () => {
  const watchRecord = change.startsWith('record');
  const {board, document, nodes, env, row} = taskBoardFocusHarness(change);
  const original=nodes.tasks.children[0]; original.disabled=false;original.focus();
  if (watchRecord) { original.record.open = change !== 'record-closed'; original.summary.focus(); }
  const outside={id:change==='modal'?'task-detail-close':'work-body'};
  if (['elsewhere','modal','record-elsewhere'].includes(change)) document.activeElement=outside;
  if (change === 'record-reset') { board.resetTaskFilters(); assert.equal(original.record.open, false); }
  if (change==='hidden') nodes.tasks.hidden=true;
  const peer={...row,task_id:change==='source'?'south::'+wi:row.task_id,fleet:'south / web'};
  board.renderTasks(['unavailable','record-unavailable'].includes(change)?{state:'unavailable'}:env(['removed','source','record-peer'].includes(change)?[peer]
    : [peer,{...row,attention:['lane','record-lane'].includes(change)}]));
  if (watchRecord) {
    const buttons = [...nodes.attention.children, ...nodes.tasks.children];
    const matching = buttons.find(button => button.dataset.taskFleet === row.fleet);
    const other = buttons.find(button => button.dataset.taskFleet === peer.fleet);
    if (other) assert.equal(other.record.open,false);
    if (matching) assert.equal(matching.record.open,!['record-closed','record-reset'].includes(change));
    const expected = change === 'record-elsewhere' ? outside : ['record-peer','record-reset','record-unavailable'].includes(change) ? nodes.tasks : matching.summary;
    assert.equal(document.activeElement,expected);
    return;
  }
  if (['elsewhere','modal'].includes(change)) assert.equal(document.activeElement,outside);
  else if (['removed','source','unavailable','disabled'].includes(change)) {
    assert.equal(document.activeElement,nodes.tasks); assert.equal(nodes.tasks.tabIndex,-1);
  } else if (change==='hidden') assert.equal(document.activeElement,nodes.attention);
  else {
    assert.equal(document.activeElement,(change==='lane'?nodes.attention:nodes.tasks).children.find(button=>button.dataset.taskOpen===row.task_id&&button.dataset.taskFleet===row.fleet));
    assert.notEqual(document.activeElement,original);
    assert.equal(document.activeElement.dataset.taskFleet,row.fleet);
  }
});

for (const outcome of ['returns', 'initially-unavailable', 'refused', 'focus-moved', 'room-changed', 'session-paused'])
test(`a task record whose source is still checking: ${outcome}`, () => {
  const {board, document, nodes, row, selectRoom} = taskBoardFocusHarness();
  const peer = {...row, task_id:'south::' + wi, fleet:'south / web'};
  const reply = (tasks, status, state = 'ok') => ({state, data:{tasks,
    sources:[{key:'north',state:status}, {key:'south',state:'ok'}]}});
  const opened = nodes.tasks.children[0];
  opened.record.open = true;
  opened.summary.focus();
  const read = {};
  board.acceptTaskPoll(outcome === 'initially-unavailable' ? reply([], 'checking', 'unavailable') : reply([peer], 'checking'), false, read);
  assert.ok(!nodes.tasks.children.some(button => button.dataset.taskOpen === row.task_id));
  assert.equal(document.activeElement, nodes.tasks);
  const outside = {id:'new-focus'};
  if (outcome === 'focus-moved') document.activeElement = outside;
  if (outcome === 'room-changed') {
    selectRoom('another room');
    assert.equal(board.syncWorkRoom(), true);
    assert.equal(board.snapshot(), null, 'an implicit room change retires the filter snapshot');
  }
  if (outcome === 'session-paused') board.resetTaskFilters();
  if (outcome === 'refused') {
    board.acceptTaskPoll(reply([peer], 'denied'), true, read);
    assert.equal(nodes.tasks.children[0].record.open,false);
  }
  board.acceptTaskPoll(reply([row, peer], 'ok'), true, read);
  const [restored, other] = nodes.tasks.children;
  assert.equal(other.record.open, false);
  assert.equal(restored.record.open, ['returns','initially-unavailable','focus-moved'].includes(outcome));
  const expected = outcome === 'focus-moved' ? outside : restored.record.open ? restored.summary : nodes.tasks;
  assert.equal(document.activeElement,expected);
});

// Merge gate (document 03): once a team is ready the frame shows this connected view, so every bot-written field it
// draws must stay plain text. Each field carries markup; the rendered tag sequence must match a render of ordinary
// words, no img, a, form or input is made from it, and its literal text is visible.
const HOSTILE = '<img src=x onerror=1><a href="https://example.invalid">link</a><form><input></form>';
const tagSequence = html => [...html.matchAll(/<\/?([a-zA-Z][\w-]*)/g)].map(m => m[0].toLowerCase());
async function renderWorkingView(value) {
  const made = [], byId = new Map();
  class El {
    constructor(tag = 'div', id = '') { this.tagName = tag.toUpperCase(); this.id = id; this.children = []; this.dataset = {}; this.attributes = {};
      this.style = {setProperty(){}}; this.classList = {toggle(){}, add(){}, remove(){}, contains: () => false};
      this.hidden = false; this.disabled = false; this.value = ''; this._html = ''; this._text = ''; this.isConnected = true; made.push(this); }
    set innerHTML(v) { this._html = String(v); this._text = ''; this.children = []; } get innerHTML() { return this._html; }
    set textContent(v) { this._text = String(v); this._html = ''; this.children = []; } get textContent() { return this._text; }
    querySelectorAll() { return []; } querySelector() { return null; } addEventListener() {} removeEventListener() {}
    get firstElementChild() { return this.children[0] || null; }
    get nextElementSibling() { return this.parent?.children[this.parent.children.indexOf(this)+1] || null; }
    contains(node) { return node === this || this.children.some(child => child.contains(node)); }
    remove() { if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this),1); this.parent=null; }
    insertBefore(row,next) { row.remove(); row.parent=this; this.children.splice(next===null ? this.children.length : this.children.indexOf(next),0,row); }
    append(...nodes) { for (const n of nodes) this.children.push(...(n.tagName === '#FRAGMENT' ? n.children : [n])); }
    appendChild(n) { this.append(n); return n; } replaceChildren(...n) { this.children = []; this._html = ''; this.append(...n); }
    after() {} focus() {} scrollIntoView() {} closest() { return null; }
    showModal() { this.open=true; } close() { this.open=false; }
    setAttribute(k, v) { this.attributes[k] = String(v); } getAttribute(k) { return this.attributes[k] ?? null; } removeAttribute(k) { delete this.attributes[k]; }
  }
  const document = {activeElement: null, documentElement: new El('html'), body: new El('body'), querySelectorAll: () => [], addEventListener() {},
    getElementById: id => { if (!byId.has(id)) byId.set(id, new El('div', id)); return byId.get(id); },
    createElement: tag => new El(tag), createDocumentFragment: () => new El('#fragment')};
  const at = '2026-01-01T00:00:00Z', team = 'north / team', teamUid = 'north::fleet_' + 'b'.repeat(32);
  const lead = {uid: 'north::actor_' + 'a'.repeat(32), alias: 'north::bot:team/lead', short: value('bot name'), fleet: team, kind: 'actor', last_seen: at, provisional: false};
  const presence = {state: 'ok', data: {sources: [{key: 'north', state: 'ok', sampler_available: true, provenance: {checked_at: at}}], bots: [{alias: lead.alias, live: 'up', presence: 'working'}]}};
  const display = await import(new URL('../claudlobby/plane/ui/workspace-display.js', import.meta.url));
  const tail = source.slice(source.indexOf('function activeRoom()'), source.indexOf('const ownerSession'))
    + source.slice(source.indexOf('function roomBotPanel('));
  const view = runInNewContext(`${source.slice(0, source.indexOf('let trustTimer =')).replace(/^import .*;\n/gm, '')}\n${tail}\n`
    + '({renderFleet,renderChannel,renderTasks,renderHeader,renderSummary,renderOverview,renderFleetTabs,renderAgentDirectory,openRoomBot,pushDebugRow,openRoomInfo,roomInfoClosed,'
    + 'use(f,c){fleets=f;currentFleet=c;}})', {...panel, ...display, isWebAddress, messageNodes, document, URL, Date, conversationTaskLink,
    jget: async () => presence, createEventSource() {}, interactionApi: {dispose() {}}, localStorage: {getItem: () => null, setItem() {}},
    workLoop: {canSelectMessageRecipient: () => false, selectMessageRecipient: () => false}, refreshEquipmentAction() {}, inspectBot() {},
    setTimeout, clearTimeout, setInterval() {}, clearInterval() {}});
  view.use([{alias: team, uid: teamUid, display_label: value('team name'), bots: 1, source_state: 'ok', connection_state: 'ready'}], team);
  const message = (id, fields) => ({msg_id: `north::msg_${id.repeat(32)}`, message_class: 'chat', emitter: 'claudlobby.v1', command_type: null,
    sender_alias: lead.alias, recipient_alias: 'human:owner', work_item_id: null, assignment_id: null, ingest_seq: 1, truncated: 0,
    occurred_at: at, delivery: 'unconfirmed', delivery_state: null, tx: [], ...fields});
  const markup = [], snapshot = () => markup.push(made.map(el => el._html).join('\n'), made.map(el => panel.esc(el._text)).join('\n'));
  view.renderFleet({state: 'ok', data: {identities: [lead]}});
  view.renderFleetTabs();
  view.renderChannel({state: 'ok', data: {sources: [{key: 'north', state: 'ok'}], checkins_state: 'ok', threads: [
    {key: 't1', work_item_id: null, title: 'Chat', latest_seq: 1, repo: null, task_events: [], messages: [message('4', {
      sender_short: value('sender'), recipient_short: value('recipient'), body: value('raw body'), body_words: value('message body'),
      delivery_state: value('delivery'), ingest_seq: value('message seq')})]},
    {key: 't4', work_item_id: null, title: null, latest_seq: 4, task_events: [], messages: [message('6', {sender_short: 'lead', recipient_short: 'owner',
      body: null, body_words: null, body_bytes: value('body bytes')})]},
    {key: 't2', work_item_id: null, title: null, latest_seq: 2, task_events: [], messages: [message('5', {sender_short: 'lead', recipient_short: 'owner',
      body: value('first line'), body_words: null, report: {state: 'captured', status: 'progress', percent: null, pr_role: 'authored',
        pr_url: value('pr link'), artifacts: [value('artifact')], issues: [value('issue link')]}})]},
    thread(value('nudge reason'))],
    checkins: [{actor_uid: lead.uid, actor_alias: lead.alias, actor_short: value('checkin bot'), fleet: team, action: 'ask',
      reason: value('checkin reason'), rationale: value('rationale'), occurred_at: at}]}});
  for (const row of byId.get('channel').children.filter(row=>row.dataset.msgId)) {
    view.openRoomInfo({target:{closest:selector=>selector==='.room-message' ? row : null}});
    snapshot();
    byId.get('room-message-info').close();
    view.roomInfoClosed();
  }
  view.renderTasks({state: 'ok', data: {issue_count: value('issue count'), truncated: true, limit: value('task limit'), tasks: [{task_id: 'north::wi_' + '3'.repeat(32), fleet: team, title: value('task title'),
    state: 'active', attention: true, attention_reason: ['escalated', 'nudged'], attention_question: value('question'), attention_by: value('asked by'),
    attention_since: at, attention_act_reason: value('act reason'), nudged_at: at, nudged_by: value('nudged by'),
    current_assignment: {assignee_short: value('assignee'), assignee_uid: lead.uid, expected_by: null, dispatch_message_id: 'm'},
    delivery: {integrity: value('integrity')}, last_event: {event: value('last event'), occurred_at: at}, assignment_count: 1,
    resolved: false, issues: [{code: value('issue code'), blocking: true}]}]}});
  view.renderHeader({state: 'ok', data: {totals: {fleets: 1, bots: value('header bots'), working: value('working'), attention: value('need you'),
    overdue: value('overdue'), provisional: value('unconfirmed'), live_poll: value('header poll'), recorder_gaps: [{label: value('recorder gap')}]},
    coverage: {partial: true, reachable: value('reachable'), total: value('total')}, fleets: []}});
  view.renderSummary({data: {coverage: {reachable: 1, total: 1}, sources: [{label: value('summary source'), state: 'ok', summary: {daemon_serving: true}, provenance: {}}]}});
  const card = {alias: team, uid: teamUid, display_label: value('team name'), capture: value('capture'), open: value('open'),
    attention: value('attention'), overdue: value('team overdue'), bots: value('team bots'), provisional: value('provisional'),
    presence: {counts: {}, live_poll: value('overview poll')}, orphaned: value('orphaned'), orphaned_reason: value('orphaned reason', true),
    newest_report_at: at, reports_24h: value('reports 24h'), last_activity_at: at};
  view.renderOverview({state: 'ok', data: {fleets: [{...card, unacked: value('unacked'), acked_by: value('acked by'), acked_at: value('acked at', true)},
    {...card, alias: 'north / other', uid: 'north::fleet_' + 'c'.repeat(32), unacked: null, unacked_reason: value('unacked reason', true)}],
    sources: [{key: 'north', label: value('source label'), connection_state: 'ready', state: value('read state'), remediation: value('summary error')},
      {key: 'east', label: 'East', connection_state: 'ready', state: 'ok', host: {spool_files: value('spool files'), daemon_serving: true}}]}});
  view.pushDebugRow({ingested_at: at, family: value('debug family'), ingest_seq: value('debug seq')});
  view.renderAgentDirectory({state: 'ok', data: {identities: [lead], sources: [{key: 'north', label: value('source label'), state: 'ok'},
    {key: 'south', label: value('other source'), state: value('source state')}]}}, presence);
  await view.openRoomBot(lead);
  snapshot();
  view.renderChannel({state: 'unavailable', remediation: value('channel error')});
  view.renderTasks({state: 'unavailable', remediation: value('task error')});
  snapshot();
  return markup.join('\n');
}
test('bot-written text in the connected view is drawn as plain text: rooms, check-ins, tasks, roster, teams, summaries and errors', async () => {
  // Attribute-only fields (titles) are checked as escaped attribute values; the rest must also be visible text.
  const fields = new Set(), attributes = new Set();
  const hostile = await renderWorkingView((name, attribute) => { (attribute ? attributes : fields).add(name); return `${HOSTILE}·${name}`; });
  const plain = await renderWorkingView(name => `plain words·${name}`);
  assert.deepEqual(tagSequence(hostile), tagSequence(plain), 'the same elements, whatever the text');
  assert.doesNotMatch(hostile, /<(?:img|form|input)\b|<a href="https:\/\/example\.invalid"/i);
  const text = visibleText(hostile);
  assert.deepEqual([fields.size, attributes.size], [59, 3]);
  for (const name of fields) assert.ok(text.includes(`${HOSTILE}·${name}`), `${name} is visible as its literal text`);
  for (const name of attributes) assert.ok(hostile.includes(`title="${panel.esc(`${HOSTILE}·${name}`)}"`), `${name} is an escaped title`);
});

test('delivery status distinguishes an unsuccessful send from an unconfirmed one', () => {
  const boardSource = source.slice(source.indexOf('// WHY a card needs you'), source.indexOf('function railRow('));
  const nodes = Object.fromEntries(['attention', 'tasks', 'attn-count'].map(id => [id, {innerHTML: '', hidden: false}]));
  const board = runInNewContext(`${rendering}\n${boardSource}\n({renderTasks})`, {
    ...panel, document: {
      getElementById: id => nodes[id], documentElement: {style: {setProperty() {}}},
    },
  });
  const assignee = {assignee_short:'worker', expected_by:'2026-01-01T00:00:00Z'};
  const row = {task_id:wi, fleet:'example', title:'Review the checklist', current_assignment:assignee,
    state:'assigned', resolved:true, attention:true, attention_since:'2026-01-02T00:00:00Z'};
  for (const [reason, label, advice, command] of [
    ['send_failed', 'The send attempt failed', 'Open the task to see who is assigned.', 'task withdraw'],
    ['never_activated', 'The send attempt is unconfirmed', 'Open the task to check its recorded delivery status.', 'task reassign'],
  ]) {
    for (const reasons of [[reason], ['escalated', reason, 'overdue']]) {
      board.renderTasks({state:'ok', data:{tasks:[{...row, attention_reason:reasons}], issue_count:0, truncated:false}});
      const card = nodes.attention.innerHTML;
      const details = card.match(/<details class="task-record">([\s\S]*?)<\/details>/)?.[1];
      assert.ok(details, 'recovery commands start in the closed Record details');
      const shown = card.replace(/<details[\s\S]*?<\/details>/g, '');
      assert.ok(shown.includes(label + ' —'));
      assert.ok(shown.includes(advice));
      assert.doesNotMatch(shown, /claudlobby --|never delivered/);
      assert.ok(details.includes('Check the original message receipt before retrying delivery.'));
      assert.ok(details.includes('claudlobby --json ' + command));
      assert.equal(details.includes('assignment reschedule'), reasons.includes('overdue'));
      assert.equal((details.match(/task reassign/g) || []).length,
        reason === 'never_activated' || reasons.includes('overdue') ? 1 : 0);
    }
  }
  board.renderTasks({state:'ok', data:{tasks:[{...row, attention_reason:['overdue']}], issue_count:0, truncated:false}});
  const overdue = nodes.attention.innerHTML;
  assert.ok(overdue.includes('assignment reschedule ASSIGNMENT_ID --expected-by'));
  assert.doesNotMatch(overdue, /original message receipt|task withdraw/);
  board.renderTasks({state:'ok', data:{tasks:[{...row, attention:false, attention_reason:null}], issue_count:0, truncated:false}});
  assert.doesNotMatch(nodes.tasks.innerHTML, /claudlobby --|original message receipt/);
});

// 60-11: a team's empty chat says what will appear in it, in plain words; All teams keeps the general words.
test('an empty team chat says what will appear there, and no panel shows the machinery idle words',()=>{
  const channelNode={innerHTML:'',children:[],focus(){}};
  const document={documentElement:{style:{setProperty(){}}},activeElement:null,getElementById:()=>channelNode};
  let room='north / team';
  const view=runInNewContext(`${rendering}\n({renderChannel})`,{...panel,document,sessionPaused:false,conversationTaskLink,activeRoom:()=>room});
  const provenance={db:'plane.db',last_ingest_at:'2026-01-01T00:00:00Z',checked_at:'2026-01-01T00:00:00Z'};
  view.renderChannel({state:'ok',provenance,data:{threads:[]}});
  assert.match(channelNode.innerHTML,/<div class="label">No messages yet<\/div>/);
  assert.match(channelNode.innerHTML,/<div class="detail">Your team’s messages appear here\. A new team’s lead says hello first\.<\/div>/);
  // The person's empty chat carries no machinery line (source, last ingest, checked).
  assert.doesNotMatch(channelNode.innerHTML,/class="prov"|source:|last ingest|checked/);
  room='all';view.renderChannel({state:'ok',data:{threads:[]}});
  assert.match(channelNode.innerHTML,/<div class="label">Nothing here yet<\/div>/);
  assert.doesNotMatch(channelNode.innerHTML,/class="detail"|No messages yet/);
  const el={};
  assert.equal(panel.renderState(el,{state:'ok',data:[]},{idleWhenEmpty:d=>!d.length}),true);
  assert.match(el.innerHTML,/Nothing here yet/);
  for(const html of [el.innerHTML,channelNode.innerHTML,panel.stateBlock('idle')])
    assert.doesNotMatch(html,/quiet|legitimately|source is healthy/);
  assert.equal(panel.renderState(el,{state:'ok',data:[1]},{idleWhenEmpty:d=>!d.length,idleCopy:{label:'x',detail:'y'}}),false);
});

test('check-ins name the team only, never a computer id', () => {
  const row = {action:'nothing', actor_short:'team/lead', fleet:'c-0k3m9q2x7v5b1n8z4w6y2r0t / web-app', occurred_at:'2026-01-01T00:00:00Z', reason:'r'};
  const html = api.checkinArticle({checkins:[row]}).innerHTML;
  assert.match(html, /<span>web-app<\/span>/);
  assert.doesNotMatch(html, /c-0k3m9q2x/);
});

test('consecutive check-ins with the same title fold into the newest, with a count', () => {
  const at = n => `2026-01-01T0${n}:00:00Z`;
  const rows = [1, 2, 3, 4, 5].map(n => ({action:'nothing', actor_short:'lead', fleet:'web-app', occurred_at:at(n), reason:`reason ${n}`}));
  rows.push({action:'dispatch', actor_short:'lead', fleet:'web-app', occurred_at:'2026-01-01T06:00:00Z', reason:'dispatching'});
  const html = api.checkinArticle({checkins:rows}).innerHTML;
  assert.equal(html.match(/Chose not to start more work/g).length, 1);
  assert.match(html, /reason 5/);
  assert.doesNotMatch(html, /reason 4|reason 1/);
  assert.match(html, /Same as 4 earlier check-ins/);
  assert.match(html, /Selected work to dispatch/);
  assert.equal(html.match(/Same as/g).length, 1);
  const two = api.checkinArticle({checkins:rows.slice(0, 2)}).innerHTML;
  assert.match(two, /Same as 1 earlier check-in</);
});

test('check-ins from another bot or team never fold together', () => {
  const row = (uid, fleet, hour) => ({action:'nothing', actor_uid:uid, actor_short:uid, fleet, occurred_at:`2026-01-01T0${hour}:00:00Z`, reason:`${uid} ${fleet} ${hour}`});
  const html = api.checkinArticle({checkins:[row('lead', 'web-app', 1), row('reviewer', 'web-app', 2), row('lead', 'docs', 3)]}).innerHTML;
  assert.equal(html.match(/Chose not to start more work/g).length, 3);
  assert.doesNotMatch(html, /Same as/);
});

test('a request for input is never folded into another', () => {
  const rows = [1, 2].map(n => ({action:'ask', actor_short:'lead', fleet:'web-app', occurred_at:`2026-01-01T0${n}:00:00Z`, reason:`question ${n}`}));
  const html = api.checkinArticle({checkins:rows}).innerHTML;
  assert.match(html, /question 1/); assert.match(html, /question 2/); assert.doesNotMatch(html, /Same as/);
});

// A small DOM that records what is built, to prove message text becomes nodes and never markup.
function mdDocument() {
  class Node { constructor(tag) { this.tag = tag; this.children = []; this.attrs = {}; } append(...n) { this.children.push(...n); }
    replaceChildren(...n) { this.children = n; } removeAttribute(k) { delete this.attrs[k]; }
    set textContent(v) { this.children = [{text:String(v)}]; } get textContent() { return this.children.map(c => c.text ?? c.textContent).join(''); } }
  return {createElement: tag => new Node(tag), createTextNode: text => ({text})};
}
const mdShape = node => node.children.map(c => c.text !== undefined ? c.text : c.tag === 'br' ? '<br>' : `<${c.tag}>${c.children.length === 1 && c.children[0].text !== undefined ? c.children[0].text : mdShape(c).join('|')}`);
test('message bodies render bold, inline code, bullets and line breaks as nodes, and nothing else', () => {
  const doc = mdDocument(), el = doc.createElement('div');
  el.attrs['data-md'] = '';
  el.textContent = 'Done **fast** and `ok`\nnext <b>raw</b> **\n- one\n* two **b**';
  api.renderSafeMarkdownIn(doc, {querySelectorAll: selector => selector === '[data-md]' ? [el] : []});
  const lines = el.children;
  assert.deepEqual(el.attrs, {}, 'the mark is removed, so no message is redrawn from its own output');
  assert.deepEqual(lines.map(c => c.tag), ['span', 'br', 'span', 'ul']);
  assert.deepEqual(mdShape(lines[0]), ['Done ', '<strong>fast', ' and ', '<code>ok']);
  assert.equal(lines[2].textContent, 'next <b>raw</b> **', 'other markup and stray markers stay literal text');
  assert.deepEqual(lines[3].children.map(li => li.textContent), ['one', 'two b']);
  assert.deepEqual(lines[3].children[1].children.map(c => c.tag ?? 'text'), ['text', 'strong']);
});

// bot-text.js. `drawn` lists every element inside a node, in order.
const botText = await readFile(new URL('../claudlobby/plane/ui/bot-text.js', import.meta.url), 'utf8');
const message = (text, options) => { const el = mdDocument().createElement('div'); el.append(...messageNodes(mdDocument(), text, options)); return el; };
const drawn = node => node.children.flatMap(c => c.tag ? [c.tag, ...drawn(c)] : []);
const partTexts = value => visibleParts(value).map(p => p.text);

test('bot-text.js never parses HTML and brings nothing else with it', () => {
  assert.doesNotMatch(botText, /innerHTML|outerHTML|insertAdjacentHTML|setHTML|DOMParser|createContextualFragment|document\.write|srcdoc/);
  assert.doesNotMatch(botText, /^import /m);
});

test('hostile message text stays the words that were sent, with or without hidden characters written out', () => {
  for (const hostile of ['<script>alert(1)</script>', '<img src=x onerror=alert(1)>', '</div><form action=//example.invalid><input>',
    '&lt;script&gt; &#60;b&#62;', 'javascript:alert(1)', '[Approve](javascript:alert(1))', '[https://example.com](https://example.invalid)',
    '<a href="https://example.invalid">https://example.com</a>', 'https://example.com', '# Title', '![x](https://example.invalid/x.png)'])
    for (const options of [undefined, {asSent: true}]) {
      const el = message(hostile, options);
      assert.deepEqual(drawn(el), ['span'], hostile);
      assert.equal(el.textContent, hostile);
    }
  for (const [text, tags, shown] of [['**<img src=x onerror=1>**', ['span', 'strong'], '<img src=x onerror=1>'],
    ['`<script>1</script>`', ['span', 'code'], '<script>1</script>'], ['- <b>x</b>', ['ul', 'li'], '<b>x</b>']]) {
    const el = message(text);
    assert.deepEqual(drawn(el), tags); assert.equal(el.textContent, shown);
  }
});

test('broken formatting is shown as typed and never nests or runs past its line', () => {
  for (const literal of ['**open', 'open**', '****', '``', '`open', '**', '**a*b**', '-no space', '--', '    - four spaces in'])
    assert.deepEqual([drawn(message(literal)), message(literal).textContent], [['span'], literal], literal);
  assert.deepEqual(mdShape(message('**a `b** c`').children[0]), ['<strong>a `b', ' c`']);
  assert.deepEqual(mdShape(message('`a **b` c**').children[0]), ['<code>a **b', ' c**']);
  assert.deepEqual(drawn(message('**one\ntwo**')), ['span', 'br', 'span']);
  assert.deepEqual(drawn(message('- a\n\n- b\r\nc\rd')), ['ul', 'li', 'span', 'ul', 'li', 'span', 'br', 'span']);
  for (const empty of ['', null, undefined]) assert.equal(message(empty).textContent, '');
  assert.equal(message(7).textContent, '7');
});

test('very long lines are kept whole and drawn without stalling', () => {
  const started = performance.now();
  const long = 'one two '.repeat(25000);
  for (const [text, shown] of [[long, long], ['- ' + long, long], ['**a'.repeat(50000), 'a'.repeat(50000)], ['`'.repeat(200001), '`'.repeat(200001)]])
    for (const options of [undefined, {asSent: true}])
      assert.ok(message(text, options).textContent === shown, `${text.slice(0, 12)}… is drawn exactly`);
  // A bullet, a long run of spaces, then a character that ends the pattern's match.
  const spaces = '- ' + ' '.repeat(200000) + 'a\u2028b';
  assert.equal(message(spaces, {asSent: true}).textContent, spaces);
  assert.ok(performance.now() - started < 3000);
});

// The expected parts are the website's own (visibleParts in its tests/team-card.test.ts): the two must agree.
test('hidden and direction-changing characters are written out by the same list as the website', () => {
  assert.deepEqual(visibleParts('Writes the \u202Etxt.exe docs.'), [{text: 'Writes the ', mark: false}, {text: '[U+202E]', mark: true}, {text: 'txt.exe docs.', mark: false}]);
  assert.deepEqual(partTexts('a\u200Bb\u2066c\u0007'), ['a', '[U+200B]', 'b', '[U+2066]', 'c', '[U+0007]']);
  assert.deepEqual(partTexts('one\ntwo'), ['one', '[U+000A]', 'two']);
  assert.deepEqual(visibleParts('\uE000'), [{text: '[U+E000]', mark: true}]);
  assert.deepEqual(visibleParts('\u{1F469}\u200D\u{1F469}'), [{text: '\u{1F469}\u200D\u{1F469}', mark: false}], "an emoji's joiner stays");
  for (const filler of ['\u3164', '\u115F', '\u1160', '\uFFA0']) assert.deepEqual(visibleParts(`a${filler}b`).map(p => p.mark), [false, true, false]);
  assert.deepEqual(partTexts('x\uFE0F'), ['x', '[U+FE0F]']);
  assert.deepEqual(partTexts('x\u{E0100}'), ['x', '[U+E0100]']);
  assert.deepEqual(partTexts('\u1820\u180B'), ['\u1820', '[U+180B]']);
  assert.deepEqual(partTexts('e\u0301\u0302\u0303\u0304o\u0301'), ['e\u0301\u0302', '[U+0303]', '[U+0304]', 'o\u0301']);
  assert.deepEqual(visibleParts(''), []);
  assert.deepEqual(['plain words', '\u{1F469}\u200D\u{1F469}', 'e\u0301\u0302', 'e\u0301\u0302\u0303', 'x\u200Ey'].map(hasHidden), [false, false, false, true, true]);
});

test('a message writes hidden characters out inside every format, unless asked for the text as it was sent', () => {
  const text = 'a\u202Eb **c\u200Bd** `e\u2066f`\n- g\u00ADh\ttab';
  const el = message(text);
  assert.equal(el.textContent, 'a[U+202E]b c[U+200B]d e[U+2066]f' + 'g[U+00AD]h[U+0009]tab');
  assert.deepEqual(drawn(el), ['span', 'span', 'strong', 'span', 'code', 'span', 'ul', 'li', 'span', 'span']);
  assert.equal(el.children[0].children[1].className, 'text-mark');
  const sent = message(text, {asSent: true});
  assert.equal(sent.textContent, 'a\u202Eb c\u200Bd e\u2066f' + 'g\u00ADh\ttab');
  assert.deepEqual(drawn(sent), ['span', 'strong', 'code', 'ul', 'li']);
  // Splitting stacked accents across formats does not start the count again.
  assert.equal(message('e\u0301\u0302**\u0303**`\u0304`').textContent, 'e\u0301\u0302[U+0303][U+0304]');
  // A bullet drops the spaces around it, so it is not a bullet when one of them is hidden.
  assert.equal(message('-\uFEFF x').textContent, '-[U+FEFF] x');
  assert.deepEqual(drawn(message('-\uFEFF x', {asSent: true})), ['ul', 'li']);
});

test('plain text is one isolated element holding the words, whatever they are', () => {
  for (const value of ['<script>alert(1)</script>', '**not bold** `x`', 'https://example.com', 'שלום'])
    assert.deepEqual(mdShape({children: [plainText(mdDocument(), value)]}), [`<bdi>${value}`]);
  const name = plainText(mdDocument(), 'lead\u202Exe.txt');
  assert.deepEqual([drawn(name), name.textContent], [['span'], 'lead[U+202E]xe.txt']);
  assert.equal(plainText(mdDocument(), null).textContent, '');
});

test('an address is a link only when it opens the site it shows', () => {
  const link = value => webLink(mdDocument(), value);
  for (const value of ['https://example.com', 'https://example.com/a?b=1&c=%3Cx%3E#d', 'HTTP://Example.com/A', 'https://example.com:8443/', 'https://example.com:443/', 'http://example.com:80', 'https://example.com?q=https://example.invalid']) {
    const el = link(value);
    assert.deepEqual([el.tag, el.href, el.target, el.rel, el.textContent], ['a', value, '_blank', 'noopener noreferrer', value]);
  }
  for (const value of ['javascript:alert(1)', 'JaVaScRiPt:alert(1)', ' javascript:alert(1)', 'java\nscript:alert(1)', 'data:text/html,<script>1</script>', 'vbscript:x',
    'blob:https://example.com/1', 'file:///etc/hosts', 's3://bucket/key', 'https:example.com', '//example.com', 'example.com', 'https://', '', null,
    'https://example.com@example.invalid/', 'https://user:secret@example.com/', 'https://example.com\\@example.invalid/', 'https://example.com/ https://example.invalid',
    '[https://example.com](https://example.invalid)']) {
    assert.equal(isWebAddress(value), false, String(value));
    assert.equal(link(value).tag, 'bdi', String(value));
  }
  // These pass the page's older check, but show one site and open another, or hide part of the address.
  for (const [value, shown] of [['https://ex\u0430mple.com/', 'https://ex\u0430mple.com/'], ['https://\uFF45xample.com/', 'https://\uFF45xample.com/'],
    ['https://exam\u00ADple.com/', 'https://exam[U+00AD]ple.com/'], ['https://example.com/\u202Etxt.exe', 'https://example.com/[U+202E]txt.exe'],
    ['https://example.com/e\u0301\u0302\u0303', 'https://example.com/e\u0301\u0302[U+0303]'], ['https://example.com%2einvalid/', 'https://example.com%2einvalid/'],
    ['https://\u212A.example.com/', 'https://\u212A.example.com/'], ['https://example.com%C2%AD/', 'https://example.com%C2%AD/'],
    ['https:///example.com/', 'https:///example.com/'], ['https://example.com:/', 'https://example.com:/'], ['https://2130706433/', 'https://2130706433/']]) {
    assert.deepEqual([isWebAddress(value), opensAsShown(value)], [true, false], value);
    assert.deepEqual([link(value).tag, link(value).textContent], ['bdi', shown]);
  }
});
