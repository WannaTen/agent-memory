"""Handing memories to agents; see docs/memory-design.md ("使用").

Three ways in, all deterministic:
- brief: injected at session start. Of this project's and the global memories, those every session
  should know (`applies` is ALWAYS) in full within a budget; this project's situational ones as titles;
  global situational ones not at all, they come when a message matches. Plus which other projects have memories;
- relevant: per user message, a few more memories that match it well, not shown yet in that session;
- search / show / flag: called by the agent itself through the `amh` command. search covers memories
  and the digests of past sessions; show opens either.

Every call is logged in `recalls`, so the UI can show what agents were given and looked for.
"""
from __future__ import annotations

import json
import math
import re

import memory as mem
import paseo_sessions
from adapters import clip, message_source, now_iso, redact
from store import in_agent_workdir, project_name

# Injected text is wrapped in the tag Claude Code uses for its own reminders; adapters drop such blocks
# when sessions are indexed, so injected memories never come back as evidence for themselves.
TAG = "system-reminder"
OPS = ("brief", "prompt", "search", "show", "flag")  # forget.py logs "forget" too
# Which kinds matter most when there is no question yet; history is mostly looked up when needed.
KIND_WEIGHT = {"user": 1.0, "environment": 1.0, "practice": 0.9, "works": 0.9, "agent": 0.7, "default": 0.6, "history": 0.5}
SECTIONS = (("user", "关于用户"), ("environment", "环境"), ("works", "项目"), ("practice", "做法"), ("agent", "agent"),
            ("history", "经历"), ("default", "其他"))
PROJECT_BOOST, OTHER_PROJECT = 1.3, 0.8
SEARCH_CUTOFF = 0.25  # of the best match's score
WORD = re.compile(r"[a-z0-9][a-z0-9_.+/-]*[a-z0-9]")
CJK = re.compile(r"[㐀-鿿豈-﫿]+")
STOP = {"the", "and", "for", "with", "this", "that", "you", "are", "can", "not", "but", "how", "what", "use",
        "一个", "这个", "那个", "我们", "你们", "他们", "可以", "什么", "怎么", "现在", "然后", "如果", "因为", "所以", "还是",
        "就是", "没有", "需要", "一下", "看看", "是不", "不是", "的话", "已经", "之后", "时候", "这样", "问题", "继续"}


def short(mid: str) -> str:
    return mid[:8]


def terms(text: str) -> set[str]:
    """Words for matching: ASCII words, and character pairs of Chinese runs (no word segmentation needed)."""
    text = str(text or "").lower()
    out = {w for w in WORD.findall(text) if len(w) >= 2 and w not in STOP}
    for run in CJK.findall(text):
        out |= {run[i:i + 2] for i in range(len(run) - 1)}
    return out - STOP


def live(c, cfg, include_stale=True, project=None, kind="") -> list[dict]:
    statuses = mem.LIVE if include_stale else ("active",)
    where = f"m.status IN ({','.join('?' * len(statuses))})"
    args = list(statuses)
    if project is not None:
        where += """ AND (m.scope IN ('global', ?) OR EXISTS (
                       SELECT 1 FROM json_each(m.also_projects) WHERE value=?))"""
        args.extend(("project:" + project, project))
    if kind:
        where += " AND m.kind=?"
        args.append(kind)
    rows = c.execute(f"""SELECT m.*, COUNT(DISTINCT e.ref) AS sources,
                         EXISTS(SELECT 1 FROM proposals p WHERE p.memory_id=m.id AND p.status='pending') AS pending FROM memories m
                         LEFT JOIN evidence e ON e.memory_id=m.id AND e.op IS NOT 'maintenance' WHERE {where} GROUP BY m.id""", args)
    now, flagged = now_iso(), mem.flagged_ids(c)
    return [{**dict(m), "score": mem.score(m, m["sources"], cfg, now), "flagged": m["id"] in flagged} for m in rows]


def scope_factor(m, project: str) -> float:
    if m["scope"] == "global":
        return 1.0
    if project and (m["scope"] == "project:" + project or project in json.loads(m.get("also_projects") or "[]")):
        return PROJECT_BOOST
    return OTHER_PROJECT


