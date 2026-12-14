import json
import os
import shutil
import shlex
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests._sandbox import reset_data

import adapters  # noqa: E402
import agent  # noqa: E402
import diagnose  # noqa: E402
import forget  # noqa: E402
import imports  # noqa: E402
import memory as mem  # noqa: E402
import pipeline  # noqa: E402
import remember  # noqa: E402
import replay  # noqa: E402
import store  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="amh-mem-"))
OLD = "2026-10-01T01:00:00.000Z"


def jl(*records):
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def msg(role, text, ts=OLD):
    return {"type": role, "timestamp": ts, "cwd": "/w/proj", "message": {"role": role, "content": text}}


def session_input(ref="claude:s1", text="用户原话：「以后都用中文回复」", observed=OLD, user_text="以后都用中文回复"):
    return {"source_kind": "session", "ref": ref, "from_seq": 0, "to_seq": 3, "text": text, "observed_at": observed, "user_text": user_text}


class CoreTest(unittest.TestCase):
    def setUp(self):
        reset_data()
        store.save_config({"sources": {}})
        self.cfg = store.config()
        self.c = store.conn()

    def tearDown(self):
        self.c.close()

    def apply(self, ops, inputs=None, aliases=None):
        inputs = inputs or {"D1": session_input()}
        return mem.apply_ops(self.c, self.cfg, ops, inputs, aliases or {}, None)

    def add(self, content="始终用中文回复", quote="以后都用中文回复", origin="explicit", inputs=None):
        r = self.apply([{"op": "add", "title": "语言", "content": content, "origin": origin,
                         "evidence": [{"input": "D1", "quote": quote}]}], inputs)
        row = self.c.execute("SELECT * FROM memories WHERE content=?", (content,)).fetchone()
        return r, row or self.c.execute("SELECT * FROM memories ORDER BY rowid DESC").fetchone()

    def test_topic_updates_keep_identity_and_guard_against_old_or_unverified_changes(self):
        op = {"op": "add", "kind": "works", "topic": "progress:course", "content": "第一课",
              "evidence": [{"input": "D1", "quote": "中文"}]}
        self.apply([op])
        mid = self.c.execute("SELECT id FROM memories").fetchone()[0]
        later = {"D1": session_input("claude:later", observed="2026-11-01T00:00:00Z")}
        self.assertEqual(self.apply([{**op, "content": "第二课"}], later)["revise"], 1)
        self.apply([op])
        self.assertEqual(mem.get(self.c, mid)["content"], "第二课")
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 1)
        confirm = {**op, "op": "confirm", "id": "M1", "content": "第三课"}
        self.assertEqual(self.apply([confirm], later, {"M1": mid})["revise"], 1)
        mem.user_action(self.c, mid, "pin")
        self.assertEqual(self.apply([{**op, "content": "第四课"}], later)["proposals"], 1)
        self.assertEqual(mem.get(self.c, mid)["content"], "第三课")
        self.assertEqual(self.apply([{**op, "topic": "progress:another"}])["add"], 1)

    def test_direct_request_can_mention_memory_storage(self):
        text = "请把用中文写日志的要求写入长期记忆"
        stats, _ = self.add(quote=text, inputs={"D1": session_input(text=text, user_text=text)})
        self.assertEqual(stats["add"], 1)

    def test_policy_is_shared_without_operator_instructions(self):
        for prompt in (pipeline.CONSOLIDATE_PROMPT, pipeline.REVIEW_PROMPT):
            self.assertIn(pipeline.POLICY_TEXT.strip(), prompt)
            self.assertIn("工具偏好不授予操作权限", prompt)
            self.assertNotIn("批量治理验收", prompt)

    def test_topic_needs_evidence_to_retire_and_never_defaults_to_brief(self):
        mid = mem.create_memory(self.c, "model", "add", None, kind="user", topic="goal:course", content="第三课")
        self.assertFalse(mem.every_session(mem.get(self.c, mid)))
        for evidence in ([], [{"input": "D1", "quote": "虚构"}]):
            r = mem.apply_review(self.c, self.cfg, [{"op": "retire", "id": "M1", "reason": "结束", "evidence": evidence}],
                                 {"D1": session_input()}, {"M1": mid}, None)
            self.assertTrue(r["rejected"])
            self.assertEqual(mem.get(self.c, mid)["status"], "active")
        mem.user_action(self.c, mid, "pin")
        self.assertTrue(mem.every_session(mem.get(self.c, mid)))

    def test_old_material_cannot_change_non_topic_memory(self):
        _, m = self.add(origin="inferred")
        r = self.apply([{"op": "revise", "id": "M1", "content": "旧规则", "evidence": [{"input": "D1", "quote": "中文"}]}],
                       {"D1": session_input(observed="2025-01-01T00:00:00Z")}, {"M1": m["id"]})
        self.assertEqual(r["revise"], 0)
        self.assertEqual(mem.get(self.c, m["id"])["content"], m["content"])

    def test_feedback_is_not_new_evidence(self):
        _, m = self.add()
        for quote in ("同时确认中文约定已自动进入全局记忆。", "中文约定"):
            inputs = {"D1": session_input("claude:other", "同时确认中文约定已自动进入全局记忆。", user_text="检查记忆库")}
            op = {"op": "confirm", "id": "M1", "evidence": [{"input": "D1", "quote": quote}]}
            self.assertEqual(self.apply([op], inputs, {"M1": m["id"]})["confirm"], 0)
        self.assertEqual(mem.source_count(self.c, m["id"]), 1)

    def test_operations_need_valid_evidence(self):
        r = self.apply([{"op": "add", "content": "x"}, {"op": "add", "content": "x", "evidence": [{"input": "D9", "quote": "q"}]},
                        {"op": "bogus"}, {"op": "noop"}])
        self.assertEqual(r["add"], 0)
        self.assertEqual(len(r["rejected"]), 3)
        r, m = self.add()
        self.assertEqual((r["add"], m["origin"], m["scope"], m["status"]), (1, "explicit", "global", "active"))
        ev = self.c.execute("SELECT * FROM evidence WHERE memory_id=?", (m["id"],)).fetchone()
        self.assertEqual((ev["ref"], ev["verified"], ev["observed_at"]), ("claude:s1", mem.USER_WORDS, OLD))
        self.assertEqual(self.c.execute("SELECT op, actor FROM memory_versions").fetchone()[:], ("add", "model"))

    def test_explicit_needs_a_verified_quote_from_a_session(self):
        stats, m = self.add(quote="用户从没说过这句话")
        self.assertIsNone(m)
        self.assertTrue(stats["rejected"])
        _, m = self.add(inputs={"D1": session_input(user_text="这是助手说的")})
        self.assertEqual(m["origin"], "inferred")
        imported = {"D1": {**session_input(), "source_kind": "import", "ref": "claude-memory:p/x"}}
        _, m = self.add(content="另一条", inputs=imported)
        self.assertEqual(m["origin"], "inferred")

    def test_kinds_are_built_in_and_revise_can_reclassify(self):
        self.assertTrue(set(store.KIND_POLICIES) < set(self.cfg["memory_policies"]))
        self.assertEqual(mem.policy(self.cfg, "user")["stale_after_days"], 365)
        r = self.apply([{"op": "add", "kind": "practice", "content": "先跑测试", "evidence": [{"input": "D1", "quote": "以后都用中文回复"}]},
                        {"op": "add", "kind": "bogus", "content": "未知类型", "evidence": [{"input": "D1", "quote": "以后都用中文回复"}]}])
        kinds = {m["content"]: m["kind"] for m in self.c.execute("SELECT * FROM memories")}
        self.assertEqual(kinds, {"先跑测试": "practice", "未知类型": "default"})
        mid = self.c.execute("SELECT id FROM memories WHERE content='未知类型'").fetchone()[0]
        self.apply([{"op": "revise", "id": "M1", "kind": "user", "content": "用户要求用中文", "evidence": [{"input": "D1", "quote": "以后都用中文回复"}]}],
                   aliases={"M1": mid})
        self.assertEqual(mem.get(self.c, mid)["kind"], "user")

    def test_review_keeps_revises_and_retires_under_the_same_rules(self):
        made = {}
        for key, origin in (("progress", "inferred"), ("explicit", "explicit"), ("practice", "inferred"), ("fine", "inferred")):
            made[key] = mem.create_memory(self.c, "model", "add", None, content=key, origin=origin, last_confirmed_at=OLD, reviewed_at=None)
        aliases = {f"M{i + 1}": mid for i, mid in enumerate(made.values())}
        r = mem.apply_review(self.c, self.cfg, [
            {"op": "retire", "id": "M1", "reason": "进度快照"},
            {"op": "retire", "id": "M2", "reason": "说明文件里写过"},
            {"op": "revise", "id": "M3", "kind": "practice", "certainty": "unconfirmed"},
            {"op": "revise", "id": "M4", "content": "改写后的内容"},
            {"op": "keep", "id": "M4"}, {"op": "retire", "id": "M4"}, {"op": "merge", "id": "M4"},
        ], {"D1": session_input()}, aliases, None)
        self.assertEqual((r["retire"], r["proposals"], r["revise"], r["kept"], len(r["rejected"])), (1, 1, 1, 1, 3))
        get = lambda k: mem.get(self.c, made[k])
        self.assertEqual(get("progress")["status"], "retired")
        self.assertEqual(get("explicit")["status"], "active")  # an inferred retire of an explicit memory waits for the user
        mem.apply_review(self.c, self.cfg, [{"op": "revise", "id": "M2", "content": "新内容", "evidence": [{"input": "D1", "quote": "以后都用中文回复"}]}],
                         {"D1": {**session_input(), "user_text": ""}}, aliases, None)
        pending = self.c.execute("SELECT op FROM proposals WHERE memory_id=? AND status='pending'", (made["explicit"],)).fetchall()
        self.assertEqual([r[0] for r in pending], ["revise"])  # the newer proposal replaced the retire
        self.assertEqual((get("practice")["kind"], get("practice")["certainty"], get("practice")["last_confirmed_at"]), ("practice", "unconfirmed", OLD))
        self.assertEqual(get("fine")["content"], "fine")  # new content without evidence is rejected
        self.assertTrue(all(get(k)["reviewed_at"] for k in made))
        # Compare certainty at confirmation time, before different half-lives affect the scores.
        self.assertLess(mem.score(get("practice"), 1, self.cfg, now=OLD), mem.score(get("fine"), 1, self.cfg, now=OLD))

    def test_duplicate_add_becomes_confirm_and_sources_count_once(self):
        _, m = self.add()
        r, _ = self.add(content="始终用中文回复。")
        self.assertEqual((r["add"], r["confirm"]), (0, 1))
        self.assertEqual(mem.source_count(self.c, m["id"]), 1)  # same session again
        self.apply([{"op": "confirm", "id": "M1", "evidence": [{"input": "D2", "quote": "中文"}]}],
                   {"D2": session_input("codex:s2", "中文")}, {"M1": m["id"]})
        self.assertEqual(mem.source_count(self.c, m["id"]), 2)

    def test_supersede_keeps_the_old_memory_linked(self):
        _, m = self.add()
        r = self.apply([{"op": "supersede", "id": "M1", "title": "英文", "content": "改用英文回复", "origin": "explicit", "reason": "用户改了主意",
                         "evidence": [{"input": "D1", "quote": "以后都用中文回复"}]}], aliases={"M1": m["id"]})
        self.assertEqual(r["supersede"], 1)
        old = mem.get(self.c, m["id"])
        new = mem.get(self.c, old["superseded_by"])
        self.assertEqual((old["status"], new["status"], new["supersedes"], new["content"]), ("superseded", "active", m["id"], "改用英文回复"))
        self.assertEqual(mem.status_note(self.c, old), "被「英文」取代：用户改了主意")
        self.assertEqual(self.c.execute("SELECT note FROM memory_versions WHERE memory_id=?", (new["id"],)).fetchone()[0], "取代「语言」：用户改了主意")
        listed = {x["id"]: x for x in mem.list_memories(self.c, self.cfg, "all")}
        self.assertEqual((listed[old["id"]]["status_note"], listed[new["id"]]["status_note"]), ("被「英文」取代：用户改了主意", ""))
        self.c.execute("UPDATE memory_versions SET note='' WHERE memory_id=?", (old["id"],))  # changed before reasons were kept
        self.assertEqual(mem.status_note(self.c, mem.get(self.c, old["id"])), "被「英文」取代")

    def test_aliases_come_with_writes_and_reviews_add_them_even_to_protected_memories(self):
        r = self.apply([{"op": "add", "title": "语言", "content": "始终用中文回复", "aliases": ["中文", "Chinese", " "], "origin": "explicit",
                         "evidence": [{"input": "D1", "quote": "以后都用中文回复"}]}])
        m = self.c.execute("SELECT * FROM memories").fetchone()
        self.assertEqual(mem.aliases_of(m), ["中文", "Chinese"])
        mem.user_action(self.c, m["id"], "pin")
        stats = mem.apply_review(self.c, self.cfg, [{"op": "revise", "id": "M1", "aliases": ["Chinese", "zh", "简体"], "reason": "补别名"}],
                                 {}, {"M1": m["id"]}, None)
        self.assertEqual((stats["aliases"], stats["proposals"]), (1, 0))
        self.assertEqual(mem.aliases_of(mem.get(self.c, m["id"])), ["Chinese", "zh", "简体"])
        stats = mem.apply_review(self.c, self.cfg, [{"op": "revise", "id": "M1", "aliases": ["Chinese", "zh", "简体"]}], {}, {"M1": m["id"]}, None)
        self.assertEqual(stats["kept"], 1)

    def test_when_a_memory_is_of_use_comes_with_writes_and_reviews(self):
        self.apply([{"op": "add", "title": "收藏", "content": "浏览小红书时可直接收藏", "when": "浏览小红书时", "origin": "explicit",
                     "evidence": [{"input": "D1", "quote": "以后都用中文回复"}]},
                    {"op": "add", "title": "语言", "content": "始终用中文回复", "when": "always", "evidence": [{"input": "D1", "quote": "以后都用中文回复"}]}])
        rows = {m["title"]: m for m in self.c.execute("SELECT * FROM memories")}
        self.assertEqual((rows["收藏"]["applies"], rows["语言"]["applies"]), ("浏览小红书时", mem.ALWAYS))
        m = rows["语言"]
        mem.user_action(self.c, m["id"], "pin")
        stats = mem.apply_review(self.c, self.cfg, [{"op": "revise", "id": "M1", "when": "回复用户时", "reason": "只在回复时"}], {}, {"M1": m["id"]}, None)
        self.assertEqual((stats["aliases"], stats["proposals"]), (1, 0))
        self.assertEqual(mem.get(self.c, m["id"])["applies"], "回复用户时")

    def test_pinned_or_explicit_memories_only_get_proposals(self):
        _, m = self.add()
        revise = {"op": "revise", "id": "M1", "content": "推断出的新内容", "evidence": [{"input": "D1", "quote": "中文"}]}
        r = self.apply([revise], aliases={"M1": m["id"]})  # inferred change to an explicit memory
        self.assertEqual((r["revise"], r["proposals"]), (0, 1))
        mem.user_action(self.c, m["id"], "pin")
        r = self.apply([{**revise, "origin": "explicit", "evidence": [{"input": "D1", "quote": "以后都用中文回复"}]}], aliases={"M1": m["id"]})
        self.assertEqual(r["proposals"], 1)
        self.assertEqual(mem.get(self.c, m["id"])["content"], "始终用中文回复")
        pid = self.c.execute("SELECT id FROM proposals ORDER BY id DESC").fetchone()[0]
        mem.resolve_proposal(self.c, pid, accept=True)
        self.assertEqual(mem.get(self.c, m["id"])["content"], "推断出的新内容")
        self.assertEqual(self.c.execute("SELECT actor FROM memory_versions ORDER BY id DESC").fetchone()[0], "user")

    def test_proposal_cannot_overwrite_a_later_edit(self):
        _, m = self.add()
        self.apply([{"op": "revise", "id": "M1", "content": "旧建议", "evidence": [{"input": "D1", "quote": "中文"}]}],
                   aliases={"M1": m["id"]})
        pid = self.c.execute("SELECT id FROM proposals").fetchone()[0]
        mem.user_action(self.c, m["id"], "edit", content="新修改")
        with self.assertRaisesRegex(ValueError, "已变更"):
            mem.resolve_proposal(self.c, pid, True)
        self.assertEqual(mem.get(self.c, m["id"])["content"], "新修改")

    def test_singleton_kind_revises_instead_of_adding(self):
        store.update_config({"memory_policies": {"default": {}, "status": {"singleton": True}}})
        self.cfg = store.config()
        for text in ("部署在 3000 端口", "已迁到 4000 端口"):
            self.apply([{"op": "add", "kind": "status", "scope": "project:x", "content": text, "evidence": [{"input": "D1", "quote": "中文"}]}])
        rows = self.c.execute("SELECT content FROM memories WHERE kind='status'").fetchall()
        self.assertEqual([r[0] for r in rows], ["已迁到 4000 端口"])

    def test_lifecycle_stale_archive_purge(self):
        _, m = self.add()
        _, pinned = self.add(content="固定的")
        mem.user_action(self.c, pinned["id"], "pin")
        self.c.execute("UPDATE memories SET last_confirmed_at='2026-01-01T00:00:00.000Z'")
        self.assertEqual(mem.run_lifecycle(self.c, self.cfg, now="2026-03-01T00:00:00.000Z")["stale"], 1)
        self.assertEqual(mem.run_lifecycle(self.c, self.cfg, now="2026-05-15T00:00:00.000Z")["archived"], 1)
        self.assertEqual(mem.run_lifecycle(self.c, self.cfg, now="2027-01-01T00:00:00.000Z")["purged"], 1)
        self.assertIsNone(mem.get(self.c, m["id"]))
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM evidence WHERE memory_id=?", (m["id"],)).fetchone()[0], 0)
        self.assertEqual(mem.get(self.c, pinned["id"])["status"], "active")

    def test_use_keeps_a_situational_memory_alive_and_showing_revives_it(self):
        _, m = self.add()  # kind default, no `applies`: situational
        _, used = self.add(content="常被补充的")
        _, every = self.add(content="每次都要的")
        mem.update_memory(self.c, every["id"], "test", "aliases", None, applies=mem.ALWAYS)
        self.c.execute("UPDATE memories SET last_confirmed_at='2026-01-01T00:00:00.000Z', created_at='2026-01-01T00:00:00.000Z'")
        import recall
        recall.log(self.c, "prompt", [used["id"]])
        self.c.execute("UPDATE recalls SET at='2026-02-20T00:00:00.000Z'")
        recall.log(self.c, "brief", [m["id"]])  # a brief is not use
        stats = mem.run_lifecycle(self.c, self.cfg, now="2026-03-01T00:00:00.000Z")
        self.assertEqual(stats["stale"], 2)
        status = {x: mem.get(self.c, x)["status"] for x in (m["id"], used["id"], every["id"])}
        self.assertEqual(status, {m["id"]: "stale", used["id"]: "active", every["id"]: "stale"})
        self.assertIn("也没被用到", self.c.execute("SELECT note FROM memory_versions WHERE memory_id=? ORDER BY id DESC", (m["id"],)).fetchone()[0])
        recall.call(self.c, self.cfg, {"op": "show", "ids": [m["id"][:8]]})
        self.assertEqual(mem.get(self.c, m["id"])["status"], "active")
        recall.call(self.c, self.cfg, {"op": "show", "ids": [every["id"]]})
        mem.run_lifecycle(self.c, self.cfg)
        self.assertEqual(mem.get(self.c, every["id"])["status"], "active")

    def test_confirm_revives_a_stale_memory(self):
        _, m = self.add()
        self.c.execute("UPDATE memories SET status='stale'")
        self.apply([{"op": "confirm", "id": "M1", "evidence": [{"input": "D1", "quote": "中文"}]}], aliases={"M1": m["id"]})
        self.assertEqual(mem.get(self.c, m["id"])["status"], "active")

    def test_merges_keep_all_evidence(self):
        _, a = self.add(content="用中文")
        self.apply([{"op": "add", "content": "回复用中文", "evidence": [{"input": "D2", "quote": "中文"}]}], {"D2": session_input("codex:s2", "中文")})
        b = self.c.execute("SELECT * FROM memories WHERE content='回复用中文'").fetchone()
        self.c.execute("UPDATE memories SET aliases='[\"汉语\"]' WHERE id=?", (a["id"],))
        self.c.execute("UPDATE memories SET aliases='[\"普通话\"]', certainty='unconfirmed' WHERE id=?", (b["id"],))
        r = mem.apply_merges(self.c, "global", [{"ids": ["M1", "M2"], "title": "中文", "content": "始终用中文回复", "reason": "都是回复语言"}],
                             {"M1": a["id"], "M2": b["id"]}, None)
        self.assertEqual(r["merged"], 2)
        self.assertEqual(mem.status_note(self.c, mem.get(self.c, a["id"])), "合并进「中文」：都是回复语言")
        new = self.c.execute("SELECT * FROM memories WHERE status='active'").fetchone()
        self.assertEqual(mem.aliases_of(new), ["汉语", "普通话"])
        self.assertEqual(new["certainty"], "unconfirmed")
        self.assertEqual((new["content"], new["origin"], mem.source_count(self.c, new["id"])), ("始终用中文回复", "explicit", 2))
        self.assertEqual(mem.get(self.c, a["id"])["merged_into"], new["id"])
        mem.user_action(self.c, new["id"], "pin")
        r = mem.apply_merges(self.c, "global", [{"ids": ["M1", "M2"], "content": "x"}], {"M1": new["id"], "M2": a["id"]}, None)
        self.assertEqual(r["merged"], 0)

    def test_caps_demote_the_weakest(self):
        store.update_config({"memory_policies": {"default": {"max_per_scope": 2}}})
        self.cfg = store.config()
        for i in range(3):
            self.apply([{"op": "add", "content": f"事实 {i}", "evidence": [{"input": "D1", "quote": "中文"}]}])
        self.c.execute("UPDATE memories SET last_confirmed_at='2026-01-01T00:00:00.000Z' WHERE content='事实 1'")
        self.assertEqual(mem.enforce_caps(self.c, self.cfg), 1)
        self.assertEqual(self.c.execute("SELECT content FROM memories WHERE status='stale'").fetchone()[0], "事实 1")

    def test_score_grows_with_sources_and_decays(self):
        m = {"pinned": 0, "kind": "default", "origin": "inferred", "last_confirmed_at": "2026-11-01T00:00:00Z", "created_at": ""}
        now = "2026-11-01T00:00:00Z"
        self.assertGreater(mem.score(m, 3, self.cfg, now), mem.score(m, 1, self.cfg, now))
        self.assertGreater(mem.score(m, 1, self.cfg, now), mem.score(m, 1, self.cfg, "2027-02-01T00:00:00Z"))
        self.assertGreater(mem.score({**m, "origin": "explicit"}, 1, self.cfg, now), mem.score(m, 1, self.cfg, now))

    def test_user_edit_and_delete(self):
        _, m = self.add()
        mem.user_action(self.c, m["id"], "edit", content="手动改的")
        self.assertEqual((mem.get(self.c, m["id"])["content"], mem.get(self.c, m["id"])["user_edited"]), ("手动改的", 1))
        mem.user_action(self.c, m["id"], "delete")
        self.assertIsNone(mem.get(self.c, m["id"]))
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM memory_versions").fetchone()[0], 0)


