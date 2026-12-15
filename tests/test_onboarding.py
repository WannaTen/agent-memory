import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from tests._sandbox import reset_data
import agent
import model_api
import onboarding
import pipeline
import store


class MockChat(BaseHTTPRequestHandler):
    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, payload))
        quote = "start each lesson with a question"
        if len(self.server.calls) == 1:
            output = {"ok": True}
        elif len(self.server.calls) == 2:
            output = {"digests": [{"session": "S1", "digest": quote}, {"session": "S2", "digest": quote}]}
        else:
            output = {"ops": [{"op": "add", "title": "astronomy", "content": quote, "kind": "user",
                               "scope": "global", "evidence": [{"input": "D1", "quote": quote}]}]}
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"choices": [{"message": {"content": json.dumps(output)}}]}).encode())

    def log_message(self, *args):
        pass


class OnboardingTest(unittest.TestCase):
    def setUp(self):
        reset_data()

    def test_api_demo_is_disposable(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockChat)
        server.calls = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        cfg = store.update_config({"model_provider": "api", "api_model": "test-model",
                                   "memory_rules": "private-rule", "memory_agent_command": "never-run"})
        with patch.dict(os.environ, AMH_API_BASE=f"http://127.0.0.1:{server.server_port}/v1", AMH_API_KEY=""):
            self.assertTrue(onboarding.try_model(cfg)["ok"])
            result = onboarding.try_model(cfg, demo=True)
        self.assertEqual(result["events"], 6)
        self.assertEqual(result["digests"], 2)
        self.assertIn("astronomy", result["text"])
        self.assertTrue(result["ids"])
        self.assertFalse(store.DB.exists())
        self.assertEqual(len(server.calls), 3)
        for path, body in server.calls:
            self.assertEqual(path, "/v1/chat/completions")
            self.assertEqual(body["model"], "test-model")
            self.assertNotIn("private-rule", str(body))

    def test_api_rejects_plaintext_key(self):
        with patch.dict(os.environ, AMH_API_BASE="http://localhost:1234/v1", AMH_API_KEY="secret"):
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                agent.run_agent(model_api.ChatModel("local"), "test", 5)

    def test_model_test_identifies_failing_stage_and_hides_process_output(self):
        cfg = store.update_config({"memory_agent_command": "mem", "digest_agent_command": "digest"})
        for replies, stage in (([RuntimeError("secret")], "长期记忆模型"),
                               ([{"ok": True}, ValueError("secret")], "会话摘要模型")):
            with patch.object(onboarding, "run_agent", side_effect=replies) as run:
                with self.assertRaisesRegex(ValueError, stage) as err:
                    onboarding.try_model(cfg)
                self.assertNotIn("secret", str(err.exception))
                self.assertEqual([c.args[0] for c in run.call_args_list], ["mem", "digest"][:len(replies)])
        with patch.object(onboarding, "run_agent", return_value={"ok": True}) as run:
            onboarding.try_model({**cfg, "digest_agent_command": ""})
            run.assert_called_once()

    def test_rules_and_reset(self):
        cfg = store.update_config({"memory_rules": "shared", "source_rules": {"tutor": "lesson"}})
        self.assertIn("shared", pipeline.stage_prompt(cfg, "review", "contract"))
        self.assertIn("lesson", pipeline.source_rule(cfg, "tutor"))
        self.assertEqual(pipeline.source_rule(cfg, "research"), "")
        with self.assertRaises(ValueError):
            store.update_config({"source_rules": ["invalid"]})
        cfg = store.update_config({"memory_rules": "", "source_rules": {}})
        self.assertEqual(pipeline.stage_prompt(cfg, "review", "contract"), "contract")
