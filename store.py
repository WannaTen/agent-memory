"""Config, SQLite index and incremental scanning of session sources."""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shlex
import sqlite3
import subprocess
import threading
import tempfile
import time
from pathlib import Path

from adapters import GENERIC_MAP, TRIM_DEFAULT, clip, norm_ts, now_iso, parse_record, pick, redact, relation_meta
from imports import UNIT_READERS
import intake

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("AMH_DATA") or ROOT / "data")
DB = DATA / "agent_memory.db"
CFG = DATA / "config.json"
# The memory agent runs here, so sessions it records about itself can be recognised and skipped.
AGENT_WORKDIR = DATA / "memory-agent"

FILE_KINDS = ("claude", "codex", "droid", "jsonl")
IMPORT_KINDS = ("claude-memory", "codex-memory")
KINDS = FILE_KINDS + ("json", "devin", "command") + IMPORT_KINDS

POLICY_DEFAULT = {"singleton": False, "stale_after_days": 30, "half_life_days": 90, "archive_after_days": 60, "max_per_scope": 200,
                  "review_after_days": 30}
# Built-in kinds of memory, see docs/memory-design.md. A preference that is followed is rarely said
# again, so kinds that stay true without being repeated go stale slowly.
# What changes often (environment, works) is re-checked against later sessions more often.
KIND_POLICIES = {
    "user": {"stale_after_days": 365, "half_life_days": 365, "archive_after_days": 180, "review_after_days": 90},
    "environment": {"stale_after_days": 90, "half_life_days": 180, "archive_after_days": 90, "review_after_days": 14},
    "works": {"stale_after_days": 90, "half_life_days": 180, "archive_after_days": 90, "review_after_days": 14},
    "history": {"stale_after_days": 365, "half_life_days": 365, "archive_after_days": 180, "review_after_days": 180},
    "practice": {"stale_after_days": 120, "half_life_days": 180, "archive_after_days": 90, "review_after_days": 30},
    "agent": {"stale_after_days": 90, "half_life_days": 180, "archive_after_days": 90, "review_after_days": 30},
}
# Instruction files agents already read; what they say is not recorded again. An entry is a path (read by
# every agent) or {"path": ..., "project": ...} for files only the sessions of one project get, such as the
# instructions and rules a plugin hands its agent instead of a CLAUDE.md.
PROJECT_INSTRUCTION_FILES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md")

# Thresholds of the memory pipeline; see docs/memory-design.md.
PIPELINE_DEFAULT = {
    "digest_idle_minutes": 60,          # a session is digested once it has been idle this long
    "digest_batch_sessions": 8,        # bound failure isolation and model response size
    "digest_run_batches": 30,          # model calls per run, including retries; 0 = unlimited
    "digest_min_user_messages": 2,      # shorter sessions are skipped
    "digest_context_chars": 60000,      # per digest call; longer pending content is digested early in chunks
    "consolidate_context_chars": 80000,  # inputs per consolidation call
    "consolidate_max_inputs": 6,        # digests per consolidation call; with more the model attends to few of them
    "consolidate_min_inputs": 5,        # auto mode: consolidate once this many inputs wait ...
    "consolidate_interval_hours": 24,   # ... or this long after the last consolidation
    "review_interval_hours": 24,        # auto mode: re-check due memories at most this often
    "compact_interval_days": 7,
    "compact_min_items": 10,            # weekly compaction only looks at scopes this large
    "rollup_weekly_after_days": 14,
    "rollup_monthly_after_days": 90,
    "purge_after_days": 180,
}

# How memories are handed to agents; see docs/memory-design.md ("使用").
RECALL_DEFAULT = {
    "enabled": True,
    "brief_chars": 2400,        # session start: memories shown in full, within this many characters
    "index_chars": 800,         # ... then titles only
    "brief_total_chars": 3800,  # includes wrapper, headings and project list
    "prompt_chars": 1400,       # includes wrapper and ids
    "prompt_hits": 3,           # per user message: at most this many more memories that match it
    "prompt_min_score": 6,      # ... and only when they match this well
}
# Messages that reach UserPromptSubmit without the user typing them: agent-to-agent relays, scheduled
# wake-ups, plugin notices. Matching them only injects memories nobody asked about. Regexes, searched
# from the start of the message; `recall.skip_prompts` in config.json replaces the list.
SKIP_PROMPTS = [r"\s*<paseo-system\b", r"\s*【(定时醒来|醒来|说明更新)", r"\s*[（(]这条是[^）)]*自动发的[）)]"]

DEFAULT = {
    "scan_interval_minutes": 15,
    "auto_memory": False,
    "digest_agent_command": "",  # cheaper model for session digests; empty = memory_agent_command
    "memory_agent_command": "",
    "model_provider": "cli",
    "api_model": "",
    "digest_api_model": "",
    "history_mode": "new",
    "history_projects": [],
    "memory_rules": "",
    "source_rules": {},
    "digest_instructions": "",
    "consolidate_instructions": "",
    "compact_instructions": "",
    "rollup_instructions": "",
    "review_instructions": "",
    "memory_agent_timeout_seconds": 300,
    "summarize_since_days": 14,
    "trim": dict(TRIM_DEFAULT),
    "pipeline": dict(PIPELINE_DEFAULT),
    "recall": dict(RECALL_DEFAULT),
    "memory_policies": {"default": dict(POLICY_DEFAULT), **{k: {**POLICY_DEFAULT, **v} for k, v in KIND_POLICIES.items()}},
    "instruction_files": [],
    "sources": {
        "codex": {"kind": "codex", "enabled": False, "path": "~/.codex/sessions"},
        "claude": {"kind": "claude", "enabled": False, "path": "~/.claude/projects"},
        "droid": {"kind": "droid", "enabled": False, "path": "~/.factory/sessions"},
        "devin": {"kind": "devin", "enabled": False, "path": "~/.local/share/devin/cli/sessions.db"},
        "claude-memory": {"kind": "claude-memory", "enabled": False, "path": "~/.claude/projects"},
        "codex-memory": {"kind": "codex-memory", "enabled": False, "path": "~/.codex/memories"},
    },
}

