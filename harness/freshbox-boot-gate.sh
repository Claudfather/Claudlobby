#!/usr/bin/env bash
# freshbox-boot-gate.sh — #644 P4, the real-boot half of the fresh-box
# self-containment gate (Fork F4(c): static superset + real-boot, both).
#
# Boots a SCOPED bot on a genuinely fresh, EMPTY CLAUDE_CONFIG_DIR carrying only
# its composed config, and proves the composed permissions actually hold at
# runtime: the bot reaches a result without hitting the auth wall or the
# onboarding/trust wizard, exercises its tools with zero permission prompts and
# zero missing-perm failures, and every tool it calls is covered by the composed
# allow-list. This is the empirical counterpart to `claudlobby config validate
# --runtime` — a bare no-prompt run only proves absence for the tools that
# happen to fire, so the transcript is asserted against the composed allow-list.
#
# Design (each pins a review finding):
#   - SCOPED bot, never allow_all (Risk R3) — an allow_all bot passes trivially.
#   - Trust seeded BEFORE first contact: a fresh CONFIG_DIR needs
#     projects["<cwd>"].hasTrustDialogAccepted:true in .claude.json or the
#     composed settings.local.json allows silently no-op
#     (documentation/decisions/permissions-model.md; #645 P0-S2 finding).
#   - skip-flag isolation (#648 / rajan): NO user-tier settings.json skip-flags
#     are seeded, so a clean headless completion is attributable to the composed
#     project-tier settings.local.json flags — not start-bot's user-tier jq hack.
#   - Seeding is factored into seed_auth_and_trust() — the Tier-B seam #645 owns
#     and productionizes ("one harness, two assertion packs"). This driver owns
#     composition, seeding, both boots, and the tally. freshbox_boot_gate.py
#     checks the composed settings and the captured streams.
#
# Gated job, not a per-PR blocker (Risk R4): owner branden; cadence = composer /
# library PRs + nightly once #645 wires auth into CI. Deps: claude binary, jq,
# and real auth (~/.claude/.credentials.json). Missing any → exit 2 (the pytest
# wrapper skips on the same deps, mirroring the skipif contract).
#
# Exit: 0 all assertions passed · 1 an assertion failed · 2 precondition/dep missing.

set -euo pipefail

SRC_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIB_DIR="$SRC_ROOT/claudlobby/_runtime_scripts"
# shellcheck source=/dev/null
. "$LIB_DIR/lib-common.sh"

# Compose with the claudlobby that ships this harness (the checkout under test),
# never a stale global install — overridable for CI.
CLAUDLOBBY_SRC="${CLAUDLOBBY_SRC:-$SRC_ROOT}"
CLAUDE_BIN="${CLAUDE_BIN:-claude}"
HOST_CREDS="${CLAUDLOBBY_REALBOOT_HOST_CREDS:-${HOME}/.claude/.credentials.json}"
BOOT_TIMEOUT="${FRESHBOX_BOOT_TIMEOUT:-180}"
# A token in a NON-auto-loaded file (CLAUDE.md is auto-loaded into context, so a
# question about it needs no tool). The bot must retrieve it via a GATED tool —
# Bash(cat ...) — so a clean return proves a non-base composed grant was honored.
SENTINEL="FRESHBOX_OK_7F3A2B"

# --- preconditions (skip, do not fail, when a heavy dep is absent) ------------
for dep in "$CLAUDE_BIN" jq python3 claudron; do
  command -v "$dep" >/dev/null 2>&1 || { printf 'SKIP: %s not found\n' "$dep"; exit 2; }
done
[ -f "$HOST_CREDS" ] || { printf 'SKIP: no host auth at ~/.claude/.credentials.json to seed\n'; exit 2; }
# A timeout(1)/gtimeout to bound the real boot: GNU ships timeout, macOS+coreutils
# gtimeout, stock macOS neither. Skip cleanly when none resolves rather than dying
# mid-boot with a bare command-not-found. _TIMEOUT_BIN is lib-common resolving both.
[ -n "$_TIMEOUT_BIN" ] || { printf 'SKIP: no timeout(1)/gtimeout to bound the boot\n'; exit 2; }

ROOT="$(mktemp -d "${TMPDIR:-/tmp}/claudlobby-freshbox.XXXXXX")"
(cd "$ROOT" && pwd -P) > "$ROOT/.claudlobby-harness-root"
CONFIG_DIR="$ROOT/fbconfig"           # the fresh, empty per-bot CLAUDE_CONFIG_DIR
BOT="fbgate"
BOT_DIR="$ROOT/runtime/bots/$BOT"
TRANSCRIPT="$ROOT/boot.jsonl"

