"""ad-ruq reopened (Max #11070): a wake pasted without its Enter is submitted by one Enter, only when that is safe.

No live server or pane. The screens are real captures: claude-stranded-* are Claude Code 2.1.339 in a 200x50 pane,
a flattened wake pasted 0.5 s into a working turn and left without Enter (M1, ai-dotfiles
docs/superpowers/plans/2026-12-07-ad-ruq-stranded-recovery/m1/). tmux is a recording stand-in, so "no Enter" and
"no paste" are asserted on the argv it received.
"""
import json
import os
import re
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


# Claude Code 2.1.357, idle beside a running subagent, a paste left without its Enter; the same pane at 131, 38 and 40
# columns (Max #11632). One edit to the captures: the account name in a path.
WIDE, WIDE_LATER = "claude-stranded-subagent-131-a", "claude-stranded-subagent-131-b"    # the clock reads 22s, then 35s
PHONE = "claude-stranded-subagent-38"
WIDE_PASTE, PHONE_PASTE = "claude-stranded-subagent-paste-131", "claude-stranded-subagent-paste-40"
TWO_WAKES = ("use mcp to read #local-models - you're mentioned, take appropriate action and respond  A local-coder job ended: "
             "lnw-20261223T171100Z-10975176 rc=0. Read /Users/dev/.local/state/wake-jobs/lnw-20261223T171100Z-10975176/"
             "result.json and act on it.")
# The same Claude, its subagent now asking to run a command while the paste stands in the box: 131x40 and 38x27.
QUESTIONS = ("claude-stranded-question-131", "claude-stranded-question-38")
ONE_WAKE = "use mcp to read #local-models - you're mentioned, take appropriate action and respond"
# The same Claude, a person at its list of agents under the box: main selected there; then, with the keys back in the box,
# the subagent's own view open. The paste stands in the box in both. Each is given as the same screen without that.
PONG = ("Answer with one word only: PONG. The rest of this line is padding, so that the text needs more than one row in a phone's "
        "pane and wraps on other words; ignore it all.")
AGENT_LIST = (("claude-stranded-agent-list-131", "❯ \x1b[1m⏺ main", "  \x1b[1m⏺ main"),
              ("claude-stranded-agent-view-131", "  ◯ main", "  ⏺ main"))


def ticking(n):
    """WIDE as it looks when the subagent has run for n seconds: only its clock differs."""
    text, changed = re.subn(r"\d+s · ↓", f"{n}s · ↓", screen(WIDE))
    assert changed == 1
    return text


def three_subagents(n):
    """WIDE after n seconds with three subagents started 20 s apart. Claude Code keeps the counters' right edge in place
    (they end at column 129 at "4s", "9s" and "46s" alike), so the blanks before them give way as the clocks grow."""
    row = next(r for r in screen(WIDE).split("\n") if "general-purpose" in r)
    left, blanks, colour, right = re.fullmatch(r"(.*sleeper\x1b\[39m)( +)(\x1b\[[\d;]*m)22s( · ↓ .*)", row).groups()
    rows = []
    for age in (n + 45, n + 25, n + 5):
        clock = f"{age // 60}m {age % 60}s" if age >= 60 else f"{age}s"
        rows.append(left + " " * (len(blanks) + len("22s") - len(clock)) + colour + clock + right)
    return screen(WIDE).replace(row, "\n".join(rows), 1)


