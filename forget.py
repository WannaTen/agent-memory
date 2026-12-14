"""Forget requests: the user asks the agent in a session to forget a memory.

The agent finds the memory (amh search), then runs `amh forget <id>… --said "the user's words"`.
As for remember, the words must be in a recent user message. The memories are archived as if
the user had archived them in the UI: no longer given to agents, kept with their evidence, and
shown to the model as what not to record again. Memories that rest on the same words of the
user are listed so the agent can ask whether they go too; nothing else is forgotten silently.
"""
from __future__ import annotations

import diagnose
import memory as mem
import recall
import remember
from adapters import clip, now_iso


def same_source(c, m) -> list:
    """Other live memories citing the same words in the same session as this one."""
    quotes = c.execute("SELECT ref, quote FROM evidence WHERE memory_id=?", (m["id"],)).fetchall()
    out = []
    for other in c.execute("SELECT * FROM memories WHERE status IN ('active','stale') AND id<>?", (m["id"],)).fetchall():
        theirs = c.execute("SELECT ref, quote FROM evidence WHERE memory_id=?", (other["id"],)).fetchall()
        if any(a["ref"] == b["ref"] and diagnose.quotes_part(a["quote"] or "", b["quote"] or "") for a in quotes for b in theirs):
            out.append(other)
    return out


def forget(c, cfg, req: dict) -> dict:
    refs = [str(r).strip() for r in req.get("ids") or [] if str(r).strip()]
    if not refs:
        raise ValueError("要忘掉哪条记忆？先用 amh search 找到编号")
    said = str(req.get("said") or "").strip()
    event = remember.locate(c, said, str(req.get("cwd") or ""), str(req.get("session") or ""))
    targets = [recall.find(c, r) for r in refs]
    note = f"用户在会话里要求忘掉：「{clip(said, 200)}」（{event['session_id']} 第 {event['seq']} 行）"
    lines, done, related = [], [], {}
    for m in targets:
        if m["status"] not in mem.LIVE:
            lines.append(f"‹{m['id'][:8]}›「{m['title']}」已经不是有效记忆（{m['status']}），没有改动")
            continue
        mem.update_memory(c, m["id"], "user", "archive", None, note=note, status="archived")
        done.append(m["id"])
        lines.append(f"已忘掉 ‹{m['id'][:8]}›「{m['title']}」" + ("（它原本是固定的）" if m["pinned"] else ""))
        for r in same_source(c, m):
            related.setdefault(r["id"], r)
    recall.log(c, "forget", done, req.get("agent"), req.get("session"), event["project"], said)
    related = [r for mid, r in related.items() if mid not in done]
    if done:
        lines.append("已归档，退出记忆搜索和自动注入。历史会话摘要仍可查，整理时会参考最近的归档记录。删错了可以在“记忆”页的“已归档”里恢复。")
    if related:
        lines.append("这些记忆依据的是同一段原话，要不要一起忘掉，请问用户：")
        lines += [f"- ‹{r['id'][:8]}›「{r['title']}」" for r in related]
    return {"text": "\n".join(lines), "ids": done, "at": now_iso()}
