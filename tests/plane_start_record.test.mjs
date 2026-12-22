// Starting a team or linking Claude is saved before it is sent, so a closed tab can pick it up, and a second start is
// refused (plane/ui/start-record.js). No page here: storage, the clock and new IDs are passed in, and a "tab" is one record
// over storage that every tab shares. Closing a tab is dropping its record; opening one is making a new record.
import assert from 'node:assert/strict';
import test from 'node:test';
import {readFile} from 'node:fs/promises';
import {createStartRecord, createSigninRecord} from '../claudlobby/plane/ui/start-record.js';

const id = n => `00000000-0000-4000-8000-${String(n).padStart(12,'0')}`;
const NOW = 1800000000;
const request = {generation:id(9),request_id:id(10),config_fingerprint:'a'.repeat(64),source_revision:'b'.repeat(40)};
const other = {...request,request_id:id(11)};
const approval = {version:2,generation:request.generation,request:null,launch_reserved:false,expires_at:NOW+3600};
const plan = {...request,version:2,expires_at:NOW+600};
const status = extra => ({...request,version:2,state:'quiesce',launch_reserved:false,config_committed:false,health_errors:{},...extra});
const DONE = {state:'done',launch_reserved:true,config_committed:true};
const ask = extra => ({approval,goal:'Improve tests',signinReady:true,...extra});

// One browser's storage: every tab reads and writes the same rows. log holds each write, in order with what is sent.
function browser(rows = []) {
  const saved = new Map(rows), log = [];
  return {saved, log, storage:{getItem:key => saved.get(key) ?? null, setItem:(key,value) => { log.push(['save',key]); saved.set(key,value); }},
    json:key => JSON.parse(saved.get(key))};
}
const team = (b, options = {}) => createStartRecord({storage:() => b.storage,storageKey:'team',now:() => NOW,...options});
// A tab that previewed its team and may launch it.
function previewed(b, options) { const tab = team(b,options); tab.preview(ask()); tab.prepared(plan); return tab; }
// What a page may offer about starting a team, from the two refusals and the request kept, as the module's header says.
const offers = (tab, asked = ask()) => tab.launchRefusal(asked) === null ? 'launch' : tab.previewRefusal(asked) === null ? 'preview'
  : tab.pending ? 'check' : 'nothing';

test('a launch is saved before its identifiers are handed out to send, and only identifiers are saved', () => {
  const b = browser(), tab = previewed(b);
  assert.equal(offers(tab),'launch');
  b.log.length = 0;
  const sent = tab.launch(ask()); b.log.push(['send',sent]);
  assert.deepEqual(b.log,[['save','team'],['send',request]]);
  assert.deepEqual(b.json('team'),{version:2,pending:request,conflicts:[],legacy:[]},'no goal, plan or approval is kept');
  assert.deepEqual([...b.saved.keys()],['team']);
});

test('tab closed between saving and sending: the next tab checks that request and starts no other', () => {
  const b = browser(); previewed(b).launch(ask()); // closed here, before anything was sent
  const next = team(b);
  assert.deepEqual(next.pending,request);
  assert.equal(offers(next),'check');assert.equal(next.unconfirmed,true,'nothing the computer said this visit confirms it');
  assert.equal(next.launchRefusal(ask()),'already_started');assert.equal(next.launch(ask()),null);
  assert.equal(next.previewRefusal(ask()),'already_started');
  // The computer never got it: its approval read still holds the request, unreserved, beside the plan it prepared.
  assert.equal(next.follow({...approval,request}),false);
  assert.equal(next.unconfirmed,false);assert.equal(offers(next),'check','the request alone launches nothing');
  next.offer(plan,'Improve tests');
  assert.equal(offers(next),'launch');
  assert.deepEqual(next.launch(ask()),request,'the very same request, never a new one');
});

test('reply lost after sending: neither this tab nor a new one launches again; the status answer settles it', () => {
  const b = browser(), tab = previewed(b); tab.launch(ask()); // sent, no answer
  assert.equal(offers(tab),'check');
  assert.equal(tab.launchRefusal(ask()),'already_started');assert.equal(tab.launch(ask()),null);
  const next = team(b);
  next.status(status({launch_reserved:true}),approval);
  assert.equal(offers(next),'check');assert.equal(next.launch(ask()),null);assert.equal(next.launched(),false);
  next.status(status(DONE),approval);
  assert.equal(next.launched(),true);assert.equal(next.launch(ask()),null);
  assert.deepEqual(next.pending,request,'the same identifiers throughout');
});

test('second start from another tab: a tab opened after the first launch is refused both a preview and a launch', () => {
  const b = browser(); previewed(b).launch(ask());
  const second = team(b);
  assert.equal(second.previewRefusal(ask()),'already_started');assert.equal(second.launchRefusal(ask()),'already_started');
});

