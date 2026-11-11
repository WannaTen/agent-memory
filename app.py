#!/usr/bin/env python3
"""Agent Memory Hub: local web UI and API over the session index and memory store."""
from __future__ import annotations

import ipaddress
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import memory as mem
import diagnose
import pipeline
import recall
import replay
from store import ROOT, config, conn, instruction_docs, scan, update_config

WEB = ROOT / "web" / "index.html"

# Extra host names the UI may be reached by, e.g. "mac-mini.local,.ts.net" (a leading dot matches subdomains).
EXTRA_HOSTS = {h.strip().lower() for h in os.getenv("AMH_ALLOWED_HOSTS", "").split(",") if h.strip()}
OWN_HOSTS = {"localhost", socket.gethostname().lower(), socket.gethostname().lower().split(".")[0] + ".local"}


def listed_host(name: str) -> bool:
    return name in EXTRA_HOSTS or any(h.startswith(".") and name.endswith(h) for h in EXTRA_HOSTS)


def allowed_host(name: str) -> bool:
    """Accept IP literals, this machine's own names and configured names, so a web page that
    rebinds its own domain to this server (DNS rebinding) is refused."""
    name = name.lower().rstrip(".")
    if name in OWN_HOSTS or name.endswith(".localhost") or listed_host(name):
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def with_conn(fn, commit=False):
    c = conn()
    try:
        out = fn(c)
        if commit:
            c.commit()
        return out
    finally:
        c.close()


def agent_memory(c):
    """What the agents keep for themselves: their own memory files and the instruction files they read.
    Shown for reference; neither feeds consolidation."""
    imports = [dict(r) for r in c.execute("""SELECT id, source, path, project, title, body, updated_at, removed_at FROM imports
                                              ORDER BY removed_at IS NOT NULL, source, project, updated_at DESC""")]
    return {"imports": imports, "instructions": instruction_docs(c, config())}


def status(c):
    cfg = config()
    eligible, waiting = pipeline.digest_candidates(c, cfg)
    one = lambda sql: c.execute(sql).fetchone()[0]
    return {
        "counts": {
            "sessions": one("SELECT COUNT(*) FROM sessions"),
            "events": one("SELECT COUNT(*) FROM events"),
            "digests": one("SELECT COUNT(*) FROM digests"),
            "to_digest": len(eligible),
            "in_progress": waiting,
            "inputs": len(pipeline.pending_inputs(c)),
            "imports": one("SELECT COUNT(*) FROM imports WHERE removed_at IS NULL"),
            "proposals": one("SELECT COUNT(*) FROM proposals WHERE status='pending'"),
            "memories": {r[0]: r[1] for r in c.execute("SELECT status, COUNT(*) FROM memories GROUP BY status")},
        },
        "latest": one("SELECT MAX(updated_at) FROM sessions"),
        "job": pipeline.JOB,
        "batches": [dict(r) for r in c.execute("SELECT id, kind, trigger, started_at, finished_at, status, stats, error FROM batches ORDER BY id DESC LIMIT 8")],
        "digests": [dict(r) for r in c.execute("""SELECT d.id, d.session_id, d.project, d.body, d.ts_end, s.title FROM digests d
                                                  LEFT JOIN sessions s ON s.id=d.session_id ORDER BY d.id DESC LIMIT 5""")],
        "config": cfg,
        "default_prompts": {stage: getattr(pipeline, stage.upper() + "_PROMPT")
                            for stage in ("digest", "consolidate", "review", "compact", "rollup")},
    }


def sessions(c, q: str, limit: int):
    sql, args = "SELECT * FROM sessions", []
    if q:
        sql += " WHERE source LIKE ? OR project LIKE ? OR title LIKE ? OR cwd LIKE ?"
        args = [f"%{q}%"] * 4
    return [dict(r) for r in c.execute(sql + " ORDER BY updated_at DESC LIMIT ?", args + [limit])]


def session_detail(c, sid: str):
    return {
        "events": [dict(r) for r in c.execute("SELECT seq, sub, ts, role, kind, body FROM events WHERE session_id=? ORDER BY seq, sub", (sid,))],
        "digests": [dict(r) for r in c.execute("SELECT * FROM digests WHERE session_id=? ORDER BY from_seq", (sid,))],
    }


def cases(c, body):
    action = body.get("action")
    if action == "add":
        case = replay.add_case(c, body.get("statement"), body.get("expect"), body.get("kinds") or [], str(body.get("note") or ""))
        return {"text": "已添加 " + replay.describe(case)}
    if action == "remove":
        return {"text": replay.remove_case(c, body.get("id"))}
    return {"text": replay.list_cases(c)}


def run_replay(c, body):
    run = replay.run_replay(c, config(), body.get("cases") or None, body.get("instructions"))
    c.commit()
    return {"text": replay.report(c, run), **run}


def proposals(c):
    return [dict(r) for r in c.execute("""SELECT p.*, m.title, m.content, m.scope FROM proposals p JOIN memories m ON m.id=p.memory_id
                                          WHERE p.status='pending' ORDER BY p.id""")]