# (key, minimum) for integer settings; invalid values fall back to the default.
INT_SETTINGS = [("scan_interval_minutes", 1), ("memory_agent_timeout_seconds", 10), ("summarize_since_days", 0)]
INT_TRIM = [("message_chars", 200), ("tool_call_chars", 0), ("tool_error_chars", 0)]
NESTED = ("trim", "pipeline", "recall", "memory_policies", "sources")

SCHEMA = intake.SCHEMA + """
CREATE TABLE IF NOT EXISTS source_snapshots(source TEXT PRIMARY KEY, fingerprint TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, source TEXT, source_path TEXT, project TEXT, cwd TEXT, title TEXT,
  started_at TEXT, updated_at TEXT, event_count INTEGER DEFAULT 0, last_seq INTEGER DEFAULT -1, digested_seq INTEGER DEFAULT -1);
CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, session_id TEXT, seq INTEGER, sub INTEGER, ts TEXT, role TEXT, kind TEXT, body TEXT,
  cwd TEXT);
CREATE TABLE IF NOT EXISTS cursors(path TEXT PRIMARY KEY, inode INTEGER, size INTEGER, mtime REAL, offset INTEGER, next_seq INTEGER, state TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS forgotten(session_id TEXT PRIMARY KEY, forgotten_at TEXT);
CREATE TABLE IF NOT EXISTS digests(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, project TEXT, from_seq INTEGER, to_seq INTEGER,
  ts_start TEXT, ts_end TEXT, body TEXT, batch_id INTEGER, created_at TEXT, consumed_at TEXT, projects TEXT);
CREATE TABLE IF NOT EXISTS imports(id TEXT PRIMARY KEY, source TEXT, path TEXT, project TEXT, title TEXT, body TEXT, origin_session TEXT,
  hash TEXT, updated_at TEXT, consumed_hash TEXT, removed_at TEXT);
CREATE TABLE IF NOT EXISTS memories(id TEXT PRIMARY KEY, kind TEXT, scope TEXT, title TEXT, content TEXT, status TEXT, origin TEXT,
  pinned INTEGER DEFAULT 0, user_edited INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT, last_confirmed_at TEXT, status_changed_at TEXT,
  supersedes TEXT, superseded_by TEXT, merged_into TEXT, certainty TEXT, reviewed_at TEXT, aliases TEXT, applies TEXT, topic TEXT, also_projects TEXT);
CREATE TABLE IF NOT EXISTS evidence(id INTEGER PRIMARY KEY AUTOINCREMENT, memory_id TEXT, source_kind TEXT, ref TEXT, from_seq INTEGER,
  to_seq INTEGER, quote TEXT, verified INTEGER, observed_at TEXT, op TEXT, batch_id INTEGER, created_at TEXT, UNIQUE(memory_id, ref));
CREATE TABLE IF NOT EXISTS memory_versions(id INTEGER PRIMARY KEY AUTOINCREMENT, memory_id TEXT, op TEXT, actor TEXT, batch_id INTEGER,
  before TEXT, after TEXT, note TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS proposals(id INTEGER PRIMARY KEY AUTOINCREMENT, memory_id TEXT, op TEXT, payload TEXT, reason TEXT,
  batch_id INTEGER, status TEXT DEFAULT 'pending', created_at TEXT, resolved_at TEXT);
CREATE TABLE IF NOT EXISTS rollups(id INTEGER PRIMARY KEY AUTOINCREMENT, period TEXT, period_start TEXT, project TEXT, body TEXT,
  session_ids TEXT, batch_id INTEGER, created_at TEXT, UNIQUE(period, period_start, project));
CREATE TABLE IF NOT EXISTS batches(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, trigger TEXT, started_at TEXT, finished_at TEXT,
  status TEXT, stats TEXT, error TEXT, output TEXT);
CREATE TABLE IF NOT EXISTS deleted_memories(id TEXT PRIMARY KEY, kind TEXT, scope TEXT, title TEXT, content TEXT, origin TEXT,
  deleted_at TEXT);
CREATE TABLE IF NOT EXISTS remember_requests(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, agent TEXT, cwd TEXT, content TEXT, said TEXT,
  session_id TEXT, seq INTEGER, status TEXT, batch_id INTEGER, memory_ids TEXT, note TEXT, finished_at TEXT);
CREATE TABLE IF NOT EXISTS cases(id INTEGER PRIMARY KEY AUTOINCREMENT, expect TEXT, kinds TEXT, statement TEXT, note TEXT, source TEXT,
  session_id TEXT, from_seq INTEGER, to_seq INTEGER, digest_id INTEGER, header TEXT, digest TEXT, user_text TEXT, observed_at TEXT,
  projects TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS replays(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, prompt TEXT, instructions TEXT, results TEXT, passed INTEGER,
  total INTEGER, output TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS recalls(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, op TEXT, agent TEXT, session_id TEXT, project TEXT,
  query TEXT, memory_id TEXT);
CREATE INDEX IF NOT EXISTS event_session ON events(session_id, seq, sub);
CREATE INDEX IF NOT EXISTS session_updated ON sessions(updated_at);
CREATE INDEX IF NOT EXISTS digest_by_session ON digests(session_id, to_seq);
CREATE INDEX IF NOT EXISTS digest_pending ON digests(consumed_at, session_id);
CREATE INDEX IF NOT EXISTS memory_scope ON memories(status, scope);
CREATE INDEX IF NOT EXISTS evidence_ref ON evidence(ref);
CREATE INDEX IF NOT EXISTS recall_memory ON recalls(memory_id, op);
CREATE INDEX IF NOT EXISTS recall_session ON recalls(session_id, at);
"""