test('second start from a tab that was already open: it takes up the request the computer names, and keeps its own beside it', () => {
  const b = browser(), first = team(b), second = team(b);
  assert.equal(second.previewRefusal(ask()),null,'it knows nothing of the first tab yet; the computer refuses its second preview');
  assert.equal(second.previewRefusal(ask({held:true})),'preview_held','once it knows the computer holds one, so does this page');
  first.preview(ask());first.prepared(plan);first.launch(ask());
  second.follow({...approval,request,launch_reserved:true});
  assert.deepEqual(second.pending,request);assert.equal(second.launch(ask()),null);
  const elsewhere = browser(), told = team(elsewhere); // another browser started it: this one keeps it from the computer's word
  assert.equal(told.previewRefusal(ask({approval:{...approval,launch_reserved:true}})),'already_started');
  told.follow({...approval,request});assert.deepEqual(elsewhere.json('team').pending,request);
  assert.deepEqual(team(elsewhere).pending,request);
  const moved = previewed(browser());moved.follow({...approval,request:other});
  assert.equal(moved.launchRefusal(ask()),'already_started','a plan for another request than the one now kept launches nothing');
  const losing = team(browser([['team',JSON.stringify(other)]]));
  losing.follow({...approval,request});
  assert.deepEqual(losing.pending,request);assert.deepEqual(losing.conflicts,[other],'its own identifiers are not lost');
  // Two tabs that show the same prepared plan can both launch it: they send one identical request, which counts once.
  const left = team(browser()), right = team(browser());
  for (const tab of [left,right]) { tab.follow({...approval,request}); tab.offer(plan,'Improve tests'); }
  assert.deepEqual(left.launch(ask()),right.launch(ask()));
});

test('storage unavailable: nothing is handed out to send, and the launch can be tried again once saving works', () => {
  const b = browser(), tab = previewed(b), write = b.storage.setItem;
  b.storage.setItem = () => { throw new Error('full'); };
  assert.throws(() => tab.launch(ask()),error => error.code === 'setup_storage_unavailable');
  assert.equal(offers(tab),'launch','nothing was sent, so it is still offered');
  b.storage.setItem = write;
  assert.deepEqual(tab.launch(ask()),request);
  for (const [name,storage] of [['none',() => null],['undefined',() => undefined],['read only',() => ({getItem:() => null})]]) {
    const none = createStartRecord({storage,storageKey:'team',now:() => NOW});
    assert.ok(none.preview(ask()),name);
    assert.throws(() => none.prepared(plan),error => error.code === 'setup_storage_unavailable',name);
    assert.equal(none.launch(ask()),null,name);
  }
});

test('storage that cannot be opened or read blocks every start: it may hold one already', () => {
  for (const [name,storage] of [['open',() => { throw new Error('denied'); }],['read',() => ({getItem() { throw new Error('denied'); },setItem() {}})]]) {
    const tab = createStartRecord({storage,storageKey:'team',now:() => NOW});
    assert.equal(tab.blocked,true,name);assert.equal(offers(tab),'nothing',name);
    assert.equal(tab.previewRefusal(ask()),'blocked',name);assert.equal(tab.launchRefusal(ask()),'blocked',name);
    assert.equal(tab.preview(ask()),null,name);assert.throws(() => tab.prepared(plan),name);
  }
});

test('an old saved record is still picked up, whichever version wrote it', () => {
  const sealed = {generation:id(9),plan_id:'p-'+'a'.repeat(64),request_id:id(12)};
  for (const [name,value,pending,conflicts,legacy] of [
    ['the first form, a bare request',request,request,[],[]],
    ['the second form, with no version',{pending:request,conflicts:[other]},request,[other],[]],
    ['today\'s form',{version:2,pending:request,conflicts:[other],legacy:[]},request,[other],[]],
    ['a sealed request',sealed,null,[],[sealed]],
    ['a sealed request inside the second form',{pending:sealed,conflicts:[other,sealed]},null,[other],[sealed]]]) {
    const b = browser([['team',JSON.stringify(value)]]), tab = team(b);
    assert.deepEqual(tab.pending,pending,name);assert.deepEqual(tab.conflicts,conflicts,name);assert.deepEqual(tab.legacy,legacy,name);
    assert.equal(offers(tab),pending ? 'check' : 'nothing',name);
    assert.equal(tab.launch(ask()),null,name);
    assert.equal(tab.previewRefusal(ask()),legacy.length ? 'blocked' : 'already_started',name);
    assert.deepEqual(b.log,[],'reading it rewrites nothing');
  }
});

