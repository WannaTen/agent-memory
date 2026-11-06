"""Model-facing steps of the memory pipeline and the background job that runs them.

digest → consolidate → compact → rollup, with the lifecycle before and after; see
docs/memory-design.md. Every model answer goes through memory.py, which decides what
actually changes.
"""
from __future__ import annotations

import itertools
import json
import threading
from datetime import timedelta
from pathlib import Path

import memory as mem
from adapters import MEMORY_AGENT_MARK, clip, now_iso, redact
from agent import run_agent
from store import config, conn, project_name, projects_touched, since_cutoff

TOOL_RUN_CHARS = 300
PREVIOUS_DIGEST_CHARS = 1500
MEMORY_CONTEXT_CHARS = 30000
COMPACT_CONTEXT_CHARS = 60000
ROLLUPS_PER_RUN = 10

DIGEST_PROMPT = MEMORY_AGENT_MARK + """
你在为 coding-agent 会话写摘要，供之后整理长期记忆和写工作日志使用。会话已预先裁剪：工具输出和推理已删除，→ 开头是工具调用摘要，✗ 开头是失败的工具调用。
每个会话的标题行给出启动目录所在的项目（project）和实际工作过的项目（涉及）。标注“接续”的会话附有前文摘要，只总结新出现的部分，不要重复前文。

对每个会话给出：
- project：这段内容主要在做哪个项目。优先从标题行的项目里选；工作在启动目录下的某个子项目里进行时，写那个子目录名；跨多个项目或不针对具体项目时，用启动目录的项目。
- skip：只是测试、试运行或简单问答，以后不需要知道任何内容时为 true，此时不写 digest。拿不准就写摘要。
- digest：一段中文摘要，5–10 行，只写会话里实际发生的事，不推测：
  - 目标：用户想做什么
  - 结果：做成了什么，停在哪里
  - 决定：做出的选择及理由。写清是用户决定的，还是助手提出、用户同意的；助手提议而用户没有表态的不算决定
  - 问题：遇到的问题和解决办法
  - 遗留：没完成或等用户决定的事
  - 用户原话：用户明确表达的要求、偏好、纠正或决定，用「」逐字引用用户消息里的原文，不改写、不拼接
  没有内容的项省略。不要写入密钥、密码、token。

只输出 JSON：{"digests":[{"session":"S1","project":"项目名","skip":false,"digest":"..."}]}
"""

CONSOLIDATE_PROMPT = MEMORY_AGENT_MARK + """
你在维护一份长期记忆。下面是已有的相关记忆（M 开头），以及新的输入：会话摘要（D 开头）和其他 agent 自己记下的记忆（X 开头）。

长期记忆只收以后的会话还用得上的信息：
- 用户的要求、偏好和纠正，以后遇到同类情况仍然适用
- 做出的决定及理由，包括否定过的方案
- 不看代码和 git 记录就无法知道的事实：环境、工具、账号、外部位置、约定
不要记：
- 进度和状态，例如测试通过数、是否已提交、“截至某日尚未完成”。这些属于工作日志
- 能直接从代码、文档或 git 历史里读到的实现细节
- 一次性任务的执行过程、临时调试步骤、测试会话
- 助手提出而用户没有采纳的建议
- 与工作无关的个人生活信息

根据输入输出对记忆的操作：
- add：新的、值得长期记住的信息。
- confirm：已有记忆在输入里再次得到印证，内容不变。
- revise：补充或修正已有记忆的细节，给出完整的新内容。
- supersede：输入与已有记忆冲突，给出取而代之的新内容。
- retire：已有记忆不再成立，例如方案已放弃、描述的状态已经过去，或它本来就属于上面“不要记”的内容。
规则：
- 只依据输入，不编造；不写密钥、密码、token。
- 每条记忆只陈述一件事，脱离上下文也能看懂；日期写成绝对日期。
- 每个操作都必须带 evidence：[{"input":"D1","quote":"..."}]，quote 逐字摘自该输入。
- origin：证据是用户原话（摘要里用「」引用的内容），并且记忆没有超出原话的意思，为 explicit；否则为 inferred。
- scope：用户对 agent 工作方式的通用要求用 "global"，即使是在某个项目里说的；只对某个项目成立的用 "project:<项目名>"，项目名只能取自证据所在输入标题行的 project 或“涉及”。
- kind 只能是：{kinds}
- 没有需要做的就输出空列表。

只输出 JSON：
{"ops":[
 {"op":"add","kind":"default","scope":"global","title":"短标题","content":"...","origin":"explicit","evidence":[{"input":"D1","quote":"..."}]},
 {"op":"confirm","id":"M2","evidence":[{"input":"D1","quote":"..."}]},
 {"op":"revise","id":"M3","title":"...","content":"...","origin":"inferred","evidence":[...]},
 {"op":"supersede","id":"M4","title":"...","content":"...","origin":"explicit","evidence":[...]},
 {"op":"retire","id":"M5","reason":"...","evidence":[...]}
]}
"""

