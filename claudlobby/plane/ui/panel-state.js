// panel-state.js — the §16 panel-state machinery. The server decides
// absent/unreadable (the envelope's `state`); this module owns the
// client-side ones shipped so far (loading, disconnected, idle) and the LAW
// that a panel never renders zero when its source is absent. Of §16's ten
// states, five ship in v1 (loading/idle/absent/unreadable/disconnected);
// emitter-disabled, stale, partial, malformed, reveal-denied arrive with
// the surfaces that can detect them — a named deferral, not an oversight — an empty list renders
// only when the server said ok.

export const esc = (s) => (s ?? "").toString()
  .replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;",
                                 '"': "&quot;", "'": "&#39;" }[c]));

const characters = typeof Intl.Segmenter === "function" ? new Intl.Segmenter() : null;

export function graphemePrefix(text, limit) {
  // Older browsers keep the full bounded text when they cannot find a character boundary.
  if (text.length <= limit || !characters) return text;
  let count = 0;
  for (const {index} of characters.segment(text)) {
    if (count === limit) return text.slice(0, index);
    count++;
  }
  return text;
}

// ASCII headings can still be shortened on browsers without a grapheme segmenter.
export function clip(text, limit) {
  const prefix = !characters && text.length > limit && /^[ -~]+$/.test(text)
    ? text.slice(0, limit) : graphemePrefix(text, limit);
  return prefix.length < text.length ? prefix + "…" : text;
}

export function ago(iso) {
  if (!iso) return "—";
  const s = (Date.now() - Date.parse(iso)) / 1000;
  if (Number.isNaN(s)) return iso;
  if (s < 60) return `${Math.max(0, s | 0)}s ago`;
  if (s < 3600) return `${(s / 60) | 0}m ago`;
  if (s < 86400) return `${(s / 3600) | 0}h ago`;
  return `${(s / 86400) | 0}d ago`;
}

const STATE_COPY = {
  loading: { label: "loading…", detail: "first load in progress" },
  absent: { label: "no recorder data yet", detail: "" },
  unreadable: { label: "source unreadable", detail: "" },
  disconnected: { label: "view daemon unreachable",
                  detail: "the page cannot reach its own API — the fleet may"
                          + " be fine; this is the window, not the world" },
  // A healthy source with nothing to show. A panel can say what will appear
  // there instead (idleCopy, below).
  idle: { label: "Nothing here yet", detail: "" },
};

// Render a non-ok state INTO the panel. Returns true when it rendered a
// state (caller must not render data); false when envelope.state === "ok".
// idleCopy ({label, detail}) replaces the idle words for this panel only. Its words are for the person,
// so its block carries no provenance line (source, last ingest, checked).
export function renderState(el, envelope, { idleWhenEmpty = null, idleCopy = null } = {}) {
  if (envelope && envelope.state === "ok") {
    const empty = idleWhenEmpty !== null && idleWhenEmpty(envelope.data);
    if (!empty) return false;
    el.innerHTML = stateBlock("idle", idleCopy ? null : envelope.provenance, null, idleCopy);
    return true;
  }
  const st = envelope ? envelope.state : "disconnected";
  el.innerHTML = stateBlock(st, envelope && envelope.provenance,
                            envelope && envelope.remediation);
  return true;
}

export function stateBlock(state, provenance, remediation,
                           copyOverride = null) {
  const copy = copyOverride
    || STATE_COPY[state] || { label: state, detail: "" };
  const prov = provenance
    ? `<div class="prov">source: ${esc(provenance.db || provenance.source || "api")}`
      + (provenance.last_ingest_at
         ? ` · last ingest ${esc(ago(provenance.last_ingest_at))}` : "")
      + ` · checked ${esc(ago(provenance.checked_at))}</div>`
    : "";
  const rem = remediation
    ? `<div class="remedy">${esc(remediation)}</div>` : "";
  return `<div class="panel-state st-${esc(state)}">
    <div class="label">${esc(copy.label)}</div>
    ${copy.detail ? `<div class="detail">${esc(copy.detail)}</div>` : ""}
    ${rem}${prov}</div>`;
}
