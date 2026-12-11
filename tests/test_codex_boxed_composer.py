"""ad-siv9 (Max #11329): the Codex composer as it is drawn in a session started with no terminal attached.

Started by launchd, a tmux session has no client to answer Codex's question about the terminal's colours. Codex then
draws a coloured rule above and below its composer instead of a shaded box, and leaves the separators of its status
rows uncoloured. The gate knew only the shaded screen, so an empty prompt read as `hold typed` and no wake reached a
Codex that launchd had started (both rooms, 2026-12-11).

Every screen here is a real styled capture: two from the live panes (Codex 0.174.0 and 0.177.1, 80 columns) and the
rest from a private tmux server on 2026-12-11 (Codex 0.177.1), which include two real turns for the working and
streaming screens. The mutations change one thing in the real idle screen each, through a helper that refuses to
replace anything but a single occurrence, so a control cannot pass by changing nothing.

No live server, queue or pane.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wake_gate
import wrapper_unix

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "wake_gate"
WAKE = "use mcp to read #general - you're mentioned, take appropriate action and respond"

BAR = "─" * 80
GREY = "\x1b[38;2;128;128;128m"
RULE = GREY + BAR
GLYPH = "\x1b[1m\x1b[39m›\x1b[0m "
PLACEHOLDER = "\x1b[2mAsk Codex to do anything\x1b[0m"
MODEL = "\x1b[38;2;246;226;183mGPT-6.2-Sol high"
CONTEXT = "\x1b[38;2;242;181;144mContext 100% left"
WEEKLY = "\x1b[38;2;233;144;169mweekly 100% left\x1b[39m"
UPPER_ROW = ("\x1b[39m  " + MODEL + "\x1b[39m · \x1b[38;2;171;223;167m~/Projects/ai-dotfiles\x1b[39m · " + CONTEXT
             + "\x1b[39m · \x1b[38;2;242;181;144mContext 0%\x1b[39m")
LOWER_ROW = "  \x1b[38;2;242;181;144mused\x1b[39m · \x1b[38;2;233;144;169m5h 100% left\x1b[39m · " + WEEKLY
FOOTER_WORDS = "\x1b[1m?\x1b[0m for shortcuts"

IDLES = [
    "codex-boxed-idle-start",        # private pane, 80 columns, before any turn
    "codex-boxed-idle-after-turn",   # the same pane after two turns: the lower status row opens with a separator
    "codex-boxed-idle-live-0174",    # room ai's live pane, Codex 0.174.0, with the update banner above
    "codex-boxed-idle-live-0177",    # room urbly's live pane, Codex 0.177.1: the row breaks inside the 5h field
    "codex-boxed-idle-w66", "codex-boxed-idle-w72", "codex-boxed-idle-w87", "codex-boxed-idle-w100",
    "codex-boxed-idle-w120", "codex-boxed-idle-w160",   # one status row from 120 columns
    # The same Codex 0.177.1 in a window that has colours of its own: the shaded composer the gate already knew.
    "codex-0177-idle-shaded",
]
HOLDS = [
    ("codex-boxed-typed", "typed"),
    ("codex-boxed-typed-one-letter", "typed"),
    ("codex-boxed-typed-two-lines", "typed"),
    ("codex-boxed-typed-empty-first-line", "no-prompt"),   # the glyph row is empty, the draft is on the row under it
    ("codex-boxed-typed-before-enter", "typed"),
    ("codex-boxed-pasted", "typed"),
    ("codex-boxed-slash-menu", "typed"),
    ("codex-boxed-working", "working"),
    ("codex-boxed-working-background", "working"),
    ("codex-boxed-working-approval-review", "working"),
    # Between two redraws Codex shows no Working row at all; its footer says the turn can be interrupted.
    ("codex-boxed-working-footer-only", "no-prompt"),
    ("codex-boxed-streaming", "no-prompt"),
    # Narrower than the measured widths the footer loses its shortcut hint and the status takes three rows.
    ("codex-boxed-narrow-w40", "no-prompt"),
    ("codex-boxed-narrow-w52", "no-prompt"),
]


def screen(name):
    return (FIXTURES / f"{name}.ansi").read_text("utf-8")


def once(text, old, new):
    if text.count(old) != 1:
        raise AssertionError("%s occurs %d times, not once" % (ascii(old)[-60:], text.count(old)))
    return text.replace(old, new, 1)


def idle():
    return screen("codex-boxed-idle-start")


class RealScreenTests(unittest.TestCase):
    def test_the_real_empty_prompts_are_idle(self):
        for name in IDLES:
            with self.subTest(name=name):
                self.assertEqual(wake_gate.classify("codex", screen(name)), ("idle", ""))

    def test_the_real_drafts_turns_and_narrow_panes_hold(self):
        for name, reason in HOLDS:
            with self.subTest(name=name):
                self.assertEqual(wake_gate.classify("codex", screen(name)), ("hold", reason))

    def test_the_mutated_fixture_is_the_measured_screen(self):
        """The strings the controls below replace are the real screen's own, each present exactly once."""
        text = idle()
        for part in (RULE + "\n" + GLYPH, PLACEHOLDER + "\n" + RULE + "\n" + UPPER_ROW + "\n" + LOWER_ROW + "\n",
                     FOOTER_WORDS):
            self.assertEqual(text.count(part), 1, ascii(part)[-60:])


