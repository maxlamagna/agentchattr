"""May a wake be typed into this pane? Decided from a styled tmux capture (ad-519, Max #9594).

Positive match only: a pane is idle when its provider's known empty input prompt is on the
screen. A dialog, a working agent, typed text, an unknown provider and an unreadable screen all
hold, because none of them matches; a dialog is never recognised by a deny list. The labels below
only name the hold for a person. This narrows the race with a dialog opening; it cannot close it,
because a capture is not atomic with the CLI's own state.

Pure: no tmux, no I/O. A provider's screens are qualified per CLI version; a version that changes
them makes that pane hold, which is the safe way to find out.
"""
import re

HELD = "held-before-input"  # inject() result: nothing reached the pane, the wake stays queued

_ESCAPE = re.compile(r"\x1b\[([0-9;:]*)([A-Za-z])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b.")
_LOOKS_LIKE_DIALOG = re.compile(r"Do you want|Would you like|Run this command|Allow \w+|Press enter to confirm"
                                r"|Esc to cancel|\btrust\b", re.IGNORECASE)
_PASTE_FORM = re.compile(r"\[Pasted", re.IGNORECASE)
_CODEX_PARTICLES = " ⠁⠂⠄⠈⠐⠠⡀⢀"  # wrapper_unix._without_codex_input_animation

PROFILES = {
    # glyph: the prompt character. ruled: the prompt sits between two horizontal rules.
    # footer: text that must sit below an EMPTY prompt. working: the provider's busy text.
    # working_above: lines above the prompt also searched, for a CLI that shows it there.
    # lit_glyph: the glyph is grey while busy. Claude's footer alone is not enough: a transient hint
    # ("paste again to expand") replaces "esc to interrupt" mid-turn (real-claude-1, a-answered).
    # Measured on Claude Code 2.1.318, Codex 0.166.0 and Antigravity 1.4.12; also Codex 0.169.0's status row
    # wrapping onto a second row in an 87-column pane (ad-44nu).
    # stranded: stranded_paste() is qualified for this provider's screens (ad-ruq M1: Claude Code 2.1.339, a paste left
    # without Enter, during and after the turn). A provider without it never has a stranded paste recovered.
    "claude": {"glyph": "❯", "ruled": True, "footer": "", "working": re.compile("esc to interrupt"), "working_above": 0,
               "lit_glyph": True, "stranded": True},
    # status: the one row an unruled composer may have between it and its footer. Group 1 must be painted: Codex
    # colours that field and a composer does not colour what is typed, so words alone never qualify a row.
    # A wrapped status row qualifies only as _status_rows() says. status_wrap and status_cont: where Codex
    # 0.172.0 breaks that row in a 66-column pane, measured (ad-8fle), between the painted percentage and the
    # complete word left that closes the field; a continuation opening with a longer word is not that field.
    # boxed: started with no terminal to ask for its colours (a detached tmux session, as launchd starts one), Codex
    # draws a coloured rule above and below its composer instead of a shaded box and leaves the status separators
    # uncoloured; _boxed() and _boxed_below() say that screen (ad-siv9: Codex 0.174.0 and 0.177.1, measured).
    "codex": {"glyph": "›", "ruled": False, "boxed": True, "footer": "? for shortcuts",
              "status": re.compile(r"·.*\b(Context \d+% left)"),
              "status_wrap": re.compile(r"Context \d+%$"), "status_cont": re.compile(r"left\b"),
              "working": re.compile(r"\(.*esc to interrupt\)"), "working_above": 6, "lit_glyph": False},
    "agy": {"glyph": ">", "ruled": True, "footer": "? for shortcuts", "working": re.compile("esc to cancel"), "working_above": 0,
            "lit_glyph": False},
}


def gate_provider(command):
    """The qualified screen profile for an exact executable name, or '' (which always holds)."""
    if not isinstance(command, str):
        return ""
    executable = command.strip().replace("\\", "/").rsplit("/", 1)[-1].lower()
    return executable if executable in PROFILES else ""