COMPACT_PROMPT = MEMORY_AGENT_MARK + """
下面是同一范围（{scope}）里的记忆。找出说的是同一件事、可以合并的条目：
- 只合并确实重复、或描述同一事实的条目；相关但不同的事不要合并，也不要概括成一条。
- 合并后的内容必须保留各条的全部具体信息。
- 没有可合并的就输出空列表。

只输出 JSON：{"merges":[{"ids":["M1","M4"],"title":"...","content":"..."}]}
"""

ROLLUP_PROMPT = MEMORY_AGENT_MARK + """
把下面 {project} 在 {period} 的工作记录汇总成一段中文工作日志，5–15 行：做了哪些事、结果如何、重要决定、还没完成的事。只依据记录，不推测。

只输出 JSON：{"summary":"..."}
"""


def stage_prompt(cfg: dict, stage: str, base: str) -> str:
    """Keep the output contract and recursion marker while adding user preferences."""
    extra = cfg.get(stage + "_instructions", "").strip()
    if not extra:
        return base
    return base + "\n## 用户补充要求\n" + extra + "\n\n继续遵守上述 JSON 输出结构、证据和隐私规则。仅处理下方提供的输入，不调用工具。\n"


# ---- context building -------------------------------------------------------------

def event_line(e) -> str:
    if e["kind"] == "tool_call":
        return f"  → {e['body']}"
    if e["kind"] == "tool_error":
        return f"  ✗ {e['body']}"
    return f"[{(e['ts'] or '')[:16].replace('T', ' ')}] {e['role']}: {e['body']}"


def tool_run(run) -> tuple[int, str, str]:
    label = f"  → {len(run)} 次工具调用：" if len(run) > 1 else "  → "
    return run[-1][0], label + clip("; ".join(body for _, body, _ in run), TOOL_RUN_CHARS), run[-1][2]


def context_units(rows):
    """Yield (last_seq, text, ts) per record; a run of consecutive tool calls becomes one capped line."""
    run = []
    for seq, group in itertools.groupby(rows, key=lambda r: r["seq"]):
        group = list(group)
        if all(r["kind"] == "tool_call" for r in group):
            run += [(seq, r["body"], r["ts"]) for r in group]
            continue
        if run:
            yield tool_run(run)
            run = []
        yield seq, "\n".join(event_line(r) for r in group), group[-1]["ts"]
    if run:
        yield tool_run(run)


def start_batch(c, kind, trigger) -> int:
    bid = c.execute("INSERT INTO batches(kind, trigger, started_at, status) VALUES(?,?,?,'running')", (kind, trigger, now_iso())).lastrowid
    c.commit()
    return bid


def finish_batch(c, bid, status, stats=None, error=None):
    c.execute("UPDATE batches SET finished_at=?, status=?, stats=?, error=? WHERE id=?",
              (now_iso(), status, json.dumps(stats or {}, ensure_ascii=False), error, bid))
    c.commit()


def in_batch(c, kind, trigger, work):
    """Run work(batch_id) in one transaction; a failure rolls everything back and is recorded."""
    bid = start_batch(c, kind, trigger)
    tracking = JOB["running"] and threading.current_thread().ident == JOB.get("thread_id")
    if tracking:
        JOB["batch_started_at"] = now_iso()
    try:
        stats = work(bid)
        finish_batch(c, bid, "ok", stats)
        if tracking:
            JOB["batch_counts"] = {**JOB["batch_counts"], kind: JOB["batch_counts"].get(kind, 0) + 1}
        return stats
    except Exception as e:
        c.rollback()
        finish_batch(c, bid, "error", error=str(e)[:2000])
        raise
    finally:
        if tracking:
            JOB["batch_started_at"] = None


