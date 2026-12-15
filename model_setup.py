"""Inspect Hub-side executables and build commands only from an explicit selection."""
from __future__ import annotations

import os
import shlex
import shutil

# Arguments on either side of the optional model flag. Preserve Codex's stdin marker.
PRESETS = {
    "codex": (["codex", "exec"], "--model", ["--skip-git-repo-check", "--ephemeral", "--sandbox", "read-only", "--color", "never", "-"]),
    "claude": (["claude", "-p"], "--model", ["--output-format", "json", "--tools", "", "--no-session-persistence"]),
    "droid": (["droid", "exec"], "-m", ["-f", "/dev/stdin", "-o", "text"]),
}


def describe(command):
    """Recognize only exact presets. Preserve all other commands as custom."""
    if not command.strip():
        return {"agent": "", "model": ""}
    try:
        args = shlex.split(command)
    except ValueError:
        args = []
    for agent, (prefix, flag, suffix) in PRESETS.items():
        if args == prefix + suffix:
            return {"agent": agent, "model": ""}
        if len(args) == len(prefix) + len(suffix) + 2:
            model = args[len(prefix) + 1]
            if args == prefix + [flag, model] + suffix:
                return {"agent": agent, "model": model}
    return {"agent": "custom", "model": ""}


def options(cfg):
    """Safe for the installer. Do not return executable paths, commands, endpoints or keys."""
    available = [name for name in PRESETS if shutil.which(name)]
    provider = cfg["model_provider"]
    memory = cfg["memory_agent_command"] if provider == "cli" else cfg["api_model"]
    digest = cfg["digest_agent_command"] if provider == "cli" else cfg["digest_api_model"]
    status = "configured" if memory.strip() else "unconfigured"
    if cfg["history_mode"] == "index":
        status = "index"
    return {"status": status, "provider": provider, "available_agents": available,
            "api_base_set": bool(os.getenv("AMH_API_BASE", "").strip()),
            "memory_agent": describe(memory)["agent"] if provider == "cli" else "",
            "digest_agent": describe(digest or memory)["agent"] if provider == "cli" else "",
            "shared": not digest.strip() or digest == memory}


def stage_value(stage, provider):
    if not isinstance(stage, dict):
        raise ValueError("请选择整理工具和模型 / Choose an agent and model")
    agent = stage.get("agent")
    if provider == "cli" and agent == "custom":
        command = stage.get("command")
        args = shlex.split(command) if isinstance(command, str) else []
        if set(stage) != {"agent", "command"} or not args or not args[0] or "\x00" in command:
            raise ValueError("请填写可信的自定义命令 / Enter a trusted command")
        return command.strip()
    if set(stage) - ({"model"} if provider == "api" else {"agent", "model"}):
        raise ValueError("请核对接入方式和模型字段 / Check provider and model fields")
    model = stage.get("model")
    if provider == "cli" and model is None:
        raise ValueError('请指定模型，明确使用默认模型时填空字符串 / Specify a model or "" for the CLI default')
    if not isinstance(model, str) or not model.isprintable():
        raise ValueError("无效的模型名称 / Invalid model ID")
    model = model.strip()
    if provider == "api":
        if not model:
            raise ValueError("API 模式需要填写模型名称 / Enter an API model ID")
        return model
    if not isinstance(agent, str) or agent not in PRESETS:
        raise ValueError("请先选择 Code Agent / Choose a Code Agent")
    if not shutil.which(agent):
        raise ValueError(f"Hub 的 PATH 中没有 {agent} / CLI not found on the Hub")
    if model.startswith("-") or any(c.isspace() for c in model):
        raise ValueError("模型名称不能以 - 开头或包含空白 / Invalid model ID")
    prefix, flag, suffix = PRESETS[agent]
    return shlex.join(prefix + ([flag, model] if model else []) + suffix)


def settings(cfg, body):
    """Return only model fields. Never auto-enable collection or automatic updates."""
    provider = body.get("provider")
    if set(body) - ({"provider"} if provider == "index" else {"provider", "memory", "digest"}):
        raise ValueError("配置包含不支持的字段 / Unsupported model setup fields")
    if provider == "index":
        return {"history_mode": "index", "auto_memory": False}
    if provider not in ("api", "cli"):
        raise ValueError("请选择接入方式 / Choose a provider")
    memory = stage_value(body.get("memory"), provider)
    digest = stage_value(body["digest"], provider) if "digest" in body else ""
    patch = {"model_provider": provider}
    if provider == "api":
        patch.update(api_model=memory, digest_api_model=digest)
    else:
        patch.update(memory_agent_command=memory, digest_agent_command=digest)
    if cfg["history_mode"] == "index":
        patch["history_mode"] = "new"
    return patch
