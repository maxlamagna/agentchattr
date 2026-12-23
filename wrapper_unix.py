"""Mac/Linux agent injection — pastes the prompt into the agent CLI via tmux.

Called by wrapper.py on Mac and Linux. Requires tmux to be installed.
  - Mac:   brew install tmux
  - Linux: apt install tmux  (or yum, pacman, etc.)

How it works:
  1. Creates a tmux session running the agent CLI
  2. Queue watcher delivers the prompt as one bracketed paste
     ('tmux load-buffer' + 'tmux paste-buffer -p'), then presses Enter; any tmux
     mode the pane is in (copy mode after a scroll, a tree or buffer picker) is
     left first with 'copy-mode -q', or the mode would eat the Enter
  3. Wrapper attaches to the session so you see the full TUI
  4. Ctrl+B, D to detach (agent keeps running in background)
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid

from wake_gate import HELD, box_width, classify, enter_hold_reason, plain_text, stranded_paste

TMUX_COMMAND_TIMEOUT = 5.0
IDLE_RECHECK_S = 0.15  # two captures this far apart must both read idle before any input
# ad-ruq (Max #9848, #9957): after the paste, the CLI draws the text 7 to 298 ms later (measured on Claude Code
# 2.1.319, 73 pastes, 2026-11-09-ad-ruq-recheck/evidence). While the prompt is positively empty and idle, look again
# this often, until this long after the paste; then stop without Enter. An engineering bound, not a measured one.
POST_PASTE_DEADLINE_S = 2.0
POST_PASTE_RELOOK_S = 0.1
# ad-ruq reopened (Max #11070): a paste left in the input box without its Enter is submitted by ONE Enter, only after
# the screen has stood unchanged this long with the box showing exactly what it showed when the paste was left there,
# so a person typing is never pre-empted. Engineering bounds, not measured ones.
RECOVERY_QUIET_S = 10.0
RECOVERY_SETTLE_S = 1.0    # the two captures just before the Enter, about this far apart, must be identical
RECOVERY_CONFIRM_S = 1.0   # look again this long after the Enter


class Uncertain(str):
    """inject() result after a paste that was not followed by a confirmed Enter: a paste may have arrived
    and the wake MUST NOT be retried (ad-519). The value is a fixed reason label for the delivery journal
    (ad-ruq, Max #9848 criterion 3): never prompt text. `screen` is the last post-paste capture, or None; it
    stays in memory for the stranded-paste recovery and is never written anywhere."""

    screen = None

    @property
    def reason(self) -> str:
        return str(self)


def _uncertain(reason: str, screen: str | None = None) -> Uncertain:
    result = Uncertain(reason)
    result.screen = screen
    return result


def _session_target(session_name: str) -> str:
    """Exactly this session, for session commands (has/kill/attach).

    A bare name is also a prefix: with no `agentchattr-x-codex` session, tmux resolves
    `-t agentchattr-x-codex` to `agentchattr-x-codex-2`, so a launch of `codex` killed
    `codex-2`'s agent (ad-e5gz launcher acceptance, Max #10212). `=` turns the prefix off.
    """
    return f"={session_name}"


def _pane_target(session_name: str) -> str:
    """Exactly this session's active pane, for pane commands (tmux 3.8 needs `=name:` there)."""
    return f"={session_name}:"


def _session_state(session_name: str) -> str:
    """'alive', 'gone', or 'unknown' when tmux could not be run to an answer.

    Only tmux's own non-zero answer means the session is gone. A tmux that cannot be started (OSError) or that is
    killed before it answers says nothing about the session: on 2026-12-11 a Homebrew upgrade replaced the binary,
    has-session could not be started for a moment, and two wrappers died while their sessions lived (ad-siv9, Max
    #11327).
    """
    try:
        result = subprocess.run(
            ["tmux", "has-session", "-t", _session_target(session_name)],
            capture_output=True,
        )
    except OSError:
        return "unknown"
    if result.returncode == 0:
        return "alive"
    return "unknown" if result.returncode < 0 else "gone"


def _session_exists(session_name: str) -> bool:
    """False only when tmux answered that the session is gone: an unknown state is not an ended session."""
    return _session_state(session_name) != "gone"


def _wait_session_gone(session_name: str, poll_s: float = 1.0) -> None:
    """Block until tmux answers that the session is gone. Each change to or from an unknown state is said once."""
    unknown = False
    while True:
        state = _session_state(session_name)
        if state == "gone":
            return
        if (state == "unknown") != unknown:
            unknown = not unknown
            print("  tmux could not be run: session state unknown, still watching" if unknown
                  else "  tmux answers again: the session is still alive", flush=True)
        time.sleep(poll_s)


def _check_tmux():
    """Verify tmux is installed, exit with helpful message if not."""
    if shutil.which("tmux"):
        return
    print("\n  Error: tmux is required for auto-trigger on Mac/Linux.")
    if sys.platform == "darwin":
        print("  Install: brew install tmux")
    else:
        print("  Install: apt install tmux  (or yum/pacman equivalent)")
    sys.exit(1)


def _pane_id(tmux_session: str) -> str | None:
    """Resolve the session's active pane once, so paste and Enter hit the same pane."""
    result = subprocess.run(
        ["tmux", "display-message", "-p", "-t", _pane_target(tmux_session), "#{pane_id}"],
        capture_output=True, timeout=TMUX_COMMAND_TIMEOUT,
    )
    if result.returncode != 0:
        return None
    pane = result.stdout.decode(errors="replace").strip()
    return pane or None


def _pane_mode_count(pane: str) -> int | None:
    """How many tmux modes the pane is in (0 = none), or None when that cannot be read.

    In a mode, tmux keeps `send-keys` for the mode itself while `paste-buffer` still writes
    to the program: the prompt lands in the CLI's input but its Enter is swallowed, so it
    sits unsubmitted until the next injection is glued onto it. Measured 2026-10-03/04: two
    local-coder wakes waited 9.5 h in Claude Code's input, then arrived as ONE joined prompt.
    Modes stack (choose-tree, then a scroll into copy mode, reads 2), so this is a count.
    """
    result = subprocess.run(
        ["tmux", "display-message", "-p", "-t", pane, "#{pane_in_mode}"],
        capture_output=True, timeout=TMUX_COMMAND_TIMEOUT,
    )
    answer = result.stdout.decode(errors="replace").strip()
    if result.returncode != 0 or not answer.isdigit():
        return None
    return int(answer)


def _leave_mode(pane: str) -> bool:
    """Leave every tmux mode the pane is in; True only when it is provably in none.

    `copy-mode -q` cancels all modes (copy, view, tree, buffer, and stacked ones), where
    `send-keys -X cancel` leaves tree and buffer mode in place. A count that cannot be read
    is not taken as safe.
    """
    if _pane_mode_count(pane) == 0:
        return True
    subprocess.run(["tmux", "copy-mode", "-q", "-t", pane],
                   capture_output=True, timeout=TMUX_COMMAND_TIMEOUT)
    return _pane_mode_count(pane) == 0


def _drop_buffer(name: str) -> None:
    subprocess.run(["tmux", "delete-buffer", "-b", name],
                   capture_output=True, timeout=TMUX_COMMAND_TIMEOUT)


def _capture_styled(target: str) -> str | None:
    """The visible screen with its styling, or None when it cannot be read. Sends nothing to the pane."""
    result = subprocess.run(["tmux", "capture-pane", "-p", "-e", "-t", target],
                            capture_output=True, timeout=TMUX_COMMAND_TIMEOUT)
    return result.stdout.decode(errors="replace") if result.returncode == 0 else None


def _idle_view(target: str, provider: str) -> tuple[str, bytes | None]:
    """('', the screen's text to compare) when the known empty prompt shows; else (why a wake must wait, None)."""
    screen = _capture_styled(target)
    if screen is None:
        return "unreadable", None
    verdict, reason = classify(provider, screen)
    if verdict != "idle":
        return reason, None
    return "", _settled_view(provider, screen)


def _settled_view(provider: str, screen: str) -> bytes:
    """The screen's text as two looks compare it: without what moves on a pane that is standing still."""
    view = plain_text(screen).encode()
    if provider == "codex":
        return _without_codex_input_animation(view)
    if provider == "claude":
        return _without_claude_task_counters(view)
    return view


def settled_hold_check(target: str, provider: str):
    """The watcher's check: idle AND the same screen as its previous poll, about a second earlier.

    Codex drops its "Working" line while it streams text, so a turn in progress can look idle for
    as long as the stream lasts (real-codex-1, frames b-028, b-029). The text moving gives that away.
    """
    last = [None]

    def check() -> str:
        reason, view = _idle_view(target, provider)
        if reason:
            last[0] = None
            return reason
        settled = view == last[0]
        last[0] = view
        return "" if settled else "settling"

    return check


def inject(text: str, *, tmux_session: str, delay: float = 0.3, provider: str = "") -> bool | Uncertain | str:
    """Deliver text to the agent CLI as ONE bracketed paste, then press Enter.

    Fail closed (ad-519): unless two captures show the provider's known empty prompt and the same
    text, this returns HELD having sent nothing, not even a mode change. After the paste it looks again, and without
    the pasted text in the prompt it does not press Enter and returns Uncertain(reason) (ad-ruq: the reason
    label goes to the delivery journal). True means tmux took the keystrokes; it does not mean the agent read them.

    Why a paste and not send-keys: a pty's raw input queue is finite (1024
    bytes on macOS), so a single long `send-keys -l` can reach the CLI as
    several reads. Claude Code treats a large read as a paste and, when typed
    text follows a paste before Enter, submits only the typed text: measured on
    macOS, a 1204-byte prompt arrived as its last 182 characters. With
    `paste-buffer -p`, tmux wraps the text in ESC[200~ / ESC[201~ when the CLI
    has enabled bracketed paste mode, and those delimiters let the CLI
    reassemble one paste across split reads. A CLI that never asked for
    bracketed paste gets the plain bytes, exactly as before.

    Returns True only when tmux accepted both the paste and Enter. On any
    failure, a non-zero exit, timeout or an exception launching tmux, it prints a
    diagnostic, cleans up its buffer on a best-effort basis, sends nothing
    further. False proves that the paste process never started; an Uncertain (a str naming the
    reason) means a paste may have arrived and MUST NOT be retried. Each delivery and cleanup command has a
    time limit so a stuck tmux cannot block the queue watcher indefinitely.
    Failure does not imply that retrying is safe: a paste may have arrived.
    """
    buffer_name = f"agentchattr-inject-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    paste_attempted = [False]
    try:
        return _deliver(text, tmux_session, buffer_name, delay, paste_attempted, provider)
    except Exception as exc:  # launching tmux itself failed, not a non-zero exit
        print(f"  INJECT FAILED: {type(exc).__name__}: {exc}")
        try:
            _drop_buffer(buffer_name)
        except Exception:
            pass
        return Uncertain(f"exception:{type(exc).__name__}") if paste_attempted[0] else False


def _deliver(text: str, tmux_session: str, buffer_name: str, delay: float,
             paste_attempted: list[bool], provider: str) -> bool | Uncertain | str:
    """The paste-then-Enter sequence; every tmux exit status is checked."""
    pane = _pane_id(tmux_session)
    if pane is None:
        print(f"  INJECT FAILED: no pane for tmux session {tmux_session!r}")
        return False

    reason, first = _idle_view(pane, provider)
    if not reason:
        time.sleep(IDLE_RECHECK_S)
        reason, second = _idle_view(pane, provider)
        if not reason and second != first:
            reason = "settling"
    if reason:
        print(f"  WAKE HELD ({reason}): nothing typed into pane {pane}")
        return HELD

    # A scrolled pane (copy mode) would swallow the Enter below; leave the mode first, and
    # paste nothing if the pane will not leave it, so a later retry cannot double the prompt.
    if not _leave_mode(pane):
        print(f"  INJECT FAILED: pane {pane} did not leave its tmux mode (or the mode is "
              f"unreadable); nothing pasted")
        return False

    loaded = subprocess.run(
        ["tmux", "load-buffer", "-b", buffer_name, "-"],
        input=text.encode("utf-8"),
        capture_output=True, timeout=TMUX_COMMAND_TIMEOUT,
    )
    if loaded.returncode != 0:
        print(f"  INJECT FAILED: load-buffer exit {loaded.returncode}: "
              f"{loaded.stderr.decode(errors='replace').strip()}")
        _drop_buffer(buffer_name)
        return False

    # -p: bracket the paste if the pane asked for it; -d: drop the buffer after.
    paste_attempted[0] = True
    try:
        pasted = subprocess.run(
            ["tmux", "paste-buffer", "-p", "-d", "-b", buffer_name, "-t", pane],
            capture_output=True, timeout=TMUX_COMMAND_TIMEOUT,
        )
    except OSError:  # failed to start tmux; a timeout remains potentially pasted
        paste_attempted[0] = False
        raise
    pasted_at = time.monotonic()  # the re-look budget below counts from here, as the measurement did
    if pasted.returncode != 0:
        print(f"  INJECT FAILED: paste-buffer exit {pasted.returncode}: "
              f"{pasted.stderr.decode(errors='replace').strip()}")
        _drop_buffer(buffer_name)
        return Uncertain("paste-command-failed")

    # Scale delay with text length so longer prompts get more processing time
    first_wait = max(delay, len(text) * 0.001)
    # ad-ruq: the budget for accepting the paste, counted from paste-buffer's return: max(2.0 s, first_wait + 0.1 s)
    # (Max #10003). It exceeds 2.0 s only when first_wait exceeds 1.9 s, that is from 1901 characters at the default
    # 0.3 s delay (2000 characters: 2.1 s; 3000: 3.1 s) or a configured inject_delay above 1.9 s, so such a prompt
    # keeps today's first look. No capture that completes after the budget is accepted, the first one included (G3 F2).
    budget = max(POST_PASTE_DEADLINE_S, first_wait + POST_PASTE_RELOOK_S)
    time.sleep(first_wait)
    # A scroll during that pause would put the pane back in copy mode and eat the Enter.
    if not _leave_mode(pane):
        print(f"  INJECT FAILED: pane {pane} is in a tmux mode it did not leave (or the mode is "
              f"unreadable) after the paste; Enter not sent")
        return Uncertain("tmux-mode")
    reason, screen = _post_paste_reason(pane, provider, text)
    if time.monotonic() - pasted_at > budget:  # the first look's own blocking steps can be slow too
        reason = reason or "recheck-deadline"
    # ad-ruq: the text may not be drawn yet. Look again, bounded, but ONLY while this same screen positively shows
    # the provider's empty idle prompt (the unchanged ad-519 predicate): a draft, a dialog, a working pane, no prompt
    # or an unreadable screen all stop at once (G2 F1). A capture that completes after the budget is never accepted,
    # even when it shows the text (G2 F2). Nothing is ever pasted twice.
    while reason == "paste-not-in-prompt" and _empty_idle(provider, screen):
        remaining = budget - (time.monotonic() - pasted_at)
        if remaining <= 0:
            break
        time.sleep(min(POST_PASTE_RELOOK_S, remaining))
        if not _leave_mode(pane):
            print(f"  INJECT FAILED: pane {pane} is in a tmux mode it did not leave (or the mode is "
                  f"unreadable) during the post-paste re-look; Enter not sent")
            return Uncertain("tmux-mode")
        reason, screen = _post_paste_reason(pane, provider, text)
        if time.monotonic() - pasted_at > budget:
            reason = reason or "recheck-deadline"
            break
    if reason == "paste-not-in-prompt" and not _empty_idle(provider, screen):
        reason = "paste-not-in-prompt+" + classify(provider, screen)[1]  # the honest label: not an empty prompt
    if reason:
        print(f"  INJECT STOPPED ({reason}): pasted but the prompt does not show it; Enter not sent")
        return _uncertain(reason, screen)
    entered = subprocess.run(
        ["tmux", "send-keys", "-t", pane, "Enter"],
        capture_output=True, timeout=TMUX_COMMAND_TIMEOUT,
    )
    if entered.returncode != 0:
        print(f"  INJECT FAILED: Enter exit {entered.returncode}: "
              f"{entered.stderr.decode(errors='replace').strip()}")
        return _uncertain("enter-failed", screen)
    return True


def _post_paste_reason(pane: str, provider: str, text: str) -> tuple[str, str | None]:
    """('' only when the prompt visibly holds the pasted text (the unchanged ad-519 predicate), else why not; the screen)."""
    screen = _capture_styled(pane)
    reason = "unreadable" if screen is None else enter_hold_reason(provider, screen, text)
    return reason, screen


def _empty_idle(provider: str, screen: str | None) -> bool:
    """The screen positively shows the provider's EMPTY idle prompt: the one state in which a paste may still be drawn."""
    return screen is not None and classify(provider, screen) == ("idle", "")


class StrandedRecovery:
    """ad-ruq reopened (Max #11070): submit, with ONE Enter, a wake this injector pasted and left without its Enter.

    inject() stops before Enter when the post-paste look does not show its text in an idle prompt (ad-519, ad-ruq
    criterion 2); the batch is then consumed as `uncertain` and never pasted again. If the text did reach the input
    box, it stays there, every later wake is held as `typed`, and nothing in the wrapper looks at it again (Urbly,
    2026-12-07: 3 h 16 min). This keeps one in-memory record per stranded paste: the text and the composer's rows that
    showed it. step(), called by the queue watcher once per poll, acts only when the box still shows exactly those rows
    (or the same characters re-wrapped by a new pane width), the provider is idle, no dialog is on screen, the whole
    screen but a running subagent's clock has stood unchanged for RECOVERY_QUIET_S, and two captures RECOVERY_SETTLE_S
    apart agree. Then it sends one Enter and drops the record whatever follows: at most one Enter per stranded paste,
    never a paste. A dialog, a box seen empty, or other content drop the record without acting. A restart forgets the
    record, which is today's behaviour. Nothing here is written to disk.

    Not recovered, on purpose (Max #11086): a paste the post-paste look did not see within its time limit. Nothing then
    proves that text seen later is the wrapper's own, so no record is kept and a person must act; ai-dotfiles'
    tools/phone-chat/README.md says how that shows and what to do.
    """

    def __init__(self, tmux_session: str, provider: str):
        self.tmux_session = tmux_session
        self.provider = provider
        self.record = None

    def pending(self) -> bool:
        return self.record is not None

    def after_inject(self, text: str, result):
        """The injector's result passes through; an Uncertain one leaves a record, a new delivery replaces any."""
        if isinstance(result, Uncertain):
            screen = result.screen
            self.record = None
            if screen is None:
                return result  # no post-paste look to start from (paste failed, tmux mode, exception): today's behaviour
            rows = stranded_paste(self.provider, screen, text)[2]
            if rows is None:
                # Only a paste the post-paste look positively showed in the box is ours. A box still empty (a late
                # draw), unreadable or without a prompt cannot tell this paste from one a person makes in the next
                # second, so it is left to a person, as today (Max #11086); so are a dialog and foreign text.
                return result
            self.record = {"text": text, "rows": rows, "width": box_width(self.provider, screen), "view": None, "since": None}
        elif result is not HELD:  # True or False: the box was empty and idle when this delivery began
            self.record = None
        return result

    def _same_paste(self, rows: tuple, width: int | None) -> bool:
        """The recorded rows, or the same characters on other rows because the pane's width changed (Max #11632).

        At an unchanged width other rows are a person's line break, and other characters are another paste: a
        placeholder with another number included. An accepted re-wrap is the new reference, and it changed the screen, so
        the quiet period starts again. A line break typed between the last look that showed the whole box and the first
        one at the new width is not told apart: about a second, or as long as a low pane cuts the box off. The box then
        still holds the wake's own words and nothing else.
        """
        record = self.record
        if rows != record["rows"] and (width == record["width"]
                                       or "".join("".join(rows).split()) != "".join("".join(record["rows"]).split())):
            return False
        record["rows"], record["width"] = rows, width
        return True

    def _drop(self, reason: str) -> str:
        self.record = None
        return f"recovery-dropped:{reason}"

    def step(self) -> str | None:
        """None while nothing is decided; else the journal label: recovered, recovery-unconfirmed, recovery-dropped:<why>.

        A tmux command that fails or times out decides nothing before the Enter (the record stays, and is retried at the
        next poll), and after the Enter is sent it is reported as recovery-unconfirmed: it never escapes to the watcher.
        """
        try:
            return self._step()
        except (OSError, subprocess.SubprocessError):
            if self.record is None:  # the Enter was the command that failed or timed out
                return "recovery-unconfirmed"
            return None

    def _step(self) -> str | None:
        record = self.record
        if record is None:
            return None
        pane = _pane_id(self.tmux_session)
        screen = None if pane is None else _capture_styled(pane)
        if screen is None:
            return None
        now = time.monotonic()
        state, why, rows = stranded_paste(self.provider, screen, record["text"])
        view = _settled_view(self.provider, screen)
        if view != record["view"]:
            record["view"], record["since"] = view, now
        if state == "drop":
            return self._drop(why)
        if rows is not None and not self._same_paste(rows, box_width(self.provider, screen)):
            return self._drop("changed")
        if state != "pending" or now - record["since"] < RECOVERY_QUIET_S:
            return None
        time.sleep(RECOVERY_SETTLE_S)
        second = _capture_styled(pane)
        if second is None:
            return None
        state2, why2, rows2 = stranded_paste(self.provider, second, record["text"])
        if state2 == "drop":
            return self._drop(why2)
        if state2 != "pending" or rows2 != record["rows"] or _settled_view(self.provider, second) != view:
            record["view"] = None  # not settled: the quiet period starts again
            return None
        if _pane_mode_count(pane) != 0:
            # A pane in copy mode (or one whose mode cannot be read) is a person scrolling it: never take it out of
            # that mode to press Enter. Wait, and let the quiet period start again.
            record["view"] = None
            return None
        self.record = None  # from here on, whatever happens, this paste gets no second Enter
        entered = subprocess.run(["tmux", "send-keys", "-t", pane, "Enter"],
                                 capture_output=True, timeout=TMUX_COMMAND_TIMEOUT)
        if entered.returncode != 0:
            print(f"  RECOVERY: Enter exit {entered.returncode}; the stranded paste is left to a person")
            return "recovery-unconfirmed"
        time.sleep(RECOVERY_CONFIRM_S)
        after = _capture_styled(pane)
        if after is not None and stranded_paste(self.provider, after, record["text"])[:2] == ("drop", "cleared"):
            print(f"  RECOVERY: the stranded paste in pane {pane} was submitted with one Enter")
            return "recovered"
        print(f"  RECOVERY: one Enter sent to pane {pane}; the input box did not visibly clear")
        return "recovery-unconfirmed"


# ad-ruq.1: the live counters on a Claude Code background-task row, as drawn by 2.1.339 at the end of the row
# ("17s · ↓ 67.4k tokens", then "19s · ↓ 67.6k tokens"). Anchored to the row's end, hours/minutes/seconds then
# an optional token count. A pane too narrow for the row (a phone's width stays after the phone has left) cuts it with
# an ellipsis at any point of the counter ("4m 39s · ↓ 131.2k t…", "4m 3…"): that is the same counter (ad-ej8f).
# The blanks before it belong to it: a wide pane keeps the counter's right edge in place, so they give way as it grows.
_CLAUDE_TASK_COUNTER = re.compile(
    r"[ \xa0]*(?<![\w.])(?:\d+[hms] ?)+"
    r"(?:· [↓↑] [\d.,]+[kKmM]? tokens"
    r"|(?:\d+|·(?: [↓↑](?: [\d.,]+[kKmM]?(?: t(?:o(?:k(?:en?)?)?)?)?)?)?)?…)?$")


def _without_claude_task_counters(output: bytes) -> bytes:
    """Ignore the running time and token count on the background-task rows below Claude Code's prompt.

    While a background subagent runs, Claude Code redraws its row below the prompt every second with a new time and
    token count, so two screens a second apart never match and the settled check would hold every wake for as long as
    any subagent runs (ad-ruq.1, measured on a real pane). Only rows BELOW the last prompt line are touched, and only
    a counter at the end of a row: a change anywhere else, above the prompt or in the prompt itself, still reads as a
    screen that moved. Whether the pane is idle at all is still classify()'s decision, made before this view is taken.
    """
    lines = output.decode("utf-8", errors="replace").splitlines()
    prompt = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].lstrip().startswith("❯")), None)
    if prompt is None:
        return output
    for index in range(prompt + 1, len(lines)):
        lines[index] = _CLAUDE_TASK_COUNTER.sub("#", lines[index].rstrip())
    return "\n".join(lines).encode()


