"""Run the configured model command on a prompt and parse the JSON it returns."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile

from model_api import ChatModel, complete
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
    raise ValueError("模型 没有返回可解析的 JSON：" + clip(out, 300))


def run_agent(command: str | ChatModel, prompt: str, timeout: int) -> dict:
    """Send prompt on stdin. The agent runs in AGENT_WORKDIR so its own sessions are not indexed."""
    if isinstance(command, ChatModel):
        return parse_agent_output(complete(command, prompt, timeout))
    if not command.strip():
        raise ValueError("请先在 Settings 配置 模型命令")
    AGENT_WORKDIR.mkdir(parents=True, exist_ok=True)
    # AMH_RECALL=off: the agents' memory hooks (amh.py) inject nothing into the memory pipeline's own calls.
    # Agent diagnostics can end mid-character (for example when a CLI truncates its
    # prompt echo). Decode stderr separately so it cannot hide the actual exit error
    # or discard an otherwise valid JSON answer on stdout.
    # stderr goes to a file, not a pipe: codex echoes the whole prompt there, and once a pipe is full its
    # non-blocking write fails with EAGAIN and it panics ("failed printing to stderr", os error 11).
    with tempfile.TemporaryFile() as err:
        proc = subprocess.run(shlex.split(command), input=prompt.encode("utf-8"), stdout=subprocess.PIPE, stderr=err, timeout=timeout,
                              cwd=AGENT_WORKDIR, env={**{k: v for k, v in os.environ.items() if k != "AMH_API_KEY"}, "AMH_RECALL": "off"})
        err.seek(0)
        stderr = err.read()
    if proc.returncode:
        detail = (stderr or proc.stdout).decode("utf-8", errors="replace").strip()[-2000:]
        raise RuntimeError(f"model command exit {proc.returncode}: {detail}" if detail else f"model command exit {proc.returncode}")
    try:
        out = proc.stdout.decode("utf-8")
    except UnicodeDecodeError as e:
        raise RuntimeError(f"模型 的 stdout 不是完整的 UTF-8，未接受输出：{e}") from e
    return parse_agent_output(out)
