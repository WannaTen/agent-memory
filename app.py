#!/usr/bin/env python3
"""Agent Memory Hub: local web UI and API over the session index and memory store."""
from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import memory as mem
import model_setup
import diagnose
import digest_queue as queue
import intake
import forget
import pipeline
import onboarding
import recall
import recent_work
import remember
from model_api import target as model_target
from store import ROOT, config, conn, instruction_docs, scan, update_config

WEB = ROOT / "web" / "index.html"

# Read once. Do not pass the admin credential to model or source subprocesses.
TOKEN = os.environ.pop("AMH_TOKEN", "")


def local_forwarder(value, routes=Path("/proc/net/route")):
    """Only the loopback-published Compose template opts into gateway detection."""
    if value != "docker-gateway":
        return ipaddress.ip_address(value) if value else None
    try:
        gateways = set()
        for line in routes.read_text().splitlines()[1:]:
            cols = line.split()
            if len(cols) >= 8 and cols[1] == cols[7] == "00000000" and int(cols[3], 16) & 3 == 3:
                addr = ipaddress.IPv4Address(int.from_bytes(bytes.fromhex(cols[2]), sys.byteorder))
                if not addr.is_unspecified:
                    gateways.add(addr)
        if len(gateways) == 1:
            return gateways.pop()
    except (OSError, ValueError):
        pass
    print("Cannot determine a unique Docker gateway. Only loopback is trusted.", file=sys.stderr)
    return None


LOCAL_FORWARDER = local_forwarder(os.getenv("AMH_LOCAL_FORWARDER", "").strip())
EXTRA_HOSTS = {h.strip().lower() for h in os.getenv("AMH_ALLOWED_HOSTS", "").split(",") if h.strip()}
OWN_HOSTS = {"localhost", socket.gethostname().lower(), socket.gethostname().lower().split(".")[0] + ".local"}


def listed_host(name: str) -> bool:
    return name in EXTRA_HOSTS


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
            "inputs": len(pipeline.pending_inputs(c, cfg)),
            "imports": one("SELECT COUNT(*) FROM imports WHERE removed_at IS NULL"),
            "proposals": one("SELECT COUNT(*) FROM proposals WHERE status='pending'"),
            "memories": {r[0]: r[1] for r in c.execute("SELECT status, COUNT(*) FROM memories GROUP BY status")},
        },
        "latest": one("SELECT MAX(updated_at) FROM sessions"),
        "version": "0.2.1",
        "model_setup": {
            **model_setup.options(cfg),
            "memory": model_setup.describe(cfg["memory_agent_command"]),
            "digest": model_setup.describe(cfg["digest_agent_command"]),
        },
        "job": dict(pipeline.JOB),
        "digest_queue": queue.snapshot(c),
        "batches": [dict(r) for r in c.execute("SELECT id, kind, trigger, started_at, finished_at, status, stats, error FROM batches ORDER BY id DESC LIMIT 8")],
        "digests": [dict(r) for r in c.execute("""SELECT d.id, d.session_id, d.project, d.body, d.ts_end, s.title FROM digests d
                                                  LEFT JOIN sessions s ON s.id=d.session_id ORDER BY d.id DESC LIMIT 5""")],
        "config": cfg,
        "api_base_set": bool(os.getenv("AMH_API_BASE")),
        "default_prompts": {stage: getattr(pipeline, stage.upper() + "_PROMPT")
                            for stage in ("digest", "consolidate", "review", "compact", "rollup")},
    }


def sessions(c, q: str, limit: int):
    sql, args = intake.SESSION_SQL, []
    if q:
        sql += " WHERE s.source LIKE ? OR s.project LIKE ? OR s.title LIKE ? OR s.cwd LIKE ?"
        args = [f"%{q}%"] * 4
    rows = c.execute(sql + " ORDER BY s.updated_at DESC LIMIT ?", args + [limit])
    output = []
    for session in intake.plan(c, config(), rows=rows):
        if session["decision"] == "done" and not c.execute(
                "SELECT 1 FROM digests WHERE session_id=? LIMIT 1", (session["id"],)).fetchone():
            session["decision"] = "skipped"
        for field in ("source_identity", "ranges", "covered"):
            session.pop(field, None)
        output.append(session)
    return output


def session_detail(c, sid: str):
    return {
        "events": [dict(r) for r in c.execute("SELECT seq, sub, ts, role, kind, body FROM events WHERE session_id=? ORDER BY seq, sub", (sid,))],
        "digests": [dict(r) for r in c.execute("SELECT * FROM digests WHERE session_id=? ORDER BY from_seq", (sid,))],
    }


def remember_request(body):
    out = with_conn(lambda c: remember.submit(c, config(), body), commit=True)
    remember.start()
    return out


