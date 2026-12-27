#!/bin/bash
# tg-post.sh — bash fallback for proactive Telegram posts.
#
# Use when:
#   - Worker is dispatched via tmux (no inbound Telegram to "reply" to)
#   - Plugin reply tool is flaking
#   - An env-less / host-timer job needs to deliver (a fleet alert, fleet-pulse escalation)
#
# Reads TELEGRAM_BOT_TOKEN from the bot's per-bot channel state dir.
# Posts to TELEGRAM_GROUP_CHAT_ID (env) or the default in bot.conf.
#
# Usage: tg-post.sh "<message>"
set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLANE_EMIT_CLASS=background   # nothing reads its plane record's result: its socket deadline (#1693, claudlobby/_runtime_scripts/plane-emit.sh)
LIB_COMMON_NO_SCRATCH=1   # it has to post from a full disk too, so it uses no temporary file
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"
install_error_trap ""

MSG="${1:?Usage: tg-post.sh <message>}"
CHAT_ID="${TELEGRAM_GROUP_CHAT_ID:-}"
STATE_DIR="${TELEGRAM_STATE_DIR:-$HOME/.claude/channels/telegram}"
# An unprovisioned channel dir (no .env) must not silently mute the post: fall
# back to the default channel's token. This applies to EVERY caller — the
# message goes out under the default sender identity rather than not at all —
# so leave a breadcrumb when it happens.
if [ ! -f "$STATE_DIR/.env" ] && [ -f "$HOME/.claude/channels/telegram/.env" ]; then
  echo "tg-post: no .env in $STATE_DIR — falling back to the default channel token" >&2
  STATE_DIR="$HOME/.claude/channels/telegram"
fi

if [ -z "$CHAT_ID" ]; then
  echo "tg-post: TELEGRAM_GROUP_CHAT_ID not set (export it in bot.conf or env)" >&2
  exit 2
fi

# Bot sessions already carry the token in the environment (start-bot.sh
# resolves it via the TELEGRAM_TOKEN_ENV_NAME indirection) — prefer it; the
# channel-dir .env files are the fallback for env-less callers (host timers).
# The file is read through lib-common's channel_state_token: the shared parser,
# which strips one outer quote pair as start-bot.sh does when it fills a
# session's token from the tiered .env — a private grep|sed kept the quotes, so a
# quoted token built a bot"<token>" URL and every timer send was a 404 while the
# bots themselves worked (#1771). The telegram plugin's own .env loader keeps a
# value verbatim, so a quoted channel file is still one it could not read.
# The key check (key_checks.py) certifies the same token from the same file,
# through the Python .env reader, which strips one outer quote pair the same way.
# shellcheck disable=SC2031  # channel_state_token scopes its read to a subshell by design
TOKEN="${TELEGRAM_BOT_TOKEN:-$(channel_state_token "$STATE_DIR")}"
if [ -z "$TOKEN" ]; then
  echo "tg-post: no TELEGRAM_BOT_TOKEN in $STATE_DIR/.env" >&2
  exit 1
fi

