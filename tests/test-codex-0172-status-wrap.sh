#!/usr/bin/env bash
# tests/test-codex-0172-status-wrap.sh - ad-8fle: recognise the measured two-row Codex status field.
#
# The grading container has python3 and the standard library only, and wake_gate.py is pure: no tmux, no I/O, no live
# pane. Every control here calls wake_gate.classify / wake_gate.enter_hold_reason on a screen built in this seed's own
# scratch directory, so nothing reaches a chat, a lane, a queue or a wrapper.
#
# The screen is the styled capture of an empty Codex 0.172.0 composer in a 66-column pane, recorded on the host on
# 2026-12-02 01:29:26 UTC and kept below as the JSON string it was recorded as (A1 pins its sha256). At that width
# Codex breaks its status row inside its own Context field: the upper row ends with the painted percentage and the row
# below opens with the painted word "left". wake_gate.classify holds that screen today, so a wake never reaches the
# pane; B1 is the change. A1-H1 are the rules the change must not move: an unpainted row is a draft, not a wrapped
# field (C1-C6), a different split is not the measured one (D1-D3: a continuation row opening with a longer word that
# shares those same letters is not the word that closes the field), another row in between disqualifies the wrap
# (E1-E2), a real draft or a pasted row below the composer still holds (F1-F2), the Enter check after a paste into
# that composer still passes (G1), and the committed wake-gate suite - which owns the one-row status row, Codex
# 0.169.0's measured 87-column wrap, and the typed and pasted draft cases - stays green (H1).
set -uo pipefail

SEED_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export SEED_REPO PYTHONDONTWRITEBYTECODE=1
# ---- BEGIN seed-scratch-preamble (verbatim; reference: tools/local-coder/seed-scratch-preamble.sh) ----
S=""; S_INO=""
[ -z "${SEED_SCRATCH_PATH+x}" ] && [ -z "${SEED_SCRATCH_INO+x}" ] || { printf 'INCOMPLETE: scratch: a creation record reached the preamble from outside (%s); refusing to run\n' "${SEED_SCRATCH_PATH:-}"; exit 2; }
_seed_inode(){ local o; o=$(command -p ls -di -- "$1" 2>/dev/null) || return 1
  o=${o%% *}; case "$o" in ''|*[!0-9]*) return 1 ;; esac; printf '%s' "$o"; }
