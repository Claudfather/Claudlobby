// The same renderer consumes either native host reads or an admitted workspace.
import { createConnectedWorkspace, frameMode, MAX_WORKSPACE_CONTEXT_BYTES } from "./connected-workspace.js";
import { createBrowserOwnerTransport } from "./browser-owner-transport.js";

const contextElement = globalThis.document?.getElementById('workspace-document-context');
let context;
if (contextElement) {
  try { context = JSON.parse(contextElement.textContent.length <= MAX_WORKSPACE_CONTEXT_BYTES ? contextElement.textContent : ''); }
  catch { context = null; }
  contextElement.remove();
}
// Invalid connected metadata must never fall back to unauthenticated host reads.
const query = new URLSearchParams(globalThis.location?.search || '');
const selection = query.getAll('owner_transport');
const browser = selection.length ? createBrowserOwnerTransport({documentContext:context,selection}) : null;
const connected = contextElement || browser ? createConnectedWorkspace({documentContext:context,
  ...(browser ? {fetch:browser.fetch,onRetire:browser.dispose,mode:frameMode(query)} : {})}) : null;
export const readOnlyWorkspaceEntry = connected?.readOnlyWorkspaceEntry === true;
export const mountSessionControls = connected?.mountSessionControls;
export const dispose = connected?.dispose;
export const roomLabel = connected?.roomLabel;
export const retryOverview = connected?.retryOverview;
export const taskReturnScope = connected?.taskReturnScope;
export const checkTaskReturnScope = connected?.checkTaskReturnScope;
export const interactionContext = connected?.interactionContext;
export const nudgeContext = connected?.nudgeContext;
export const feedbackContext = connected?.feedbackContext;
// Instruction edits and permission answers are carried only by the SSH browser transport.
// The website's own connection reads and messages; its view offers neither control.
export const missionOperation = browser ? connected?.missionOperation : undefined;
export const permissionContext = browser ? connected?.permissionContext : undefined;
export const prepareAction = connected?.prepareAction;
export const sendAction = connected?.sendAction;
export const actionReceipt = connected?.actionReceipt;

export async function jget(url, onUpdate) {
  if (connected) return connected.jget(url, onUpdate);
  try {
    const response = await fetch(url);
    return await response.json();
  } catch {
    return null; // renderState(null) => disconnected
  }
}

export function createEventSource(url) {
  if (connected) return connected.createEventSource(url);
  return new EventSource(url);
}