class BoxTests(unittest.TestCase):
    """Both rules must be Codex's own and touch the glyph row; anything else is the unruled composer, which holds."""

    def holds(self, text):
        self.assertEqual(wake_gate.classify("codex", text)[0], "hold")

    def test_a_rule_without_colour_is_typed_text_not_a_border(self):
        self.holds(once(idle(), RULE + "\n" + GLYPH, "\x1b[39m" + BAR + "\n" + GLYPH))
        self.holds(once(idle(), PLACEHOLDER + "\n" + RULE, PLACEHOLDER + "\n\x1b[39m" + BAR))

    def test_a_missing_rule_holds(self):
        self.holds(once(idle(), RULE + "\n" + GLYPH, "\n" + GLYPH))
        self.holds(once(idle(), PLACEHOLDER + "\n" + RULE + "\n", PLACEHOLDER + "\n"))

    def test_a_rule_with_words_in_it_or_a_short_one_is_not_the_border(self):
        worded = GREY + "─" * 30 + " queued " + "─" * 42
        self.holds(once(idle(), PLACEHOLDER + "\n" + RULE, PLACEHOLDER + "\n" + worded))
        self.holds(once(idle(), PLACEHOLDER + "\n" + RULE, PLACEHOLDER + "\n" + GREY + "─" * 19))

    def test_a_row_between_the_glyph_row_and_the_lower_rule_holds(self):
        self.holds(once(idle(), PLACEHOLDER + "\n" + RULE, PLACEHOLDER + "\n\n" + RULE))
        self.holds(once(idle(), PLACEHOLDER + "\n" + RULE, PLACEHOLDER + "\n  a second line\n" + RULE))

    def test_a_draft_in_the_box_holds_as_typed(self):
        for draft in ("my draft", "x", "\x1b[1mbold words\x1b[0m"):
            with self.subTest(draft=draft):
                self.assertEqual(wake_gate.classify("codex", once(idle(), PLACEHOLDER, draft)), ("hold", "typed"))

    def test_a_menu_drawn_with_the_prompt_glyph_holds_even_inside_the_box(self):
        """The update dialog's selected row (real text, 2026-12-11) in place of the empty prompt, borders and all."""
        text = once(idle(), PLACEHOLDER, "1. Update now (runs `brew upgrade --cask codex`)")
        self.assertEqual(wake_gate.classify("codex", text), ("hold", "typed"))

    def test_the_update_dialog_holds_under_every_styling_of_its_rows(self):
        rows = ["  Update available · 0.174.0 → 0.177.1",
                "  Release notes: https://github.com/openai/codex/releases/latest", "",
                "› 1. Update now (runs `brew upgrade --cask codex`)", "  2. Skip", "  3. Skip until next version", "",
                "  enter continue · esc skip"]
        for code in ("", "\x1b[2m", "\x1b[90m", "\x1b[36m", "\x1b[7m", GREY):
            with self.subTest(code=code):
                self.holds("\n".join(code + row + "\x1b[0m" for row in rows))