def _without_codex_input_animation(output: bytes) -> bytes:
    """Ignore Codex's single-dot particles in and immediately around its prompt.

    Keep output above the composer intact, including real Braille output and
    progress spinners. Replacing particles with spaces preserves text columns.
    """
    dots = "⠁⠂⠄⠈⠐⠠⡀⢀"
    lines = output.decode("utf-8", errors="replace").splitlines()
    prompt = next((i for i in range(len(lines) - 1, -1, -1)
                   if lines[i].lstrip(" " + dots).startswith("›")), None)
    if prompt is None:
        return output
    translation = str.maketrans({dot: " " for dot in dots})
    lines[prompt] = lines[prompt].translate(translation).rstrip()
    for index in (prompt - 1, prompt + 1):
        if 0 <= index < len(lines) and not lines[index].strip(" \t" + dots):
            lines[index] = ""
    return "\n".join(lines).encode("utf-8")


def get_activity_checker(session_name, trigger_flag=None, *, provider=""):
    """Return a callable that detects tmux pane output by hashing content."""
    last_hash = [None]

    def check():
        # External trigger: queue watcher injected a message
        if trigger_flag is not None and trigger_flag[0]:
            trigger_flag[0] = False
            return True
        try:
            result = subprocess.run(
                ["tmux", "capture-pane", "-t", _pane_target(session_name), "-p"],
                capture_output=True, timeout=2,
            )
            output = result.stdout
            if provider == "codex":
                output = _without_codex_input_animation(output)
            h = hash(output)
            changed = last_hash[0] is not None and h != last_hash[0]
            last_hash[0] = h
            return changed
        except Exception:
            return False

    return check


