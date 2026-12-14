"""Cases and replay: check a change to the rules against what went right and wrong before.

A case is one thing the user said, with the digest that carried it and what should happen:
"record" (it should become a memory, optionally of certain kinds) or "skip" (it should not, or
not as certain kinds). The digest and the user's words are copied into the case, so it still
replays after the session is re-digested or deleted.

Replay sends the cases to the memory agent with the consolidation prompt, as if no memories
existed yet, and checks what it would do. Nothing is written to memory. Pass `instructions`
to try other extra consolidation instructions without saving them. Each replay calls the model
once per few digests, so it only runs when asked.
"""
from __future__ import annotations

import json
from model_api import target as model_target

import diagnose
import pipeline
from adapters import clip, now_iso
from agent import run_agent

EXPECT = ("record", "skip")
WRITES = ("add", "revise", "supersede", "confirm")


def add_case(c, statement, expect, kinds=(), note="", source="manual") -> dict:
    if expect not in EXPECT:
        raise ValueError(f"expect 只能是 {' / '.join(EXPECT)}")
    statement = str(statement or "").strip()
    d, said = None, statement
    hits = diagnose.find_statements(c, statement, 1)
    if hits:
        event = hits[0][1]
        said = event["body"] if len(event["body"]) <= 2 * len(statement) + 20 else statement  # keep the part that matters
        d = c.execute("SELECT * FROM digests WHERE session_id=? AND from_seq<=? AND to_seq>=? ORDER BY id DESC LIMIT 1",
                      (event["session_id"], event["seq"], event["seq"])).fetchone()
    if not d:  # words the digest wrote, e.g. a rule the assistant summed up
        d = c.execute("SELECT * FROM digests WHERE body LIKE ? ORDER BY id DESC LIMIT 1", (f"%{statement}%",)).fetchone()
        said = statement
    if not d:
        raise ValueError("找不到写到这句话的摘要。先用 amh trace 看它断在哪；还没写摘要的会话做不成案例")
    d = c.execute("SELECT d.*, s.source FROM digests d LEFT JOIN sessions s ON s.id=d.session_id WHERE d.id=?", (d["id"],)).fetchone()
    item = pipeline.digest_item(d)
    cid = c.execute("""INSERT INTO cases(expect, kinds, statement, note, source, session_id, from_seq, to_seq, digest_id, header, digest,
                       user_text, observed_at, projects, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (expect, json.dumps([k for k in kinds if k]), clip(said, 1000), note, source, d["session_id"], d["from_seq"], d["to_seq"],
                     d["id"], item["header"], d["body"], pipeline.user_text(c, d["session_id"], d["from_seq"], d["to_seq"]),
                     item["observed_at"], json.dumps(item["projects"], ensure_ascii=False), now_iso())).lastrowid
    return dict(c.execute("SELECT * FROM cases WHERE id=?", (cid,)).fetchone())


def describe(case) -> str:
    kinds = json.loads(case["kinds"] or "[]")
    if case["expect"] == "record":
        want = "应该记" + (f"（记为 {'/'.join(kinds)}）" if kinds else "")
    else:
        want = f"不应该记为 {'/'.join(kinds)}" if kinds else "不应该记"
    return f"#{case['id']} {want}：「{clip(' '.join(case['statement'].split()), 60)}」" + (f" · {case['note']}" if case["note"] else "")


def list_cases(c) -> str:
    rows = c.execute("SELECT * FROM cases ORDER BY id").fetchall()
    return "\n".join(describe(r) for r in rows) or "还没有案例。用 amh case add 原话 --expect record|skip 添加。"


def remove_case(c, cid) -> str:
    if not c.execute("DELETE FROM cases WHERE id=?", (int(cid),)).rowcount:
        raise KeyError(f"没有案例 #{cid}")
    return f"已删除案例 #{cid}"


def related(op, alias, statement) -> bool:
    """The op cites this case's digest, and its quote or the memory it writes is about the statement:
    the model may cite another line of the digest that says the same thing."""
    cited = [str(e.get("quote") or "") for e in op.get("evidence") or [] if isinstance(e, dict) and e.get("input") == alias]
    if not cited:
        return False
    written = f"{op.get('title') or ''} {op.get('content') or ''}"
    return (any(diagnose.overlap(statement, q) >= 0.3 or diagnose.same_words(statement[:30], q) for q in cited)
            or diagnose.overlap(statement, written) >= 0.4)


def judge(case, ops) -> tuple[bool, str]:
    kinds = json.loads(case["kinds"] or "[]")
    writes = [o for o in ops if o.get("op") in WRITES]
    did = "、".join(f"{o.get('op')} [{o.get('kind') or '-'}]「{o.get('title') or o.get('id') or ''}」" for o in writes) or "没有记"
    if case["expect"] == "record":
        ok = any(not kinds or o.get("kind") in kinds for o in writes)
    else:
        ok = not any(not kinds or o.get("kind") in kinds for o in writes)
    return ok, did


def run_replay(c, cfg, case_ids=None, instructions=None) -> dict:
    sql, args = "SELECT * FROM cases", ()
    if case_ids:
        sql += f" WHERE id IN ({','.join('?' * len(case_ids))})"
        args = tuple(int(i) for i in case_ids)
    cases = c.execute(sql + " ORDER BY id", args).fetchall()
    if not cases:
        raise ValueError("没有可重放的案例")
    groups: dict[str, list] = {}
    for case in cases:  # one input per digest, as in a real run
        groups.setdefault(case["digest"], []).append(case)
    chunks = [list(groups.items())[i:i + cfg["pipeline"]["consolidate_max_inputs"]]
              for i in range(0, len(groups), cfg["pipeline"]["consolidate_max_inputs"])]
    results, outputs, version = [], [], ""
    for chunk in chunks:
        blocks, aliases, projects = [], {}, set()
        for i, (body, group) in enumerate(chunk):
            alias = f"D{i + 1}"
            aliases[alias] = group
            blocks.append(pipeline.source_rule(cfg, group[0]["source"]) + f"### {alias} · {group[0]['header']}\n{body}")
            projects |= set(json.loads(group[0]["projects"] or "[]"))
        scopes = {"global"} | {f"project:{p}" for p in projects}
        base, prompt = pipeline.consolidate_prompt(c, cfg, blocks, scopes, projects, "（暂无）", instructions)
        version = pipeline.prompt_version(base)
        output = run_agent(model_target(cfg), prompt, cfg["memory_agent_timeout_seconds"])
        outputs.append(output)
        ops = [o for o in output.get("ops") or [] if isinstance(o, dict)]
        for alias, group in aliases.items():
            for case in group:
                ok, did = judge(case, [o for o in ops if related(o, alias, case["statement"])])
                results.append({"case": case["id"], "ok": ok, "did": did})
    passed = sum(r["ok"] for r in results)
    rid = c.execute("INSERT INTO replays(at, prompt, instructions, results, passed, total, output) VALUES(?,?,?,?,?,?,?)",
                    (now_iso(), version, instructions, json.dumps(results, ensure_ascii=False), passed, len(results),
                     clip(json.dumps(outputs, ensure_ascii=False), 100000))).lastrowid
    return {"id": rid, "passed": passed, "total": len(results), "results": results, "prompt": version}


def report(c, run) -> str:
    cases = {r["id"]: r for r in c.execute("SELECT * FROM cases")}
    before = c.execute("SELECT * FROM replays WHERE id<? ORDER BY id DESC LIMIT 1", (run["id"],)).fetchone()
    previous = {r["case"]: r["ok"] for r in json.loads(before["results"])} if before else {}
    lines = [f"重放 #{run['id']} · 提示词 {run['prompt']} · 通过 {run['passed']}/{run['total']}"
             + (f"（上一次 #{before['id']} 提示词 {before['prompt']}：{before['passed']}/{before['total']}）" if before else "")]
    for r in run["results"]:
        mark = "✓" if r["ok"] else "✗"
        change = "" if r["case"] not in previous or previous[r["case"]] == r["ok"] else ("（新通过）" if r["ok"] else "（新失败）")
        lines.append(f"{mark} {describe(cases[r['case']])}{change}\n   模型：{r['did']}")
    return "\n".join(lines)