SCAN_LOCK = threading.Lock()
CONFIG_LOCK = threading.RLock()


def _int(v, default, lo):
    try:
        return max(lo, int(v))
    except (TypeError, ValueError):
        return default


def _ints(raw, defaults: dict, lo: int = 0) -> dict:
    """Merge a dict of integer (or boolean) settings over its defaults, dropping invalid values."""
    out = dict(defaults)
    for k, v in (raw if isinstance(raw, dict) else {}).items():
        if k in defaults:
            out[k] = bool(v) if isinstance(defaults[k], bool) else _int(v, defaults[k], lo)
    return out


def normalize(raw: dict) -> dict:
    cfg = json.loads(json.dumps(DEFAULT))
    cfg.update({k: v for k, v in raw.items() if k in DEFAULT and k not in NESTED})
    for k in ("memory_agent_command", "digest_agent_command", "digest_instructions",
              "consolidate_instructions", "compact_instructions", "rollup_instructions", "review_instructions"):
        cfg[k] = str(cfg[k] or "")
    cfg["model_provider"] = "api" if raw.get("model_provider") == "api" else "cli"
    cfg["api_model"] = str(raw.get("api_model") or "").strip()
    cfg["digest_api_model"] = str(raw.get("digest_api_model") or "").strip()
    cfg.update(intake.history_settings(raw))
    cfg["memory_rules"] = str(raw.get("memory_rules") or "").strip()
    rules = raw.get("source_rules")
    cfg["source_rules"] = {k: v.strip() for k, v in rules.items() if isinstance(v, str) and v.strip()} if isinstance(rules, dict) else {}
    cfg["auto_memory"] = bool(cfg["auto_memory"])
    for k, lo in INT_SETTINGS:
        cfg[k] = _int(cfg[k], DEFAULT[k], lo)
    cfg["trim"].update(raw.get("trim") or {})
    for k, lo in INT_TRIM:
        cfg["trim"][k] = _int(cfg["trim"][k], TRIM_DEFAULT[k], lo)
    cfg["pipeline"] = _ints(raw.get("pipeline"), PIPELINE_DEFAULT)
    cfg["pipeline"]["digest_batch_sessions"] = max(1, min(cfg["pipeline"]["digest_batch_sessions"], 64))
    cfg["recall"] = _ints(raw.get("recall"), RECALL_DEFAULT)
    skip = (raw.get("recall") or {}).get("skip_prompts") if isinstance(raw.get("recall"), dict) else None
    cfg["recall"]["skip_prompts"] = [str(x) for x in skip if str(x).strip()] if isinstance(skip, list) else list(SKIP_PROMPTS)
    policies = raw.get("memory_policies") if isinstance(raw.get("memory_policies"), dict) else {}
    cfg["memory_policies"] = {str(k): _ints(v, {**POLICY_DEFAULT, **KIND_POLICIES.get(str(k), {})}, 1) for k, v in policies.items() if str(k).strip()}
    cfg["memory_policies"].setdefault("default", dict(POLICY_DEFAULT))
    for k, v in KIND_POLICIES.items():  # built-in kinds always exist; their values can be changed
        cfg["memory_policies"].setdefault(k, {**POLICY_DEFAULT, **v})
    files = raw.get("instruction_files")
    cfg["instruction_files"] = [f for f in (clean_instruction_file(x) for x in files) if f] if isinstance(files, list) else []
    # Once a config file exists it owns the source list, so default sources can be removed.
    if isinstance(raw.get("sources"), dict):
        cfg["sources"] = {k: v for k, v in raw["sources"].items() if isinstance(v, dict)}
    return cfg


def clean_instruction_file(f):
    if isinstance(f, dict):
        path, project = str(f.get("path") or "").strip(), str(f.get("project") or "").strip()
        return ({"path": path, "project": project} if project else path) if path else None
    return str(f).strip() or None