# Plain text — no parse_mode. Telegram parses Markdown/MarkdownV2 entities only
# when asked; forcing a mode makes the API reject any message with unbalanced
# markup (underscores in identifiers, em-dashes) as "can't parse entities",
# silently dropping the post. Callers that need rich formatting escape for
# MarkdownV2 and pass it themselves (see telegram-formatting protocol).
# Capture the response instead of piping straight to jq. A dead/cross-wired
# token or a bad chat returns HTTP 200 with {"ok":false,...}, so `curl -s`
# succeeds and the delivery failure lives ONLY in the body — an HTTP 200 does
# NOT imply delivery. Piping to jq (its exit becoming the script exit) surfaces
# exit 0 on a REJECTED send, so env-less callers (fleet alerts, host timers) log
# a false success on an alert that never went out. Parse `.ok` and exit NON-ZERO
# on failure so the caller can escalate a genuinely undelivered alert instead of
# trusting a silent drop.
# --- observable-plane record (PR-B T6; disclosed, non-blocking) -----------
# Always on (PLANE_EMIT_DISABLED=1 is the one silencer) when this caller has a
# bot identity (host timers have no FLEET_NAME/BOT_NAME and skip naturally).
# The sender alias prefers BOT_ID -- the alias every plane door anchors on --
# falling back to BOT_NAME for a hand caller (bot-sweep-cron.sh) that sets
# only that; the plane_armed --require-bot gate below still keys on BOT_NAME,
# which every session exports beside BOT_ID.
# Intent BEFORE the send (F9); outcome-typed transmission after — telegram
# carrier semantics per §7: API ok=true is carrier_accepted (acceptance, not
# delivery), a rejected/empty response is failed.
PLANE_ARMED=0
if plane_armed tg-post --require-fleet --require-bot; then
  PLANE_ARMED=1
fi
PLANE_MSG_ID=""
if [ "$PLANE_ARMED" = "1" ]; then
  PLANE_MSG_ID="$(plane_mint_id msg)"
  # ONE jq -nc per emission (gauntlet round, measured): the prior per-string
  # jq -Rs escaper spawned jq 4x here — ~60-120ms of pure spawn overhead per
  # armed post on the Pi, on the ALERTING path. --arg is also safer than
  # printf interpolation: jq owns every escape (the F14 tab class included)
  # by construction. jq stays because it is already this script's hard dep.
  jq -nc --arg fleet "$FLEET_NAME" --arg msg_id "$PLANE_MSG_ID" \
     --arg sender "bot:$FLEET_NAME/${BOT_ID:-$BOT_NAME}" \
     --arg dest "$CHAT_ID" --arg body "$MSG" \
     '{events:[{event_type:"communication",emitter:"tg-post",fleet:$fleet,payload:{msg_id:$msg_id,sender:$sender,recipient_raw:$dest,message_class:"notice",body:$body}}]}' \
    | plane_emit_events tg-post || true
fi

# Finish below the alert adapter's eight-second channel deadline, even when
# Telegram stalls. The address holds the token, so curl reads it from a pipe: it
# is on no command line and in no file.
# Two marked lines follow the reply: the HTTP status, which curl writes, and
# curl's exit with a closing sign behind it. The mark holds a byte that no JSON
# text can. At most 64 KB are read, more than Telegram answers with, so a reply
# without the closing sign was cut.
MARK=$'\n\036' END=$'\036'
RESP="$(
  {
    rc=0
    curl -s --max-time 6 -X POST \
      --config <(printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$TOKEN") \
      -d "chat_id=${CHAT_ID}" \
      --data-urlencode "text=${MSG}" \
      -d "disable_web_page_preview=true" \
      -w "${MARK}%{http_code}" || rc=$?
    printf '%s%s%s' "$MARK" "$rc" "$END" 2>/dev/null
  } | head -c 65536 || true)"