test('a saved record this page cannot understand blocks every start and is left as it was', () => {
  for (const text of ['not json','[]','7',JSON.stringify({...request,extra:1}),JSON.stringify({version:3,pending:request,conflicts:[],legacy:[]}),
    JSON.stringify({version:2,pending:request,conflicts:Array(17).fill(other),legacy:[]}),JSON.stringify({version:2,pending:{...request,request_id:'x'},conflicts:[],legacy:[]}),
    JSON.stringify(request)+' '.repeat(8192)]) {
    const b = browser([['team',text]]), tab = team(b);
    assert.equal(offers(tab),'nothing',text.slice(0,60));assert.equal(tab.previewRefusal(ask()),'blocked');
    assert.equal(tab.preview(ask()),null);assert.throws(() => tab.prepared(plan));
    assert.throws(() => tab.follow({...approval,request}),error => error.code === 'setup_storage_unavailable');assert.equal(tab.launch(ask()),null);
    assert.equal(b.saved.get('team'),text,'never overwritten');
  }
});

test('a computer set up again holds no earlier request: it is set aside, saved first, and never launched', () => {
  const b = browser(); previewed(b).launch(ask());
  const tab = team(b), again = {...approval,generation:id(20)};
  assert.equal(tab.follow({...approval}),false,'no request under the same approval never proves the kept one vanished');
  assert.deepEqual(tab.pending,request);
  assert.equal(tab.follow(again),true);
  assert.equal(tab.pending,null);assert.deepEqual(tab.conflicts,[request]);
  assert.deepEqual(b.json('team'),{version:2,pending:null,conflicts:[request],legacy:[]});
  assert.equal(offers(tab,ask({approval:again})),'preview');assert.equal(tab.launch(ask({approval:again})),null);
  // A browser that cannot save keeps it exactly as it was.
  const full = browser(); previewed(full).launch(ask());
  const kept = team(full); full.storage.setItem = () => { throw new Error('full'); };
  assert.throws(() => kept.follow(again),error => error.code === 'setup_storage_unavailable');
  assert.deepEqual(kept.pending,request);assert.deepEqual(kept.conflicts,[]);
});

test('conflicting identifiers stay at 16: a request set aside drops the oldest, one that would hide another is refused', () => {
  const older = Array.from({length:16},(_,i) => ({...request,request_id:id(200+i)}));
  const rows = [['team',JSON.stringify({version:2,pending:other,conflicts:older,legacy:[]})]];
  const reset = team(browser(rows)); reset.follow({...approval,generation:id(20)});
  assert.deepEqual(reset.conflicts,[...older.slice(1),other]);
  const full = team(browser(rows));
  assert.throws(() => full.follow({...approval,request}));
  assert.deepEqual(full.pending,other,'the request it kept is not replaced');
});

test('a launch is refused, with its reason, once the preview or approval ended, or while sign-in is open or the goal changed', () => {
  let time = NOW; const b = browser(), tab = previewed(b,{now:() => time}); b.log.length = 0;
  assert.equal(tab.launchRefusal(ask()),null);
  assert.equal(tab.launchRefusal(ask({signinReady:false})),'signin_open');
  assert.equal(tab.launchRefusal(ask({goal:'Another goal'})),'goal_changed');
  assert.equal(tab.launchRefusal(ask({approval:null})),'no_approval');
  time = NOW+600;assert.equal(tab.launchRefusal(ask()),'preview_ended');
  time = NOW+3600;assert.equal(tab.launchRefusal(ask()),'approval_ended');assert.equal(tab.launch(ask()),null);
  tab.retire();assert.equal(tab.launchRefusal(ask()),'already_started');
  assert.deepEqual(b.log,[],'a refused launch saves nothing');
  const fresh = team(browser());
  assert.equal(fresh.launchRefusal(ask()),'not_prepared');
  assert.equal(fresh.previewRefusal(ask({approval:null})),'no_approval');
  assert.equal(fresh.previewRefusal(ask({signinReady:false})),'signin_open');
  assert.equal(fresh.previewRefusal(ask({approval:{...approval,expires_at:NOW}})),'approval_ended');
});

test('a status answer about another request, or one out of shape, changes nothing', () => {
  const b = browser(), tab = previewed(b); b.log.length = 0;
  for (const bad of [null,status({request_id:id(11)}),status({version:3}),status({state:'finished'}),status({launch_reserved:1}),
    status({health_errors:[]}),status({managed_owner:false}),status({plan_id:'p'}),status({continuation:'a\nb'})])
    assert.throws(() => tab.status(bad,approval),JSON.stringify(bad));
  assert.equal(offers(tab),'launch');assert.deepEqual(b.log,[]);
  tab.status(status(),approval);assert.equal(offers(tab),'launch','prepared and not launched');
  tab.status(status({state:'unknown'}),approval);assert.equal(offers(tab),'check','an unknown outcome is not a refusal: never launched again');
  const unhealthy = previewed(browser()); unhealthy.status(status({...DONE,health_errors:{'example.service':'down'}}),approval);
  assert.equal(unhealthy.launched(),false);
  unhealthy.status(status({...DONE,config_committed:false}),approval);assert.equal(unhealthy.launched(),false);
});