seed_scratch_make(){ # seed_scratch_make <prefix>: creates the one scratch dir, records it READONLY, sets S
  local prefix="${1:-}" root real d cwd tries=0 name ino
  S=""; S_INO=""
  [ -z "${SEED_SCRATCH_PATH+x}" ] || { printf 'scratch: a creation record already exists (%s): one directory per seed, and the seed never writes the record itself\n' "$SEED_SCRATCH_PATH" >&2; return 3; }
  case "$prefix" in ''|*[!A-Za-z0-9._-]*) printf 'scratch: bad prefix %s\n' "$prefix" >&2; return 3 ;; esac
  root=$(cd -- "${TMPDIR:-/tmp}" 2>/dev/null && command -p pwd -P) || { printf 'scratch: temp root unreachable: %s\n' "${TMPDIR:-/tmp}" >&2; return 3; }
  [ -n "$root" ] && [ "$root" != / ] || { printf 'scratch: temp root resolves to / or nothing\n' >&2; return 3; }
  d=""
  while [ "$tries" -lt 20 ]; do
    tries=$((tries + 1))
    name=$(printf '%s.%06d' "$prefix" "$(( (RANDOM * 32768 + RANDOM) % 1000000 ))")
    if command -p mkdir -m 700 -- "$root/$name" 2>/dev/null; then d="$root/$name"; break; fi
    [ -e "$root/$name" ] || { printf 'scratch: cannot create a directory under %s\n' "$root" >&2; return 3; }
  done
  [ -n "$d" ] || { printf 'scratch: no free name under %s\n' "$root" >&2; return 3; }
  [ -d "$d" ] && [ ! -L "$d" ] || { command -p rmdir -- "$d" 2>/dev/null; printf 'scratch: created path is not a directory: %s\n' "$d" >&2; return 3; }
  real=$(cd -- "$d" 2>/dev/null && command -p pwd -P) || { command -p rmdir -- "$d" 2>/dev/null; printf 'scratch: cannot canonicalise %s\n' "$d" >&2; return 3; }
  cwd=$(command -p pwd -P 2>/dev/null) || cwd=""
  [ "$real" != "$cwd" ] && [ "$real" != "${HOME:-}" ] && [ "$real" != / ] || { command -p rmdir -- "$d" 2>/dev/null; printf 'scratch: refusing %s\n' "$real" >&2; return 3; }
  ino=$(_seed_inode "$real") || { command -p rmdir -- "$d" 2>/dev/null; printf 'scratch: cannot read the inode of %s\n' "$real" >&2; return 3; }
  readonly SEED_SCRATCH_PATH="$real" SEED_SCRATCH_INO="$ino" || { command -p rmdir -- "$d" 2>/dev/null; printf 'scratch: cannot record %s\n' "$real" >&2; return 3; }
  S="$real"; S_INO="$ino"
  return 0
}
seed_scratch_remove(){ # removes the RECORDED directory only if it is still the one created; 3 otherwise
  local p have cwd
  [ -n "${SEED_SCRATCH_PATH:-}" ] && [ -n "${SEED_SCRATCH_INO:-}" ] || { printf 'scratch: no creation record, nothing to remove\n' >&2; return 3; }
  ( builtin unset SEED_SCRATCH_PATH ) 2>/dev/null && { printf 'scratch: refusing %s: the path record is not the readonly one seed_scratch_make writes\n' "$SEED_SCRATCH_PATH" >&2; return 3; }
  ( builtin unset SEED_SCRATCH_INO ) 2>/dev/null && { printf 'scratch: refusing %s: the inode record is not the readonly one seed_scratch_make writes\n' "$SEED_SCRATCH_PATH" >&2; return 3; }
  p="$SEED_SCRATCH_PATH"
  case "$p" in .|..|/|"${HOME:-}") printf 'scratch: refusing %s\n' "$p" >&2; return 3 ;; esac
  [ -d "$p" ] && [ ! -L "$p" ] || { printf 'scratch: not a directory (or a symlink): %s\n' "$p" >&2; return 3; }
  have=$(_seed_inode "$p") || { printf 'scratch: cannot read the inode of %s\n' "$p" >&2; return 3; }
  [ "$have" = "$SEED_SCRATCH_INO" ] || { printf 'scratch: refusing %s: replaced since creation (inode %s is now %s)\n' "$p" "$SEED_SCRATCH_INO" "$have" >&2; return 3; }
  cwd=$(command -p pwd -P 2>/dev/null) || cwd=""
  [ "$p" != "$cwd" ] || { printf 'scratch: refusing the current directory: %s\n' "$p" >&2; return 3; }
  command -p chmod -R u+rwX -- "$p" 2>/dev/null
  command -p rm -rf -- "$p" || { printf 'scratch: rm failed: %s\n' "$p" >&2; return 3; }
  [ ! -e "$p" ] || { printf 'scratch: still present after rm: %s\n' "$p" >&2; return 3; }
  return 0
}
# ---- END seed-scratch-preamble ----

seed_scratch_make codex-0172 || { printf 'INCOMPLETE: no scratch dir\n'; exit 2; }
SEED_SCRATCH="$S"; export SEED_SCRATCH

_scrub() {
  if seed_scratch_remove; then
    return 0
  fi
  printf 'INCOMPLETE: the scratch root %s could not be removed and was left behind\n' "$S"
  exit 1
}
trap '_scrub' EXIT

[ -f "$SEED_REPO/wake_gate.py" ] || { printf 'INCOMPLETE: no wake_gate.py under %s\n' "$SEED_REPO"; exit 2; }
[ -f "$SEED_REPO/tests/test_wake_gate.py" ] || { printf 'INCOMPLETE: no committed wake-gate suite under %s\n' "$SEED_REPO"; exit 2; }

SEED_CAPTURE="$SEED_SCRATCH/capture.json"; export SEED_CAPTURE
DRIVER="$SEED_SCRATCH/driver.py"
SUITE_LOG="$SEED_SCRATCH/wake-gate-suite.log"