def proposals(c):
    return [dict(r) for r in c.execute("""SELECT p.*, m.title, m.content, m.scope FROM proposals p JOIN memories m ON m.id=p.memory_id
                                          WHERE p.status='pending' ORDER BY p.id""")]


def history_preview(c, body):
    cfg = config()
    patch = {k: v for k, v in body.items() if k in ("history_mode", "history_projects", "summarize_since_days")}
    if "summarize_since_days" in patch:
        patch["summarize_since_days"] = int(patch["summarize_since_days"])
    cfg.update(patch)
    cfg.update(intake.history_settings(cfg))
    if cfg["history_mode"] == "recent" and cfg["summarize_since_days"] <= 0:
        raise ValueError("请选择有效天数")
    return intake.preview(c, cfg)


def edit_settings(fn):
    # Avoid a configuration change racing a model call, or a re-index destroying its inputs.
    if not pipeline.JOB_LOCK.acquire(blocking=False):
        raise ValueError("记忆更新中，请在本批结束后再修改处理范围")
    try:
        return fn()
    finally:
        pipeline.JOB_LOCK.release()


def launch(trigger):
    if trigger not in ("manual", "resume", "retry"):
        raise ValueError("无效的摘要操作")
    if pipeline.JOB_LOCK.locked():
        return {"started": False, "reason": "running"}
    cfg = config()
    if cfg["history_mode"] == "index":
        return {"started": False, "reason": "index"}
    if not model_target(cfg):
        return {"started": False, "reason": "model"}
    run = with_conn(queue.state)
    if run.get("state") == "paused" and trigger != "resume":
        return {"started": False, "reason": "paused"}
    if not pipeline.has_pending_work(cfg, trigger):
        return {"started": False, "reason": "unchanged"}
    return {"started": pipeline.start_pipeline(trigger)}


def configure(body):
    previous = config()
    new = update_config(body)
    if queue.policy_id(previous) != queue.policy_id(new):
        with_conn(queue.reset, commit=True)
    return new


def override(c, body):
    result = intake.set_action(c, body.get("id"), body.get("action"))
    queue.reset(c)
    return result