def rank(memories, query: str, project: str = "") -> list[tuple[float, int, dict]]:
    """(score, matched terms, memory), best first. A term counts double in the title or the aliases and
    weighs more the fewer memories contain it; confidence and scope adjust the total."""
    qs = terms(query)
    if not qs or not memories:
        return []
    docs = [(m, " ".join([m["title"] or "", m.get("applies") or "", *mem.aliases_of(m)]).lower(), " ".join([m["content"] or "", m["scope"], m["kind"] or ""]).lower())
            for m in memories]
    df = {t: sum(1 for _, title, body in docs if t in title or t in body) for t in qs}
    n = len(docs)
    out = []
    for m, title, body in docs:
        s, hits = 0.0, 0
        for t in qs:
            if df[t] and (t in title or t in body):
                s += math.log(1 + n / df[t]) * (2 if t in title else 1)
                hits += 1
        if hits:
            out.append((round(s * (0.6 + 0.4 * m["score"]) * scope_factor(m, project), 3), hits, m))
    return sorted(out, key=lambda x: -x[0])


def line(m, with_scope=False) -> str:
    notes = ["未验证"] if m.get("certainty") == "unconfirmed" else []
    notes += ["已过期"] if m["status"] == "stale" else []
    notes += ["有 agent 报告它和现场不符，待复查"] if m.get("flagged") else []
    notes += ["有待审批变更，请先核实"] if m.get("pending") else []
    notes += [m["scope"]] if with_scope and m["scope"] != "global" else []
    tail = f"〔{'，'.join(notes)}〕" if notes else ""
    return f"- {m['title']}：{' '.join((m['content'] or '').split())}{tail} ‹{short(m['id'])}›"


def log(c, op, memory_ids, agent="", session="", project="", query=""):
    at = now_iso()
    query = clip(redact(query or ""), 500)
    for mid in memory_ids or [None]:
        c.execute("INSERT INTO recalls(at, op, agent, session_id, project, query, memory_id) VALUES(?,?,?,?,?,?,?)",
                  (at, op, agent or "", session or "", project or "", query, mid))


def resolve_project(project="", cwd="") -> str:
    project = str(project or "").strip()
    return project or (project_name(str(cwd)) if cwd else "")


def wrap(text: str, cli: str) -> str:
    """Every injection starts with the same caveat: these are extracted automatically and may not apply."""
    note = (f"以下是 agent-memory-hub 从这台机器以往的会话里自动提取的记忆，可能有用，也可能和当前任务无关或已经过时，请自行判断。"
            f"和现场看到的不一致时以现场为准，并用 `{cli} flag <编号> 哪里不对` 报告。")
    return f"<{TAG}>\n{note}\n{text.strip()}\n</{TAG}>"


always = mem.every_session


def index_line(m):
    note = "〔待审批〕" if m.get("pending") else ""
    return f"- {m['title']}{note} ‹{short(m['id'])}›"


