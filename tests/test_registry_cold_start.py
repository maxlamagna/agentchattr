"""The persisted registry matches the server's state from startup (ad-ctso, Max #10406).

At startup the server loads every persisted instance as reclaimable and nobody as live
(`_load_instances`), but before this fix it left `registry.json` as the previous server
wrote it until the first mutation. A launcher that reads the file's `instances` to decide
whether a name is held (local/start-agents.sh `is_live`) therefore saw the wrappers of the
previous server as live after a cold start, waited 25 s and gave up (record:
docs/superpowers/plans/2026-11-09-ad-e5gz-identity/2026-11-17-start-all-cold-start.md in
ai-dotfiles). Every fixture here is written by the registry itself (`register`), never typed.
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from registry import RuntimeRegistry

BASES = {
    "claude": {"label": "Claude", "color": "#ff6a00"},
    "codex": {"label": "Codex", "color": "#00B67D"},
}


class ColdStartPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = Path(self.tmp) / "registry.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _server(self):
        reg = RuntimeRegistry(data_dir=self.tmp)   # a server process starting on this data dir
        reg.seed(BASES)
        return reg

    def _file(self):
        return json.loads(self.path.read_text("utf-8"))

    def _previous_server_with_live_wrappers(self):
        """The state a reboot leaves: wrappers registered, then killed without deregistering."""
        reg = self._server()
        claude = reg.register("claude")
        codex = reg.register("codex")
        before = self._file()
        self.assertEqual(sorted(before["instances"]), ["claude", "codex"],
                         "fixture: the previous server persisted both wrappers as live")
        return claude, codex, before

    def test_cs1_startup_rewrites_live_instances_as_reclaimable(self):
        """CS1: right after a cold start the file lists nobody as live."""
        claude, codex, before = self._previous_server_with_live_wrappers()
        self._server()                                         # cold start, no call yet
        after = self._file()
        self.assertEqual(after.get("instances"), {},
                         "a cold-started server must not leave the previous wrappers listed as live")
        self.assertEqual(sorted(after.get("reclaimable", {})), ["claude", "codex"])

    def test_cs2_identities_and_tokens_survive_the_rewrite(self):
        """CS2: the rewrite moves records, it changes none of them (wake targets stay valid)."""
        claude, codex, before = self._previous_server_with_live_wrappers()
        self._server()
        after = self._file()
        for name in ("claude", "codex"):
            old = before["instances"][name]
            self.assertIn(name, after.get("reclaimable", {}), "%s is not reclaimable in the file" % name)
            new = after["reclaimable"][name]
            for key in ("identity_id", "token", "slot", "base", "epoch"):
                self.assertEqual(new.get(key), old.get(key), "%s.%s changed in the rewrite" % (name, key))

    def test_cs3_a_surviving_wrapper_reclaims_after_two_restarts(self):
        """CS3: the token is still recoverable after the rewritten file is loaded again."""
        claude, _, _ = self._previous_server_with_live_wrappers()
        self._server()                                         # cold start 1 rewrites
        reg3 = self._server()                                  # cold start 2 reads the rewrite
        got = reg3.resolve_token(claude["token"])
        self.assertIsNotNone(got, "a reclaimable token must survive the rewritten file")
        self.assertEqual(got["name"], "claude")
        self.assertEqual(got["identity_id"], claude["identity_id"])

    def test_cs4_fresh_start_after_rewrite_takes_its_own_name_once(self):
        """CS4: a fresh wrapper after the cold start gets 'claude', and exactly one is active."""
        self._previous_server_with_live_wrappers()
        reg2 = self._server()
        fresh = reg2.register("claude")
        self.assertEqual(fresh["name"], "claude")
        active = [n for n, d in reg2.get_all().items() if d["base"] == "claude" and d["state"] == "active"]
        self.assertEqual(active, ["claude"])
        self.assertEqual(sorted(self._file()["instances"]), ["claude"])

    def test_cs5_unreadable_file_is_left_untouched(self):
        """CS5: a file the server cannot parse is never overwritten at startup."""
        self.path.write_text("{not json", "utf-8")
        self._server()
        self.assertEqual(self.path.read_text("utf-8"), "{not json")

    def test_cs6_no_file_creates_none_at_startup(self):
        """CS6: a data dir with no registry gets none until something registers."""
        self._server()
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
