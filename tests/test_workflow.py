"""Integration checks for the intake boundary and the resumable digest queue."""
import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests._sandbox import reset_data
import adapters
import app
import digest_queue as queue
import intake
import memory
import model_api
import pipeline
import remember
import store


def message(text, **extra):
    return {"role": "user", "content": text, **extra}


def answer(prompt):
    return {"digests": [{"session": alias, "digest": "Summary " + alias, "learn": False}
                        for alias in re.findall(r"^### (S\d+)", prompt, re.M)]}


class Workflow(unittest.TestCase):
    def setUp(self):
        reset_data()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.spec = {"kind": "jsonl", "enabled": True, "path": str(self.path)}
        self.cfg = store.update_config({"model_provider": "api", "api_model": "memory", "digest_api_model": "digest",
                                        "pipeline": {"digest_idle_minutes": 0, "digest_min_user_messages": 1},
                                        "sources": {"work": self.spec}})
        self.c = store.conn()
        self.addCleanup(self.c.close)
        self.calls = []

    def write(self, name, *rows):
        with (self.path / f"{name}.jsonl").open("a") as f:
            for row in rows:
                f.write(json.dumps(row if isinstance(row, dict) else message(row)) + "\n")

    def scan(self, **kwargs):
        r = store.scan(**kwargs)
        self.assertFalse(r["errors"])
        return r

    def update(self, **kwargs):
        self.cfg = store.update_config(kwargs)

    def count(self, table):
        return self.c.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]

    def prepare(self, n=3, **limits):
        self.update(history_mode="all", pipeline=limits)
        for i in range(n):
            self.write(str(i), message("UniqueMessage-" + str(i), timestamp=adapters.now_iso()))
        self.scan()

    def run_job(self, handler=answer, trigger="manual"):
        def run(model, prompt, timeout):
            self.calls.append((model.name, prompt))
            if "会话写摘要" in prompt:
                return handler(prompt)
            if "维护这台机器上" in prompt:
                return {"ops": []}
            return {"summary": "weekly"}
        with patch.object(pipeline, "run_agent", side_effect=run):
            result = pipeline.run_pipeline(trigger)
        self.assertTrue(result["ok"], result)
        return result

    def queue(self):
        return queue.snapshot(self.c)


