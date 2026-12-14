#!/usr/bin/env python3
"""Tests for statusline.py.

Run with the interpreter the statusline actually uses:
    cd ~/.claude/statusline && /usr/bin/python3 -m unittest -v
"""

import io
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import statusline  # noqa: E402

NOW = 1796445000  # fixed clock so countdowns are deterministic


def strip_ansi(text):
    return re.sub(r"\033\[[0-9;]*m", "", text)


def payload(**overrides):
    """A payload shaped like a real one (captured 2026-12-05, Claude Code 2.1.336);
    override any leaf via dotted kwargs (a__b=value), None removes the key."""
    base = {
        "model": {"display_name": "Opus 5.5", "id": "claude-opus-5-5"},
        "effort": {"level": "medium"},
        "fast_mode": False,
        "context_window": {
            "context_window_size": 1000000,
            "total_input_tokens": 102596,
            "used_percentage": 26,
            "current_usage": {"input_tokens": 2, "cache_creation_input_tokens": 193,
                              "cache_read_input_tokens": 102401, "output_tokens": 8},
        },
        "prompt_cache": {
            "warm": True, "caching_observed": True, "ttl": "1h",
            "expires_at": NOW + 3206, "misses": 1, "expected_rebuilds": 0,
            "last_miss_at": NOW - 4000, "last_miss_cause": None,
        },
        "cost": {"total_cost_usd": 1.4974},
        "rate_limits": {"five_hour": {"used_percentage": 7, "resets_at": NOW + 12600},
                        "seven_day": {"used_percentage": 10, "resets_at": NOW + 181800}},
    }
    for dotted, value in overrides.items():
        keys = dotted.split("__")
        target = base
        for key in keys[:-1]:
            target = target.setdefault(key, {})
        if value is None:
            target.pop(keys[-1], None)
        else:
            target[keys[-1]] = value
    return base


LIMITS = "5h 7% 3h30 · 7d 10% 2d2h"


def render(raw, cols=0):
    """cols=0: no alignment, limits follow after a separator."""
    return strip_ansi(statusline.build(raw, NOW, cols=cols))


class FormatterTests(unittest.TestCase):
    def test_fmt_tok(self):
        self.assertEqual(statusline.fmt_tok(999), "999")
        self.assertEqual(statusline.fmt_tok(9960), "10K")
        self.assertEqual(statusline.fmt_tok(999600), "1M")
        self.assertEqual(statusline.fmt_tok(1500), "1.5K")
        self.assertEqual(statusline.fmt_tok(102596), "103K")
        self.assertEqual(statusline.fmt_tok(400000), "400K")
        self.assertEqual(statusline.fmt_tok(1000000), "1M")

    def test_fmt_cost(self):
        self.assertEqual(statusline.fmt_cost(0.004), "<$0.01")
        self.assertEqual(statusline.fmt_cost(1.4974), "$1.50")

    def test_countdown_drops_seconds_above_15_minutes(self):
        self.assertEqual(statusline.fmt_countdown(3206), "53m")
        self.assertEqual(statusline.fmt_countdown(900), "15m")
        self.assertEqual(statusline.fmt_countdown(899), "14m59s")
        self.assertEqual(statusline.fmt_countdown(42), "42s")
        self.assertEqual(statusline.fmt_countdown(-5), "0s")

    def test_fmt_reset(self):
        self.assertEqual(statusline.fmt_reset(42 * 60 + 59), "42m")
        self.assertEqual(statusline.fmt_reset(12600), "3h30")
        self.assertEqual(statusline.fmt_reset(181800), "2d2h")


class AutocompactWindowTests(unittest.TestCase):
    def test_recovers_400k_from_real_payload(self):
        self.assertEqual(statusline.autocompact_window(102596, 26, 1e6), 400000)

    # Claude Code's rounding of used_percentage is observed, not documented: check
    # both half-up (JavaScript Math.round) and Python's half-to-even.
    ROUNDINGS = (lambda x: int(x + 0.5), round)

    def sweep(self, window, size, start, stop=None, step=500):
        """{used: result} for every whole-number rounding, from `start` tokens up."""
        stop = stop or window
        out = {}
        for rnd in self.ROUNDINGS:
            for used in range(start, stop, step):
                pct = rnd(used * 100.0 / window)
                out.setdefault(used, set()).add(statusline.autocompact_window(used, pct, size))
        return out

    def test_400k_is_never_wrong_and_certain_above_18k(self):
        for used, results in self.sweep(400000, 1e6, 1000).items():
            self.assertTrue(results <= {400000, None}, (used, results))
            if used > 18000:
                self.assertEqual(results, {400000}, used)

    def test_autocompact_off_never_draws_a_marker(self):
        # Full window as the compact window: early ambiguity must give None, never 800K/900K.
        for used, results in self.sweep(1000000, 1e6, 1000).items():
            self.assertTrue(results <= {1000000, None}, (used, results))

    def test_non_round_window_stays_close(self):
        for used, results in self.sweep(167000, 2e5, 30000).items():
            for r in results - {None}:
                self.assertLessEqual(abs(r - 167000), 6000, (used, r))
        self.assertEqual(statusline.autocompact_window(83500, 50, 2e5), 167000)

    def test_fractional_percentage_is_used_directly(self):
        self.assertAlmostEqual(statusline.autocompact_window(100000, 25.0001, 1e6), 399998.4, 0)

    def test_unknown_when_no_usage(self):
        self.assertIsNone(statusline.autocompact_window(0, 0, 1e6))
        self.assertIsNone(statusline.autocompact_window(1000, None, 1e6))


