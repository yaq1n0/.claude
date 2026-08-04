#!/usr/bin/env python3
"""Tests for statusline.py.

Run with the interpreter the statusline actually uses:
    cd ~/.claude/statusline && /usr/bin/python3 -m unittest -v

Focus is the branches that are hard or slow to reach in a live session: the TTL
sniff tiers, cold-cache suppression, the multi-content-block dedupe, and the
reconcile lag case where `sub` legitimately exceeds `total`.
"""

import datetime
import json
import os
import re
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import statusline  # noqa: E402


def strip_ansi(text):
    return re.sub(r"\033\[[0-9;]*m", "", text)


def payload(**overrides):
    """A representative stdin payload; override any leaf via dotted kwargs."""
    base = {
        "model": {"display_name": "Opus"},
        "context_window": {
            "context_window_size": 200000,
            "used_percentage": 17,
            "current_usage": {
                "input_tokens": 1000,
                "cache_creation_input_tokens": 2000,
                "cache_read_input_tokens": 17000,
            },
        },
        "cost": {"total_cost_usd": 1.23},
        "transcript_path": "",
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


NOW = 1785000000  # fixed clock so countdowns are deterministic


def iso(epoch):
    moment = datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


class FormatterTests(unittest.TestCase):
    def test_fmt_tok_matches_awk_behaviour(self):
        self.assertEqual(statusline.fmt_tok(999), "999")
        self.assertEqual(statusline.fmt_tok(1000), "1K")
        self.assertEqual(statusline.fmt_tok(1500), "1.5K")
        self.assertEqual(statusline.fmt_tok(200000), "200K")
        self.assertEqual(statusline.fmt_tok(1000000), "1M")
        self.assertEqual(statusline.fmt_tok(1500000), "1.5M")

    def test_fmt_cost_threshold(self):
        self.assertEqual(statusline.fmt_cost(0.0), "<$0.01")
        self.assertEqual(statusline.fmt_cost(0.004), "<$0.01")
        self.assertEqual(statusline.fmt_cost(0.005), "$0.01")
        self.assertEqual(statusline.fmt_cost(1.239), "$1.24")

    def test_fmt_dur_pads_seconds(self):
        self.assertEqual(statusline.fmt_dur(0), "0s")
        self.assertEqual(statusline.fmt_dur(-5), "0s")
        self.assertEqual(statusline.fmt_dur(42), "42s")
        self.assertEqual(statusline.fmt_dur(60), "1m00s")
        self.assertEqual(statusline.fmt_dur(2823), "47m03s")

    def test_pct_of_ties_to_even_like_c_printf(self):
        # awk/C printf "%.0f" rounds half to even; Python's "%.0f" must agree.
        self.assertEqual(statusline.pct_of(165, 1000), 16)
        self.assertEqual(statusline.pct_of(175, 1000), 18)
        self.assertEqual(statusline.pct_of(1, 0), 0)


class RateTests(unittest.TestCase):
    def test_pricing_cache_wins(self):
        prices = {"some-model": {"in": 7.0, "cr": 0.7, "out": 35.0}}
        self.assertEqual(statusline.rates("some-model", prices),
                         {"in": 7.0, "cr": 0.7, "out": 35.0})

    def test_missing_out_rate_defaults_to_five_times_input(self):
        prices = {"some-model": {"in": 4.0, "cr": 0.4}}
        self.assertEqual(statusline.rates("some-model", prices)["out"], 20.0)

    def test_family_fallbacks(self):
        self.assertEqual(statusline.rates("claude-haiku-4-5", {})["in"], 1.0)
        self.assertEqual(statusline.rates("claude-sonnet-5", {})["in"], 3.0)
        self.assertEqual(statusline.rates("claude-fable-5", {})["in"], 10.0)
        self.assertEqual(statusline.rates("claude-opus-5", {})["in"], 5.0)  # default


class EarlyExitTests(unittest.TestCase):
    def test_no_usage_yet_prints_bare_model(self):
        raw = payload(context_window__current_usage__input_tokens=None)
        self.assertEqual(statusline.build(raw, NOW), "Opus")

    def test_zero_input_tokens_is_not_treated_as_absent(self):
        # jq's `//` keeps a genuine 0; a truthiness test here would wrongly exit.
        raw = payload(context_window__current_usage__input_tokens=0)
        self.assertNotEqual(statusline.build(raw, NOW), "Opus")


class BarTests(unittest.TestCase):
    def test_uses_first_party_used_percentage(self):
        out = strip_ansi(statusline.build(payload(), NOW))
        # 17% -> one filled block: the bar truncates (pct/10), it does not round.
        self.assertIn("[█░░░░░░░░░] 17% of 200K", out)

    def test_falls_back_to_current_usage_when_percentage_absent(self):
        raw = payload(context_window__used_percentage=None)
        # (1000 + 2000 + 17000) / 200000 = 10%
        self.assertIn("[█░░░░░░░░░] 10% of 200K", strip_ansi(statusline.build(raw, NOW)))

    def test_context_window_size_comes_from_payload(self):
        raw = payload(context_window__context_window_size=1000000)
        self.assertIn("of 1M", strip_ansi(statusline.build(raw, NOW)))

    def test_bar_clamps_above_one_hundred_percent(self):
        raw = payload(context_window__used_percentage=140)
        self.assertIn("[██████████] 140%", strip_ansi(statusline.build(raw, NOW)))

    def test_cache_hit_rate_excludes_cache_creation(self):
        # cr=17000 of (1000+2000+17000)=20000 -> 85%, NOT (2000+17000)/20000=95%
        self.assertIn("85% cached", strip_ansi(statusline.build(payload(), NOW)))


class ColorTests(unittest.TestCase):
    def setUp(self):
        self._saved = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved)

    def test_no_color_suppresses_all_escapes(self):
        os.environ["NO_COLOR"] = "1"
        out = statusline.build(payload(), NOW)
        self.assertEqual(out, strip_ansi(out))

    def test_context_color_thresholds(self):
        cases = [(10, "\033[32m"), (30, "\033[33m"), (50, "\033[38;5;214m"), (90, "\033[31m")]
        for pct, expected in cases:
            out = statusline.build(payload(context_window__used_percentage=pct), NOW)
            self.assertIn(expected + "[", out, "pct=%d" % pct)

    def test_context_thresholds_are_env_tunable(self):
        os.environ["CTX_GREEN_MAX"] = "50"
        out = statusline.build(payload(context_window__used_percentage=45), NOW)
        self.assertIn("\033[32m[", out)


class WarmthTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.transcript = os.path.join(self.dir, "session.jsonl")
        self._saved = dict(os.environ)
        os.environ.pop("CLAUDE_STATUSLINE_CACHE_TTL", None)
        # Keep the cost tally out of the warmth assertions.
        os.environ["CLAUDE_STATUSLINE_PRICING"] = os.path.join(self.dir, "no-such-file")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)
        os.environ.clear()
        os.environ.update(self._saved)

    def write(self, entries):
        with open(self.transcript, "w") as handle:
            for entry in entries:
                handle.write(json.dumps(entry) + "\n")

    def usage_line(self, epoch, bucket=None, tokens=0):
        usage = {"input_tokens": 10, "output_tokens": 5}
        if bucket:
            usage["cache_creation"] = {bucket: tokens}
        return {"type": "assistant", "timestamp": iso(epoch),
                "message": {"id": "m1", "model": "claude-opus-5", "usage": usage}}

    def bookkeeping_line(self, epoch):
        return {"type": "system", "timestamp": iso(epoch), "subtype": "mode"}


class WarmthTests(WarmthTestCase):
    def test_one_hour_tier_detected(self):
        self.write([self.usage_line(NOW - 600, "ephemeral_1h_input_tokens", 5000)])
        result = statusline.measure_warmth(self.transcript, NOW)
        self.assertTrue(result.ttl_known)
        self.assertTrue(result.warm)
        self.assertEqual(result.remaining, 3600 - 600)

    def test_five_minute_tier_detected(self):
        self.write([self.usage_line(NOW - 60, "ephemeral_5m_input_tokens", 5000)])
        result = statusline.measure_warmth(self.transcript, NOW)
        self.assertEqual(result.remaining, 300 - 60)

    def test_unknown_tier_is_never_guessed(self):
        # No ephemeral bucket in range -> report elapsed idle, do NOT assume 1h.
        self.write([self.usage_line(NOW - 900)])
        result = statusline.measure_warmth(self.transcript, NOW)
        self.assertFalse(result.ttl_known)
        self.assertTrue(result.known)
        self.assertEqual(result.idle, 900)
        self.assertIn("15m00s idle", strip_ansi(self.render()))

    def test_expired_ttl_reads_cold(self):
        self.write([self.usage_line(NOW - 4000, "ephemeral_1h_input_tokens", 5000)])
        result = statusline.measure_warmth(self.transcript, NOW)
        self.assertTrue(result.ttl_known)
        self.assertFalse(result.warm)

    def test_cold_cache_suppresses_stale_hit_rate(self):
        # The last call's hit ratio stops being true once the cache is known dead.
        self.write([self.usage_line(NOW - 4000, "ephemeral_1h_input_tokens", 5000)])
        out = strip_ansi(self.render())
        self.assertIn("COLD", out)
        self.assertNotIn("cached", out)

    def test_warm_cache_shows_hit_rate(self):
        self.write([self.usage_line(NOW - 60, "ephemeral_1h_input_tokens", 5000)])
        out = strip_ansi(self.render())
        self.assertIn("85% cached", out)
        self.assertIn("warm 59m00s", out)

    def test_bookkeeping_lines_do_not_rewarm(self):
        # The whole point of anchoring to the last usage-bearing line: a usage-less
        # bookkeeping append must not look like a cache rewarm.
        self.write([
            self.usage_line(NOW - 4000, "ephemeral_1h_input_tokens", 5000),
            self.bookkeeping_line(NOW - 1),
        ])
        result = statusline.measure_warmth(self.transcript, NOW)
        self.assertEqual(result.idle, 4000)
        self.assertFalse(result.warm)

    def test_env_override_wins_over_sniffed_tier(self):
        os.environ["CLAUDE_STATUSLINE_CACHE_TTL"] = "120"
        self.write([self.usage_line(NOW - 60, "ephemeral_1h_input_tokens", 5000)])
        result = statusline.measure_warmth(self.transcript, NOW)
        self.assertEqual(result.remaining, 60)

    def test_missing_transcript_omits_the_segment(self):
        result = statusline.measure_warmth(os.path.join(self.dir, "nope.jsonl"), NOW)
        self.assertFalse(result.known)
        self.assertFalse(result.ttl_known)

    def test_truncated_final_line_does_not_kill_the_segment(self):
        # jq --slurp aborted the whole stream here; we skip just the bad line.
        with open(self.transcript, "w") as handle:
            handle.write(json.dumps(self.usage_line(NOW - 600, "ephemeral_1h_input_tokens", 5000)) + "\n")
            handle.write('{"type":"assistant","mess')
        result = statusline.measure_warmth(self.transcript, NOW)
        self.assertTrue(result.warm)

    def test_warm_colour_grades_toward_expiry(self):
        for idle, expected in [(3500, "\033[31m"), (2900, "\033[38;5;214m"),
                               (2000, "\033[33m"), (60, "\033[32m")]:
            self.write([self.usage_line(NOW - idle, "ephemeral_1h_input_tokens", 5000)])
            self.assertIn(expected + "warm", self.render(), "idle=%d" % idle)

    def render(self):
        return statusline.build(payload(transcript_path=self.transcript), NOW)