def config() -> dict:
    DATA.mkdir(parents=True, exist_ok=True)
    if not CFG.exists():
        with CONFIG_LOCK:
            if not CFG.exists():
                save_config(DEFAULT)
    try:
        raw = json.loads(CFG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    return normalize(raw if isinstance(raw, dict) else {})


def save_config(cfg: dict):
    DATA.mkdir(parents=True, exist_ok=True)
    normalized = normalize(cfg)
    with CONFIG_LOCK:
        with tempfile.NamedTemporaryFile(dir=DATA, mode="w", encoding="utf-8", delete=False) as tmp:
            json.dump(normalized, tmp, ensure_ascii=False, indent=2)
        os.replace(tmp.name, CFG)


def update_config(patch: dict) -> dict:
    with CONFIG_LOCK:
        return _update_config(patch)


def _update_config(patch: dict) -> dict:
    """Apply a partial config. A source spec replaces the old one; a null spec deletes it.
    memory_policies is replaced as a whole; trim and pipeline are merged."""
    cfg = config()
    rules = patch.get("source_rules", {})
    if not isinstance(rules, dict) or any(not isinstance(v, str) or not k.strip() for k, v in rules.items()):
        raise ValueError("source_rules 应为来源名到规则文本的 JSON 对象")
    if len(str(patch.get("memory_rules", ""))) > 2000 or sum(map(len, rules.values())) > 4000:
        raise ValueError("全局规则上限 2000 字，来源规则合计上限 4000 字")
    if patch.get("model_provider", cfg["model_provider"]) not in ("cli", "api"):
        raise ValueError("未知模型类型")
    for k, v in patch.items():
        if k == "sources" and isinstance(v, dict):
            for name, spec in v.items():
                if spec is None:
                    cfg["sources"].pop(name, None)
                elif isinstance(spec, dict) and str(name).strip():
                    cfg["sources"][str(name).strip()] = spec
        elif k in ("trim", "pipeline", "recall") and isinstance(v, dict):
            cfg[k].update(v)
        elif k in DEFAULT:
            cfg[k] = v
    if cfg.get("history_mode") == "recent" and _int(cfg.get("summarize_since_days"), 0, 0) <= 0:
        raise ValueError("最近时间范围至少为 1 天")
    if not isinstance(cfg["sources"], dict) or any(s.get("processing", "auto") not in intake.SOURCE_ACTIONS for s in cfg["sources"].values()):
        raise ValueError("无效的来源处理方式")
    save_config(cfg)
    return config()


def conn() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=30, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(SCHEMA)
    columns = {t: {r[1] for r in c.execute(f"PRAGMA table_info({t})")} for t in ("sessions", "memories", "events", "digests", "batches")}
    if "digested_seq" not in columns["sessions"] or "scope" not in columns["memories"]:
        c.close()
        raise RuntimeError(f"{DB} 是旧版数据库，请删除后重新扫描")
    for table, column, kind in (("events", "cwd", "TEXT"), ("digests", "projects", "TEXT"), ("digests", "consumed_batch", "INTEGER"),
                                ("digests", "memory_eligible", "INTEGER NOT NULL DEFAULT 1"),
                                ("memories", "certainty", "TEXT"), ("memories", "reviewed_at", "TEXT"), ("memories", "aliases", "TEXT"), ("memories", "applies", "TEXT"), ("memories", "topic", "TEXT"),
                                ("memories", "also_projects", "TEXT"), ("batches", "output", "TEXT"),
                                ("batches", "trace", "TEXT")):
        if column not in columns[table]:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    return c


def since_cutoff(cfg) -> str:
    days = cfg["summarize_since_days"]
    return norm_ts(time.time() - days * 86400) if days else ""


def is_forgotten(c, key) -> bool:
    return c.execute("SELECT 1 FROM forgotten WHERE session_id=?", (key,)).fetchone() is not None


# ---- writing sessions -------------------------------------------------------

def add_events(c, key, seq, events, ts, cwd=None, rid=None):
    """cwd is where the agent was when the record was written; agents that cd keep changing it."""
    for j, (kind, role, body) in enumerate(events):
        c.execute("INSERT OR REPLACE INTO events(id, session_id, seq, sub, ts, role, kind, body, cwd) VALUES(?,?,?,?,?,?,?,?,?)",
                  (f"{key}:{seq if rid is None else rid}:{j}", key, seq, j, ts, role, kind, body, cwd or None))


def drop_session(c, key):
    """Remove a session's index rows so it can be rebuilt; digests and evidence are history and stay."""
    c.execute("DELETE FROM events WHERE session_id=?", (key,))
    c.execute("DELETE FROM sessions WHERE id=?", (key,))
    c.execute("UPDATE session_intake SET covered=NULL WHERE session_id=?", (key,))
    c.execute("DELETE FROM digest_failures WHERE session_id=?", (key,))


# Directory names that say what a folder is for, not which project it belongs to.
GENERIC_DIRS = {"doc", "docs", "src", "lib", "app", "apps", "packages", "pkg", "internal", "cmd", "bin", "test", "tests",
                "scripts", "web", "frontend", "backend", "server", "client", "examples"}
TAG = re.compile(r"</?[A-Za-z][\w:-]*(?:\s[^<>]*)?>")
_project_cache: dict[str, Path] = {}  # cleared on every scan, so a repository created later is picked up


def project_root(cwd: str) -> Path:
    """The folder a directory belongs to as a project: its git repository, else itself, skipping generic names like docs or src."""
    if cwd in _project_cache:
        return _project_cache[cwd]
    path = Path(cwd)
    root = None
    for d in (path, *path.parents):
        if d == d.parent:
            break
        try:
            if (d / ".git").exists():
                root = d
                break
        except OSError:
            break
    if root is None:
        root = path
        while root.name.lower() in GENERIC_DIRS and root.parent != root:
            root = root.parent
    _project_cache[cwd] = root
    return root


def project_name(cwd: str) -> str:
    return project_root(cwd).name or str(cwd)


def instruction_docs(c, cfg, projects=None, limit=None) -> list[dict]:
    """Instruction files agents read on their own: the configured global ones, those configured for
    a project, then CLAUDE.md / AGENTS.md at the root of each project (all known projects when projects is None)."""
    found = []
    for f in cfg["instruction_files"]:
        scope, path = (f["project"], f["path"]) if isinstance(f, dict) else ("global", f)
        if scope == "global" or projects is None or scope in projects:
            found.append((scope, Path(path).expanduser()))
    cwds = {r[0] for r in c.execute("SELECT DISTINCT cwd FROM events WHERE COALESCE(cwd, '') != '' UNION SELECT cwd FROM sessions WHERE COALESCE(cwd, '') != ''")}
    roots = {}
    for cwd in cwds:
        root = project_root(cwd)
        if projects is None or root.name in projects:
            roots.setdefault(root, root.name)
    for root, name in sorted(roots.items(), key=lambda kv: (kv[1], str(kv[0]))):
        found += [(name, root / f) for f in PROJECT_INSTRUCTION_FILES]
    docs, seen = [], set()
    for scope, path in found:
        try:
            real = path.resolve()
            if real in seen or not path.is_file():
                continue
            seen.add(real)
            st = path.stat()
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if (same := hashlib.sha1(text.encode()).hexdigest()) in seen:
            continue  # the same text under another name, e.g. CLAUDE.md copied to AGENTS.md
        seen.add(same)
        docs.append({"scope": scope, "path": str(path), "size": st.st_size, "updated_at": norm_ts(st.st_mtime),
                     "text": redact(text if limit is None else clip(text, limit))})
    return docs


def title_from(body: str) -> str:
    """A title from a user message. Messages relayed by other agents come wrapped in tags such as
    <paseo-system ...>; the title is the first line of what they carry."""
    lines = [line.strip() for line in TAG.sub("\n", html.unescape(body or "")).splitlines() if line.strip()]
    for line in lines:
        if line.lower().startswith("source agent:"):
            return line.split(":", 1)[1].strip()
    return next((line for line in lines if not line.lower().startswith("chat history from")), "")


def session_title(c, key) -> str:
    for (body,) in c.execute("SELECT body FROM events WHERE session_id=? AND role='user' AND kind='message' ORDER BY seq, sub LIMIT 5", (key,)):
        if title := title_from(body):
            return title
    return ""


def launch_cwd(c, key) -> str:
    """The directory the session started in, which names its project; later cds do not move it."""
    row = c.execute("SELECT cwd FROM events WHERE session_id=? AND COALESCE(cwd, '') != '' ORDER BY seq, sub LIMIT 1", (key,)).fetchone()
    return row[0] if row else ""


def projects_touched(c, key, from_seq, to_seq, min_share=0.1, limit=4) -> list[str]:
    """Projects the agent worked in between two records, most events first."""
    counts = {}
    for (cwd, n) in c.execute("SELECT cwd, COUNT(*) FROM events WHERE session_id=? AND seq BETWEEN ? AND ? AND COALESCE(cwd, '') != '' GROUP BY cwd",
                              (key, from_seq, to_seq)):
        name = project_name(cwd)
        counts[name] = counts.get(name, 0) + n
    total = sum(counts.values())
    return [p for p, n in sorted(counts.items(), key=lambda kv: -kv[1]) if n >= total * min_share][:limit]


def refresh_session(c, key, source, source_path, meta, fallback_project, fallback_ts=""):
    """Recompute a session row from its events, keeping earlier metadata and the summary marker."""
    count, first, last, last_seq = c.execute(
        "SELECT COUNT(*), MIN(NULLIF(ts,'')), MAX(NULLIF(ts,'')), MAX(seq) FROM events WHERE session_id=?", (key,)).fetchone()
    old = c.execute("SELECT * FROM sessions WHERE id=?", (key,)).fetchone()
    if not count and not old:
        return
    intake.record_relation(c, key, meta)
    old = dict(old) if old else {}
    cwd = launch_cwd(c, key) or str(old.get("cwd") or meta.get("cwd") or "")
    title = meta.get("title") or (old.get("title") if not str(old.get("title") or "").startswith("<") else "")
    title = title or session_title(c, key) or key.split(":", 1)[1]
    project = project_name(cwd) if cwd else old.get("project") or fallback_project
    c.execute("""INSERT INTO sessions(id, source, source_path, project, cwd, title, started_at, updated_at, event_count, last_seq)
                 VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET source_path=excluded.source_path, project=excluded.project,
                 cwd=excluded.cwd, title=excluded.title, started_at=excluded.started_at, updated_at=excluded.updated_at,
                 event_count=excluded.event_count, last_seq=excluded.last_seq""",
              (key, source, str(source_path), project, cwd, clip(" ".join(str(title).split()), 160),
               first or fallback_ts, last or fallback_ts, count, -1 if last_seq is None else last_seq))


def in_agent_workdir(cwd) -> bool:
    if not cwd:
        return False
    try:
        return Path(str(cwd)).resolve().is_relative_to(AGENT_WORKDIR.resolve())
    except (OSError, ValueError):
        return False


def save_cursor(c, path, st_size, st_mtime, inode=0, offset=0, next_seq=0, state=None):
    c.execute("INSERT OR REPLACE INTO cursors VALUES(?,?,?,?,?,?,?,?)",
              (str(path), inode, st_size, st_mtime, offset, next_seq, json.dumps(state or {}), now_iso()))


def file_ts(st) -> str:
    return norm_ts(st.st_mtime)


# ---- source scanners ----------------------------------------------------------

def session_key(source, root: Path, path: Path) -> str:
    rel = path.relative_to(root).with_suffix("").as_posix() if root.is_dir() else path.stem
    return f"{source}:{rel}"


def loads_dict(raw):
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def scan_jsonl_file(c, source, kind, root, path, trim, mapping, stats):
    """Read only the lines appended since the last scan."""
    st = path.stat()
    key = session_key(source, root, path)
    if is_forgotten(c, key):
        return save_cursor(c, path, st.st_size, st.st_mtime, st.st_ino, st.st_size)
    cur = c.execute("SELECT * FROM cursors WHERE path=?", (str(path),)).fetchone()
    offset, seq, state = 0, 0, {}
    if cur:
        if cur["inode"] == st.st_ino and cur["size"] == st.st_size and cur["mtime"] == st.st_mtime:
            return
        if cur["inode"] == st.st_ino and st.st_size >= cur["offset"]:
            offset, seq, state = cur["offset"], cur["next_seq"], json.loads(cur["state"] or "{}")
        else:
            drop_session(c, key)  # replaced or truncated: rebuild from scratch
    stats["files"] += 1
    meta = {}
    with path.open("rb") as f:
        f.seek(offset)
        while not state.get("skip"):
            line = f.readline()
            if not line:
                break
            if not line.endswith(b"\n") and loads_dict(line) is None:
                break  # a record still being written; pick it up next scan
            offset += len(line)
            line_seq, seq = seq, seq + 1
            obj = loads_dict(line)
            if obj is None:
                continue
            m, events, ts = parse_record(kind, obj, state, trim, mapping)
            meta.update(m)
            if m.get("cwd"):
                state["cwd"] = str(m["cwd"])
            if in_agent_workdir(meta.get("cwd")):
                state["skip"] = "memory agent session"
            if state.get("skip"):
                break
            add_events(c, key, line_seq, events, ts, state.get("cwd"))
            stats["events"] += len(events)
    if state.get("skip"):
        drop_session(c, key)
        stats["skipped"] += 1
        offset = st.st_size
    else:
        refresh_session(c, key, source, path, meta, path.parent.name, file_ts(st))
    save_cursor(c, path, st.st_size, st.st_mtime, st.st_ino, offset, seq, state)


def scan_json_file(c, source, root, path, trim, mapping, stats):
    """A JSON file is re-read whole whenever it changes; records are matched by position."""
    st = path.stat()
    cur = c.execute("SELECT * FROM cursors WHERE path=?", (str(path),)).fetchone()
    if cur and cur["size"] == st.st_size and cur["mtime"] == st.st_mtime:
        return
    key = session_key(source, root, path)
    if is_forgotten(c, key):
        return save_cursor(c, path, st.st_size, st.st_mtime, st.st_ino)
    stats["files"] += 1
    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    records = data if isinstance(data, list) else pick_records(data, mapping)
    meta, state = {}, {}
    if isinstance(data, dict):
        relation_meta(meta, data, mapping)
        meta.update({k: str(v) for k in ("cwd", "title") if (v := pick(data, mapping.get(k)))})
    c.execute("DELETE FROM events WHERE session_id=?", (key,))
    for i, obj in enumerate(records):
        if not isinstance(obj, dict):
            continue
        m, events, ts = parse_record("json", obj, state, trim, mapping)
        meta.update(m)
        if state.get("skip") or in_agent_workdir(meta.get("cwd")):
            drop_session(c, key)
            stats["skipped"] += 1
            break
        add_events(c, key, i, events, ts, meta.get("cwd"))
        stats["events"] += len(events)
    else:
        refresh_session(c, key, source, path, meta, path.parent.name, file_ts(st))
    save_cursor(c, path, st.st_size, st.st_mtime, st.st_ino)


def pick_records(data, mapping):
    records = pick(data, mapping.get("records"))
    if isinstance(records, list):
        return records
    return [data] if isinstance(data, dict) else []


def parse_command_output(out: str, mapping) -> list | None:
    out = out.strip()
    if not out:
        return []
    try:
        data = json.loads(out)
        return data if isinstance(data, list) else pick_records(data, mapping)
    except ValueError:
        pass
    lines = [loads_dict(line) for line in out.splitlines() if line.strip()]
    return lines if lines and all(x is not None for x in lines) else None


def scan_command(c, source, spec, trim, mapping, stats):
    """Run the command and add records not seen before; records are identified by id or content hash."""
    cmd = str(spec.get("command") or "").strip()
    if not cmd:
        raise ValueError("未配置 command")
    proc = subprocess.run(shlex.split(cmd), env={k: v for k, v in os.environ.items() if k != "AMH_API_KEY"}, capture_output=True, text=True, timeout=_int(spec.get("timeout_seconds"), 60, 1))
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout).strip()[-500:] or f"exit {proc.returncode}")
    stats["files"] += 1
    records = parse_command_output(proc.stdout, mapping)
    raw_output = records is None
    if raw_output:  # not JSON: keep the whole output as one event
        records = [{"__raw__": proc.stdout}]
    touched = {}
    for obj in records:
        if not isinstance(obj, dict):
            continue
        sid = "output" if raw_output else str(pick(obj, mapping.get("session")) or "output")
        key = f"{source}:{sid}"
        if is_forgotten(c, key):
            continue
        rid = str(pick(obj, "id|uuid") or hashlib.sha1(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16])
        if c.execute("SELECT 1 FROM events WHERE id LIKE ? LIMIT 1", (f"{key}:{rid}:%",)).fetchone():
            continue
        state = {}
        if raw_output:
            meta, events, ts = {}, [("message", "event", redact(clip(proc.stdout.strip(), 20000)))], now_iso()
        else:
            meta, events, ts = parse_record("command", obj, state, trim, mapping)
        if state.get("skip") or not events:
            continue
        seq = c.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM events WHERE session_id=?", (key,)).fetchone()[0]
        add_events(c, key, seq, events, ts or now_iso(), meta.get("cwd"), rid)
        stats["events"] += len(events)
        touched.setdefault(key, {}).update(meta)
    for key, meta in touched.items():
        refresh_session(c, key, source, f"command:{source}", meta, source, now_iso())