class DigestQueueTest(Workflow):
    def test_invalid_session_does_not_block_later_sessions_or_duplicate_digests(self):
        self.prepare(digest_batch_sessions=1)
        ordered = [s["id"] for s in pipeline.digest_candidates(self.c, self.cfg)[0]]
        bad = "UniqueMessage-" + ordered[1][-1]
        def broken(prompt):
            if bad in prompt:
                raise RuntimeError("invalid result")
            return answer(prompt)
        result = self.run_job(broken)
        self.assertEqual(result["digests"], 2)
        self.assertEqual(result["digest_failures"], 1)
        snapshot = self.queue()
        self.assertEqual((snapshot["state"], snapshot["done"], snapshot["failed"]), ("partial", 2, 1))
        self.assertEqual(snapshot["errors"][0]["session_id"], ordered[1])
        self.assertEqual(self.count("digests"), 2)
        self.assertFalse(pipeline.has_pending_work())
        self.write("later", "A new conversation")
        self.scan()
        self.calls.clear()
        self.run_job(trigger="retry")
        self.assertEqual(len(self.calls), 1)
        self.assertIn(bad, self.calls[0][1])
        self.assertNotIn("A new conversation", self.calls[0][1])
        self.assertEqual(self.count("digests"), 3)
        self.assertEqual(self.queue()["failed_total"], 0)
        self.assertTrue(pipeline.has_pending_work())

    def test_bad_batch_splits_even_if_no_items_returned(self):
        self.prepare()
        def missing(prompt):
            if "### S2" in prompt:
                return {}
            return answer(prompt)
        self.run_job(missing)
        self.assertEqual(self.queue()["done"], 3)
        self.assertEqual(self.queue()["calls"], 4)
        self.assertEqual(self.count("digests"), 3)

    def test_only_missing_item_is_retried(self):
        self.prepare()
        def partial(prompt):
            result = answer(prompt)
            if "### S2" in prompt:
                del result["digests"][1]
            return result
        self.run_job(partial)
        self.assertEqual(self.queue()["calls"], 2)
        self.assertEqual(self.queue()["done"], 3)
        self.assertEqual(self.count("digests"), 3)

    def test_all_missing_terminates_with_failures(self):
        self.prepare()
        self.run_job(lambda _: {"digests": []})
        self.assertEqual(self.queue()["calls"], 4)
        self.assertEqual(self.queue()["failed_total"], 3)
        self.assertEqual(self.count("digests"), 0)
        self.assertEqual(self.c.execute("SELECT MAX(digested_seq) FROM sessions").fetchone()[0], -1)

    def test_rate_limit_pauses_and_resumes(self):
        self.prepare()
        def limited(_):
            raise model_api.ModelError("rate_limit", "HTTP 429")
        self.assertTrue(self.run_job(limited)["paused"])
        self.assertEqual(self.queue()["pending"], 3)
        self.assertIsNotNone(self.queue()["resume_after"])
        self.assertFalse(pipeline.has_pending_work(trigger="auto"))
        self.c.execute("UPDATE digest_run SET resume_after='2000-01-01'")
        self.c.commit()
        self.run_job(trigger="auto")
        self.assertEqual(self.queue()["done"], 3)

    def test_auth_stops_immediately_until_explicit_resume(self):
        self.prepare(digest_batch_sessions=1)
        def unauthorized(_):
            raise RuntimeError("HTTP 401")
        self.run_job(unauthorized)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.queue()["reason"], "auth")
        self.assertFalse(pipeline.has_pending_work(trigger="auto"))
        self.run_job(trigger="resume")
        self.assertEqual(self.queue()["done"], 3)

    def test_pause_during_inference_and_resume(self):
        self.prepare(digest_batch_sessions=1)
        def pause(prompt):
            snapshot = queue.request_pause(self.c)
            self.assertEqual((snapshot["running"], snapshot["pending"]), (1, 2))
            self.assertTrue(snapshot["active"])
            return answer(prompt)
        self.run_job(pause)
        self.assertEqual(self.queue()["done"], 1)
        self.assertEqual(self.queue()["state"], "paused")
        self.run_job(trigger="resume")
        self.assertEqual(self.queue()["done"], 3)
        self.assertEqual(self.count("digests"), 3)

    def test_budget_and_restart(self):
        self.prepare(digest_run_batches=1, digest_batch_sessions=1)
        result = self.run_job()
        self.assertTrue(result["paused"])
        self.assertEqual(self.queue()["reason"], "budget")
        self.assertEqual(self.queue()["done"], 1)
        queue.begin(self.c, self.cfg, [], resume=True)
        picked, _ = pipeline.prepare_digest(self.c, self.cfg, queue.take(self.c, 1))
        queue.claim(self.c, picked)
        pipeline.start_batch(self.c, "digest", "manual")
        queue.recover(self.c)
        self.assertEqual((self.queue()["reason"], self.queue()["pending"]), ("interrupted", 2))
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM batches WHERE status='running'").fetchone()[0], 0)
        self.update(pipeline={"digest_run_batches": 3})
        self.run_job(trigger="resume")
        self.assertEqual(self.queue()["done"], 3)
        self.assertEqual(self.count("digests"), 3)

    def test_failed_middle_chunk_holds_tail(self):
        self.update(history_mode="all", pipeline={"digest_context_chars": 260})
        self.write("one", "First" + "a" * 150, "Second" + "b" * 150, "Third" + "c" * 150)
        self.scan()
        def bad(prompt):
            return {} if "Second" in prompt else answer(prompt)
        self.run_job(bad)
        self.assertEqual(self.queue()["failed"], 1)
        self.assertEqual(self.queue()["chunks"], 1)
        self.assertFalse(any("Third" in p for _, p in self.calls))
        self.run_job(trigger="retry")
        self.assertEqual([r[0] for r in self.c.execute("SELECT from_seq FROM digests ORDER BY id")], [0, 1, 2])

    def test_database_error_does_not_advance(self):
        self.prepare()
        with patch.object(pipeline, "run_agent", side_effect=sqlite3.OperationalError("disk full")):
            result = pipeline.run_pipeline()
        self.assertFalse(result["ok"])
        self.assertEqual(self.queue()["reason"], "interrupted")
        self.assertEqual(self.count("digests"), 0)