def brief(c, cfg, project="", cli="amh") -> tuple[str, list[str]]:
    """Session-start context: (text, ids shown in full)."""
    rc = cfg["recall"]
    here = live(c, cfg, include_stale=False, project=project)
    def priority(m):
        return (not m["pinned"], -KIND_WEIGHT.get(m["kind"], 0.6) * m["score"] * scope_factor(m, project))
    full, index, room, index_room = [], [], rc["brief_chars"], rc["index_chars"]
    situational = 0
    for m in sorted(here, key=priority):
        if m["kind"] == "history" and not m["pinned"]:
            continue
        if not always(m) and m["scope"] == "global":
            situational += 1  # comes when a message is about it
            continue
        text = line(m)
        if always(m) and len(text) <= room:
            full.append(m)
            room -= len(text) + 1
        elif len(t := index_line(m)) <= index_room:
            index.append(m)
            index_room -= len(t) + 1
        else:
            situational += 1
    others = c.execute("""SELECT substr(scope, 9) AS p, COUNT(*) AS n FROM memories WHERE status='active' AND scope LIKE 'project:%' AND scope<>?
                          GROUP BY scope ORDER BY MAX(last_confirmed_at) DESC""", ("project:" + project,)).fetchall()
    if not full and not index and not others and not situational:
        return "", []
    out = [(f"当前项目：{project}。" if project else "") + f"动环境或服务、失败原因不明、用户提到以前的事时，先用 `{cli} search 关键词` 查，它也会搜以前的会话（做过什么、当时怎么解决的）；`{cli} show <编号>` 看全文和来源。"]
    room = rc["brief_total_chars"] - len(wrap(out[0], cli))
    if room < 0:
        return "", []
    shown = []

    def append(text):
        nonlocal room
        if len(text) + 1 > room:
            return False
        room -= len(text) + 1
        out.append(text)
        return True

    for kind, label in SECTIONS:
        heading = f"\n## {label}\n"
        for m in full:
            if (m["kind"] if m["kind"] in KIND_WEIGHT else "default") != kind:
                continue
            if append(heading + line(m)):
                shown.append(m["id"])
                heading = ""
            else:
                situational += 1
    heading = f"\n## 用到时再展开（`{cli} show <编号>`）\n"
    for m in index:
        if append(heading + index_line(m)):
            heading = ""
        else:
            situational += 1
    if situational:
        append(f"\n另有 {situational} 条只在特定场景用得上，消息和它们相关时会补充，也可以 `{cli} search`。")
    if others:
        append("\n## 其他项目的记忆\n" + "、".join(f"{r['p']} {r['n']} 条" for r in others[:20])
               + f"（`{cli} search 关键词`，或 `{cli} brief --project 名字`）")
    return wrap("\n".join(out), cli), shown


def shown_in_session(c, session) -> set[str]:
    """Memories this session already has: since its latest brief (a brief starts a fresh context)."""
    if not session:
        return set()
    # A prompt and a later /clear can share a millisecond. Use insertion order
    # for the boundary, retaining all rows logged together for the latest brief.
    rows = c.execute("""WITH last AS (
                          SELECT id, at FROM recalls WHERE session_id=? AND op='brief' ORDER BY id DESC LIMIT 1
                        )
                        SELECT DISTINCT r.memory_id FROM recalls r JOIN memories m ON m.id=r.memory_id
                        WHERE r.session_id=? AND r.at>=m.updated_at AND (
                          (r.op='brief' AND r.at=(SELECT at FROM last)) OR
                          (r.op IN ('prompt','show') AND r.id>COALESCE((SELECT id FROM last),0))
                        )""", (session, session))
    return {r[0] for r in rows}


def automated(prompt, rc) -> bool:
    """Sent by a program, not typed by the user: a relayed agent message, a scheduled wake-up, a plugin notice."""
    for pattern in rc.get("skip_prompts") or ():
        try:
            if re.match(pattern, prompt or ""):
                return True
        except re.error:
            continue
    return False


def relevant(c, cfg, prompt, project="", session="", cli="amh") -> tuple[str, list[str]]:
    """Per user message: a few memories of this project or global ones that match it well."""
    rc = cfg["recall"]
    if message_source(prompt) == "instruction" or automated(prompt, rc):
        return "", []
    # A bare, unambiguous title or alias is useful even when it yields only one term.
    key = prompt.strip().casefold()
    if not rc["prompt_hits"] or not rc["prompt_chars"] or not terms(key):
        return "", []
    seen = shown_in_session(c, session)
    pool = [m for m in live(c, cfg, include_stale=False, project=project) if m["kind"] != "history" or m["pinned"]]
    exact = [m["id"] for m in pool if key == (m["title"] or "").casefold()
             or any(key == alias.casefold() for alias in mem.aliases_of(m))]
    out, ids = ["和这条消息可能相关的："], []
    room = rc["prompt_chars"] - len(wrap(out[0], cli))
    ranked = rank(pool, prompt, project)
    best = max((s for s, n, m in ranked if n >= 2 and m["id"] not in seen), default=0)
    minimum = max(rc["prompt_min_score"], best * 0.45)
    for score, hits, m in ranked:
        if len(ids) >= rc["prompt_hits"]:
            break
        if m["id"] in seen or (exact != [m["id"]] and (hits < 2 or score < minimum)):
            continue
        text = line(m)
        if len(text) + 1 > room:
            text = line({**m, "content": f"请用 `{cli} show {short(m['id'])}` 查看全文"})
        if len(text) + 1 <= room:
            room -= len(text) + 1
            out.append(text)
            ids.append(m["id"])
    return (wrap("\n".join(out), cli), ids) if ids else ("", [])