def scan_devin(c, source, path, trim, stats):
    """Devin CLI keeps sessions in SQLite (sessions + message_nodes); re-read when the file changes."""
    if not path.exists():
        return
    files = [p for p in (path, Path(f"{path}-wal")) if p.exists()]
    size, mtime = sum(p.stat().st_size for p in files), max(p.stat().st_mtime for p in files)
    cur = c.execute("SELECT * FROM cursors WHERE path=?", (str(path),)).fetchone()
    if cur and cur["size"] == size and cur["mtime"] == mtime:
        return
    stats["files"] += 1
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"sessions", "message_nodes"} <= tables:
            raise ValueError("未找到 sessions / message_nodes 表")
        for s in db.execute("SELECT * FROM sessions").fetchall():
            sk = s.keys()
            sid = str(s["id"] if "id" in sk else s["session_id"])
            key = f"{source}:{sid}"
            if is_forgotten(c, key):
                continue
            meta = {k: s[k] for k in ("title", "cwd") if k in sk and s[k]}
            relation_meta(meta, dict(s), GENERIC_MAP)
            for i, n in enumerate(db.execute("SELECT * FROM message_nodes WHERE session_id=? ORDER BY rowid", (sid,))):
                nk = n.keys()
                raw = n["chat_message"] if "chat_message" in nk else json.dumps(dict(n))
                o = loads_dict(raw) or {"content": raw}
                m, events, ts = parse_record("devin", o, {}, trim)
                meta.update(m)
                add_events(c, key, i, events, ts or norm_ts(n["created_at"] if "created_at" in nk else ""), meta.get("cwd"))
                stats["events"] += len(events)
            refresh_session(c, key, source, path, meta, source, norm_ts(mtime))
    finally:
        db.close()
    save_cursor(c, path, size, mtime)


