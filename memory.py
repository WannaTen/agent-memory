"""Deterministic core of the memory store; see docs/memory-design.md.

The model only proposes operations. This module validates and applies them, keeps
evidence and versions, runs the lifecycle (stale → archived → purged), and carries out
what the user does in the UI. Nothing here calls a model.
"""
from __future__ import annotations

import json
import math
import re
import uuid
from datetime import datetime, timezone

from adapters import clip, norm_ts, now_iso, redact
from store import POLICY_DEFAULT

LIVE = ("active", "stale")  # what the pipeline may read and change
ARCHIVED = ("archived", "superseded", "merged", "retired")
STATUSES = LIVE + ("review",) + ARCHIVED
OPS = ("add", "confirm", "revise", "supersede", "retire", "noop")
ORIGIN_WEIGHT = {"explicit": 1.0, "inferred": 0.8}
CERTAINTY = ("confirmed", "unconfirmed")  # shown to work in a session, or still a guess or plan
UNCONFIRMED_WEIGHT = 0.75
REVIEW_OPS = ("keep", "revise", "retire")


class Rejected(Exception):
    pass


# ---- helpers --------------------------------------------------------------------

def parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def days_between(a, b) -> float:
    da, db = parse_ts(a), parse_ts(b)
    return (db - da).total_seconds() / 86400 if da and db else 0.0


def iso_days_before(now: str, days: float) -> str:
    return norm_ts(parse_ts(now).timestamp() - days * 86400)


def policy(cfg, kind) -> dict:
    policies = cfg["memory_policies"]
    return {**POLICY_DEFAULT, **policies.get(kind, policies["default"])}


def norm_text(s) -> str:
    return re.sub(r"[\W_]+", "", str(s or "").lower())


def clean(s, limit=2000) -> str:
    return redact(clip(" ".join(str(s or "").split()), limit))


def clean_aliases(raw) -> list[str]:
    if isinstance(raw, str):
        raw = re.split(r"[、,，;；/]", raw)
    out = [clean(a, 40) for a in raw if isinstance(raw, list) and str(a or "").strip()] if isinstance(raw, list) else []
    return list(dict.fromkeys(a for a in out if a))[:8]


# `applies`: when a memory is of use. ALWAYS for what every session should know whatever its task
# (language, time zone, what the current project is); otherwise the situation, e.g. "操作小红书 App 时".
# Only ALWAYS memories go into the session brief; the rest come when a message matches them, or by search.
ALWAYS = "每次"


def clean_applies(raw) -> str:
    text = clean(raw, 120)
    return ALWAYS if text.strip("。. ").lower() in (ALWAYS, "总是", "始终", "always", "每次都要", "每个会话") else text


def aliases_of(m) -> list[str]:
    try:
        return json.loads(dict(m).get("aliases") or "[]")
    except ValueError:
        return []


def norm_scope(s) -> str:
    s = str(s or "").strip()
    if s.startswith("project:") and s[8:].strip():
        return "project:" + s[8:].strip()
    return "global"


def get(c, mid):
    return c.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone() if mid else None


def source_count(c, mid) -> int:
    return c.execute("SELECT COUNT(DISTINCT ref) FROM evidence WHERE memory_id=? AND op IS NOT 'maintenance'", (mid,)).fetchone()[0]


def score(m, sources: int, cfg, now=None) -> float:
    """Confidence from evidence: how many sources, how recently confirmed, explicit or inferred."""
    if m["pinned"]:
        return 1.0
    age = max(0.0, days_between(m["last_confirmed_at"] or m["created_at"], now or now_iso()))
    decay = 0.5 ** (age / policy(cfg, m["kind"])["half_life_days"])
    doubt = UNCONFIRMED_WEIGHT if dict(m).get("certainty") == "unconfirmed" else 1.0
    return round((1 - math.exp(-sources / 2)) * decay * ORIGIN_WEIGHT.get(m["origin"], 0.8) * doubt, 3)


def record_version(c, mid, op, actor, batch_id, before, after, note=""):
    dump = lambda x: json.dumps(dict(x), ensure_ascii=False) if x else None
    c.execute("INSERT INTO memory_versions(memory_id, op, actor, batch_id, before, after, note, created_at) VALUES(?,?,?,?,?,?,?,?)",
              (mid, op, actor, batch_id, dump(before), dump(after), note, now_iso()))