class ImportsTest(unittest.TestCase):
    def setUp(self):
        reset_data()
        self.root = TMP / self.id().rsplit(".", 1)[1]
        shutil.rmtree(self.root, ignore_errors=True)
        (self.root / "-w-proj" / "memory").mkdir(parents=True)

    def test_claude_memory_files(self):
        d = self.root / "-w-proj" / "memory"
        (d / "MEMORY.md").write_text("- [x](x.md)\n")
        (d / "lang.md").write_text("---\nname: lang\ndescription: Reply in Chinese\nmetadata:\n  type: feedback\n  originSessionId: abc\n---\n\n用中文回复。\n")
        units = list(imports.claude_memory_units(self.root))
        self.assertEqual([(u["key"], u["title"], u["body"], u["origin_session"]) for u in units], [("-w-proj/lang", "Reply in Chinese", "用中文回复。", "abc")])

    def test_codex_memory_sections(self):
        (self.root / "MEMORY.md").write_text("# Memories\n\n## Prefs\n- 中文\n\n## Env\n- mac-host\n")
        units = list(imports.codex_memory_units(self.root))
        self.assertEqual([(u["key"], u["body"]) for u in units], [("Prefs", "- 中文"), ("Env", "- mac-host")])

    def test_changed_units_become_pending_again(self):
        f = self.root / "-w-proj" / "memory" / "a.md"
        f.write_text("第一版")
        store.save_config({"sources": {"cm": {"kind": "claude-memory", "enabled": True, "path": str(self.root)}}})
        self.assertEqual(store.scan()["imports"], 1)
        self.assertEqual(store.scan()["imports"], 0)
        c = store.conn()
        f.write_text("第二版")
        store.scan()
        self.assertEqual(c.execute("SELECT body FROM imports").fetchone()[0], "第二版")
        self.assertEqual(c.execute("SELECT project FROM imports").fetchone()[0], "proj")
        f.unlink()
        store.scan()
        self.assertIsNotNone(c.execute("SELECT removed_at FROM imports").fetchone()[0])
        c.close()