class LineTests(unittest.TestCase):
    def test_full_line_in_order(self):
        self.assertEqual(
            render(payload()),
            "Opus 5.5 [██░░░░░░┃░░░░░░░░░░░] 103K/400K · warm 53m · $1.50 · " + LIMITS)

    def test_limits_right_aligned_to_columns(self):
        out = render(payload(), cols=120)
        self.assertEqual(len(out), 120 - statusline.RIGHT_MARGIN)
        self.assertRegex(out, r"\$1\.50 {3,}" + re.escape(LIMITS) + "$")
        colored = statusline.build(payload(), NOW, statusline.Palette(True), cols=120)
        self.assertEqual(statusline.visible_len(colored), len(out))

    def test_limits_follow_when_too_narrow(self):
        self.assertTrue(render(payload(), cols=70).endswith("$1.50 · " + LIMITS))

    def test_marker_is_at_compact_point_on_full_window_bar(self):
        bar = re.search(r"\[(.*)\]", render(payload())).group(1)
        self.assertEqual(len(bar), statusline.BAR_CELLS)
        self.assertEqual(bar.index("┃"), 8)  # 400K of 1M = 40% of 20 cells

    def test_no_marker_when_autocompact_off(self):
        out = render(payload(context_window__used_percentage=10))
        self.assertNotIn("┃", out)
        self.assertIn("103K/1M", out)

    def test_model_only_before_first_response(self):
        self.assertEqual(render(payload(context_window__total_input_tokens=None)), "Opus 5.5")

    def test_effort_and_fast_only_when_not_default(self):
        out = render(payload(effort__level="high", fast_mode=True))
        self.assertTrue(out.startswith("Opus 5.5·high·fast "))
        self.assertTrue(render(payload()).startswith("Opus 5.5 ["))

    def test_cold(self):
        out = render(payload(prompt_cache__warm=False, prompt_cache__expires_at=NOW - 10))
        self.assertIn(" · COLD · ", out)

    def test_no_cache_segment_before_caching_observed(self):
        out = render(payload(prompt_cache__warm=False, prompt_cache__caching_observed=False))
        self.assertNotIn("COLD", out)
        self.assertNotIn("warm", out)

    def test_past_expiry_is_cold_even_if_warm_flag_lags(self):
        out = render(payload(prompt_cache__expires_at=NOW - 1))
        self.assertIn(" · COLD · ", out)
        self.assertNotIn("warm", out)

    def test_no_marker_early_when_ambiguous(self):
        out = render(payload(context_window__total_input_tokens=6000,
                             context_window__used_percentage=2))
        self.assertNotIn("┃", out)
        self.assertIn("6K/1M", out)

    def test_countdown_shows_seconds_near_expiry(self):
        self.assertIn("warm 4m12s", render(payload(prompt_cache__expires_at=NOW + 252)))

    def test_unexpected_miss_shown_for_ten_minutes_with_cause(self):
        raw = payload(prompt_cache__last_miss_at=NOW - 60,
                      prompt_cache__last_miss_cause={"causes": ["tools_added"]})
        self.assertIn("$1.50 · 1 unexpected miss [tools_added] · 5h", render(raw))
        raw["prompt_cache"]["last_miss_at"] = NOW - 601
        self.assertNotIn("miss", render(raw))

    def test_expected_misses_not_shown(self):
        raw = payload(prompt_cache__last_miss_at=NOW - 60, prompt_cache__expected_rebuilds=1)
        self.assertNotIn("miss", render(raw))

    def test_limit_color_is_pace_toward_reset(self):
        c = statusline.Palette(True, truecolor=True)
        color = lambda pct, left, length=18000: statusline.limit_color(pct, left, length, c)
        at = lambda projected: statusline.danger_color(projected, 60, 100, c)
        green, red = at(0), at(100)
        self.assertEqual(color(7, 12600), green)       # 7% at 30% through -> 23%
        self.assertEqual(color(40, 12600), red)        # 40% at 30% through -> 133%
        self.assertEqual(color(80, 600), at(80 / (1 - 600 / 18000.0)))  # ~83%: yellow
        self.assertEqual(color(95, 300), at(95 / (1 - 300 / 18000.0)))  # ~97%: amber-red
        self.assertEqual(color(2, 17700), green)       # first minutes: floor, not 120%
        self.assertEqual(color(30, 17700), red)        # 30% in minutes is still a burn
        self.assertEqual(color(80, None), at(80))      # no reset time: usage as is
        self.assertEqual(color(92, None, None), at(92))

    def test_limit_segments_colored(self):
        c = statusline.Palette(True, truecolor=True)
        green = statusline.danger_color(0, 60, 100, c)
        out = statusline.build(payload(), NOW, c, cols=0)
        self.assertIn(green + "5h 7% 3h30", out)
        self.assertIn(green + "7d 10% 2d2h", out)

    def test_cache_countdown_on_gradient(self):
        c = statusline.Palette(True, truecolor=True)
        green = statusline.danger_color(0, 0, 1, c)
        red = statusline.danger_color(1, 0, 1, c)
        cache = lambda left: statusline.cache_segment(
            payload(prompt_cache__expires_at=NOW + left), NOW, c)
        self.assertTrue(cache(3000).startswith(green + "warm 50m"))
        self.assertTrue(cache(120).startswith(red + "warm 2m00s"))
        mid = statusline.danger_color(900, 1800, 300, c)
        self.assertTrue(cache(900).startswith(mid + "warm 15m"))
        self.assertNotIn(mid, (green, red))

    def test_limit_without_future_reset_shows_percentage_only(self):
        out = render(payload(rate_limits__five_hour__resets_at=NOW - 5,
                             rate_limits__seven_day__resets_at=None))
        self.assertTrue(out.endswith("$1.50 · 5h 7% · 7d 10%"))

    def test_context_color_uses_compact_relative_percentage(self):
        c = statusline.Palette(True, truecolor=True)
        # 26% of the auto-compact window (not 10% of the full one).
        self.assertIn(statusline.danger_color(26, 0, 70, c) + "[",
                      statusline.build(payload(), NOW, c))
        hot = payload(context_window__total_input_tokens=300000,
                      context_window__used_percentage=75)
        self.assertIn(statusline.danger_color(1, 0, 1, c) + "[",
                      statusline.build(hot, NOW, c))

    def test_gradient_is_smooth_clamped_and_reversible(self):
        rgb = statusline.gradient_rgb
        stops = statusline.GRADIENT_STOPS
        self.assertEqual(rgb(0, 0, 70), stops[0][1])
        self.assertEqual(rgb(70, 0, 70), stops[-1][1])
        self.assertEqual(rgb(150, 0, 70), stops[-1][1])
        self.assertEqual(rgb(-5, 0, 70), stops[0][1])
        # danger below safe (countdowns): 30 min green, 5 min red.
        self.assertEqual(rgb(3600, 1800, 300), stops[0][1])
        self.assertEqual(rgb(60, 1800, 300), stops[-1][1])
        # Adjacent steps differ by a few RGB units, never a jump.
        for pct in range(0, 70):
            step = max(abs(a - b) for a, b in zip(rgb(pct, 0, 70), rgb(pct + 1, 0, 70)))
            self.assertLessEqual(step, 12, pct)

    def test_256_colour_fallback(self):
        c = statusline.Palette(True, truecolor=False)
        self.assertEqual(c.rgb(255, 0, 0), "\033[38;5;196m")

    def test_no_color(self):
        out = statusline.build(payload(), NOW, statusline.Palette(False))
        self.assertNotIn("\033", out)


class MainTests(unittest.TestCase):
    def run_main(self, stdin_text):
        old_in, old_out = sys.stdin, sys.stdout
        sys.stdin, sys.stdout = io.StringIO(stdin_text), io.StringIO()
        try:
            code = statusline.main()
            return code, sys.stdout.getvalue()
        finally:
            sys.stdin, sys.stdout = old_in, old_out

    def test_garbage_input_degrades_and_exits_zero(self):
        self.assertEqual(self.run_main("not json"), (0, "Claude"))

    def test_exception_after_model_read_prints_real_model_name(self):
        original = statusline.build
        statusline.build = lambda raw, now: 1 / 0
        try:
            self.assertEqual(self.run_main(json.dumps(payload())), (0, "Opus 5.5"))
        finally:
            statusline.build = original

    def test_malformed_fields_degrade_to_model_name(self):
        raw = payload(context_window="oops", prompt_cache=["x"], rate_limits=5)
        code, out = self.run_main(json.dumps(raw))
        self.assertEqual(code, 0)
        self.assertEqual(strip_ansi(out), "Opus 5.5")


if __name__ == "__main__":
    unittest.main()