def create_memory(c, actor, op, batch_id, note="", **fields) -> str:
    now = now_iso()
    row = {"id": uuid.uuid4().hex, "kind": "default", "scope": "global", "title": "", "content": "", "status": "active",
           "origin": "inferred", "pinned": 0, "user_edited": 0, "created_at": now, "updated_at": now, "last_confirmed_at": now,
           "status_changed_at": now, "supersedes": None, "superseded_by": None, "merged_into": None, "certainty": None,
           "reviewed_at": now, **fields}
    c.execute(f"INSERT INTO memories({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
    record_version(c, row["id"], op, actor, batch_id, None, row, note)
    return row["id"]


def update_memory(c, mid, actor, op, batch_id, note="", at=None, **fields):
    before = get(c, mid)
    fields["updated_at"] = at or now_iso()
    if "status" in fields and fields["status"] != before["status"]:
        fields["status_changed_at"] = fields["updated_at"]
    c.execute(f"UPDATE memories SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), mid))
    record_version(c, mid, op, actor, batch_id, before, get(c, mid), note)


def add_evidence(c, mid, e, op, batch_id) -> bool:
    """One row per (memory, source): a session or import counts once however often it is cited."""
    cur = c.execute("""INSERT OR IGNORE INTO evidence(memory_id, source_kind, ref, from_seq, to_seq, quote, verified, observed_at, op, batch_id, created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (mid, e["source_kind"], e["ref"], e.get("from_seq"), e.get("to_seq"), e["quote"], int(e["verified"]),
                     e["observed_at"], op, batch_id, now_iso()))
    return cur.rowcount > 0


def purge_memory(c, mid):
    for table in ("evidence", "memory_versions", "proposals", "recalls"):
        c.execute(f"DELETE FROM {table} WHERE memory_id=?", (mid,))
    for col in ("supersedes", "superseded_by", "merged_into"):
        c.execute(f"UPDATE memories SET {col}=NULL WHERE {col}=?", (mid,))
    c.execute("DELETE FROM memories WHERE id=?", (mid,))


# ---- applying model operations ----------------------------------------------------

UNVERIFIED, IN_INPUT, USER_WORDS = 0, 1, 2  # evidence.verified


def user_said(quote, user_text) -> bool:
    """The 「」 parts of a quote, or the whole quote, appear in what the user typed."""
    parts = re.findall(r"「([^」]+)」", quote) or [quote]
    have = norm_text(user_text)
    return bool(have) and all((n := norm_text(x.rstrip("…"))) and n in have for x in parts)


def resolve_evidence(raw, inputs: dict) -> list[dict]:
    """Keep evidence that cites a known input. A quote found in that input is verified; one also
    found in the user's own messages of that session range counts as the user's words."""
    out = []
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict) or str(e.get("input") or "") not in inputs:
            continue
        inp = inputs[str(e["input"])]
        quote = clean(e.get("quote"), 300)
        needle = norm_text(quote.rstrip("…"))
        level = IN_INPUT if needle and needle in norm_text(inp["text"]) else UNVERIFIED
        if level and user_said(quote, inp.get("user_text")):
            level = USER_WORDS
        out.append({**inp, "quote": quote, "verified": level})
    return out


# A report about a memory being found, imported or verified is not another
# observation of the underlying fact. Keep the original digest for diagnostics.
MAINTENANCE = re.compile(
    r"(?:记忆|memory hub|amh).{0,24}(?:已入库|补录成功|成功入库|已保存|已记住|再次确认|重放|召回了)"
    r"|(?:重置.*摘要.*补跑|(?:进入|写入|存入|保存到)(?:全局|长期)?记忆|(?:amh (?:search|show|trace)).{0,32}(?:查到|找到|命中))",
    re.I)


def independent_evidence(e):
    if e["verified"] == USER_WORDS:
        return True
    if MAINTENANCE.search(e["quote"]):
        return False
    if e.get("injected_text") and user_said(e["quote"], e["injected_text"]):
        return False
    # A model can quote just the fact in a longer maintenance report.
    needle = norm_text(e["quote"].rstrip("…"))
    lines = [line for line in e["text"].splitlines() if needle in norm_text(line)]
    return not lines or any(not MAINTENANCE.search(line) for line in lines)


def decide_origin(claimed, evidence) -> str:
    """explicit needs a quote found in the user's own messages; a digest's say-so or imported evidence is inferred."""
    ok = any(e["verified"] == USER_WORDS and e["source_kind"] == "session" for e in evidence)
    return "explicit" if claimed == "explicit" and ok else "inferred"


def decide_scope(claimed, evidence) -> str:
    """A project scope must name a project the evidence came from; otherwise use the first input's project."""
    scope = norm_scope(claimed)
    if scope == "global":
        return scope
    if not any("projects" in e for e in evidence):
        return scope
    allowed = [p for e in evidence for p in e.get("projects") or ()]
    if scope[8:] in allowed:
        return scope
    return f"project:{allowed[0]}" if allowed else "global"


def protected(target, origin) -> str | None:
    if target["pinned"] or target["user_edited"]:
        return "固定或手动修改过的记忆"
    if target["origin"] == "explicit" and origin != "explicit":
        return "推断出的变更不能改动明确表达过的记忆"
    return None


def latest(*ts) -> str:
    return max((t for t in ts if t), default=now_iso())


def fact_key(text):
    # Preserve differences such as 1.2 vs 12, --flag vs flag and case-sensitive names.
    return " ".join(text.split()).rstrip("。.")


def project_fact(topic, scope):
    """Stable identity = project + subject + property + condition, never a bare keyword."""
    return scope.startswith("project:") and bool(re.fullmatch(r"fact:[\w-]+\.[\w-]+@[\w-]+", topic or ""))


def fact_guard(target, evidence, op, change):
    if not project_fact(target["topic"], target["scope"]):
        return None
    if op.get("topic") and str(op["topic"]).strip().casefold() != target["topic"]:
        raise Rejected("不同适用条件的项目事实应分别记录")
    if evidence and not any(target["scope"][8:] in e.get("projects", ()) for e in evidence):
        raise Rejected("项目事实需要来自对应项目的证据")
    if not change["reason"] or change.get("certainty") == "unconfirmed":
        return "请核实项目事实的变更依据"
    if evidence and max(e["observed_at"] for e in evidence) == target["last_confirmed_at"]:
        return "同一时间的证据存在冲突"
    return None


def find_duplicate(c, kind, scope, content, applies=None):
    want = fact_key(content)
    for m in c.execute("""SELECT * FROM memories WHERE kind=? AND scope=? AND status IN ('active','stale')
                          AND topic IS NULL AND also_projects IS NULL AND COALESCE(applies,'')=?""",
                       (kind, scope, applies or "")):
        if fact_key(m["content"]) == want:
            return m
    return None


def modify(c, target, op, change: dict, evidence, origin, actor, batch_id) -> str:
    """Apply revise / supersede / retire to a live memory; returns the id that now carries the fact.
    A revise without evidence (a review fixing kind, title or certainty) neither confirms nor revives it."""
    observed = latest(*(e["observed_at"] for e in evidence)) if evidence else None
    reason = change.get("reason") or ""
    if target["topic"] and observed and observed < (target["last_confirmed_at"] or ""):
        raise ValueError("较旧的证据不能覆盖当前主题")
    if op == "revise":
        update_memory(c, target["id"], actor, "revise", batch_id, note=reason, kind=change.get("kind") or target["kind"], title=change.get("title") or target["title"],
                      content=change["content"], status="active" if evidence else target["status"],
                      last_confirmed_at=latest(target["last_confirmed_at"], observed),
                      certainty=change.get("certainty") or target["certainty"],
                      aliases=json.dumps(change.get("aliases") or aliases_of(target), ensure_ascii=False),
                      applies=change.get("applies") or target["applies"],
                      origin="explicit" if "explicit" in (origin, target["origin"]) else "inferred")
        mid = target["id"]
    elif op == "supersede":
        title = change.get("title") or target["title"]
        mid = create_memory(c, actor, "supersede", batch_id, note=joined(f"取代「{target['title']}」", reason),
                            kind=change.get("kind") or target["kind"], scope=target["scope"], title=title, content=change["content"],
                            origin=origin, topic=target["topic"], also_projects=target["also_projects"], certainty=change.get("certainty"), supersedes=target["id"], last_confirmed_at=observed,
                            aliases=json.dumps(change.get("aliases") or aliases_of(target), ensure_ascii=False),
                            applies=change.get("applies") or target["applies"])
        update_memory(c, target["id"], actor, "supersede", batch_id, note=joined(f"被「{title}」取代", reason),
                      status="superseded", superseded_by=mid)
    else:  # retire
        update_memory(c, target["id"], actor, "retire", batch_id, note=reason, status="retired")
        mid = target["id"]
    for e in evidence:
        add_evidence(c, mid, e, op, batch_id)
    return mid


def joined(what: str, reason: str) -> str:
    return f"{what}：{reason}" if reason else what


def version_id(c, mid):
    return c.execute("SELECT MAX(id) FROM memory_versions WHERE memory_id=?", (mid,)).fetchone()[0]


def propose(c, target, op, change, evidence, origin, reason, batch_id):
    """Queue a change for the user. A memory has at most one pending proposal: the newer one replaces it."""
    c.execute("UPDATE proposals SET status='replaced', resolved_at=? WHERE memory_id=? AND status='pending'", (now_iso(), target["id"]))
    keep = ("source_kind", "ref", "from_seq", "to_seq", "quote", "verified", "observed_at")
    payload = {**change, "base_version": version_id(c, target["id"]), "origin": origin, "evidence": [{k: e.get(k) for k in keep} for e in evidence]}
    c.execute("INSERT INTO proposals(memory_id, op, payload, reason, batch_id, created_at) VALUES(?,?,?,?,?,?)",
              (target["id"], op, json.dumps(payload, ensure_ascii=False), reason, batch_id, now_iso()))


def apply_ops(c, cfg, ops, inputs: dict, mem_aliases: dict, batch_id) -> dict:
    """Validate and apply a list of model operations; invalid ones are rejected with a reason."""
    stats = {**{op: 0 for op in OPS if op != "noop"}, "proposals": 0, "rejected": []}
    return run_ops(stats, ops, lambda op: apply_one(c, cfg, op, inputs, mem_aliases, batch_id, stats))


def run_ops(stats, ops, apply) -> dict:
    """Apply each op and note what became of it in stats["results"], so a run can be traced afterwards."""
    results = []
    for i, op in enumerate(ops if isinstance(ops, list) else []):
        op = op if isinstance(op, dict) else {}
        before = {k: v for k, v in stats.items() if isinstance(v, int)}
        entry = {"n": i + 1, "op": op.get("op"), "id": op.get("id"), "title": op.get("title"),
                 "inputs": sorted({str(e.get("input")) for e in op.get("evidence") or [] if isinstance(e, dict)})}
        try:
            entry["memory"] = apply(op)
            entry["outcome"] = next((k for k, v in stats.items() if isinstance(v, int) and v > before.get(k, 0)), "noop")
        except Rejected as e:
            stats["rejected"].append(f"#{i + 1} {e}")
            entry.update(outcome="rejected", reason=str(e))
        results.append(entry)
    stats["results"] = results
    return stats


def apply_one(c, cfg, op, inputs, mem_aliases, batch_id, stats):
    name = op.get("op")
    if name == "noop":
        return None
    if name not in OPS:
        raise Rejected(f"未知操作 {name!r}")
    evidence = [e for e in resolve_evidence(op.get("evidence"), inputs) if e["verified"]]
    if not evidence:
        raise Rejected(f"{name} 缺少能在输入中核实的引文")
    evidence = [e for e in evidence if independent_evidence(e)]
    if not evidence:
        return None  # known feedback loop, not a retryable malformed batch
    origin = decide_origin(op.get("origin"), evidence)
    change = {"title": clean(op.get("title"), 120), "content": clean(op.get("content")), "reason": clean(op.get("reason"), 300)}
    if op.get("kind") in cfg["memory_policies"]:
        change["kind"] = op["kind"]
    if op.get("certainty") in CERTAINTY:
        change["certainty"] = op["certainty"]
    if clean_aliases(op.get("aliases")):
        change["aliases"] = clean_aliases(op.get("aliases"))
    if clean_applies(op.get("when")):
        change["applies"] = clean_applies(op.get("when"))

    conflict = None
    if name == "add":
        if not change["content"]:
            raise Rejected("add 缺少内容")
        kind = change.pop("kind", "default")
        topic = clean(op.get("topic"), 80).casefold()
        scope = decide_scope(op.get("scope"), evidence)
        fact = project_fact(topic, scope)
        if not fact and not re.fullmatch(r"(?:goal|progress):[\w.-]+", topic):
            topic = None
        change["title"] = change["title"] or clip(change["content"], 60)
        target = None
        if topic:
            target = c.execute("""SELECT * FROM memories WHERE scope=? AND topic=?
                                  AND status IN ('active','stale') ORDER BY last_confirmed_at DESC LIMIT 1""",
                               (scope, topic)).fetchone()
            if target:
                name = "confirm" if fact_key(target["content"]) == fact_key(change["content"]) else "revise"
                if fact and name == "revise":
                    conflict = "同一项目事实有不同说法，请核对适用条件和证据"
        elif policy(cfg, kind)["singleton"]:
            target = c.execute("SELECT * FROM memories WHERE kind=? AND scope=? AND status IN ('active','stale') ORDER BY updated_at DESC LIMIT 1",
                               (kind, scope)).fetchone()
            name = "revise" if target else name
        if not target and not topic:
            target = find_duplicate(c, kind, scope, change["content"], change.get("applies"))
            name = "confirm" if target else name
        if not target:
            mid = create_memory(c, "model", "add", batch_id, kind=kind, scope=scope, topic=topic, title=change["title"], content=change["content"],
                                aliases=json.dumps(change.get("aliases") or [], ensure_ascii=False), applies=change.get("applies"),
                                origin=origin, certainty=change.get("certainty"), last_confirmed_at=latest(*(e["observed_at"] for e in evidence)))
            for e in evidence:
                add_evidence(c, mid, e, "add", batch_id)
            stats["add"] += 1
            return mid
    else:
        target = get(c, mem_aliases.get(str(op.get("id") or "")))
        if not target:
            raise Rejected(f"{name} 引用了不存在的记忆 {op.get('id')!r}")
    if target["status"] not in LIVE:
        raise Rejected(f"{name} 的目标已不是有效记忆")

    if max(e["observed_at"] for e in evidence) < (target["last_confirmed_at"] or ""):
        return None  # replaying old evidence cannot change or revive a newer fact
    if project_fact(target["topic"], target["scope"]):
        guard = fact_guard(target, evidence, op, change)
        if name == "confirm" and change["content"] and fact_key(change["content"]) != fact_key(target["content"]):
            name = "revise"
            conflict = "确认内容与原项目事实不同"
        if name != "confirm":
            conflict = conflict or guard
    elif target["topic"]:
        if name == "confirm":
            if not change["content"]:
                return None
            if change["content"] != target["content"]:
                name = "revise"
    if name == "confirm":
        if project_fact(target["topic"], target["scope"]):
            # Replaying the same source range cannot refresh confidence or invalidate
            # a pending proposal by needlessly advancing its base version.
            evidence = [e for e in evidence if not c.execute(
                "SELECT 1 FROM evidence WHERE memory_id=? AND ref=? AND from_seq IS ? AND to_seq IS ?",
                (target["id"], e["ref"], e.get("from_seq"), e.get("to_seq"))).fetchone()]
            if not evidence:
                return None
        for e in evidence:
            add_evidence(c, target["id"], e, "confirm", batch_id)
        fields = {"last_confirmed_at": latest(target["last_confirmed_at"], *(e["observed_at"] for e in evidence)), "status": "active"}
        if origin == "explicit":
            fields["origin"] = "explicit"
        update_memory(c, target["id"], "model", "confirm", batch_id, **fields)
        stats["confirm"] += 1
        return target["id"]

    if name in ("revise", "supersede") and not change["content"]:
        raise Rejected(f"{name} 缺少新内容")
    reason = protected(target, origin) or conflict
    if reason:
        propose(c, target, name, change, evidence, origin, reason, batch_id)
        stats["proposals"] += 1
        return target["id"]
    mid = modify(c, target, name, change, evidence, origin, "model", batch_id)
    stats[name] += 1
    return mid


# ---- review ----------------------------------------------------------------------------

def apply_review(c, cfg, ops, inputs: dict, mem_aliases: dict, batch_id) -> dict:
    """Apply a review of existing memories. keep leaves a memory as it is; revise may fix kind,
    title or certainty without evidence, but new content needs evidence; retire needs a reason.
    Every memory shown counts as reviewed, whatever the model said about it."""
    stats = {"kept": 0, "revise": 0, "retire": 0, "proposals": 0, "aliases": 0, "rejected": []}  # "aliases" also counts `when` filled in
    run_ops(stats, ops, lambda op: review_one(c, cfg, op, inputs, mem_aliases, batch_id, stats))
    now = now_iso()
    for mid in mem_aliases.values():
        c.execute("UPDATE memories SET reviewed_at=? WHERE id=?", (now, mid))
    return stats


def review_one(c, cfg, op, inputs, mem_aliases, batch_id, stats):
    name = op.get("op")
    if name not in REVIEW_OPS:
        raise Rejected(f"复查不支持操作 {name!r}")
    target = get(c, mem_aliases.get(str(op.get("id") or "")))
    if not target:
        raise Rejected(f"{name} 引用了不存在的记忆 {op.get('id')!r}")
    if target["status"] not in LIVE:
        raise Rejected(f"{name} 的目标已不是有效记忆")
    if name == "keep":
        stats["kept"] += 1
        return target["id"]
    evidence = [e for e in resolve_evidence(op.get("evidence"), inputs) if e["verified"]]
    if op.get("evidence") and not evidence:
        raise Rejected("复查引用的证据无法核实")
    if name == "retire" and target["topic"] and not evidence:
        raise Rejected("停用当前目标或阶段需要新证据")
    if evidence:
        evidence = [e for e in evidence if independent_evidence(e)]
        if not evidence:
            return None
    change = {"title": clean(op.get("title"), 120) or target["title"], "content": clean(op.get("content")) or target["content"],
              "reason": clean(op.get("reason"), 300)}
    if op.get("kind") in cfg["memory_policies"]:
        change["kind"] = op["kind"]
    if op.get("certainty") in CERTAINTY:
        change["certainty"] = op["certainty"]
    aliases = clean_aliases(op.get("aliases"))
    if aliases:
        change["aliases"] = aliases
    applies = clean_applies(op.get("when"))
    if applies:
        change["applies"] = applies
    if name == "retire":
        if not change["reason"]:
            raise Rejected("retire 需要说明理由")
        origin = decide_origin(op.get("origin"), evidence)
        touches_content = True
    else:
        touches_content = fact_key(change["content"]) != fact_key(target["content"])
        if touches_content and not evidence:
            raise Rejected("修改内容需要引用输入作为证据")
        if not touches_content and all(change.get(k) in (None, target[k]) for k in ("title", "kind", "certainty")):
            tags = {}
            if aliases and aliases != aliases_of(target):
                tags["aliases"] = json.dumps(aliases, ensure_ascii=False)
            if applies and applies != (target["applies"] or ""):
                tags["applies"] = applies
            if tags:
                # Other names for it, and when it is of use, change nothing it says, so even protected memories take them.
                update_memory(c, target["id"], "model", "aliases", batch_id, note=change["reason"], **tags)
                stats["aliases"] += 1
            else:
                stats["kept"] += 1
            return target["id"]
        origin = decide_origin(op.get("origin"), evidence) if touches_content else target["origin"]
    if evidence and max(e["observed_at"] for e in evidence) < (target["last_confirmed_at"] or ""):
        return None
    if target["pinned"] or target["user_edited"]:
        reason = "固定或手动修改过的记忆"
    else:
        reason = protected(target, origin) if touches_content else None
    if touches_content:
        reason = fact_guard(target, evidence, op, change) or reason
    if reason:
        propose(c, target, name, change, evidence, origin, reason, batch_id)
        stats["proposals"] += 1
        return target["id"]
    modify(c, target, name, change, evidence, origin, "model", batch_id)
    stats[name] += 1
    return target["id"]


# ---- compaction ----------------------------------------------------------------------

def apply_merges(c, scope, merges, mem_aliases: dict, batch_id) -> dict:
    """Merge groups of memories that state the same thing; the new memory inherits all evidence."""
    stats = {"merged": 0, "rejected": []}
    for i, g in enumerate(merges if isinstance(merges, list) else []):
        try:
            ids = [mem_aliases.get(str(a)) for a in (g.get("ids") or [])] if isinstance(g, dict) else []
            rows = [get(c, mid) for mid in dict.fromkeys(ids) if mid]
            if len(rows) < 2 or len(rows) != len(ids):
                raise Rejected("至少需要两条存在的记忆")
            if any(r["status"] not in LIVE or r["scope"] != scope for r in rows) or len({r["kind"] for r in rows}) > 1:
                raise Rejected("只能合并同一范围、同一 kind 的有效记忆")
            if any(r["topic"] or r["also_projects"] for r in rows):
                raise Rejected("带主题或跨项目适用范围的记忆不参与普通合并")
            if len({r["applies"] or "" for r in rows}) != 1:
                raise Rejected("不同适用条件的记忆需要分别保留")
            if any(r["pinned"] or r["user_edited"] for r in rows):
                raise Rejected("包含固定或手动修改过的记忆")
            if any(c.execute("SELECT 1 FROM proposals WHERE memory_id=? AND status='pending'", (r["id"],)).fetchone() for r in rows):
                raise Rejected("待审批的记忆不能自动合并")
            content, reason = clean(g.get("content")), clean(g.get("reason"), 300)
            if not content:
                raise Rejected("缺少合并后的内容")
            title = clean(g.get("title"), 120) or rows[0]["title"]
            aliases = clean_aliases([a for r in rows for a in aliases_of(r)])
            new = create_memory(c, "model", "merge", batch_id, note=joined(f"由 {len(rows)} 条合并", reason), kind=rows[0]["kind"], scope=scope,
                                aliases=json.dumps(aliases, ensure_ascii=False),
                                certainty="unconfirmed" if any(r["certainty"] == "unconfirmed" for r in rows) else rows[0]["certainty"],
                                title=title, content=content, applies=next((r["applies"] for r in rows if r["applies"]), None),
                                origin="explicit" if any(r["origin"] == "explicit" for r in rows) else "inferred",
                                created_at=min(r["created_at"] for r in rows),
                                last_confirmed_at=latest(*(r["last_confirmed_at"] for r in rows)))
            for r in rows:
                c.execute("""INSERT OR IGNORE INTO evidence(memory_id, source_kind, ref, from_seq, to_seq, quote, verified, observed_at, op, batch_id, created_at)
                             SELECT ?, source_kind, ref, from_seq, to_seq, quote, verified, observed_at, CASE WHEN op='maintenance' THEN op ELSE 'merge' END, ?, ? FROM evidence WHERE memory_id=?""",
                          (new, batch_id, now_iso(), r["id"]))
                update_memory(c, r["id"], "model", "merge", batch_id, note=joined(f"合并进「{title}」", reason), status="merged", merged_into=new)
            stats["merged"] += len(rows)
        except Rejected as e:
            stats["rejected"].append(f"#{i + 1} {e}")
    return stats


def enforce_caps(c, cfg, batch_id=None) -> int:
    """Over max_per_scope: demote the lowest-scoring unpinned memories to stale."""
    demoted = 0
    groups = c.execute("SELECT scope, kind, COUNT(*) AS n FROM memories WHERE status='active' GROUP BY scope, kind").fetchall()
    for g in groups:
        cap = policy(cfg, g["kind"])["max_per_scope"]
        if g["n"] <= cap:
            continue
        rows = c.execute("SELECT * FROM memories WHERE status='active' AND pinned=0 AND scope=? AND kind=?", (g["scope"], g["kind"])).fetchall()
        rows.sort(key=lambda m: score(m, source_count(c, m["id"]), cfg))
        for m in rows[:g["n"] - cap]:
            update_memory(c, m["id"], "system", "demote", batch_id, note="超过范围上限", status="stale")
            demoted += 1
    return demoted


# ---- lifecycle -------------------------------------------------------------------------

USED_OPS = ("prompt", "search", "show")  # an agent was given it because of what it was doing; a brief gives everything
UNTAGGED_ALWAYS = ("user", "works")       # memories with no `applies` yet count as of use every session by kind


def every_session(m) -> bool:
    """Of use whatever the task: it goes into every brief, so being shown says nothing about being needed."""
    if m["pinned"]:
        return True
    if m["topic"] or m["kind"] == "history":
        return False
    return m["applies"] == ALWAYS if m["applies"] else m["kind"] in UNTAGGED_ALWAYS


def last_used(c, m) -> str:
    """When it was last confirmed by a session or handed to an agent for what it was doing. Memories of
    use every session also count deliberate opens, never automatic display."""
    at = m["last_confirmed_at"] or m["created_at"] or ""
    ops = ("show",) if every_session(m) else USED_OPS
    used = c.execute(f"SELECT MAX(at) FROM recalls WHERE memory_id=? AND op IN ({','.join('?' * len(ops))})",
                     (m["id"], *ops)).fetchone()[0]
    return max(at, used or "")


def revive(c, mid):
    """An agent opened a stale memory on purpose: it is still of use."""
    m = get(c, mid)
    if m and m["status"] == "stale":
        update_memory(c, mid, "system", "revive", None, note="agent 展开了它", status="active")


def run_lifecycle(c, cfg, now=None) -> dict:
    """active → stale → archived by policy; archived-like statuses are purged after purge_after_days.
    The clock is use, not age: confirmed by a later session, or given to an agent by message, search or show
    (see last_used). Stale memories leave the brief and the per-message additions but can still be searched."""
    now = now or now_iso()
    stats = {"stale": 0, "archived": 0, "purged": 0}
    for m in c.execute("SELECT * FROM memories WHERE status IN ('active','stale') AND pinned=0").fetchall():
        pol = policy(cfg, m["kind"])
        if m["status"] == "active" and days_between(last_used(c, m), now) > pol["stale_after_days"]:
            note = f"{pol['stale_after_days']} 天未确认" + ("" if every_session(m) else "，也没被用到")
            update_memory(c, m["id"], "system", "stale", None, note=note, at=now, status="stale")
            stats["stale"] += 1
        elif m["status"] == "stale" and days_between(m["status_changed_at"], now) > pol["archive_after_days"]:
            update_memory(c, m["id"], "system", "archive", None, note=f"过期 {pol['archive_after_days']} 天", at=now, status="archived")
            stats["archived"] += 1
    cutoff = iso_days_before(now, cfg["pipeline"]["purge_after_days"])
    marks = ",".join("?" * len(ARCHIVED))
    for row in c.execute(f"SELECT id FROM memories WHERE status IN ({marks}) AND pinned=0 AND status_changed_at < ?", (*ARCHIVED, cutoff)).fetchall():
        purge_memory(c, row["id"])
        stats["purged"] += 1
    return stats


# ---- user actions ------------------------------------------------------------------------

def user_action(c, mid, action, title=None, content=None):
    m = get(c, mid)
    if not m:
        raise KeyError(mid)
    if action == "delete":
        # Evidence goes, but what was deleted stays as a lesson for the model; see rejected_by_user.
        c.execute("INSERT OR REPLACE INTO deleted_memories(id, kind, scope, title, content, origin, deleted_at) VALUES(?,?,?,?,?,?,?)",
                  (m["id"], m["kind"], m["scope"], m["title"], m["content"], m["origin"], now_iso()))
        return purge_memory(c, mid)
    if action == "pin":
        fields = {"pinned": 1, **({"status": "active", "last_confirmed_at": now_iso()} if m["status"] not in LIVE else {})}
    elif action == "unpin":
        fields = {"pinned": 0}
    elif action == "edit":
        fields = {"title": clean(title, 120) or m["title"], "content": clean(content) or m["content"], "user_edited": 1}
    elif action == "archive":
        fields = {"status": "archived"}
    elif action in ("restore", "keep"):  # keeping a memory counts as confirming it
        fields = {"status": "active", "last_confirmed_at": now_iso()}
    else:
        raise ValueError(f"unknown action {action!r}")
    update_memory(c, mid, "user", action, None, **fields)


def rejected_by_user(c, scopes=None, limit=30) -> list[dict]:
    """What the user deleted or archived by hand, newest first: the model should not record such things again."""
    rows = [{**dict(r), "how": "删除"} for r in c.execute("SELECT * FROM deleted_memories")]
    rows += [{**dict(r), "deleted_at": r["status_changed_at"], "how": "归档"} for r in c.execute(
        """SELECT m.* FROM memories m WHERE m.status='archived' AND EXISTS(SELECT 1 FROM memory_versions v WHERE v.memory_id=m.id
           AND v.actor='user' AND v.op='archive' AND v.created_at>=m.status_changed_at)""")]
    if scopes is not None:
        rows = [r for r in rows if r["scope"] in scopes]
    return sorted(rows, key=lambda r: r["deleted_at"] or "", reverse=True)[:limit]


def forget_deleted(c, mid):
    """Drop a deleted memory from the lessons, e.g. when it was deleted by mistake."""
    c.execute("DELETE FROM deleted_memories WHERE id=?", (mid,))


def resolve_proposal(c, pid, accept: bool):
    p = c.execute("SELECT * FROM proposals WHERE id=? AND status='pending'", (pid,)).fetchone()
    if not p:
        raise KeyError(pid)
    if accept:
        target = get(c, p["memory_id"])
        if not target or target["status"] not in LIVE:
            raise ValueError("目标记忆已不是有效状态")
        payload = json.loads(p["payload"])
        if "base_version" in payload and payload["base_version"] != version_id(c, target["id"]):
            raise ValueError("建议生成后记忆已变更，请重新复查，避免覆盖新内容")
        modify(c, target, p["op"], payload, payload.get("evidence") or [], payload.get("origin", "inferred"), "user", p["batch_id"])
    c.execute("UPDATE proposals SET status=?, resolved_at=? WHERE id=?", ("accepted" if accept else "rejected", now_iso(), pid))


def delete_session(c, sid) -> dict:
    """Forget a session: drop its events, digests and evidence, and never index it again.
    Memories left without any evidence go to review."""
    c.execute("INSERT OR IGNORE INTO forgotten VALUES(?,?)", (sid, now_iso()))
    affected = [r[0] for r in c.execute("SELECT DISTINCT memory_id FROM evidence WHERE ref=?", (sid,))]
    c.execute("DELETE FROM evidence WHERE ref=?", (sid,))
    for p in c.execute("SELECT id, payload FROM proposals WHERE status='pending'").fetchall():
        if any(e.get("ref") == sid for e in json.loads(p["payload"]).get("evidence", [])):
            c.execute("UPDATE proposals SET status='rejected', resolved_at=? WHERE id=?", (now_iso(), p["id"]))
    for r in c.execute("SELECT id, session_ids FROM rollups").fetchall():
        if sid in json.loads(r["session_ids"] or "[]"):
            c.execute("DELETE FROM rollups WHERE id=?", (r["id"],))  # rebuilt later without this session
    for table in ("session_intake", "digest_tasks", "digest_failures"):
        c.execute(f"DELETE FROM {table} WHERE session_id=?", (sid,))
    for table, col in (("digests", "session_id"), ("events", "session_id"), ("sessions", "id"), ("remember_requests", "session_id")):
        c.execute(f"DELETE FROM {table} WHERE {col}=?", (sid,))
    review = 0
    for mid in affected:
        m = get(c, mid)
        if m and not m["pinned"] and source_count(c, mid) == 0:
            update_memory(c, mid, "system", "review", None, note=f"证据来源会话 {sid} 已删除", status="review")
            review += 1
    return {"review": review}


# ---- reading -------------------------------------------------------------------------------

def list_memories(c, cfg, status="active", q="", scope="", limit=500, kind="") -> list[dict]:
    sql, args = "SELECT * FROM memories WHERE 1=1", []
    if status == "deleted":
        rows = [r for r in rejected_by_user(c, limit=limit) if r["how"] == "删除"]
        return [r for r in rows if (not kind or r["kind"] == kind) and (not scope or r["scope"] == scope)
                and (not q or q in (r["title"] or "") + (r["content"] or ""))]
    if status == "archived":
        sql += f" AND status IN ({','.join('?' * len(ARCHIVED))})"
        args += ARCHIVED
    elif status in STATUSES:
        sql += " AND status=?"
        args.append(status)
    if scope:
        sql += " AND scope=?"
        args.append(scope)
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    if q:
        sql += " AND (title LIKE ? OR content LIKE ?)"
        args += [f"%{q}%"] * 2
    now = now_iso()
    out = []
    for m in c.execute(sql + " ORDER BY pinned DESC, last_confirmed_at DESC LIMIT ?", (*args, limit)):
        n = source_count(c, m["id"])
        out.append({**dict(m), "sources": n, "score": score(m, n, cfg, now), **recall_counts(c, m["id"]), "status_note": status_note(c, m)})
    return out


STATUS_OPS = ("retire", "supersede", "merge", "archive", "stale", "demote", "review", "remember")


def status_note(c, m) -> str:
    """Why a memory is no longer active: the note of the change that put it in its current status."""
    if m["status"] == "active":
        return ""
    row = c.execute(f"""SELECT note FROM memory_versions WHERE memory_id=? AND op IN ({','.join('?' * len(STATUS_OPS))})
                        ORDER BY id DESC LIMIT 1""", (m["id"], *STATUS_OPS)).fetchone()
    if row and row["note"]:
        return row["note"]
    successor = get(c, m["superseded_by"] or m["merged_into"])  # changes from before reasons were kept
    if successor:
        return f"{'被' if m['superseded_by'] else '合并进'}「{successor['title']}」{'取代' if m['superseded_by'] else ''}"
    return {"superseded": "被取代，取代它的记忆已删除", "merged": "已合并，合并后的记忆已删除"}.get(m["status"], "")


def flagged_ids(c) -> set[str]:
    """Memories an agent reported as not matching what it saw (`amh flag`), since their last review."""
    return {r[0] for r in c.execute("""SELECT DISTINCT r.memory_id FROM recalls r JOIN memories m ON m.id=r.memory_id
                                       WHERE r.op='flag' AND r.at>=COALESCE(m.reviewed_at, '')""")}


def recall_counts(c, mid) -> dict:
    """How often agents were given this memory, and open reports that it is wrong (since its last review)."""
    used = c.execute("SELECT COUNT(*), MAX(at) FROM recalls WHERE memory_id=? AND op<>'flag'", (mid,)).fetchone()
    flags = c.execute("""SELECT COUNT(*) FROM recalls r JOIN memories m ON m.id=r.memory_id
                         WHERE r.memory_id=? AND r.op='flag' AND r.at>=COALESCE(m.reviewed_at, '')""", (mid,)).fetchone()[0]
    return {"recalled": used[0], "last_recalled_at": used[1], "flags": flags}


def memory_detail(c, cfg, mid) -> dict:
    m = get(c, mid)
    if not m:
        raise KeyError(mid)
    n = source_count(c, mid)
    return {
        **dict(m), "sources": n, "score": score(m, n, cfg), **recall_counts(c, mid),
        "reports": [dict(r) for r in c.execute("SELECT at, agent, session_id, query FROM recalls WHERE memory_id=? AND op='flag' ORDER BY at DESC",
                                               (mid,))],
        "evidence": [dict(r) for r in c.execute("SELECT * FROM evidence WHERE memory_id=? ORDER BY observed_at DESC", (mid,))],
        "versions": [dict(r) for r in c.execute("SELECT * FROM memory_versions WHERE memory_id=? ORDER BY id DESC", (mid,))],
        "proposals": [dict(r) for r in c.execute("SELECT * FROM proposals WHERE memory_id=? ORDER BY id DESC", (mid,))],
    }


def export_markdown(c, scope="") -> str:
    """Active memories as Markdown, for reading or copying elsewhere; agents get them through recall.py."""
    rows = c.execute("SELECT * FROM memories WHERE status='active' AND (?='' OR scope=? OR scope='global') ORDER BY scope, pinned DESC, last_confirmed_at DESC",
                     (scope, scope)).fetchall()
    lines, current = ["# Agent memory", ""], None
    for r in rows:
        if r["scope"] != current:
            current = r["scope"]
            lines += ["", f"## {current}", ""]
        lines.append(f"- **{r['title']}**：{r['content']}")
    return "\n".join(lines).strip() + "\n"