class StatusBlockTests(unittest.TestCase):
    """Under the lower rule: one or two rows of coloured fields with Codex's Context field, then the footer, no more."""

    def holds(self, text):
        self.assertEqual(wake_gate.classify("codex", text)[0], "hold")

    def test_a_word_without_colour_in_either_row_holds(self):
        self.holds(once(idle(), MODEL, "\x1b[39mGPT-6.2-Sol high"))
        self.holds(once(idle(), WEEKLY, "\x1b[39mweekly 100% left"))

    def test_the_context_field_must_be_in_codex_s_colour(self):
        self.holds(once(idle(), CONTEXT, "\x1b[39mContext 100% left"))

    def test_rows_without_the_context_field_hold(self):
        self.holds(once(idle(), "Context 100% left", "Context window"))

    def test_a_third_row_holds(self):
        self.holds(once(idle(), LOWER_ROW + "\n", LOWER_ROW + "\n  \x1b[38;2;233;144;169m475K window\x1b[39m\n"))

    def test_no_status_row_at_all_holds(self):
        self.holds(once(idle(), UPPER_ROW + "\n" + LOWER_ROW + "\n", ""))

    def test_a_blank_row_inside_the_block_holds(self):
        self.holds(once(idle(), RULE + "\n" + UPPER_ROW, RULE + "\n\n" + UPPER_ROW))
        self.holds(once(idle(), UPPER_ROW + "\n" + LOWER_ROW, UPPER_ROW + "\n\n" + LOWER_ROW))
        self.holds(once(idle(), LOWER_ROW + "\n", LOWER_ROW + "\n\n"))

    def test_the_footer_must_be_the_idle_one_and_end_the_screen(self):
        self.holds(once(idle(), FOOTER_WORDS, "esc to interrupt"))
        self.holds(idle().rstrip("\n") + "\n  one more row\n")

    def test_the_one_row_block_keeps_the_same_rules(self):
        """The 160-column screen has one status row, so the footer stays within reach of the prompt with a row added:
        here only the box and the block's own rules can hold."""
        wide = screen("codex-boxed-idle-w160")
        box_end = PLACEHOLDER + "\n" + GREY + "─" * 160 + "\n"
        self.assertEqual(wake_gate.classify("codex", wide), ("idle", ""))
        self.holds(once(wide, MODEL, "\x1b[39mGPT-6.2-Sol high"))
        self.holds(once(wide, "Context 100% left", "Context window"))
        self.holds(once(wide, box_end, PLACEHOLDER + "\n  a second line\n" + GREY + "─" * 160 + "\n"))
        self.holds(once(wide, box_end, box_end + "\n"))
        self.holds(once(wide, box_end, box_end + GREY + "─" * 160 + "\n"))


class DeliveryTests(unittest.TestCase):
    def check(self, screens):
        results = []
        feed = iter(screens)
        with mock.patch.object(wrapper_unix, "_capture_styled", side_effect=lambda target: next(feed)):
            hold = wrapper_unix.settled_hold_check("s", "codex")
            for _ in screens:
                results.append(hold())
        return results

    def test_a_wake_pasted_into_the_boxed_prompt_may_be_entered(self):
        self.assertEqual(wake_gate.enter_hold_reason("codex", once(idle(), PLACEHOLDER, WAKE), WAKE), "")

    def test_the_same_boxed_prompt_twice_is_settled(self):
        self.assertEqual(self.check([idle(), idle()]), ["settling", ""])

    def test_the_instant_after_enter_never_settles_into_a_delivery(self):
        """Real frames 0.4 s apart: for one frame after Enter the prompt is empty and nothing says Working yet. One
        such look is idle by its screen; the watcher needs two equal looks a second apart, and the next is Working."""
        entered = screen("codex-boxed-just-entered")
        self.assertEqual(wake_gate.classify("codex", entered), ("idle", ""))
        self.assertEqual(self.check([entered, screen("codex-boxed-working")]), ["settling", "working"])

    def test_a_stream_holds_at_every_look(self):
        self.assertEqual(self.check([screen("codex-boxed-streaming")] * 2), ["no-prompt"] * 2)


if __name__ == "__main__":
    unittest.main()