def _apply_sgr(params, style):
    codes = [int(p) if p.isdigit() else 0 for p in params.replace(":", ";").split(";")]
    i = 0
    while i < len(codes):
        code = codes[i]
        if code == 0:
            style.update(dim=False, grey=False, reverse=False, painted=False)
        elif code == 2:
            style["dim"] = True
        elif code == 22:
            style["dim"] = False
        elif code == 7:
            style["reverse"] = True
        elif code == 27:
            style["reverse"] = False
        elif code == 39:
            style.update(grey=False, painted=False)
        elif 30 <= code <= 37 or 90 <= code <= 97:
            style.update(grey=code == 90, painted=True)
        elif code in (38, 48):
            kind = codes[i + 1] if i + 1 < len(codes) else 0
            if kind == 5:
                if code == 38 and i + 2 < len(codes):
                    style.update(grey=240 <= codes[i + 2] <= 250, painted=True)  # Claude's "inactive" text is 246
                i += 2
            elif kind == 2:
                if code == 38 and i + 4 < len(codes):
                    style.update(grey=False, painted=True)
                i += 4
        i += 1


def _parse(styled):
    """[(plain text, per-character style, per-character explicit colour)] per line. tmux carries SGR state across line ends."""
    style = {"dim": False, "grey": False, "reverse": False, "painted": False}
    lines, text, marks, painted = [], [], [], []
    position = 0

    def add(chunk):
        for ch in chunk:
            if ch == "\n":
                lines.append(("".join(text), list(marks), list(painted)))
                text.clear()
                marks.clear()
                painted.clear()
            else:
                text.append(ch)
                marks.append("cursor" if style["reverse"] else "faint" if style["dim"] or style["grey"] else "")
                painted.append(style["painted"])

    for match in _ESCAPE.finditer(styled):
        add(styled[position:match.start()])
        position = match.end()
        if match.group(2) == "m":
            _apply_sgr(match.group(1) or "0", style)
    add(styled[position:])
    if text:
        lines.append(("".join(text), list(marks), list(painted)))
    return lines


def _is_rule(line):
    stripped = line[0].strip()
    return stripped.startswith("─") and stripped.count("─") >= 20


def _prompt_start(profile, line):
    """Offset just past the glyph when this line starts with it, else None."""
    plain = line[0]
    lead = len(plain) - len(plain.lstrip(_CODEX_PARTICLES))
    rest = plain[lead:]
    if rest.startswith(profile["glyph"]) and (len(rest) == 1 or rest[1] in _CODEX_PARTICLES or rest[1] == "\xa0"):
        return lead + 1
    return None


def _composer(profile, lines):
    """Index of the input line: the last glyph line, with a rule above where the provider has rules."""
    for index in range(len(lines) - 1, -1, -1):
        if _prompt_start(profile, lines[index]) is None:
            continue
        if not profile["ruled"]:
            if lines[index][0].startswith(" "):  # an indented glyph is a draft's continuation line, not the prompt
                continue
            return index
        if index > 0 and _is_rule(lines[index - 1]):
            return index
    return None


def _working(profile, lines, index):
    if profile["lit_glyph"] and lines[index][1][_prompt_start(profile, lines[index]) - 1] != "":
        return True
    start = max(0, index - profile["working_above"])
    return any(profile["working"].search(line[0]) for line in lines[start:index] + lines[index + 1:])


def _typed(profile, line):
    """Text in the prompt that is not placeholder styling. A lone cursor on a letter is typed text."""
    start = _prompt_start(profile, line)
    cells = [(ch, mark) for ch, mark in zip(line[0][start:], line[1][start:])
             if not ch.isspace() and ch not in _CODEX_PARTICLES]
    if any(mark == "" for _, mark in cells):
        return True
    return bool(cells) and not any(mark == "faint" for _, mark in cells)


def _status_row(profile, line):
    """The provider's status row: its words alone never qualify, the field must be in the provider's own colour."""
    match = profile["status"].search(line[0])
    return bool(match) and all(line[2][match.start(1):match.end(1)])


def _painted_throughout(line):
    """Every visible character in an explicit colour. A composer does not colour what is typed."""
    cells = [painted for ch, painted in zip(line[0], line[2]) if not ch.isspace() and ch not in _CODEX_PARTICLES]
    return bool(cells) and all(cells)


