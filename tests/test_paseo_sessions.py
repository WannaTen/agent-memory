import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import paseo_sessions


class PaseoSessionsTest(unittest.TestCase):
    def test_provider_and_native_session_keys(self):
        uuid = "01a13b63-5bc7-7633-bb9e-a63b4a03c41c"
        for provider, native in (("claude", "-workspace/" + uuid), ("droid", "-workspace/" + uuid),
                                 ("codex", "2026/10/14/rollout-2026-10-14T10-08-54-" + uuid),
                                 ("codex", uuid)):
            self.assertEqual(paseo_sessions.session_key(provider, provider + ":" + native), (provider, uuid))
        self.assertEqual(paseo_sessions.session_key("claude", "droid:" + uuid), ("", ""))
        self.assertEqual(paseo_sessions.session_key("claude", uuid), ("", ""))

    def test_optional_files_precise_matching_and_multiple_agents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "agents"
            self.assertEqual(paseo_sessions.agent_index(root), {})
            directory = root / "workspace"
            directory.mkdir(parents=True)
            for name, value in {
                "first": {"id": "first", "persistence": {"provider": "claude", "sessionId": "sid"}},
                "second": {"id": "second", "persistence": {"provider": "claude", "sessionId": "sid"}},
                "other": {"id": "other-provider", "persistence": {"provider": "droid", "sessionId": "sid"}},
                "missing": {"id": "no-session", "persistence": {}},
                "list": [], "null": None, "bad-persistence": {"persistence": []},
                "bad-id": {"id": 123, "persistence": {"provider": "claude", "sessionId": "sid"}},
            }.items():
                (directory / (name + ".json")).write_text(json.dumps(value))
            (directory / "broken.json").write_text("{")
            (directory / "encoding.json").write_bytes(b"\xff")
            # Files outside agents/*/*.json (including credentials) must never be read.
            forbidden = [Path(tmp) / "local-credential", Path(tmp) / "daemon-keypair.json", root / "stray.json"]
            for path in forbidden:
                path.write_text("not agent data")
            (directory / "symlink.json").symlink_to(forbidden[1])
            original = Path.read_text
            def guarded(path, *args, **kwargs):
                self.assertNotIn(path, forbidden)
                self.assertFalse(path.is_symlink())
                if path.name == "second.json":
                    raise PermissionError("unreadable agent")
                return original(path, *args, **kwargs)
            with patch.object(Path, "read_text", guarded):
                index = paseo_sessions.agent_index(root)
            self.assertEqual(paseo_sessions.agent_lines(index, "claude", "claude:folder/sid"), ["Paseo agent first"])
            index = paseo_sessions.agent_index(root)
            self.assertEqual(index[("claude", "sid")], ["Paseo agent first", "Paseo agent second"])
            self.assertEqual(index[("droid", "sid")], ["Paseo agent other-provider"])
            self.assertEqual(paseo_sessions.agent_lines(index, "claude", "claude:other-sid"), [])
            with patch.object(Path, "glob", side_effect=PermissionError):
                self.assertEqual(paseo_sessions.agent_index(root), {})