test('an answer that names no usable request is refused before anything is saved, and a missing end time is an ended one', () => {
  const b = browser([['team',JSON.stringify(other)]]), tab = team(b);
  for (const named of [{...request,request_id:'x'},{...request,extra:1},{},undefined,{...request,generation:id(20)}])
    assert.throws(() => tab.follow({...approval,request:named}),JSON.stringify(named));
  assert.throws(() => tab.follow({...approval,launch_reserved:true}),'a launch of no request');
  assert.throws(() => tab.follow({...approval,request,launch_reserved:undefined}),'an answer that does not say whether a launch was taken');
  assert.deepEqual(tab.pending,other);assert.equal(tab.unconfirmed,true);
  const fresh = browser(), first = team(fresh), named = team(browser());
  first.preview(ask());named.follow({...approval,request});
  for (const bad of [null,{...plan,request_id:'x'},{...plan,expires_at:undefined},{...plan,expires_at:'soon'},{...plan,generation:id(20)}]) {
    assert.throws(() => first.prepared(bad));assert.throws(() => named.offer(bad,'Improve tests'));
  }
  assert.throws(() => first.prepared({...plan,goal:'Another goal'}),'a plan for another goal than the one sent');
  assert.throws(() => named.offer({...plan,...other},'Improve tests'),'a plan for another request than the one named');
  assert.throws(() => team(browser()).offer(plan,'Improve tests'),'a plan no approval read named');
  assert.throws(() => team(browser()).prepared(plan),'the answer to a preview this page never sent');
  assert.equal(first.pending,null);assert.equal(first.plan,null);assert.equal(named.plan,null);
  assert.deepEqual([...b.log,...fresh.log],[]);
  assert.equal(first.previewRefusal(ask({approval:{...approval,expires_at:undefined}})),'approval_ended');
  assert.equal(previewed(browser()).launchRefusal(ask({approval:{...approval,expires_at:undefined}})),'approval_ended');
  assert.equal(claude(browser()).startRefusal({...link,expires_at:undefined}),'approval_ended');
});

test('a preview is handed out once: a lost one is not sent again until the computer says it holds none', () => {
  const b = browser(), tab = team(b);
  assert.equal(tab.preview(ask({signinReady:false})),null);
  assert.deepEqual(tab.preview(ask()),{generation:approval.generation,goal:'Improve tests'});
  assert.deepEqual(b.log,[],'the computer makes its identifiers, so there is nothing to save yet');
  assert.equal(tab.previewRefusal(ask()),'preview_held');assert.equal(tab.preview(ask()),null);
  for (const held of ['preparing','failed']) { // its reply was lost; the approval read says what became of it
    tab.follow({...approval,preview_state:held});assert.equal(tab.preview(ask()),null,held);
  }
  tab.follow({...approval,preview_state:'none'});
  assert.ok(tab.preview(ask()));
  tab.prepared(plan);assert.deepEqual(b.json('team').pending,request);
  assert.throws(() => tab.prepared(plan),'one answer for one preview');
  // The approval read may name the request before the preview's own answer arrives: they must agree.
  const early = team(browser());early.preview(ask());early.follow({...approval,request:other});
  assert.throws(() => early.prepared(plan));assert.deepEqual(early.pending,other);
});

test('an approval read that says a launch was taken withdraws Launch at once, whatever plan this page still held', () => {
  const b = browser(), tab = previewed(b), taken = {...approval,request,launch_reserved:true};
  assert.equal(tab.launchRefusal(ask({approval:taken})),'already_started','the approval itself says so');
  tab.follow(taken);
  assert.equal(tab.plan,null);assert.equal(tab.launch(ask()),null);assert.equal(tab.launch(ask({approval:taken})),null);
  assert.deepEqual(b.json('team:launch'),request,'and it is noted');
  assert.throws(() => tab.offer(plan,'Improve tests'),'a plan beside a launch that was taken is not one to launch');
  tab.follow({...approval,request});tab.offer(plan,'Improve tests');
  assert.equal(offers(tab),'launch','only the computer saying it was not launched offers it again');
  tab.status(status({launch_reserved:true}),approval);
  assert.throws(() => tab.offer(plan,'Improve tests'),'nor beside a launch status that says so');
  const moved = previewed(browser());
  assert.equal(moved.launchRefusal(ask({approval:{...approval,generation:id(20)}})),'not_prepared','a plan of another approval');
  moved.follow({...approval,request});assert.equal(moved.launch(ask()),null,'a read that shows no plan leaves none to launch');
});

