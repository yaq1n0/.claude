#!/usr/bin/env bash
# Claude Code statusLine command.
# Prints one line, e.g.:
#   Opus [█░░░░░░░░░] 17% of 200K · 82% cached · warm 47m03s · cost $1.23|$0.45
#
# The context window size in the bar segment is whatever the stdin payload
# reports (`context_window.context_window_size`) — never hardcoded, so a 1M-context
# model reads "of 1M" without a code change. The percentage is Claude Code's own
# pre-calculated `used_percentage` so it can't drift from the figure Claude Code
# shows elsewhere; only if that field is absent do we compute it from
# current_usage (input side only, which slightly understates it by excluding the
# last response's output tokens — hence the preference for the first-party field).
#
# `cost $total|$subagents` — total is exact (from Claude Code); the trailing
# `|$subagents` is the portion of it spent inside Task/subagent turns (see the
# main-thread-vs-subagent breakdown block below). Omitted entirely when
# subagent spend this session is negligible.
#
# The warm segment is graded, not binary: it counts down to when the prompt
# cache actually expires, colored red/amber/yellow/green as that deadline
# approaches (<5m / <15m / <30m / else), so you can see cache death coming.
#
# Context/cost come from the status stdin (context_window + cost).
# The main/subagent cost split is memoized (see the cost block below): the
# reconstruction walks every transcript byte in the session, which is far too
# expensive to redo on a 1s refreshInterval — and if a render ever outran the
# interval, Claude Code would cancel the in-flight script and the bar would
# silently stop updating altogether.
# Cache hit % = cache_read_input_tokens / (input_tokens + cache_creation_input_tokens
# + cache_read_input_tokens) — only cache_read is an actual hit; cache_creation is
# a write (a miss now, cached for later), so it's excluded from the numerator.
# Cache warmth is derived locally: idle = now - (timestamp of the last transcript
# line that actually carries .message.usage), compared against the prompt-cache
# TTL (auto-detected from the last turns' ephemeral buckets: 1h -> 3600s,
# 5m -> 300s). The TTL slides — it resets on every real API request. Override
# with CLAUDE_STATUSLINE_CACHE_TTL=<seconds>.
# When the TTL can't be auto-detected, we don't guess one — instead of a "warm/cold"
# countdown, the warmth segment shows real elapsed idle time (e.g. "5m12s idle").
# Both are printed as m+s so the value visibly changes on every redraw. When
# warmth can't be determined at all (no transcript), the segment is omitted and
# the elapsed-idle fallback below assumes a warm cache.
# NOTE: this used to key off the transcript file's mtime, but Claude Code appends
# usage-less bookkeeping lines (mode, permission-mode, last-prompt, ai-title,
# system, file-history-snapshot, attachment) after essentially every turn. Those
# bumped mtime with zero connection to whether the server-side cache was actually
# touched, so a long-idle session with any such write would show the countdown
# reset to the full TTL — warm/60m — even though the real cache had already gone
# cold. Anchoring to the last usage-bearing line's own timestamp instead means only
# a genuine API response (a real cache read/write) can rewarm the display; once a
# cache is truly cold it stays COLD until an actual request happens.
# NOTE: the m+s countdown only visibly decays while idle because settings.json sets
# statusLine.refreshInterval — event-driven redraws alone go quiet between turns.
# Don't drop refreshInterval without also dropping the seconds precision here.
# Docs: https://code.claude.com/docs/en/statusline

input=$(cat)

