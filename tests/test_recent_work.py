import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests import _sandbox  # noqa: F401
import recent_work
import store


class RecentWorkTest(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        self.c.executescript(store.SCHEMA)
        self.now = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home_patch = patch("paseo_sessions.Path.home", return_value=Path(self.temp.name))
        self.home_patch.start()
        self.addCleanup(self.home_patch.stop)
        self.addCleanup(self.c.close)
        self.c.execute("INSERT INTO sessions(id, source, cwd, title) VALUES(?, 'droid', '/workspace/project', '常驻工具')",
                       ("droid:folder/native",))

    def add(self, when, body="目标：做工具\n结果：完成\n遗留：实测", project="research", created="2026-11-23T11:00:00Z"):
        return self.c.execute("""INSERT INTO digests(session_id, project, ts_end, body, created_at)
                                VALUES('droid:folder/native', ?, ?, ?, ?)""", (project, when, body, created)).lastrowid

    def query(self, **kwargs):
        return recent_work.list_work(self.c, now=self.now, **kwargs)

    def test_window_order_limit_and_each_digest_stays_separate(self):
        boundary = self.add("2026-11-16T12:00:00Z")
        self.add("2026-11-16T11:59:59Z")  # old content, even though just digested
        latest = self.add("2026-11-23T12:00:00Z")
        tied = self.add("2026-11-23T12:00:00Z")
        self.add("2026-11-23T12:00:01Z")  # future
        self.add("invalid", created="invalid")
        out = self.query(limit=2)
        self.assertEqual([x["id"] for x in out["items"]], [f"s{tied}", f"s{latest}"])
        self.assertTrue(out["has_more"])
        all_items = self.query()["items"]
        self.assertEqual(all_items[-1]["id"], f"s{boundary}")
        self.assertEqual(len(all_items), 3)
        self.assertEqual(all_items[0]["goals"], "做工具")
        self.assertEqual(all_items[0]["results"], "完成")
        self.assertEqual(all_items[0]["open_items"], "实测")
        self.assertFalse(all_items[0]["truncated"])
        self.assertEqual(all_items[0]["paseo_agents"], [])

    def test_exact_project_and_full_body_keywords_filter_before_limit(self):
        self.add("2026-11-22T00:00:00Z", body="目标：只有无关内容")
        hit = self.add("2026-11-21T00:00:00Z", body="结果：" + "字" * 500 + " API 完成")
        self.add("2026-11-23T00:00:00Z", body="结果：API 完成", project="research-other")
        out = self.query(project="research", query="api 完成", limit=1)
        self.assertEqual([x["id"] for x in out["items"]], [f"s{hit}"])
        self.assertFalse(out["has_more"])
        self.assertTrue(out["items"][0]["truncated"])
        self.assertEqual(self.query(query="missing")["items"], [])
        self.assertEqual(self.query(project="missing")["items"], [])

    def test_structured_paseo_metadata_and_total_text_budget(self):
        self.add("2026-11-23T08:00:00+08:00", body="目标：" + "目" * 400 + "\n结果：" + "果" * 400 +
                 "\n遗留：" + "留" * 400 + "\n决定：" + "决" * 400)
        directory = Path(self.temp.name) / ".paseo/agents/workspace"
        directory.mkdir(parents=True)
        for aid in ("agent-a", "agent-b"):
            (directory / (aid + ".json")).write_text(json.dumps({
                "id": aid, "title": "标题" * 100, "lastStatus": "closed", "archivedAt": "2026-11-23",
                "persistence": {"provider": "factory-droid", "sessionId": "native"}}))
        item = self.query()["items"][0]
        self.assertEqual(item["time"], "2026-11-23T00:00:00Z")
        self.assertEqual(item["provider"], "droid")
        self.assertEqual(item["cwd"], "/workspace/project")
        self.assertEqual([x["id"] for x in item["paseo_agents"]], ["agent-a", "agent-b"])
        self.assertTrue(all(x["archived"] for x in item["paseo_agents"]))
        total = sum(len(item[key]) for key in ("session_title", "goals", "results", "open_items", "notes"))
        total += sum(len(x["title"]) + len(x["status"]) for x in item["paseo_agents"])
        self.assertLessEqual(total, 280)
        self.assertTrue(item["truncated"])
        self.assertIn("results", item["truncated_fields"])
        self.assertTrue(item["results"].endswith("…"))
        self.assertIn("决定", item["notes"])

    def test_old_unlabelled_digests_and_timestamp_fallback(self):
        self.add(None, body="旧的摘要\n补充一行")
        item = self.query()["items"][0]
        self.assertEqual(item["time"], "2026-11-23T11:00:00Z")
        self.assertEqual(item["notes"], "旧的摘要\n补充一行")
        self.assertEqual(item["goals"], "")
        self.assertEqual(recent_work.sections("- 目标: 第一\n续行\n目标：第二\n问题：未解决\n结果：完成"),
                         {"goals": "第一\n续行\n第二", "results": "完成", "open_items": "", "notes": "问题：未解决"})

    def test_invalid_parameters_are_errors(self):
        for field in ("days", "limit"):
            for value in ("0", "-1", "abc", "1.5", "", True, None, 10000):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    self.query(**{field: value})
