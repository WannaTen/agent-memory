"""Read memories that other agents keep for themselves, as inputs for consolidation.

Each unit is {"key", "path", "title", "body", "project_dir", "origin_session", "modified"}.
"""
from __future__ import annotations

import re
from pathlib import Path

FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.S)


def frontmatter(text: str) -> tuple[dict, str]:
    """Parse the flat key: value lines of a front matter block (nested keys are flattened)."""
    m = FRONTMATTER.match(text)
    if not m:
        return {}, text
    meta = {}
    for line in m.group(1).splitlines():
        k, sep, v = line.strip().partition(":")
        if sep and v.strip():
            meta[k.strip()] = v.strip().strip("\"'")
    return meta, text[m.end():]


def claude_memory_units(root: Path):
    """Claude Code auto memory: ~/.claude/projects/<project>/memory/<topic>.md; MEMORY.md is only an index."""
    for path in sorted(root.glob("*/memory/*.md")):
        if path.name == "MEMORY.md":
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta, body = frontmatter(text)
        project_dir = path.parent.parent.name
        yield {
            "key": f"{project_dir}/{path.stem}",
            "path": str(path),
            "title": meta.get("description") or meta.get("name") or path.stem,
            "body": body.strip(),
            "project_dir": project_dir,
            "origin_session": meta.get("originSessionId", ""),
            "modified": meta.get("modified", ""),
        }


def codex_memory_units(root: Path):
    """Codex memories: the merged ~/.codex/memories/MEMORY.md, one unit per heading.

    Per-session rollout summaries are skipped; they repeat what our own session digests cover.
    """
    path = root / "MEMORY.md" if root.is_dir() else root
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    _, text = frontmatter(text)
    sections, title, lines = [], "MEMORY", []
    for line in text.splitlines():
        if re.match(r"#{1,2} ", line):
            if "\n".join(lines).strip():
                sections.append((title, "\n".join(lines).strip()))
            title, lines = line.lstrip("#").strip(), []
        else:
            lines.append(line)
    if "\n".join(lines).strip():
        sections.append((title, "\n".join(lines).strip()))
    seen = {}
    for title, body in sections:
        n = seen[title] = seen.get(title, 0) + 1
        yield {
            "key": title if n == 1 else f"{title} ({n})",
            "path": str(path),
            "title": title,
            "body": body,
            "project_dir": "",
            "origin_session": "",
            "modified": "",
        }


UNIT_READERS = {"claude-memory": claude_memory_units, "codex-memory": codex_memory_units}
