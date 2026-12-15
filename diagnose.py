"""Trace why something was or was not remembered; no model involved.

`amh trace` asks for one of two things:
- a sentence the user said: find it in the sessions, then follow it through the pipeline —
  was the session digested, does the digest mention it, which batch consolidated that digest,
  what the model did with it and what the executor made of that, and which memories exist now;
- a memory id: where it came from (evidence, sessions, batches) and everything that happened to it.

Each step says whether it held, so the first broken link is the answer. Batches from before
traces were recorded are matched by time and by the quotes in their output.
"""
from __future__ import annotations

import json
import math
import re

import memory as mem
import pipeline
import intake
import recall
import remember
from adapters import clip, now_iso
from store import in_agent_workdir, is_forgotten, since_cutoff

INJECTED = ("<chat-history-summary>",)  # handed over from another agent: the user's words appear but were said elsewhere
OUTCOME = {"add": "已新增", "confirm": "已确认", "revise": "已修订", "supersede": "已取代旧条目", "retire": "已停用", "kept": "保留不变",
           "proposals": "转成建议，等用户决定", "rejected": "被执行器拒绝", "noop": "不处理"}
STATUS = {"active": "有效", "stale": "过期", "review": "待审核", "archived": "已归档", "superseded": "被取代", "merged": "已合并", "retired": "已停用"}


def day(ts) -> str:
    return (ts or "")[:16].replace("T", " ")


def overlap(a: str, b: str) -> float:
    """Share of a's matching terms that appear in b."""
    ta = recall.terms(a)
    if not ta:
        return 0.0
    b = (b or "").lower()
    return sum(1 for t in ta if t in b) / len(ta)


def same_words(quote: str, text: str) -> bool:
    q = mem.norm_text(quote)
    return len(q) >= 8 and q in mem.norm_text(text)


