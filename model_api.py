"""Non-streaming Chat Completions transport. Operators bind credentials to one endpoint."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(frozen=True)
class ChatModel:
    name: str


def target(cfg, digest=False):
    if cfg.get("model_provider") == "api":
        name = ((cfg.get("digest_api_model") if digest else "") or cfg.get("api_model", "")).strip()
        return ChatModel(name) if name else ""
    return ((cfg.get("digest_agent_command") if digest else "") or cfg["memory_agent_command"]).strip()


class ModelConfigurationError(ValueError):
    reason = "configuration"


class ModelError(RuntimeError):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def complete(model, prompt, timeout):
    base = os.getenv("AMH_API_BASE", "").strip().rstrip("/")
    key = os.getenv("AMH_API_KEY", "").strip()
    url = urlsplit(base)
    local = url.hostname in {"localhost", "127.0.0.1", "::1", "host.docker.internal"}
    if not url.hostname or url.username is not None or url.query or url.fragment:
        raise ModelConfigurationError("请设置 AMH_API_BASE，例如 https://example.org/v1")
    if url.scheme != "https" and not (url.scheme == "http" and local and not key):
        raise ModelConfigurationError("模型接口需使用 HTTPS，仅无密钥本地服务可用 HTTP")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    body = {"model": model.name, "messages": [{"role": "user", "content": prompt}], "stream": False}
    request = urllib.request.Request(base + "/chat/completions", json.dumps(body).encode(), headers)
    handlers = [NoRedirect()]
    if local:
        handlers.append(urllib.request.ProxyHandler({}))
    try:
        with urllib.request.build_opener(*handlers).open(request, timeout=timeout) as response:
            data = json.loads(response.read(4 * 1024 * 1024))
        choice = data["choices"][0]
        content = choice["message"]["content"]
        if not isinstance(content, str) or choice.get("finish_reason") in ("length", "content_filter"):
            raise ValueError
        return content
    except urllib.error.HTTPError as exc:
        reason = {401: "auth", 403: "auth", 402: "quota", 404: "configuration"}.get(exc.code)
        if exc.code == 429:
            reason = "quota" if b"insufficient_quota" in exc.read(4096) else "rate_limit"
        if exc.code >= 500:
            reason = "provider"
        if reason:
            raise ModelError(reason, f"模型 API HTTP {exc.code}，请检查地址、模型和额度") from None
        raise RuntimeError(f"模型 API HTTP {exc.code}") from None
    except urllib.error.URLError:
        raise ModelError("provider", "模型 API 连接失败") from None
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        raise RuntimeError("模型 API 连接失败或未返回完整的 Chat Completions 消息") from None