cat > "$SEED_CAPTURE" <<'CAPTURE_EOF'
"  \u001b[38;2;99;168;248m>_ \u001b[1m\u001b[39mOpenAI Codex\u001b[0;2m (v0.172.0)\u001b[0m\n     \u001b[2m~/Projects/ai-dotfiles\u001b[0m\n\n\u001b[2m\u2022 \u001b[0mModel changed to gpt-6.2-astra medium\n\n\n\n\n\n\n\n\n\n\n\n\n\n\u001b[48;2;52;53;54m\n\u001b[1m\u203a\u001b[0m\u001b[48;2;52;53;54m \u001b[2mAsk Codex to do anything\u001b[0m\u001b[48;2;52;53;54m\n\n\u001b[49m  \u001b[38;2;246;226;183mGPT-6.2-Astra medium\u001b[38;2;132;132;133m \u00b7 \u001b[38;2;171;223;167m~/Projects/ai-dotfiles\u001b[38;2;132;132;133m \u00b7 \u001b[38;2;242;181;144mContext 100%\u001b[39m\n  \u001b[38;2;242;181;144mleft\u001b[38;2;132;132;133m \u00b7 \u001b[38;2;242;181;144mContext 0% used\u001b[38;2;132;132;133m \u00b7 \u001b[38;2;233;144;169m5h 100% left\u001b[38;2;132;132;133m \u00b7 \u001b[38;2;233;144;169mweekly 89% left\u001b[39m\n  \u001b[1m\u001b[38;2;204;204;204m\u2190\u001b[0m\u001b[38;2;132;132;133m for agents \u00b7 \u001b[1m\u001b[38;2;204;204;204m?\u001b[0m\u001b[38;2;132;132;133m for shortcuts\u001b[39m"
CAPTURE_EOF

cat > "$DRIVER" <<'DRIVER_EOF'
"""One control per invocation: driver for tests/test-codex-0172-status-wrap.sh.

SEED_CAPTURE is the host's styled 66-column Codex 0.172.0 screen as the recorded JSON string. Every other screen here
is that capture with one row changed, by a helper that refuses to replace anything but a single occurrence, so each
control pins the one rule its name names and a silent no-op cannot pass for it.
"""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

ROOT = os.environ["SEED_REPO"]
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import wake_gate

SHA256 = "e0bd6926d100a1561a5038a50c7bf4dba557551d16eef5cd32a8aac815e59c3f"
PLACEHOLDER = "\x1b[2mAsk Codex to do anything\x1b[0m"
WAKE = "use mcp to read #general - you're mentioned, take appropriate action and respond"
PAINT, GREY, BLUE, END = "\x1b[38;2;242;181;144m", "\x1b[38;2;132;132;133m", "\x1b[36m", "\x1b[39m"
TAIL = PAINT + "Context 100%" + END       # how the captured status row ends
HEAD = "  " + PAINT + "left"              # how the captured continuation row begins
EXTRA = "  " + PAINT + "475K window" + END
PASTED = "  " + BLUE + "[Pasted Content 2048 chars]" + END
MODEL = "\x1b[38;2;246;226;183mGPT-6.2-Astra medium"   # the painted run the captured upper row opens with
USAGE = "\x1b[38;2;233;144;169mweekly 89% left"                    # the painted run the captured continuation row ends with

FAILS = []


def check(cond, msg):
    if not cond:
        FAILS.append(msg)


def finish():
    for msg in FAILS:
        print("  detail: %s" % msg)
    sys.exit(1 if FAILS else 0)


def screen():
    return json.loads(Path(os.environ["SEED_CAPTURE"]).read_text("utf-8"))


def holds(text, what):
    got = wake_gate.classify("codex", text)
    check(got[0] == "hold", "%s must hold, got %s" % (what, got))


def once(text, old, new, what):
    if text.count(old) != 1:
        raise AssertionError("%s: %s occurs %d times, not once" % (what, ascii(old)[-48:], text.count(old)))
    changed = text.replace(old, new, 1)
    if changed == text:
        raise AssertionError("%s: replacing %s changed nothing" % (what, ascii(old)[-48:]))
    return changed


def pair(text):
    """(upper row, continuation row) of the captured status wrap, exactly as they sit on the screen."""
    rows = text.split("\n")
    for index in range(len(rows) - 1):
        if rows[index].endswith(TAIL) and rows[index + 1].startswith(HEAD):
            return rows[index], rows[index + 1]
    raise AssertionError("the measured status pair is not on the screen")


def depaint(row):
    """`row` without its colour, as tmux would show typed text: the SGR state of the row above still applies."""
    return re.sub(r"\x1b\[[0-9;]*m", "", row)