CURL_RC="" HTTP=""
case "$RESP" in
  *"$MARK"[0-9]"$END" | *"$MARK"[0-9][0-9]"$END" | *"$MARK"[0-9][0-9][0-9]"$END")
    RESP=${RESP%"$END"}
    CURL_RC=${RESP##*"$MARK"} RESP=${RESP%"$MARK"*}
    ;;
esac
case "$RESP" in *"$MARK"[0-9][0-9][0-9]) HTTP=${RESP##*"$MARK"} RESP=${RESP%"$MARK"*} ;; esac

# One read of the reply gives four things: `ok`, the message's ID, why the send
# was refused, and the JSON for the standard output. A reply that is no JSON
# object, or has neither `ok` nor a description, is named by its size and
# status, and a refusal without a description by its status. A description is
# shown as one line of at most 200 characters, with [token] in place of the
# bot's token. jq reads the token and then the reply from its standard input.
# shellcheck disable=SC2016  # jq's variables, not the shell's
SAID="$(printf '%s\n%s' "${TOKEN#*:}" "$RESP" | jq -Rrs --arg curl "$CURL_RC" --arg http "$HTTP" '
  split("\n")[0] as $token | .[($token | length) + 1:] as $text
  | (if $curl == "0" then [$text | try fromjson catch null][0] else null end
     | if type == "object" then . else null end) as $reply
  | def told: reduce range($token | length; 7; -1) as $n (.[:4000]; split($token[:$n]) | join("[token]"))
      | explode | map(if . < 32 or (. > 126 and . < 160) then 32 else . end) | implode
      | split(" ") | map(select(. != "")) | join(" ")
      | if length > 200 then .[:199] + "…" else . end;
    ($reply.ok | if type == "boolean" then . else null end) as $ok
  | ([$reply | .result?.message_id? | numbers][0]) as $id
  | ($reply.description | if type == "string" then told else "" end) as $words
  | (if $http == "" then "" else ", HTTP \($http)" end) as $status
  | (if $curl == "" then "the answer was not Telegram\u0027s JSON, longer than 64 KB"
     elif $curl != "0" then "no answer, curl exit \($curl)"
     elif $words != "" then $words
     elif $ok == null then "the answer was not Telegram\u0027s JSON, \($text | length) characters" + $status
     else "the answer gave no reason" + $status end) as $why
  | (if $ok == null then "" else $ok end), ($id // ""), $why,
    (if $ok then {ok: $ok, msg_id: $id} else {ok: $ok, error: $why} end)
' 2>/dev/null || true)"
if [ -z "$SAID" ]; then
  ERR="the answer could not be read, jq did not run"
  SAID="$(printf '\n\n%s\n{\n  "ok": null,\n  "error": "%s"\n}' "$ERR" "$ERR")"
fi
NL=$'\n'
OK=${SAID%%"$NL"*} SAID=${SAID#*"$NL"}
TG_MSGID=${SAID%%"$NL"*} SAID=${SAID#*"$NL"}
ERR=${SAID%%"$NL"*} SAID=${SAID#*"$NL"}

if [ "$OK" = "true" ]; then
  if [ "$PLANE_ARMED" = "1" ]; then
    # Digits-only gate (gauntlet round): TG_MSGID comes from the
    # carrier's response — interpolating a non-numeric value into the ref
    # would corrupt the batch; a message_id is always an integer.
    case "$TG_MSGID" in *[!0-9]*) TG_MSGID="" ;; esac
    jq -nc --arg fleet "$FLEET_NAME" --arg msg_id "$PLANE_MSG_ID" \
       --arg dest "$CHAT_ID" --arg ref "$TG_MSGID" \
       '{events:[{event_type:"transmission",emitter:"tg-post",fleet:$fleet,payload:({msg_id:$msg_id,attempt_no:1,carrier:"telegram-tgpost",destination:$dest,state:"carrier_accepted"} + (if $ref == "" then {} else {carrier_ref:("tg:"+$ref)} end))}]}' \
      | plane_emit_events tg-post || true
  fi
  printf '%s\n' "$SAID" || true
  exit 0
fi

if [ "$PLANE_ARMED" = "1" ]; then
  jq -nc --arg fleet "$FLEET_NAME" --arg msg_id "$PLANE_MSG_ID" \
     --arg dest "$CHAT_ID" --arg err "$ERR" \
     '{events:[{event_type:"transmission",emitter:"tg-post",fleet:$fleet,payload:{msg_id:$msg_id,attempt_no:1,carrier:"telegram-tgpost",destination:$dest,state:"failed",error:$err}}]}' \
    | plane_emit_events tg-post || true
fi
echo "tg-post: send REJECTED — message NOT delivered (ok=${OK:-<none>}; error: $ERR)" >&2
printf '%s\n' "$SAID" || true
exit 3
