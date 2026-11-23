"""Short, structured digest listings for recent-work consumers. No model calls."""
from datetime import datetime, timedelta, timezone
import re

import paseo_sessions


def timestamp(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def bounded_int(value, name, maximum):
    if not re.fullmatch(r"[0-9]+", str(value)) or not 1 <= int(value) <= maximum:
        raise ValueError(f"{name} 必须是 1–{maximum} 的整数")
    return int(value)


def sections(body):
    fields = {"goals": [], "results": [], "open_items": [], "notes": []}
    current = "notes"
    for line in (body or "").splitlines():
        match = re.match(r"^\s*(?:[-*]\s*)?(目标|结果|遗留)\s*[:：]\s*(.*)$", line)
        if match:
            current = {"目标": "goals", "结果": "results", "遗留": "open_items"}[match[1]]
            line = match[2]
        elif re.match(r"^\s*(?:[-*]\s*)?[^：:\s]{1,12}\s*[:：]", line):
            current = "notes"
        if line.strip():
            fields[current].append(line.strip())
    return {key: "\n".join(lines) for key, lines in fields.items()}


def shorten(fields, budget):
    """Share the character budget fairly; short fields leave space for longer ones."""
    caps = {key: 0 for key in fields}
    while budget:
        pending = [key for key in fields if caps[key] < len(fields[key])]
        if not pending:
            break
        for key in pending[:budget]:
            caps[key] += 1
            budget -= 1
    truncated = [key for key, value in fields.items() if len(value) > caps[key]]
    return {key: (value[:max(0, caps[key] - 1)] + "…" if caps[key] else "") if key in truncated else value
            for key, value in fields.items()}, truncated


def list_work(c, days=7, project="", query="", limit=20, *, now=None):
    days = bounded_int(days, "days", 3650)
    limit = bounded_int(limit, "limit", 100)
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    project, query = str(project or "").strip(), str(query or "").strip()
    sql = """SELECT d.*, s.source, s.cwd, s.title AS session_title
             FROM digests d LEFT JOIN sessions s ON s.id=d.session_id"""
    args = []
    if project:
        sql += " WHERE d.project=?"
        args.append(project)
    matches = []
    for row in c.execute(sql, args):
        # A later digest creation date must not make old work appear recent.
        when = timestamp(row["ts_end"]) or timestamp(row["ts_start"]) or timestamp(row["created_at"])
        if when is None or not cutoff <= when <= now:
            continue
        text = " ".join(str(row[key] or "") for key in ("body", "session_title", "project")).casefold()
        if not all(word in text for word in query.casefold().split()):
            continue
        matches.append((when, row))
    matches.sort(key=lambda pair: (pair[0], pair[1]["id"]), reverse=True)
    agents = paseo_sessions.agent_records() if matches else {}
    items = []
    for when, row in matches[:limit]:
        records = agents.get(paseo_sessions.session_key(row["source"] or "", row["session_id"]), [])
        fields = {"session_title": " ".join((row["session_title"] or "").split()), **sections(row["body"])}
        for i, record in enumerate(records):
            for key in ("title", "status"):
                fields[f"paseo_agents.{i}.{key}"] = record[key]
        content, truncated_fields = shorten(fields, 280)
        linked = []
        for i, record in enumerate(records):
            meta = {key: content.pop(f"paseo_agents.{i}.{key}") for key in ("title", "status")}
            linked.append({**record, **meta})
        items.append({"id": f"s{row['id']}", "time": when.isoformat().replace("+00:00", "Z"),
                      "provider": row["source"] or row["session_id"].partition(":")[0],
                      "project": row["project"] or "", "cwd": row["cwd"] or "",
                      "session_id": row["session_id"], "paseo_agents": linked, **content,
                      "truncated": bool(truncated_fields),
                      "truncated_fields": truncated_fields})
    return {"items": items, "days": days, "since": cutoff.isoformat().replace("+00:00", "Z"),
            "until": now.isoformat().replace("+00:00", "Z"), "project": project, "query": query,
            "limit": limit, "has_more": len(matches) > limit}
