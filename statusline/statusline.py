#!/usr/bin/env python3
# Claude Code statusLine command.
# Prints one line, e.g.:
#   Opus [█░░░░░░░░░] 17% of 200K · 82% cached · warm 47m03s · cost $1.23|$0.45
#
# Port of the previous statusline-command.sh. The bash was correct but hard to
# edit: the logic lived in an embedded ~30-line jq reducer, eight awk one-liners,
# and two separate BSD-vs-GNU fallback pairs (`date -d` / `date -j -f`,
# `stat -f %z` / `stat -c %s`). This is one process with no forks, which also
# matters because settings.json drives it once a second (see the memoization note
# in cost_split).
#
# STDLIB ONLY, and must run under the system interpreter (/usr/bin/python3, 3.9.6
# on this machine). No venv, no `uv`: a 1s-interval statusline cannot pay
# environment-resolution cost, and the config backup this lives in should not need
# a bootstrap to render a status bar. That rules out `match`, PEP 604 `X | Y`
# annotations, and `datetime.fromisoformat` (3.9's cannot parse the trailing `Z`
# in transcript timestamps — hence strptime below).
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
# `|$subagents` is the portion of it spent inside Task/subagent turns (see
# cost_split). Omitted entirely when subagent spend this session is negligible.
#
# The warm segment is graded, not binary: it counts down to when the prompt
# cache actually expires, colored red/amber/yellow/green as that deadline
# approaches (<5m / <15m / <30m / else), so you can see cache death coming.
#
# Docs: https://code.claude.com/docs/en/statusline

import calendar
import datetime
import json
import os
import re
import sys
import time

# ---------------------------------------------------------------------------
# stdin payload
# ---------------------------------------------------------------------------
# The bash read these fields through a single `jq -r … @tsv` pass, which needed a
# "-" sentinel for every possibly-empty field: tab is IFS whitespace, so `read`
# collapsed runs of it and one empty field shifted every later field left,
# silently corrupting the line (a missing transcript_path once made the
# context-window size read as the percentage). That hazard is gone with json.load
# — the sentinel and its unwrapping are not ported.
#
# Note the `is None` checks rather than truthiness tests. jq's `//` falls through
# only on null/false, so a genuine 0 (zero input tokens, zero cache reads) stays
# 0 and must NOT be treated as absent — truthiness would wrongly trigger the
# "no usage yet" early exit below.


def _dig(obj, *path):
    """Nested .get() chain; None if any level is missing or not a dict."""
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _num(value, default):
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class Payload(object):
    def __init__(self, raw):
        self.model = _dig(raw, "model", "display_name") or "Claude"
        self.size = int(_num(_dig(raw, "context_window", "context_window_size"), 200000))
        self.used_pct = _dig(raw, "context_window", "used_percentage")
        usage = _dig(raw, "context_window", "current_usage") or {}
        # in_tok stays None when absent — that's the "no usage yet" signal. Only
        # coerce once we know it's present, so a genuine 0 survives as 0.
        raw_in_tok = usage.get("input_tokens")
        self.in_tok = None if raw_in_tok is None else int(_num(raw_in_tok, 0))
        self.cc = int(_num(usage.get("cache_creation_input_tokens"), 0))
        self.cr = int(_num(usage.get("cache_read_input_tokens"), 0))
        self.sess = _dig(raw, "cost", "total_cost_usd")
        self.transcript = _dig(raw, "transcript_path") or ""


# ---------------------------------------------------------------------------
# color palette (honors the NO_COLOR convention)
# ---------------------------------------------------------------------------
class Palette(object):
    NAMES = ("R", "B", "DIM", "GREEN", "YELLOW", "AMBER", "RED", "CYAN")
    CODES = ("\033[0m", "\033[1m", "\033[2m", "\033[32m", "\033[33m",
             "\033[38;5;214m", "\033[31m", "\033[36m")

    def __init__(self, enabled):
        for name, code in zip(self.NAMES, self.CODES):
            setattr(self, name, code if enabled else "")