class IntakeTest(Workflow):
    def test_first_scan_and_append_excludes_history_even_on_reindex(self):
        self.assertEqual(self.cfg["history_mode"], "new")
        self.write("existing", "old-private", "older-private")
        self.scan()
        self.assertEqual(intake.preview(self.c, self.cfg)["counts"]["history"], 1)
        self.assertTrue(self.run_job()["skipped"])
        self.write("existing", "fresh-only")
        self.scan(reindex=True)
        self.run_job()
        self.assertEqual(self.count("digests"), 1)
        self.assertIn("fresh-only", self.calls[0][1])
        self.assertNotIn("private", self.calls[0][1])
        self.assertEqual(self.c.execute("SELECT from_seq,to_seq FROM digests").fetchone()[:], (2, 2))
        self.update(history_mode="all")
        self.calls.clear()
        self.run_job()
        self.assertEqual(self.count("digests"), 2)
        self.assertNotIn("fresh-only", self.calls[0][1])
        self.assertIn("older-private", self.calls[0][1])

    def test_recent_filters_each_record_and_unknown_dates(self):
        self.write("mixed", message("old-private", timestamp="2000-01-01"), message("today", timestamp=adapters.now_iso()),
                   "undated-private", message("today-again", timestamp=adapters.now_iso()))
        self.scan()
        preview = app.history_preview(self.c, {"history_mode": "recent", "summarize_since_days": 7})
        self.assertEqual(preview["counts"]["ready"], 1)
        self.assertEqual(preview["unknown_dates"], 1)
        self.assertEqual(store.config()["history_mode"], "new")
        self.update(history_mode="recent", summarize_since_days=7)
        self.run_job()
        prompts = [p for _, p in self.calls]
        self.assertEqual(len(prompts), 2)
        self.assertNotIn("private", "".join(prompts))
        self.assertIn("today-again", prompts[-1])
        self.assertFalse(pipeline.has_pending_work())

    def test_index_only_and_project_filter(self):
        self.write("x", message("only here", cwd="/work/demo"))
        self.scan()
        self.update(history_mode="index")
        self.assertFalse(pipeline.has_pending_work())
        self.assertEqual(app.launch("manual")["reason"], "index")
        self.update(history_mode="all", history_projects=["other"])
        self.assertFalse(pipeline.has_pending_work())
        self.update(history_projects=["demo"])
        self.assertTrue(pipeline.has_pending_work())

    def test_delegated_automated_and_unknown(self):
        self.update(history_mode="all")
        self.write("child", message("from-child", parent_session_id="main"))
        self.write("cron", "【定时醒来】刷新状态")
        self.write("main", message("subtask in title is fine", title="subtask"))
        self.scan()
        preview = intake.preview(self.c, self.cfg)
        self.assertEqual(preview["counts"], {"delegated": 1, "relay": 1, "ready": 1})
        self.run_job()
        self.assertEqual(self.count("digests"), 1)
        self.assertNotIn("from-child", self.calls[0][1])
        intake.set_action(self.c, "work:child", "digest")
        self.c.commit()
        self.run_job(lambda _: {"digests": [{"session": "S1", "digest": "test"}]})
        self.assertEqual(self.count("digests"), 2)
        self.assertEqual(pipeline.pending_inputs(self.c), [])
        self.assertEqual(self.c.execute("SELECT parent_ref FROM session_intake WHERE session_id='work:child'").fetchone()[0], "main")

    def test_legacy_config_preserves_rolling_window(self):
        store.save_config({"sources": {"work": self.spec}, "summarize_since_days": 14,
                           "pipeline": {"digest_idle_minutes": 0, "digest_min_user_messages": 1}})
        self.write("old", message("private", timestamp="2000-01-01"))
        self.write("now", message("current", timestamp=adapters.now_iso()))
        self.scan()
        cfg = store.config()
        self.assertEqual(cfg["history_mode"], "legacy")
        self.assertEqual([s["id"] for s in pipeline.digest_candidates(self.c, cfg)[0]], ["work:now"])

    def test_separate_api_models_and_no_extra_call_for_summary_only(self):
        self.prepare(1)
        self.run_job(lambda _: {"digests": [{"session": "S1", "digest": "new facts", "learn": True}]})
        self.assertEqual([name for name, _ in self.calls], ["digest", "memory"])
        self.assertEqual(model_api.target({**self.cfg, "digest_api_model": ""}, digest=True).name, "memory")
        self.write("next", "one-off")
        self.scan()
        self.calls.clear()
        self.run_job()
        self.assertEqual([name for name, _ in self.calls], ["digest"])