test('a preview\'s answer that arrives after its launch was handed out, or taken, never offers Launch again', () => {
  const asked = () => { const tab = team(browser()); tab.preview(ask()); tab.follow({...approval,request,preview_state:'ready'}); return tab; };
  const handed = asked();handed.offer(plan,'Improve tests');assert.deepEqual(handed.launch(ask()),request);
  const told = asked();told.offer(plan,'Improve tests');told.launch(ask());told.status(status({launch_reserved:true}),approval);
  const taken = asked();taken.follow({...approval,request,launch_reserved:true}); // launched from another tab
  for (const [name,tab] of Object.entries({handed,told,taken})) {
    assert.throws(() => tab.prepared(plan),name); // the late answer
    assert.equal(tab.launchable,false,name);assert.equal(tab.launchRefusal(ask()),'already_started',name);assert.equal(tab.launch(ask()),null,name);
    assert.deepEqual(tab.pending,request,name);
  }
  const b = browser(), reset = team(b);reset.preview(ask());reset.follow({...approval,generation:id(20)}); // set up again meanwhile
  assert.throws(() => reset.prepared(plan),'an answer under an approval the computer no longer holds');
  assert.equal(reset.pending,null);assert.deepEqual(b.log,[]);
});

test('a lost connection ends the plan on show, and Launch with it; the request stays', () => {
  const tab = previewed(browser());tab.dropPlan();
  assert.equal(tab.plan,null);assert.equal(tab.launchRefusal(ask()),'already_started');assert.equal(tab.launch(ask()),null);
  assert.deepEqual(tab.pending,request);
});

test('that the computer took a launch is kept as a note beside the request, and losing the note stops nothing', () => {
  const b = browser(); const tab = previewed(b); tab.launch(ask()); tab.status(status({launch_reserved:true}),approval);
  assert.deepEqual(b.json('team:launch'),request);
  assert.deepEqual(team(b).seen,request);
  b.log.length = 0; tab.status(status({launch_reserved:true}),approval); assert.deepEqual(b.log,[],'the same word is written once');
  tab.follow({...approval,request});tab.offer(plan,'Improve tests'); // the computer shows its plan only while nothing was launched
  assert.equal(b.saved.get('team:launch'),'null');assert.equal(team(b).seen,null);
  const later = team(b);assert.equal(later.unconfirmed,true);later.confirm();assert.equal(later.unconfirmed,false);
  const none = browser([['team:launch',JSON.stringify(request)]]);team(none).forgetSeen();assert.equal(team(none).seen,null);
  for (const text of ['not json',JSON.stringify({generation:'x'})]) assert.equal(team(browser([['team:launch',text]])).seen,null);
  const full = browser(), launched = previewed(full); launched.launch(ask());
  full.storage.setItem = () => { throw new Error('full'); };
  launched.status(status({launch_reserved:true}),approval);
  assert.deepEqual(launched.seen,request);assert.equal(offers(launched),'check');
});

// Linking Claude.
const link = {generation:request.generation,request:null,provider_signin:true,expires_at:NOW+3600};
const URL_OK = 'https://claude.com/cai/oauth/authorize?code=true&state=s3cret&redirect_uri=https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback&scope=user%3Ainference';
const ENDED = {state:'needs_attention',reason:'timeout',retryable:true};
let nextId = 100;
function claude(b, options = {}) {
  return createSigninRecord({store:team(b).signinStore,launchKept:() => false,now:() => NOW,newId:() => id(nextId++),...options});
}
const says = (attempt, extra) => ({generation:attempt.generation,attempt_id:attempt.attempt_id,state:'starting',reason:null,...extra});
const refusal = () => Object.assign(new Error('refused'),{status:403});
// A tab whose sign-in the computer said may be tried again, and the attempt that ended.
function retryable(b, options) { const tab = claude(b,options), ended = tab.start(link); tab.answer(says(ended,ENDED),link); return {tab,ended}; }

test('a sign-in is saved before its ID is handed out to send', () => {
  const b = browser(), tab = claude(b);
  const attempt = tab.start(link); b.log.push(['send',attempt]);
  assert.deepEqual(b.log,[['save','team:claude'],['send',attempt]]);
  assert.deepEqual(b.json('team:claude'),{generation:link.generation,attempt_id:attempt.attempt_id});
});