# ---------------------------------------------------------------------------
# formatters (were awk one-liners)
# ---------------------------------------------------------------------------
def fmt_tok(n):
    if n >= 1000000:
        value, unit = n / 1e6, "M"
    elif n >= 1000:
        value, unit = n / 1e3, "K"
    else:
        return "%d" % n
    if value == int(value):
        return "%d%s" % (value, unit)
    return "%.1f%s" % (value, unit)


def fmt_cost(value):
    if float(value) < 0.005:
        return "<$0.01"
    return "$%.2f" % float(value)


def fmt_dur(seconds):
    """Durations as m+s so the value visibly ticks between redraws: 47m03s / 42s."""
    seconds = int(seconds)
    if seconds < 0:
        seconds = 0
    if seconds >= 60:
        return "%dm%02ds" % (seconds // 60, seconds % 60)
    return "%ds" % seconds


def pct_of(numerator, denominator):
    """Rounded percentage. '%.0f' keeps C printf's ties-to-even, matching awk."""
    if denominator <= 0:
        return 0
    return int("%.0f" % (numerator / float(denominator) * 100))


# ---------------------------------------------------------------------------
# transcript reading
# ---------------------------------------------------------------------------
def tail_lines(path, count):
    """Last `count` lines, read backwards from EOF (was `tail -n 200`).

    Deliberately not a whole-file read: main transcripts reach several MB and this
    runs once a second.
    """
    chunk_size = 65536
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            remaining = handle.tell()
            blocks = []
            newlines = 0
            while remaining > 0 and newlines <= count:
                read_size = min(chunk_size, remaining)
                remaining -= read_size
                handle.seek(remaining)
                block = handle.read(read_size)
                blocks.append(block)
                newlines += block.count(b"\n")
            data = b"".join(reversed(blocks))
    except (IOError, OSError):
        return []
    text = data.decode("utf-8", "replace")
    return text.splitlines()[-count:]


def parse_lines(lines):
    """JSON-decode, skipping unparseable lines.

    DIVERGENCE from the bash, deliberately: jq --slurp / `inputs` aborts the whole
    stream on one malformed line, so a transcript caught mid-append (a truncated
    final line, which happens because these files are being written live) silently
    dropped the entire warmth segment or the entire cost split. Skipping just the
    bad line is strictly more robust and cannot change output on well-formed input.
    """
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


# ---------------------------------------------------------------------------
# cache warmth: idle time since the last REAL API response vs the prompt-cache TTL
# ---------------------------------------------------------------------------
# TTL is only knowable when the transcript's tail still has a live cache-write
# bucket to sniff (1h -> 3600s, 5m -> 300s). When that bucket has aged out of the
# tail window (or there's no transcript), we do NOT guess a TTL — guessing 1h
# when the real tier is 5m is exactly the "always shows ~60m" bug. Instead we
# show real elapsed idle time so the user can judge warmth themselves.
#
# Both the timestamp and the TTL bucket come from ONE 200-line tail. 200 is sized
# off the real gap between usage-bearing lines, which reaches ~98 lines on a
# tool-heavy session — the TTL sniff used to read only 40 lines, so on ~5% of
# renders no bucket was in range and the segment silently swapped the warm
# countdown for elapsed-idle. Widening it looks further back for the tier, which
# is safe because the tier doesn't change mid-session (a resize would show a
# stale tier for a few turns; the flicker was the worse failure).
#
# `idle` is anchored to the timestamp of the last transcript line carrying
# .message.usage — i.e. an actual model response, the only thing that can really
# read/write the server-side cache — NOT the transcript file's mtime. Claude Code
# appends usage-less bookkeeping lines (mode/permission-mode/last-prompt/ai-title/
# system/file-history-snapshot/attachment) after nearly every turn; keying off
# mtime made every one of those look like a cache rewarm, which is how a cold
# cache could flash back to "warm 60m" with no request in sight. Recomputed fresh
# from the clock on every render — never a stored/decrementing counter.
TAIL_LINES = 200


class Warmth(object):
    def __init__(self):
        self.known = False   # do we have a real idle measurement?
        self.ttl_known = False
        self.warm = False
        self.remaining = 0
        self.idle = 0


def _parse_timestamp(raw):
    """Transcript timestamp -> UTC epoch seconds.

    Strips fractional seconds then the trailing Z, exactly as the bash did, because
    3.9's fromisoformat handles neither.
    """
    cleaned = raw.split(".")[0]
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1]
    try:
        parsed = datetime.datetime.strptime(cleaned, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return calendar.timegm(parsed.timetuple())


def measure_warmth(transcript, now):
    result = Warmth()

    env_ttl = os.environ.get("CLAUDE_STATUSLINE_CACHE_TTL", "")
    ttl = None
    if env_ttl:
        try:
            ttl = int(env_ttl)
            result.ttl_known = True
        except ValueError:
            ttl = None

    if not transcript or not os.path.isfile(transcript):
        return result

    entries = parse_lines(tail_lines(transcript, TAIL_LINES))

    last_ts = None
    max_1h = 0
    max_5m = 0
    for entry in entries:
        usage = _dig(entry, "message", "usage")
        if usage is not None:
            timestamp = entry.get("timestamp")
            if timestamp:
                last_ts = timestamp
        creation = _dig(entry, "message", "usage", "cache_creation") or {}
        max_1h = max(max_1h, int(_num(creation.get("ephemeral_1h_input_tokens"), 0)))
        max_5m = max(max_5m, int(_num(creation.get("ephemeral_5m_input_tokens"), 0)))

    if not last_ts:
        return result

    last_epoch = _parse_timestamp(last_ts)
    if last_epoch is None:
        return result

    result.idle = now - last_epoch
    result.known = True

    if not result.ttl_known:
        # TTL tier from the ephemeral cache-write buckets in the same tail read.
        if max_1h > 0:
            ttl, result.ttl_known = 3600, True
        elif max_5m > 0:
            ttl, result.ttl_known = 300, True
        # else: genuinely unknown — no fallback assumption, ttl_known stays False

    if result.ttl_known and result.idle <= ttl:
        result.warm = True
        result.remaining = ttl - result.idle

    return result


# ---------------------------------------------------------------------------
# main-thread vs subagent cost breakdown, reconstructed from the transcripts
# ---------------------------------------------------------------------------
# `cost $total` from the payload is exact but is one number for everything this
# session, and (per Claude Code's own update timing) the subagent share of it only
# lands when a Task tool_result returns to the main thread — so a fleet of
# subagents mid-flight looks free right up until they all land at once as a lump.
# We instead reconstruct per-turn cost from the transcripts, which are appended
# live as each agent runs.
#
# WHERE SUBAGENT TURNS LIVE: each subagent gets its OWN transcript file, in a
# sidecar dir beside the session transcript:
#   <session>.jsonl                          <- main thread only
#   <session>/subagents/agent-<id>.jsonl     <- one per subagent (nested ones too)
# Subagent turns are NOT copied into the main transcript, and `isSidechain` is
# never true there (verified 2026-08-04: false/absent on every line) — so keying
# the split off that flag inside one file yields sub=0 forever. Walk the sidecar
# dir instead, recursively, since nested subagents (an agent spawning agents) may
# sit deeper than one level.
#
# Every content block of a message is a separate JSONL line sharing one
# message.id/usage (text part + tool_use part, etc. — measured 36 lines for 18
# real messages), so no dedupe means double/triple-counting. The `seen` set is
# shared across every file in one tally call, matching the single jq reduce.
#
# This is a reconstruction, not Claude Code's own billing ledger, so it can drift
# a little from the exact `cost $total` — see reconcile().

FALLBACK_RATES = (
    (re.compile("haiku"), {"in": 1.0, "cr": 0.1, "out": 5.0}),
    (re.compile("sonnet"), {"in": 3.0, "cr": 0.3, "out": 15.0}),
    (re.compile("fable|mythos"), {"in": 10.0, "cr": 1.0, "out": 50.0}),
)
DEFAULT_RATES = {"in": 5.0, "cr": 0.5, "out": 25.0}


def rates(model, prices):
    """$ per 1M tokens.

    Live rates come from the pricing cache (refreshed out-of-band by
    ~/.claude/update-pricing.sh); anything it doesn't list falls back to the
    per-family rates above, with `out` defaulting to 5x input — which matches
    every model currently in pricing.json. The `cost $total` figure itself comes
    straight from Claude Code and is exact regardless of these rates.
    """
    entry = prices.get(model)
    if isinstance(entry, dict):
        rate_in = _num(entry.get("in"), 0.0)
        return {
            "in": rate_in,
            "cr": _num(entry.get("cr"), 0.0),
            "out": _num(entry.get("out"), rate_in * 5),
        }
    for pattern, fallback in FALLBACK_RATES:
        if pattern.search(model):
            return fallback
    return DEFAULT_RATES


def tally_cost(paths, prices):
    seen = set()
    total = 0.0
    for path in paths:
        try:
            handle = open(path, "r")
        except (IOError, OSError):
            continue
        with handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get("type") != "assistant":
                    continue
                usage = _dig(entry, "message", "usage")
                model = _dig(entry, "message", "model")
                if usage is None or model is None:
                    continue
                message_id = _dig(entry, "message", "id") or entry.get("uuid") or ""
                message_id = str(message_id)
                if not message_id or message_id in seen:
                    continue
                seen.add(message_id)
                rate = rates(model, prices)
                creation = usage.get("cache_creation") or {}
                total += (
                    _num(usage.get("input_tokens"), 0) * rate["in"]
                    + _num(usage.get("cache_read_input_tokens"), 0) * rate["cr"]
                    + _num(creation.get("ephemeral_1h_input_tokens"), 0) * rate["in"] * 2
                    + _num(creation.get("ephemeral_5m_input_tokens"), 0) * rate["in"] * 1.25
                    + _num(usage.get("output_tokens"), 0) * rate["out"]
                ) / 1000000.0
    return total


def _subagent_files(transcript):
    base = transcript[:-len(".jsonl")] if transcript.endswith(".jsonl") else transcript
    sub_dir = os.path.join(base, "subagents")
    found = []
    if os.path.isdir(sub_dir):
        for root, _, files in os.walk(sub_dir):
            for name in files:
                if name.endswith(".jsonl"):
                    found.append(os.path.join(root, name))
    # Sorted for a stable fingerprint. The bash used raw `find` order, which is
    # filesystem order and not guaranteed stable across directory mutations.
    return sorted(found)


def cost_split(transcript):
    """(main_cost, sub_cost) or (None, None). Memoized on transcript byte sizes.

    The tally parses every byte of every transcript in the session. That is
    O(session history) per render, and settings.json drives this once a second, so
    on a large session it becomes both a constant CPU burn and a correctness
    problem: Claude Code cancels an in-flight statusline script when the next
    update fires, so once a render outruns refreshInterval the bar stops updating
    with no error anywhere. Measured on the bash before its cache: 0.36s wall on a
    3.2MB main + 21MB subagent session — a third of the way to that cliff.

    The tally's inputs only change when a transcript grows, so fingerprint the byte
    size of every file that feeds it and recompute only when the fingerprint moves.
    A new turn always appends, so size is a sufficient invalidator (mtime would
    also fire on the usage-less bookkeeping writes that don't affect cost).
    Everything else on the line — the countdown especially — stays live each render.
    """
    if not transcript or not os.path.isfile(transcript):
        return None, None

    sub_files = _subagent_files(transcript)

    sizes = []
    for path in [transcript] + sub_files:
        try:
            sizes.append(str(os.path.getsize(path)))
        except (IOError, OSError):
            continue
    fingerprint = " ".join(sizes) + " "

    cache_dir = os.path.join(os.path.expanduser("~"), ".claude", "cache", "statusline")
    cache_file = os.path.join(cache_dir, os.path.basename(transcript) + ".cost")

    # Same path and same `fingerprint\tmain\tsub` line format as the bash, so a
    # cutover or rollback doesn't invalidate an existing cache. (The fingerprint
    # value itself may differ once because of the sort above — one recompute.)
    try:
        with open(cache_file, "r") as handle:
            cached = handle.readline().rstrip("\n")
        parts = cached.split("\t")
        if len(parts) == 3 and parts[0] == fingerprint:
            return float(parts[1]), float(parts[2])
    except (IOError, OSError, ValueError):
        pass

    prices = {}
    price_path = os.environ.get(
        "CLAUDE_STATUSLINE_PRICING",
        os.path.join(os.path.expanduser("~"), ".claude", "pricing.json"),
    )
    try:
        with open(price_path, "r") as handle:
            loaded = json.load(handle)
        if isinstance(loaded, dict):
            prices = loaded
    except (IOError, OSError, ValueError):
        prices = {}

    main_cost = tally_cost([transcript], prices)
    sub_cost = tally_cost(sub_files, prices) if sub_files else 0.0

    # Best-effort write: a failed cache write just means the next render recomputes.
    try:
        if not os.path.isdir(cache_dir):
            os.makedirs(cache_dir)
        with open(cache_file, "w") as handle:
            handle.write("%s\t%r\t%r\n" % (fingerprint, main_cost, sub_cost))
    except (IOError, OSError):
        pass

    return main_cost, sub_cost


def reconcile(main_cost, sub_cost, session_total):
    """Subagent share of the authoritative total, or None to omit the segment.

    When the ledger has caught up (reconstruction <= total), rescale proportionally
    so the two shown numbers add up instead of exposing a second, slightly-off
    ledger. When the ledger LAGS (reconstruction > total — exactly the mid-flight
    parallel-subagent case this whole segment exists for), do NOT rescale: scaling
    onto a lagging total would clamp `sub` right back to the lump-at-completion
    behavior we are trying to escape. Show the raw reconstruction instead, which
    means `sub` can briefly read higher than `total` while a fan-out is still
    running. That is the intended signal, not a bug — it resolves itself when the
    Task results land.
    """
    if session_total is None or main_cost is None or sub_cost is None:
        return None
    estimated = main_cost + sub_cost
    if estimated <= 0:
        value = 0.0
    elif estimated <= float(session_total):
        value = float("%.6f" % (sub_cost / estimated * float(session_total)))
    else:
        value = float("%.6f" % sub_cost)
    # Only show the split once subagent spend is non-trivial; otherwise it's noise.
    if value < 0.005:
        return None
    return value


# ---------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------
def _env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def render(payload, warmth, colors):
    # percentage of context window used + 10-block bar.
    # Prefer Claude Code's own pre-calculated used_percentage so the bar can't
    # drift from the number Claude Code reports elsewhere. Fall back to the input
    # side of current_usage only when that field is absent (older builds).
    if payload.used_pct is not None:
        pct = int("%.0f" % _num(payload.used_pct, 0))
    else:
        used = payload.in_tok + payload.cc + payload.cr
        pct = pct_of(used, payload.size)

    filled = int(pct / 10)
    filled = 10 if filled > 10 else (0 if filled < 0 else filled)
    bar = "█" * filled + "░" * (10 - filled)

    # cache HIT rate: only cache_read tokens are actual hits this call —
    # cache_creation tokens are a *write* (a miss now, cached for a future turn), so
    # they must not be counted as "hit" or the ratio trends to ~100% on any turn
    # with a large fresh context (including the very first turn, when cr=0 and
    # everything is a write).
    input_side = payload.in_tok + payload.cc + payload.cr
    cached_pct = pct_of(payload.cr, input_side)

    # Context bar/percent color, keyed to long-context degradation (tunable).
    # Defaults: green <=20% · yellow <=40% · amber <=60% · red >60%.
    green_max = _env_int("CTX_GREEN_MAX", 20)
    yellow_max = _env_int("CTX_YELLOW_MAX", 40)
    amber_max = _env_int("CTX_AMBER_MAX", 60)
    if pct <= green_max:
        ctx_color = colors.GREEN
    elif pct <= yellow_max:
        ctx_color = colors.YELLOW
    elif pct <= amber_max:
        ctx_color = colors.AMBER
    else:
        ctx_color = colors.RED

    # Context-window label comes from the payload, so a 1M-context model reads
    # "of 1M" with no code change.
    parts = ["%s%s%s%s %s[%s] %d%%%s%s of %s%s" % (
        colors.B, colors.CYAN, payload.model, colors.R,
        ctx_color, bar, pct, colors.R,
        colors.DIM, fmt_tok(payload.size), colors.R,
    )]

    # cached_pct reflects the LAST call's hit ratio, which stops being true the
    # moment the cache is confirmed cold — the next request will be a full miss,
    # not an 86% hit. Only show it when the cache isn't known to be dead
    # (unknown-TTL sessions still show it, since we can't yet tell if it's stale).
    is_cold = warmth.ttl_known and not warmth.warm
    if not is_cold:
        parts.append("%s%d%% cached%s" % (colors.DIM, cached_pct, colors.R))

    # warm segment color: graded by how close the cache is to going cold, not just
    # a binary warm/cold — <5m red, <15m amber, <30m yellow, else green.
    if warmth.ttl_known:
        if warmth.warm:
            if warmth.remaining < 300:
                warm_color = colors.RED
            elif warmth.remaining < 900:
                warm_color = colors.AMBER
            elif warmth.remaining < 1800:
                warm_color = colors.YELLOW
            else:
                warm_color = colors.GREEN
            parts.append("%swarm %s%s" % (warm_color, fmt_dur(warmth.remaining), colors.R))
        else:
            parts.append("%s%sCOLD%s" % (colors.B, colors.RED, colors.R))
    elif warmth.known:
        # TTL couldn't be determined — show real elapsed idle time instead of a
        # guessed countdown (see the warmth block comment above).
        parts.append("%s%s idle%s" % (colors.DIM, fmt_dur(warmth.idle), colors.R))

    if payload.sess is not None:
        main_cost, sub_cost = cost_split(payload.transcript)
        share = reconcile(main_cost, sub_cost, payload.sess)
        total = fmt_cost(payload.sess)
        if share is not None:
            parts.append("%scost %s%s%s|%s%s%s" % (
                colors.DIM, total, colors.R,
                colors.DIM, colors.AMBER, fmt_cost(share), colors.R,
            ))
        else:
            parts.append("%scost %s%s" % (colors.DIM, total, colors.R))

    separator = " %s·%s " % (colors.DIM, colors.R)
    return separator.join(parts)


def build(raw, now):
    payload = Payload(raw)
    colors = Palette(not os.environ.get("NO_COLOR"))

    # No usage yet (before the first API call, or right after /compact) -> model
    # only. Uncolored, matching the bash.
    if payload.in_tok is None:
        return payload.model

    return render(payload, measure_warmth(payload.transcript, now), colors)


def main():
    model = "Claude"
    try:
        raw = json.load(sys.stdin)
        if not isinstance(raw, dict):
            raw = {}
        model = str(_dig(raw, "model", "display_name") or "Claude")
        sys.stdout.write(build(raw, int(time.time())))
    except Exception:
        # A statusline failure is SILENT — Claude Code renders nothing and reports
        # no error anywhere. Degrade to the model name rather than a blank bar, and
        # always exit 0.
        sys.stdout.write(model)
    return 0


if __name__ == "__main__":
    sys.exit(main())