def _joined_rows(upper, lower):
    """The single row the terminal wrapped `upper` and `lower` are made of, and the offset it was broken at.

    tmux drops the space the wrap happened on and Codex re-indents the continuation, so the rows are rejoined with one
    space at the break; that joined space carries colour, like the field it sits inside.
    """
    left, right = upper[0].rstrip(), lower[0].lstrip()
    lead = len(lower[0]) - len(right)
    row = (left + " " + right,
           upper[1][:len(left)] + [""] + lower[1][lead:],
           upper[2][:len(left)] + [True] + lower[2][lead:])
    return row, len(left)


def _status_wrap(profile, upper, lower):
    """True when `lower` is the measured continuation of `upper`'s status row: Codex 0.172.0, 66 columns (ad-8fle).

    Only that break qualifies: the upper row ends with the Context percentage, the row below opens with the complete
    word that closes the field - a longer word that starts with those same letters is a word of its own, not the end
    of the field - and the joined row's field, painted end to end as both rows are (a composer does not colour what
    is typed), spans it. Any other break is a row between the composer and its footer, which holds.
    """
    if profile["status_wrap"].search(upper[0].rstrip()) is None:
        return False
    if profile["status_cont"].match(lower[0].lstrip()) is None:
        return False
    if not (_painted_throughout(upper) and _painted_throughout(lower)):
        return False
    joined, break_at = _joined_rows(upper, lower)
    for match in profile["status"].finditer(joined[0]):
        if match.start(1) < break_at < match.end(1):
            return all(joined[2][match.start(1):match.end(1)])
    return False


def _status_rows(profile, rows):
    """How many rows at the end of `rows` are the provider's status row, 0 when none.

    One row qualifies as before. Codex 0.169.0 wraps the row onto a second row in an 87-column pane (ad-44nu), and only
    that measured shape qualifies as two: an upper row that qualifies on its own and is painted throughout, then a row
    painted throughout (a composer does not colour what is typed). Codex 0.172.0 breaks the same row inside its field
    in a 66-column pane, and _status_wrap() says that shape; any other shape holds.
    """
    if rows and _status_row(profile, rows[-1]):
        return 1
    if len(rows) < 2:
        return 0
    if _status_row(profile, rows[-2]) and _painted_throughout(rows[-2]) and _painted_throughout(rows[-1]):
        return 2
    if _status_wrap(profile, rows[-2], rows[-1]):
        return 2
    return 0


def _draft_below(profile, below):
    """An unruled composer has no border under it, so a draft's later lines sit between it and the footer.

    Empty means blank rows, then at most one status row (which may wrap) directly above a footer that ends the screen.
    """
    rows = list(below)
    while rows and not rows[-1][0].strip():
        rows.pop()
    if not rows or profile["footer"] not in rows[-1][0]:
        return True
    rows.pop()
    del rows[len(rows) - _status_rows(profile, rows):]
    return any(row[0].strip(_CODEX_PARTICLES + "\t\xa0") for row in rows)


def _painted_rule(line):
    """A row that is one horizontal rule and nothing else, in an explicit colour: a person's typed text has none."""
    stripped = line[0].strip()
    return len(stripped) >= 20 and set(stripped) == {"─"} and _painted_throughout(line)


def _boxed(profile, lines, index):
    """True when the composer at `index` sits directly between two coloured rules: Codex without a palette (ad-siv9).

    Both rules must touch the glyph row. A draft's later lines sit between the glyph row and the lower rule, so a
    composer with anything under its first line is not this shape and is judged as the unruled composer it otherwise
    is, which holds.
    """
    return bool(profile.get("boxed")) and 0 < index < len(lines) - 1 \
        and _painted_rule(lines[index - 1]) and _painted_rule(lines[index + 1])


def _field_row(line):
    """A status row as Codex draws it without a palette: coloured fields, and nothing else but their separators."""
    cells = [(ch, painted) for ch, painted in zip(line[0], line[2]) if not ch.isspace() and ch not in _CODEX_PARTICLES]
    return "─" not in line[0] and any(painted for _, painted in cells) \
        and all(painted or ch == "·" for ch, painted in cells)


