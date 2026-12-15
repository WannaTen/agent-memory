"""Remember requests: the user asks the agent in a session to remember something.

The agent runs `amh remember "what" --said "the user's words"`. The hub finds those words in a
user message of a recent session (so an agent cannot make a memory up), and consolidates the
conversation around that message at once, with the usual rules and executor. The difference
from the passive path: it does not wait for the session to go idle, and the request cannot be
dropped silently. If the model finds it should not be kept, the memory is created for review
and the user decides.
"""
from __future__ import annotations

import json
import threading

import memory as mem
import pipeline
import intake
from paseo_sessions import session_key
from adapters import clip, message_source, now_iso
from model_api import target as model_target
from store import config, conn, project_name, projects_touched, scan

RECENT_DAYS = 2           # the user's words must be this recent
BEFORE, AFTER = 30, 10    # records of conversation around the user's message
CONTEXT_CHARS = 8000
WRITES = ("add", "confirm", "revise", "supersede", "proposals")
STATUS_TEXT = {"pending": "排队中", "done": "已处理", "review": "待用户决定", "failed": "失败"}

REMEMBER_RULE = """

## 用户明确要求记住的（R 开头的输入）
用户在会话里明确要求记住这些内容，R 输入开头写着 agent 转述的要点，后面是当时的对话。对每个 R 输入都要给出处理：
- 值得记：add，或者对已有记忆 confirm / revise / supersede；证据引用 R 输入里用户的原话。按上面的标准写，agent 的转述只是线索，以用户原话为准。
- 按上面的标准不该记（隐私、说明文件已写过、只对那一次有意义等）：输出 {"op":"decline","input":"R1","reason":"...","kind":"...","title":"...","content":"..."}，写清理由和你会怎么记，交给用户决定。
- 不要因为原话里没有“以后”“默认”这类字眼就 decline；用户要求记住本身就说明它是长期的。
"""


def locate(c, said: str, cwd: str = "", session: str = ""):
    """Refresh before matching. Never borrow authorization from another session or project."""
    needle = mem.norm_text(said)
    if len(needle) < 4:
        raise ValueError("--said 太短：请逐字复制用户原话里有特点的一段")
    scan()
    since = mem.iso_days_before(now_iso(), RECENT_DAYS)
    rows = c.execute("""SELECT e.*, s.project, s.source FROM events e JOIN sessions s ON s.id=e.session_id
                        LEFT JOIN session_intake i ON i.session_id=s.id WHERE i.relation IS NULL AND e.role='user' AND e.kind='message' AND e.ts>=? ORDER BY e.ts DESC""", (since,)).fetchall()
    if session:
        rows = [r for r in rows if session in (r["session_id"], session_key(r["source"], r["session_id"])[1])]
    elif cwd:
        here = project_name(cwd)
        rows = [r for r in rows if r["project"] == here]
    hits = [r for r in rows if message_source(r["body"]) == "user" and needle in mem.norm_text(r["body"])]
    if not hits:
        raise ValueError(f"在最近 {RECENT_DAYS} 天的用户消息里找不到「{clip(said, 60)}」。--said 要逐字复制用户说的话，不要改写")
    if len({r["session_id"] for r in hits}) > 1:
        raise ValueError("多个会话包含这段原话，请用更完整的 --said 或指定 AMH_SESSION_ID")
    return hits[0]


def check_scope(c, cfg, sid, seq, ts):
    s = c.execute(intake.SESSION_SQL + " WHERE s.id=?", (sid,)).fetchone()
    if (not s or intake.routing(cfg, s)[0] != "learn" or s["relation"] or
            not intake.allowed(s, cfg["history_mode"], intake.cutoff_at(cfg, now_iso()), seq, ts)):
        raise ValueError("当前会话不在长期记忆处理范围内，请核对来源及历史范围")
    return s


