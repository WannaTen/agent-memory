import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests._sandbox import reset_data

import adapters  # noqa: E402
import app  # noqa: E402
import memory as mem  # noqa: E402
import paseo_sessions  # noqa: E402
import pipeline  # noqa: E402
import quality
import recall  # noqa: E402
import store  # noqa: E402


def add(c, title, content, kind="user", scope="global", **fields):
    return mem.create_memory(c, "test", "add", None, kind=kind, scope=scope, title=title, content=content, **fields)


class RecallTest(unittest.TestCase):
    def setUp(self):
        reset_data()
        store.save_config({"sources": {}})
        self.cfg = store.config()
        self.c = store.conn()
        self.lang = add(self.c, "默认用中文交流", "用户明确要求用中文交流")
        self.proxy = add(self.c, "外网只能走代理", "容器只能经 127.0.0.1:18080 代理访问外网，其他出站全部丢弃", kind="environment")
        self.compact = add(self.c, "压缩要走普通客户端路径", "agent 间消息里发 /compact 只会当成文字，真正压缩要走普通客户端路径",
                           kind="practice", scope="project:paseo")
        self.other = add(self.c, "AIHOT 高峰费用异常曾由时钟偏快导致", "宿主时钟快了 71 秒，请求闸门提前放行", kind="history", scope="project:AIHOT")
        self.guess = add(self.c, "可能要换成 droid", "打算把摘要换成 droid 来跑", kind="works", scope="project:paseo", certainty="unconfirmed")

    def tearDown(self):
        self.c.close()

    def call(self, **req):
        return recall.call(self.c, self.cfg, req)

    def test_brief_has_this_project_and_global_memories_and_names_the_others(self):
        out = self.call(op="brief", project="paseo", session="s1")
        text = out["text"]
        self.assertTrue(text.startswith("<system-reminder>\n以下是 agent-memory-hub") and text.endswith("</system-reminder>"))
        self.assertIn("自动提取的记忆，可能有用", text)
        for mid in (self.lang, self.compact, self.guess):
            self.assertIn(mid[:8], text)
        # Not tagged yet: user and works memories count as always of use; a global environment one waits for a matching message.
        self.assertNotIn(self.proxy[:8], text)
        self.assertIn("另有 1 条只在特定场景用得上", text)
        self.assertNotIn(self.other[:8], text)
        self.assertIn("AIHOT 1 条", text)
        self.assertIn("〔未验证〕", text)
        self.assertLess(text.index("## 关于用户"), text.index("## 项目"))
        self.assertLess(text.index("## 项目"), text.index("## 用到时再展开"))  # this project's situational ones by title
        self.assertEqual(set(out["ids"]), {self.lang, self.guess})
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM recalls WHERE op='brief' AND session_id='s1'").fetchone()[0], 2)

    def test_brief_follows_when_a_memory_is_of_use(self):
        mem.update_memory(self.c, self.proxy, "test", "aliases", None, applies="每次")
        xhs = add(self.c, "浏览小红书时可直接收藏", "用户授权浏览小红书时直接收藏有意思的帖子", applies="浏览小红书时")
        rule = add(self.c, "研究助手核查引文", "研究助手核查论文引文时对照原文", kind="practice", scope="project:research",
                   applies="研究助手核查引文时")
        text = self.call(op="brief", project="paseo")["text"]
        self.assertIn("## 环境", text)
        self.assertIn(self.proxy[:8], text)
        self.assertNotIn(xhs[:8], text)
        self.assertNotIn(rule[:8], text)
        self.assertIn(rule[:8], self.call(op="brief", project="research")["text"])  # its own project still lists it by title
        out = self.call(op="prompt", project="paseo", session="x1", query="帮我浏览一下小红书上的帖子，有意思的收藏")
        self.assertEqual(out["ids"], [xhs])

    def test_prompts_sent_by_programs_get_no_memories(self):
        query = "paseo 的压缩怎么触发？我在消息里发 /compact 好像没用"
        for prefix in ('<paseo-system version="1" kind="agent-message">', "【定时醒来】 你是用户的常驻 agent。", "（这条是常驻插件自动发的）"):
            self.assertEqual(self.call(op="prompt", project="paseo", session="w1", query=prefix + query)["ids"], [])
        self.assertEqual(self.call(op="prompt", project="paseo", session="w1", query=query)["ids"], [self.compact])

    def test_brief_budget_moves_the_rest_to_titles_and_skips_stale(self):
        mem.update_memory(self.c, self.proxy, "test", "stale", None, status="stale")
        self.cfg["recall"]["brief_chars"] = 60
        out = self.call(op="brief", project="paseo")
        self.assertIn("## 用到时再展开", out["text"])
        self.assertEqual(len(out["ids"]), 1)
        self.assertNotIn(self.proxy[:8], out["text"])

    def test_brief_is_empty_when_off_or_for_the_pipelines_own_agent(self):
        self.assertEqual(self.call(op="brief", cwd=str(store.AGENT_WORKDIR / "x"))["text"], "")
        self.cfg["recall"]["enabled"] = False
        self.assertEqual(self.call(op="brief", project="paseo")["text"], "")
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM recalls").fetchone()[0], 0)

    def test_prompt_adds_matching_memories_once_per_context(self):
        prompt = "paseo 的压缩怎么触发？我在消息里发 /compact 好像没用"
        first = self.call(op="prompt", project="paseo", session="s1", query=prompt)
        self.assertEqual(first["ids"], [self.compact])
        self.assertTrue(first["text"].startswith("<system-reminder>\n以下是 agent-memory-hub"))
        self.assertEqual(self.call(op="prompt", project="paseo", session="s1", query=prompt)["ids"], [])
        self.assertEqual(self.call(op="prompt", project="paseo", session="s1", query="提交")["ids"], [])
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM recalls WHERE op='prompt'").fetchone()[0], 1)  # misses are not logged
        # A new brief (after /clear or compaction) starts a fresh context; what it shows is not repeated.
        brief = self.call(op="brief", project="paseo", session="s1")
        self.assertNotIn(self.compact, brief["ids"])  # title only, so the full answer is still needed
        self.assertEqual(self.call(op="prompt", project="paseo", session="s1", query=prompt)["ids"], [self.compact])
        self.c.execute("UPDATE memories SET pinned=1 WHERE id=?", (self.compact,))
        self.assertIn(self.compact, self.call(op="brief", project="paseo", session="s1")["ids"])
        self.assertEqual(self.call(op="prompt", project="paseo", session="s1", query=prompt)["ids"], [])
        self.assertEqual(self.call(op="prompt", project="paseo", session="s2", query=prompt)["ids"], [self.compact])
        # Other projects' memories are only found by searching.
        self.assertEqual(self.call(op="prompt", project="paseo", session="s3", query="AIHOT 高峰费用为什么异常")["ids"], [])

    def test_exact_alias_dedup_and_revision(self):
        self.c.execute("UPDATE memories SET aliases=? WHERE id=?", ('["Tailscale"]', self.proxy))
        req = dict(op="prompt", query="tailscale", session="one")
        self.call(op="show", ids=[self.proxy], session="one")
        self.assertFalse(self.call(**req)["ids"])
        self.c.execute("UPDATE recalls SET at='2020-01-01' WHERE session_id='one'")
        mem.user_action(self.c, self.proxy, "edit", content="更新后的代理")
        self.assertIn("更新后的代理", self.call(**req)["text"])
        add(self.c, "Tailscale", "同名")
        self.assertFalse(self.call(op="prompt", query="Tailscale", session="two")["ids"])

    def test_budgets_include_wrapper_and_ids(self):
        self.cfg["recall"].update(prompt_chars=320, brief_total_chars=350)
        mid = add(self.c, "Tailscale", "长" * 2000)
        prompt = self.call(op="prompt", query="Tailscale")
        self.assertLessEqual(len(prompt["text"]), 320)
        self.assertIn("amh show " + mid[:8], prompt["text"])
        self.assertTrue(prompt["text"].endswith("</system-reminder>"))
        brief = self.call(op="brief", project="paseo")
        self.assertLessEqual(len(brief["text"]), 350)
        self.assertTrue(all(i[:8] in brief["text"] for i in brief["ids"]))
        self.cfg["recall"].update(prompt_chars=0, brief_total_chars=0)
        self.assertEqual(self.call(op="prompt", query="Tailscale")["text"], "")
        self.assertEqual(self.call(op="brief")["text"], "")

    def test_compact_search_redaction_and_archived_show(self):
        body = "长" * 1000 + "Tailscale 设置"
        mid = add(self.c, "联网", body)
        req = dict(op="search", query="Tailscale password=example123")
        result = self.call(**req)
        self.assertIn("Tailscale 设置", result["text"])
        self.assertLess(len(result["text"]), 500)
        self.assertIn(body, self.call(**req, full=True)["text"])
        logs = self.c.execute("SELECT query FROM recalls WHERE memory_id=?", (mid,)).fetchall()
        self.assertTrue(logs and all("[REDACTED]" in r[0] and "example123" not in r[0] for r in logs))
        mem.user_action(self.c, mid, "archive")
        with self.assertRaises(KeyError):
            self.call(op="show", ids=[mid])

    def test_recall_query_count_does_not_grow_with_memories(self):
        for i in range(100):
            add(self.c, str(i), "测试", scope="project:elsewhere")
        queries = []
        self.c.set_trace_callback(queries.append)
        self.call(op="brief", preview=True, project="paseo")
        self.assertLessEqual(len(queries), 4)

    def test_quality_checks_history_project_and_pending_without_writes(self):
        self.c.execute("UPDATE memories SET also_projects=? WHERE id=?", ('["related"]', self.compact))
        self.c.execute("INSERT INTO proposals(memory_id,op) VALUES(?, 'revise')", (self.compact,))
        aliases, _ = pipeline.memory_context(self.c, self.cfg, ["global", "project:related"])
        self.assertIn(self.compact, aliases.values())
        before = self.c.total_changes
        cases = [
            {"op": "prompt", "project": "AIHOT", "query": "AIHOT 高峰费用异常", "avoid": [self.other[:8]]},
            {"op": "search", "query": "AIHOT 高峰费用异常", "want": [self.other[:8]]},
            {"op": "prompt", "project": "related", "query": "压缩要走普通客户端路径", "want": [self.compact[:8]], "contains": ["待审批"]},
        ]
        self.assertFalse(any(r["failed"] for r in quality.evaluate(self.c, self.cfg, cases)))
        self.assertEqual(self.c.total_changes, before)
        self.assertIn("待审批", self.call(op="show", ids=[self.compact])["text"])
        duplicate = add(self.c, "默认用中文交流", "用户明确要求用中文交流", scope="project:another")
        self.assertTrue(any({a, b} == {duplicate[:8], self.lang[:8]} for _, a, b in quality.duplicates(self.c)))

    def test_aliases_match_words_the_memory_never_uses(self):
        self.c.execute("UPDATE memories SET aliases=? WHERE id=?", ('["上下文满了", "compact"]', self.compact))
        out = self.call(op="prompt", project="paseo", session="a1", query="上下文满了怎么办")
        self.assertEqual(out["ids"], [self.compact])
        self.assertIn("别名：上下文满了、compact", self.call(op="show", ids=[self.compact])["text"])

    def test_search_covers_past_sessions(self):
        rows = [("claude:s1", "AIHOT", "排查高峰费用", "目标：查 AIHOT 高峰费用\n问题：宿主时钟快了 72 秒，请求提前放行\n结果：校时后加了五分钟余量"),
                ("claude:s2", "paseo", "压缩", "目标：调 paseo 压缩阈值\n结果：改成按 agent 类型配置"),
                ("claude:s3", "AIHOT", "部署", "目标：部署 AIHOT 到宿主")]
        for sid, project, title, body in rows:
            self.c.execute("INSERT INTO sessions(id, source, project, cwd, title) VALUES(?,?,?,?,?)", (sid, "claude", project, "/w/" + project, title))
            self.c.execute("INSERT INTO digests(session_id, project, from_seq, to_seq, ts_end, body, created_at) VALUES(?,?,0,9,'2026-10-29T00:00:00Z',?,'')",
                           (sid, project, body))
        text = self.call(op="search", query="高峰 费用 时钟")["text"]
        memories, sessions = text.split("\n\n以前的会话")
        self.assertIn(self.other[:8], memories)
        self.assertIn("‹s1›", sessions)
        self.assertIn("宿主时钟快了 72 秒", sessions)
        self.assertNotIn("‹s2›", sessions)
        self.assertNotIn("‹s3›", sessions)  # only "AIHOT" matches: one word of several is not enough
        only = self.call(op="search", query="高峰 费用 时钟", layers=["sessions"])
        self.assertEqual(only["ids"], [])
        self.assertNotIn("记忆\n", only["text"])
        self.assertNotIn("以前的会话", self.call(op="search", query="高峰 费用", layers=["memories"])["text"])
        shown = self.call(op="show", ids=["s1"])["text"]
        self.assertIn("‹s1› 会话摘要 · claude · 项目 AIHOT", shown)
        self.assertIn("校时后加了五分钟余量", shown)
        with self.assertRaises(KeyError):
            self.call(op="show", ids=["s99"])

    def test_search_show_and_flag(self):
        out = self.call(op="search", query="高峰 费用", project="paseo")
        self.assertEqual(out["ids"], [self.other])
        self.assertIn("project:AIHOT", out["text"])
        self.assertIn("没有找到", self.call(op="search", query="kubernetes")["text"])
        self.assertIn("可信度", self.call(op="show", ids=[self.compact[:8]])["text"])
        with self.assertRaises(KeyError):
            self.call(op="show", ids=["zz"])
        with self.assertRaises(ValueError):
            self.call(op="flag", ids=[self.compact[:8]], query=" ")
        self.call(op="flag", ids=[self.compact[:8]], query="现在 agent 消息里的 /compact 也能触发压缩", agent="claude")
        self.call(op="flag", ids=[self.lang[:8]], query="用户这次用英文", agent="claude")
        self.assertIn("待复查", self.call(op="brief", project="paseo")["text"])
        detail = mem.memory_detail(self.c, self.cfg, self.compact)
        self.assertEqual((detail["flags"], len(detail["reports"])), (1, 1))
        self.assertGreaterEqual(detail["recalled"], 1)  # show; titles in a brief are not counted

    def test_sessions_link_to_paseo_at_display_time(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(paseo_sessions.Path, "home", return_value=Path(tmp)):
            directory = Path(tmp) / ".paseo/agents/workspace"
            directory.mkdir(parents=True)
            sid = "droid:-workspace-example/native-session"
            self.c.execute("INSERT INTO sessions(id, source, title) VALUES(?, 'droid', '会话标题')", (sid,))
            digest = self.c.execute("INSERT INTO digests(session_id, body) VALUES(?, '测试 Paseo 映射')", (sid,)).lastrowid
            ref = f"s{digest}"
            path = directory / "agent.json"
            data = {"id": "paseo-id", "title": "Paseo 标题", "lastStatus": "idle",
                    "persistence": {"provider": "factory-droid", "sessionId": "native-session"}}
            path.write_text(json.dumps(data))
            for text in (self.call(op="search", query="Paseo", layers=["sessions"])["text"],
                         self.call(op="show", ids=[ref])["text"]):
                self.assertIn("Paseo agent paseo-id · 「Paseo 标题」 · 状态 idle", text)
            data.update(title="新标题", lastStatus="closed", archivedAt="2026-11-20")
            path.write_text(json.dumps(data))
            shown = self.call(op="show", ids=[ref])["text"]
            self.assertIn("「新标题」 · 状态 closed · 已归档", shown)
            self.assertNotIn("Paseo 标题", shown)
            path.unlink()
            for text in (self.call(op="search", query="Paseo", layers=["sessions"])["text"],
                         self.call(op="show", ids=[ref])["text"]):
                self.assertNotIn("Paseo agent", text)
                self.assertIn("测试 Paseo 映射", text)

    def test_flag_makes_a_memory_due_for_review_with_the_report(self):
        now = store.now_iso()
        self.c.execute("UPDATE memories SET reviewed_at=?", (now,))
        self.assertEqual(pipeline.review_due(self.c, self.cfg), [])
        self.call(op="flag", ids=[self.compact], query="/compact 现在可以用了")
        due = pipeline.review_due(self.c, self.cfg)
        self.assertEqual([m["id"] for m in due], [self.compact])
        _, text, *_ = pipeline.build_review_batch(self.c, self.cfg, due)
        self.assertIn("agent 报告", text)
        self.assertIn("/compact 现在可以用了", text)
        later = mem.iso_days_before(store.now_iso(), -1 / 86400)  # reviewed a second after the report
        self.c.execute("UPDATE memories SET reviewed_at=? WHERE id=?", (later, self.compact))
        self.assertEqual(pipeline.review_due(self.c, self.cfg), [])

    def test_preview_is_not_logged_and_deleting_a_memory_drops_its_log(self):
        self.call(op="brief", project="paseo", preview=True)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM recalls").fetchone()[0], 0)
        self.call(op="show", ids=[self.lang])
        mem.purge_memory(self.c, self.lang)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM recalls WHERE memory_id=?", (self.lang,)).fetchone()[0], 0)

    def test_deleted_and_archived_memories_become_lessons_for_the_model(self):
        mem.user_action(self.c, self.compact, "delete")
        mem.user_action(self.c, self.guess, "archive")
        self.assertIsNone(mem.get(self.c, self.compact))
        lessons = mem.rejected_by_user(self.c, {"global", "project:paseo"})
        self.assertEqual({(r["title"], r["how"]) for r in lessons}, {("压缩要走普通客户端路径", "删除"), ("可能要换成 droid", "归档")})
        self.assertEqual(mem.rejected_by_user(self.c, {"project:AIHOT"}), [])
        self.assertEqual([r["id"] for r in mem.list_memories(self.c, self.cfg, "deleted")], [self.compact])
        mem.user_action(self.c, self.guess, "restore")
        self.assertEqual([r["how"] for r in mem.rejected_by_user(self.c)], ["删除"])
        text = pipeline.rejected_context(self.c, {"global", "project:paseo"})
        self.assertIn("压缩要走普通客户端路径", text)
        self.assertIn("删除于", text)
        mem.forget_deleted(self.c, self.compact)
        self.assertEqual(pipeline.rejected_context(self.c, {"global", "project:paseo"}), "（无）")

    def test_injected_memory_is_not_indexed_again(self):
        text, _ = recall.brief(self.c, self.cfg, "paseo")
        self.assertEqual(adapters.clean_user_text(text + "\n帮我看看这个报错"), "帮我看看这个报错")

    def test_terms_pair_chinese_characters_and_keep_words(self):
        self.assertEqual(recall.terms("Service-Console 启动命令"), {"service-console", "启动", "动命", "命令"})


class ClientTest(unittest.TestCase):
    """amh.py as the agents run it: a separate process talking to a live server."""

    @classmethod
    def setUpClass(cls):
        reset_data()
        store.save_config({"sources": {}})
        c = store.conn()
        add(c, "默认用中文交流", "用户明确要求用中文交流")
        c.commit()
        c.close()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="amh-home-"))
        self.env = {**os.environ, "HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
                    "CODEX_HOME": str(self.home / ".codex"), "XDG_CONFIG_HOME": str(self.home / ".config"), "PATH": "/usr/bin:/bin"}
        self.env.pop("AMH_URL", None)
        self.env.pop("AMH_RECALL", None)

    def amh(self, *args, stdin="", env=None):
        return subprocess.run([sys.executable, str(ROOT / "amh.py"), *args], input=stdin, text=True, capture_output=True,
                              env={**self.env, **(env or {})}, timeout=30)

    @patch.object(app, "TOKEN", "sample")
    def test_authenticated_cli(self):
        for token, ok in [("", False), ("wrong", False), ("sample", True)]:
            out = self.amh("--url", self.url, "search", "中文", env={"AMH_TOKEN": token})
            self.assertEqual(out.returncode == 0, ok, out.stderr)

    def test_hook_injects_the_brief_and_stays_quiet_on_failure(self):
        event = json.dumps({"hook_event_name": "SessionStart", "session_id": "x", "cwd": "/w/proj", "source": "startup"})
        out = self.amh("--url", self.url, "hook", "--agent", "claude", stdin=event)
        self.assertEqual(out.returncode, 0, out.stderr)
        hook = json.loads(out.stdout)["hookSpecificOutput"]
        self.assertEqual(hook["hookEventName"], "SessionStart")
        self.assertIn("默认用中文交流", hook["additionalContext"])
        for args, env in ((["--url", "http://127.0.0.1:9"], None), (["--url", self.url], {"AMH_RECALL": "off"})):
            out = self.amh(*args, "hook", stdin=event, env=env)
            self.assertEqual((out.returncode, out.stdout), (0, ""))
        self.assertEqual(self.amh("--url", self.url, "hook", stdin="not json").returncode, 0)

    def test_codex_hook_activity_and_cli_session(self):
        event = json.dumps({"hook_event_name": "SessionStart", "session_id": "codex-one", "cwd": "/w/proj"})
        out = self.amh("--url", self.url, "hook", "--agent", "codex", stdin=event)
        self.assertIn("默认用中文交流", json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"])
        status = self.amh("--url", self.url, "status")
        self.assertIn("Hub 最近记录的简报请求", status.stdout)
        c = store.conn()
        self.addCleanup(c.close)
        self.assertTrue(recall.hook_activity(c)["codex"]["brief"])
        mid = c.execute("SELECT id FROM memories WHERE title='默认用中文交流'").fetchone()[0]
        out = self.amh("--url", self.url, "show", mid, env={"AMH_SESSION_ID": "", "CODEX_THREAD_ID": "codex-one"})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(c.execute("SELECT 1 FROM recalls WHERE op='show' AND session_id='codex-one'").fetchone())

    def test_commands_report_errors(self):
        self.assertIn("默认用中文交流", self.amh("--url", self.url, "search", "中文").stdout)
        out = self.amh("--url", self.url, "show", "zz")
        self.assertEqual(out.returncode, 1)
        self.assertIn("不是记忆编号", out.stderr)
        self.assertIn("连不上", self.amh("--url", "http://127.0.0.1:9", "search", "x").stderr)

    def test_recent_work_http_returns_structured_json_and_validates_parameters(self):
        c = store.conn()
        sid = "claude:recent-work-http"
        c.execute("INSERT INTO sessions(id, source, title, cwd) VALUES(?, 'claude', 'HTTP工具', '/w/http')", (sid,))
        c.execute("INSERT INTO digests(session_id, project, ts_end, body) VALUES(?, 'recent-http', ?, ?)",
                  (sid, store.now_iso(), "目标：做接口\n结果：可调用\n遗留：上线"))
        c.commit()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(self.url + "/api/recent-work?days=7&project=recent-http&q=HTTP&limit=1") as response:
                self.assertEqual(response.headers.get_content_type(), "application/json")
                out = json.load(response)
            self.assertEqual(len(out["items"]), 1)
            self.assertEqual(out["items"][0]["results"], "可调用")
            self.assertEqual(out["items"][0]["cwd"], "/w/http")
            self.assertFalse(out["has_more"])
            for path in ("?days=0", "?limit=bad", "?days=3651", "?limit=101"):
                with self.assertRaises(urllib.error.HTTPError) as error:
                    opener.open(self.url + "/api/recent-work" + path)
                self.assertEqual(error.exception.code, 400)
            with opener.open(self.url + "/api/recent-work") as response:
                self.assertEqual(json.load(response)["days"], 7)
        finally:
            c.execute("DELETE FROM digests WHERE session_id=?", (sid,))
            c.execute("DELETE FROM sessions WHERE id=?", (sid,))
            c.commit()
            c.close()

    def test_install_keeps_other_hooks_is_idempotent_and_uninstalls_cleanly(self):
        claude = self.home / ".claude"
        claude.mkdir()
        theirs = {"matcher": "", "hooks": [{"type": "command", "command": "paseo hooks claude UserPromptSubmit"}]}
        (claude / "settings.json").write_text(json.dumps({"theme": "dark", "hooks": {"UserPromptSubmit": [theirs]}}))
        (self.home / ".codex").mkdir()
        for _ in range(2):
            out = self.amh("install", "--url", self.url)
            self.assertEqual(out.returncode, 0, out.stderr)
        settings = json.loads((claude / "settings.json").read_text())
        self.assertEqual(settings["theme"], "dark")
        self.assertEqual(settings["hooks"]["UserPromptSubmit"][0], theirs)
        self.assertEqual([len(settings["hooks"][e]) for e in ("SessionStart", "UserPromptSubmit")], [1, 2])
        self.assertTrue((claude / "settings.json.amh-backup").exists())
        self.assertIn("hook --agent codex", (self.home / ".codex/hooks.json").read_text())
        self.assertFalse((self.home / ".factory").exists())  # droid is not on this machine
        skill = (claude / "skills/agent-memory/SKILL.md").read_text()
        self.assertTrue(skill.startswith("---\nname: agent-memory\n"))
        self.assertEqual(skill, (ROOT / "skills/agent-memory/SKILL.md").read_text())
        self.assertTrue((claude / "skills/agent-memory/scripts/amh.py").exists())
        self.assertTrue((claude / "skills/agent-memory/.amh-installed").exists())
        self.assertEqual(json.loads((self.home / ".config/agent-memory-hub/client.json").read_text())["url"], self.url)
        wrapper = self.home / ".local/bin/amh"
        out = subprocess.run([str(wrapper), "search", "中文"], text=True, capture_output=True, env=self.env, timeout=30)
        self.assertIn("默认用中文交流", out.stdout)  # the saved URL is used
        self.assertIn("claude：hooks SessionStart、UserPromptSubmit；skill " + str(claude / "skills/agent-memory"), self.amh("status").stdout)

        self.assertEqual(self.amh("uninstall").returncode, 0)
        settings = json.loads((claude / "settings.json").read_text())
        self.assertEqual(settings["hooks"], {"UserPromptSubmit": [theirs]})
        self.assertFalse((claude / "skills/agent-memory").exists())
        self.assertFalse(wrapper.exists())

    def test_setup_and_install_use_hub_detection_without_writing_model_settings(self):
        previous = store.CFG.read_bytes()
        with patch("model_setup.shutil.which", side_effect=lambda name: None if name != "claude" else "/bin/claude"):
            out = self.amh("setup", "--url", self.url, "--json")
            self.assertEqual(out.returncode, 0, out.stderr)
            info = json.loads(out.stdout)
            self.assertEqual(info["available_agents"], ["claude"])
            self.assertEqual(len(info["questions"]), 3)
            self.assertIn("Code Agent", info["questions"][0])
            self.assertFalse((self.home / ".local/bin/amh").exists())
            out = self.amh("install", "codex", "--url", self.url)
            self.assertEqual(out.returncode, 0, out.stderr)
            for part in ("Hub 端检测到 Claude Code", "先询问用户", "哪个 Code Agent", "默认模型", "会话摘要是否共用"):
                self.assertIn(part, out.stdout)
            self.assertIn("codex：hooks", out.stdout)
        self.assertEqual(store.CFG.read_bytes(), previous)

    def test_setup_local_never_uses_hub_or_installs_hooks(self):
        out = self.amh("setup", "--local", "--json", env={"AMH_URL": "http://127.0.0.1:9"})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(json.loads(out.stdout)["local"])
        self.assertFalse((self.home / ".local/bin/amh").exists())

    def test_install_respects_existing_selection_without_echoing_secrets(self):
        before = store.config()
        self.addCleanup(store.save_config, before)
        for mode, label in (("all", "保留现有设置"), ("index", "仅建本地索引")):
            store.update_config({"memory_agent_command": "custom --credential secret-value", "history_mode": mode})
            out = self.amh("install", "claude", "--url", self.url)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn(label, out.stdout)
            self.assertNotIn("secret-value", out.stdout + out.stderr)
            self.assertNotIn("哪个 Code Agent", out.stdout)
            out = self.amh("setup", "--url", self.url, "--json")
            self.assertEqual(json.loads(out.stdout)["questions"], [])
            self.assertNotIn("secret-value", out.stdout + out.stderr)

    def test_unreachable_hub_still_installs_client_and_prompts(self):
        out = self.amh("install", "codex", "--url", "http://127.0.0.1:9")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("先询问用户", out.stdout)
        self.assertIn("未能检查", out.stderr)
        self.assertTrue((self.home / ".codex/hooks.json").exists())

    def test_droid_hooks_json_is_keyed_by_event_and_old_wrapped_layout_is_unwrapped(self):
        factory = self.home / ".factory"
        factory.mkdir()
        theirs = {"matcher": "Execute", "hooks": [{"type": "command", "command": "their-check"}]}
        old_ours = {"matcher": "", "hooks": [{"type": "command", "command": "python3 /x/amh.py hook --agent droid"}]}
        (factory / "hooks.json").write_text(json.dumps({"PreToolUse": [theirs], "hooks": {"SessionStart": [old_ours]}}))
        for _ in range(2):
            self.assertEqual(self.amh("install", "--url", self.url, "droid").returncode, 0)
        hooks = json.loads((factory / "hooks.json").read_text())
        self.assertEqual(sorted(hooks), ["PreToolUse", "SessionStart", "UserPromptSubmit"])
        self.assertEqual(hooks["PreToolUse"], [theirs])
        self.assertEqual([len(hooks[e]) for e in ("SessionStart", "UserPromptSubmit")], [1, 1])
        self.assertIn("hook --agent droid", hooks["SessionStart"][0]["hooks"][0]["command"])
        self.assertIn("droid：hooks SessionStart、UserPromptSubmit", self.amh("status").stdout)
        self.assertEqual(self.amh("uninstall", "droid").returncode, 0)
        self.assertEqual(json.loads((factory / "hooks.json").read_text()), {"PreToolUse": [theirs]})

    def test_install_shares_a_skill_in_agents_skills_and_survives_read_only_folders(self):
        for d in (".claude", ".codex", ".factory"):
            (self.home / d).mkdir()
        (self.home / ".codex/skills").mkdir()
        self.assertEqual(self.amh("install", "--url", self.url).returncode, 0)
        self.assertTrue((self.home / ".codex/skills/agent-memory/SKILL.md").exists())
        shared = self.home / ".agents/skills/agent-memory"
        shared.parent.mkdir(parents=True)
        shutil.copytree(self.amh("skill").stdout.strip(), shared)  # what `npx skills add -g` does
        shutil.rmtree(self.home / ".claude/skills/agent-memory")
        (self.home / ".claude/skills").chmod(0o555)  # like a read-only mount
        try:
            out = self.amh("install", "--url", self.url)
        finally:
            (self.home / ".claude/skills").chmod(0o755)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse((self.home / ".codex/skills/agent-memory").exists())
        self.assertFalse((self.home / ".factory/skills/agent-memory").exists())
        self.assertIn("共用", out.stdout)
        self.assertIn("不可写，没装上", out.stdout)
        self.assertIn("npx skills add", out.stdout)
        self.assertIn(f"codex：hooks SessionStart、UserPromptSubmit；skill {shared}", self.amh("status").stdout)

    def test_a_skill_installed_another_way_is_left_alone(self):
        claude = self.home / ".claude"
        (claude / "skills").mkdir(parents=True)
        shared = self.home / ".agents/skills/agent-memory"
        shared.parent.mkdir(parents=True)
        shutil.copytree(ROOT / "skills/agent-memory", shared)
        (claude / "skills/agent-memory").symlink_to(shared)  # npx skills links Claude Code to the shared copy
        out = self.amh("install", "--url", self.url)
        self.assertIn("不改动", out.stdout)
        self.assertTrue((claude / "skills/agent-memory").is_symlink())
        out = self.amh("uninstall")
        self.assertTrue((shared / "SKILL.md").exists())
        self.assertIn("npx skills remove", out.stdout)

    def test_hook_command_never_blocks_the_agent(self):
        self.assertEqual(self.amh("install", "claude", "--url", self.url).returncode, 0)
        command = json.loads((self.home / ".claude/settings.json").read_text())["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        missing = command.replace(str(ROOT / "skills/agent-memory/scripts/amh.py"), str(self.home / "gone/amh.py"))
        self.assertNotEqual(missing, command)
        out = subprocess.run(["sh", "-c", missing], input="{}", text=True, capture_output=True, timeout=30)
        self.assertEqual((out.returncode, out.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