def _boxed_below(profile, below):
    """True when the rows under a boxed composer's lower rule are not exactly its status block and its footer.

    Exactly: one or two status rows (one in a pane of 120 columns or more, two from 66 to 100, measured; three, in a
    narrower pane, hold), every one of them coloured fields and separators only, together carrying Codex's coloured
    Context field, then the footer as the last row of the screen. A blank row, a menu or any other row in between
    holds.
    """
    rows = list(below)
    while rows and not rows[-1][0].strip():
        rows.pop()
    if not rows or profile["footer"] not in rows[-1][0]:
        return True
    rows.pop()
    if len(rows) not in (1, 2) or not all(_field_row(row) for row in rows):
        return True
    joined = rows[0] if len(rows) == 1 else _joined_rows(rows[0], rows[1])[0]
    return not _status_row(profile, joined)


def _no_prompt_label(lines):
    bottom = "\n".join([line[0] for line in lines if line[0].strip()][-25:])
    return "dialog" if _LOOKS_LIKE_DIALOG.search(bottom) else "no-prompt"


def plain_text(styled):
    """The capture without its styling, for comparing two screens."""
    return "\n".join(line[0] for line in _parse(styled))


def classify(provider, styled):
    """('idle', '') or ('hold', reason)."""
    profile = PROFILES.get(provider)
    if profile is None:
        return "hold", "unknown-provider"
    if not isinstance(styled, str) or not styled.strip():
        return "hold", "unreadable"
    lines = _parse(styled)
    index = _composer(profile, lines)
    if index is None:
        return "hold", _no_prompt_label(lines)
    below = lines[index + 1:]
    if profile["ruled"] and not (below and _is_rule(below[0])):
        return "hold", _no_prompt_label(lines)
    if _working(profile, lines, index):
        return "hold", "working"
    if _typed(profile, lines[index]):
        # Codex draws its menu with the prompt glyph; the footer below tells the two apart, for the label.
        return "hold", ("dialog" if _LOOKS_LIKE_DIALOG.search("\n".join(line[0] for line in below)) else "typed")
    if profile["footer"] and not any(profile["footer"] in line[0] for line in below[:4]):
        return "hold", _no_prompt_label(lines)
    if not profile["ruled"]:
        draft = _boxed_below(profile, below[1:]) if _boxed(profile, lines, index) else _draft_below(profile, below)
        if draft:
            return "hold", "typed"
    return "idle", ""


def _composer_rows(profile, lines, index):
    """The composer's plain rows: the glyph row and the draft rows under it, or None without a closing border.

    A ruled composer ends at the rule under it; an unruled one at the first blank row or its footer. Codex's input
    particles are blanked, as the settled check blanks them, so its animation is not a change of rows.
    """
    rows = [lines[index][0]]
    closed = False
    for line in lines[index + 1:]:
        if profile["ruled"] and _is_rule(line):
            closed = True
            break
        if not profile["ruled"] and (not line[0].strip(_CODEX_PARTICLES + " \t\xa0")
                                     or (profile["footer"] and profile["footer"] in line[0])):
            closed = True
            break
        rows.append(line[0])
    if profile["ruled"] and not closed:
        return None
    blank = str.maketrans({dot: " " for dot in _CODEX_PARTICLES.strip()})
    return tuple(row.translate(blank).rstrip() for row in rows)


def box_width(provider, styled):
    """How wide the pane was when the provider drew its input box: the length of the rule above a ruled one, else None.

    Claude Code draws that rule across the whole pane (2.1.357, 87 real screens of 32 to 131 columns), so one capture
    gives the box and its width together, where asking tmux as well could straddle a resize.
    """
    profile = PROFILES.get(provider)
    if profile is None or not profile["ruled"]:
        return None
    lines = _parse(styled)
    index = _composer(profile, lines)
    return None if index is None else len(lines[index - 1][0].rstrip())


_PASTE_TOKEN = re.compile(r"\[Pasted[^\[\]]*\]", re.IGNORECASE)


def _is_the_paste(profile, rows, text):
    """The composer holds this paste and nothing else: exactly one paste placeholder, or exactly the text.

    Stricter than enter_hold_reason's first-12-characters rule on purpose: that rule decides an Enter seconds after the
    wrapper's own paste, while this one may decide it minutes later, after a person could have typed or pasted.
    """
    first = rows[0][_prompt_start(profile, (rows[0], [], [])) or 0:]
    shown = " ".join(" ".join((first,) + rows[1:]).split())
    if _PASTE_TOKEN.fullmatch(shown):
        return True
    wanted = "".join(text.split())
    return bool(wanted) and "".join(shown.split()) == wanted