class TailTests(WarmthTestCase):
    def test_reads_only_the_tail_window(self):
        entries = [self.bookkeeping_line(NOW - 5000) for _ in range(500)]
        entries.append(self.usage_line(NOW - 100, "ephemeral_1h_input_tokens", 1))
        self.write(entries)
        lines = statusline.tail_lines(self.transcript, statusline.TAIL_LINES)
        self.assertEqual(len(lines), statusline.TAIL_LINES)

    def test_usage_line_beyond_the_window_is_invisible(self):
        entries = [self.usage_line(NOW - 5000, "ephemeral_1h_input_tokens", 1)]
        entries += [self.bookkeeping_line(NOW - 10) for _ in range(300)]
        self.write(entries)
        self.assertFalse(statusline.measure_warmth(self.transcript, NOW).known)

    def test_tail_handles_file_shorter_than_window(self):
        self.write([self.usage_line(NOW - 10)])
        self.assertEqual(len(statusline.tail_lines(self.transcript, 200)), 1)


class CostTallyTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, name, entries):
        path = os.path.join(self.dir, name)
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent)
        with open(path, "w") as handle:
            for entry in entries:
                handle.write(json.dumps(entry) + "\n")
        return path

    def entry(self, message_id, tokens_in=1000000, model="claude-opus-5", **usage):
        base = dict(usage)
        base["input_tokens"] = tokens_in
        return {"type": "assistant", "uuid": "u-" + message_id,
                "message": {"id": message_id, "model": model, "usage": base}}

    def test_multiple_content_blocks_share_one_message_id(self):
        # 3 lines, one message: must be counted once, not three times.
        path = self.write("a.jsonl", [self.entry("m1")] * 3)
        self.assertAlmostEqual(statusline.tally_cost([path], {}), 5.0)

    def test_dedupe_falls_back_to_uuid_when_id_absent(self):
        one = self.entry("m1")
        del one["message"]["id"]
        two = self.entry("m2")
        del two["message"]["id"]
        path = self.write("a.jsonl", [one, two])
        self.assertAlmostEqual(statusline.tally_cost([path], {}), 10.0)

    def test_dedupe_is_shared_across_files(self):
        first = self.write("a.jsonl", [self.entry("m1")])
        second = self.write("b.jsonl", [self.entry("m1")])
        self.assertAlmostEqual(statusline.tally_cost([first, second], {}), 5.0)

    def test_non_assistant_and_usageless_lines_are_ignored(self):
        path = self.write("a.jsonl", [
            {"type": "user", "message": {"id": "x", "model": "claude-opus-5",
                                         "usage": {"input_tokens": 1000000}}},
            {"type": "assistant", "message": {"id": "y", "model": "claude-opus-5"}},
            {"type": "assistant", "message": {"id": "z", "usage": {"input_tokens": 1000000}}},
        ])
        self.assertAlmostEqual(statusline.tally_cost([path], {}), 0.0)

    def test_ephemeral_cache_writes_are_multiplied(self):
        path = self.write("a.jsonl", [self.entry(
            "m1", tokens_in=0,
            cache_creation={"ephemeral_1h_input_tokens": 1000000,
                            "ephemeral_5m_input_tokens": 1000000})])
        # opus default in=5 -> 1h at 2x (10) + 5m at 1.25x (6.25)
        self.assertAlmostEqual(statusline.tally_cost([path], {}), 16.25)

    def test_output_tokens_use_the_out_rate(self):
        path = self.write("a.jsonl", [self.entry("m1", tokens_in=0, output_tokens=1000000)])
        self.assertAlmostEqual(statusline.tally_cost([path], {}), 25.0)

    def test_nested_subagent_files_are_discovered(self):
        transcript = self.write("session.jsonl", [self.entry("main")])
        self.write("session/subagents/agent-1.jsonl", [self.entry("s1")])
        self.write("session/subagents/nested/agent-2.jsonl", [self.entry("s2")])
        found = statusline._subagent_files(transcript)
        self.assertEqual(len(found), 2)
        self.assertEqual(found, sorted(found))


