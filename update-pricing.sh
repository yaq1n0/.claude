#!/usr/bin/env bash
# Best-effort refresh of Claude per-model pricing for the status line.
#
# Anthropic publishes no machine-readable price API, so this pulls from
# LiteLLM's community-maintained price catalog and writes a small cache the
# status line reads. It is intentionally best-effort: on ANY failure (no
# network, bad HTTP, malformed JSON, too few entries) the existing cache is
# left untouched, and the status line falls back to its built-in rates for any
# model it can't find. Only the forward-looking `next≈` estimate uses these
# rates — the `sess $` total comes from Claude Code and is always exact.
#
# Output (~/.claude/pricing.json):
#   { "claude-opus-4-8": {"in": 5, "cr": 0.5, "out": 25}, ... }   # $ per 1M tokens
#
# `out` (output-token rate) feeds the statusline's main-thread/subagent cost
# breakdown; `in`/`cr` alone feed next≈. Missing `out` is not fatal — the
# statusline falls back to 5x the input rate — but real numbers are better.
#
# Run hourly from cron; safe to run by hand anytime.
set -u

URL="https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
OUT="$HOME/.claude/pricing.json"

tmp="$(mktemp "${TMPDIR:-/tmp}/claude-pricing.XXXXXX")" || exit 0
trap 'rm -f "$tmp"' EXIT

raw="$(curl -fsS --max-time 20 "$URL" 2>/dev/null)" || exit 0
[ -n "$raw" ] || exit 0

# Keep only first-party Claude ids (no "us.anthropic.", "vertex_ai/", etc.),
# and derive cache-read from input when the source omits it (0.1x input).
printf '%s' "$raw" | jq '
  [ to_entries[]
    | select(.key | startswith("claude-"))
    | select(.key | test("[/.]") | not)
    | select(.value.input_cost_per_token != null)
    | { key: .key,
        value: {
          in: (.value.input_cost_per_token * 1000000),
          cr: ((.value.cache_read_input_token_cost
                // (.value.input_cost_per_token / 10)) * 1000000),
          out: ((.value.output_cost_per_token
                // (.value.input_cost_per_token * 5)) * 1000000)
        } } ]
  | from_entries
' > "$tmp" 2>/dev/null || exit 0

# Sanity gate: a valid object with a plausible number of models. If the source
# ever changes shape, this fails closed and the good cache survives.
n="$(jq 'length' "$tmp" 2>/dev/null)" || exit 0
[ "${n:-0}" -ge 3 ] 2>/dev/null || exit 0

mv -f "$tmp" "$OUT" && trap - EXIT