class ProjectFactTest(Workflow):
    topic = "fact:order.owner@production"

    def record(self, value, n, topic=None, project="shop", op="add", reason=""):
        source = f"session:{n}"
        inputs = {"D1": {"text": value, "user_text": "", "projects": [project], "source_kind": "session",
                         "ref": source, "from_seq": 0, "to_seq": 1, "observed_at": f"2026-10-{n:02}T00:00:00.000Z"}}
        item = {"op": op, "scope": f"project:{project}", "content": value, "title": "Order status ownership",
                "kind": "works", "topic": topic or self.topic, "reason": reason, "id": "M1",
                "evidence": [{"input": "D1", "quote": value}]}
        existing = self.c.execute("SELECT id FROM memories ORDER BY rowid LIMIT 1").fetchone()
        return memory.apply_ops(self.c, self.cfg, [item], inputs, {"M1": existing[0]} if existing else {}, None)

    def test_repeated_facts_keep_one_id_and_distinct_sources(self):
        import quality
        for n in range(1, 11):
            result = self.record("Settlement owns production order status", n)
            self.assertFalse(result["rejected"])
        self.record("Settlement owns production order status", 10)
        self.assertEqual(self.count("memories"), 1)
        self.assertEqual(self.count("evidence"), 10)
        self.assertEqual(self.count("memory_versions"), 10)
        self.record("Staging order status uses a local stub", 11, topic="fact:order.owner@staging")
        self.record("Other order status owner", 12, project="warehouse")
        self.assertEqual(self.count("memories"), 3)
        self.assertEqual(len(quality.duplicates(self.c, within_project=True)), 1)
        cases = [{"op": "prompt", "project": "warehouse", "query": "Order status ownership",
                  "contains": ["Other order status owner"], "absent": ["Settlement", "Staging"]}]
        self.assertFalse(quality.evaluate(self.c, self.cfg, cases)[0]["failed"])

    def test_collisions_do_not_overwrite_and_review_keeps_versions(self):
        self.record("First rule", 1)
        original = self.c.execute("SELECT * FROM memories").fetchone()
        result = self.record("Contradictory rule", 2)
        self.assertEqual(result["proposals"], 1)
        self.assertEqual(memory.get(self.c, original["id"])["content"], "First rule")
        pid = self.c.execute("SELECT id FROM proposals").fetchone()[0]
        memory.resolve_proposal(self.c, pid, True)
        self.assertEqual(memory.get(self.c, original["id"])["content"], "Contradictory rule")
        self.assertEqual(self.count("memory_versions"), 2)
        self.assertEqual(self.record("Verified new rule", 3, op="revise", reason="Migration completed")["revise"], 1)
        self.record("First rule", 1)
        self.assertEqual(memory.get(self.c, original["id"])["content"], "Verified new rule")
        self.assertTrue(self.record("Separate project", 4, project="elsewhere", op="revise", reason="Change")["rejected"])
        self.assertTrue(self.record("Separate environment", 4, topic="fact:order.owner@stage", op="revise", reason="Change")["rejected"])

    def test_distinct_conditions_and_punctuation_are_not_duplicates(self):
        for n, value in enumerate(("Use v1.2", "Use v12"), start=1):
            self.record(value, n, topic="not-a-key")
        self.assertEqual(self.count("memories"), 2)
        a, b = [r[0] for r in self.c.execute("SELECT id FROM memories ORDER BY rowid")]
        self.c.execute("UPDATE memories SET applies='staging' WHERE id=?", (b,))
        result = memory.apply_merges(self.c, "project:shop", [{"ids": ["M1","M2"], "content": "v12"}],
                                     {"M1": a, "M2": b}, None)
        self.assertEqual(result["merged"], 0)
        self.assertEqual(len(result["rejected"]), 1)