test('sign-in, tab closed between saving and sending or its reply lost: this tab and the next follow that one ID', () => {
  const b = browser(), tab = claude(b), attempt = tab.start(link);
  for (const page of [tab,claude(b)]) {
    assert.deepEqual(page.attempt,attempt);assert.equal(page.state,null,'nothing is known of it until the computer answers');
    assert.equal(page.startRefusal(link),'already_started');assert.equal(page.start(link),null);
    assert.equal(page.start(link,{again:true}),null,'nor is it tried again before the computer says it may be');
    assert.equal(page.ready(link),false);
    page.answer(says(attempt,{state:'connected'}),link);assert.equal(page.ready(link),true);
    assert.equal(page.ready({...link,generation:id(20)}),false,'another approval needs its own');
  }
  assert.deepEqual(b.json('team:claude'),attempt);
  // Known limit, unchanged: if the computer never got it, it has no answer to give about this ID, and nothing here lets go
  // of it while this approval lasts. No second sign-in can start, but neither can the first.
  const unsent = browser(), kept = claude(unsent).start(link), page = claude(unsent);
  assert.equal(page.setAside(link),false);assert.equal(page.start(link),null);assert.deepEqual(page.attempt,kept);
});

test('second sign-in from another tab: one opened later is refused here; one already open is refused only by the computer', () => {
  const b = browser(), early = claude(b), first = claude(b), attempt = first.start(link);
  assert.equal(claude(b).startRefusal(link),'already_started');
  // Known limit, unchanged: a tab reads storage once, when it opens. This one asks with an ID of its own, which the
  // computer refuses, and its record replaces the first tab's until the first tab hears from the computer again.
  const own = early.start(link);
  assert.notEqual(own.attempt_id,attempt.attempt_id);assert.deepEqual(b.json('team:claude'),own);
  assert.throws(() => early.answer(says(attempt),link),'it never takes the other tab\'s sign-in for its own');
  first.answer(says(attempt),link);assert.deepEqual(b.json('team:claude'),attempt);
});

test('sign-in with storage unavailable: a failed save hands out nothing; an unreadable record blocks the step', () => {
  const b = browser(), tab = claude(b), write = b.storage.setItem;
  b.storage.setItem = () => { throw new Error('full'); };
  assert.throws(() => tab.start(link),error => error.code === 'signin_not_started');
  assert.equal(tab.attempt,null);
  b.storage.setItem = write;assert.ok(tab.start(link),'it can be started once saving works');
  const denied = claude({storage:{getItem() { throw new Error('denied'); },setItem() {}}});
  assert.equal(denied.blocked,true);assert.equal(denied.startRefusal(link),'blocked');
  const closed = createStartRecord({storage:() => { throw new Error('denied'); },storageKey:'team'}).signinStore;
  const unopened = createSigninRecord({store:closed,launchKept:() => false,now:() => NOW});
  assert.throws(() => unopened.start(link),error => error.code === 'signin_not_started');
});

test('an old or damaged sign-in record: a plain one is followed, one that makes no sense blocks the step', () => {
  const plain = {generation:id(9),attempt_id:id(12)};
  assert.deepEqual(claude(browser([['team:claude',JSON.stringify(plain)]])).attempt,plain);
  for (const bad of ['not json','{}',JSON.stringify({...plain,code:'x'}),JSON.stringify({...plain,replaces:plain.attempt_id}),
    JSON.stringify({...plain,replaces:id(13),replaced_by:id(13)}),JSON.stringify({...plain,replaced_by:7})]) {
    const b = browser([['team:claude',bad]]), tab = claude(b);
    assert.equal(tab.startRefusal(link),'blocked',bad);assert.equal(tab.start(link),null);assert.equal(b.saved.get('team:claude'),bad);
  }
  // One kept under another approval is one no call can follow: this approval's own sign-in is offered instead.
  const moved = claude(browser([['team:claude',JSON.stringify(plain)]])), next = {...link,generation:id(20)};
  moved.answer(says(plain,{state:'connected'}),link);
  for (const kept of [link,null,{...next,provider_signin:undefined},{...next,request:{...request,generation:next.generation}},{...next,request:undefined}])
    assert.equal(moved.setAside(kept),false,JSON.stringify(kept));
  assert.equal(moved.startRefusal(next),'already_started','until the computer names an approval that holds nothing, it is still followed');
  assert.equal(moved.setAside(next),true);
  assert.equal(moved.startRefusal(next),null);assert.equal(moved.state,null,'nothing of it carries over');
});