def low(text, rows):
    """The screen in a pane only `rows` rows high: Claude Code's output stands at the bottom, so the top is out of view."""
    return "\n".join(text.rstrip("\n").split("\n")[-rows:]) + "\n"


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

    def test_a_question_waiting_above_the_filled_box_drops(self):
        """Claude Code 2.1.357 keeps a box with unsent text and draws a subagent's permission question ABOVE it."""
        for name in QUESTIONS:
            with self.subTest(name=name):
                self.assertEqual(wake_gate.stranded_paste("claude", screen(name), ONE_WAKE), ("drop", "dialog", None))
                without = screen(name).replace("Send or clear your message to answer", "", 1)
                self.assertEqual(wake_gate.stranded_paste("claude", without, ONE_WAKE)[0], "pending", "the control: nothing else tells")
        narrower = screen(QUESTIONS[1]).replace("message to answer", "message to\n  answer", 1)
        self.assertEqual(wake_gate.stranded_paste("claude", narrower, ONE_WAKE), ("drop", "dialog", None))

    def test_a_pane_too_low_to_show_a_question_above_the_box_waits(self):
        """The box fits, but the rows where a question would say so are out of view, all or in part: nothing is decided."""
        question = screen(QUESTIONS[1])
        whole = wake_gate.stranded_paste("claude", question.replace("Send or clear your message to answer", "", 1), ONE_WAKE)
        self.assertEqual(whole[0], "pending", "the control: this box, with rows enough above it and no question")
        for rows in (10, 11, 12):       # the box's rule on top; a blank row above it; the last row of the question's hint
            with self.subTest(rows=rows):
                self.assertEqual(wake_gate.stranded_paste("claude", low(question, rows), ONE_WAKE), ("wait", "cut-off", whole[2]))
        for rows in (13, 14, 27):       # the hint is in view
            with self.subTest(rows=rows):
                self.assertEqual(wake_gate.stranded_paste("claude", low(question, rows), ONE_WAKE), ("drop", "dialog", None))
        narrower = question.replace("message to answer", "message to\n  answer", 1)     # the hint on three rows, two in view
        self.assertEqual(wake_gate.stranded_paste("claude", low(narrower, 13), ONE_WAKE), ("wait", "cut-off", whole[2]))
        self.assertEqual(wake_gate.stranded_paste("claude", low(narrower, 14), ONE_WAKE), ("drop", "dialog", None))

    def test_a_person_in_the_list_of_agents_or_in_a_subagents_view_waits(self):
        """An Enter would open the selected agent, or send the wake to the subagent: it is not the box's Enter."""
        for name, mark, without in AGENT_LIST:
            with self.subTest(name=name):
                self.assertEqual(screen(name).count(mark), 1)
                calm = wake_gate.stranded_paste("claude", screen(name).replace(mark, without), PONG)
                self.assertEqual(calm[0], "pending", "the control: nothing else tells")
                self.assertEqual(wake_gate.stranded_paste("claude", screen(name), PONG), ("wait", "agent-list", calm[2]))

    def test_the_questions_words_further_up_in_the_transcript_are_not_a_question(self):
        text = screen(WIDE).replace("Backgrounded agent", "Send or clear your message to answer", 1)
        self.assertNotEqual(text, screen(WIDE))
        self.assertEqual(wake_gate.stranded_paste("claude", text, TWO_WAKES)[0], "pending")

    def test_the_box_says_how_wide_the_pane_was(self):
        for name, width in ((WIDE, 131), (PHONE, 38), (PHONE_PASTE, 40), (AFTER, 200)):
            with self.subTest(name=name):
                self.assertEqual(wake_gate.box_width("claude", screen(name)), width)
        for provider, text in (("claude", ""), ("claude", "just some output\n"), ("codex", codex_prompt(WAKE)), ("gemini", screen(WIDE))):
            self.assertIsNone(wake_gate.box_width(provider, text))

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

    # Max #11632: a running subagent's clock, and a box re-wrapped by a change of the pane's width. Real screens.

    def strand_seen(self, name, text):
        """The post-paste look showed the paste but came after its time limit, as Urbly's did on 2026-12-23."""
        self.recovery.after_inject(text, wrapper_unix._uncertain("recheck-deadline", screen(name)))
        self.assertTrue(self.recovery.pending())

    def assert_recovered_once(self, outcomes, not_before):
        self.assertEqual([o for o in outcomes if o], ["recovered"])
        self.assertGreaterEqual(outcomes.index("recovered"), not_before, "never before a whole quiet period")
        self.assertEqual(self.enters(), 1)
        self.assert_no_paste()
        self.assertFalse(self.recovery.pending())

    def assert_dropped(self, outcomes, why):
        self.assertEqual([o for o in outcomes if o], [f"recovery-dropped:{why}"])
        self.assertEqual(self.enters(), 0)
        self.assertFalse(self.recovery.pending())

    def test_a_running_subagents_clock_does_not_delay_the_recovery(self):
        """Urbly, 2026-12-23: 43 min 32 s, because the clock under the box moved on every look."""
        self.strand_seen(WIDE, TWO_WAKES)
        self.assert_recovered_once(self.polls([screen(WIDE), screen(WIDE_LATER)] + [ticking(n) for n in range(36, 66)], 30), 10)

    def test_the_clocks_of_several_subagents_do_not_delay_the_recovery(self):
        """One of three clocks grows by a character every few seconds; with only the clock ignored this took 8 minutes."""
        self.strand_seen(WIDE, TWO_WAKES)
        self.assert_recovered_once(self.polls([three_subagents(n) for n in range(60)], 15), 10)

    def test_anything_else_that_moves_beside_a_running_subagent_still_holds_the_enter(self):
        for old in ("Backgrounded agent", "auto mode on", "general-purpose"):   # the transcript, the footer, the subagent's row
            def moving(n):
                head, _, tail = ticking(n).rpartition(old)
                return f"{head}{old} {n}{tail}"
            with self.subTest(moving=old):
                self.assertIn(old, screen(WIDE))
                self.strand_seen(WIDE, TWO_WAKES)
                self.assertEqual(self.polls([moving(n) for n in range(20, 60)], 30), [None] * 30)
                self.assertEqual(self.enters(), 0)

    def test_a_box_rewrapped_by_a_new_width_is_still_the_same_paste(self):
        """A phone opens the pane, or leaves it: this gave up for good (recovery-dropped:changed)."""
        for before, after, text in ((WIDE, PHONE, TWO_WAKES), (PHONE, WIDE, TWO_WAKES), (WIDE_PASTE, PHONE_PASTE, WAKE)):
            with self.subTest(before=before, after=after):
                self.fake.set_screens(screen(AFTER))    # forget the Enter of the subtest before
                self.strand_seen(before, text)
                self.assert_recovered_once(self.polls([screen(before)] * 6 + [screen(after)], 30), 16)

    def test_a_pane_that_keeps_changing_width_gets_the_enter_only_once_it_stands_still(self):
        self.strand_seen(WIDE, TWO_WAKES)
        self.assertEqual(self.polls([screen(PHONE if n // 5 % 2 else WIDE) for n in range(45)], 40), [None] * 40)
        self.assertEqual(self.enters(), 0)
        self.assertTrue(self.recovery.pending())
        self.assert_recovered_once(self.polls([screen(WIDE)], 20), 10)     # the last of the 40 looks was at 38 columns

    def test_a_width_change_between_the_two_settle_looks_holds_the_enter(self):
        self.strand_seen(WIDE, TWO_WAKES)
        self.polls([screen(WIDE)], 10)                  # quiet period reached, no Enter yet
        self.looks = [screen(WIDE), screen(PHONE)]
        self.assertIsNone(self.recovery.step())
        self.assertEqual(self.enters(), 0)
        self.assert_recovered_once(self.polls([screen(PHONE)], 20), 10)

    def test_a_line_break_typed_into_the_box_is_a_change_and_not_a_rewrap(self):
        """The same characters on other rows at the SAME width: a person's key, before or after a width change."""
        wide = screen(WIDE).replace("take appropriate", "take\n  appropriate", 1)
        phone = screen(PHONE).replace("action and respond", "action\n  and respond", 1)
        placeholder = screen(PHONE_PASTE).replace("[Pasted text #1]", "[Pasted text #1]\n  ", 1)
        for before, screens, text in ((WIDE, [wide], TWO_WAKES), (WIDE, [screen(PHONE)] * 3 + [phone], TWO_WAKES),
                                      (WIDE_PASTE, [screen(PHONE_PASTE)] * 3 + [placeholder], WAKE)):
            with self.subTest(before=before, looks=len(screens)):
                state, _, rows = wake_gate.stranded_paste("claude", screens[-1], text)
                self.assertEqual(state, "pending", "the control: the text alone does not tell")
                self.assertNotEqual(rows, wake_gate.stranded_paste("claude", screens[0], text)[2] if len(screens) > 1 else None)
                self.strand_seen(before, text)
                self.assert_dropped(self.polls(screens, 20), "changed")

    def test_a_question_from_the_running_subagent_ends_the_recovery_without_input(self):
        """With the clock ignored the pane counts as still, so the question must be seen for itself."""
        for name in QUESTIONS:
            with self.subTest(name=name):
                before = screen(name).replace("Send or clear your message to answer", "", 1)    # the same box, no question's hint
                self.recovery.after_inject(ONE_WAKE, wrapper_unix._uncertain("recheck-deadline", before))
                self.assertTrue(self.recovery.pending())
                self.assert_dropped(self.polls([before] * 5 + [screen(name)], 20), "dialog")

    def test_a_question_out_of_view_in_a_low_pane_gets_no_enter(self):
        """A phone's low pane shows the whole box and not the question above it, and its opening changes no row in view."""
        question = screen(QUESTIONS[1])
        calm = question.replace("Send or clear your message to answer", "", 1)
        for rows in (10, 11, 12):
            for taller, outcome in ((question, "recovery-dropped:dialog"), (calm, "recovered")):
                with self.subTest(rows=rows, then=outcome):
                    self.fake.set_screens(screen(AFTER))    # forget the Enter of the subtest before
                    self.recovery.after_inject(ONE_WAKE, wrapper_unix._uncertain("recheck-deadline", low(question, rows)))
                    self.assertTrue(self.recovery.pending(), "the paste itself was seen")
                    self.assertEqual(self.polls([low(question, rows)], 30), [None] * 30)
                    self.assertEqual(self.enters(), 0)
                    self.assertEqual([o for o in self.polls([taller], 20) if o], [outcome])
                    self.assertEqual(self.enters(), int(outcome == "recovered"))

    def test_the_enter_waits_until_the_person_has_left_the_list_of_agents(self):
        for name, mark, without in AGENT_LIST:
            with self.subTest(name=name):
                self.fake.set_screens(screen(AFTER))    # forget the Enter of the subtest before
                self.strand_seen(name, PONG)
                self.assertEqual(self.polls([screen(name)], 30), [None] * 30)
                self.assertEqual(self.enters(), 0)
                self.assert_recovered_once(self.polls([screen(name).replace(mark, without)], 20), 10)

    def test_other_content_at_a_new_width_is_dropped(self):
        other = screen(PHONE_PASTE).replace("[Pasted text #1]", "[Pasted text #2]", 1)
        self.assertEqual(wake_gate.stranded_paste("claude", other, WAKE)[0], "pending", "to the gate any one placeholder is a paste")
        more = screen(PHONE).replace("action and respond", "action and respond now", 1)
        for before, after, text, why in ((WIDE_PASTE, other, WAKE, "changed"), (WIDE, screen(PHONE_PASTE), TWO_WAKES, "changed"),
                                         (WIDE, more, TWO_WAKES, "not-the-paste"), (WIDE, screen("claude-dialog"), TWO_WAKES, "dialog"),
                                         (WIDE, screen("claude-idle-after-turn"), TWO_WAKES, "cleared")):
            with self.subTest(why=why, before=before):
                self.strand_seen(before, text)
                self.assert_dropped(self.polls([screen(before)] * 3 + [after], 20), why)

    def test_a_box_too_small_for_the_whole_text_waits_and_is_recovered_once_it_fits(self):
        """Measured on Claude Code 2.1.357: 781 characters at 38x27 leave the rule above the box out of view."""
        cut = screen(PHONE)
        cut = cut[cut.index("mentioned, take appropriate"):]
        self.assertEqual(wake_gate.stranded_paste("claude", cut, TWO_WAKES), ("wait", "no-prompt", None))
        self.strand_seen(WIDE, TWO_WAKES)
        self.assertEqual(self.polls([cut], 30), [None] * 30)
        self.assert_recovered_once(self.polls([screen(WIDE)], 20), 10)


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