def last_ok(c, kind):
    row = c.execute("SELECT MAX(finished_at) FROM batches WHERE kind=? AND status='ok'", (kind,)).fetchone()
    return row[0]


# ---- 1. session digests -------------------------------------------------------------

def digest_candidates(c, cfg, now=None):
    """Sessions with undigested content that have gone idle, or that already hold a full chunk.
    Returns (eligible, waiting) where waiting counts sessions still in progress."""
    p, now = cfg["pipeline"], now or now_iso()
    idle_before = mem.iso_days_before(now, p["digest_idle_minutes"] / 1440)
    rows = c.execute("""SELECT s.*,
          (SELECT COUNT(*) FROM events e WHERE e.session_id=s.id AND e.role='user' AND e.kind='message') AS user_msgs,
          (SELECT COALESCE(SUM(LENGTH(body)), 0) FROM events e WHERE e.session_id=s.id AND e.seq > s.digested_seq) AS pending_chars
        FROM sessions s WHERE s.last_seq > s.digested_seq AND COALESCE(s.updated_at, '') >= ? ORDER BY s.updated_at""",
                     (since_cutoff(cfg),)).fetchall()
    eligible, waiting = [], 0
    for s in rows:
        if s["user_msgs"] < p["digest_min_user_messages"]:
            continue
        if (s["updated_at"] or "") <= idle_before or s["pending_chars"] >= p["digest_context_chars"]:
            eligible.append(s)
        else:
            waiting += 1
    return eligible, waiting


def build_digest_batch(c, sessions, budget):
    picked, blocks, room = [], [], budget
    for s in sessions:
        rows = c.execute("SELECT seq, ts, role, kind, body FROM events WHERE session_id=? AND seq>? ORDER BY seq, sub",
                         (s["id"], s["digested_seq"])).fetchall()
        if not rows:
            continue
        alias = f"S{len(picked) + 1}"
        touched = [p for p in projects_touched(c, s["id"], rows[0]["seq"], rows[-1]["seq"]) if p != s["project"]]
        head = f"### {alias} · {s['source']} · project={s['project'] or '-'}" + (f" · 涉及：{'、'.join(touched)}" if touched else "")
        if s["digested_seq"] >= 0:
            prev = c.execute("SELECT body FROM digests WHERE session_id=? ORDER BY to_seq DESC LIMIT 1", (s["id"],)).fetchone()
            head += " · 接续" + (f"\n前文摘要：\n{clip(prev['body'], PREVIOUS_DIGEST_CHARS)}\n新内容：" if prev else "")
        room -= len(head) + 2
        lines, last, ts_end = [], None, ""
        for seq, text, ts in context_units(rows):
            if len(text) + 1 > room:
                if not picked and not lines:  # one oversized record: send what fits
                    lines.append(text[:max(room, 0)])
                    last, ts_end = seq, ts
                break
            lines.append(text)
            room -= len(text) + 1
            last, ts_end = seq, ts
        if not lines:
            break
        picked.append({"alias": alias, "session": s, "from_seq": rows[0]["seq"], "to_seq": last, "touched": touched,
                       "ts_start": rows[0]["ts"], "ts_end": ts_end or s["updated_at"]})
        blocks.append(head + "\n" + "\n".join(lines))
        if room <= 0:
            break
    return picked, blocks


def digest_projects(c, s, touched, claimed) -> list[str]:
    """The project a digest is filed under, first, then the others it touched. The model's choice
    stands only if the session worked there, it is a folder under the launch directory, or it is a known project."""
    allowed = [p for p in dict.fromkeys([s["project"], *touched]) if p]
    name = str(claimed or "").strip().removeprefix("project:").strip()
    if name and name not in allowed:
        child = Path(s["cwd"] or "") / name
        if s["cwd"] and "/" not in name and name not in (".", "..") and child.is_dir():
            name = project_name(str(child))
        elif not c.execute("SELECT 1 FROM sessions WHERE project=? UNION SELECT 1 FROM digests WHERE project=?", (name, name)).fetchone():
            name = ""
    if not name:
        return allowed
    return [name, *(p for p in allowed if p != name)]


