"""A wrapper must not take "tmux could not be run" for "the session ended" (ad-siv9, Max #11327).

2026-12-11 15:40:02Z: a Homebrew upgrade replaced the tmux binary. For a moment `tmux has-session` could not be
started, the FileNotFoundError escaped the detached wait, and both Claude wrappers died while their sessions lived.
A tmux that cannot be run to an answer is an unknown state: keep watching. tmux's own answer that the session is
gone still ends the wait, so a real session end is recovered as before. Private tmux server only.
"""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wrapper_unix

NAME = "agentchattr-su-claude"
AGENT = "agentchattr-su-codex"


@unittest.skipIf(sys.platform == "win32", "tmux is unix-only")
@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class SessionUnknownTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="su.", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        saved = {k: os.environ.get(k) for k in ("TMUX", "TMUX_PANE", "TMUX_TMPDIR", "PATH")}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in saved.items()])
        self.real_path = os.environ["PATH"]
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        os.environ["TMUX_TMPDIR"] = self.base
        r = subprocess.run(["tmux", "new-session", "-d", "-s", NAME, "sleep 120"], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.addCleanup(self._kill_server)
        sock = subprocess.run(["tmux", "display-message", "-p", "-t", f"={NAME}:", "#{socket_path}"],
                              capture_output=True, text=True).stdout.strip()
        self.assertTrue(os.path.realpath(sock).startswith(os.path.realpath(self.base)), sock)

    def _kill_server(self):
        os.environ["PATH"] = self.real_path
        subprocess.run(["tmux", "kill-server"], capture_output=True)

    def _hide_tmux(self):
        """PATH with no tmux on it: starting tmux fails, as it did while Homebrew replaced the binary."""
        empty = os.path.join(self.base, "no-tmux")
        os.makedirs(empty, exist_ok=True)
        os.environ["PATH"] = empty

    def _fake_tmux(self, body, mode=0o755):
        folder = os.path.join(self.base, "fake")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "tmux")
        with open(path, "w") as handle:
            handle.write("#!/bin/sh\n" + body)
        os.chmod(path, mode)
        os.environ["PATH"] = folder

    def _kill_session(self, name):
        r = subprocess.run(["tmux", "kill-session", "-t", f"={name}"], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_positive_control_a_hidden_tmux_really_cannot_be_started(self):
        self._hide_tmux()
        with self.assertRaises(FileNotFoundError):
            subprocess.run(["tmux", "has-session", "-t", f"={NAME}"], capture_output=True)

    def test_a_tmux_that_cannot_be_started_is_unknown_not_gone(self):
        self._hide_tmux()
        self.assertEqual(wrapper_unix._session_state(NAME), "unknown")
        self.assertTrue(wrapper_unix._session_exists(NAME))

    def test_a_tmux_that_may_not_be_executed_is_unknown(self):
        self._fake_tmux("exit 0\n", mode=0o644)
        with self.assertRaises(PermissionError):  # positive control: this is the failure being simulated
            subprocess.run(["tmux", "has-session", "-t", f"={NAME}"], capture_output=True)
        self.assertEqual(wrapper_unix._session_state(NAME), "unknown")
        self.assertTrue(wrapper_unix._session_exists(NAME))

    def test_a_tmux_killed_before_it_answers_is_unknown(self):
        self._fake_tmux("kill -KILL $$\n")
        control = subprocess.run(["tmux", "has-session", "-t", f"={NAME}"], capture_output=True)
        self.assertEqual(control.returncode, -9)  # positive control
        self.assertEqual(wrapper_unix._session_state(NAME), "unknown")
        self.assertTrue(wrapper_unix._session_exists(NAME))

    def test_alive_and_gone_are_tmuxs_own_answers(self):
        self.assertEqual(wrapper_unix._session_state(NAME), "alive")
        self.assertTrue(wrapper_unix._session_exists(NAME))
        subprocess.run(["tmux", "new-session", "-d", "-s", AGENT, "sleep 120"], capture_output=True)
        self._kill_session(NAME)  # the server lives on with the other session
        self.assertEqual(wrapper_unix._session_state(NAME), "gone")
        self.assertFalse(wrapper_unix._session_exists(NAME))

    def test_no_tmux_server_at_all_is_gone(self):
        subprocess.run(["tmux", "kill-server"], capture_output=True)
        self.assertEqual(wrapper_unix._session_state(NAME), "gone")
        self.assertFalse(wrapper_unix._session_exists(NAME))

    def test_the_wait_says_each_change_once_and_ends_only_on_gone(self):
        states = iter(["alive", "unknown", "unknown", "alive", "unknown", "gone"])
        out = io.StringIO()
        with mock.patch.object(wrapper_unix, "_session_state", lambda name: next(states)), \
                contextlib.redirect_stdout(out):
            wrapper_unix._wait_session_gone(NAME, poll_s=0)
        lines = [line.strip() for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 3, lines)
        self.assertIn("unknown", lines[0])
        self.assertIn("again", lines[1])
        self.assertIn("unknown", lines[2])
        self.assertEqual(list(states), [])  # it read up to the "gone" and no further

    def test_a_detached_wrapper_outlives_a_missing_tmux_and_still_ends_with_its_session(self):
        """The real run_agent on a real session: today's failure, then a genuine session end."""
        real_run = subprocess.run

        def run(argv, *args, **kwargs):
            if argv[:2] == ["tmux", "attach-session"]:  # under launchd there is no terminal to attach
                return subprocess.CompletedProcess(argv, 1)
            return real_run(argv, *args, **kwargs)

        failure = []

        def wrapper():
            try:
                wrapper_unix.run_agent("sleep", ["120"], self.base, os.environ.copy(), None, "codex", True,
                                       lambda inject_fn: None, session_name=AGENT, provider="codex")
            except BaseException as exc:  # noqa: BLE001 - the test reports whatever ended the wrapper
                failure.append(exc)

        with mock.patch.object(wrapper_unix.subprocess, "run", run), contextlib.redirect_stdout(io.StringIO()) as out:
            thread = threading.Thread(target=wrapper, daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            while "Detached" not in out.getvalue() and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertIn("Detached", out.getvalue())
            self._hide_tmux()
            time.sleep(2.5)  # longer than two of the wrapper's one-second looks
            os.environ["PATH"] = self.real_path
            self.assertEqual(failure, [])
            self.assertTrue(thread.is_alive(), "the wrapper ended while tmux could not be run")
            self.assertEqual(real_run(["tmux", "has-session", "-t", f"={AGENT}"], capture_output=True).returncode, 0)
            time.sleep(1.5)
            self.assertTrue(thread.is_alive(), "the wrapper ended although its session is alive")
            self._kill_session(AGENT)
            thread.join(10)
            self.assertFalse(thread.is_alive(), "the wrapper did not end with its session")
        self.assertEqual(failure, [])
        self.assertIn("unknown", out.getvalue())


if __name__ == "__main__":
    unittest.main()