def unpadded(text, upper):
    """The screen without the blank row above the status rows, so the footer stays within the four rows a composer may
    have above it and the control keeps pinning the row rule it names instead of the footer rule.
    """
    return once(text, "\n\n" + upper, "\n" + upper, "the blank row above the status rows")


def a1_capture_sha():
    text = screen()
    got = hashlib.sha256(text.encode("utf-8")).hexdigest()
    check(got == SHA256, "the decoded capture hashes to %s, not the host's recorded %s" % (got, SHA256))


def b1_measured_screen_idle():
    text = screen()
    check(wake_gate.gate_provider("codex") == "codex", "the codex screen profile must stay qualified")
    got = wake_gate.classify("codex", text)
    check(got == ("idle", ""), "the empty 66-column Codex 0.172.0 composer must classify ('idle', ''), got %s" % (got,))


def c1_unpainted_upper_row_holds():
    text = screen()
    upper, _ = pair(text)
    holds(once(text, upper, depaint(upper), "the upper status row"), "the wrap with its upper row out of colour")


def c2_unpainted_lower_row_holds():
    text = screen()
    _, lower = pair(text)
    holds(once(text, lower, depaint(lower), "the continuation row"), "the wrap with its continuation row out of colour")


def c3_unpainted_both_rows_holds():
    text = screen()
    upper, lower = pair(text)
    text = once(text, upper, depaint(upper), "the upper status row")
    holds(once(text, lower, depaint(lower), "the continuation row"), "the wrap with both of its rows out of colour")


def c4_unpainted_field_join_holds():
    """The two rows stay painted end to end; only the space inside the Context field loses the provider's colour, and a
    field the provider did not paint end to end is not its status row (the rule _status_row already holds for one row).
    """
    text = screen()
    holds(once(text, TAIL, PAINT + "Context" + END + " " + PAINT + "100%" + END, "the field's own space"),
          "the wrap whose field's own space is out of colour")


def c5_unpainted_model_name_holds():
    """The measured wrap with only its first words out of the provider's colour: the Context field is still painted end
    to end across the break, so what rejects this screen is the rule that a row the provider did not paint throughout is
    typed text, not the wrapped status row.
    """
    text = screen()
    holds(once(text, MODEL, "\x1b[39m" + MODEL[len("\x1b[38;2;246;226;183m"):], "the upper row's model name"),
          "the wrap with an unpainted word before its painted status field")


def c6_unpainted_usage_tail_holds():
    """The same one row lower: the continuation row keeps the painted word that closes the field and loses the colour of
    its last words, which is a draft line sitting below the status row.
    """
    text = screen()
    holds(once(text, USAGE, "\x1b[39m" + USAGE[len("\x1b[38;2;233;144;169m"):], "the continuation row's last words"),
          "the wrap with an unpainted word after its painted status field")


def d1_earlier_split_holds():
    """The same characters broken one word earlier - the upper row ending on the bare word Context - is a different
    split, which nobody measured, so it is a row between the composer and its footer."""
    text = screen()
    text = once(text, TAIL, PAINT + "Context" + END, "the upper status row")
    holds(once(text, HEAD, "  " + PAINT + "100% left", "the continuation row"),
          "the status field broken before its percentage")


def d2_field_not_at_break_holds():
    """Both rows are painted and the continuation row carries a whole Context field on its own, so the break is not
    inside the field and the upper row is a row of its own above it."""
    text = screen()
    _, lower = pair(text)
    holds(once(text, lower, "  " + PAINT + "Context 5% left" + GREY + " \u00b7 " + PAINT + "weekly 89% left" + END,
               "the continuation row"), "a painted field that is not broken at all")


def d3_longer_prefix_word_holds():
    """The continuation row opens with a longer word whose first letters are the ones that close the field: the joined
    row still reads Context 100% leftover, so the break is not where Codex broke that field and the row below is a row of
    its own between the composer and its footer."""
    text = screen()
    holds(once(text, HEAD, HEAD + "over", "the continuation row's first word"),
          "the wrap whose continuation row opens with a longer word sharing that prefix")


def e1_row_between_the_two_holds():
    text = unpadded(screen(), pair(screen())[0])
    upper, lower = pair(text)
    holds(once(text, upper + "\n" + lower, upper + "\n" + EXTRA + "\n" + lower, "the status wrap"),
          "a painted row between the wrapped rows")