# --- pull stdin fields in one jq pass (tab-separated; "null" sentinel) ---
# EVERY field must be non-empty. Tab is IFS whitespace, so `read` collapses
# runs of it — a single empty field shifts every later field left and silently
# corrupts the whole line (a missing transcript_path once made the context-window
# size read as the percentage). Hence the "-" sentinel below rather than "",
# unwrapped right after the read.
IFS=$'\t' read -r model size used_pct in_tok cc cr sess transcript <<EOF
$(printf '%s' "$input" | jq -r '
  [ (.model.display_name // "Claude"),
    (.context_window.context_window_size // 200000),
    (.context_window.used_percentage // "null"),
    (.context_window.current_usage.input_tokens // "null"),
    (.context_window.current_usage.cache_creation_input_tokens // 0),
    (.context_window.current_usage.cache_read_input_tokens // 0),
    (.cost.total_cost_usd // "null"),
    (.transcript_path // "-")
  ] | @tsv')
EOF
[ "$transcript" = "-" ] && transcript=""

# --- color palette (honors the NO_COLOR convention) ---
if [ -n "$NO_COLOR" ]; then
  R= B= DIM= GREEN= YELLOW= AMBER= RED= CYAN=
else
  R=$'\033[0m'; B=$'\033[1m'; DIM=$'\033[2m'
  GREEN=$'\033[32m'; YELLOW=$'\033[33m'; AMBER=$'\033[38;5;214m'; RED=$'\033[31m'; CYAN=$'\033[36m'
fi

# --- no usage yet (before first API call, or right after /compact) → model only ---
if [ "$in_tok" = "null" ]; then
  printf "%s" "$model"
  exit 0
fi

# --- per-model rates ($ per 1M tokens) ---
# Live rates come from the pricing cache (refreshed out-of-band by
# ~/.claude/update-pricing.sh); the cost reconstruction below reads it directly
# and falls back to built-in per-family rates for any model it doesn't list.
# The `cost $total` figure itself comes straight from Claude Code and is always
# exact regardless of these rates.
PRICE_CACHE="${CLAUDE_STATUSLINE_PRICING:-$HOME/.claude/pricing.json}"

used=$(( in_tok + cc + cr ))     # input side of the last call (feeds the cache-hit ratio)
cached=$(( cc + cr ))

# --- cache warmth: idle time since the last REAL API response vs the prompt-cache TTL ---
# TTL is only knowable when the transcript's tail still has a live cache-write
# bucket to sniff (1h -> 3600s, 5m -> 300s). When that bucket has aged out of the
# tail window (or there's no transcript), we do NOT guess a TTL — guessing 1h
# when the real tier is 5m is exactly the "always shows ~60m" bug. Instead we
# show real elapsed idle time so the user can judge warmth themselves.
# Both the timestamp and the TTL bucket come from ONE 200-line tail. 200 is sized
# off the real gap between usage-bearing lines, which reaches ~98 lines on a
# tool-heavy session — the TTL sniff used to read only 40 lines, so on ~5% of
# renders no bucket was in range and the segment silently swapped the warm
# countdown for elapsed-idle. Widening it looks further back for the tier, which
# is safe because the tier doesn't change mid-session (a resize would show a
# stale tier for a few turns; the flicker was the worse failure).
# `idle` is anchored to the timestamp of the last transcript line carrying
# .message.usage — i.e. an actual model response, the only thing that can really
# read/write the server-side cache — NOT the transcript file's mtime. Claude Code
# appends usage-less bookkeeping lines (mode/permission-mode/last-prompt/ai-title/
# system/file-history-snapshot/attachment) after nearly every turn; keying off
# mtime made every one of those look like a cache rewarm, which is how a cold
# cache could flash back to "warm 60m" with no request in sight. Recomputed fresh
# via date +%s on every render — never a stored/decrementing counter.
warmth_known=0; ttl_known=0; warm=0; rem=0; idle=0; TTL="${CLAUDE_STATUSLINE_CACHE_TTL:-}"
[ -n "$TTL" ] && ttl_known=1
if [ -n "$transcript" ] && [ -f "$transcript" ]; then
  IFS=$'\t' read -r last_usage_ts h1 m5 <<EOF
$(tail -n 200 "$transcript" 2>/dev/null | jq -rs '
  [ ( [ .[] | select(.message?.usage != null) | .timestamp ] | last // "" ),
    ( [ .[] | .message?.usage?.cache_creation?.ephemeral_1h_input_tokens? // 0 ] | max // 0 ),
    ( [ .[] | .message?.usage?.cache_creation?.ephemeral_5m_input_tokens? // 0 ] | max // 0 )
  ] | @tsv' 2>/dev/null)
EOF
  if [ -n "$last_usage_ts" ]; then
    ts_clean="${last_usage_ts%.*}"; ts_clean="${ts_clean%Z}"
    last_epoch=$(date -u -d "$ts_clean" +%s 2>/dev/null)                       # GNU date
    [ -z "$last_epoch" ] && last_epoch=$(date -u -j -f "%Y-%m-%dT%H:%M:%S" "$ts_clean" +%s 2>/dev/null)  # BSD/macOS date
    if [ -n "$last_epoch" ]; then
      idle=$(( $(date +%s) - last_epoch ))
      warmth_known=1
      if [ "$ttl_known" = 0 ]; then
        # TTL tier from the ephemeral cache-write buckets in the same tail read
        if   [ "${h1:-0}" -gt 0 ] 2>/dev/null; then TTL=3600; ttl_known=1
        elif [ "${m5:-0}" -gt 0 ] 2>/dev/null; then TTL=300;  ttl_known=1
        fi   # else: genuinely unknown — no fallback assumption, ttl_known stays 0
      fi
      if [ "$ttl_known" = 1 ] && [ "$idle" -le "$TTL" ]; then warm=1; rem=$(( TTL - idle )); fi
    fi
  fi
fi

# --- percentage of context window used + 10-block bar ---
# Prefer Claude Code's own pre-calculated used_percentage so the bar can't drift
# from the number Claude Code reports elsewhere. Fall back to the input side of
# current_usage only when that field is absent (older Claude Code builds).
if [ "$used_pct" != "null" ]; then
  pct=$(awk -v p="$used_pct" 'BEGIN{ printf "%.0f", p }')
else
  pct=$(awk -v u="$used" -v s="$size" 'BEGIN{ if(s>0) printf "%.0f", u/s*100; else print 0 }')
fi
filled=$(( pct / 10 )); [ "$filled" -gt 10 ] && filled=10; [ "$filled" -lt 0 ] && filled=0
empty=$(( 10 - filled ))
bar=""
for ((i=0;i<filled;i++)); do bar="${bar}█"; done
for ((i=0;i<empty;i++));  do bar="${bar}░"; done


# cache HIT rate: only cache_read tokens are actual hits this call — cache_creation
# tokens are a *write* (a miss now, cached for a future turn), so they must not be
# counted as "hit" or the ratio trends to ~100% on any turn with a large fresh
# context (including the very first turn, when cr=0 and everything is a write).
cached_pct=$(awk -v c="$cr" -v u="$used" 'BEGIN{ if(u>0) printf "%.0f", c/u*100; else print 0 }')

# --- formatters ---
fmt_tok(){ awk -v n="$1" 'BEGIN{
  if(n>=1000000){ v=n/1e6; u="M" } else if(n>=1000){ v=n/1e3; u="K" } else { printf "%d",n; exit }
  if(v==int(v)) printf "%d%s", v, u; else printf "%.1f%s", v, u }'; }
fmt_cost(){ awk -v v="$1" 'BEGIN{ if(v+0<0.005) printf "<$0.01"; else printf "$%.2f",v }'; }
# durations as m+s so the value visibly ticks between redraws: 47m03s / 42s
fmt_dur(){ awk -v n="$1" 'BEGIN{ n=int(n); if(n<0) n=0;
  if(n>=60) printf "%dm%02ds", int(n/60), n%60; else printf "%ds", n }'; }

# Context-window label comes from the payload, so a 1M-context model reads
# "of 1M" with no code change.
size_h=$(fmt_tok "$size")

# --- main-thread vs subagent cost breakdown, reconstructed from the transcripts ---
# `cost $total` above is exact but is one number for everything this session, and
# (per Claude Code's own update timing) the subagent share of it only lands when a
# Task tool_result returns to the main thread — so a fleet of subagents mid-flight
# looks free right up until they all land at once as a lump. We instead reconstruct
# per-turn cost from the transcripts, which are appended live as each agent runs.
#
# WHERE SUBAGENT TURNS LIVE: each subagent gets its OWN transcript file, in a
# sidecar dir beside the session transcript:
#   <session>.jsonl                          <- main thread only
#   <session>/subagents/agent-<id>.jsonl     <- one per subagent (nested ones too)
# Subagent turns are NOT copied into the main transcript, and `isSidechain` is
# never true there (verified 2026-08-04: false/absent on every line) — so keying
# the split off that flag inside one file yields sub=0 forever. Glob the sidecar
# dir instead. Nested subagents (an agent spawning agents) may sit deeper, so
# recurse rather than matching one level.
#
# Every content block of a message is a separate JSONL line sharing one
# message.id/usage (text part + tool_use part, etc. — measured 36 lines for 18
# real messages), so dedupe on message.id or usage gets double/triple-counted.
# Rates come from the same pricing cache as the cost breakdown, including its "out"
# (output-token) rate; when a model or its "out" rate is missing from the cache,
# fall back to the built-in per-family rates below (out defaults to 5x input,
# matching every model in pricing.json).
# This is a reconstruction, not Claude Code's own billing ledger, so it can drift
# a little from the exact `cost $total` above — when it does, main and sub are
# rescaled proportionally so they still add up to the authoritative total instead
# of showing a second, inconsistent number.
main_est="null"; sub_est="null"
if [ -n "$transcript" ] && [ -f "$transcript" ]; then
  # shared cost-of-a-transcript-set reducer; prints one float. Args = jsonl files.
  # Reads $price_json, which the cache-miss branch below populates before calling.
  _tally_cost(){
    [ "$#" -gt 0 ] || { printf '0'; return; }
    jq -n -c --argjson price "$price_json" '
      def rates(model):
        ($price[model]) as $m
        | if $m != null then
            {in: $m.in, cr: $m.cr, out: ($m.out // ($m.in*5))}
          elif (model|test("haiku")) then {in:1, cr:0.1, out:5}
          elif (model|test("sonnet")) then {in:3, cr:0.3, out:15}
          elif (model|test("fable|mythos")) then {in:10, cr:1, out:50}
          else {in:5, cr:0.5, out:25}
          end;
      reduce (inputs | select(.type=="assistant" and .message.usage != null and .message.model != null)) as $e (
        {seen:{}, cost:0};
        (($e.message.id // $e.uuid // "") | tostring) as $mid
        | if ($mid == "") or (.seen[$mid] // false) then .
          else
            rates($e.message.model) as $r
            | ($e.message.usage) as $u
            | ( (($u.input_tokens // 0) * $r.in)
              + (($u.cache_read_input_tokens // 0) * $r.cr)
              + (($u.cache_creation.ephemeral_1h_input_tokens // 0) * $r.in * 2)
              + (($u.cache_creation.ephemeral_5m_input_tokens // 0) * $r.in * 1.25)
              + (($u.output_tokens // 0) * $r.out)
              ) / 1000000 as $c
            | .seen[$mid] = true
            | .cost += $c
          end
      ) | .cost
    ' "$@" 2>/dev/null
  }

  # subagent sidecar dir: <session>.jsonl -> <session>/subagents/**/*.jsonl
  sub_dir="${transcript%.jsonl}/subagents"
  sub_files=()
  if [ -d "$sub_dir" ]; then
    while IFS= read -r f; do sub_files+=("$f"); done < <(find "$sub_dir" -name '*.jsonl' -type f 2>/dev/null)
  fi

  # --- memoization ---
  # The tally above parses every byte of every transcript in the session. That is
  # O(session history) per render, and settings.json drives this script once a
  # second, so on a large session it becomes both a constant CPU burn and a
  # correctness problem: Claude Code cancels an in-flight statusline script when
  # the next update fires, so once a render outruns refreshInterval the bar stops
  # updating with no error anywhere. Measured before this cache: 0.36s wall /
  # 0.22s CPU on a 3.2MB main + 21MB subagent session — roughly a third of the
  # way to that cliff.
  #
  # The tally's inputs only change when a transcript grows, so fingerprint the
  # byte size of every file that feeds it and recompute only when the fingerprint
  # moves. A new turn always appends, so size is a sufficient invalidator (mtime
  # would also fire on the usage-less bookkeeping writes that don't affect cost).
  # Everything else on the line — the countdown especially — stays live each render.
  _sizes(){ stat -f '%z' "$@" 2>/dev/null || stat -c '%s' "$@" 2>/dev/null; }
  fingerprint=$(_sizes "$transcript" "${sub_files[@]}" 2>/dev/null | tr '\n' ' ')
  cache_dir="$HOME/.claude/cache/statusline"
  cache_file="$cache_dir/${transcript##*/}.cost"

  cached_line=""
  [ -f "$cache_file" ] && IFS= read -r cached_line < "$cache_file"
  if [ -n "$cached_line" ] && [ "${cached_line%%$'\t'*}" = "$fingerprint" ]; then
    rest="${cached_line#*$'\t'}"
    main_est="${rest%%$'\t'*}"
    sub_est="${rest#*$'\t'}"
  else
    price_json=$(cat "$PRICE_CACHE" 2>/dev/null); [ -n "$price_json" ] || price_json='{}'
    main_est=$(_tally_cost "$transcript")
    sub_est=0
    [ "${#sub_files[@]}" -gt 0 ] && sub_est=$(_tally_cost "${sub_files[@]}")
    [ -z "$main_est" ] && main_est="null"
    [ -z "$sub_est" ] && sub_est="null"
    # Best-effort write: a failed cache write just means the next render recomputes.
    mkdir -p "$cache_dir" 2>/dev/null &&
      printf '%s\t%s\t%s\n' "$fingerprint" "$main_est" "$sub_est" > "$cache_file" 2>/dev/null
  fi
fi

# Reconcile the reconstruction with the exact `cost $total`.
# When the ledger has caught up (reconstruction <= total), rescale proportionally so
# the two shown numbers add up instead of exposing a second, slightly-off ledger.
# When the ledger LAGS (reconstruction > total — exactly the mid-flight parallel-
# subagent case this whole segment exists for), do NOT rescale: scaling onto a
# lagging total would clamp `sub` right back to the lump-at-completion behavior we
# are trying to escape. Show the raw reconstruction instead, which means `sub` can
# briefly read higher than `total` while a fan-out is still running. That is the
# intended signal, not a bug — it resolves itself when the Task results land.
sub_h=""
if [ "$sess" != "null" ] && [ "$main_est" != "null" ] && [ "$sub_est" != "null" ]; then
  sub_cost=$(awk -v m="$main_est" -v s="$sub_est" -v total="$sess" \
    'BEGIN{ e=m+s; if(e<=0){ print 0 } else if(e<=total+0){ printf "%.6f", s/e*total } else { printf "%.6f", s } }')
  # only show the split once subagent spend is non-trivial; otherwise it's just noise
  is_trivial=$(awk -v s="$sub_cost" 'BEGIN{ print (s+0<0.005) ? 1 : 0 }')
  [ "$is_trivial" = 0 ] && sub_h="$(fmt_cost "$sub_cost")"
fi

# --- colored assembly ---
# context bar/percent, keyed to long-context degradation (tunable via env).
# Defaults: green ≤20% · yellow ≤40% · amber ≤60% · red >60%.
G_MAX=${CTX_GREEN_MAX:-20}; Y_MAX=${CTX_YELLOW_MAX:-40}; A_MAX=${CTX_AMBER_MAX:-60}
if   [ "$pct" -le "$G_MAX" ]; then C_CTX=$GREEN
elif [ "$pct" -le "$Y_MAX" ]; then C_CTX=$YELLOW
elif [ "$pct" -le "$A_MAX" ]; then C_CTX=$AMBER
else C_CTX=$RED; fi

sep="${DIM}·${R}"
parts=("${B}${CYAN}${model}${R} ${C_CTX}[${bar}] ${pct}%${R}${DIM} of ${size_h}${R}")

# cached_pct reflects the LAST call's hit ratio, which stops being true the moment
# the cache is confirmed cold — the next request will be a full miss, not an 86%
# hit. Only show it when the cache isn't known to be dead (unknown-TTL sessions
# still show it, since we can't yet tell if it's stale).
is_cold=0
[ "$ttl_known" = 1 ] && [ "$warm" = 0 ] && is_cold=1
[ "$is_cold" = 0 ] && parts+=("${DIM}${cached_pct}% cached${R}")

# warm segment color: graded by how close the cache is to going cold, not just
# a binary warm/cold — <5m red, <15m amber, <30m yellow, else green.
if [ "$ttl_known" = 1 ]; then
  if [ "$warm" = 1 ]; then
    if   [ "$rem" -lt 300 ];  then C_WARM=$RED
    elif [ "$rem" -lt 900 ];  then C_WARM=$AMBER
    elif [ "$rem" -lt 1800 ]; then C_WARM=$YELLOW
    else C_WARM=$GREEN; fi
    parts+=("${C_WARM}warm $(fmt_dur "$rem")${R}")
  else
    parts+=("${B}${RED}COLD${R}")
  fi
elif [ "$warmth_known" = 1 ]; then
  # TTL couldn't be determined — show real elapsed idle time instead of a
  # guessed countdown (see comment above the warmth block).
  parts+=("${DIM}$(fmt_dur "$idle") idle${R}")
fi

if [ "$sess" != "null" ]; then
  if [ -n "$sub_h" ]; then
    parts+=("${DIM}cost $(fmt_cost "$sess")${R}${DIM}|${AMBER}${sub_h}${R}")
  else
    parts+=("${DIM}cost $(fmt_cost "$sess")${R}")
  fi
fi

# join parts with " · "
out="${parts[0]}"
for ((i=1;i<${#parts[@]};i++)); do out="$out $sep ${parts[i]}"; done
printf "%s" "$out"
