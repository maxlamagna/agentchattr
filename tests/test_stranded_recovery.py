"""ad-ruq reopened (Max #11070): a wake pasted without its Enter is submitted by one Enter, only when that is safe.

No live server or pane. The screens are real captures: claude-stranded-* are Claude Code 2.1.339 in a 200x50 pane,
a flattened wake pasted 0.5 s into a working turn and left without Enter (M1, ai-dotfiles
docs/superpowers/plans/2026-12-07-ad-ruq-stranded-recovery/m1/). tmux is a recording stand-in, so "no Enter" and
"no paste" are asserted on the argv it received.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import wake_gate
import wrapper
import wrapper_unix
from agents import AgentTrigger
from test_wake_gate import (CODEX_PLACEHOLDER, WAKE, FakeClock, FakeTmux, StopWatcher, claude_prompt, codex_prompt,
                            screen)

DURING = "claude-stranded-during"    # 1 s after the paste, mid-turn: hold/working
AFTER = "claude-stranded-after"      # the turn over, the paste still in the box: hold/typed (the stranded state)
ROWS = ("❯\xa0[Pasted text #1]",)


def typed_after(extra):
    """The stranded screen with `extra` typed after the placeholder."""
    return screen(AFTER).replace("[Pasted text #1]", "[Pasted text #1]" + extra, 1)


def renumbered(n):
    return screen(AFTER).replace("[Pasted text #1]", f"[Pasted text #{n}]", 1)


def moved_above(n):
    """The stranded screen with one transcript line above the composer changed: same box, a screen that moved."""
    return screen(AFTER).replace("The Keeper's Last Light", f"The Keeper's Last Light {n}", 1)


class StrandedPasteGateTests(unittest.TestCase):
    """wake_gate.stranded_paste: pure, on real screens."""

    def test_the_measured_stranded_screens_are_pending_with_their_rows(self):
        self.assertEqual(wake_gate.stranded_paste("claude", screen(AFTER), WAKE), ("pending", "", ROWS))
        self.assertEqual(wake_gate.stranded_paste("claude", screen("claude-stranded-after-2"), WAKE),
                         ("pending", "", ("❯\xa0[Pasted text #2]",)))

    def test_mid_turn_it_waits_and_the_rows_are_the_same_as_after_the_turn(self):
        """M1: the composer rows are byte-identical across the working-to-idle transition."""
        self.assertEqual(wake_gate.stranded_paste("claude", screen(DURING), WAKE), ("wait", "working", ROWS))

    def test_a_dialog_an_empty_box_and_someone_elses_text_drop(self):
        for name, reason in (("claude-dialog", "dialog"), ("claude-trust", "dialog"),
                             ("claude-idle-start", "cleared"), ("claude-idle-after-turn", "cleared"),
                             ("claude-working", "cleared"), ("claude-working-paste-hint", "cleared"),
                             ("claude-typed", "not-the-paste")):
            with self.subTest(name=name):
                self.assertEqual(wake_gate.stranded_paste("claude", screen(name), WAKE), ("drop", reason, None))

    def test_only_a_provider_with_measured_stranded_screens_qualifies(self):
        """Codex and Antigravity have no measured stranded capture: never recovered, whatever the screen shows."""
        for provider, text in (("codex", codex_prompt(WAKE)), ("codex", codex_prompt("[Pasted Content 1604 chars]")),
                               ("codex", screen("codex-draft-pasted")), ("agy", screen("agy-working")),
                               ("agy", screen("agy-typed"))):
            with self.subTest(provider=provider, text=text[-30:]):
                self.assertEqual(wake_gate.stranded_paste(provider, text, WAKE), ("drop", "unqualified-provider", None))

    def test_anything_beside_the_paste_is_not_the_paste(self):
        """Exactly one placeholder or exactly the text: a person's words around it, or a second paste, are not ours."""
        for markup in ("hello [Pasted text #1]", "[Pasted text #1][Pasted text #2]", "[Pasted text #1] go",
                       WAKE + " and also delete prod", "use mcp to read #x please", WAKE[:30]):
            with self.subTest(markup=markup):
                self.assertEqual(wake_gate.stranded_paste("claude", claude_prompt(markup), WAKE),
                                 ("drop", "not-the-paste", None))

    def test_dialog_words_below_a_box_that_holds_the_paste_drop(self):
        """A dialog drawn under the input box (as enter_hold_reason's "Press enter to confirm" check assumes)."""
        for words in ("Press enter to confirm", "Do you want to proceed?", "Esc to cancel"):
            with self.subTest(words=words):
                self.assertEqual(wake_gate.stranded_paste("claude", screen(AFTER) + words + "\n", WAKE),
                                 ("drop", "dialog", None))

    def test_a_placeholder_ghost_is_an_empty_box(self):
        self.assertEqual(wake_gate.stranded_paste("claude", claude_prompt("\x1b[2mghost text\x1b[22m"), WAKE),
                         ("drop", "cleared", None))

    def test_unreadable_no_prompt_and_unknown_provider(self):
        self.assertEqual(wake_gate.stranded_paste("claude", "", WAKE), ("wait", "unreadable", None))
        self.assertEqual(wake_gate.stranded_paste("claude", None, WAKE), ("wait", "unreadable", None))
        self.assertEqual(wake_gate.stranded_paste("claude", "just some output\n", WAKE), ("wait", "no-prompt", None))
        self.assertEqual(wake_gate.stranded_paste("gemini", screen(AFTER), WAKE), ("drop", "unknown-provider", None))

    def test_the_whole_text_or_one_placeholder_counts_as_the_paste(self):
        self.assertEqual(wake_gate.stranded_paste("claude", claude_prompt(WAKE), WAKE)[0], "pending")
        self.assertEqual(wake_gate.stranded_paste("claude", claude_prompt("[Pasted text #3 +12 lines]"), WAKE)[0],
                         "pending")

    def test_one_extra_character_or_another_placeholder_number_changes_the_rows(self):
        self.assertEqual(wake_gate.stranded_paste("claude", typed_after("x"), WAKE), ("drop", "not-the-paste", None))
        self.assertNotEqual(wake_gate.stranded_paste("claude", renumbered(2), WAKE)[2], ROWS)


