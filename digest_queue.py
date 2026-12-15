"""A durable snapshot of the current digest run. Only the pipeline worker takes work.

One task per session, with ordered, inclusive message intervals. A model call may
handle several tasks. A completed interval, its digest, and the cursor commit together.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime

import intake
from adapters import now_iso, norm_ts, redact
from model_api import ModelConfigurationError, ModelError


def policy_id(cfg):
    # Changing model, credentials, and batch limits must be possible while paused.
    keys = ("history_mode", "history_projects", "summarize_since_days", "sources")
    return hashlib.sha256(json.dumps([cfg[k] for k in keys], sort_keys=True).encode()).hexdigest()


def state(c):
    r = c.execute("SELECT * FROM digest_run WHERE id=1").fetchone()
    return dict(r) if r else {}


def snapshot(c):
    run = state(c)
    counts = dict.fromkeys(("pending", "running", "done", "skipped", "failed"), 0)
    counts.update(c.execute("SELECT state, COUNT(*) FROM digest_tasks GROUP BY state"))
    chunks, written = c.execute("SELECT COALESCE(SUM(chunks),0), COALESCE(SUM(written),0) FROM digest_tasks").fetchone()
    failures = [dict(r) for r in c.execute("""SELECT f.*,s.title,s.project FROM digest_failures f
                    JOIN sessions s ON f.session_id=s.id ORDER BY f.failed_at DESC LIMIT 30""")]
    active = [dict(r) for r in c.execute("""SELECT t.session_id,s.title,t.chunks,t.current_end,s.last_seq
                    FROM digest_tasks t JOIN sessions s ON t.session_id=s.id WHERE t.state='running' ORDER BY t.ordinal""")]
    return {"state": run.get("state", "idle"), "calls": run.get("calls", 0), "reason": run.get("reason"),
            "started_at": run.get("started_at"), "updated_at": run.get("updated_at"), "resume_after": run.get("resume_after"),
            "retry": bool(run.get("retry")), **counts, "total": sum(counts.values()), "chunks": chunks,
            "digests": written, "active": active, "errors": failures,
            "failed_total": c.execute("SELECT COUNT(*) FROM digest_failures").fetchone()[0]}


def recover(c):
    """Called once at server start, before the scheduler, never by a reader."""
    if state(c).get("state") in ("running", "pausing"):
        pause(c, "interrupted")
    c.execute("UPDATE batches SET status='error', error='运行中断',finished_at=? WHERE status='running'", (now_iso(),))
    c.commit()


def request_pause(c):
    if not c.execute("UPDATE digest_run SET state='pausing',updated_at=? WHERE state='running'", (now_iso(),)).rowcount:
        raise ValueError("当前没有正在执行的摘要")
    c.commit()
    return snapshot(c)


def pause(c, reason, seconds=0):
    after = norm_ts(datetime.now().timestamp() + seconds) if seconds else None
    c.execute("UPDATE digest_tasks SET state='pending',current_end=NULL WHERE state='running'")
    c.execute("UPDATE digest_run SET state='paused',reason=?,updated_at=?,resume_after=?", (reason, now_iso(), after))
    c.commit()


def reset(c):
    c.execute("DELETE FROM digest_tasks")
    c.execute("DELETE FROM digest_run")


def refresh_pending(c, cfg, retry):
    """Refresh permissions and missing ranges, keeping completed work and separate retries."""
    waiting = {sid: chunks for sid, chunks in c.execute("SELECT session_id,chunks FROM digest_tasks WHERE state='pending'")}
    seen = {r[0] for r in c.execute("SELECT session_id FROM digest_tasks")}
    new = []
    for s in intake.plan(c, cfg):
        sid = s["id"]
        continuing = waiting.get(sid, 0) > 0 and s["decision"] == "routine"
        if sid in waiting and (s["decision"] in ("ready", "waiting") or continuing or (retry and s["decision"] == "failed")):
            c.execute("UPDATE digest_tasks SET ranges=?,action=? WHERE session_id=?",
                      (json.dumps(s["ranges"]), "learn" if continuing else s["processing"], sid))
            del waiting[sid]
        elif not retry and sid not in seen and s["decision"] == "ready":
            new.append(s)
    c.executemany("UPDATE digest_tasks SET state='skipped' WHERE session_id=?", ((sid,) for sid in waiting))
    if new:
        start = c.execute("SELECT COALESCE(MIN(ordinal),0) FROM digest_tasks").fetchone()[0] - len(new)
        c.executemany("""INSERT INTO digest_tasks(session_id,ordinal,ranges,action,state)
                         VALUES(?,?,?,?,'pending')""",
                      ((s["id"], start+i, json.dumps(s["ranges"]), s["processing"]) for i, s in enumerate(new)))


def begin(c, cfg, candidates, *, resume=False, retry=False):
    run = state(c)
    if resume:
        if run.get("state") != "paused":
            raise ValueError("没有暂停的摘要任务")
        if run["policy"] != policy_id(cfg):
            raise ValueError("范围已变更，请重新生成摘要队列")
        refresh_pending(c, cfg, retry)
        c.execute("UPDATE digest_run SET state='running',reason=NULL,resume_after=NULL,updated_at=?", (now_iso(),))
    elif candidates:
        reset(c)
        now = now_iso()
        c.execute("""INSERT INTO digest_run(id,state,started_at,updated_at,retry,policy)
                     VALUES(1,'running',?,?,?,?)""", (now, now, int(retry), policy_id(cfg)))
        c.executemany("""INSERT INTO digest_tasks(session_id,ordinal,ranges,action,state)
                         VALUES(?,?,?,?,'pending')""",
                      ((s["id"], n, json.dumps(s["ranges"]), s["processing"]) for n, s in enumerate(candidates)))
    else:
        return False
    c.commit()
    return True


def take(c, limit):
    # After partial or invalid output, only the affected inputs are retried,
    # one at a time. Later sessions are still eligible in this run.
    tasks = c.execute("""SELECT * FROM digest_tasks WHERE state='pending' ORDER BY ordinal LIMIT ?""", (limit,)).fetchall()
    result = []
    for task in tasks:
        if task["attempts"] and result:
            break
        sid = task["session_id"]
        row = c.execute(intake.SESSION_SQL + " WHERE s.id=?", (sid,)).fetchone()
        if not row:
            c.execute("DELETE FROM digest_tasks WHERE session_id=?", (sid,))
            continue
        result.append({**dict(row), "ranges": json.loads(task["ranges"]), "processing": task["action"]})
        if task["attempts"]:
            break
    c.commit()
    return result


def claim(c, picked):
    # Serialize the pause boundary with the UI. Never hold a write lock across inference.
    if not c.execute("""UPDATE digest_run SET calls=calls+1,updated_at=? WHERE state='running'""", (now_iso(),)).rowcount:
        c.rollback()
        return False
    c.executemany("UPDATE digest_tasks SET state='running',current_end=? WHERE session_id=?",
                  ((p["to_seq"], p["session"]["id"]) for p in picked))
    c.commit()
    return True


def complete(c, p, written):
    s = p["session"]
    sid = s["id"]
    start, end = p["from_seq"], p["to_seq"]
    intake.mark_done(c, s, start, end)
    c.execute("DELETE FROM digest_failures WHERE session_id=?", (sid,))
    ranges = s["ranges"][:]
    if end >= ranges[0][1]:
        ranges.pop(0)
    else:
        ranges[0] = [end + 1, ranges[0][1]]
    c.execute("""UPDATE digest_tasks SET attempts=0, chunks=chunks+1,written=written+?,
                 current_end=NULL,ranges=?,state=CASE WHEN ? THEN 'pending'
                 WHEN written+?>0 THEN 'done' ELSE 'skipped' END WHERE session_id=?""",
              (int(written), json.dumps(ranges), bool(ranges), int(written), sid))


def miss(c, p, error, *, permanent=False):
    sid = p["session"]["id"]
    row = c.execute("SELECT attempts FROM digest_tasks WHERE session_id=?", (sid,)).fetchone()
    if not row:
        return
    attempts = row[0] + 1
    failed = permanent or attempts >= 2
    c.execute("UPDATE digest_tasks SET state=?,current_end=NULL,attempts=? WHERE session_id=?",
              ("failed" if failed else "pending", attempts, sid))
    if failed:
        c.execute("""INSERT INTO digest_failures VALUES(?,?,?,?,?,?)
                     ON CONFLICT(session_id) DO UPDATE SET from_seq=excluded.from_seq,to_seq=excluded.to_seq,
                     error=excluded.error,failed_at=excluded.failed_at,attempts=attempts+excluded.attempts""",
                  (sid, p["from_seq"], p["to_seq"], redact(error)[:250], now_iso(), attempts))


def service_failure(error):
    """Separate provider-wide faults from a single malformed input."""
    if isinstance(error, (ModelConfigurationError, ModelError)):
        return error.reason
    if isinstance(error, (FileNotFoundError, PermissionError)):
        return "configuration"
    text = str(error).lower()
    if re.search(r"insufficient_quota|quota exceeded|额度耗尽|usage limit|out of credits", text):
        return "quota"
    if re.search(r"\b401\b|\b403\b|unauthorized|invalid api key|not logged in", text):
        return "auth"
    if re.search(r"\b429\b|rate limit|too many requests", text):
        return "rate_limit"
    return None


def finish(c):
    c.execute("""UPDATE digest_run SET updated_at=?,state=CASE WHEN EXISTS(
                 SELECT 1 FROM digest_tasks WHERE state='failed') THEN 'partial' ELSE 'complete' END""", (now_iso(),))
    c.commit()