test('sign-in is refused, with its reason, without an approval that asks for it, once it ended, or beside a kept launch', () => {
  const tab = claude(browser());
  assert.equal(tab.startRefusal(null),'no_approval');assert.equal(tab.startRefusal({...link,provider_signin:undefined}),'no_approval');
  assert.equal(tab.startRefusal({...link,expires_at:NOW}),'approval_ended');
  const beside = claude(browser(),{launchKept:() => true});
  assert.equal(beside.startRefusal(link),'launch_kept');assert.equal(beside.start(link),null);
  assert.throws(() => createSigninRecord({store:team(browser()).signinStore}).start(link),'a caller that does not say cannot start one');
  assert.equal(tab.startRefusal(link,{again:true}),'not_retryable');
  let launched = false; const {tab:ended} = retryable(browser(),{launchKept:() => launched});
  assert.equal(ended.retryOffered({...link,provider_signin:'yes'}),false,'only the computer\'s exact word');
  assert.equal(ended.retryOffered(link),true);launched = true;assert.equal(ended.retryOffered(link),false,'nor beside a kept launch');
  launched = false;assert.equal(ended.failed('status',new Error('lost')),'unknown');
  assert.equal(ended.retryOffered(link),false,'after a lost check only a later answer offers it');
});

test('Try again keeps the ID it replaces, so a later tab follows whichever one the computer names, and no third', () => {
  for (const admitted of [true,false]) {
    const b = browser(), {tab,ended} = retryable(b), fresh = tab.start(link,{again:true}); // its reply is lost
    assert.deepEqual(b.json('team:claude'),{...fresh,replaces:ended.attempt_id});
    assert.equal(tab.start(link,{again:true}),null,'one new attempt for one Try again');
    const next = claude(b);assert.equal(next.unsettled,true);
    assert.throws(() => next.answer(says({...fresh,attempt_id:id(13)}),link));
    next.answer(admitted ? says(fresh) : says(ended,ENDED),link);
    assert.deepEqual(b.json('team:claude'),admitted ? fresh : {...ended,replaced_by:fresh.attempt_id});
    assert.equal(next.unsettled,!admitted);
    next.answer(says(fresh),link);assert.deepEqual(b.json('team:claude'),fresh,'the new one, once named, settles it');
  }
});

test('a Try again the computer refused, or that never left this browser, is undone here and in storage; a lost one is not', () => {
  for (const [error,undone,offered] of [[refusal(),true,false],[Object.assign(new Error('x'),{code:'signin_not_started'}),true,true],[new Error('lost'),false,false]]) {
    const b = browser(), {tab,ended} = retryable(b), fresh = tab.start(link,{again:true});
    assert.equal(tab.failed('retry',error) === 'undone',undone);
    assert.deepEqual(b.json('team:claude'),undone ? ended : {...fresh,replaces:ended.attempt_id});
    assert.equal(tab.retryOffered(link),offered,'after a refusal only the computer\'s next answer offers it');
    assert.notEqual(tab.failed('retry',error),'undone','once');
  }
  const b = browser(), {tab,ended} = retryable(b), write = b.storage.setItem;
  b.storage.setItem = () => { throw new Error('full'); };
  let failed;try { tab.start(link,{again:true}); } catch (error) { failed = error; }
  assert.equal(failed.code,'signin_not_started');assert.deepEqual(tab.attempt,ended);
  assert.equal(tab.failed('retry',failed),'undone');assert.equal(tab.blocked,true,'it cannot even keep the old one');
  b.storage.setItem = write;assert.equal(tab.start(link,{again:true}),null);
});

test('a Try again after an unsettled one lets go of the ID set aside, and takes it back when it is itself undone', () => {
  const twice = () => {
    const b = browser(), {tab,ended} = retryable(b), lost = tab.start(link,{again:true}); // its reply is lost
    tab.answer(says(ended,ENDED),link); // the computer names the ended one: the new ID is set aside, not forgotten
    return {b,tab,ended,lost,again:tab.start(link,{again:true})};
  };
  const taken = twice();taken.tab.answer(says(taken.again),link);
  assert.deepEqual(taken.b.json('team:claude'),taken.again,'nothing of the first is left once the second is named');
  const {b,tab,ended,lost,again} = twice();
  assert.deepEqual(b.json('team:claude'),{...again,replaces:ended.attempt_id});
  assert.equal(tab.failed('retry',refusal()),'undone');
  assert.deepEqual(b.json('team:claude'),{...ended,replaced_by:lost.attempt_id});
  tab.answer(says(lost),link);assert.deepEqual(b.json('team:claude'),lost,'the computer had taken the first one after all');
});

