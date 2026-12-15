"""Local selection of sessions and message intervals. No model or network calls."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from datetime import datetime

from adapters import message_source, norm_ts, now_iso


MODES = ("new", "recent", "all", "index", "legacy")
ACTIONS = ("auto", "index", "digest", "learn")
SOURCE_ACTIONS = ("auto", "index", "digest", "signals")

# Opt-in cost control only. A match admits a session for review, never a memory.
USER_SIGNAL = re.compile(
    r"记住|以后|今后|默认|每次|一般都|偏好|下次|一律|纠正|你误解|你搞错|你弄错|应该是|不是.{1,30}而是|不要再|"
    r"务必|必须|禁止|不能|仅允许|约定|决策|由.{1,30}(?:负责|维护|管理)|决定采用|"
    r"\b(?:remember|always|never|prefer|instead of|by default|must|only allowed|correction|from now on)\b", re.I)
FINDING = re.compile(
    r"根因|根本原因|排查发现|验证发现|实测发现|业务规则|职责边界|适用条件|历史原因|经验教训|"
    r"由.{1,30}(?:负责|维护|管理)|"
    r"\b(?:root cause|owned by|maintained by|verified that|business rule|workaround|invariant)\b", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS intake_sources(source TEXT PRIMARY KEY, started_at TEXT NOT NULL, identity TEXT);
CREATE TABLE IF NOT EXISTS session_intake(
  session_id TEXT PRIMARY KEY, initial_end INTEGER DEFAULT -1, relation TEXT, parent_ref TEXT,
  action TEXT NOT NULL DEFAULT 'auto', covered TEXT);
CREATE TABLE IF NOT EXISTS digest_failures(
  session_id TEXT PRIMARY KEY, from_seq INTEGER, to_seq INTEGER, error TEXT, failed_at TEXT, attempts INTEGER);
CREATE TABLE IF NOT EXISTS digest_tasks(
  session_id TEXT PRIMARY KEY, ordinal INTEGER, ranges TEXT, action TEXT, state TEXT,
  chunks INTEGER DEFAULT 0, written INTEGER DEFAULT 0, current_end INTEGER, attempts INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS task_order ON digest_tasks(state,ordinal);
CREATE TABLE IF NOT EXISTS digest_run(
  id INTEGER PRIMARY KEY CHECK(id=1), state TEXT, reason TEXT, started_at TEXT, updated_at TEXT,
  calls INTEGER DEFAULT 0, retry INTEGER DEFAULT 0, resume_after TEXT, policy TEXT);
"""

SESSION_SQL = """SELECT s.*, i.relation, i.parent_ref, i.action AS override, i.initial_end, i.covered,
                        a.started_at AS connected_at, a.identity AS source_identity, f.error AS digest_error
                 FROM sessions s LEFT JOIN session_intake i ON i.session_id=s.id
                 LEFT JOIN intake_sources a ON a.source=s.source
                 LEFT JOIN digest_failures f ON f.session_id=s.id"""


def source_identity(spec):
    fields = [spec.get(key) for key in ("kind", "path", "command", "map")]
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def connect_source(c, name, spec):
    """Capture the high-water mark once, in the same transaction as the first successful scan."""
    identity = source_identity(spec)
    old = c.execute("SELECT identity FROM intake_sources WHERE source=?", (name,)).fetchone()
    if not old or old[0] != identity:
        c.execute("INSERT OR REPLACE INTO intake_sources VALUES(?,?,?)", (name, now_iso(), identity))
        c.execute("""INSERT INTO session_intake(session_id,initial_end)
                     SELECT id,last_seq FROM sessions WHERE source=?
                     ON CONFLICT(session_id) DO UPDATE SET initial_end=excluded.initial_end""", (name,))


def record_relation(c, sid, meta):
    if meta.get("relation"):
        c.execute("""INSERT INTO session_intake(session_id,relation,parent_ref) VALUES(?,?,?)
                     ON CONFLICT(session_id) DO UPDATE SET relation=excluded.relation,
                     parent_ref=COALESCE(excluded.parent_ref,session_intake.parent_ref)""",
                  (sid, meta["relation"], meta.get("parent_ref")))


