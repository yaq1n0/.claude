#!/usr/bin/env python3
# Claude Code statusLine command. A pure display layer: every value comes from the
# JSON payload Claude Code pipes to stdin, plus the clock for the countdown. No
# transcript reading, no cache files, no pricing table.
#
#   Opus 5.5 [██░░░░░░┃░░░░░░░░░░░] 103K/400K · warm 53m · $1.50      5h 7% 3h30 · 7d 10% 2d2h
#
# Segments, in order (misses appears only when something needs attention):
#   model      display name; effort/fast appended only when not the default
#   context    bar = the FULL context window; ┃ = the auto-compact point.
#              Text is tokens in context / auto-compact window. Colored by
#              used_percentage, which Claude Code measures against the
#              auto-compact window (since 2.1.336), not the full window, on a
#              smooth green -> yellow -> amber -> red gradient (see
#              GRADIENT_STOPS, shared by every segment coloured by danger).
#   cache      warm countdown to prompt-cache expiry (seconds shown under 15m),
#              or COLD once it has expired
#   cost       session cost, as Claude Code reports it
#   misses     cache misses Claude Code did not expect, for 10 min after one
#   limits     right-aligned: 5h / 7d / spend limit used, then time until it
#              resets. Colored by pace: the usage projected at reset if you keep
#              going at this window's rate so far (see limit_color). Aligned to
#              $COLUMNS, which Claude Code sets; if the line is too narrow (or
#              COLUMNS is unset) they follow the rest after a separator instead.
#
# The subagent cost split this script used to reconstruct from transcripts was
# removed: it was for after-the-fact analysis, not live decisions. It is in git
# history (commit 38b4494) if wanted for an offline analysis script.
#
# STDLIB ONLY, and must run under the system interpreter (/usr/bin/python3, 3.9):
# settings.json runs it every second, so no venv or bootstrap.
#
# Set CLAUDE_STATUSLINE_DUMP=1 to write each raw payload to
# ~/.claude/cache/statusline/last_payload.json for inspection.
#
# Docs: https://code.claude.com/docs/en/statusline

import json
import os
import re
import sys
import time

BAR_CELLS = 20
MISS_SHOW_SECONDS = 600
LIMIT_WINDOWS = (("five_hour", "5h", 5 * 3600), ("seven_day", "7d", 7 * 86400),
                 ("spend_limit", "spend", None))  # spend: period not in payload
# Early in a window the projection is noise (2% in the first 5 minutes would
# project to 120%), so count at least this much of the window as elapsed.
MIN_ELAPSED = 0.25
RIGHT_MARGIN = 2  # columns left free at the right edge


