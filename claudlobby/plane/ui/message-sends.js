import { scopeKey } from "./action-state.js";

// "Not sure" is never "failed". No page code here: given what the computer answered, this returns where a
// send stands and what the person may do next.
//   sending    its one request is out
//   sent       the computer recorded it, but has not confirmed delivery
//   delivered  confirmed
//   not_sent   clearly refused: the only outcome that may be offered again
//   unknown    anything else, such as a lost reply. It waits for its receipt.
// Nothing here sends a request twice, sends one again, or starts one by itself.

// A send the computer recorded but has not yet confirmed is looked at once more after this long.
export const RECEIPT_FOLLOW_MS = 1500;

// The one error that proves nothing was sent.
export const refusedBeforeStart = error => error?.effect === "not_started";

// A receipt can be looked up only with the access its request was sent with.
export const sameAccess = (request, context) => !!context && context.version === (request.version === 2 ? 2 : 1)
  && scopeKey(context.scope) === scopeKey(request.scope);

const STATUS = { delivered: "delivered", rejected: "not_sent", recorded: "sent" };

// `state` is the ActionState that saves each request ID before its send. `transport` sends or looks up one request.
export function createMessageSends(state) {
  // This tab's own sends, by request ID. Their text stays in memory; the saved row holds metadata only.
  const entries = new Map(), running = new Set(), checking = new Set();
  const isSaved = id => state.pending.some(row => row.request_id === id);
  const busy = id => running.has(id) || checking.has(id);
  const status = request => entries.get(request.request_id)?.status || "unknown";
  function refuseUsed(id) {
    if (isSaved(id) || state.discarded.has(id) || entries.has(id))
      throw new Error("This request ID was already used. Nothing was sent; check its original receipt.");
  }
  function open(request) {
    const entry = { request, body: request.body, status: "sending", reply: null, started: false };
    entries.set(request.request_id, entry); running.add(request.request_id);
    return entry;
  }
  function settle(entry, reply) { entry.reply = reply; entry.status = STATUS[reply]; }
  function retryable(id) {
    const entry = entries.get(id);
    return entry?.status === "not_sent" && !busy(id) ? entry : null;
  }
  return {
    busy, status, retryable,
    entry: id => entries.get(id),
    entries: () => [...entries.values()],
    // Saved before a reload: no text and no answer here, so the outcome is unknown.
    earlier: () => state.pending.filter(row => !entries.has(row.request_id)),
    isChecking: id => checking.has(id),
    quiet: () => !running.size && !checking.size,

    // Whether a new request like this may begin. One that still waits for its receipt holds back the next one like it.
    mayBegin: row => !state.unresolved(row) && !state.storageError,
    // A task action is checked by the computer before it is saved or sent. This changes nothing.
    prepare(context, target, body, id) {
      refuseUsed(id);
      return state.prepare(context, target, body, id);
    },
    // Both save the request ID first, and throw, with nothing sent, if they cannot.
    begin(context, kind, target, body, id) {
      refuseUsed(id);
      return open(state.begin(context, kind, target, body, id));
    },
    beginPrepared(context, preparation, prepared) {
      refuseUsed(preparation.request_id);
      return open(state.beginPrepared(context, preparation, prepared));
    },

    // The one send of a begun request. `reply` is the receipt's own word, or null if none came.
    async send(entry, transport) {
      if (entry.started) throw new Error("This request was already sent.");
      entry.started = true;
      const { request } = entry;
      let refused = false;
      try {
        settle(entry, state.accept(request, await transport(request)));
      } catch (error) {
        entry.status = "unknown";
        refused = refusedBeforeStart(error);
        // Only this fresh send is resolved by a refusal, and only once its saved row is cleared. Receipt lookups
        // never clear older IDs merely because a new invocation did not start.
        if (refused) try {
          state.accept(request, { ...state.metadata(request), version: request.version || 1, status: "rejected" });
          entry.status = "not_sent";
        } catch { /* Still saved, so still unknown. */ }
      } finally { running.delete(request.request_id); }
      return { reply: entry.reply, refused };
    },

    // `reachable`: the access it was sent with is available now (sameAccess). By itself a page may look again only
    // at a recorded send it still holds; an unknown one waits for a person.
    mayCheck: (request, reachable, { automatic = false } = {}) => reachable && !busy(request.request_id)
      && (!automatic || status(request) === "sent" && isSaved(request.request_id)),
    // Looks up a receipt. No receipt, or one that does not match, changes nothing and returns null.
    async check(request, transport) {
      const id = request.request_id, entry = entries.get(id);
      if (busy(id)) throw new Error("This request is still running.");
      checking.add(id);
      try {
        const reply = state.accept(request, await transport(request));
        if (entry) settle(entry, reply);
        return reply;
      } catch { return null; } finally { checking.delete(id); }
    },

    // What the person may do next, in order.
    next(request, reachable) {
      const id = request.request_id, now = status(request), free = !busy(id);
      const check = { step: "check", ready: free && reachable };
      if (now === "not_sent") return [{ step: "retry", ready: free }];
      if (now !== "unknown" && now !== "sent") return [];
      return isSaved(id) ? [check, { step: "discard", ready: free }] : now === "unknown" ? [check] : [];
    },
    // Stops waiting for a receipt. The outcome stays unknown, and its ID can never be used again in this tab.
    discard(request) {
      if (busy(request.request_id)) throw new Error("This request is still running.");
      state.discard(request); entries.delete(request.request_id);
    },
    // Drops a send whose outcome is settled. Any other stays until its receipt, or a person, settles it.
    forget(id) { if (["delivered", "not_sent"].includes(entries.get(id)?.status)) entries.delete(id); },
  };
}
