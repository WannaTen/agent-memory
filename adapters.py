"""Source adapters: map each agent's raw records to unified, trimmed events.

An adapter turns one raw record into (meta, events). meta may carry cwd / title; each
event is (kind, role, body) with kind in message / tool_call / tool_error.

Trimming happens here, before anything is stored, because parts of an agent session are
noise for memory purposes:
- tool outputs, reasoning/thinking, injected instructions and bookkeeping records are dropped;
- tool calls shrink to a one-line stub such as "Bash: npm test";
- failed tool results are kept briefly, since they often explain environment problems;
- long messages are clipped.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

# Put at the start of the memory agent's prompt so its own sessions are recognised and skipped.
MEMORY_AGENT_MARK = "[agent-memory-hub:summarize]"

TRIM_DEFAULT = {"message_chars": 4000, "tool_call_chars": 160, "tool_error_chars": 300}

# Field paths for generic sources; "a|b.c" means: try a, then b.c.
GENERIC_MAP = {
    "session": "session_id|sessionId|thread_id|conversation_id",
    "ts": "timestamp|created_at|createdAt|time",
    "role": "role|message.role|type",
    "content": "content|text|message.content|message.text",
    "cwd": "cwd|working_directory|project_path",
    "title": "title|summary",
    "records": "messages|events|items",
    "parent": "parent_session_id|parentSessionId|parent_thread_id|parentThreadId",
    "relation": "session_type|sessionType|agent_type",
}

ROLE_ALIASES = {"human": "user", "ai": "assistant", "model": "assistant", "bot": "assistant"}

# User-role text that the agent injected rather than the person typed.
INJECTED_PREFIXES = (
    "<local-command-caveat>", "<local-command-stdout>", "<local-command-stderr>",
    "<command-name>", "<command-message>", "Caveat: The messages below were generated",
    "This session is being continued from a previous conversation",
    "# AGENTS.md instructions", "<environment_context>", "<user_instructions>",
    "<permissions instructions>", "<turn_aborted>",
)
# system-reminder also wraps what agent-memory-hub itself injects (recall.py); indexing it would let memories confirm themselves.
INJECTED_BLOCKS = re.compile(r"<(system-reminder|environment_context)>.*?</\1>", re.S)

# Arguments that best describe a tool call, in order of preference.
TOOL_ARG_KEYS = ("command", "cmd", "file_path", "path", "pattern", "url", "query", "description", "prompt", "skill")

SECRET_PATTERNS = [
    (re.compile(r"""(?i)(["']?\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|token|password|passwd|secret|client[_-]?secret)\b["']?\s*[:=]\s*["']?)[^\s"',;}]+"""), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [REDACTED]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})"), "[REDACTED]"),
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def norm_ts(x) -> str:
    """Normalise ISO strings and epoch seconds/milliseconds to one sortable UTC format."""
    if x in (None, ""):
        return ""
    s = str(x)
    try:
        if isinstance(x, (int, float)) or re.fullmatch(r"\d{10,13}(\.\d+)?", s):
            v = float(s)
            d = datetime.fromtimestamp(v / 1000 if v > 1e11 else v, timezone.utc)
        else:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError, OSError):
        return s


def redact(s: str) -> str:
    for pattern, repl in SECRET_PATTERNS:
        s = pattern.sub(repl, s)
    return s


def clip(s: str, limit: int) -> str:
    if limit <= 0:
        return ""
    return s if len(s) <= limit else s[:limit] + "…"


def pick(obj, spec: str | None):
    """Return the first non-empty value among the "|"-separated dotted paths in spec."""
    for path in (spec or "").split("|"):
        cur = obj
        for part in path.strip().split("."):
            cur = cur.get(part) if isinstance(cur, dict) and part else None
        if cur not in (None, ""):
            return cur
    return None


def flatten(x) -> str:
    if x is None:
        return ""
    if isinstance(x, str):
        return x
    if isinstance(x, list):
        return "\n".join(filter(None, (flatten(b) for b in x)))
    if isinstance(x, dict):
        return flatten(x.get("text") or x.get("content"))
    return str(x)


def message_source(body: str) -> str:
    """Some providers deliver plugin context and relays in the user role."""
    text = (body or "").lstrip()
    if text.startswith(("<paseo-system", "【定时醒来", "【醒来", "【说明更新")):
        return "automation"
    if re.match(r"【说明】\s*你是用户的常驻", text):
        return "instruction"
    if re.match(r"[（(](?:这是用户的常驻 agent|这条是[^）)]*自动发的)", text):
        return "relay"
    return "user"


def clean_user_text(s: str) -> str:
    s = INJECTED_BLOCKS.sub("", s).strip()
    return "" if s.startswith(INJECTED_PREFIXES) else s


def tool_stub(name, args, limit: int) -> str:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            pass
    if isinstance(args, dict):
        picked = [str(args[k]) for k in TOOL_ARG_KEYS if isinstance(args.get(k), (str, int, float)) and args.get(k) != ""]
        detail = " · ".join(picked[:2]) if picked else json.dumps(args, ensure_ascii=False)
    else:
        detail = flatten(args)
    detail = " ".join(detail.split())
    return clip(f"{name}: {detail}" if detail else str(name), limit)