def e2_extra_painted_row_holds():
    text = unpadded(screen(), pair(screen())[0])
    _, lower = pair(text)
    holds(once(text, lower + "\n", lower + "\n" + EXTRA + "\n", "the continuation row"),
          "a painted row between the wrapped rows and the footer")


def f1_pasted_row_above_holds():
    text = unpadded(screen(), pair(screen())[0])
    upper, _ = pair(text)
    holds(once(text, upper, PASTED + "\n" + upper, "the upper status row"),
          "a pasted-content row above the wrapped status rows")


def f2_typed_draft_holds():
    holds(once(screen(), PLACEHOLDER, "my draft", "the composer placeholder"), "a draft typed into that composer")


def g1_enter_after_the_paste():
    text = once(screen(), PLACEHOLDER, WAKE, "the composer placeholder")
    got = wake_gate.enter_hold_reason("codex", text, WAKE)
    check(got == "", "Enter must be allowed once the paste sits in that composer, got %s" % (got,))


CONTROLS = {"a1_capture_sha": a1_capture_sha, "b1_measured_screen_idle": b1_measured_screen_idle,
            "c1_unpainted_upper_row_holds": c1_unpainted_upper_row_holds,
            "c2_unpainted_lower_row_holds": c2_unpainted_lower_row_holds,
            "c3_unpainted_both_rows_holds": c3_unpainted_both_rows_holds,
            "c4_unpainted_field_join_holds": c4_unpainted_field_join_holds,
            "c5_unpainted_model_name_holds": c5_unpainted_model_name_holds,
            "c6_unpainted_usage_tail_holds": c6_unpainted_usage_tail_holds,
            "d1_earlier_split_holds": d1_earlier_split_holds,
            "d2_field_not_at_break_holds": d2_field_not_at_break_holds,
            "d3_longer_prefix_word_holds": d3_longer_prefix_word_holds,
            "e1_row_between_the_two_holds": e1_row_between_the_two_holds,
            "e2_extra_painted_row_holds": e2_extra_painted_row_holds,
            "f1_pasted_row_above_holds": f1_pasted_row_above_holds,
            "f2_typed_draft_holds": f2_typed_draft_holds,
            "g1_enter_after_the_paste": g1_enter_after_the_paste}

if len(sys.argv) != 2 or sys.argv[1] not in CONTROLS:
    print("  detail: unknown control %s" % (sys.argv[1:],))
    sys.exit(1)
try:
    CONTROLS[sys.argv[1]]()
except Exception as exc:  # noqa: BLE001 - a driver crash is a failed control, never a missing verdict
    print("  detail: %s: %s" % (type(exc).__name__, exc))
    sys.exit(1)
finish()
DRIVER_EOF

PASS_N=0
FAIL_N=0
for c in a1_capture_sha b1_measured_screen_idle c1_unpainted_upper_row_holds c2_unpainted_lower_row_holds \
         c3_unpainted_both_rows_holds c4_unpainted_field_join_holds c5_unpainted_model_name_holds \
         c6_unpainted_usage_tail_holds d1_earlier_split_holds \
         d2_field_not_at_break_holds d3_longer_prefix_word_holds e1_row_between_the_two_holds \
         e2_extra_painted_row_holds \
         f1_pasted_row_above_holds f2_typed_draft_holds g1_enter_after_the_paste; do
  python3 "$DRIVER" "$c"
  if [ $? -eq 0 ]; then
    PASS_N=$((PASS_N + 1))
    echo "PASS $c"
  else
    FAIL_N=$((FAIL_N + 1))
    echo "FAIL $c"
  fi
done

# H1 reads the committed suite: the one-row status field, Codex 0.169.0's measured 87-column wrap (ad-44nu), the typed
# and pasted draft cases and the inject path. Its own output goes to a log so this seed prints one line per control.
python3 "$SEED_REPO/tests/test_wake_gate.py" > "$SUITE_LOG" 2>&1
if [ $? -eq 0 ]; then
  PASS_N=$((PASS_N + 1))
  echo "PASS h1_committed_suite_reader"
else
  FAIL_N=$((FAIL_N + 1))
  echo "FAIL h1_committed_suite_reader"
  tail -n 30 "$SUITE_LOG" | sed 's/^/  detail: /'
fi

echo "TOTAL $((PASS_N + FAIL_N)) PASS $PASS_N FAIL $FAIL_N"
[ "$FAIL_N" -eq 0 ] || exit 1
