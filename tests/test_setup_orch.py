import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".apm/skills/orch/scripts"))
import setup_orch as setup


class SetupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "user/config.toml"
        self.defaults = setup.orch.DEFAULTS.read_bytes()

    def test_discovery_works_without_parent_and_checks_extra_names(self):
        (self.root / "programs.json").write_text('{"programs":{"alternate":{"run":["custom"]}}}')
        with patch.dict(os.environ, {"HERDR_APP_HOME": str(self.root)}, clear=True), patch.object(
            setup.orch, "probe_commands", side_effect=lambda names: {n: n == "custom" for n in names}
        ):
            result = setup.inspect(self.path, ["extra"])
        self.assertEqual(result["revision"], "new")
        self.assertEqual(result["commands_in_core"], {"codex": False, "claude": False, "extra": False, "custom": True})
        self.assertFalse(self.path.exists())

    def test_save_create_update_and_detect_stale_answer(self):
        with patch.object(setup.orch, "probe_commands", side_effect=lambda names: dict.fromkeys(names, True)):
            result = setup.save(self.path, "new", self.defaults)
            self.assertEqual(result["routes"]["ops"], "codex")
            rev = setup.revision(self.path)
            new = self.defaults.replace(b'executor = "codex"', b'executor = "claude"')
            self.assertEqual(setup.save(self.path, rev, new)["routes"]["ops"], "claude")
            with self.assertRaisesRegex(ValueError, "changed"):
                setup.save(self.path, rev, self.defaults)
            self.assertEqual(self.path.read_bytes(), new)

    def test_reject_invalid_or_unavailable_without_changing_original(self):
        self.path.parent.mkdir()
        self.path.write_bytes(self.defaults)
        rev = setup.revision(self.path)
        with patch.object(setup.orch, "probe_commands", return_value={"codex": False}):
            for bad in (b"bad toml", self.defaults):
                with self.assertRaises(ValueError):
                    setup.save(self.path, rev, bad)
                self.assertEqual(self.path.read_bytes(), self.defaults)