def quotes_part(said: str, text: str, size=16) -> bool:
    """Some run of size characters of what the user said appears word for word in text."""
    s, t = mem.norm_text(said), mem.norm_text(text)
    return any(s[i:i + size] in t for i in range(0, max(1, len(s) - size + 1), size // 2)) if len(s) >= size else bool(s) and s in t


# ---- finding the sentence --------------------------------------------------------------

def find_statements(c, query: str, limit=3) -> list[tuple[float, dict]]:
    """User messages that say the query, best first. Exact and similar wording are ranked together:
    a message much longer than the query, or one that quotes it, is more likely talking about it."""
    query = query.strip()
    qs = recall.terms(query)
    rows = [dict(r) for r in c.execute("SELECT * FROM events WHERE role='user' AND kind='message'")]
    df = {t: sum(1 for r in rows if t in r["body"].lower()) for t in qs}
    total = sum(math.log(1 + len(rows) / df[t]) for t in qs if df[t]) or 1
    quoted = re.compile(r"[“「\"']\s*" + re.escape(query[:20]))
    scored = []
    for r in rows:
        body = r["body"].lower()
        if query.lower() in body:
            s = min(1.0, 0.5 + len(query) / max(len(body), 1))
        else:
            s = sum(math.log(1 + len(rows) / df[t]) for t in qs if df[t] and t in body) / total
            if len(body) > 4 * max(len(query), 50):
                s *= 0.6  # a long message says many things at once
        if r["body"].startswith(INJECTED) or quoted.search(r["body"]):
            s *= 0.2  # handed over from another agent, or quoting the sentence to talk about it
        if s >= 0.15:
            scored.append((round(s, 2), r))
    return sorted(scored, key=lambda x: (-x[0], x[1]["ts"] or ""))[:limit]


# ---- one step at a time -------------------------------------------------------------------

def undigested_reason(c, cfg, s, seq) -> str:
    p = cfg["pipeline"]
    if is_forgotten(c, s["id"]):
        return "这个会话被你删除过，不再采集"
    if in_agent_workdir(s["cwd"]):
        return "这是 hub 自己调用模型的会话，不摘要"
    users = c.execute("SELECT COUNT(*) FROM events WHERE session_id=? AND role='user' AND kind='message'", (s["id"],)).fetchone()[0]
    if users < p["digest_min_user_messages"]:
        return f"会话只有 {users} 条用户消息，少于 {p['digest_min_user_messages']} 条的不摘要"
    if (s["updated_at"] or "") < since_cutoff(cfg):
        return f"会话最后更新于 {day(s['updated_at'])}，早于摘要范围（最近 {cfg['summarize_since_days']} 天）"
    pending = c.execute("SELECT COALESCE(SUM(LENGTH(body)), 0) FROM events WHERE session_id=? AND seq>?", (s["id"], s["digested_seq"])).fetchone()[0]
    idle_at = mem.iso_days_before(s["updated_at"], -p["digest_idle_minutes"] / 1440)
    if idle_at > now_iso() and pending < p["digest_context_chars"]:
        return (f"会话还在进行：最后更新 {day(s['updated_at'])}，闲置满 {p['digest_idle_minutes']} 分钟（{day(idle_at)} 之后）才摘要；"
                f"积压 {pending} 字，满 {p['digest_context_chars']} 字会提前摘要")
    mode = "下一次扫描会处理" if cfg["auto_memory"] else "自动更新是关的，要手动点“更新记忆”"
    return f"已经满足摘要条件，还没轮到：{mode}"


def digest_batches(c, d) -> list[dict]:
    """Consolidation and review batches that read this digest, oldest first, with the alias it had there."""
    out = []
    for b in c.execute("SELECT * FROM batches WHERE kind IN ('consolidate','review') AND status='ok' ORDER BY id"):
        trace = json.loads(b["trace"] or "{}")
        output = json.loads(b["output"] or "{}")
        ops = [o for o in output.get("ops") or [] if isinstance(o, dict)]
        if trace:
            alias = next((a for a, v in (trace.get("inputs") or {}).items() if v.get("digest") == d["id"]), None)
            if not alias:
                continue
            cited = [o for o in ops if any(e.get("input") == alias for e in o.get("evidence") or [] if isinstance(e, dict))]
        else:  # before traces: the batch that consumed it, or one whose quotes come from it
            cited = [o for o in ops if any(same_words(str(e.get("quote") or ""), d["body"]) for e in o.get("evidence") or [] if isinstance(e, dict))]
            consumed_here = b["kind"] == "consolidate" and d["consumed_at"] and b["started_at"] <= d["consumed_at"] <= (b["finished_at"] or "")
            if not cited and not consumed_here:
                continue
            alias = None
        out.append({"batch": b, "alias": alias, "cited": cited, "results": {r["n"]: r for r in trace.get("results") or []},
                    "ops": ops, "memories": trace.get("memories") or {}})
    return out


def op_outcome(c, found, op) -> str:
    b, n = found["batch"], found["ops"].index(op) + 1
    r = found["results"].get(n)
    if r:
        text = OUTCOME.get(r["outcome"], r["outcome"])
        return text + (f"：{r['reason']}" if r.get("reason") else "")
    stats = json.loads(b["stats"] or "{}")  # before traces: rejections are listed by number, the rest is inferred
    rejected = next((x for x in stats.get("rejected") or [] if x.startswith(f"#{n} ")), None)
    if rejected:
        return "被执行器拒绝：" + rejected.split(" ", 1)[1]
    return "已执行（批次没有逐条记录，按结果推断）"


def describe_op(op, mem_titles) -> str:
    target = mem_titles.get(str(op.get("id") or ""))
    what = op.get("title") or (target and f"「{target}」") or op.get("id") or ""
    return f"{op.get('op')} {what}".strip()


def memories_from(c, session_id, seq) -> list[dict]:
    rows = c.execute("""SELECT DISTINCT m.*, e.quote FROM evidence e JOIN memories m ON m.id=e.memory_id
                        WHERE e.ref=? AND e.from_seq<=? AND e.to_seq>=?""", (session_id, seq, seq)).fetchall()
    return [dict(r) for r in rows]


# ---- a sentence ---------------------------------------------------------------------------

def trace_statement(c, cfg, event) -> tuple[list[str], str]:
    s = c.execute("SELECT * FROM sessions WHERE id=?", (event["session_id"],)).fetchone()
    seq, said = event["seq"], event["body"]
    lines = [f"「{clip(' '.join(said.split()), 120)}」",
             f"会话 {s['id']} · {s['source']} · 项目 {s['project']} · 启动目录 {s['cwd']} · 第 {seq} 行 · {day(event['ts'])}"]

    requests = c.execute("SELECT * FROM remember_requests WHERE session_id=? AND seq=? ORDER BY id", (s["id"], seq)).fetchall()
    for r in requests:
        lines.append(f"0 用户要求记住 · 请求 #{r['id']}（{day(r['at'])}，{r['agent'] or '-'}"
                     + (f"，批次 {r['batch_id']}" if r["batch_id"] else "") + f"）：{remember.describe(c, r)}")

    # 1. digest
    row = c.execute(intake.SESSION_SQL + " WHERE s.id=?", (s["id"],)).fetchone()
    planned = next(intake.plan(c, cfg, rows=[row]))
    if not any(lo <= seq <= hi for lo, hi in intake.intervals(planned)):
        blocked = {"delegated": "委派子任务仅索引", "routine": "仅处理含长期信号的会话，本段没有命中", "relay": "没有直接用户消息", "automation": "自动任务仅索引",
                   "project": "项目未选中", "index": "当前只建索引", "source": "来源仅索引", "override": "会话仅索引",
                   "disabled": "来源未开启", "baseline": "首次扫描尚未完成", "history": "不在选定历史范围",
                   "failed": "摘要失败，可在概览重试"}
        why = blocked.get(planned["decision"])
        if not intake.allowed(planned, cfg["history_mode"], intake.cutoff_at(cfg, now_iso()), seq, event["ts"]):
            why = why or "此消息在本次历史范围以外"
        why = why or undigested_reason(c, cfg, s, seq)
        lines.append(f"1 摘要 · 还没摘要到这一行：{why}" if requests else f"1 摘要 ✗ 还没摘要到这一行：{why}")
        if requests:
            return memories_step(c, s, seq, said, lines, handled_by(c, requests))
        return lines, f"断在摘要：{why}。"
    d = c.execute("SELECT * FROM digests WHERE session_id=? AND from_seq<=? AND to_seq>=? ORDER BY id DESC LIMIT 1",
                  (s["id"], seq, seq)).fetchone()
    if not d:
        skipped = any(v.get("session") == s["id"] and v.get("from_seq", 0) <= seq <= v.get("to_seq", -1) and v.get("outcome") == "skip"
                      for b in c.execute("SELECT trace FROM batches WHERE kind='digest' AND trace IS NOT NULL")
                      for v in (json.loads(b[0]).get("inputs") or {}).values())
        why = "模型把这一段标为不值得摘要（测试、试运行或简单问答）" if skipped else "这一段没有摘要，可能被模型标为不值得摘要，或者摘要被重新生成时删掉了"
        lines.append(f"1 摘要 ✗ {why}")
        return lines, f"断在摘要：{why}。"
    best = max(d["body"].splitlines() or [""], key=lambda x: overlap(said, x))
    mentioned = quotes_part(said, d["body"]) or overlap(said, best) >= 0.5
    lines.append(f"1 摘要 {'✓' if mentioned else '✗'} 第 {d['from_seq']}–{d['to_seq']} 行的摘要 #{d['id']}（{day(d['created_at'])}）"
                 + (f"写到了：{clip(best, 200)}" if mentioned else f"没有写到这句话，最接近的一行：{clip(best, 200)}"))
    if not mentioned:
        if requests:
            return memories_step(c, s, seq, said, lines, handled_by(c, requests))
        return lines, "断在摘要：写摘要的模型没有把这句话写进去，合并环节看不到它。"

    # 2. consolidation
    if not d["memory_eligible"]:
        return lines, "仅保留摘要，未进入长期记忆整理。"
    if not d["consumed_at"] and not intake.digest_allowed(c, cfg, d):
        return lines, "当前处理范围不允许将此摘要用于长期记忆。"
    found = digest_batches(c, d)
    if not d["consumed_at"] and not found:
        n = len(pipeline.pending_inputs(c))
        last = pipeline.last_ok(c, "consolidate")
        when = mem.iso_days_before(last, -cfg["pipeline"]["consolidate_interval_hours"] / 24) if last else "下一次"
        why = (f"摘要还没合并：现在有 {n} 份摘要待合并，自动模式攒够 {cfg['pipeline']['consolidate_min_inputs']} 份"
               f"或到 {day(when)} 才合并，也可以手动点“更新记忆”")
        lines.append(f"2 合并 ✗ {why}")
        return lines, f"还没走到合并：{why}。"
    conclusion = None
    for f in found:
        b = f["batch"]
        titles = {a: (mem.get(c, mid) or {"title": "（已删除的记忆）"})["title"] for a, mid in f["memories"].items()}
        about = [o for o in f["cited"] if any(overlap(said, str(e.get("quote") or "")) >= 0.3 or same_words(said[:30], str(e.get("quote") or ""))
                                              for e in o.get("evidence") or [] if isinstance(e, dict))]
        head = f"2 {'合并' if b['kind'] == 'consolidate' else '复查'} 批次 {b['id']}（{day(b['started_at'])}，{b['trigger']}）" + (f"，这份摘要是 {f['alias']}" if f["alias"] else "")
        if not about:
            others = "、".join(describe_op(o, titles) for o in f["cited"]) or "没有"
            lines.append(f"{head}：✗ 模型没有为这句话做操作；它对这份摘要做的操作：{others}")
            conclusion = conclusion or "断在合并：模型看到了摘要里的这句话，但判断不需要记（没有输出 add 或 confirm）。这通常是提示词里“记什么”的规则把它排除了。"
            continue
        lines.append(f"{head}：")
        for o in about:
            outcome = op_outcome(c, f, o)
            lines.append(f"   {describe_op(o, titles)} → {outcome}")
            if outcome.startswith("被执行器拒绝"):
                conclusion = conclusion or f"断在执行器：模型想记，但{outcome[2:]}。"
            else:
                conclusion = "通过了合并。"

    return memories_step(c, s, seq, said, lines, conclusion)


def handled_by(c, requests) -> str:
    return "由用户要求记住的请求处理：" + remember.describe(c, requests[-1])


def memories_step(c, s, seq, said, lines, conclusion) -> tuple[list[str], str]:
    made = memories_from(c, s["id"], seq)
    related = [m for m in made if overlap(said, m["quote"] or "") >= 0.3 or same_words(said[:30], m["quote"] or "")]
    if related:
        lines.append("3 记忆")
        for m in related:
            note = mem.status_note(c, m)
            lines.append(f"   ‹{m['id'][:8]}› [{m['kind']}] {m['scope']} · {m['title']} · {STATUS.get(m['status'], m['status'])}" + (f"（{note}）" if note else ""))
        live = [m for m in related if m["status"] in mem.LIVE]
        if live:
            return lines, "记住了：" + "、".join(f"‹{m['id'][:8]}›「{m['title']}」" for m in live) + "。"
        waiting = [m for m in related if m["status"] == "review"]
        if waiting:
            return lines, "等你决定：" + "、".join(f"‹{m['id'][:8]}›「{m['title']}」" for m in waiting) + " 在“待审核”里。"
        return lines, "曾经记住，后来不再有效：" + "；".join(f"「{m['title']}」{STATUS.get(m['status'], m['status'])}" for m in related) + "。"
    deleted = [r for r in c.execute("SELECT * FROM deleted_memories") if overlap(said, r["content"] or "") >= 0.4]
    if deleted:
        lines.append("3 记忆 ✗ 来自这句话的记忆被你删除了：" + "、".join(f"「{r['title']}」（{day(r['deleted_at'])}）" for r in deleted))
        return lines, "记住过，但被你删除了。"
    lines.append("3 记忆 ✗ 没有引用这句话的有效记忆")
    return lines, conclusion or "没有找到对应的记忆。"


# ---- a memory -----------------------------------------------------------------------------

def trace_memory(c, cfg, m) -> list[str]:
    n = mem.source_count(c, m["id"])
    note = mem.status_note(c, m)
    lines = [f"‹{m['id'][:8]}› {m['title']}",
             f"[{m['kind']}] {m['scope']} · {STATUS.get(m['status'], m['status'])}" + (f"（{note}）" if note else "")
             + f" · {'用户明确表达' if m['origin'] == 'explicit' else '推断'} · 可信度 {mem.score(m, n, cfg):.2f} · 来源 {n} 个"
             + (" · 已固定" if m["pinned"] else "") + (" · 你改过" if m["user_edited"] else ""),
             m["content"] or "", "", "来源："]
    for e in c.execute("""SELECT e.*, s.title AS session_title, s.source FROM evidence e LEFT JOIN sessions s ON s.id=e.ref
                          WHERE e.memory_id=? ORDER BY e.observed_at""", (m["id"],)):
        level = {2: "用户原话", 1: "摘要原文"}.get(e["verified"], "未核实")
        lines.append(f"- {day(e['observed_at'])} {e['source'] or e['source_kind']} {e['ref']} 第 {e['from_seq']}–{e['to_seq']} 行 · 批次 {e['batch_id']} · {e['op']} · {level}")
        lines.append(f"  「{clip(e['quote'] or '', 200)}」 会话：{clip(e['session_title'] or '', 60)}")
    lines += ["", "经过："]
    for v in c.execute("SELECT * FROM memory_versions WHERE memory_id=? ORDER BY id", (m["id"],)):
        lines.append(f"- {day(v['created_at'])} {v['op']} · {v['actor']}" + (f" · 批次 {v['batch_id']}" if v["batch_id"] else "") + (f" · {v['note']}" if v["note"] else ""))
    for p in c.execute("SELECT * FROM proposals WHERE memory_id=? ORDER BY id", (m["id"],)):
        lines.append(f"- {day(p['created_at'])} 建议 {p['op']}（{p['reason']}）→ {p['status']}")
    used = mem.recall_counts(c, m["id"])
    lines.append(f"- 交给 agent {used['recalled']} 次" + (f"，最近 {day(used['last_recalled_at'])}" if used["last_recalled_at"] else ""))
    for r in c.execute("SELECT * FROM recalls WHERE memory_id=? AND op='flag' ORDER BY at", (m["id"],)):
        lines.append(f"- {day(r['at'])} agent 报告不符：{r['query']}")
    return lines


# ---- entry -----------------------------------------------------------------------------

def trace(c, cfg, query: str) -> str:
    query = str(query or "").strip()
    if not query:
        raise ValueError("要查的原话或记忆编号")
    if re.fullmatch(r"[0-9a-f]{6,32}", query.lower()):
        rows = c.execute("SELECT * FROM memories WHERE id LIKE ?", (query.lower() + "%",)).fetchall()
        if len(rows) == 1:
            return "\n".join(trace_memory(c, cfg, rows[0]))
        gone = c.execute("SELECT * FROM deleted_memories WHERE id LIKE ?", (query.lower() + "%",)).fetchone()
        if gone:
            return f"‹{gone['id'][:8]}› {gone['title']}\n已被你删除于 {day(gone['deleted_at'])}，证据和经过都已清除，只留下内容作为教训：\n{gone['content']}"
    hits = find_statements(c, query)
    if not hits:
        return f"没有在会话里找到你说过的「{query}」。换成原话里的一段，或者少几个字再试。"
    out = []
    for score, event in hits:
        lines, conclusion = trace_statement(c, cfg, event)
        if score < 1:
            lines[0] += f"（和查询的相似度 {score:.0%}）"
        out.append("\n".join(lines + [f"结论：{conclusion}"]))
    return "\n\n".join(out)