def claude_project(c, project_dir: str, origin_session: str) -> str:
    """Map a ~/.claude/projects/<dir> name to the project name our Claude sessions use."""
    for sql, arg in (("SELECT project FROM sessions WHERE id LIKE ? ORDER BY updated_at DESC LIMIT 1", f"%/{origin_session}"),
                     ("SELECT project FROM sessions WHERE source_path LIKE ? ORDER BY updated_at DESC LIMIT 1", f"%/{project_dir}/%")):
        if arg.strip("%/"):
            row = c.execute(sql, (arg,)).fetchone()
            if row and row[0]:
                return row[0]
    return [p for p in project_dir.split("-") if p][-1] if project_dir.strip("-") else ""


def scan_imports(c, source, kind, root: Path, stats):
    """Keep one row per memory unit of another agent; a changed hash makes it a pending input again."""
    seen = set()
    for unit in UNIT_READERS[kind](root):
        uid = f"{source}:{unit['key']}"
        seen.add(uid)
        body = redact(clip(unit["body"], 8000))
        digest = hashlib.sha1(f"{unit['title']}\n{body}".encode()).hexdigest()
        row = c.execute("SELECT hash FROM imports WHERE id=?", (uid,)).fetchone()
        if row and row["hash"] == digest:
            c.execute("UPDATE imports SET removed_at=NULL WHERE id=?", (uid,))
            continue
        project = claude_project(c, unit["project_dir"], unit["origin_session"]) if kind == "claude-memory" else ""
        c.execute("""INSERT INTO imports(id, source, path, project, title, body, origin_session, hash, updated_at) VALUES(?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(id) DO UPDATE SET path=excluded.path, project=excluded.project, title=excluded.title, body=excluded.body,
                     origin_session=excluded.origin_session, hash=excluded.hash, updated_at=excluded.updated_at, removed_at=NULL""",
                  (uid, source, unit["path"], project, redact(unit["title"]), body, unit["origin_session"], digest,
                   norm_ts(unit["modified"]) or now_iso()))
        stats["imports"] += 1
    # Units that disappeared upstream are only marked; memories built from them stay.
    for row in c.execute("SELECT id FROM imports WHERE source=? AND removed_at IS NULL", (source,)).fetchall():
        if row["id"] not in seen:
            c.execute("UPDATE imports SET removed_at=? WHERE id=?", (now_iso(), row["id"]))