FAKE_AGENT = """
import json, re, sys, pathlib
prompt = sys.stdin.read()
log = pathlib.Path(sys.argv[1])
with log.open("a") as f:
    f.write(json.dumps(prompt) + "\\n")
replies = json.loads(log.with_name("reply.json").read_text()) if log.with_name("reply.json").exists() else {}
stage = next((k for k, mark in (("digest", "会话写摘要"), ("consolidate", "维护这台机器上"), ("review", "复查这台机器上"), ("tags", "给每条补上")) if mark in prompt), "")
if stage in replies:
    out = replies[stage]
elif "你在为 agent 会话写摘要" in prompt:
    aliases = re.findall(r"^### (S\\d+)", prompt, re.M)
    out = {"digests": [{"session": a, "digest": "目标：测试\\n用户原话：「以后都用中文回复」"} for a in aliases]}
elif "你在维护这台机器上" in prompt:
    inputs = re.findall(r"^### ([DX]\\d+)", prompt, re.M)
    d = next(i for i in inputs if i.startswith("D")) if any(i.startswith("D") for i in inputs) else inputs[0]
    if re.search(r"^M1 ", prompt, re.M):
        out = {"ops": [{"op": "confirm", "id": "M1", "evidence": [{"input": d, "quote": "以后都用中文回复"}]}]}
    else:
        out = {"ops": [{"op": "add", "title": "语言", "content": "始终用中文回复", "origin": "explicit", "scope": "global",
                        "evidence": [{"input": i, "quote": "以后都用中文回复"} for i in inputs]}]}
elif "可以合并的条目" in prompt:
    out = {"merges": []}
else:
    out = {"summary": "这一周做了测试"}
print(json.dumps({"type": "result", "is_error": False, "result": json.dumps(out, ensure_ascii=False)}))
"""


