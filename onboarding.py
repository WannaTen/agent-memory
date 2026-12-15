"""Run the real pipeline on synthetic sessions in a disposable child process."""
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

if __name__ == "__main__":
    # A direct invocation must never write into an existing store.
    _sandbox = tempfile.TemporaryDirectory(prefix="amh-demo-")
    os.environ["AMH_DATA"] = _sandbox.name

from agent import run_agent
from model_api import target

_lock = threading.Lock()


def try_model(cfg, demo=False):
    memory = target(cfg)
    if not memory:
        raise ValueError("请先配置并保存模型 / Save a model first")
    if not _lock.acquire(blocking=False):
        raise ValueError("测试正在运行 / Test already running")
    stage = "临时示例 / Demo"
    try:
        if not demo:
            digest = target(cfg, digest=True)
            checks = [(memory, "长期记忆模型 / Memory model")]
            if digest != memory:
                checks.append((digest, "会话摘要模型 / Digest model"))
            for model, stage in checks:
                result = run_agent(model, 'Return only the JSON object {"ok":true}', 30)
                if result.get("ok") is not True:
                    raise ValueError("模型未返回指定 JSON / Unexpected model response")
            return {"ok": True}
        fields = ("model_provider", "api_model", "digest_api_model", "memory_agent_command", "digest_agent_command")
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve())],
                              env={**os.environ, "AMH_RECALL": "off"},
                              input=json.dumps({k: cfg[k] for k in fields}), text=True,
                              capture_output=True, timeout=150)
        if proc.returncode:
            raise RuntimeError("Demo failed")
        return json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError):
        # The original exception can include process output or provider credentials.
        hint = ("请核对 AMH_API_BASE、密钥和模型名 / Check endpoint, key and model ID"
                if cfg.get("model_provider") == "api"
                else "请核对 Hub 端命令、登录状态和模型名 / Check the Hub CLI, sign-in and model ID")
        raise ValueError(f"{stage} · 测试失败 / Test failed · {hint}") from None
    finally:
        _lock.release()


def preview(settings):
    import pipeline
    import recall
    import store

    store.save_config({**settings, "history_mode": "all", "sources": {"demo": {"kind": "jsonl", "enabled": True,
                                  "path": str(store.ROOT / "examples/sessions")}},
                       "pipeline": {"digest_idle_minutes": 0}, "summarize_since_days": 0,
                       "memory_agent_timeout_seconds": 60})
    cfg = store.config()
    scan = store.scan()
    if scan["errors"] or not scan["events"]:
        raise ValueError("Demo input unavailable")
    pipeline.digest_step(cfg, "manual")
    pipeline.consolidate_step(cfg, "manual")
    c = store.conn()
    try:
        row = c.execute("SELECT title FROM memories WHERE status='active' ORDER BY id LIMIT 1").fetchone()
        text, ids = recall.search(c, cfg, row[0], layers=("memories",)) if row else ("", [])
        return {"events": scan["events"], "digests": c.execute("SELECT COUNT(*) FROM digests").fetchone()[0],
                "query": row[0] if row else "", "text": text, "ids": ids}
    finally:
        c.close()


if __name__ == "__main__":
    print(json.dumps(preview(json.load(sys.stdin))))