def submit(c, cfg, req: dict) -> dict:
    content = mem.clean(req.get("content"), 1000)
    said = str(req.get("said") or "").strip()
    if not content:
        raise ValueError("要记的内容不能为空")
    if not model_target(cfg):
        raise ValueError("hub 还没有配置模型，没法整理记忆")
    event = locate(c, said, str(req.get("cwd") or ""), str(req.get("session") or ""))
    check_scope(c, cfg, event["session_id"], event["seq"], event["ts"])
    rid = c.execute("""INSERT INTO remember_requests(at, agent, cwd, content, said, session_id, seq, status) VALUES(?,?,?,?,?,?,?,'pending')""",
                    (now_iso(), str(req.get("agent") or ""), str(req.get("cwd") or ""), content, clip(said, 1000),
                     event["session_id"], event["seq"])).lastrowid
    return {"id": rid, "text": f"已提交请求 #{rid}：在会话 {event['session_id']} 第 {event['seq']} 行找到用户原话，正在整理。"}


def describe(c, r) -> str:
    if r["status"] == "pending":
        return f"请求 #{r['id']} 还在处理。"
    if r["status"] == "failed":
        return f"请求 #{r['id']} 处理失败：{r['note']}"
    made = [m for mid in json.loads(r["memory_ids"] or "[]") if (m := mem.get(c, mid))]
    names = "、".join(f"‹{m['id'][:8]}›「{m['title']}」" for m in made)
    if r["status"] == "review":
        return f"模型认为不该记：{r['note']}。已作为待审核记忆 {names} 交给用户决定，在“记忆”页的“待审核”里。"
    return f"{r['note']}：{names}。"


def status(c, rid) -> dict:
    r = c.execute("SELECT * FROM remember_requests WHERE id=?", (int(rid),)).fetchone()
    if not r:
        raise KeyError(f"没有请求 #{rid}")
    return {"id": r["id"], "status": r["status"], "text": describe(c, r)}


def conversation(c, sid, seq, cfg=None) -> tuple[int, int, str]:
    rows = c.execute("SELECT seq, ts, role, kind, body FROM events WHERE session_id=? AND seq BETWEEN ? AND ? ORDER BY seq, sub",
                     (sid, seq - BEFORE, seq + AFTER)).fetchall()
    if cfg:
        ts = next((row["ts"] for row in rows if row["seq"] == seq), "")
        s = check_scope(c, cfg, sid, seq, ts)
        cutoff = intake.cutoff_at(cfg, now_iso())
        excluded = [r["seq"] for r in rows if not intake.allowed(s, cfg["history_mode"], cutoff, r["seq"], r["ts"])]
        lo = max((n for n in excluded if n < seq), default=-1)
        hi = min((n for n in excluded if n > seq), default=seq + AFTER + 1)
        rows = [r for r in rows if lo < r["seq"] < hi]
    units = list(pipeline.context_units(rows))
    # Keep the units nearest the user's message within CONTEXT_CHARS.
    kept, room = set(), CONTEXT_CHARS
    for i in sorted(range(len(units)), key=lambda i: abs(units[i][0] - seq)):
        if len(units[i][1]) + 1 > room:
            continue
        kept.add(i)
        room -= len(units[i][1]) + 1
    picked = [units[i] for i in sorted(kept)]
    lo = min([u[0] for u in picked] + [seq])
    hi = max([u[0] for u in picked] + [seq])
    return lo, hi, "\n".join(u[1] for u in picked)