class PipelineTest(unittest.TestCase):
    def setUp(self):
        reset_data()
        self.src = TMP / self.id().rsplit(".", 1)[1]
        shutil.rmtree(self.src, ignore_errors=True)
        (self.src / "proj").mkdir(parents=True)
        self.log = self.src / "prompts.jsonl"
        (self.src / "agent.py").write_text(textwrap.dedent(FAKE_AGENT))
        store.save_config({
            "summarize_since_days": 0,
            "memory_agent_command": f"{sys.executable} -I {self.src / 'agent.py'} {self.log}",
            "instruction_files": [],
            "sources": {"claude": {"kind": "claude", "enabled": True, "path": str(self.src)}},
        })

    def prompts(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def write_session(self, name, *records):
        with (self.src / "proj" / f"{name}.jsonl").open("a") as f:
            f.write(jl(*records))

    def test_digest_projects_only_cover_included_records_and_truncation_is_visible(self):
        self.write_session("s1", msg("user", "开头" + "长" * 400 + "结尾"), {**msg("user", "下一段"), "cwd": "/w/later"})
        store.scan()
        cfg = store.config()
        cfg["pipeline"]["digest_context_chars"] = 180
        c = store.conn()
        self.addCleanup(c.close)
        candidates, _ = pipeline.digest_candidates(c, cfg)
        picked, blocks = pipeline.build_digest_batch(c, candidates, 180)
        self.assertEqual(picked[0]["to_seq"], 0)
        self.assertEqual(picked[0]["touched"], [])
        self.assertNotIn("later", blocks[0])
        self.assertIn("结尾", blocks[0])
        self.assertIn("中间省略", blocks[0])
        self.assertLessEqual(len(blocks[0]), 180)
        pipeline.digest_step(cfg, "manual")
        trace = json.loads(c.execute("SELECT trace FROM batches WHERE kind='digest'").fetchone()[0])
        self.assertTrue(trace["inputs"]["S1"]["truncated"])

    def test_digest_then_consolidate_then_confirm(self):
        self.write_session("s1", msg("user", "以后都用中文回复"), msg("assistant", [{"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}]),
                           msg("user", [{"type": "tool_result", "content": "SECRET FILE BODY"}]), msg("user", "好"))
        self.write_session("short", msg("user", "就一句"))
        store.scan()
        observed = []
        original = pipeline.run_agent

        def observe(*args, **kwargs):
            observed.append((pipeline.JOB["step"], pipeline.JOB["batch_started_at"], list(pipeline.JOB["completed_steps"])))
            return original(*args, **kwargs)

        with patch.object(pipeline, "run_agent", side_effect=observe):
            r = pipeline.run_pipeline()
        self.assertTrue(r["ok"], r)
        self.assertEqual(pipeline.JOB["completed_steps"], ["lifecycle", "digest", "consolidate", "review", "compact", "rollup"])
        self.assertEqual(pipeline.JOB["batch_counts"]["digest"], 1)
        self.assertEqual(pipeline.JOB["progress"]["digests"], 1)
        self.assertIsNone(pipeline.JOB["batch_started_at"])
        self.assertTrue(observed)
        self.assertTrue(all(started and stage not in done for stage, started, done in observed))
        self.assertEqual((r["digests"], r["consolidations"], r["ops"]["add"]), (1, 1, 1))
        digest_prompt = next(p for p in self.prompts() if "写摘要" in p)
        self.assertTrue(digest_prompt.startswith(adapters.MEMORY_AGENT_MARK))
        self.assertIn("→ Read: a.py", digest_prompt)
        self.assertNotIn("SECRET FILE BODY", digest_prompt)
        self.assertNotIn("就一句", digest_prompt)  # sessions with fewer than 2 user messages are skipped

        c = store.conn()
        m = c.execute("SELECT * FROM memories").fetchone()
        self.assertEqual((m["content"], m["origin"]), ("始终用中文回复", "explicit"))
        self.assertEqual(c.execute("SELECT consumed_at IS NOT NULL FROM digests").fetchone()[0], 1)

        with patch.object(pipeline, "run_agent", side_effect=AssertionError("unchanged input must not call a model")):
            again = pipeline.run_pipeline()
        self.assertTrue(again["skipped"])
        self.assertEqual((again["digests"], again["consolidations"]), (0, 0))

        self.write_session("s1", msg("user", "记住要中文"), msg("assistant", "好的"))
        store.scan()
        r = pipeline.run_pipeline()
        self.assertEqual((r["digests"], r["ops"]["confirm"]), (1, 1))
        self.assertIn("接续", [p for p in self.prompts() if "写摘要" in p][-1])
        self.assertEqual([x[0] for x in c.execute("SELECT from_seq FROM digests ORDER BY id")], [0, 4])
        self.assertEqual(mem.source_count(c, m["id"]), 1)
        c.close()

    def test_projects_follow_the_launch_directory_and_the_digest(self):
        ws = self.src / "ws"
        for repo in ("alpha", "beta"):
            (ws / repo / ".git").mkdir(parents=True)
        at = lambda r, d: {**r, "cwd": str(d)}
        tool = {"type": "tool_use", "name": "Bash", "input": {"command": "make"}}
        self.write_session("s1", at(msg("user", "看看 alpha"), ws), *[at(msg("assistant", [tool]), ws / "alpha")] * 3,
                           at(msg("user", "以后都用中文回复"), ws / "alpha"), at(msg("assistant", "以后每天提交一次"), ws / "alpha"))
        store.scan()
        c = store.conn()
        s = c.execute("SELECT * FROM sessions").fetchone()
        self.assertEqual((s["project"], s["cwd"]), ("ws", str(ws)))  # where it started, not where it ended
        self.assertEqual(pipeline.digest_projects(c, s, [], "nope"), ["ws"])
        self.assertEqual(pipeline.digest_projects(c, s, [], "beta"), ["beta", "ws"])

        (self.src / "reply.json").write_text(json.dumps({
            "digest": {"digests": [{"session": "S1", "project": "alpha", "digest": "目标：改 alpha\n用户原话：「以后都用中文回复」「以后每天提交一次」"}]},
            "consolidate": {"ops": [
                {"op": "add", "scope": "project:bogus", "content": "用中文回复", "origin": "explicit", "evidence": [{"input": "D1", "quote": "「以后都用中文回复」"}]},
                {"op": "add", "scope": "project:beta", "content": "每天提交", "origin": "explicit", "evidence": [{"input": "D1", "quote": "「以后每天提交一次」"}]}]},
        }, ensure_ascii=False))
        cfg = store.config()
        self.assertEqual(pipeline.digest_step(cfg, "manual"), {"sessions": 1, "digests": 1, "skipped": 0})
        self.assertIn("project=ws · 涉及：alpha", self.prompts()[-1])
        d = c.execute("SELECT * FROM digests").fetchone()
        self.assertEqual((d["project"], json.loads(d["projects"])), ("alpha", ["alpha", "ws"]))

        pipeline.consolidate_step(cfg, "manual")
        rows = {m["content"]: m for m in c.execute("SELECT * FROM memories")}
        self.assertIn("project=alpha · 涉及：ws", self.prompts()[-1])
        self.assertEqual((rows["用中文回复"]["scope"], rows["用中文回复"]["origin"]), ("project:alpha", "explicit"))
        # quoted in the digest as the user's, but only the assistant said it
        self.assertEqual((rows["每天提交"]["scope"], rows["每天提交"]["origin"]), ("project:alpha", "inferred"))
        verified = {e["quote"]: e["verified"] for e in c.execute("SELECT * FROM evidence")}
        self.assertEqual(sorted(verified.values()), [mem.IN_INPUT, mem.USER_WORDS])

        self.write_session("s1", at(msg("user", "跑一下测试"), ws), at(msg("user", "好了"), ws))
        store.scan()
        (self.src / "reply.json").write_text(json.dumps({"digest": {"digests": [{"session": "S1", "skip": True}]}}))
        self.assertEqual(pipeline.digest_step(cfg, "manual"), {"sessions": 1, "digests": 0, "skipped": 1})
        self.assertIn("前文摘要：\n目标：改 alpha", self.prompts()[-1])
        self.assertEqual(c.execute("SELECT COUNT(*) FROM digests").fetchone()[0], 1)
        self.assertEqual(c.execute("SELECT digested_seq FROM sessions").fetchone()[0], 7)
        self.assertIsNone(pipeline.digest_step(cfg, "manual"))
        c.close()

    def test_review_checks_memories_against_evidence_and_later_sessions(self):
        self.write_session("s1", msg("user", "以后都用中文回复"), msg("user", "好"))
        store.scan()
        cfg = store.config()
        pipeline.digest_step(cfg, "manual")
        pipeline.consolidate_step(cfg, "manual")
        c = store.conn()
        m = c.execute("SELECT * FROM memories").fetchone()
        self.assertEqual(pipeline.review_due(c, cfg), [])  # just written, so just judged
        c.execute("UPDATE memories SET reviewed_at=NULL, kind='environment', origin='inferred'")
        c.execute("INSERT INTO digests(session_id, project, from_seq, to_seq, ts_end, body, created_at) VALUES('claude:proj/s2', 'proj', 0, 1, ?, '后来改成英文回复', ?)",
                  (adapters.now_iso(), adapters.now_iso()))
        c.commit()
        self.assertEqual(len(pipeline.review_due(c, cfg)), 1)
        self.assertTrue(pipeline.should_review(c, cfg, "auto"))

        (self.src / "reply.json").write_text(json.dumps({"review": {"ops": [{"op": "retire", "id": "M1", "reason": "后来改成英文", "evidence": [{"input": "D2", "quote": "后来改成英文回复"}]}]}}, ensure_ascii=False))
        r = pipeline.review_step(cfg, "manual")
        self.assertEqual((r["reviewed"], r["retire"]), (1, 1))
        prompt = self.prompts()[-1]
        self.assertIn("M1 [environment] global · 语言：始终用中文回复（最近确认 2026-10-01，推断，缺别名，缺用途，写入 0 天来没被用到过）", prompt)
        self.assertIn("证据：「以后都用中文回复」（D1）", prompt)
        self.assertIn("### D2 · 会话摘要", prompt)
        self.assertIn("## 用户删除或归档过的记忆\n", prompt)
        self.assertEqual(mem.get(c, m["id"])["status"], "retired")
        self.assertIsNone(pipeline.review_step(cfg, "manual"))
        self.assertFalse(pipeline.should_review(c, cfg, "auto"))
        c.close()

    def test_a_scope_can_be_reviewed_before_it_is_due_and_tags_filled_in(self):
        self.write_session("s1", msg("user", "以后都用中文回复"), msg("user", "好"))
        store.scan()
        cfg = store.config()
        pipeline.digest_step(cfg, "manual")
        pipeline.consolidate_step(cfg, "manual")
        c = store.conn()
        m = c.execute("SELECT * FROM memories").fetchone()
        self.assertEqual(pipeline.review_due(c, cfg), [])
        self.assertIsNone(pipeline.review_step(cfg, "manual", "project:elsewhere"))
        (self.src / "reply.json").write_text(json.dumps({"review": {"ops": [{"op": "keep", "id": "M1"}]},
                                                         "tags": {"tags": {"M1": {"when": "每次", "aliases": ["Chinese"]}}}}, ensure_ascii=False))
        self.assertEqual(pipeline.review_step(cfg, "manual", m["scope"])["reviewed"], 1)
        self.assertEqual(pipeline.alias_step(cfg), {"tagged": 1, "asked": 1})
        self.assertIn("M1 [default] global · 语言：始终用中文回复", self.prompts()[-1])
        m = mem.get(c, m["id"])
        self.assertEqual((m["applies"], mem.aliases_of(m)), (mem.ALWAYS, ["Chinese"]))
        self.assertEqual(pipeline.alias_step(cfg), {"tagged": 0})
        c.close()

    def test_redigest_drops_recent_digests_and_keeps_memories(self):
        self.write_session("s1", msg("user", "以后都用中文回复", adapters.now_iso()), msg("user", "好", adapters.now_iso()))
        store.scan()
        cfg = store.config()
        c = store.conn()
        c.execute("UPDATE sessions SET updated_at=?", (mem.iso_days_before(adapters.now_iso(), 1),))  # idle, inside the window
        c.commit()
        pipeline.digest_step(cfg, "manual")
        pipeline.consolidate_step(cfg, "manual")
        store.update_config({"summarize_since_days": 14})
        self.assertEqual(pipeline.redigest(c, store.config()), {"sessions": 1, "digests": 1})
        self.assertEqual(c.execute("SELECT digested_seq FROM sessions").fetchone()[0], -1)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 1)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 1)
        c.commit()
        self.assertEqual(pipeline.digest_step(store.config(), "manual")["digests"], 1)
        c.close()

    def test_consolidation_takes_a_few_digests_per_call_and_keeps_the_answer(self):
        for i in range(3):
            self.write_session(f"s{i}", msg("user", "以后都用中文回复"), msg("user", f"第 {i} 个"))
        store.scan()
        store.update_config({"pipeline": {"consolidate_max_inputs": 2}})
        cfg = store.config()
        while pipeline.digest_step(cfg, "manual"):
            pass
        c = store.conn()
        self.assertEqual(len(pipeline.pending_inputs(c)), 3)
        self.assertEqual(pipeline.consolidate_step(cfg, "manual")["inputs"], 2)
        self.assertEqual(pipeline.consolidate_step(cfg, "manual")["inputs"], 1)
        out = c.execute("SELECT output FROM batches WHERE kind='consolidate' ORDER BY id").fetchone()[0]
        self.assertEqual(json.loads(out)["ops"][0]["op"], "add")
        c.close()

    def trace(self, query):
        c = store.conn()
        try:
            return diagnose.trace(c, store.config(), query)
        finally:
            c.close()

    def test_trace_follows_a_sentence_through_the_pipeline(self):
        self.write_session("s1", msg("user", "以后都用中文回复"), msg("user", "好"))
        store.scan()
        self.assertIn("结论：断在摘要：已经满足摘要条件，还没轮到：自动更新是关的", self.trace("以后都用中文回复"))
        pipeline.digest_step(store.config(), "manual")
        out = self.trace("以后都用中文回复")
        self.assertIn("1 摘要 ✓", out)
        self.assertIn("结论：还没走到合并：摘要还没合并", out)
        pipeline.consolidate_step(store.config(), "manual")
        c = store.conn()
        batch = c.execute("SELECT * FROM batches WHERE kind='consolidate'").fetchone()
        trace = json.loads(batch["trace"])
        self.assertEqual(c.execute("SELECT consumed_batch FROM digests").fetchone()[0], batch["id"])
        self.assertEqual(trace["inputs"], {"D1": {"digest": 1}})
        self.assertEqual([(r["op"], r["outcome"], r["inputs"]) for r in trace["results"]], [("add", "add", ["D1"])])
        self.assertNotIn("results", json.loads(batch["stats"]))
        mid = trace["results"][0]["memory"]
        c.close()
        out = self.trace("以后都用中文回复")
        self.assertIn(f"批次 {batch['id']}", out)
        self.assertIn("add 语言 → 已新增", out)
        self.assertIn(f"结论：记住了：‹{mid[:8]}›「语言」", out)
        memory = self.trace(mid[:8])
        self.assertIn("用户原话", memory)
        self.assertIn(f"批次 {batch['id']}", memory)

    def test_consolidation_rolls_back_bad_output_and_retries(self):
        self.write_session("s1", msg("user", "以后都用中文回复"), msg("user", "好"))
        store.scan()
        cfg = store.config()
        pipeline.digest_step(cfg, "manual")
        good = {"op": "add", "content": "中文", "evidence": [{"input": "D1", "quote": "中文"}]}
        bad = {"op": "add", "content": "无证据"}
        c = store.conn()
        self.addCleanup(c.close)
        for result in ({}, {"ops": {}}, {"ops": [bad]}, {"ops": [good, bad]}):
            with patch.object(pipeline, "run_agent", return_value=result), self.assertRaises(ValueError):
                pipeline.consolidate_step(cfg, "manual")
            self.assertEqual(len(pipeline.pending_inputs(c)), 1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 0)
        with patch.object(pipeline, "run_agent", return_value={"ops": [good]}):
            self.assertEqual(pipeline.consolidate_step(cfg, "manual")["add"], 1)
        self.assertFalse(pipeline.pending_inputs(c))

    def test_automation_and_relays_cannot_authorize_writes(self):
        now = adapters.now_iso()
        messages = ["【说明】\n你是用户的常驻 agent。记住安排", "（这是用户的常驻 agent 转交）记住安排",
                    "<paseo-system>记住安排", "【定时醒来】记住安排", "记住偏好"]
        self.write_session("one", *(msg("user", s, now) for s in messages))
        c = store.conn()
        self.addCleanup(c.close)
        with self.assertRaises(ValueError):
            remember.locate(c, "记住安排", session="one")
        self.assertEqual(pipeline.user_text(c, "claude:proj/one", 0, 10), "记住偏好")
        inp = {**session_input(text="用户说「记住安排」"), **pipeline.message_context(c, "claude:proj/one", 0, 10)}
        op = {"op": "add", "origin": "explicit", "content": "记住安排",
              "evidence": [{"input": "D1", "quote": "用户说「记住安排」"}]}
        stats = mem.apply_ops(c, store.config(), [op], {"D1": inp}, {}, None)
        self.assertEqual(stats["results"][0]["outcome"], "noop")

    def test_match_requires_the_right_session_or_unique_project(self):
        now = adapters.now_iso()
        for name in ("one", "two"):
            self.write_session(name, msg("user", "请记住中文回复", now))
        c = store.conn()
        self.addCleanup(c.close)
        with self.assertRaisesRegex(ValueError, "多个会话"):
            remember.locate(c, "请记住中文回复", "/w/proj")
        with self.assertRaises(ValueError):
            remember.locate(c, "请记住中文回复", "/w/other")
        with self.assertRaises(ValueError):
            remember.locate(c, "请记住中文回复", session="missing")
        self.assertEqual(remember.locate(c, "请记住中文回复", session="one")["session_id"], "claude:proj/one")

    def test_trace_names_the_step_that_dropped_it(self):
        (self.src / "reply.json").write_text(json.dumps({"consolidate": {"ops": []}}, ensure_ascii=False))
        self.write_session("s1", msg("user", "以后都用中文回复"), msg("user", "好"))
        store.scan()
        pipeline.digest_step(store.config(), "manual")
        pipeline.consolidate_step(store.config(), "manual")
        out = self.trace("以后都用中文回复")
        self.assertIn("模型没有为这句话做操作", out)
        self.assertIn("结论：断在合并", out)
        now = adapters.now_iso()
        self.write_session("live", msg("user", "正在进行的一句话", now), msg("user", "第二句", now))
        store.scan()
        self.assertIn("会话还在进行", self.trace("正在进行的一句话"))
        self.assertIn("没有在会话里找到", self.trace("从来没说过的内容xyz"))

    def test_cases_replay_without_writing_memory(self):
        self.write_session("s1", msg("user", "以后都用中文回复"), msg("user", "好"))
        store.scan()
        pipeline.digest_step(store.config(), "manual")
        c = store.conn()
        with self.assertRaises(ValueError):
            replay.add_case(c, "从来没说过的话xyz", "record")
        keep = replay.add_case(c, "以后都用中文回复", "record", note="长期偏好")
        not_user = replay.add_case(c, "以后都用中文回复", "skip", ["user"])
        never = replay.add_case(c, "以后都用中文回复", "skip")
        self.assertEqual((keep["digest_id"], keep["statement"]), (1, "以后都用中文回复"))
        self.assertIn("#1 应该记：「以后都用中文回复」 · 长期偏好", replay.list_cases(c))
        run = replay.run_replay(c, store.config(), instructions="试用的规则")
        self.assertEqual({r["case"]: r["ok"] for r in run["results"]}, {keep["id"]: True, not_user["id"]: True, never["id"]: False})
        self.assertEqual(len([p for p in self.prompts() if "维护这台机器上" in p]), 1)  # one call for the shared digest
        self.assertIn("试用的规则", self.prompts()[-1])
        self.assertIn("## 已有记忆\n（暂无）", self.prompts()[-1])
        self.assertEqual(c.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 0)
        text = replay.report(c, run)
        self.assertIn("通过 2/3", text)
        self.assertIn("✗ #3 不应该记", text)
        run2 = replay.run_replay(c, store.config(), [never["id"]])
        self.assertIn("上一次", replay.report(c, run2))
        replay.remove_case(c, never["id"])
        self.assertNotIn("#3", replay.list_cases(c))
        c.close()

    def remember(self, said, reply, content="小红书看到有意思的帖子就收藏"):
        (self.src / "reply.json").write_text(json.dumps({"consolidate": reply}, ensure_ascii=False))
        c = store.conn()
        try:
            out = remember.submit(c, store.config(), {"content": content, "said": said, "cwd": "/w/proj", "agent": "claude"})
            c.commit()
            remember.process_pending()
            return out["id"], remember.status(c, out["id"])
        finally:
            c.close()

    def test_remember_request_is_checked_against_the_users_words_and_handled_at_once(self):
        now = adapters.now_iso()
        self.write_session("live", msg("user", "去逛逛小红书", now), msg("assistant", "好的", now),
                           msg("user", "你觉得有意思的，直接给我点个收藏，记住这个", now))
        c = store.conn()
        with self.assertRaises(ValueError):  # the user never said it
            remember.submit(c, store.config(), {"content": "可以随便点赞", "said": "可以随便点赞"})
        c.close()
        add = {"ops": [{"op": "add", "kind": "user", "scope": "global", "title": "小红书可直接收藏", "content": "浏览小红书时可直接收藏有意思的帖子",
                        "origin": "explicit", "evidence": [{"input": "R1", "quote": "用户原话：「你觉得有意思的，直接给我点个收藏，记住这个」"}]}]}
        rid, st = self.remember("直接给我点个收藏", add)
        self.assertEqual(st["status"], "done")
        self.assertIn("已记住：‹", st["text"])
        prompt = self.prompts()[-1]
        self.assertIn("### R1 · 用户要求记住", prompt)
        self.assertIn("agent 转述的要点：小红书看到有意思的帖子就收藏", prompt)
        self.assertIn("user: 去逛逛小红书", prompt)
        c = store.conn()
        m = c.execute("SELECT * FROM memories").fetchone()
        self.assertEqual((m["status"], m["origin"]), ("active", "explicit"))
        self.assertEqual(c.execute("SELECT verified FROM evidence").fetchone()[0], 2)
        session = c.execute("SELECT digested_seq FROM sessions").fetchone()[0]
        c.close()
        self.assertEqual(session, -1)  # nothing waited for the session to go idle
        out = self.trace("你觉得有意思的，直接给我点个收藏")
        self.assertIn(f"0 用户要求记住 · 请求 #{rid}", out)
        self.assertIn("结论：记住了：", out)

    def test_forget_archives_what_the_user_named_and_lists_what_rests_on_the_same_words(self):
        now = adapters.now_iso()
        self.write_session("live", msg("user", "以后都用中文回复", now))
        store.scan()
        c = store.conn()
        inputs = {"D1": {**session_input("claude:-proj/live", "用户原话：「以后都用中文回复」"), "projects": ["proj"]}}
        mem.apply_ops(c, store.config(), [
            {"op": "add", "kind": "user", "title": "中文", "content": "始终用中文回复", "evidence": [{"input": "D1", "quote": "以后都用中文回复"}]},
            {"op": "add", "kind": "practice", "title": "文档用中文", "content": "文档也用中文写", "evidence": [{"input": "D1", "quote": "以后都用中文回复"}]},
        ], inputs, {}, None)
        lang = c.execute("SELECT id FROM memories WHERE title='中文'").fetchone()[0]
        docs = c.execute("SELECT id FROM memories WHERE title='文档用中文'").fetchone()[0]
        c.commit()
        with self.assertRaises(ValueError):  # the user never said so
            forget.forget(c, store.config(), {"ids": [lang[:8]], "said": "这条记忆删掉"})
        self.write_session("live", msg("user", "把用中文那条忘掉吧，现在改英文了", now))
        out = forget.forget(c, store.config(), {"ids": [lang[:8]], "said": "把用中文那条忘掉吧", "agent": "claude"})
        self.assertEqual(out["ids"], [lang])
        self.assertIn("已忘掉", out["text"])
        self.assertIn(f"‹{docs[:8]}›「文档用中文」", out["text"])  # same words, so ask
        m = mem.get(c, lang)
        self.assertEqual(m["status"], "archived")
        self.assertIn("用户在会话里要求忘掉：「把用中文那条忘掉吧」", mem.status_note(c, m))
        self.assertEqual([r["title"] for r in mem.rejected_by_user(c)], ["中文"])  # a lesson now
        self.assertEqual(mem.get(c, docs)["status"], "active")
        self.assertIn("已经不是有效记忆", forget.forget(c, store.config(), {"ids": [lang[:8]], "said": "把用中文那条忘掉吧"})["text"])
        c.close()

    def test_a_declined_request_goes_to_the_user_not_away(self):
        now = adapters.now_iso()
        self.write_session("live", msg("user", "记住我昨天头疼", now), msg("user", "好", now))
        decline = {"ops": [{"op": "decline", "input": "R1", "reason": "健康信息属于隐私", "kind": "user", "title": "头疼"}]}
        _, st = self.remember("记住我昨天头疼", decline, content="用户昨天头疼")
        self.assertEqual(st["status"], "review")
        self.assertIn("健康信息属于隐私", st["text"])
        c = store.conn()
        m = c.execute("SELECT * FROM memories").fetchone()
        self.assertEqual((m["status"], m["title"], m["kind"]), ("review", "头疼", "user"))
        self.assertEqual(mem.status_note(c, m), "用户要求记住，模型认为不该记：健康信息属于隐私")
        c.close()
        _, st = self.remember("记住我昨天头疼", {"ops": []}, content="用户昨天头疼")  # the model ignored it
        self.assertEqual(st["status"], "review")
        self.assertIn("模型没有处理这条请求", st["text"])

    def test_sessions_in_progress_wait(self):
        now = adapters.now_iso()
        self.write_session("live", msg("user", "第一句", now), msg("user", "第二句", now))
        store.scan()
        c = store.conn()
        eligible, waiting = pipeline.digest_candidates(c, store.config())
        c.close()
        self.assertEqual((len(eligible), waiting), (0, 1))
        self.assertFalse(pipeline.has_pending_work())
        self.assertTrue(store.scan()["unchanged"])
        later = mem.iso_days_before(now, -1)
        with patch.object(pipeline, "now_iso", return_value=later):
            self.assertTrue(pipeline.has_pending_work())

    def test_agent_memories_and_instruction_files_are_shown_not_recorded(self):
        import app
        mdir = self.src / "-w-proj" / "memory"
        mdir.mkdir(parents=True)
        (mdir / "lang.md").write_text("---\ndescription: 语言\n---\n用户说以后都用中文回复\n")
        repo = self.src / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "AGENTS.md").write_text("Python 一律用 uv")
        (self.src / "global.md").write_text("回复用中文")
        (self.src / "rules.md").write_text("派活只用 hand_off")
        (self.src / "elsewhere.md").write_text("别的项目的规矩")
        store.update_config({"instruction_files": [str(self.src / "global.md"), str(self.src / "missing.md"),
                                                   {"path": str(self.src / "rules.md"), "project": "repo"},
                                                   {"path": str(self.src / "elsewhere.md"), "project": "other"}],
                             "sources": {"claude": {"kind": "claude", "enabled": True, "path": str(self.src)},
                                         "cm": {"kind": "claude-memory", "enabled": True, "path": str(self.src)}}})
        store.scan()
        c = store.conn()
        self.assertEqual(pipeline.pending_inputs(c), [])
        with patch.object(pipeline, "run_agent", side_effect=AssertionError("agent memories are not consolidated")):
            self.assertTrue(pipeline.run_pipeline()["skipped"])

        self.write_session("s1", {**msg("user", "以后都用中文回复"), "cwd": str(repo)}, {**msg("user", "好"), "cwd": str(repo)})
        store.scan()
        self.assertTrue(pipeline.run_pipeline()["ok"])
        prompt = [p for p in self.prompts() if "维护这台机器上" in p][-1]
        self.assertIn("回复用中文", prompt)
        self.assertIn("Python 一律用 uv", prompt)
        self.assertIn("派活只用 hand_off", prompt)  # configured for this project
        self.assertNotIn("别的项目的规矩", prompt)
        self.assertNotIn("用户说以后都用中文回复", prompt)
        shown = app.agent_memory(c)
        self.assertEqual([x["title"] for x in shown["imports"]], ["语言"])
        self.assertEqual([(d["scope"], Path(d["path"]).name) for d in shown["instructions"]],
                         [("global", "global.md"), ("repo", "rules.md"), ("other", "elsewhere.md"), ("repo", "AGENTS.md")])
        c.close()

    def test_auto_mode_waits_for_enough_inputs(self):
        self.write_session("s1", msg("user", "以后都用中文回复"), msg("user", "好"))
        store.scan()
        c = store.conn()
        pipeline.digest_step(store.config(), "auto")
        cfg = store.config()
        c.execute("INSERT INTO batches(kind, trigger, started_at, finished_at, status) VALUES('consolidate','auto',?,?, 'ok')",
                  (adapters.now_iso(), adapters.now_iso()))
        c.commit()
        self.assertFalse(pipeline.should_consolidate(c, cfg, "auto"))  # 1 input, consolidated recently
        self.assertTrue(pipeline.should_consolidate(c, cfg, "manual"))
        c.close()

    def test_delete_session_forgets_it(self):
        self.write_session("s1", msg("user", "以后都用中文回复"), msg("user", "好"))
        store.scan()
        pipeline.run_pipeline()
        c = store.conn()
        m = c.execute("SELECT * FROM memories").fetchone()
        self.assertEqual(mem.delete_session(c, "claude:proj/s1"), {"review": 1})
        c.commit()
        self.assertEqual(mem.get(c, m["id"])["status"], "review")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM digests").fetchone()[0], 0)
        self.write_session("s1", msg("user", "又说了一句"))
        store.scan(reindex=True)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        c.close()

    def test_rollups_for_old_weeks(self):
        self.write_session("s1", msg("user", "以后都用中文回复"), msg("user", "好"))
        store.scan()
        pipeline.digest_step(store.config(), "manual")
        c = store.conn()
        cfg = store.config()
        week = ("week", "2026-09-28", "proj")  # the session ran on 2026-10-01
        self.assertEqual(pipeline.due_rollups(c, cfg, now="2026-10-15T00:00:00.000Z"), [])  # week ended < 14 days before
        due = pipeline.due_rollups(c, cfg, now="2026-10-30T00:00:00.000Z")
        self.assertEqual([(d["period"], d["period_start"], d["project"]) for d in due], [week])
        pipeline.rollup_step(cfg, "manual")
        r = c.execute("SELECT * FROM rollups").fetchone()
        self.assertEqual((r["period"], r["period_start"], r["project"]), week)
        self.assertEqual((r["body"], json.loads(r["session_ids"])), ("这一周做了测试", ["claude:proj/s1"]))
        self.assertEqual(pipeline.due_rollups(c, cfg, now="2026-10-30T00:00:00.000Z"), [])
        c.close()

    def test_failed_agent_leaves_inputs_pending(self):
        self.write_session("s1", msg("user", "以后都用中文回复"), msg("user", "好"))
        store.scan()
        pipeline.digest_step(store.config(), "manual")
        store.update_config({"memory_agent_command": f"{sys.executable} -c 'import sys; sys.exit(3)'"})
        r = pipeline.run_pipeline()
        self.assertFalse(r["ok"])
        self.assertEqual(pipeline.JOB["step"], "consolidate")
        self.assertNotIn("consolidate", pipeline.JOB["completed_steps"])
        self.assertIsNone(pipeline.JOB["batch_started_at"])
        self.assertFalse(pipeline.JOB["running"])
        c = store.conn()
        self.assertEqual(len(pipeline.pending_inputs(c)), 1)
        self.assertEqual(c.execute("SELECT status FROM batches ORDER BY id DESC").fetchone()[0], "error")
        c.close()


class NamingTest(unittest.TestCase):
    def setUp(self):
        reset_data()
        self.root = TMP / self.id().rsplit(".", 1)[1]
        shutil.rmtree(self.root, ignore_errors=True)
        store._project_cache.clear()

    def test_project_name_prefers_git_root_then_skips_generic_dirs(self):
        (self.root / "orca" / ".git").mkdir(parents=True)
        (self.root / "orca" / "src" / "main" / "runtime").mkdir(parents=True)
        (self.root / "ctx-bench" / "docs").mkdir(parents=True)
        self.assertEqual(store.project_name(str(self.root / "orca" / "src" / "main" / "runtime")), "orca")
        self.assertEqual(store.project_name(str(self.root / "ctx-bench" / "docs")), "ctx-bench")
        self.assertEqual(store.project_name(str(self.root / "ctx-bench")), "ctx-bench")
        self.assertEqual(store.project_name("/somewhere/not/here"), "here")

    def test_title_from_relayed_messages(self):
        relayed = '<paseo-system version="1" kind="agent-message" source-agent-title="参谋长">\n任务：追加一行 &quot;from codex&quot;\n\n目标：先确认\n</paseo-system>'
        handoff = "<chat-history-summary>\nChat history from a previous Paseo agent.\nSource agent: 比较 orca 和 paseo\n[User] 你好"
        self.assertEqual(store.title_from(relayed), '任务：追加一行 "from codex"')
        self.assertEqual(store.title_from(handoff), "比较 orca 和 paseo")
        self.assertEqual(store.title_from("修一下登录 bug"), "修一下登录 bug")

    def test_renamed_project_carries_memories(self):
        cwd = self.root / "ctx-bench" / "docs"
        cwd.mkdir(parents=True)
        c = store.conn()
        c.execute("INSERT INTO sessions(id, source, project, cwd, title) VALUES('claude:s', 'claude', 'docs', ?, '<paseo-system x=\"1\">')", (str(cwd),))
        c.execute("INSERT INTO events(id, session_id, seq, sub, ts, role, kind, body) VALUES('claude:s:0:0', 'claude:s', 0, 0, '', 'user', 'message', '<paseo-system x=\"1\">\n任务：写实验计划\n</paseo-system>')")
        c.execute("INSERT INTO digests(session_id, project, from_seq, to_seq, body) VALUES('claude:s', 'docs', 0, 0, 'x')")
        mid = mem.create_memory(c, "model", "add", None, scope="project:docs", content="实验计划在 docs 里")
        stats = store.refresh_derived(c)
        self.assertEqual(stats, {"renamed": 1, "retitled": 1})
        self.assertEqual(tuple(c.execute("SELECT project, title FROM sessions").fetchone()), ("ctx-bench", "任务：写实验计划"))
        self.assertEqual(c.execute("SELECT project FROM digests").fetchone()[0], "ctx-bench")
        self.assertEqual(mem.get(c, mid)["scope"], "project:ctx-bench")
        self.assertEqual(c.execute("SELECT op, actor FROM memory_versions ORDER BY id DESC").fetchone()[:], ("rescope", "system"))
        self.assertEqual(store.refresh_derived(c), {"renamed": 0, "retitled": 0})
        c.close()


class HelpersTest(unittest.TestCase):
    def test_custom_stage_instructions(self):
        cfg = store.normalize({"digest_instructions": "保留错误原因", "consolidate_instructions": "优先记录用户偏好"})
        for stage, base in [("digest", pipeline.DIGEST_PROMPT), ("consolidate", pipeline.CONSOLIDATE_PROMPT),
                            ("compact", pipeline.COMPACT_PROMPT), ("rollup", pipeline.ROLLUP_PROMPT)]:
            prompt = pipeline.stage_prompt(cfg, stage, base)
            self.assertTrue(prompt.startswith(adapters.MEMORY_AGENT_MARK))
            self.assertIn(base, prompt)
            extra = cfg[stage + "_instructions"]
            if extra:
                self.assertIn(extra, prompt)
                self.assertIn("JSON", prompt)
            else:
                self.assertEqual(prompt, base)
        self.assertNotIn("优先记录用户偏好", pipeline.stage_prompt(cfg, "digest", pipeline.DIGEST_PROMPT))
        self.assertEqual(store.normalize({"digest_instructions": None})["digest_instructions"], "")

    def test_parse_agent_output(self):
        inner = {"ops": [{"op": "noop"}]}
        envelope = {"type": "result", "is_error": False, "result": "好的：\n```json\n" + json.dumps(inner) + "\n```"}
        self.assertEqual(agent.parse_agent_output(json.dumps(envelope)), inner)
        self.assertEqual(agent.parse_agent_output("结果 " + json.dumps(inner) + " 完"), inner)
        with self.assertRaises(RuntimeError):
            agent.parse_agent_output(json.dumps({"type": "result", "is_error": True, "result": "rate limited"}))

    def test_run_agent_decodes_stdout_separately_from_truncated_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(agent, "AGENT_WORKDIR", Path(tmp)):
            script = Path(tmp) / "fake_agent.py"
            script.write_text("import sys\n"
                              "assert sys.stdin.buffer.read().decode('utf-8') == '中文提示'\n"
                              "sys.stderr.buffer.write(b'x' * 65665 + '中'.encode('utf-8')[:2])\n"
                              "sys.stdout.buffer.write('{\"digest\":\"中文摘要\"}'.encode('utf-8'))\n")
            command = shlex.join([sys.executable, str(script)])
            self.assertEqual(agent.run_agent(command, "中文提示", 10), {"digest": "中文摘要"})
            with script.open("a") as f:
                f.write("sys.exit(7)\n")
            with self.assertRaisesRegex(RuntimeError, "model command exit 7") as error:
                agent.run_agent(command, "中文提示", 10)
            self.assertIn("\ufffd", str(error.exception))

    def test_run_agent_rejects_corrupt_stdout_without_replacing_memory_content(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(agent, "AGENT_WORKDIR", Path(tmp)):
            script = Path(tmp) / "fake_agent.py"
            script.write_text("import sys\nsys.stdout.buffer.write(b'{\"digest\":\"\\xff\"}')\n")
            with self.assertRaisesRegex(RuntimeError, "stdout.*UTF-8"):
                agent.run_agent(shlex.join([sys.executable, str(script)]), "", 10)

    def test_tool_runs_collapse_in_context(self):
        rows = [{"seq": i, "ts": "", "role": "assistant", "kind": "tool_call", "body": f"Bash: step {i}"} for i in range(3)]
        rows.append({"seq": 3, "ts": "2026-10-30T01:00:00Z", "role": "assistant", "kind": "message", "body": "done"})
        self.assertEqual([u[:2] for u in pipeline.context_units(rows)], [
            (2, "  → 3 次工具调用：Bash: step 0; Bash: step 1; Bash: step 2"),
            (3, "[2026-10-30 01:00] assistant: done"),
        ])


if __name__ == "__main__":
    unittest.main()