class Handler(BaseHTTPRequestHandler):
    def reply(self, data, status_code=200, ctype="application/json"):
        b = json.dumps(data, ensure_ascii=False).encode() if ctype == "application/json" else data
        self.send_response(status_code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def refused(self, write: bool) -> str | None:
        """Why a request from a browser page on another site must be refused, if it must.

        Writes need a JSON body (cross-site JSON posts require a CORS preflight, which this
        server never grants) and, when the browser sends an Origin, the same origin as the UI.
        """
        host = self.headers.get("Host", "")
        if not allowed_host(urlsplit("//" + host).hostname or ""):
            return f"host {host!r} not allowed; add it to AMH_ALLOWED_HOSTS"
        if not write:
            return None
        if self.headers.get_content_type() != "application/json":
            return "expected application/json"
        origin = self.headers.get("Origin")
        if origin is not None and urlsplit(origin).netloc != host and not listed_host(urlsplit(origin).hostname or ""):
            return f"cross-origin request from {origin!r} refused"
        return None

    def body(self) -> dict:
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        return data if isinstance(data, dict) else {}

    def do_GET(self):
        if reason := self.refused(write=False):
            return self.reply({"error": reason}, 403)
        url = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        routes = {
            "/api/status": lambda: with_conn(status),
            "/api/sessions": lambda: with_conn(lambda c: sessions(c, q.get("q", "").strip(), min(500, int(q.get("limit") or 100)))),
            "/api/session": lambda: with_conn(lambda c: session_detail(c, q.get("id", ""))),
            "/api/memories": lambda: with_conn(lambda c: mem.list_memories(c, config(), q.get("status", "active"), q.get("q", "").strip(),
                                                                           q.get("scope", "").strip(), kind=q.get("kind", "").strip())),
            "/api/memory": lambda: with_conn(lambda c: mem.memory_detail(c, config(), q.get("id", ""))),
            "/api/proposals": lambda: with_conn(proposals),
            "/api/rollups": lambda: with_conn(lambda c: [dict(r) for r in c.execute("SELECT * FROM rollups ORDER BY period_start DESC LIMIT 100")]),
            "/api/config": lambda: config(),
            "/api/agent-memory": lambda: with_conn(agent_memory),
            "/api/recalls": lambda: with_conn(lambda c: {"calls": recall.recent(c, min(500, int(q.get("limit") or 100))),
                                                         "projects": recall.projects(c), "amh": str(ROOT / "amh.py")}),
        }
        if url.path == "/":
            return self.reply(WEB.read_bytes(), ctype="text/html")
        if url.path == "/api/memories/export":
            return self.reply(with_conn(lambda c: mem.export_markdown(c, q.get("scope", "").strip())).encode(), ctype="text/markdown")
        if url.path in routes:
            return self.call(routes[url.path])
        return self.reply({"error": "not found"}, 404)

    def call(self, route):
        try:
            return self.reply(route())
        except (KeyError, ValueError) as e:
            return self.reply({"ok": False, "error": f"{type(e).__name__}: {e}"}, 400)

    def do_POST(self):
        if reason := self.refused(write=True):
            return self.reply({"error": reason}, 403)
        body = self.body()
        routes = {
            "/api/run": lambda: scan(),
            "/api/reindex": lambda: scan(reindex=True),
            "/api/redigest": lambda: with_conn(lambda c: {"ok": False, "error": "记忆流水线正在运行"} if pipeline.JOB["running"]
                                               else pipeline.redigest(c, config()), commit=True),
            "/api/config": lambda: update_config(body),
            "/api/memory/run": lambda: ({"started": False, "reason": "running"} if pipeline.JOB["running"] else
                                        {"started": pipeline.start_pipeline("manual")} if pipeline.has_pending_work() else
                                        {"started": False, "reason": "unchanged"}),
            "/api/memory/action": lambda: with_conn(lambda c: mem.user_action(c, body.get("id"), body.get("action"), body.get("title"),
                                                                              body.get("content")) or {"ok": True}, commit=True),
            "/api/memory/forget-deleted": lambda: with_conn(lambda c: mem.forget_deleted(c, str(body.get("id") or "")) or {"ok": True}, commit=True),
            "/api/proposal": lambda: with_conn(lambda c: mem.resolve_proposal(c, body.get("id"), bool(body.get("accept"))) or {"ok": True},
                                               commit=True),
            "/api/cases": lambda: with_conn(lambda c: cases(c, body), commit=True),
            "/api/replay": lambda: with_conn(lambda c: run_replay(c, body)),
            "/api/trace": lambda: with_conn(lambda c: {"text": diagnose.trace(c, config(), str(body.get("query") or ""))}),
            "/api/recall": lambda: with_conn(lambda c: recall.call(c, config(), body), commit=True),
            "/api/session/delete": lambda: with_conn(lambda c: {"ok": True, **mem.delete_session(c, str(body.get("id") or ""))}, commit=True),
        }
        if self.path in routes:
            return self.call(routes[self.path])
        return self.reply({"error": "not found"}, 404)

    def log_message(self, *args):
        pass


def scan_loop():
    """Index sources, then either run the memory pipeline (auto_memory) or just the lifecycle."""
    while True:
        try:
            scan()
            cfg = config()
            if cfg["auto_memory"] and cfg["memory_agent_command"].strip() and pipeline.has_pending_work(cfg, "auto"):
                pipeline.run_pipeline("auto")
            else:
                pipeline.lifecycle()
        except Exception as e:
            print(f"scan failed: {e}", file=sys.stderr)
        time.sleep(config()["scan_interval_minutes"] * 60)


if __name__ == "__main__":
    conn().close()
    threading.Thread(target=scan_loop, daemon=True).start()
    host, port = os.getenv("HOST", "127.0.0.1"), int(os.getenv("PORT", "8765"))
    print(f"Agent Memory Hub: http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