def run_agent(
    command,
    extra_args,
    cwd,
    env,
    queue_file,
    agent,
    no_restart,
    start_watcher,
    strip_env=None,
    pid_holder=None,
    session_name=None,
    inject_env=None,
    inject_delay: float = 0.3,
    ready_gate_cfg=None,
    on_starting=None,
    on_ready=None,
    on_failed=None,
    clear_ready=None,
    stash_inject_fn=None,
    provider="",
):
    """Run agent inside a tmux session, inject via tmux send-keys.

    Ready gate (TD-006, opt-in via ready_gate_cfg): EVERY launch iteration -
    initial and automatic restart - closes the gate, tells the server
    `starting` BEFORE the session exists, probes the pane, and only a
    successful server-side ready transition releases anything locally
    (#3925.3). Any non-ready verdict kills the session, cancels the
    registration, and exits 3 without entering the restart loop."""
    _check_tmux()

    session_name = session_name or f"agentchattr-{agent}"
    agent_cmd = " ".join(
        [shlex.quote(command)] + [shlex.quote(a) for a in extra_args]
    )

    # Build env(1) prefix for the command INSIDE the tmux session.
    # subprocess.run(env=...) only affects the tmux client binary — the
    # session shell inherits from the tmux server instead.  Use env(1)
    # to set (-u to unset, VAR=val to inject) vars in the actual session.
    env_parts = []
    if strip_env:
        env_parts.extend(f"-u {shlex.quote(v)}" for v in strip_env)
    if inject_env:
        env_parts.extend(
            f"{shlex.quote(k)}={shlex.quote(v)}"
            for k, v in inject_env.items()
        )
    if env_parts:
        agent_cmd = f"env {' '.join(env_parts)} {agent_cmd}"

    # Resolve cwd to absolute path (tmux -c needs it)
    from pathlib import Path
    abs_cwd = str(Path(cwd).resolve())

    # Wire up injection with the tmux session name
    recovery = StrandedRecovery(session_name, provider)
    inject_fn = lambda text: recovery.after_inject(
        text, inject(text, tmux_session=session_name, delay=inject_delay, provider=provider))
    # Travels with the injector, so the watcher and its monitor's replacement both hold (ad-519).
    inject_fn.hold_check = settled_hold_check(_pane_target(session_name), provider)
    inject_fn.recovery = recovery  # ad-ruq: the stranded-paste record and its one-Enter recovery
    if ready_gate_cfg is None:
        start_watcher(inject_fn)        # ungated: today's behavior, unchanged
    else:
        # Gated: the wrapper starts the watcher only at the first successful
        # ready transition; until then nothing may read or clear the queue.
        stash_inject_fn(inject_fn)

    print(f"  Using tmux session: {session_name}")
    print(f"  Detach: Ctrl+B, D  (agent keeps running)")
    print(f"  Reattach: tmux attach -t {session_name}\n")

    while True:
        try:
            if ready_gate_cfg is not None:
                # Close the gate FIRST on every iteration (initial + restart),
                # then tell the server `starting` BEFORE any session exists.
                if clear_ready:
                    clear_ready()
                try:
                    if on_starting:
                        on_starting()
                except Exception as exc:
                    print(f"  READY-GATE: starting transition failed ({exc}); aborting")
                    sys.exit(3)

            # Clean up stale session from a previous crash
            subprocess.run(
                ["tmux", "kill-session", "-t", _session_target(session_name)],
                capture_output=True,
            )

            # Create tmux session running the agent CLI
            result = subprocess.run(
                ["tmux", "new-session", "-d", "-s", session_name,
                 "-c", abs_cwd, agent_cmd],
                env=env,
            )
            if result.returncode != 0:
                print(f"  Error: failed to create tmux session (exit {result.returncode})")
                break

            if ready_gate_cfg is not None:
                from wrapper_ready import wait_cli_ready

                def _cap():
                    r = subprocess.run(
                        ["tmux", "capture-pane", "-p", "-t", _pane_target(session_name)],
                        capture_output=True, timeout=5,
                    )
                    return r.stdout.decode(errors="replace") if r.returncode == 0 else None

                verdict = wait_cli_ready(
                    _cap,
                    ready_gate_cfg["pattern"],
                    ready_gate_cfg["blockers"],
                    ready_gate_cfg["timeout"],
                    session_alive_fn=lambda: _session_exists(session_name),
                )
                if verdict != "ready":
                    # No raw pane in the log (OAuth material): classification,
                    # and the inspect command ONLY where a pane survives to be
                    # inspected. Naming capture-pane for a verdict whose pane is
                    # gone is the same known-bad command the host stops were
                    # classified to avoid, one level down (G3 P2-1).
                    if verdict == "timeout" or verdict.startswith("blocker:"):
                        # TD-008: these are ANSWERABLE screens - keep the pane
                        # so the operator can rescue (the host gate attaches,
                        # the human answers, the next launch cleans the stale
                        # session).
                        print(f"  READY-GATE FAILED ({verdict}) - inspect: "
                              f"tmux capture-pane -p -t {session_name} -S -100")
                        print("  Pane left alive for rescue (TD-008)")
                    else:
                        # `died` never had a session; anything else here is not a
                        # dialog and is torn down on the next line.
                        print(f"  READY-GATE FAILED ({verdict}) - no live pane; "
                              f"read this log, not the screen")
                        subprocess.run(["tmux", "kill-session", "-t", _session_target(session_name)],
                                       capture_output=True)
                    if on_failed:
                        try:
                            on_failed(verdict)
                        except Exception:
                            pass
                    sys.exit(3)      # never falls into the restart loop
                try:
                    if on_ready:
                        on_ready()   # server transition first; raises = failure
                except Exception as exc:
                    # The pane is killed on the very next line, so do not send the
                    # operator to it (G3 P2-1).
                    print(f"  READY-GATE FAILED (ready-post: {exc}) - no live pane; "
                          f"read this log, not the screen")
                    subprocess.run(["tmux", "kill-session", "-t", _session_target(session_name)],
                                   capture_output=True)
                    if on_failed:
                        try:
                            on_failed("ready-post-failed")
                        except Exception:
                            pass
                    sys.exit(3)

            # Attach — blocks until agent exits or user detaches (Ctrl+B, D)
            subprocess.run(["tmux", "attach-session", "-t", _session_target(session_name)])

            # Check: did the agent exit, or did the user just detach?
            if _session_exists(session_name):
                # Session still alive — user detached, agent running in background.
                # Keep the wrapper alive so the local proxy and heartbeats survive.
                print(f"\n  Detached. {agent.capitalize()} still running in tmux.")
                print(f"  Reattach: tmux attach -t {session_name}")
                _wait_session_gone(session_name)
                # CLI died while detached: close the gate before winding down
                # so the watcher cannot read/clear a mention for a dead pane.
                if ready_gate_cfg is not None and clear_ready:
                    clear_ready()
                break

            # Session gone — agent exited. Close the gate NOW (#3925.2): the
            # loop-top re-entry only runs after the restart delay, and a
            # mention arriving in that window must be neither consumed nor
            # erased by the still-released watcher.
            if ready_gate_cfg is not None and clear_ready:
                clear_ready()
            if no_restart:
                break

            print(f"\n  {agent.capitalize()} exited.")
            print(f"  Restarting in 3s... (Ctrl+C to quit)")
            time.sleep(3)
        except KeyboardInterrupt:
            # Kill the tmux session on Ctrl+C
            subprocess.run(
                ["tmux", "kill-session", "-t", _session_target(session_name)],
                capture_output=True,
            )
            break
