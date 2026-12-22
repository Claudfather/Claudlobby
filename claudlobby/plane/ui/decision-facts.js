import { samePermissionReceipt } from "./action-state.js";
import { refusedBeforeStart, sameAccess } from "./message-sends.js";

// "You decided", "the bot was told" and "it's done" are three separate facts. No page code here.
//   decided  approved, declined or revoked; not_started if it was clearly refused; otherwise unknown
//   told     the notice to the bot: received, not_requested, failed or unknown. It never changes `decided`.
//   done     always unknown: no decision receipt proves the work ran. Task reports do.

// Where a tab keeps the request IDs of its decisions, apart from its messages.
export const SAVED_DECISIONS = "plane.pending-permissions.v1";

const facts = (decided, told = "unknown") => ({ decided, told, done: "unknown" });
const LIVE = ["queued", "assigned", "active", "blocked"];

// `state` is the ActionState opened on SAVED_DECISIONS. It saves each request ID before its decision is sent.
export function createDecisions(state) {
  const sent = new Set(), running = new Set();
  const onTask = (row, context) => row.target.task_id === context.task_id
    && ["workspace", "host", "fleet"].every(key => row.scope[key] === context.scope[key]);
  // An earlier decision on this request still waits for its receipt. An approval whose notice is unconfirmed does
  // not hold back a revocation.
  const waiting = (context, permission) => state.pending.some(row => row.target.permission_id === permission.permission_id
    && onTask(row, context) && (permission.state !== "approved" || row.decision === "revoke"));
  return {
    waiting,
    // Decisions on this task that still wait for a receipt. One can be checked only with the access it was sent with.
    saved: context => state.pending.filter(row => onTask(row, context))
      .map(row => ({ row, sameAccess: sameAccess(row, context) })),
    // Saves the request ID first, and throws, with nothing sent, if it cannot.
    begin(context, request, prepared) {
      if (sent.has(request.request_id))
        throw new Error("This request ID was already used. Nothing was sent; check its original receipt.");
      return state.beginPrepared(context, request, prepared);
    },
    // The one send of a saved decision. Returns the reply for accept, or throws the error for afterSendError.
    async send(request, transport) {
      const id = request.request_id;
      if (sent.has(id)) throw new Error("This request was already sent.");
      sent.add(id); running.add(id);
      try { return await transport(request); } finally { running.delete(id); }
    },
    // A receipt that does not match this request settles nothing. Throws if a settled ID cannot be cleared from
    // storage: the decision stands, and its ID stays saved so that its receipt can be checked again.
    accept(request, receipt) {
      if (!samePermissionReceipt(request, receipt)) return facts("unknown");
      state.accept(request, receipt);
      return facts(receipt.permission.state, receipt.notification);
    },
    // For the send itself only: a receipt that could not be looked up settles nothing. The saved ID is kept either
    // way, so that its receipt can still be checked.
    afterSendError: error => facts(refusedBeforeStart(error) ? "not_started" : "unknown"),
    // Stops waiting for a receipt. The decision itself is unchanged.
    discard(row) {
      if (running.has(row.request_id)) throw new Error("This request is still running.");
      state.discard(row);
    },
    // What the person may decide now. Only live work can be approved; declining and revoking stay open.
    choices(context, permission, taskState) {
      const options = { pending: ["approve", "decline"], approved: ["revoke"] }[permission.state] || [];
      const free = !waiting(context, permission) && !state.storageError;
      return options.map(decision => ({ decision, ready: free && (decision !== "approve" || LIVE.includes(taskState)) }));
    },
  };
}
