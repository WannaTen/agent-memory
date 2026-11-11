import http.client
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="amh-test-"))
os.environ["AMH_DATA"] = str(TMP / "data")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import adapters  # noqa: E402
import app  # noqa: E402
import store  # noqa: E402

TRIM = dict(adapters.TRIM_DEFAULT)


def jl(*records):
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def claude(type_, content, **extra):
    return {"type": type_, "timestamp": "2026-10-30T01:00:00Z", "cwd": "/w/proj", "message": {"role": type_, "content": content}, **extra}


class Base(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(store.DATA, ignore_errors=True)
        self.src = TMP / self.id().rsplit(".", 1)[1]
        shutil.rmtree(self.src, ignore_errors=True)
        self.src.mkdir(parents=True)

    def use_sources(self, **sources):
        store.save_config({"sources": sources, "summarize_since_days": 0})

    def events(self, session_like="%"):
        c = store.conn()
        try:
            return [tuple(r) for r in c.execute("SELECT kind, role, body FROM events WHERE session_id LIKE ? ORDER BY session_id, seq, sub", (session_like,))]
        finally:
            c.close()


class TrimTest(unittest.TestCase):
    def test_redaction(self):
        s = adapters.redact('{"token": "abc123"} password: hunter2 Authorization: Bearer abcdefghijk K=sk-AAAAAAAAAAAAAAAAAAAA input_tokens: 5')
        self.assertNotIn("abc123", s)
        self.assertNotIn("hunter2", s)
        self.assertNotIn("abcdefghijk", s)
        self.assertNotIn("sk-AAAA", s)
        self.assertIn("input_tokens: 5", s)

    def test_claude_records(self):
        records = [
            claude("user", "<system-reminder>be nice</system-reminder>修一下登录 bug"),
            claude("assistant", [{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "好的"}]),
            claude("assistant", [{"type": "tool_use", "name": "Bash", "input": {"command": "npm test", "description": "run tests"}}]),
            claude("user", [{"type": "tool_result", "content": "x" * 5000, "is_error": False}]),
            claude("user", [{"type": "tool_result", "content": "npm: not found", "is_error": True}]),
            claude("user", "<local-command-caveat>Caveat</local-command-caveat>", isMeta=True),
            claude("user", "<command-name>/compact</command-name>"),
            claude("assistant", [{"type": "text", "text": "subagent work"}], isSidechain=True),
            {"type": "api-request", "timestamp": "2026-10-30T01:00:00Z"},
            {"type": "attachment", "timestamp": "2026-10-30T01:00:01Z",  # typed while the agent was working
             "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": [{"type": "text", "text": "顺便把文档也改了"}]}},
            {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "task-notification", "prompt": "<task-notification>done"}},
            {"type": "attachment", "attachment": {"type": "date", "date": "2026-10-30"}},
        ]
        out = []
        for r in records:
            out += adapters.parse_record("claude", r, {}, TRIM)[1]
        self.assertEqual(out, [
            ("message", "user", "修一下登录 bug"),
            ("message", "assistant", "好的"),
            ("tool_call", "assistant", "Bash: npm test · run tests"),
            ("tool_error", "tool", "npm: not found"),
            ("message", "user", "顺便把文档也改了"),
        ])

    def test_codex_records(self):
        state = {}
        records = [
            {"type": "session_meta", "payload": {"cwd": "/w/app", "source": "cli"}},
            {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "rules"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions\n..."}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "加个导出功能"}]}},
            {"type": "response_item", "payload": {"type": "reasoning", "encrypted_content": "gAAA"}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "shell", "arguments": json.dumps({"command": ["ls", "-la"]})}},
            {"type": "response_item", "payload": {"type": "function_call_output", "output": "lots of output"}},
            {"type": "event_msg", "payload": {"type": "agent_message", "message": "dup"}},
        ]
        out, meta = [], {}
        for r in records:
            m, events, _ = adapters.parse_record("codex", r, state, TRIM)
            meta.update(m)
            out += events
        self.assertEqual(meta, {"cwd": "/w/app"})
        self.assertEqual([e[:2] for e in out], [("message", "user"), ("tool_call", "assistant")])
        self.assertTrue(out[1][2].startswith("shell: "))

        state = {}
        adapters.parse_record("codex", {"type": "session_meta", "payload": {"source": {"subagent": {"other": "guardian"}}}}, state, TRIM)
        self.assertEqual(state["skip"], "codex subagent")

    def test_tool_calls_can_be_dropped(self):
        trim = {**TRIM, "tool_call_chars": 0, "tool_error_chars": 0}
        rec = claude("assistant", [{"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}, {"type": "text", "text": "看完了"}])
        self.assertEqual(adapters.parse_record("claude", rec, {}, trim)[1], [("message", "assistant", "看完了")])

    def test_timestamps_normalised(self):
        self.assertEqual(adapters.norm_ts(1793350800), "2026-10-30T09:00:00.000Z")
        self.assertEqual(adapters.norm_ts("1793350800000"), "2026-10-30T09:00:00.000Z")
        self.assertEqual(adapters.norm_ts("2026-10-30T17:00:00+08:00"), "2026-10-30T09:00:00.000Z")


class ScanTest(Base):
    def test_unchanged_sources_skip_content_scan(self):
        f = self.src / "s.jsonl"
        f.write_text(jl(claude("user", "hello")))
        self.use_sources(claude={"kind": "claude", "enabled": True, "path": str(self.src)})
        self.assertFalse(store.scan()["unchanged"])
        with patch.object(store, "scan_source", wraps=store.scan_source) as reader:
            self.assertTrue(store.scan()["unchanged"])
            reader.assert_not_called()
            f.write_text(jl(claude("user", "changed")))
            self.assertFalse(store.scan()["unchanged"])
            self.assertEqual(reader.call_count, 1)
            self.assertFalse(store.scan(reindex=True)["unchanged"])
            self.assertEqual(reader.call_count, 2)
        store.update_config({"trim": {"message_chars": 250}})
        self.assertFalse(store.scan()["unchanged"])


    def test_incremental_jsonl(self):
        f = self.src / "proj" / "s1.jsonl"
        f.parent.mkdir()
        f.write_text(jl(claude("user", "第一句"), claude("assistant", [{"type": "text", "text": "回复一"}])))
        self.use_sources(claude={"kind": "claude", "enabled": True, "path": str(self.src)})
        self.assertEqual(store.scan()["events"], 2)
        self.assertEqual(store.scan()["files"], 0)  # unchanged file is not re-read

        with f.open("a") as fh:  # one complete record plus one still being written
            fh.write(jl(claude("user", "第二句")) + '{"type": "user", "mess')
        self.assertEqual(store.scan()["events"], 1)
        with f.open("a") as fh:
            fh.write('age": {"role": "user", "content": "第三句"}}\n')
        self.assertEqual(store.scan()["events"], 1)
        self.assertEqual([e[2] for e in self.events()], ["第一句", "回复一", "第二句", "第三句"])

        c = store.conn()
        s = c.execute("SELECT * FROM sessions").fetchone()
        self.assertEqual((s["id"], s["project"], s["title"], s["event_count"]), ("claude:proj/s1", "proj", "第一句", 4))
        c.close()

        f.write_text(jl(claude("user", "重写后")))  # truncated / rewritten file is rebuilt
        store.scan()
        self.assertEqual([e[2] for e in self.events()], ["重写后"])

    def test_memory_agent_sessions_are_skipped(self):
        (self.src / "a.jsonl").write_text(jl(claude("user", adapters.MEMORY_AGENT_MARK + "\n你是工作记忆整理 agent")))
        rec = claude("user", "hello")
        rec["cwd"] = str(store.AGENT_WORKDIR)
        (self.src / "b.jsonl").write_text(jl(rec))
        (self.src / "c.jsonl").write_text(jl(claude("user", "real work")))
        self.use_sources(claude={"kind": "claude", "enabled": True, "path": str(self.src)})
        self.assertEqual(store.scan()["skipped"], 2)
        self.assertEqual([e[2] for e in self.events()], ["real work"])

    def test_generic_json_file(self):
        (self.src / "chat.json").write_text(json.dumps({"title": "导出", "cwd": "/w/x", "messages": [
            {"role": "human", "text": "问题"}, {"role": "tool", "content": "noise"}, {"role": "ai", "text": "答案"}]}, indent=2))
        self.use_sources(mine={"kind": "json", "enabled": True, "path": str(self.src), "map": {"content": "text"}})
        store.scan()
        self.assertEqual(self.events(), [("message", "user", "问题"), ("message", "assistant", "答案")])

    def test_command_source_picks_up_new_output(self):
        out = self.src / "out.txt"
        cmd = f"cat {out}"
        self.use_sources(cmd={"kind": "command", "enabled": True, "command": cmd})
        out.write_text("first run")
        store.scan()
        store.scan()
        out.write_text("second run")
        store.scan()
        self.assertEqual([e[2] for e in self.events()], ["first run", "second run"])

    def test_command_source_jsonl_sessions(self):
        out = self.src / "out.jsonl"
        out.write_text(jl({"session_id": "a", "role": "user", "content": "x"}, {"session_id": "b", "role": "assistant", "content": "y"}))
        self.use_sources(cmd={"kind": "command", "enabled": True, "command": f"cat {out}"})
        store.scan()
        self.assertEqual(self.events("cmd:a"), [("message", "user", "x")])
        self.assertEqual(self.events("cmd:b"), [("message", "assistant", "y")])

    def test_devin_sqlite(self):
        db = self.src / "sessions.db"
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE sessions(id, title)")
        c.execute("CREATE TABLE message_nodes(session_id, node_id, chat_message, created_at)")
        c.execute("INSERT INTO sessions VALUES('s', '调试')")
        c.execute("INSERT INTO message_nodes VALUES('s', 'n1', ?, '2026-10-30T01:00:00Z')", (json.dumps({"role": "user", "content": "hello"}),))
        c.commit()
        c.close()
        self.use_sources(devin={"kind": "devin", "enabled": True, "path": str(db)})
        self.assertEqual(store.scan()["errors"], [])
        self.assertEqual(self.events(), [("message", "user", "hello")])

    def test_missing_path_is_reported(self):
        self.use_sources(x={"kind": "jsonl", "enabled": True, "path": ""})
        self.assertIn("x: 未配置 path", store.scan()["errors"])


class ConfigTest(Base):
    def test_sources_can_be_deleted_and_values_validated(self):
        store.config()
        cfg = store.update_config({"sources": {"devin": None}, "scan_interval_minutes": None, "trim": {"tool_call_chars": "0"}})
        self.assertNotIn("devin", cfg["sources"])
        self.assertNotIn("devin", store.config()["sources"])
        self.assertEqual(cfg["scan_interval_minutes"], 15)
        self.assertEqual(cfg["trim"]["tool_call_chars"], 0)


class RequestGuardTest(Base):
    @classmethod
    def setUpClass(cls):
        cls.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers.setdefault("Host", f"127.0.0.1:{self.port}")
        c.request(method, path, body=body, headers={k.replace("_", "-"): v for k, v in headers.items()})
        status = c.getresponse().status
        c.close()
        return status

    def test_cross_site_writes_are_refused(self):
        evil = '{"memory_agent_command": "touch /tmp/pwned"}'
        self.assertEqual(self.request("POST", "/api/config", evil, Content_Type="text/plain", Origin="https://evil.example"), 403)
        self.assertEqual(self.request("POST", "/api/config", evil, Content_Type="application/json", Origin="https://evil.example"), 403)
        self.assertEqual(self.request("POST", "/api/run", Origin="null"), 403)
        self.assertEqual(store.config()["memory_agent_command"], "")

    def test_rebound_host_is_refused(self):
        self.assertEqual(self.request("GET", "/api/sessions", Host="attacker.example:8765"), 403)

    def test_ui_and_scripts_are_allowed(self):
        self.assertEqual(self.request("GET", "/api/status"), 200)
        self.assertEqual(self.request("GET", "/api/status", Host=f"localhost:{self.port}"), 200)
        same = f"http://127.0.0.1:{self.port}"
        self.assertEqual(self.request("POST", "/api/config", "{}", Content_Type="application/json", Origin=same), 200)
        self.assertEqual(self.request("POST", "/api/config", "{}", Content_Type="application/json; charset=utf-8"), 200)  # curl, no Origin

    def test_configured_hosts(self):
        app.EXTRA_HOSTS.add(".ts.net")
        try:
            self.assertEqual(self.request("GET", "/api/status", Host="mac.tail1.ts.net"), 200)
            self.assertEqual(self.request("POST", "/api/config", "{}", Content_Type="application/json", Origin="https://mac.tail1.ts.net"), 200)
        finally:
            app.EXTRA_HOSTS.discard(".ts.net")


if __name__ == "__main__":
    unittest.main()