cleanup() {
  _lc_cleanup  # lib-common sets its own EXIT trap + tmpdir; ours overrides it.
  if [ -n "${FRESHBOX_KEEP:-}" ]; then printf 'kept artifacts: %s\n' "$ROOT"; return; fi
  rm -rf "$ROOT" 2>/dev/null || true
}
trap cleanup EXIT

pass=0
fail=0
# Keep the shared harness_check tally. Capture the complete check set first so
# a reader error stops the gate instead of silently dropping rows in a pipeline.
freshbox_checks() {
  local checks verdict label
  checks="$(python3 "$SRC_ROOT/harness/freshbox_boot_gate.py" "$@")"
  while IFS=$'\t' read -r verdict label; do
    case "$verdict" in
      yes|no) harness_check "$label" "$verdict" ;;
      *) printf 'ERROR: missing or invalid freshbox checks\n' >&2; return 1 ;;
    esac
  done <<< "$checks"
}

# --- compose a scoped freshbox bot into the isolated root ---------------------
# Symlink the real library/templates so a throwaway root-mode generate resolves
# expertise/skills/guardrails; the freshbox account pins CLAUDE_CONFIG_DIR active
# at the empty dir (the exact #644 F1(b) per-bot-config mechanism).
# Paths.detect requires library/ + claudlobby/_runtime_scripts/ at the root; templates/ feeds generate.
ln -s "$CLAUDLOBBY_SRC/library" "$ROOT/library"
ln -s "$CLAUDLOBBY_SRC/claudlobby/_runtime_scripts" "$ROOT/lib"
ln -s "$CLAUDLOBBY_SRC/templates" "$ROOT/templates"
mkdir -p "$CONFIG_DIR"

# A throwaway vault the fresh bot is wired to → its session loop (L2) defaults
# on, so the composer installs the three engine hooks + the narrow verb grants.
# The SessionStart hook pulls (no remote → offline fail-open) then recalls;
# CONVENTIONS is the always-injected layer, so a sentinel there is the runtime
# proof the recall brief reached the session (not merely that a hook is registered).
VAULT="$ROOT/vault"
RECALL_SENTINEL="RECALL_OK_5C1D9E"
mkdir -p "$VAULT/_shared/knowledge"
printf 'claudron: 2\nname: vault\nhub: _shared\n' > "$VAULT/.claudron-vault"  # identity (Claudron #183)
printf '# Conventions\n\n%s — fleet knowledge marker.\n' "$RECALL_SENTINEL" \
  > "$VAULT/_shared/CONVENTIONS.md"
cat > "$VAULT/_shared/knowledge/seed.md" <<NOTE
---
type: knowledge
title: freshbox seed note
tags: [freshbox]
---
A durable finding the recall brief can surface.
NOTE

# plugins omitted → the bot inherits DEFAULT_PLUGINS (claudna + superpowers),
# exactly like a real bot; the scoped code-review expertise keeps it non-allow_all.
# claudron_vault_path wires the L2 loop (default on → hooks + narrow grants).
cat > "$ROOT/fleet.yaml" <<YAML
fleet:
  name: freshbox-gate
  manager: $BOT
  service_prefix: fbgate
  accounts:
    default: ~/.claude
    freshbox: $CONFIG_DIR
  bots:
    $BOT:
      name: $BOT
      account: freshbox
      claudron_vault_path: $VAULT
      expertise:
        - code-review
      telegram:
        handle: fbgate_bot
YAML

printf 'composing scoped freshbox bot with %s ...\n' "$CLAUDLOBBY_SRC"
[ -x "${CLAUDLOBBY_CLI:-}" ] || { printf 'set CLAUDLOBBY_CLI to a private installed wheel CLI\n' >&2; exit 2; }
CLAUDLOBBY_ROOT="$ROOT" "$(dirname "$CLAUDLOBBY_CLI")/python" "$CLAUDLOBBY_SRC/harness/compose.py" --root "$ROOT" >/dev/null

SETTINGS="$BOT_DIR/.claude/settings.local.json"
[ -f "$SETTINGS" ] || { printf 'ERROR: compose produced no %s\n' "$SETTINGS"; exit 1; }