class BoundaryTest(Workflow):
    def test_resume_prioritizes_new_sessions_without_replaying_completed(self):
        self.prepare(3, digest_run_batches=1, digest_batch_sessions=1)
        self.run_job()
        self.write("new", "urgent-message")
        self.scan()
        self.run_job(trigger="resume")
        self.assertIn("urgent-message", self.calls[-1][1])
        self.assertEqual((self.queue()["done"], self.queue()["total"]), (2,4))

    def test_pending_digest_respects_narrowed_scope(self):
        self.prepare(1)
        with patch.object(pipeline, "run_agent", return_value={"digests":[{"session":"S1","digest":"keep local"}]}):
            pipeline.digest_step(self.cfg, "manual")
        self.assertEqual(len(pipeline.pending_inputs(self.c)), 1)
        self.update(history_mode="new")
        self.assertFalse(pipeline.pending_inputs(self.c))
        self.assertFalse(pipeline.has_pending_work())
        self.assertEqual(pipeline.redigest(self.c, self.cfg)["digests"], 0)
        self.assertEqual(self.count("digests"), 1)

    def test_direct_request_keeps_surrounding_history_local(self):
        self.write("one", message("old-sensitive", timestamp=adapters.now_iso()))
        self.scan()
        with self.assertRaises(ValueError):
            remember.submit(self.c, self.cfg, {"said":"old-sensitive", "content":"x"})
        self.write("one", message("please remember this", timestamp=adapters.now_iso()))
        self.scan()
        _, _, talk = remember.conversation(self.c, "work:one", 1, self.cfg)
        self.assertIn("please remember", talk)
        self.assertNotIn("old-sensitive", talk)

    def test_json_parent_and_mixed_delegation(self):
        self.update(history_mode="all", sources={"work": {**self.spec, "kind":"json", "processing":"digest"}})
        (self.path / "record.json").write_text(json.dumps({"parentSessionId":"parent",
                                                          "messages":[message("please change this")]}))
        self.scan()
        self.assertFalse(pipeline.has_pending_work())
        intake.set_action(self.c, "work:record", "learn")
        self.assertEqual(pipeline.user_text(self.c, "work:record", 0, 1), "")
        self.assertEqual(intake.preview(self.c, self.cfg)["counts"]["ready"], 1)

    def test_session_delete_removes_failed_task(self):
        self.prepare(1)
        self.run_job(lambda _: {})
        self.assertEqual(self.queue()["failed_total"], 1)
        memory.delete_session(self.c, "work:0")
        for table in ("digest_tasks", "digest_failures", "session_intake"):
            self.assertEqual(self.count(table), 0)

    def test_queue_progress_visible_across_connections(self):
        self.prepare(1)
        def check(prompt):
            status = app.with_conn(app.status)
            self.assertEqual(status["digest_queue"]["active"][0]["session_id"], "work:0")
            self.assertTrue(status["job"]["running"])
            return answer(prompt)
        self.run_job(check)
        self.assertEqual(app.with_conn(app.status)["digest_queue"]["done"], 1)