class RecoveryTests(unittest.TestCase):
    """wrapper_unix.StrandedRecovery: one Enter, only on the recorded rows, idle, no dialog, after the quiet period."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fake = FakeTmux(tmp.name)
        self.fake.set_screens(screen(AFTER))
        self.clock = FakeClock()
        self.looks = []
        for patcher in (mock.patch.object(wrapper_unix, "time", self.clock),
                        mock.patch.object(wrapper_unix, "_capture_styled", side_effect=self._look),
                        mock.patch.dict(os.environ, self.fake.env()), mock.patch("sys.stdout")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.recovery = wrapper_unix.StrandedRecovery("s", "claude")

    def _look(self, target):
        """Serve the next queued screen; the last one repeats. A look after the Enter is served from self.after."""
        if "send-keys" in self.fake.verbs() and self.after is not None:
            return self.after
        if len(self.looks) > 1:
            return self.looks.pop(0)
        return self.looks[0] if self.looks else None

    after = screen("claude-idle-after-turn")

    def strand(self, post_paste=DURING, reason="working-or-dialog"):
        result = wrapper_unix._uncertain(reason, None if post_paste is None else screen(post_paste))
        self.assertIs(self.recovery.after_inject(WAKE, result), result, "the injector's result passes through")

    def polls(self, screens, n):
        """n watcher polls, one second apart, over `screens` (the last repeats). The outcomes, in order."""
        self.looks = list(screens)
        outcomes = []
        for _ in range(n):
            outcomes.append(self.recovery.step())
            self.clock.now += 1.0
        return outcomes

    def enters(self):
        return self.fake.verbs().count("send-keys")

    def assert_no_paste(self):
        self.assertNotIn("paste-buffer", self.fake.verbs())
        self.assertNotIn("load-buffer", self.fake.verbs())

    def test_the_measured_strand_is_recovered_with_one_enter_after_the_quiet_period(self):
        self.strand()
        outcomes = self.polls([screen(AFTER)], 20)
        self.assertEqual([o for o in outcomes if o], ["recovered"])
        self.assertGreaterEqual(outcomes.index("recovered"), 10, "never before the quiet period")
        self.assertEqual(self.enters(), 1)
        self.assert_no_paste()
        self.assertFalse(self.recovery.pending())

    def test_it_waits_while_the_turn_runs_then_recovers(self):
        self.strand()
        self.assertEqual(self.polls([screen(DURING)], 30), [None] * 30)
        self.assertEqual(self.enters(), 0)
        self.assertTrue(self.recovery.pending())
        self.assertEqual([o for o in self.polls([screen(AFTER)], 20) if o], ["recovered"])
        self.assertEqual(self.enters(), 1)

    def test_a_dialog_drops_the_record_without_input(self):
        self.strand()
        outcomes = self.polls([screen(AFTER), screen(AFTER), screen("claude-dialog")], 15)
        self.assertEqual([o for o in outcomes if o], ["recovery-dropped:dialog"])
        self.assertEqual(self.enters(), 0)
        self.assertFalse(self.recovery.pending())

    def test_one_typed_character_drops_the_record(self):
        self.strand()
        self.assertEqual([o for o in self.polls([screen(AFTER), typed_after("x")], 20) if o],
                         ["recovery-dropped:not-the-paste"])
        self.assertEqual(self.enters(), 0)

    def test_a_different_placeholder_number_drops_the_record(self):
        """The box now holds another paste (a person's, or one this wrapper does not know)."""
        self.strand()
        self.assertEqual([o for o in self.polls([renumbered(2)], 20) if o], ["recovery-dropped:changed"])
        self.assertEqual(self.enters(), 0)

    def test_an_emptied_box_drops_the_record(self):
        self.strand()
        self.assertEqual([o for o in self.polls([screen("claude-idle-after-turn")], 5) if o],
                         ["recovery-dropped:cleared"])
        self.assertEqual(self.enters(), 0)

    def test_an_unreadable_screen_decides_nothing(self):
        self.strand()
        self.looks = []
        self.assertEqual([self.recovery.step() for _ in range(30)], [None] * 30)
        self.assertEqual(self.enters(), 0)
        self.assertTrue(self.recovery.pending())

    def test_a_screen_that_keeps_moving_never_gets_the_enter(self):
        """Same box, but the screen changes every poll: never quiet, so never an Enter."""
        self.strand()
        self.assertEqual(self.polls([moved_above(n) for n in range(40)], 40), [None] * 40)
        self.assertEqual(self.enters(), 0)

    def test_the_two_settle_captures_must_agree(self):
        self.strand()
        self.polls([screen(AFTER)], 10)                 # quiet period reached, no Enter yet
        self.assertEqual(self.enters(), 0)
        self.looks = [screen(AFTER), moved_above(1)]    # the settle capture differs from the first
        self.assertIsNone(self.recovery.step())
        self.assertEqual(self.enters(), 0)
        self.assertTrue(self.recovery.pending(), "not settled: the record stays and the quiet period restarts")

    def test_at_most_one_enter_even_when_the_box_does_not_clear(self):
        self.strand()
        self.after = screen(AFTER)                      # the Enter did not visibly submit it
        outcomes = self.polls([screen(AFTER)], 40)
        self.assertEqual([o for o in outcomes if o], ["recovery-unconfirmed"])
        self.assertEqual(self.enters(), 1)
        self.assertFalse(self.recovery.pending())

    def test_a_late_draw_leaves_no_record_so_a_placeholder_seen_later_is_never_taken(self):
        """Max #11086: the post-paste look showed the empty prompt, so a placeholder that appears afterwards could be a
        person's own paste. Excluded: no record, no Enter, even when the later box shows exactly the wake's paste."""
        self.strand(post_paste="claude-idle-after-turn", reason="paste-not-in-prompt")
        self.assertFalse(self.recovery.pending())
        for later in (screen(AFTER), claude_prompt("[Pasted text #1]"), claude_prompt("hello [Pasted text #1]")):
            with self.subTest(later=later[-60:]):
                self.assertEqual(self.polls([later], 20), [None] * 20)
        self.assertEqual(self.enters(), 0)
        self.assert_no_paste()

    def test_an_unreadable_or_promptless_post_paste_look_leaves_no_record(self):
        """Max #11086: only a post-paste look that positively shows this paste in the box starts a recovery."""
        for post in ("", "just some output\n"):
            with self.subTest(post=post):
                result = wrapper_unix._uncertain("paste-not-in-prompt", post)
                self.assertIs(self.recovery.after_inject(WAKE, result), result)
                self.assertFalse(self.recovery.pending())
                self.assertEqual(self.polls([screen(AFTER)], 20), [None] * 20)
        self.assertEqual(self.enters(), 0)

    def test_a_working_screen_that_shows_the_paste_is_positive_identification(self):
        """The measured mid-turn strand: the box shows the paste while the turn runs. That is ours, and it is kept."""
        self.strand(post_paste=DURING)
        self.assertTrue(self.recovery.pending())

    def test_without_a_post_paste_screen_there_is_no_record_so_a_later_paste_is_never_taken(self):
        """Review M1/P1: the paste command failed, then a person pastes. Nothing here may submit their paste."""
        for reason in ("paste-command-failed", "tmux-mode", "exception:TimeoutExpired"):
            with self.subTest(reason=reason):
                self.strand(post_paste=None, reason=reason)
                self.assertFalse(self.recovery.pending())
                self.assertEqual(self.polls([claude_prompt("[Pasted text #7]")], 20), [None] * 20)
                self.assertEqual(self.enters(), 0)

    def test_a_pane_in_copy_mode_gets_no_enter(self):
        """Review m5: a person scrolling the pane is at the pane. Recovery never takes it out of that mode."""
        self.strand()
        with mock.patch.object(wrapper_unix, "_pane_mode_count", return_value=1):
            self.assertEqual(self.polls([screen(AFTER)], 30), [None] * 30)
        self.assertEqual(self.enters(), 0)
        self.assertNotIn("copy-mode", self.fake.verbs())
        self.assertTrue(self.recovery.pending())
        self.assertEqual([o for o in self.polls([screen(AFTER)], 20) if o], ["recovered"])

    def test_a_tmux_timeout_before_the_enter_decides_nothing(self):
        self.strand()
        with mock.patch.object(wrapper_unix, "_capture_styled",
                               side_effect=wrapper_unix.subprocess.TimeoutExpired("tmux", 5)):
            self.assertEqual([self.recovery.step() for _ in range(5)], [None] * 5)
        self.assertTrue(self.recovery.pending())
        self.assertEqual(self.enters(), 0)

    def test_a_tmux_timeout_on_the_enter_is_unconfirmed_and_never_repeated(self):
        self.strand()
        real_run = wrapper_unix.subprocess.run

        def run(argv, **kwargs):
            if argv[:2] == ["tmux", "send-keys"]:
                raise wrapper_unix.subprocess.TimeoutExpired("tmux", 5)
            return real_run(argv, **kwargs)
        with mock.patch.object(wrapper_unix.subprocess, "run", side_effect=run):
            outcomes = self.polls([screen(AFTER)], 40)
        self.assertEqual([o for o in outcomes if o], ["recovery-unconfirmed"])
        self.assertFalse(self.recovery.pending())

    def test_a_dialog_or_foreign_text_after_the_paste_leaves_no_record(self):
        for name in ("claude-dialog", "claude-typed"):
            with self.subTest(name=name):
                self.strand(post_paste=name)
                self.assertFalse(self.recovery.pending())

    def test_a_new_delivery_replaces_the_record_and_a_held_one_keeps_it(self):
        self.strand()
        self.recovery.after_inject(WAKE, wake_gate.HELD)
        self.assertTrue(self.recovery.pending(), "nothing was typed: the record stands")
        for result in (True, False):
            self.strand()
            self.recovery.after_inject(WAKE, result)
            self.assertFalse(self.recovery.pending())

class WatcherIntegrationTests(unittest.TestCase):
    """Review m8: the real watcher, the real StrandedRecovery and the real settled hold check, on real screens."""

    def test_a_later_wake_waits_for_the_recovery_and_the_stranded_one_is_never_pasted_again(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        fake = FakeTmux(tmp.name)
        fake.set_screens(screen("claude-idle-after-turn"))
        queue = root / "tester_queue.jsonl"
        trigger = AgentTrigger(SimpleNamespace(get_state=lambda name: "ready"), str(root))
        trigger.trigger_sync("tester", "test: wake", "general", None, prompt="FIRST-WAKE")
        clock = FakeClock()
        box = {"screen": screen("claude-idle-after-turn")}
        injected = []
        recovery = wrapper_unix.StrandedRecovery("s", "claude")

        def raw_inject(prompt):
            injected.append(prompt)
            if len(injected) == 1:  # the turn started under the paste: no Enter, the text stays in the box
                box["screen"] = screen(AFTER)
                trigger.trigger_sync("tester", "test: wake", "general", None, prompt="SECOND-WAKE")
                return wrapper_unix._uncertain("working-or-dialog", screen(DURING))
            return True

        def look(target):
            return screen("claude-idle-after-turn") if "send-keys" in fake.verbs() else box["screen"]
        inject_fn = lambda prompt: recovery.after_inject(prompt, raw_inject(prompt))
        inject_fn.hold_check = wrapper_unix.settled_hold_check("s", "claude")
        inject_fn.recovery = recovery
        ticks = [0]

        def sleep(seconds):
            clock.now += seconds
            if seconds == 1:
                ticks[0] += 1
                if ticks[0] >= 40:
                    raise StopWatcher()
        with mock.patch.object(wrapper_unix, "time", clock), \
             mock.patch.object(wrapper_unix, "_capture_styled", side_effect=look), \
             mock.patch.dict(os.environ, fake.env()), mock.patch("sys.stdout"), \
             mock.patch.object(wrapper.time, "sleep", sleep), mock.patch.object(wrapper, "_fetch_role", return_value=""), \
             mock.patch.object(wrapper, "_fetch_active_rules", return_value=None), \
             mock.patch.object(wrapper, "_post_hold_notice"):
            with self.assertRaises(StopWatcher):
                wrapper._queue_watcher(lambda: ("tester", queue), inject_fn)
        self.assertEqual(len(injected), 2, "the stranded wake once, then the later one once")
        self.assertIn("FIRST-WAKE", injected[0])
        self.assertIn("SECOND-WAKE", injected[1])
        self.assertNotIn("FIRST-WAKE", injected[1], "the stranded wake is never pasted again")
        self.assertEqual(fake.verbs().count("send-keys"), 1, "one recovery Enter")
        outcomes = [json.loads(line)["outcome"] for line in queue.with_suffix(".delivery.jsonl").read_text().splitlines()]
        self.assertEqual(outcomes, ["uncertain", "recovered", "transport-accepted"])
        self.assertEqual(queue.read_text(), "")


class WatcherRecoveryTests(unittest.TestCase):
    """The real _queue_watcher: the uncertain batch is never pasted again, and each attempt is one journal row."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.queue = self.root / "tester_queue.jsonl"
        AgentTrigger(SimpleNamespace(get_state=lambda name: "ready"), str(self.root)).trigger_sync(
            "tester", "test: wake", "general", None, prompt="COMPLETION-SECRET-TEXT")

    def watch(self, steps, polls=8):
        calls = []
        recovery = SimpleNamespace(record=None, steps=list(steps), stepped=0)
        recovery.pending = lambda: recovery.record is not None

        def step():
            recovery.stepped += 1
            outcome = recovery.steps.pop(0) if recovery.steps else None
            if outcome:
                recovery.record = None
            return outcome
        recovery.step = step

        def inject(prompt):
            calls.append(prompt)
            recovery.record = "stranded"
            return wrapper_unix._uncertain("working-or-dialog")
        inject.hold_check = lambda: ""
        inject.recovery = recovery
        ticks = [0]

        def sleep(seconds):
            if seconds == 1:
                ticks[0] += 1
                if ticks[0] >= polls:
                    raise StopWatcher()
        with mock.patch.object(wrapper.time, "sleep", sleep), mock.patch.object(wrapper, "_fetch_role", return_value=""), \
             mock.patch.object(wrapper, "_fetch_active_rules", return_value=None):
            with self.assertRaises(StopWatcher):
                wrapper._queue_watcher(lambda: ("tester", self.queue), inject)
        return calls, recovery

    def rows(self):
        return [json.loads(line) for line in self.queue.with_suffix(".delivery.jsonl").read_text().splitlines()]

    def test_a_recovery_is_one_journal_row_for_the_same_batch_and_nothing_is_pasted_again(self):
        calls, recovery = self.watch([None, None, "recovered"])
        self.assertEqual(len(calls), 1, "the stranded batch is never pasted again")
        rows = self.rows()
        self.assertEqual([r["outcome"] for r in rows], ["uncertain", "recovered"])
        self.assertEqual((rows[1]["sha256"], rows[1]["lines"]), (rows[0]["sha256"], rows[0]["lines"]))
        self.assertNotIn("COMPLETION-SECRET-TEXT", self.queue.with_suffix(".delivery.jsonl").read_text())
        self.assertEqual(self.queue.read_text(), "", "the batch was consumed once, as uncertain")
        self.assertEqual(recovery.stepped, 3, "looked at once per poll, and not after its outcome")

    def test_a_dropped_record_is_journalled_and_the_watcher_carries_on(self):
        calls, recovery = self.watch(["recovery-dropped:changed"])
        self.assertEqual([r["outcome"] for r in self.rows()], ["uncertain", "recovery-dropped:changed"])
        self.assertEqual(recovery.stepped, 1)
        self.assertEqual(len(calls), 1)

    def test_a_recovery_that_raises_never_stops_the_queue(self):
        """Review m4: the queue is still read and delivered while a recovery step fails."""
        calls = []

        def boom():
            raise RuntimeError("tmux gone")
        recovery = SimpleNamespace(pending=lambda: True, step=boom)

        def inject(prompt):
            calls.append(prompt)
            return True
        inject.hold_check = lambda: ""
        inject.recovery = recovery
        ticks = [0]

        def sleep(seconds):
            if seconds == 1:
                ticks[0] += 1
                if ticks[0] >= 4:
                    raise StopWatcher()
        with mock.patch.object(wrapper.time, "sleep", sleep), mock.patch.object(wrapper, "_fetch_role", return_value=""), \
             mock.patch.object(wrapper, "_fetch_active_rules", return_value=None):
            with self.assertRaises(StopWatcher):
                wrapper._queue_watcher(lambda: ("tester", self.queue), inject)
        self.assertEqual(len(calls), 1)
        self.assertEqual([r["outcome"] for r in self.rows()], ["transport-accepted"])

    def test_a_watcher_without_a_recovery_is_unchanged(self):
        """Windows and older injectors: no attribute, no rows beyond today's."""
        calls = []

        def inject(prompt):
            calls.append(prompt)
            return wrapper_unix._uncertain("working-or-dialog")
        inject.hold_check = lambda: ""
        ticks = [0]

        def sleep(seconds):
            if seconds == 1:
                ticks[0] += 1
                if ticks[0] >= 6:
                    raise StopWatcher()
        with mock.patch.object(wrapper.time, "sleep", sleep), mock.patch.object(wrapper, "_fetch_role", return_value=""), \
             mock.patch.object(wrapper, "_fetch_active_rules", return_value=None):
            with self.assertRaises(StopWatcher):
                wrapper._queue_watcher(lambda: ("tester", self.queue), inject)
        self.assertEqual([r["outcome"] for r in self.rows()], ["uncertain"])
        self.assertEqual(len(calls), 1)


class RecoveryWiringTests(unittest.TestCase):
    def test_run_agent_hands_out_an_injector_with_a_recovery_that_records_an_uncertain_paste(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeTmux(tmp)
            fake.set_screens(screen("claude-idle-start"), screen(DURING))   # pasted, then the turn runs
            captured = []
            with mock.patch.dict(os.environ, fake.env()), mock.patch("sys.stdout"), \
                 mock.patch.object(wrapper_unix, "_check_tmux"), \
                 mock.patch.object(wrapper_unix, "_session_exists", return_value=False):
                wrapper_unix.run_agent("claude", [], tmp, os.environ.copy(), None, "claude", True,
                                       captured.append, session_name="s", provider="claude", inject_delay=0)
                inject_fn = captured[0]
                self.assertIsInstance(inject_fn.recovery, wrapper_unix.StrandedRecovery)
                result = inject_fn(WAKE)
            self.assertIsInstance(result, wrapper_unix.Uncertain)
            self.assertTrue(inject_fn.recovery.pending())
            self.assertEqual(inject_fn.recovery.record["rows"], ROWS)
            self.assertNotIn("send-keys", fake.verbs())

    def test_the_watcher_reads_the_recovery_from_the_injector(self):
        source = Path(wrapper.__file__).read_text("utf-8")
        self.assertIn("getattr(inject_fn, 'recovery', None)", source)


if __name__ == "__main__":
    unittest.main()