def set_action(c, sid, action):
    if action not in ACTIONS or not c.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
        raise ValueError("无效的会话或处理方式")
    c.execute("""INSERT INTO session_intake(session_id,action) VALUES(?,?)
                 ON CONFLICT(session_id) DO UPDATE SET action=excluded.action""", (sid, action))
    if action == "learn":
        c.execute("UPDATE digests SET memory_eligible=1 WHERE session_id=? AND consumed_at IS NULL", (sid,))
    if action == "index":
        c.execute("DELETE FROM digest_failures WHERE session_id=?", (sid,))
    return {"ok": True}


def history_settings(raw):
    """Missing mode in an existing config means preserve the previous rolling-window behavior."""
    mode = raw.get("history_mode", "legacy")
    if mode not in MODES:
        raise ValueError("未知历史处理方式")
    projects = raw.get("history_projects", [])
    if not isinstance(projects, list) or not all(isinstance(p, str) and p.strip() for p in projects):
        raise ValueError("项目范围应为项目名列表")
    return {"history_mode": mode, "history_projects": list(dict.fromkeys(p.strip() for p in projects))}


def routing(cfg, s):
    spec = cfg["sources"].get(s["source"])
    if spec is None or not spec.get("enabled"):
        return "index", "disabled"
    if cfg["history_mode"] == "index":
        return "index", "index"
    if cfg["history_projects"] and s["project"] not in cfg["history_projects"]:
        return "index", "project"
    if cfg["history_mode"] in ("new", "recent") and (not s["connected_at"] or s["source_identity"] != source_identity(spec)):
        return "index", "baseline"
    action = s["override"] or "auto"
    if action != "auto":
        return action, "override"
    if s["relation"] in ("delegated", "automation"):
        return "index", s["relation"]
    if spec.get("processing") in ("index", "digest"):
        return spec["processing"], "source"
    return "learn", "normal"


def intervals(s):
    if s["covered"] is not None:
        return json.loads(s["covered"])
    return [[0, s["digested_seq"]]] if s["digested_seq"] >= 0 else []


def mark_done(c, s, start, end):
    """A later backfill can fill gaps before the high-water mark without replaying new work."""
    ranges = []
    for lo, hi in sorted([*intervals(s), [start, end]]):
        if ranges and lo <= ranges[-1][1] + 1:
            ranges[-1][1] = max(ranges[-1][1], hi)
        else:
            ranges.append([lo, hi])
    c.execute("""INSERT INTO session_intake(session_id,covered) VALUES(?,?)
                 ON CONFLICT(session_id) DO UPDATE SET covered=excluded.covered""", (s["id"], json.dumps(ranges)))
    c.execute("UPDATE sessions SET digested_seq=MAX(digested_seq,?) WHERE id=?", (end, s["id"]))


def allowed(s, mode, cutoff, seq, ts):
    if mode in ("legacy", "all"):
        return True
    if mode == "index" or not s["connected_at"]:
        return False
    # Unknown dates in the initial snapshot are never inferred from a file mtime.
    timestamp = ts if ts and ts.endswith("Z") and len(ts) == 24 else ""
    appended = seq > (s["initial_end"] if s["initial_end"] is not None else -1)
    if mode == "new":
        return appended and (not timestamp or timestamp >= s["connected_at"])
    return timestamp >= cutoff if timestamp else appended


def cutoff_at(cfg, now):
    days = cfg["summarize_since_days"]
    return norm_ts(datetime.fromisoformat(now.replace("Z", "+00:00")).timestamp() - days * 86400) if days else ""


def eligible_spans(c, s, mode, cutoff, signals=False):
    """Split around denied records and prior commits, including out-of-order timestamps."""
    ranges, done = [], intervals(s)
    users = direct = chars = position = 0
    gap, signal = True, False
    for e in c.execute("""SELECT seq,ts,role,kind,LENGTH(body) AS n,
                            CASE WHEN kind='message' AND ? THEN body
                                 WHEN role='user' AND kind='message' THEN substr(body,1,160) END AS prefix
                          FROM events WHERE session_id=? ORDER BY seq,sub""", (signals, s["id"])):
        seq = e["seq"]
        if not allowed(s, mode, cutoff, seq, e["ts"]):
            gap = True
            continue
        if e["prefix"] is not None and e["role"] == "user":
            users += 1
            direct += message_source(e["prefix"]) == "user"
        while position < len(done) and done[position][1] < seq:
            position += 1
        if position < len(done) and done[position][0] <= seq:
            gap = True
            continue
        if signals and not signal and e["prefix"]:
            if e["role"] == "user" and message_source(e["prefix"]) == "user":
                signal = bool(USER_SIGNAL.search(e["prefix"]) or FINDING.search(e["prefix"]))
            elif e["role"] == "assistant":
                signal = bool(FINDING.search(e["prefix"]))
        if gap:
            ranges.append([seq, seq])
            gap = False
        ranges[-1][1] = seq
        chars += e["n"] or 0
    return ranges, users, direct, chars, signal


