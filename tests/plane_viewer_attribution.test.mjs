import test from "node:test";
import assert from "node:assert/strict";
import {createSourceActionInterface} from "../claudlobby/plane/ui/connected-actions.js";

const host = "host_" + "1".repeat(32);
const recipient = "actor_" + "2".repeat(32);
const humanOne = "actor_" + "3".repeat(32);
const humanTwo = "actor_" + "4".repeat(32);
const room = "Example team";
const capability = viewer => ({
  version: 1, room, scope: {workspace:"trial", host, fleet:room, viewer:"opaque"},
  simulation: false, recipients:[{id:recipient,label:"Lead"}], actions:["message"],
  ...(viewer === undefined ? {} : {viewer_actor_uid:viewer}),
});
function source(key, read) {
  let state = "ready", generation = 1;
  const api = createSourceActionInterface({
    key,
    owner: {interactionContext:read},
    snapshot: () => ({state,read_profile:{host_uid:host}}),
    stamp: () => generation,
  });
  return {api, retire() {state="denied"; generation++;}};
}

test("viewer and recipient keep the exact source, even across equal bot aliases", async () => {
  let viewer = humanOne;
  const first = source("first", async () => capability(viewer));
  const second = source("second", async () => capability(humanTwo));
  const a = await first.api.interactionContext(room);
  const b = await second.api.interactionContext(room);
  assert.equal(a.viewer_actor_uid,"first::"+humanOne);
  assert.equal(b.viewer_actor_uid,"second::"+humanTwo);
  assert.equal(a.recipients[0].id,"first::"+recipient);
  assert.equal(b.recipients[0].id,"second::"+recipient);
  assert.equal(a.scope.viewer,"opaque");
  viewer = humanTwo;
  assert.equal((await first.api.interactionContext(room)).viewer_actor_uid,"first::"+humanTwo);
});

test("older hosts and invalid optional viewer UIDs keep only the message capability", async () => {
  for (const value of [undefined, "human:first", "second::"+humanOne, "actor_short", humanOne.toUpperCase()]) {
    const fake = source("first", async () => capability(value));
    const context = await fake.api.interactionContext(room);
    assert.ok(context);
    assert.equal(Object.hasOwn(context,"viewer_actor_uid"),false);
    assert.deepEqual(context.actions,["message"]);
  }
});

test("a response held across a source revocation exposes no viewer", async () => {
  let finish;
  const fake = source("first", () => new Promise(resolve => {finish=resolve;}));
  const pending = fake.api.interactionContext(room);
  fake.retire();
  finish(capability(humanOne));
  assert.equal(await pending,null);
  assert.equal(await fake.api.interactionContext(room),null);
});