def handle(c, cfg, r) -> dict:
    s = c.execute("SELECT * FROM sessions WHERE id=?", (r["session_id"],)).fetchone()
    if not s:
        raise ValueError("会话已被删除")
    lo, hi, talk = conversation(c, s["id"], r["seq"], cfg)
    said_msg = c.execute("SELECT body FROM events WHERE session_id=? AND seq=? AND role='user'", (s["id"], r["seq"])).fetchone()
    projects = [p for p in dict.fromkeys([s["project"], *projects_touched(c, s["id"], lo, hi)]) if p]
    text = (f"agent 转述的要点：{r['content']}\n用户原话：「{clip(said_msg['body'] if said_msg else r['said'], 1500)}」\n\n当时的对话：\n{talk}")
    inputs = {"R1": {"source_kind": "session", "ref": s["id"], "from_seq": lo, "to_seq": hi, "text": text, "projects": projects,
                     "observed_at": c.execute("SELECT ts FROM events WHERE session_id=? AND seq=?", (s["id"], r["seq"])).fetchone()[0] or now_iso(),
                     **pipeline.message_context(c, s["id"], lo, hi)}}
    scopes = {"global"} | {f"project:{p}" for p in projects}
    mem_aliases, mem_text = pipeline.memory_context(c, cfg, sorted(scopes))
    head = f"### R1 · 用户要求记住 · {s['source']} · project={s['project'] or '-'}" + (f" · 涉及：{'、'.join(projects[1:])}" if len(projects) > 1 else "")
    base, prompt = pipeline.consolidate_prompt(c, cfg, [pipeline.source_rule(cfg, s["source"]) + head + "\n" + text], scopes, set(projects), mem_text)
    prompt += REMEMBER_RULE

    def work(bid):
        result = pipeline.ask(c, bid, model_target(cfg), prompt, cfg["memory_agent_timeout_seconds"])
        ops = [o for o in result.get("ops") or [] if isinstance(o, dict)]
        declines = [o for o in ops if o.get("op") == "decline"]
        stats = mem.apply_ops(c, cfg, [o for o in ops if o.get("op") != "decline"], inputs, mem_aliases, bid)
        handled = [x for x in stats["results"] if x["outcome"] in WRITES and "R1" in x["inputs"] and x.get("memory")]
        if handled:
            outcome = "、".join(dict.fromkeys(pipeline_outcome(x["outcome"]) for x in handled))
            fields = {"status": "done", "memory_ids": json.dumps(list(dict.fromkeys(x["memory"] for x in handled))), "note": outcome}
        else:
            d = declines[0] if declines else {}
            why = mem.clean(d.get("reason"), 300) or "模型没有处理这条请求" + ("（" + "；".join(stats["rejected"]) + "）" if stats["rejected"] else "")
            evidence = mem.resolve_evidence([{"input": "R1", "quote": f"「{r['said']}」"}], inputs)
            kind = d.get("kind") if d.get("kind") in cfg["memory_policies"] else "default"
            mid = mem.create_memory(c, "model", "remember", bid, note=f"用户要求记住，模型认为不该记：{why}", kind=kind,
                                    scope=mem.decide_scope(d.get("scope"), evidence), title=mem.clean(d.get("title"), 120) or clip(r["content"], 60),
                                    content=mem.clean(d.get("content")) or r["content"], origin=mem.decide_origin("explicit", evidence),
                                    status="review", last_confirmed_at=inputs["R1"]["observed_at"])
            for e in evidence:
                mem.add_evidence(c, mid, e, "remember", bid)
            fields = {"status": "review", "memory_ids": json.dumps([mid]), "note": why}
        pipeline.record_trace(c, bid, stats, inputs={"R1": {"request": r["id"], "session": s["id"], "from_seq": lo, "to_seq": hi}},
                              memories=mem_aliases, prompt=pipeline.prompt_version(base), declined=declines)
        c.execute(f"UPDATE remember_requests SET {', '.join(f'{k}=?' for k in fields)}, batch_id=?, finished_at=? WHERE id=?",
                  (*fields.values(), bid, now_iso(), r["id"]))
        return {**stats, "request": r["id"], "result": fields["status"]}

    return pipeline.in_batch(c, "remember", "request", work)


def pipeline_outcome(outcome) -> str:
    return {"add": "已记住", "confirm": "已有这条记忆，已确认", "revise": "已更新已有记忆", "supersede": "已取代旧记忆",
            "proposals": "要改的是你固定、改过或明确说过的记忆，已转成建议"}[outcome]


def process_pending(cfg=None) -> int:
    """Handle waiting requests, oldest first. The caller holds pipeline.JOB_LOCK."""
    cfg = cfg or config()
    c = conn()
    done = 0
    try:
        for r in c.execute("SELECT * FROM remember_requests WHERE status='pending' ORDER BY id").fetchall():
            try:
                handle(c, cfg, r)
            except Exception as e:  # noqa: BLE001 - recorded on the request; the batch is already rolled back
                c.execute("UPDATE remember_requests SET status='failed', note=?, finished_at=? WHERE id=?", (str(e)[:500], now_iso(), r["id"]))
                c.commit()
            done += 1
    finally:
        c.close()
    return done


def pending(c) -> int:
    return c.execute("SELECT COUNT(*) FROM remember_requests WHERE status='pending'").fetchone()[0]


def start():
    """Process in the background, after any running pipeline finishes."""
    def run():
        if pipeline.JOB_LOCK.acquire(timeout=1800):
            try:
                process_pending()
            finally:
                pipeline.JOB_LOCK.release()
    threading.Thread(target=run, daemon=True).start()