def decide(c, s, cfg, cutoff, idle_before, retry=False):
    action, reason = routing(cfg, s)
    s.update(processing=action, policy_reason=reason, ranges=[], pending_chars=0)
    if action == "index":
        return reason
    mode = cfg["history_mode"]
    if mode == "legacy" and (s["updated_at"] or "") < cutoff:
        return "history"
    if mode == "new" and s["initial_end"] is not None and s["last_seq"] <= s["initial_end"]:
        return "history"
    if s["last_seq"] <= s["digested_seq"] and (s["covered"] is None or intervals(s) == [[0, s["digested_seq"]]]):
        return "done"
    signals = (s["override"] in (None, "auto") and cfg["sources"][s["source"]].get("processing") == "signals")
    ranges, users, direct, chars, signal = eligible_spans(c, s, mode, cutoff, signals)
    if not ranges:
        return "done" if s["digested_seq"] >= s["last_seq"] else "history"
    if users and not direct and s["override"] in (None, "auto"):
        s.update(processing="index", policy_reason="relay")
        return "relay"
    s.update(ranges=ranges, user_msgs=users, pending_chars=chars)
    if s["digest_error"]:
        return "ready" if retry else "failed"
    if signals and not signal:
        s.update(processing="index", policy_reason="routine")
        return "routine"
    if not signals and users < cfg["pipeline"]["digest_min_user_messages"] and s["override"] in (None, "auto"):
        return "short"
    if (s["updated_at"] or "") > idle_before and chars < cfg["pipeline"]["digest_context_chars"]:
        return "waiting"
    return "ready"


def plan(c, cfg, now=None, *, retry=False, rows=None):
    now = now or now_iso()
    cutoff = cutoff_at(cfg, now)
    idle = norm_ts(datetime.fromisoformat(now.replace("Z", "+00:00")).timestamp() - 60 * cfg["pipeline"]["digest_idle_minutes"])
    if rows is None:
        rows = c.execute(SESSION_SQL + (" WHERE f.session_id IS NOT NULL" if retry else "") + " ORDER BY s.updated_at DESC,s.id")
    for row in rows:
        s = dict(row)
        s["decision"] = decide(c, s, cfg, cutoff, idle, retry)
        yield s


def preview(c, cfg):
    counts = Counter()
    projects = Counter()
    chars = 0
    for s in plan(c, cfg):
        counts[s["decision"]] += 1
        projects[s["project"] or ""] += 1
        if s["decision"] == "ready":
            chars += s["pending_chars"]
    p = cfg["pipeline"]
    calls = max(math.ceil(counts["ready"] / p["digest_batch_sessions"]),
                math.ceil(chars / max(1, p["digest_context_chars"])))
    return {"counts": counts, "total": sum(counts.values()), "chars": chars, "projects": projects,
            "estimated_digest_calls": calls,
            "unknown_dates": c.execute("SELECT COUNT(DISTINCT session_id) FROM events WHERE COALESCE(ts,'')=''").fetchone()[0]}



def digest_allowed(c, cfg, digest):
    """Recheck existing inputs when a user narrows the scope before consolidation."""
    if not digest["memory_eligible"] or cfg["history_mode"] == "index":
        return False
    s = c.execute(SESSION_SQL + " WHERE s.id=?", (digest["session_id"],)).fetchone()
    if not s:
        return cfg["history_mode"] == "legacy" and not cfg["history_projects"]
    return routing(cfg, s)[0] == "learn" and range_allowed(c, cfg, s, digest["from_seq"], digest["to_seq"])


def range_allowed(c, cfg, s, start, end):
    mode = cfg["history_mode"]
    if mode in ("all", "legacy"):
        return True
    cutoff = cutoff_at(cfg, now_iso())
    rows = c.execute("SELECT seq, ts FROM events WHERE session_id=? AND seq BETWEEN ? AND ?",
                     (s["id"], start, end)).fetchall()
    return bool(rows) and all(allowed(s, mode, cutoff, r["seq"], r["ts"]) for r in rows)