def excerpt(body, qs, size=160):
    """Keep the matching portion of long results, including matches near the end."""
    if len(body) <= size:
        return body
    lower = body.lower()
    pos = min((i for t in qs if (i := lower.find(t)) >= 0), default=0)
    start = min(max(0, pos - size // 3), len(body) - size)
    return ("…" if start else "") + clip(body[start:], size)


def search(c, cfg, query, project="", kind="", limit=5, layers=("memories", "sessions"), session_limit=3, full=False) -> tuple[str, list[str]]:
    """Memories first, then what happened in past sessions (their digests); ranked separately so
    the many digests never push out the few memories."""
    parts, ids = [], []
    if "memories" in layers:
        pool = live(c, cfg, kind=kind)
        ranked = rank(pool, query, project)
        # Weak matches, a single common character pair, only bury the useful ones.
        hits = [m for s, _, m in ranked if s >= ranked[0][0] * SEARCH_CUTOFF][:max(1, min(int(limit or 5), 30))]
        if not full:
            qs = terms(query)
            hits = [{**m, "content": excerpt(m["content"] or "", qs)} for m in hits]
        lines = []
        room = 1500 if "sessions" in layers else 2300
        for m in hits:
            text = f"[{m['kind']}] " + line(m, with_scope=True)[2:]
            if not full and len(text) + 1 > room:
                break
            lines.append(text)
            ids.append(m["id"])
            room -= len(text) + 1
        parts.append("记忆\n" + ("\n".join(lines) or "（没有）"))
    if "sessions" in layers:
        found = search_sessions(c, query, project, session_limit, 3 if full else 2)
        if not full:
            room = 2300 - sum(map(len, parts))
            bounded = []
            for block in found:
                if room < 150:
                    break
                bounded.append(clip(block, room - 2))
                room -= len(bounded[-1]) + 1
            found = bounded
        parts.append(f"以前的会话（`show s编号` 看整段摘要）\n" + ("\n".join(found) or "（没有）"))
    if all(p.endswith("（没有）") for p in parts):
        return f"没有找到和「{query}」相关的记忆或会话。", []
    return "\n\n".join(parts), ids


def search_sessions(c, query, project="", limit=5, lines_each=3) -> list[str]:
    """Session digests that match, best first, each with only its matching lines.
    Digests are kept after weekly and monthly rollups, so they cover every session."""
    qs = terms(query)
    if not qs:
        return []
    rows = c.execute("""SELECT d.*, s.source, s.title AS session_title FROM digests d LEFT JOIN sessions s ON s.id=d.session_id""").fetchall()
    matches = []
    for d in rows:
        body = f"{d['session_title'] or ''} {d['project'] or ''}\n{d['body'] or ''}".lower()
        matches.append({t for t in qs if t in body})
    df = {t: sum(t in matched for matched in matches) for t in qs}
    weight = {t: math.log(1 + len(rows) / df[t]) for t in qs if df[t]}
    scored = []
    for d, matched in zip(rows, matches):
        if not matched or len(matched) < min(2, len(weight)):
            continue
        lines = [x for x in (d["body"] or "").splitlines() if x.strip()]
        line_scores = []
        for i, x in enumerate(lines):
            lower = x.lower()
            line_scores.append((sum(weight[t] for t in matched if t in lower), i))
        line_scores.sort(reverse=True)
        total = sum(weight[t] for t in matched) * (PROJECT_BOOST if project and d["project"] == project else 1.0)
        if line_scores and line_scores[0][0] > 0:
            scored.append((total, d, lines, [i for sc, i in line_scores[:lines_each] if sc > 0]))
    if not scored:
        return []
    scored.sort(key=lambda x: x[1]["ts_end"] or "", reverse=True)  # among equals, the newer first
    scored.sort(key=lambda x: -x[0])
    best = scored[0][0]
    out = []
    agents = paseo_sessions.agent_index()
    for total, d, lines, picked in scored[:max(1, min(int(limit or 5), 20))]:
        if total < best * SEARCH_CUTOFF:
            break
        head = f"{(d['ts_end'] or d['created_at'] or '')[:10]} {d['source'] or '-'} · {d['project'] or '-'} · 「{clip(d['session_title'] or '', 40)}」 ‹s{d['id']}›"
        links = "".join("\n  " + line for line in paseo_sessions.agent_lines(agents, d["source"], d["session_id"]))
        out.append(head + links + "".join(f"\n  {excerpt(lines[i].strip(), qs, 200)}" for i in sorted(picked)))
    return out


def find(c, ref):
    ref = str(ref or "").strip().lower()
    if len(ref) < 4 or not re.fullmatch(r"[0-9a-f]+", ref):
        raise KeyError(f"不是记忆编号：{ref}")
    rows = c.execute("SELECT * FROM memories WHERE id LIKE ?", (ref + "%",)).fetchall()
    if len(rows) != 1:
        raise KeyError(f"{'没有' if not rows else '有多条'}记忆的编号以 {ref} 开头")
    return rows[0]


def show_digest(c, ref) -> str:
    d = c.execute("""SELECT d.*, s.source, s.title AS session_title, s.cwd FROM digests d LEFT JOIN sessions s ON s.id=d.session_id
                     WHERE d.id=?""", (int(ref[1:]),)).fetchone()
    if not d:
        raise KeyError(f"没有会话摘要 {ref}")
    made = c.execute("""SELECT DISTINCT m.id, m.title, m.status FROM evidence e JOIN memories m ON m.id=e.memory_id
                        WHERE e.ref=? AND e.from_seq<=? AND e.to_seq>=?""", (d["session_id"], d["to_seq"], d["from_seq"])).fetchall()
    out = [f"‹s{d['id']}› 会话摘要 · {d['source'] or '-'} · 项目 {d['project'] or '-'} · {(d['ts_start'] or '')[:16]} – {(d['ts_end'] or '')[:16]}",
           f"会话「{clip(d['session_title'] or '', 80)}」 · 启动目录 {d['cwd'] or '-'} · 第 {d['from_seq']}–{d['to_seq']} 行 · {d['session_id']}",
           *paseo_sessions.agent_lines(paseo_sessions.agent_index(), d["source"], d["session_id"]),
           d["body"] or ""]
    if made:
        out.append("由它整理出的记忆：" + "、".join(f"‹{short(m['id'])}›{m['title']}" + ("" if m["status"] in mem.LIVE else f"（{m['status']}）")
                                                  for m in made))
    return "\n".join(out)


def show(c, cfg, refs) -> tuple[str, list[str]]:
    blocks, ids = [], []
    for ref in refs:
        ref = str(ref or "").strip().lower()
        if re.fullmatch(r"s\d+", ref):  # a session digest; memory ids are hex and never start with s
            blocks.append(show_digest(c, ref))
            continue
        m = find(c, ref)
        if m["status"] not in mem.LIVE:
            raise KeyError("该记忆已退出召回，请在管理页查看历史")
        n = mem.source_count(c, m["id"])
        meta = [m["kind"], m["scope"], m["status"], {"confirmed": "已验证", "unconfirmed": "未验证"}.get(m["certainty"], ""),
                "用户明确表达" if m["origin"] == "explicit" else "推断", f"可信度 {mem.score(m, n, cfg):.2f}",
                f"最近确认 {(m['last_confirmed_at'] or '')[:10]}", f"来源 {n} 个"]
        if c.execute("SELECT 1 FROM proposals WHERE memory_id=? AND status='pending'", (m["id"],)).fetchone():
            meta.append("有待审批变更，请先核实")
        out = [f"‹{short(m['id'])}› {m['title']}", " · ".join(x for x in meta if x), m["content"] or ""]
        if m["applies"]:
            out.append("用得上的时候：" + m["applies"])
        if mem.aliases_of(m):
            out.append("别名：" + "、".join(mem.aliases_of(m)))
        evidence = c.execute("""SELECT e.*, s.source, s.title AS session_title FROM evidence e LEFT JOIN sessions s ON s.id=e.ref
                                WHERE e.memory_id=? AND e.op IS NOT 'maintenance' ORDER BY e.observed_at DESC LIMIT 5""", (m["id"],)).fetchall()
        if evidence:
            out.append("来源：")
            out += [f"- {(e['observed_at'] or '')[:10]} {e['source'] or e['source_kind']} · {clip(e['session_title'] or '', 60)}：「{clip(e['quote'] or '', 200)}」"
                    for e in evidence]
        blocks.append("\n".join(out))
        ids.append(m["id"])
    return "\n\n".join(blocks), ids


def flag(c, ref, reason) -> tuple[str, list[str]]:
    """An agent found a memory wrong or outdated. The report makes it due for review and is shown to the reviewer."""
    m = find(c, ref)
    if not str(reason or "").strip():
        raise ValueError("请说明哪里不对")
    return f"已记录。下一次复查会对照这条报告检查「{m['title']}」。", [m["id"]]


def call(c, cfg, req: dict) -> dict:
    """One request from the `amh` client or the UI: {op, cwd|project, query, ids, agent, session, cli}."""
    op = str(req.get("op") or "")
    if op not in OPS:
        raise ValueError(f"unknown op {op!r}")
    if op in ("brief", "prompt") and (not cfg["recall"]["enabled"] or in_agent_workdir(req.get("cwd"))):
        return {"text": "", "ids": [], "project": ""}  # turned off, or the memory pipeline's own agent run
    project = resolve_project(req.get("project"), req.get("cwd"))
    query = str(req.get("query") or "")
    cli = str(req.get("cli") or "amh")
    if op == "brief":
        text, ids = brief(c, cfg, project, cli)
    elif op == "prompt":
        text, ids = relevant(c, cfg, query, project, str(req.get("session") or ""), cli)
    elif op == "search":
        layers = [x for x in (req.get("layers") or ["memories", "sessions"]) if x in ("memories", "sessions")] or ["memories", "sessions"]
        full = bool(req.get("full"))
        text, ids = search(c, cfg, query, project, str(req.get("kind") or ""), req.get("limit") or (8 if full else 5),
                           layers, session_limit=5 if full else 3, full=full)
    elif op == "show":
        text, ids = show(c, cfg, req.get("ids") or [])
    else:
        text, ids = flag(c, (req.get("ids") or [""])[0], query)
    if not req.get("preview"):
        if op == "show":
            for mid in ids:
                mem.revive(c, mid)
        if op != "prompt" or ids:
            log(c, op, ids, req.get("agent"), req.get("session"), project, query)
    return {"text": text, "ids": ids, "project": project}


def hook_activity(c):
    """Recorded briefs and prompt hits. Missing prompt hits do not imply missing hooks."""
    rows = c.execute("""SELECT agent, op, MAX(at) AS latest FROM recalls
                        WHERE session_id<>'' AND op IN ('brief','prompt') GROUP BY agent, op""")
    activity = {}
    for agent, op, latest in rows:
        activity.setdefault(agent, {})[op] = latest
    return activity


def recent(c, limit=200) -> list[dict]:
    """Latest calls, one row per call, with the titles of what was given."""
    rows = c.execute("""SELECT r.at, r.op, r.agent, r.session_id, r.project, r.query, r.memory_id, m.title FROM recalls r
                        LEFT JOIN memories m ON m.id=r.memory_id ORDER BY r.id DESC LIMIT ?""", (limit * 10,)).fetchall()
    calls = {}
    for r in rows:
        key = (r["at"], r["op"], r["session_id"], r["query"])
        if key not in calls:
            if len(calls) >= limit:
                break
            calls[key] = {k: r[k] for k in ("at", "op", "agent", "session_id", "project", "query")} | {"memories": []}
        if r["memory_id"]:
            calls[key]["memories"].append({"id": r["memory_id"], "title": r["title"] or "（已删除）"})
    return list(calls.values())


def projects(c) -> list[str]:
    """Projects that have active memories, most memories first; for previewing their briefs."""
    return [r[0] for r in c.execute("""SELECT substr(scope, 9) FROM memories WHERE status='active' AND scope LIKE 'project:%'
                                       GROUP BY scope ORDER BY COUNT(*) DESC, scope""")]