class SignalsTest(Workflow):
    def test_routine_development_stays_local_and_corrections_get_through(self):
        self.update(history_mode="all", sources={"work": {**self.spec, "processing": "signals"}})
        self.write("change", "Update the order page", "Add a filter", "Done")
        self.write("limited", "修改订单页筛选", "以后订单状态请先核对结算服务")
        self.write("discovery", "排查失败原因", {"role":"assistant", "content":"Root cause was a stale DNS entry"})
        self.scan()
        expected = {"routine": 1, "ready": 2}
        self.assertEqual(intake.preview(self.c, self.cfg)["counts"], expected)
        self.run_job()
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("Add a filter", self.calls[0][1])
        self.assertIn("以后订单状态", self.calls[0][1])
        self.assertIn("Root cause", self.calls[0][1])
        intake.set_action(self.c, "work:change", "learn")
        self.c.commit()
        self.run_job()
        self.assertEqual([name for name, _ in self.calls], ["digest", "digest", "memory"])
        self.assertIn("Add a filter", self.calls[-2][1])

    def test_signal_does_not_have_to_repeat_in_continuation(self):
        self.update(history_mode="all", sources={"work": {**self.spec, "processing": "signals"}},
                    pipeline={"digest_context_chars": 180, "digest_run_batches": 1})
        self.write("long", "Always verify " + "A"*110, "remaining " + "B"*110)
        self.scan()
        self.assertTrue(self.run_job()["paused"])
        self.run_job(trigger="resume")
        self.assertEqual(self.queue()["state"], "complete")
        self.assertEqual(self.count("digests"), 2)


class ReleaseChecks(Workflow):
    def test_large_history_does_not_trigger_inference(self):
        # Exercise real selection with many short sessions without creating 10,000 files.
        rows = [(f"work:{i}",) for i in range(10000)]
        self.c.executemany("""INSERT INTO sessions(id,source,project,last_seq,event_count,updated_at)
                            VALUES(?,'work','shop',1,2,'2020-01-01T00:00:00.000Z')""", rows)
        self.c.execute("""INSERT INTO events(id,session_id,seq,sub,ts,role,kind,body)
                          SELECT id||':0',id,0,0,'','user','message','old' FROM sessions""")
        self.c.execute("""INSERT INTO events(id,session_id,seq,sub,ts,role,kind,body)
                          SELECT id||':1',id,1,0,'','user','message','older' FROM sessions""")
        intake.connect_source(self.c, "work", self.spec)
        self.c.commit()
        self.assertEqual(intake.preview(self.c, self.cfg)["counts"], {"history": 10000})
        self.assertTrue(self.run_job()["skipped"])
        self.assertFalse(self.calls)
        result = app.history_preview(self.c, {"history_mode": "all"})
        self.assertEqual(result["counts"]["ready"], 10000)
        self.assertEqual(result["estimated_digest_calls"], 1250)

    def test_replaced_source_starts_with_a_fresh_boundary(self):
        self.scan()
        work = self.path / "other"
        work.mkdir()
        (work / "s.jsonl").write_text(json.dumps(message("imported without timestamp")) + "\n")
        self.update(sources={"work":{**self.spec, "path":str(work)}})
        self.scan()
        self.assertEqual(intake.preview(self.c, self.cfg)["counts"], {"history": 1})

    def test_recover_previous_summary_after_explicit_opt_in(self):
        self.prepare(1)
        self.run_job()
        self.assertFalse(pipeline.pending_inputs(self.c))
        intake.set_action(self.c, "work:0", "learn")
        self.c.commit()
        self.assertEqual(len(pipeline.pending_inputs(self.c)), 1)
        self.run_job()
        self.assertEqual([name for name, _ in self.calls], ["digest", "memory"])

    def test_skip_has_no_digest_and_a_visible_reason(self):
        self.prepare(1)
        self.run_job(lambda _: {"digests":[{"session":"S1","skip":True}]})
        self.assertEqual(self.queue()["skipped"], 1)
        self.assertEqual(self.count("digests"), 0)
        self.assertEqual(app.sessions(self.c, "", 10)[0]["decision"], "skipped")
        self.assertFalse(pipeline.has_pending_work())