def digest_step(cfg, trigger) -> dict | None:
    c = conn()
    try:
        candidates, _ = digest_candidates(c, cfg)
        picked, blocks = build_digest_batch(c, candidates, cfg["pipeline"]["digest_context_chars"])
        if not picked:
            return None

        def work(bid):
            result = run_agent(cfg["digest_agent_command"] or cfg["memory_agent_command"], stage_prompt(cfg, "digest", DIGEST_PROMPT) + "\n" + "\n\n".join(blocks),
                               cfg["memory_agent_timeout_seconds"])
            answers = {str(d.get("session")): d for d in result.get("digests") or [] if isinstance(d, dict)}
            done = skipped = 0
            for p in picked:
                d, s = answers.get(p["alias"]) or {}, p["session"]
                body = str(d.get("digest") or "").strip()
                if d.get("skip") is True and not body:
                    c.execute("UPDATE sessions SET digested_seq=? WHERE id=?", (p["to_seq"], s["id"]))
                    skipped += 1
                    continue
                if not body:
                    continue
                projects = digest_projects(c, s, p["touched"], d.get("project"))
                c.execute("""INSERT INTO digests(session_id, project, projects, from_seq, to_seq, ts_start, ts_end, body, batch_id, created_at)
                             VALUES(?,?,?,?,?,?,?,?,?,?)""",
                          (s["id"], projects[0] if projects else s["project"], json.dumps(projects, ensure_ascii=False), p["from_seq"],
                           p["to_seq"], p["ts_start"], p["ts_end"], redact(clip(body, 4000)), bid, now_iso()))
                c.execute("UPDATE sessions SET digested_seq=? WHERE id=?", (p["to_seq"], s["id"]))
                done += 1
            return {"sessions": len(picked), "digests": done, "skipped": skipped}

        return in_batch(c, "digest", trigger, work)
    finally:
        c.close()


# ---- 2. consolidation ------------------------------------------------------------------

def pending_inputs(c) -> list[dict]:
    """Unconsumed digests and changed imports, oldest first."""
    items = []
    for d in c.execute("SELECT d.*, s.source FROM digests d LEFT JOIN sessions s ON s.id=d.session_id WHERE d.consumed_at IS NULL"):
        projects = [p for p in dict.fromkeys([d["project"], *json.loads(d["projects"] or "[]")]) if p]  # project wins after a rename
        also = f" · 涉及：{'、'.join(projects[1:])}" if len(projects) > 1 else ""
        items.append({"type": "digest", "row": d, "observed_at": d["ts_end"] or d["created_at"], "projects": projects,
                      "header": f"会话摘要 · {d['source'] or '-'} · project={d['project'] or '-'}{also} · {(d['ts_end'] or '')[:10]}",
                      "text": d["body"]})
    for x in c.execute("SELECT * FROM imports WHERE removed_at IS NULL AND (consumed_hash IS NULL OR consumed_hash != hash)"):
        items.append({"type": "import", "row": x, "observed_at": x["updated_at"], "projects": [x["project"]] if x["project"] else [],
                      "header": f"{x['source']} 的记忆 · project={x['project'] or '-'} · 修改于 {(x['updated_at'] or '')[:10]}",
                      "text": f"{x['title']}\n{x['body']}"})
    items.sort(key=lambda i: i["observed_at"] or "")
    return items


def user_text(c, session_id, from_seq, to_seq) -> str:
    """What the user actually typed in a digested range, to check quotes claimed as theirs."""
    return "\n".join(r[0] for r in c.execute("SELECT body FROM events WHERE session_id=? AND role='user' AND kind='message' AND seq BETWEEN ? AND ?",
                                                (session_id, from_seq, to_seq)))


def memory_context(c, cfg, scopes):
    """Live memories in the given scopes, labelled M1..Mn, within MEMORY_CONTEXT_CHARS."""
    aliases, lines, used = {}, [], 0
    marks = ",".join("?" * len(scopes))
    for m in c.execute(f"SELECT * FROM memories WHERE status IN ('active','stale') AND scope IN ({marks}) ORDER BY pinned DESC, last_confirmed_at DESC",
                       tuple(scopes)):
        alias = f"M{len(aliases) + 1}"
        notes = [f"{mem.source_count(c, m['id'])} 个来源", f"最近确认 {(m['last_confirmed_at'] or '')[:10]}"]
        notes += [label for flag, label in ((m["status"] == "stale", "已过期"), (m["pinned"], "已固定"), (m["origin"] == "explicit", "用户明确表达"))
                  if flag]
        line = f"{alias} [{m['kind']}] {m['scope']} · {m['title']}：{clip(m['content'], 500)}（{'，'.join(notes)}）"
        if used + len(line) > MEMORY_CONTEXT_CHARS:
            break
        aliases[alias] = m["id"]
        lines.append(line)
        used += len(line) + 1
    return aliases, "\n".join(lines) or "（暂无）"