def content_events(role: str, content, trim: dict) -> list[tuple[str, str, str]]:
    """Split one message's content (a string, or text/tool_use/tool_result/thinking blocks) into kept events."""
    if isinstance(content, (str, dict)):
        content = [content]
    if not isinstance(content, list):
        return []
    out = []
    for b in content:
        if isinstance(b, str):
            b = {"type": "text", "text": b}
        if not isinstance(b, dict):
            continue
        t = b.get("type", "text")
        if t in ("text", "input_text", "output_text"):
            s = flatten(b.get("text"))
            s = clean_user_text(s) if role == "user" else s.strip()
            if s:
                out.append(("message", role, clip(s, trim["message_chars"])))
        elif t in ("tool_use", "tool_call", "function_call"):
            if trim["tool_call_chars"] > 0:
                out.append(("tool_call", "assistant", tool_stub(b.get("name") or "tool", b.get("input", b.get("arguments")), trim["tool_call_chars"])))
        elif t == "tool_result":
            if b.get("is_error") and trim["tool_error_chars"] > 0:
                out.append(("tool_error", "tool", clip(" ".join(flatten(b.get("content")).split()), trim["tool_error_chars"])))
        # thinking, redacted_thinking, images, reasoning: dropped
    return out


def claude_record(obj, state, trim, mapping):
    meta = {"cwd": obj["cwd"]} if obj.get("cwd") else {}
    if obj.get("type") == "summary" and obj.get("summary"):
        meta["title"] = obj["summary"]
    # A message the user sent while the agent was still working is stored as a queued command.
    att = obj.get("attachment") if obj.get("type") == "attachment" else None
    if isinstance(att, dict) and att.get("type") == "queued_command" and att.get("commandMode") == "prompt" and not obj.get("isSidechain"):
        return meta, content_events("user", att.get("prompt"), trim)
    # Sidechain lines are subagent transcripts, i.e. tool internals.
    if obj.get("type") not in ("user", "assistant") or obj.get("isSidechain") or obj.get("isMeta"):
        return meta, []
    msg = obj.get("message") or {}
    return meta, content_events(msg.get("role") or obj["type"], msg.get("content"), trim)


def codex_record(obj, state, trim, mapping):
    t, p = obj.get("type"), obj.get("payload") or {}
    if t in ("session_meta", "turn_context"):
        if t == "session_meta" and isinstance(p.get("source"), dict) and "subagent" in p["source"]:
            state["skip"] = "codex subagent"
        return ({"cwd": p["cwd"]} if p.get("cwd") else {}), []
    if t == "message":  # older rollouts store items without a payload wrapper
        p = obj
    elif t != "response_item":
        return {}, []
    pt = p.get("type")
    if pt == "message" and p.get("role") in ("user", "assistant"):
        return {}, content_events(p["role"], p.get("content"), trim)
    if pt in ("function_call", "custom_tool_call", "local_shell_call") and trim["tool_call_chars"] > 0:
        args = p.get("arguments", p.get("input", p.get("action")))
        return {}, [("tool_call", "assistant", tool_stub(p.get("name") or pt, args, trim["tool_call_chars"]))]
    return {}, []  # tool outputs, reasoning, developer instructions


def droid_record(obj, state, trim, mapping):
    meta = {k: obj[k] for k in ("cwd", "title") if obj.get(k)}
    msg = obj["message"] if isinstance(obj.get("message"), dict) else obj
    role = ROLE_ALIASES.get(msg.get("role"), msg.get("role"))
    if role not in ("user", "assistant"):
        return meta, []
    return meta, content_events(role, msg.get("content"), trim)


def devin_record(obj, state, trim, mapping):
    role = ROLE_ALIASES.get(obj.get("role"), obj.get("role"))
    if role not in ("user", "assistant"):
        return {}, []
    return {}, content_events(role, obj.get("content") or obj.get("text"), trim)


def generic_record(obj, state, trim, mapping):
    meta = {k: str(v) for k in ("cwd", "title") if (v := pick(obj, mapping.get(k)))}
    role = str(pick(obj, mapping.get("role")) or "")
    role = ROLE_ALIASES.get(role, role)
    if role not in ("user", "assistant"):
        return meta, []  # tool / function / system records are dropped
    return meta, content_events(role, pick(obj, mapping.get("content")), trim)


HANDLERS = {
    "claude": claude_record, "codex": codex_record, "droid": droid_record, "devin": devin_record,
    "jsonl": generic_record, "json": generic_record, "command": generic_record,
}


def relation_meta(meta, obj, mapping):
    # Only structured session metadata can classify a whole session. A message's
    # parent UUID or a title containing "subtask" is not a parent session.
    parent = pick(obj, mapping.get("parent"))
    relation = str(pick(obj, mapping.get("relation")) or "").lower()
    if parent or obj.get("is_subagent") is True or relation in ("subagent", "subtask", "delegated"):
        meta["relation"] = "delegated"
        if parent:
            meta["parent_ref"] = clip(str(parent), 256)
    elif relation in ("automation", "scheduled", "heartbeat"):
        meta["relation"] = "automation"


def parse_record(kind: str, obj: dict, state: dict, trim: dict, mapping: dict | None = None):
    """Return (meta, events, ts) for one raw record. Events are trimmed and redacted.

    state persists across records of one session; an adapter sets state["skip"] when the
    whole session should be ignored.
    """
    mapping = mapping or GENERIC_MAP
    meta, events = HANDLERS[kind](obj, state, trim, mapping)
    if kind in ("jsonl", "json", "command", "droid", "devin", "claude"):
        relation_meta(meta, obj, mapping)
    ts = norm_ts(pick(obj, mapping.get("ts") or GENERIC_MAP["ts"]))
    out = []
    for k, role, body in events:
        if role == "user" and k == "message" and body.startswith(MEMORY_AGENT_MARK):
            state["skip"] = "memory agent prompt"
            return meta, [], ts
        out.append((k, role, redact(body)))
    return meta, out, ts
