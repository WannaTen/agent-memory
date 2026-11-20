"""Read-only, display-time links from indexed sessions to local Paseo agents."""
from __future__ import annotations

import json
import re
from pathlib import Path

from adapters import clip


def session_key(source: str, session_id: str) -> tuple[str, str]:
    provider, sep, native = session_id.partition(":")
    if not sep or provider != source:
        return "", ""
    native = native.rsplit("/", 1)[-1]
    if provider == "codex" and native.startswith("rollout-"):
        match = re.search(r"([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})$", native)
        if match:
            native = match[1]
    return provider, native


def agent_index(root: Path | None = None) -> dict[tuple[str, str], list[str]]:
    """Only inspect agents/*/*.json. Never traverse Paseo credentials or write files.

    No persistent cache: titles, archives and removals must reflect the next request.
    A missing/unreadable directory or a partially written agent is optional metadata.
    """
    root = root if root is not None else Path.home() / ".paseo" / "agents"
    out = {}
    try:
        paths = sorted(root.glob("*/*.json"))
    except OSError:
        return out
    for path in paths:
        try:
            if path.is_symlink() or path.parent.is_symlink():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        persistence = data.get("persistence")
        if not isinstance(persistence, dict):
            continue
        provider, sid, aid = persistence.get("provider"), persistence.get("sessionId"), data.get("id")
        if not all(isinstance(x, str) and x.strip() for x in (provider, sid, aid)):
            continue
        parts = ["Paseo agent " + " ".join(aid.split())]
        title = data.get("title")
        status = data.get("lastStatus") or data.get("status")
        if isinstance(title, str) and title.strip():
            parts.append("「" + clip(" ".join(title.split()), 80) + "」")
        if isinstance(status, str) and status.strip():
            parts.append("状态 " + clip(" ".join(status.split()), 40))
        if data.get("archivedAt") or data.get("archived"):
            parts.append("已归档")
        line = " · ".join(parts)
        # Paseo's Factory provider and the hub's built-in source use different names.
        provider = {"factory-droid": "droid"}.get(provider, provider)
        matches = out.setdefault((provider, sid), [])
        if line not in matches:
            matches.append(line)
    return out


def agent_lines(index, source, session_id) -> list[str]:
    return index.get(session_key(source or "", session_id), [])