def consolidate_step(cfg, trigger) -> dict | None:
    c = conn()
    try:
        items = pending_inputs(c)
        if not items:
            return None
        picked, blocks, inputs, room = [], [], {}, cfg["pipeline"]["consolidate_context_chars"]
        counters = {"digest": 0, "import": 0}
        for it in items:
            block_len = len(it["header"]) + len(it["text"]) + 10
            if picked and block_len > room:
                break
            counters[it["type"]] += 1
            alias = ("D" if it["type"] == "digest" else "X") + str(counters[it["type"]])
            row = it["row"]
            inputs[alias] = {"source_kind": "session", "ref": row["session_id"], "from_seq": row["from_seq"], "to_seq": row["to_seq"],
                             "text": it["text"], "observed_at": it["observed_at"], "projects": it["projects"],
                             "user_text": user_text(c, row["session_id"], row["from_seq"], row["to_seq"])} if it["type"] == "digest" else \
                            {"source_kind": "import", "ref": row["id"], "from_seq": None, "to_seq": None, "text": it["text"],
                             "observed_at": it["observed_at"], "projects": it["projects"]}
            blocks.append(f"### {alias} · {it['header']}\n{it['text']}")
            picked.append(it)
            room -= block_len
        scopes = {"global"} | {f"project:{p}" for it in picked for p in it["projects"]}
        mem_aliases, mem_text = memory_context(c, cfg, sorted(scopes))
        prompt = (stage_prompt(cfg, "consolidate", CONSOLIDATE_PROMPT.replace("{kinds}", " / ".join(cfg["memory_policies"])))
                  + "\n## 已有记忆\n" + mem_text + "\n\n## 输入\n" + "\n\n".join(blocks))

        def work(bid):
            result = run_agent(cfg["memory_agent_command"], prompt, cfg["memory_agent_timeout_seconds"])
            stats = mem.apply_ops(c, cfg, result.get("ops"), inputs, mem_aliases, bid)
            now = now_iso()
            for it in picked:
                if it["type"] == "digest":
                    c.execute("UPDATE digests SET consumed_at=? WHERE id=?", (now, it["row"]["id"]))
                else:
                    c.execute("UPDATE imports SET consumed_hash=? WHERE id=?", (it["row"]["hash"], it["row"]["id"]))
            stats["demoted"] = mem.enforce_caps(c, cfg, bid)
            stats["inputs"] = len(picked)
            return stats

        return in_batch(c, "consolidate", trigger, work)
    finally:
        c.close()


def should_consolidate(c, cfg, trigger) -> bool:
    n = len(pending_inputs(c))
    if not n:
        return False
    if trigger != "auto" or n >= cfg["pipeline"]["consolidate_min_inputs"]:
        return True
    last = last_ok(c, "consolidate")
    return not last or mem.days_between(last, now_iso()) * 24 >= cfg["pipeline"]["consolidate_interval_hours"]


# ---- 3. compaction -----------------------------------------------------------------------

def compact_scopes(c, cfg) -> tuple[list[str], bool]:
    """Scopes to compact: any over its cap, plus all sizeable scopes when the weekly pass is due."""
    p = cfg["pipeline"]
    last = last_ok(c, "compact")
    weekly = not last or mem.days_between(last, now_iso()) >= p["compact_interval_days"]
    scopes = set()
    for g in c.execute("SELECT scope, kind, COUNT(*) AS n FROM memories WHERE status IN ('active','stale') GROUP BY scope, kind"):
        if g["n"] > mem.policy(cfg, g["kind"])["max_per_scope"] or (weekly and g["n"] >= p["compact_min_items"]):
            scopes.add(g["scope"])
    return sorted(scopes), weekly