class Handler(BaseHTTPRequestHandler):
    def reply(self, data, status_code=200, ctype="application/json"):
        b = json.dumps(data, ensure_ascii=False).encode() if ctype == "application/json" else data
        self.send_response(status_code)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def local_request(self):
        peer = ipaddress.ip_address(self.client_address[0])
        if not peer.is_loopback and peer != LOCAL_FORWARDER:
            return False
        if any(k.lower() == "forwarded" or k.lower().startswith("x-forwarded-") for k in self.headers):
            return False
        try:
            host = urlsplit("//" + self.headers.get("Host", "")).hostname
            return host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def authorized(self):
        if not TOKEN:
            # Keep local hooks working even in a container bound to all interfaces.
            if self.local_request():
                return True
            if self.path == "/" and "text/html" in self.headers.get("Accept", ""):
                self.reply(b"<!doctype html><meta charset=utf-8><title>Agent Memory Hub</title>"
                           b"<h1>Local access only</h1><p>For Docker, use the bundled compose.yaml "
                           b"and open http://127.0.0.1:8765 on the host. "
                           b"For remote access, configure HTTPS and AMH_TOKEN. See docs/deploy.md.</p>",
                           403, "text/html")
            else:
                self.reply({"error": "Remote access requires AMH_TOKEN"}, 403)
            return False
        expected = b"Basic " + base64.b64encode(("amh:" + TOKEN).encode())
        if hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected):
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Agent Memory Hub", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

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
        if origin is not None and urlsplit(origin).netloc != host:
            return f"cross-origin request from {origin!r} refused"
        return None

    def body(self) -> dict:
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        return data if isinstance(data, dict) else {}

    def do_GET(self):
        if not self.authorized():
            return
        if reason := self.refused(write=False):
            return self.reply({"error": reason}, 403)
        url = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        routes = {
            "/api/recent-work": lambda: with_conn(lambda c: recent_work.list_work(
                c, q.get("days", "7"), q.get("project", ""), q.get("q", ""), q.get("limit", "20"))),
            "/api/status": lambda: with_conn(status),
            "/api/model/options": lambda: model_setup.options(config()),
            "/api/memory/progress": lambda: with_conn(lambda c: {"job": dict(pipeline.JOB), "digest_queue": queue.snapshot(c)}),
            "/api/sessions": lambda: with_conn(lambda c: sessions(c, q.get("q", "").strip(), min(500, int(q.get("limit") or 100)))),
            "/api/session": lambda: with_conn(lambda c: session_detail(c, q.get("id", ""))),
            "/api/memories": lambda: with_conn(lambda c: mem.list_memories(c, config(), q.get("status", "active"), q.get("q", "").strip(),
                                                                           q.get("scope", "").strip(), kind=q.get("kind", "").strip())),
            "/api/memory": lambda: with_conn(lambda c: mem.memory_detail(c, config(), q.get("id", ""))),
            "/api/proposals": lambda: with_conn(proposals),
            "/api/rollups": lambda: with_conn(lambda c: [dict(r) for r in c.execute("SELECT * FROM rollups ORDER BY period_start DESC LIMIT 100")]),
            "/api/config": lambda: config(),
            "/api/agent-memory": lambda: with_conn(agent_memory),
            "/api/remember/status": lambda: with_conn(lambda c: remember.status(c, q.get("id") or 0)),
            "/api/recall/activity": lambda: with_conn(recall.hook_activity),
            "/api/recalls": lambda: with_conn(lambda c: {"calls": recall.recent(c, min(500, int(q.get("limit") or 100))),
                                                         "projects": recall.projects(c), "amh": str(ROOT / "amh.py")}),
        }
        if url.path == "/":
            return self.reply(WEB.read_bytes(), ctype="text/html")
        if url.path in ("/workflow.js", "/workflow.css"):
            mime = "text/javascript" if url.path.endswith(".js") else "text/css"
            return self.reply((WEB.parent / url.path[1:]).read_bytes(), ctype=mime)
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
        if not self.authorized():
            return
        if reason := self.refused(write=True):
            return self.reply({"error": reason}, 403)
        # Explicit opt-in for authenticated Docker desktop port publishing.
        desktop = (TOKEN and os.getenv("AMH_DESKTOP") == "1"
                   and self.headers.get("Host", "").split(":")[0] in ("localhost", "127.0.0.1")
                   and not any(k.lower().startswith(("forwarded", "x-forwarded-")) for k in self.headers))
        if self.path in ("/api/config", "/api/model/setup", "/api/model/test", "/api/demo",
                         "/api/session/action", "/api/history/preview") and not (self.local_request() or desktop):
            return self.reply({"error": "Edit configuration on the Hub via localhost"}, 403)
        body = self.body()
        routes = {
            "/api/model/setup": lambda: edit_settings(
                lambda: model_setup.options(configure(model_setup.settings(config(), body)))),
            "/api/model/test": lambda: onboarding.try_model(config()),
            "/api/demo": lambda: onboarding.try_model(config(), demo=True),
            "/api/run": lambda: scan(),
            "/api/reindex": lambda: edit_settings(lambda: scan(reindex=True)),
            "/api/redigest": lambda: edit_settings(lambda: with_conn(lambda c: pipeline.redigest(c, config()), commit=True)),
            "/api/config": lambda: edit_settings(lambda: configure(body)),
            "/api/history/preview": lambda: with_conn(lambda c: history_preview(c, body)),
            "/api/session/action": lambda: edit_settings(lambda: with_conn(lambda c: override(c, body), commit=True)),
            "/api/memory/run": lambda: launch(body.get("mode", "manual")),
            "/api/memory/pause": lambda: with_conn(queue.request_pause),
            "/api/memory/action": lambda: with_conn(lambda c: mem.user_action(c, body.get("id"), body.get("action"), body.get("title"),
                                                                              body.get("content")) or {"ok": True}, commit=True),
            "/api/memory/forget-deleted": lambda: with_conn(lambda c: mem.forget_deleted(c, str(body.get("id") or "")) or {"ok": True}, commit=True),
            "/api/proposal": lambda: with_conn(lambda c: mem.resolve_proposal(c, body.get("id"), bool(body.get("accept"))) or {"ok": True},
                                               commit=True),
            "/api/remember": lambda: remember_request(body),
            "/api/forget": lambda: with_conn(lambda c: forget.forget(c, config(), body), commit=True),
            "/api/trace": lambda: with_conn(lambda c: {"text": diagnose.trace(c, config(), str(body.get("query") or ""))}),
            "/api/recall": lambda: with_conn(lambda c: recall.call(c, config(), body), commit=True),
            "/api/session/delete": lambda: edit_settings(lambda: with_conn(lambda c: {"ok": True, **mem.delete_session(c, str(body.get("id") or ""))}, commit=True)),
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
            if cfg["auto_memory"] and model_target(cfg) and pipeline.has_pending_work(cfg, "auto"):
                pipeline.run_pipeline("auto")
            else:
                pipeline.lifecycle()
        except Exception as e:
            print(f"scan failed: {e}", file=sys.stderr)
        time.sleep(config()["scan_interval_minutes"] * 60)


if __name__ == "__main__":
    with_conn(queue.recover)
    threading.Thread(target=scan_loop, daemon=True).start()
    host, port = os.getenv("HOST", "127.0.0.1"), int(os.getenv("PORT", "8765"))
    if not TOKEN and host not in ("127.0.0.1", "localhost"):
        print("AMH_TOKEN unset: local access only. Do not proxy this listener.", file=sys.stderr)
    print(f"Agent Memory Hub: http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