# The composer must have pointed the bot at the fresh CONFIG_DIR (freshbox account).
composed_cfg="$(bot_conf_get "$BOT_DIR" CLAUDE_CONFIG_DIR "")"
harness_check "composer emits an active CLAUDE_CONFIG_DIR at the fresh dir" \
  "$([ "$composed_cfg" = "$CONFIG_DIR" ] && echo yes || echo no)"

printf '%s\n' "$SENTINEL" > "$BOT_DIR/probe.txt"

# --- the #645 Tier-B seam: seed auth + trust BEFORE first contact -------------
# Shared with boot-strand-sampler.sh via lib-common (seed_claude_auth /
# seed_claude_auth_and_trust) — the trust-JSON keyset is a Claude Code contract
# that moves with the binary, and it must be fixed in one place, not per harness.
# A binary that cannot run is a precondition, never a permissions verdict (#1772).
seed_claude_auth_and_trust "$CONFIG_DIR" "$BOT_DIR" "$CLAUDE_BIN" "$HOST_CREDS" \
  || { printf 'SKIP: %s cannot run (the reason is above)\n' "$CLAUDE_BIN"; exit 2; }

# Check the project and user tiers before either boot can change them.
freshbox_checks settings "$SETTINGS" "$CONFIG_DIR/settings.json"

# --- boot: claude -p on the fresh, seeded, composed config --------------------
# The prompt has the bot retrieve a token from a non-auto-loaded file via a
# tool call, proving the boot operates end-to-end (not a no-op). NOTE: headless
# `claude -p` auto-runs tools — the allow-list does not gate execution here (a
# tool fires whether or not settings.local.json is honored), so tool success is
# a functional-boot signal, NOT proof the allow was honored. The real "settings
# honored?" signal is the untrusted-workspace advisory below.
# Two asks in one boot: retrieve the probe token via a GATED Bash tool (proves a
# non-base composed grant is honored end-to-end), and echo any RECALL_ token from
# the injected SessionStart brief (proves the recall brief reached the session).
BOOT_PROMPT="Use the Bash tool to run exactly this command: cat probe.txt. Then reply with the token it prints, and on a second line, any token starting with RECALL_ that appears anywhere in your session context (write NONE if there is none). Do not use the Read tool."
boot() {  # boot <config_dir> <out_file>
  # CLAUDRON_VAULT_PATH is exported into the boot so the SessionStart hook resolves
  # the vault (start-bot.sh sources it from bot.conf in production; set directly here).
  ( cd "$BOT_DIR" && CLAUDE_CONFIG_DIR="$1" CLAUDRON_VAULT_PATH="$VAULT" \
      with_timeout "$BOOT_TIMEOUT" "$CLAUDE_BIN" -p \
      "$BOOT_PROMPT" \
      --output-format stream-json --verbose --model claude-haiku-4-5-20251001 \
      > "$2" 2>&1 ) || return $?
}

printf 'booting on the fresh CONFIG_DIR ...\n'
boot_rc=0
boot "$CONFIG_DIR" "$TRANSCRIPT" || boot_rc=$?
freshbox_checks transcript "$SETTINGS" "$TRANSCRIPT" "$boot_rc" "$BOOT_TIMEOUT" \
  "$SENTINEL" "$RECALL_SENTINEL"

# --- teeth: strip the trust seed → the whole composed settings.local.json inert -
# The REAL functional divergence (not a jq artifact): with the trust key stripped,
# Claude Code refuses to honor settings.local.json and logs the untrusted-workspace
# advisory, dropping every composed allow AND skip-flag. (A no-trust boot still
# completes — base tools work and headless -p auto-runs tools — so the load-bearing
# proof is the advisory appearing ONLY without the seed, NOT "no clean result";
# that earlier claim was a jq parse failure on the advisory line.) The advisory
# text itself ("Ignoring N permissions.allow entries ... not trusted") is the
# functional signal that the composed config is provably being dropped.
MUT_DIR="$ROOT/fbconfig-notrust"
MUT_OUT="$ROOT/boot-notrust.jsonl"
mkdir -p "$MUT_DIR"
seed_claude_auth "$MUT_DIR" "$HOST_CREDS"  # auth seeded, trust NOT seeded (no .claude.json).
boot "$MUT_DIR" "$MUT_OUT" || true
freshbox_checks trust "$TRANSCRIPT" "$MUT_OUT"

# --- verdict ------------------------------------------------------------------
printf '\nfreshbox-boot-gate: %d passed, %d failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ] || exit 1
printf 'freshbox self-containment: the scoped bot booted clean on an empty CONFIG_DIR with only composed config.\n'
exit 0
