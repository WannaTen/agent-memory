"""Run the configured code agent on a prompt and parse the JSON it returns."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess

from adapters import clip
from store import AGENT_WORKDIR


def parse_agent_output(out: str) -> dict:
    out = out.strip()
    try:
        obj = json.loads(out)
    except ValueError:
        obj = None
    if isinstance(obj, dict) and "result" in obj and obj.get("type") == "result":  # `claude -p --output-format json` envelope
        if obj.get("is_error"):
            raise RuntimeError(str(obj["result"])[:2000])
        return parse_agent_output(str(obj["result"]))
    if isinstance(obj, dict):
        return obj
    candidates = re.findall(r"```(?:json)?\s*(.*?)```", out, re.S)
    start, end = out.find("{"), out.rfind("}")
    if 0 <= start < end:
        candidates.append(out[start:end + 1])
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    raise ValueError("code agent 没有返回可解析的 JSON：" + clip(out, 300))


def run_agent(command: str, prompt: str, timeout: int) -> dict:
    """Send prompt on stdin. The agent runs in AGENT_WORKDIR so its own sessions are not indexed."""
    if not command.strip():
        raise ValueError("请先在 Settings 配置 code agent command")
    AGENT_WORKDIR.mkdir(parents=True, exist_ok=True)
    # AMH_RECALL=off: the agents' memory hooks (amh.py) inject nothing into the memory pipeline's own calls.
    proc = subprocess.run(shlex.split(command), input=prompt, text=True, capture_output=True, timeout=timeout, cwd=AGENT_WORKDIR,
                          env={**os.environ, "AMH_RECALL": "off"})
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout).strip()[-2000:] or f"exit {proc.returncode}")
    return parse_agent_output(proc.stdout)