def dig(obj, *path):
    """Nested .get() chain; None if any level is missing or not a dict."""
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def num(value):
    """float, or None when absent or not a number. A genuine 0 stays 0."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


class Palette(object):
    NAMES = ("R", "B", "DIM", "AMBER", "RED", "CYAN")
    CODES = ("\033[0m", "\033[1m", "\033[2m", "\033[38;5;214m", "\033[31m",
             "\033[36m")

    def __init__(self, enabled, truecolor=None):
        for name, code in zip(self.NAMES, self.CODES):
            setattr(self, name, code if enabled else "")
        self.enabled = enabled
        if truecolor is None:
            truecolor = os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")
        self.truecolor = truecolor

    def rgb(self, r, g, b):
        """Foreground escape for an RGB colour: 24-bit where the terminal says it
        supports it (COLORTERM), else the nearest cell of the 256-colour cube."""
        if not self.enabled:
            return ""
        if self.truecolor:
            return "\033[38;2;%d;%d;%dm" % (r, g, b)
        level = [int(round(v / 255.0 * 5)) for v in (r, g, b)]
        return "\033[38;5;%dm" % (16 + 36 * level[0] + 6 * level[1] + level[2])


# ---------------------------------------------------------------------------
# formatters
# ---------------------------------------------------------------------------
def fmt_tok(n):
    # Pick the unit from the rounded value, so 999.6K reads 1M and 9.96K reads 10K.
    n = float(n)
    if n < 999.5:
        return "%d" % n
    scale, unit = (1e6, "M") if n >= 999500 else (1e3, "K")
    value = n / scale
    value = round(value, 1) if value < 9.95 else float(int(value + 0.5))
    return ("%d%s" if value == int(value) else "%.1f%s") % (value, unit)


def fmt_cost(value):
    return "<$0.01" if value < 0.005 else "$%.2f" % value


def fmt_countdown(seconds):
    """53m above 15 minutes; 14m09s / 42s below, where the seconds matter."""
    seconds = max(0, int(seconds))
    if seconds >= 900:
        return "%dm" % (seconds // 60)
    if seconds >= 60:
        return "%dm%02ds" % (seconds // 60, seconds % 60)
    return "%ds" % seconds


def fmt_reset(seconds):
    """Time until a limit resets: 42m, 3h30, 2d2h."""
    minutes = max(0, int(seconds)) // 60
    if minutes < 60:
        return "%dm" % minutes
    if minutes < 1440:
        return "%dh%02d" % (minutes // 60, minutes % 60)
    return "%dd%dh" % (minutes // 1440, minutes % 1440 // 60)


ANSI = re.compile(r"\033\[[0-9;]*m")


def visible_len(text):
    return len(ANSI.sub("", text))


# ---------------------------------------------------------------------------
# auto-compact window
# ---------------------------------------------------------------------------
# Claude Code does not send the auto-compact window's size, but used_percentage is
# total_input_tokens as a percentage of it, so it can be recovered. used_percentage
# arrives as a whole number, rounded (observed: 102596 tokens of a 400K window,
# 25.65%, arrived as 26), which leaves an interval of possible sizes. The configured
# size is a round figure (e.g. 400K), so:
#   - exactly one multiple of 100K (else of 50K) in the interval -> that size
#   - more than one -> ambiguous (early in a session) -> None: no marker, and the
#     text shows the full window rather than a guess
#   - none -> a non-round window: the centre to the nearest 1K, which can move by a
#     few K as the session grows
# When auto-compact is off, or before 2.1.336 (when used_percentage was of the full
# window), the result is the full window or None, so no marker is drawn.
SNAP_STEPS = (100000, 50000)


def autocompact_window(used, used_pct, size):
    if used is None or used_pct is None or used <= 0 or used_pct <= 0:
        return None
    centre = used * 100.0 / used_pct
    if used_pct != int(used_pct):
        return min(size, centre)
    low = used * 100.0 / (used_pct + 0.5) * (1 - 1e-9)
    high = used * 100.0 / (used_pct - 0.5) * (1 + 1e-9)
    high = min(high, size * (1 + 1e-9))
    for step in SNAP_STEPS:
        candidates = [k * step for k in range(int(-(-low // step)), int(high // step) + 1)]
        if len(candidates) == 1:
            return float(min(size, candidates[0]))
        if len(candidates) > 1:
            return None
    return min(size, round(centre, -3))


# ---------------------------------------------------------------------------
# segments
# ---------------------------------------------------------------------------
def model_segment(raw, c):
    name = dig(raw, "model", "display_name") or "Claude"
    text = "%s%s%s%s" % (c.B, c.CYAN, name, c.R)
    effort = dig(raw, "effort", "level")
    default_effort = os.environ.get("CLAUDE_STATUSLINE_DEFAULT_EFFORT", "medium")
    if effort and effort != default_effort:
        text += "%s·%s%s" % (c.DIM, effort, c.R)
    if raw.get("fast_mode") is True:
        text += "%s·fast%s" % (c.AMBER, c.R)
    return text


# ---------------------------------------------------------------------------
# danger gradient: every "how close to trouble" colour (context, cache countdown,
# limits) comes from here, so they read as one scale.
# ---------------------------------------------------------------------------
# Stops on a 0 (safe) .. 1 (danger) scale; the colour is linearly interpolated
# between neighbouring stops, so it shifts smoothly rather than in bands.
GRADIENT_STOPS = (
    (0.00, (80, 200, 90)),    # green
    (0.45, (225, 205, 60)),   # yellow
    (0.75, (255, 160, 30)),   # amber
    (1.00, (230, 55, 55)),    # red
)


def gradient_rgb(value, safe, danger):
    """RGB for value on the gradient: green at `safe`, red at `danger`, clamped
    beyond either. Works in either direction (danger may be below safe)."""
    x = min(1.0, max(0.0, (value - safe) / float(danger - safe)))
    for (x0, c0), (x1, c1) in zip(GRADIENT_STOPS, GRADIENT_STOPS[1:]):
        if x <= x1:
            t = (x - x0) / (x1 - x0)
            return tuple(int(round(a + (b - a) * t)) for a, b in zip(c0, c1))
    return GRADIENT_STOPS[-1][1]


def danger_color(value, safe, danger, c):
    return c.rgb(*gradient_rgb(value, safe, danger))


def context_color(pct, c):
    # % of the auto-compact window: green when empty, red at CTX_RED_AT (default 70).
    return danger_color(pct, 0, max(1, env_int("CTX_RED_AT", 70)), c)


def context_segment(raw, c):
    size = num(dig(raw, "context_window", "context_window_size"))
    used = num(dig(raw, "context_window", "total_input_tokens"))
    used_pct = num(dig(raw, "context_window", "used_percentage"))
    if not size or used is None:
        return None

    ac = autocompact_window(used, used_pct, size)
    marker = None
    if ac is not None and ac < size:
        marker = min(BAR_CELLS - 1, int(round(ac * BAR_CELLS / size)))
    filled = int(min(BAR_CELLS, max(0.0, used * BAR_CELLS / size)))

    pct = used_pct if used_pct is not None else used * 100.0 / size
    color = context_color(pct, c)
    cells = []
    for i in range(BAR_CELLS):
        if i == marker:
            cells.append("%s%s┃%s%s" % (c.R, c.RED, c.R, color))
        else:
            cells.append("█" if i < filled else "░")
    limit = ac if ac is not None else size
    return "%s[%s]%s %s/%s" % (color, "".join(cells), c.R, fmt_tok(used), fmt_tok(limit))


def cache_segment(raw, now, c):
    pc = raw.get("prompt_cache")
    if not isinstance(pc, dict):
        return None
    expires = num(pc.get("expires_at"))
    left = None if expires is None else expires - now
    # Past expires_at counts as cold even if `warm` has not caught up yet.
    if pc.get("warm") is True and left is not None and left > 0:
        # Green with 30 min or more left, red at 5 min.
        color = danger_color(left, 1800, 300, c)
        return "%swarm %s%s" % (color, fmt_countdown(left), c.R)
    expired = pc.get("warm") is True and left is not None and left <= 0
    if expired or (pc.get("warm") is False and pc.get("caching_observed") is True):
        return "%s%sCOLD%s" % (c.B, c.RED, c.R)
    return None


def miss_segment(raw, now, c):
    pc = raw.get("prompt_cache")
    if not isinstance(pc, dict):
        return None
    unexpected = int((num(pc.get("misses")) or 0) - (num(pc.get("expected_rebuilds")) or 0))
    last = num(pc.get("last_miss_at"))
    if unexpected <= 0 or last is None or now - last > MISS_SHOW_SECONDS:
        return None
    text = "%d unexpected miss%s" % (unexpected, "" if unexpected == 1 else "es")
    causes = dig(pc, "last_miss_cause", "causes")
    if isinstance(causes, str):
        causes = [causes]
    if isinstance(causes, list) and causes:
        text += " [%s]" % ",".join(str(x) for x in causes[:2])
    return "%s%s%s" % (c.AMBER, text, c.R)


def limit_color(pct, left, length, c):
    """With a reset time, judge the projected usage at reset (high usage with long
    to go is worse than the same usage about to reset); without one, judge usage
    as it stands. Green at 60% or less, red at 100% (on course to hit the limit,
    or already there); yellow around 78%, amber around 90%."""
    if left is not None and length:
        elapsed = min(1.0, max(MIN_ELAPSED, 1 - left / float(length)))
        pct = pct / elapsed
    return danger_color(pct, 60, 100, c)


def limit_segments(raw, now, c):
    out = []
    limits = raw.get("rate_limits")
    if not isinstance(limits, dict):
        return out
    for key, label, length in LIMIT_WINDOWS:
        pct = num(dig(limits, key, "used_percentage"))
        if pct is None:
            continue
        resets = num(dig(limits, key, "resets_at"))
        left = resets - now if resets is not None and resets > now else None
        text = "%s %d%%" % (label, int(pct + 0.5))
        if left is not None:
            text += " " + fmt_reset(left)
        out.append("%s%s%s" % (limit_color(pct, left, length, c), text, c.R))
    return out


def terminal_columns():
    try:
        return int(os.environ.get("COLUMNS", ""))
    except ValueError:
        return 0


def build(raw, now, colors=None, cols=None):
    c = colors or Palette(not os.environ.get("NO_COLOR"))
    cols = terminal_columns() if cols is None else cols
    sep = " %s·%s " % (c.DIM, c.R)
    head = model_segment(raw, c)
    ctx = context_segment(raw, c)
    # No usage yet (before the first API call) -> model only.
    if ctx is None:
        return head
    parts = [head + " " + ctx]
    cache = cache_segment(raw, now, c)
    if cache:
        parts.append(cache)
    cost = num(dig(raw, "cost", "total_cost_usd"))
    if cost is not None:
        parts.append("%s%s%s" % (c.DIM, fmt_cost(cost), c.R))
    miss = miss_segment(raw, now, c)
    if miss:
        parts.append(miss)
    left = sep.join(parts)
    limits = limit_segments(raw, now, c)
    if not limits:
        return left
    right = sep.join(limits)
    gap = cols - RIGHT_MARGIN - visible_len(left) - visible_len(right)
    if gap >= 3:
        return left + " " * gap + right
    return left + sep + right


def dump(raw):
    try:
        folder = os.path.join(os.path.expanduser("~"), ".claude", "cache", "statusline")
        if not os.path.isdir(folder):
            os.makedirs(folder)
        tmp = os.path.join(folder, "last_payload.json.tmp")
        with open(tmp, "w") as handle:
            json.dump(raw, handle, indent=1, sort_keys=True)
        os.rename(tmp, os.path.join(folder, "last_payload.json"))
    except (IOError, OSError):
        pass


def main():
    name = "Claude"
    try:
        raw = json.load(sys.stdin)
        if not isinstance(raw, dict):
            raw = {}
        name = str(dig(raw, "model", "display_name") or "Claude")
        if os.environ.get("CLAUDE_STATUSLINE_DUMP"):
            dump(raw)
        sys.stdout.write(build(raw, time.time()))
    except Exception:
        # A statusline failure is SILENT: Claude Code renders nothing and reports
        # no error. Degrade to the model name and always exit 0.
        sys.stdout.write(name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