def source_files(path: Path, pattern: str):
    if path.is_file():
        return [path]
    return sorted(path.rglob(pattern)) if path.is_dir() else []


def scan_source(c, name, spec, trim, stats):
    kind = spec.get("kind", "jsonl")
    if kind not in KINDS:
        raise ValueError(f"未知 kind: {kind}")
    mapping = {**GENERIC_MAP, **{k: v for k, v in (spec.get("map") or {}).items() if v}}
    if kind == "command":
        return scan_command(c, name, spec, trim, mapping, stats)
    raw_path = str(spec.get("path") or "").strip()
    if not raw_path:
        raise ValueError("未配置 path")
    root = Path(os.path.expanduser(raw_path))
    if kind in IMPORT_KINDS:
        return scan_imports(c, name, kind, root, stats)
    if kind == "devin":
        return scan_devin(c, name, root, trim, stats)
    for p in source_files(root, "*.json" if kind == "json" else "*.jsonl"):
        try:
            if kind == "json":
                scan_json_file(c, name, root, p, trim, mapping, stats)
            else:
                scan_jsonl_file(c, name, kind, root, p, trim, mapping, stats)
        except (OSError, ValueError) as e:
            stats["errors"].append(f"{name}: {p.name}: {e}")


def source_fingerprint(spec, trim):
    """Cheap metadata check; commands must run because their output has no file clock."""
    kind = spec.get("kind", "jsonl")
    if kind == "command":
        return None
    raw = str(spec.get("path") or "").strip()
    if not raw:
        return None
    root = Path(os.path.expanduser(raw))
    if kind == "claude-memory":
        paths = sorted(p for p in root.glob("*/memory/*.md") if p.name != "MEMORY.md")
    elif kind == "codex-memory":
        paths = [root / "MEMORY.md" if root.is_dir() else root]
    elif kind == "devin":
        paths = [root, Path(str(root) + "-wal")]
    else:
        paths = source_files(root, "*.json" if kind == "json" else "*.jsonl")
    files = []
    for path in paths:
        try:
            st = path.stat()
        except FileNotFoundError:
            continue
        files.append((str(path), st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    return hashlib.sha256(json.dumps([spec, trim, files], sort_keys=True).encode()).hexdigest()


def rescope_memories(c, old: str, new: str):
    """Move a renamed project's memories to the new scope, with a version row for each (memory.py builds on store.py)."""
    now = now_iso()
    for m in c.execute("SELECT * FROM memories WHERE scope=?", (f"project:{old}",)).fetchall():
        before = dict(m)
        c.execute("UPDATE memories SET scope=?, updated_at=? WHERE id=?", (f"project:{new}", now, m["id"]))
        after = dict(c.execute("SELECT * FROM memories WHERE id=?", (m["id"],)).fetchone())
        c.execute("INSERT INTO memory_versions(memory_id, op, actor, batch_id, before, after, note, created_at) VALUES(?,?,?,?,?,?,?,?)",
                  (m["id"], "rescope", "system", None, json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False),
                   f"项目 {old} 更名为 {new}", now))


def refresh_derived(c) -> dict:
    """Re-derive project names and tag-wrapped titles of indexed sessions when the rules change.
    A project renamed as a whole carries its digests, imports, work logs and memory scopes along."""
    stats, renames = {"renamed": 0, "retitled": 0}, {}
    for s in c.execute("SELECT id, cwd, project, title FROM sessions").fetchall():
        cwd = launch_cwd(c, s["id"]) or s["cwd"]
        if cwd != s["cwd"]:
            c.execute("UPDATE sessions SET cwd=? WHERE id=?", (cwd, s["id"]))
        if cwd and (new := project_name(cwd)) != s["project"]:
            c.execute("UPDATE sessions SET project=? WHERE id=?", (new, s["id"]))
            # digests the model attributed to another project keep it
            c.execute("UPDATE digests SET project=? WHERE session_id=? AND project IS ?", (new, s["id"], s["project"]))
            renames.setdefault(s["project"], set()).add(new)
            stats["renamed"] += 1
        if str(s["title"] or "").startswith("<") and (title := session_title(c, s["id"])):
            c.execute("UPDATE sessions SET title=? WHERE id=?", (clip(" ".join(title.split()), 160), s["id"]))
            stats["retitled"] += 1
    for old, news in renames.items():
        if not old or len(news) != 1 or c.execute("SELECT 1 FROM sessions WHERE project=? UNION SELECT 1 FROM digests WHERE project=?",
                                                  (old, old)).fetchone():
            continue  # split across projects, or still in use: leave memories where they are
        new = news.pop()
        c.execute("UPDATE imports SET project=? WHERE project=?", (new, old))
        c.execute("UPDATE OR REPLACE rollups SET project=? WHERE project=?", (new, old))
        rescope_memories(c, old, new)
    return stats


def scan(reindex: bool = False) -> dict:
    """Index new content from every enabled source. reindex drops events and cursors first
    (e.g. after changing trim settings) but keeps sessions' digest progress."""
    with SCAN_LOCK:
        cfg = config()
        stats = {"sources": 0, "files": 0, "events": 0, "skipped": 0, "imports": 0, "unchanged_sources": 0, "errors": []}
        c = conn()
        _project_cache.clear()
        try:
            if reindex:
                c.execute("DELETE FROM events")
                c.execute("DELETE FROM cursors")
                c.execute("DELETE FROM source_snapshots")
            ordered = sorted(cfg["sources"].items(), key=lambda kv: kv[1].get("kind") in IMPORT_KINDS)
            for name, spec in ordered:
                if not spec.get("enabled"):
                    continue
                stats["sources"] += 1
                try:
                    fingerprint = source_fingerprint(spec, cfg["trim"])
                    previous = c.execute("SELECT fingerprint FROM source_snapshots WHERE source=?", (name,)).fetchone()
                    if not reindex and fingerprint is not None and previous and previous[0] == fingerprint:
                        intake.connect_source(c, name, spec)
                        c.commit()
                        stats["unchanged_sources"] += 1
                        continue
                    errors_before = len(stats["errors"])
                    scan_source(c, name, spec, cfg["trim"], stats)
                    if len(stats["errors"]) == errors_before:
                        intake.connect_source(c, name, spec)
                    if fingerprint is not None and len(stats["errors"]) == errors_before:
                        c.execute("INSERT OR REPLACE INTO source_snapshots VALUES(?,?)", (name, fingerprint))
                except Exception as e:
                    stats["errors"].append(f"{name}: {e}")
                c.commit()
            if reindex:
                c.execute("DELETE FROM sessions WHERE id NOT IN (SELECT DISTINCT session_id FROM events)")
            stats.update(refresh_derived(c))
            c.commit()
        finally:
            c.close()
        stats["unchanged"] = stats["sources"] == stats["unchanged_sources"] and not stats["errors"]
        return stats