class ReconcileTests(unittest.TestCase):
    def test_rescales_onto_the_authoritative_total(self):
        # reconstruction (1+1=2) <= total (10): sub scales to its share of 10.
        self.assertAlmostEqual(statusline.reconcile(1.0, 1.0, 10.0), 5.0)

    def test_lagging_ledger_is_not_rescaled(self):
        # Mid-flight fan-out: reconstruction (10) > total (1). Showing the raw
        # reconstruction is the intended signal; rescaling would clamp `sub` back
        # to the lump-at-completion behaviour this segment exists to avoid.
        self.assertAlmostEqual(statusline.reconcile(2.0, 8.0, 1.0), 8.0)

    def test_trivial_subagent_spend_is_omitted(self):
        self.assertIsNone(statusline.reconcile(10.0, 0.001, 10.0))

    def test_zero_reconstruction_is_omitted(self):
        self.assertIsNone(statusline.reconcile(0.0, 0.0, 0.0))

    def test_missing_inputs_omit_the_segment(self):
        self.assertIsNone(statusline.reconcile(None, None, 1.0))
        self.assertIsNone(statusline.reconcile(1.0, 1.0, None))


class CostSplitCacheTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.home = os.path.join(self.dir, "home")
        os.makedirs(os.path.join(self.home, ".claude"))
        self._saved = dict(os.environ)
        os.environ["HOME"] = self.home
        os.environ["CLAUDE_STATUSLINE_PRICING"] = os.path.join(self.dir, "none.json")
        self.transcript = os.path.join(self.dir, "session.jsonl")
        with open(self.transcript, "w") as handle:
            handle.write(json.dumps({
                "type": "assistant", "uuid": "u1",
                "message": {"id": "m1", "model": "claude-opus-5",
                            "usage": {"input_tokens": 1000000}}}) + "\n")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)
        os.environ.clear()
        os.environ.update(self._saved)

    def cache_path(self):
        return os.path.join(self.home, ".claude", "cache", "statusline",
                            "session.jsonl.cost")

    def test_writes_and_reuses_the_memo_cache(self):
        main, sub = statusline.cost_split(self.transcript)
        self.assertAlmostEqual(main, 5.0)
        self.assertEqual(sub, 0.0)
        self.assertTrue(os.path.isfile(self.cache_path()))
        # Cached line keeps the bash's `fingerprint\tmain\tsub` shape.
        with open(self.cache_path()) as handle:
            fields = handle.readline().rstrip("\n").split("\t")
        self.assertEqual(len(fields), 3)
        self.assertAlmostEqual(float(fields[1]), 5.0)

    def test_growth_invalidates_the_cache(self):
        statusline.cost_split(self.transcript)
        with open(self.transcript, "a") as handle:
            handle.write(json.dumps({
                "type": "assistant", "uuid": "u2",
                "message": {"id": "m2", "model": "claude-opus-5",
                            "usage": {"input_tokens": 1000000}}}) + "\n")
        main, _sub = statusline.cost_split(self.transcript)
        self.assertAlmostEqual(main, 10.0)

    def test_missing_transcript_returns_none(self):
        self.assertEqual(statusline.cost_split(os.path.join(self.dir, "nope.jsonl")),
                         (None, None))


class CostRenderTests(unittest.TestCase):
    def test_total_shown_without_split_when_no_subagents(self):
        out = strip_ansi(statusline.build(payload(), NOW))
        self.assertIn("cost $1.23", out)
        self.assertNotIn("|", out)

    def test_absent_cost_omits_the_segment(self):
        raw = payload(cost__total_cost_usd=None)
        self.assertNotIn("cost", strip_ansi(statusline.build(raw, NOW)))


class RobustnessTests(unittest.TestCase):
    def test_empty_payload_still_renders_something(self):
        self.assertEqual(statusline.build({}, NOW), "Claude")

    def test_garbage_field_types_do_not_crash(self):
        raw = payload(context_window__used_percentage="not-a-number")
        out = statusline.build(raw, NOW)
        self.assertIn("Opus", strip_ansi(out))


if __name__ == "__main__":
    unittest.main()
