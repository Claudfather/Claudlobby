// The same renderer consumes either native host reads or an admitted workspace.
import { createConnectedWorkspace, MAX_WORKSPACE_CONTEXT_BYTES } from "./connected-workspace.js";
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
  ...(browser ? {fetch:browser.fetch,onRetire:browser.dispose,
    savedEntry:query.getAll('saved_workspace').join(',') === '1'} : {})}) : null;
export const readOnlyWorkspaceEntry = context?.workspace_entry !== undefined;
export const mountSessionControls = connected?.mountSessionControls;
export const dispose = connected?.dispose;
export const roomLabel = connected?.roomLabel;
export const retryOverview = connected?.retryOverview;
export const interactionContext = readOnlyWorkspaceEntry ? undefined : connected?.interactionContext;
export const nudgeContext = readOnlyWorkspaceEntry ? undefined : connected?.nudgeContext;
export const feedbackContext = readOnlyWorkspaceEntry ? undefined : connected?.feedbackContext;
export const permissionContext = readOnlyWorkspaceEntry ? undefined : connected?.permissionContext;
export const prepareAction = readOnlyWorkspaceEntry ? undefined : connected?.prepareAction;
export const sendAction = readOnlyWorkspaceEntry ? undefined : connected?.sendAction;
export const actionReceipt = readOnlyWorkspaceEntry ? undefined : connected?.actionReceipt;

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