_QUESTION_HINT = re.compile(r"clear your message to answer", re.IGNORECASE)
_QUESTION_HINT_ROWS = 3  # the most rows that hint takes, down to 28 columns (measured to 38, narrower computed)


def _question_above(lines, index):
    """True: a question waits above a box that holds unsent text. None: the pane is too low to tell. Else False.

    Claude Code then keeps the box, where a question over an empty one replaces it, and the question's last row says
    "Send or clear your message to answer" (2.1.357, measured at 131 to 38 columns for a subagent's and its own
    permission question and a multiple choice). Only the last few rows above the box's rule are read, joined because a
    narrow pane wraps them: the words further up are the transcript's. With fewer rows than the hint can take in view,
    a question may stand above the pane's top edge.
    """
    rows = [line[0].strip() for line in lines[:index - 1] if line[0].strip()][-_QUESTION_HINT_ROWS:]
    if _QUESTION_HINT.search(" ".join(rows)):
        return True
    return None if len(rows) < _QUESTION_HINT_ROWS else False


# Claude Code's list of agents under the box (2.1.357, measured): ❯ marks a row there while the list has the keys, and
# main's own mark is hollow while a subagent's view is open. The paste stays in the box in both, but an Enter would open
# the selected agent, or go to the subagent.
_AT_THE_AGENTS = re.compile(r"\s*(?:❯|◯ main\b)")


def stranded_paste(provider, styled, text):
    """What one screen says about a wake pasted without its Enter (ad-ruq, Max #11070): (state, reason, rows).

    state 'pending': the composer shows that paste, the provider is not working and no dialog is on screen; rows
    are the composer's plain rows, which the caller compares with those it recorded (nothing typed since).
    state 'wait': nothing can be decided from this screen (unreadable, no prompt, working, too low a pane to show a
    question above the composer, or a person at the list of agents under it); rows as above when the composer is found
    and shows the paste, else None.
    state 'drop': this paste can no longer be recovered safely: a dialog, the composer empty (submitted or cleared),
    or something in it that is not the paste. Pure, like classify(); built from the same parts, not a new detector.
    """
    profile = PROFILES.get(provider)
    if profile is None:
        return "drop", "unknown-provider", None
    if not profile.get("stranded"):
        return "drop", "unqualified-provider", None
    if not isinstance(styled, str) or not styled.strip() or not isinstance(text, str):
        return "wait", "unreadable", None
    lines = _parse(styled)
    index = _composer(profile, lines)
    rows = None if index is None else _composer_rows(profile, lines, index)
    if rows is None:
        label = _no_prompt_label(lines)
        return ("drop", label, None) if label == "dialog" else ("wait", label, None)
    below = lines[index + 1:]
    question = _question_above(lines, index)
    if _LOOKS_LIKE_DIALOG.search("\n".join(line[0] for line in below)) or question:
        return "drop", "dialog", None
    if not _is_the_paste(profile, rows, text):
        if len(rows) == 1 and not _typed(profile, lines[index]):
            return "drop", "cleared", None
        return "drop", "not-the-paste", None
    if _working(profile, lines, index):
        return "wait", "working", rows
    if question is None:
        return "wait", "cut-off", rows
    if any(_AT_THE_AGENTS.match(line[0]) for line in below):
        return "wait", "agent-list", rows
    return "pending", "", rows


def enter_hold_reason(provider, styled, text):
    """After the paste, before Enter: '' only when the input prompt visibly holds the pasted text."""
    profile = PROFILES.get(provider)
    if profile is None:
        return "unknown-provider"
    if not isinstance(styled, str) or not styled.strip():
        return "unreadable"
    lines = _parse(styled)
    index = _composer(profile, lines)
    if index is None:
        return _no_prompt_label(lines)
    if _working(profile, lines, index) or any("Press enter to confirm" in line[0] for line in lines[index + 1:]):
        return "working-or-dialog"
    shown = " ".join(lines[index][0][_prompt_start(profile, lines[index]):].split())
    wanted = " ".join(text.split())[:12]
    if wanted and (shown.startswith(wanted) or _PASTE_FORM.search(shown)):
        return ""
    return "paste-not-in-prompt"