test('a failed call proves only what the computer said: which attempt to follow is never guessed from it', () => {
  const early = browser(), one = retryable(early), tried = one.tab.start(link,{again:true});
  assert.equal(one.tab.failed('status',refusal()),'reread','another call that fails meanwhile undoes nothing');
  assert.deepEqual(one.tab.attempt,tried);
  assert.equal(one.tab.failed('retry',refusal()),'undone','and does not stand in the way of the Try again\'s own answer');
  assert.deepEqual(early.json('team:claude'),one.ended);
  const b = browser(), {tab,ended} = retryable(b), fresh = tab.start(link,{again:true});
  tab.answer(says(fresh,{state:'waiting',url:URL_OK}),link); // the new one was taken: it can no longer be undone
  assert.equal(tab.failed('code',refusal()),'code_refused','the attempt still waits for a code');assert.equal(tab.state,'waiting');
  assert.equal(tab.failed('status',refusal()),'refused');assert.equal(tab.failed('retry',refusal()),'refused');
  assert.equal(tab.failed('cancel',new Error('lost')),'unknown');
  assert.deepEqual(tab.attempt,fresh);assert.deepEqual(b.json('team:claude'),fresh);
  tab.answer(says(fresh,{state:'connected'}),link);assert.equal(tab.ready(link),true);
  // A Try again whose reply was lost, in a tab opened later: a refused check says the computer may hold the other ID.
  const lost = browser(), first = retryable(lost), sent = first.tab.start(link,{again:true}), next = claude(lost);
  assert.equal(next.failed('status',refusal()),'reread','read the approval, which names the one it holds; never begin another');
  assert.equal(next.start(link),null);assert.equal(next.start(link,{again:true}),null);
  assert.deepEqual(next.attempt,sent);next.answer(says(first.ended,ENDED),link);assert.equal(next.retryOffered(link),true);
  assert.notEqual(sent.attempt_id,ended.attempt_id);
});

test('only an answer in the computer\'s exact shape, for this sign-in, with a Claude link, is taken', () => {
  const b = browser(), tab = claude(b), attempt = tab.start(link), kept = b.saved.get('team:claude');
  for (const bad of [null,says(attempt,{state:'later'}),says(attempt,{extra:1}),says(attempt,{reason:'Not A Code'}),says(attempt,{retryable:true}),
    says({...attempt,generation:id(20)}),says(attempt,{state:'waiting',url:'https://evil.example/steal'}),
    says(attempt,{state:'waiting',url:URL_OK.replace('https://claude.com','https://claude.example')}),says(attempt,{url:URL_OK}),
    says(attempt,{state:'waiting',url:URL_OK+'#x'}),says(attempt,{state:'waiting',expires_at:NOW+60}),says(attempt,{state:'connected',retryable:true})])
    assert.throws(() => tab.answer(bad,link),JSON.stringify(bad));
  assert.throws(() => tab.answer(says(attempt),{...link,generation:id(20)}),'nor one for another approval');
  assert.equal(tab.state,null);assert.equal(tab.url,null);assert.equal(b.saved.get('team:claude'),kept);
  tab.answer(says(attempt,{state:'waiting',url:URL_OK,expires_at:NOW+60}),link);
  assert.equal(tab.url,URL_OK);assert.equal(tab.deadline,NOW+60);
  tab.clearLink();assert.equal(tab.url,null);assert.equal(tab.state,'waiting');
});

test('no sign-in code, link or token is ever saved: every row holds identifiers and nothing else', () => {
  const b = browser(), written = [], write = b.storage.setItem;
  b.storage.setItem = (key,value) => { written.push([key,value]); write(key,value); };
  const {tab} = retryable(b), fresh = tab.start(link,{again:true});
  for (const answer of [{state:'waiting',url:URL_OK,expires_at:NOW+60},{state:'connected'}]) tab.answer(says(fresh,answer),link);
  const start = previewed(b); start.launch(ask()); start.status(status(DONE),approval);
  const fields = new Set(['version','pending','conflicts','legacy',...Object.keys(request),'attempt_id','replaces']);
  const check = value => { if (value && typeof value === 'object') for (const [key,inner] of Object.entries(value)) { if (!Array.isArray(value)) assert.ok(fields.has(key),key); check(inner); } };
  assert.ok(written.length >= 6);
  for (const [,text] of written) { check(JSON.parse(text));assert.doesNotMatch(text,/https?:|s3cret|token/); }
  assert.deepEqual([...b.saved.keys()].sort(),['team','team:claude','team:launch']);
});

test('the module holds no page code and names no storage of its own', async () => {
  const source = await readFile(new URL('../claudlobby/plane/ui/start-record.js',import.meta.url),'utf8');
  assert.doesNotMatch(source,/^\s*import\b/m,'it loads nothing else, so the old page never comes with it');
  assert.doesNotMatch(source,/localStorage|sessionStorage|document\.|window\.|createElement|innerHTML|addEventListener/);
});