def compact_step(cfg, trigger) -> dict | None:
    """One batch per scope, so no transaction stays open across model calls."""
    c = conn()
    try:
        scopes, weekly = compact_scopes(c, cfg)
        if not scopes and not weekly:
            return None
        totals = {"scopes": len(scopes), "merged": 0, "rejected": []}
        if not scopes:  # record the weekly pass so it is not re-checked every run
            in_batch(c, "compact", trigger, lambda bid: dict(totals))
        for scope in scopes:
            aliases, lines, used = {}, [], 0
            for m in c.execute("SELECT * FROM memories WHERE scope=? AND status IN ('active','stale') ORDER BY last_confirmed_at DESC", (scope,)):
                alias = f"M{len(aliases) + 1}"
                line = f"{alias} [{m['kind']}] {m['title']}：{m['content']}"
                if used + len(line) > COMPACT_CONTEXT_CHARS:
                    break
                aliases[alias] = m["id"]
                lines.append(line)
                used += len(line) + 1
            if len(aliases) < 2:
                continue
            prompt = stage_prompt(cfg, "compact", COMPACT_PROMPT.replace("{scope}", scope)) + "\n" + "\n".join(lines)

            def work(bid):
                result = run_agent(cfg["memory_agent_command"], prompt, cfg["memory_agent_timeout_seconds"])
                r = mem.apply_merges(c, scope, result.get("merges"), aliases, bid)
                r["demoted"] = mem.enforce_caps(c, cfg, bid)
                return r

            r = in_batch(c, "compact", trigger, work)
            totals["merged"] += r["merged"]
            totals["rejected"] += [f"{scope} {x}" for x in r["rejected"]]
        return totals
    finally:
        c.close()


# ---- 4. rollups ----------------------------------------------------------------------------

def week_start(ts: str) -> str:
    d = mem.parse_ts(ts)
    return (d - timedelta(days=d.weekday())).date().isoformat() if d else ""


def due_rollups(c, cfg, now=None) -> list[dict]:
    """Weekly rollups for finished weeks older than rollup_weekly_after_days; monthly ones from
    weekly rollups once the month is older than rollup_monthly_after_days."""
    p, now = cfg["pipeline"], now or now_iso()
    weekly_cutoff = mem.iso_days_before(now, p["rollup_weekly_after_days"])[:10]
    monthly_cutoff = mem.iso_days_before(now, p["rollup_monthly_after_days"])[:10]
    have = {(r["period"], r["period_start"], r["project"]) for r in c.execute("SELECT period, period_start, project FROM rollups")}
    groups = {}
    for d in c.execute("SELECT * FROM digests WHERE ts_end IS NOT NULL AND ts_end != '' ORDER BY ts_end"):
        start = week_start(d["ts_end"])
        end = (mem.parse_ts(start + "T00:00:00Z") + timedelta(days=7)).date().isoformat() if start else ""
        if start and end <= weekly_cutoff and ("week", start, d["project"] or "") not in have:
            groups.setdefault(("week", start, d["project"] or ""), []).append(d)
    for r in c.execute("SELECT * FROM rollups WHERE period='week' ORDER BY period_start"):
        month = r["period_start"][:7]
        y, m = int(month[:4]), int(month[5:])
        month_end = f"{y + m // 12:04d}-{m % 12 + 1:02d}-01"
        if month_end <= monthly_cutoff and ("month", month + "-01", r["project"]) not in have:
            groups.setdefault(("month", month + "-01", r["project"]), []).append(r)
    return [{"period": k[0], "period_start": k[1], "project": k[2], "rows": v} for k, v in groups.items()]


def rollup_step(cfg, trigger) -> dict | None:
    c = conn()
    try:
        due = due_rollups(c, cfg)[:ROLLUPS_PER_RUN]
        for g in due:
            if g["period"] == "week":
                text = "\n\n".join(f"[{(d['ts_end'] or '')[:10]}]\n{d['body']}" for d in g["rows"])
                sessions = sorted({d["session_id"] for d in g["rows"]})
                label = f"{g['period_start']} 这一周"
            else:
                text = "\n\n".join(f"[{r['period_start']} 这一周]\n{r['body']}" for r in g["rows"])
                sessions = sorted({s for r in g["rows"] for s in json.loads(r["session_ids"] or "[]")})
                label = g["period_start"][:7]
            prompt = stage_prompt(cfg, "rollup", ROLLUP_PROMPT.replace("{project}", g["project"] or "未归属项目").replace("{period}", label)) + "\n" + text

            def work(bid, g=g, sessions=sessions, prompt=prompt):
                result = run_agent(cfg["digest_agent_command"] or cfg["memory_agent_command"], prompt, cfg["memory_agent_timeout_seconds"])
                c.execute("INSERT OR REPLACE INTO rollups(period, period_start, project, body, session_ids, batch_id, created_at) VALUES(?,?,?,?,?,?,?)",
                          (g["period"], g["period_start"], g["project"], redact(clip(str(result.get("summary") or ""), 6000)),
                           json.dumps(sessions), bid, now_iso()))
                return {"period": g["period"], "period_start": g["period_start"], "project": g["project"]}

            in_batch(c, "rollup", trigger, work)
        return {"rollups": len(due)} if due else None
    finally:
        c.close()


