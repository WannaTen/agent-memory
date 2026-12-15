"""Model selection is explicit and independent of the clients installing hooks."""
import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests._sandbox import reset_data
import app
import model_api
import model_setup
import onboarding
import store


class SetupTest(unittest.TestCase):
    def setUp(self):
        reset_data()
        self.cfg = store.config()
        self.bin = tempfile.TemporaryDirectory()
        self.addCleanup(self.bin.cleanup)
        self.env = patch.dict(os.environ, PATH=self.bin.name, AMH_API_KEY="secret-key", AMH_API_BASE="https://private.test/v1")
        self.env.start()
        self.addCleanup(self.env.stop)

    def expose(self, *names):
        for name in names:
            exe = Path(self.bin.name) / name
            exe.write_text("#!/bin/sh\nexit 17\n")
            exe.chmod(0o700)

    def test_discovery_does_not_run_programs_read_credentials_or_leak_commands(self):
        self.expose("codex", "droid")
        (Path(self.bin.name) / "claude").touch()
        cfg = {**self.cfg, "memory_agent_command": "/private/run --apikey secret-key"}
        with patch("subprocess.run", side_effect=AssertionError("must not start CLI")):
            info = model_setup.options(cfg)
        self.assertEqual(info["available_agents"], ["codex", "droid"])
        self.assertEqual(info["memory_agent"], "custom")
        self.assertTrue(info["api_base_set"])
        for value in ("secret-key", "/private/", "private.test", self.bin.name):
            self.assertNotIn(value, json.dumps(info))

    def test_round_trip_all_presets_and_defaults(self):
        self.expose("codex", "claude", "droid")
        for agent in model_setup.PRESETS:
            for model in ("", "provider/example-v2"):
                choice = {"agent": agent, "model": model}
                cmd = model_setup.stage_value(choice, "cli")
                self.assertEqual(model_setup.describe(cmd), choice)
                argv = shlex.split(cmd)
                self.assertEqual(argv[0], agent)
                self.assertEqual(("-m" if agent == "droid" else "--model") in argv, bool(model))
                if agent == "codex":
                    self.assertEqual(argv[-1], "-")
                    self.assertIn("--ephemeral", argv)
                if agent == "claude":
                    self.assertEqual(argv[argv.index("--tools") + 1], "")
                if agent == "droid":
                    self.assertIn("/dev/stdin", argv)

    def test_no_selection_and_missing_program_cannot_save(self):
        self.assertEqual(model_setup.options(self.cfg)["available_agents"], [])
        with self.assertRaisesRegex(ValueError, "PATH"):
            model_setup.settings(self.cfg, {"provider": "cli", "memory": {"agent": "codex", "model": ""}})
        self.expose("codex")
        for invalid in [None, {}, {"agent": "other", "model": ""}, {"agent": "codex"}, {"agent": "codex", "model": "--help"},
                        {"agent": "codex", "model": "a --help"}, {"agent": "custom", "command": ""},
                        {"agent": "custom", "command": "''"}, {"agent": "custom", "command": "foo", "model": "ignored"}]:
            with self.assertRaises(ValueError):
                model_setup.settings(self.cfg, {"provider": "cli", "memory": invalid})
        with self.assertRaises(ValueError):
            model_setup.settings(self.cfg, {"provider": "api", "memory": {"model": ""}})
        with self.assertRaises(ValueError):
            model_setup.settings(self.cfg, {"provider": "api", "memory": {"agent": "codex", "model": "example"}})
        with self.assertRaises(ValueError):
            model_setup.settings(self.cfg, {"provider": "index", "auto_memory": True})
        self.assertEqual(store.config(), self.cfg)

    def test_custom_commands_are_preserved(self):
        for cmd in ["codex exec --profile user -", "wrapper --model 'two words'", "claude --other"]:
            self.assertEqual(model_setup.describe(cmd)["agent"], "custom")
            self.assertEqual(model_setup.stage_value({"agent": "custom", "command": cmd}, "cli"), cmd)

    def test_split_cli_then_shared_without_changing_sources_or_auto(self):
        self.expose("codex", "claude")
        body = {"provider": "cli", "memory": {"agent": "codex", "model": "organizer"},
                "digest": {"agent": "claude", "model": "summarizer"}}
        cfg = app.configure(model_setup.settings(self.cfg, body))
        self.assertEqual(shlex.split(model_api.target(cfg))[0], "codex")
        self.assertEqual(shlex.split(model_api.target(cfg, digest=True))[0], "claude")
        self.assertFalse(model_setup.options(cfg)["shared"])
        del body["digest"]
        shared = app.configure(model_setup.settings(cfg, body))
        self.assertEqual(model_api.target(shared), model_api.target(shared, digest=True))
        self.assertEqual(shared["sources"], self.cfg["sources"])
        self.assertFalse(shared["auto_memory"])

    def test_only_explicit_test_runs_both_selected_programs(self):
        self.expose("codex", "claude")
        for name in ("codex", "claude"):
            fake = Path(self.bin.name) / name
            fake.write_text("""#!/bin/sh
test -z "$AMH_API_KEY" && test "$AMH_RECALL" = off || exit 2
printf '%s\\n' "$@" >> "$0.log"
printf '{"ok": true}'
""")
        body = {"provider": "cli", "memory": {"agent": "codex", "model": "long-term"},
                "digest": {"agent": "claude", "model": "short"}}
        cfg = app.configure(model_setup.settings(self.cfg, body))
        info = model_setup.options(cfg)
        self.assertEqual((info["memory_agent"], info["digest_agent"]), ("codex", "claude"))
        self.assertEqual(list(Path(self.bin.name).glob("*.log")), [])
        self.assertTrue(onboarding.try_model(cfg)["ok"])
        for stage in ("memory", "digest"):
            name = body[stage]["agent"]
            args = (Path(self.bin.name) / (name + ".log")).read_text().splitlines()
            self.assertEqual(args.count("--model"), 1)
            self.assertEqual(args[args.index("--model") + 1], body[stage]["model"])

    def test_api_and_index_only(self):
        cfg = app.configure(model_setup.settings(self.cfg, {"provider": "api", "memory": {"model": "main"},
                                                            "digest": {"model": "quick"}}))
        self.assertEqual(model_api.target(cfg).name, "main")
        self.assertEqual(model_api.target(cfg, digest=True).name, "quick")
        local = app.configure(model_setup.settings(cfg, {"provider": "index"}))
        self.assertEqual(model_setup.options(local)["status"], "index")
        self.assertEqual(local["api_model"], "main")
        self.assertFalse(local["auto_memory"])
        active = model_setup.settings(local, {"provider": "api", "memory": {"model": "main"}})
        self.assertEqual(active["history_mode"], "new")