# ---- the job ----------------------------------------------------------------------------------

JOB = {"running": False, "step": "", "trigger": None, "started_at": None, "finished_at": None, "result": None, "error": None,
       "completed_steps": [], "batch_counts": {}, "batch_started_at": None, "progress": None}
JOB_LOCK = threading.Lock()


def lifecycle() -> dict:
    c = conn()
    try:
        stats = mem.run_lifecycle(c, config())
        c.commit()
        return stats
    finally:
        c.close()


def has_pending_work(cfg=None, trigger="manual") -> bool:
    """Recheck eligibility even without new files: idle sessions and failed work can become due."""
    cfg = cfg or config()
    c = conn()
    try:
        eligible, _ = digest_candidates(c, cfg)
        return bool(eligible or (pending_inputs(c) and should_consolidate(c, cfg, trigger)))
    finally:
        c.close()


def run_pipeline(trigger="manual") -> dict:
    """digest (until nothing is eligible) → consolidate (until inputs are used up) → compact → rollup."""
    if not JOB_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "记忆流水线已在运行"}
    JOB.update(running=True, step="lifecycle", trigger=trigger, started_at=now_iso(), finished_at=None, result=None, error=None,
               completed_steps=[], batch_counts={}, batch_started_at=None, progress=None,
               thread_id=threading.current_thread().ident)
    totals = {"digests": 0, "skipped_sessions": 0, "consolidations": 0, "ops": {}, "rejected": 0, "proposals": 0, "merged": 0, "rollups": 0}
    def report():
        JOB["progress"] = {**totals, "ops": dict(totals["ops"])}

    def advance(step):
        JOB["completed_steps"] = [*JOB["completed_steps"], JOB["step"]]
        JOB["step"] = step
        report()

    try:
        cfg = config()
        if not cfg["memory_agent_command"].strip():
            raise ValueError("请先在 Settings 配置 code agent command")
        if not has_pending_work(cfg, trigger):
            JOB["result"] = totals
            return {"ok": True, "skipped": True, "reason": "unchanged", **totals}
        totals["lifecycle"] = lifecycle()
        advance("digest")
        while (r := digest_step(cfg, trigger)) and (r["digests"] or r["skipped"]):
            totals["digests"] += r["digests"]
            totals["skipped_sessions"] += r["skipped"]
            report()
        advance("consolidate")
        c = conn()
        try:
            due = should_consolidate(c, cfg, trigger)
        finally:
            c.close()
        while due and (r := consolidate_step(cfg, trigger)):
            totals["consolidations"] += 1
            for op in mem.OPS[:-1]:
                totals["ops"][op] = totals["ops"].get(op, 0) + r.get(op, 0)
            totals["rejected"] += len(r["rejected"])
            totals["proposals"] += r["proposals"]
            report()
        advance("compact")
        if r := compact_step(cfg, trigger):
            totals["merged"] = r["merged"]
        advance("rollup")
        if r := rollup_step(cfg, trigger):
            totals["rollups"] = r["rollups"]
        report()
        JOB["completed_steps"] = [*JOB["completed_steps"], JOB["step"]]
        JOB["result"] = totals
        return {"ok": True, **totals}
    except Exception as e:
        JOB["error"] = str(e)[:2000]
        return {"ok": False, "error": JOB["error"], **totals}
    finally:
        report()
        JOB.update(running=False, finished_at=now_iso(), batch_started_at=None)
        JOB_LOCK.release()


def start_pipeline(trigger="manual") -> bool:
    if JOB["running"]:
        return False
    threading.Thread(target=run_pipeline, args=(trigger,), daemon=True).start()
    return True
