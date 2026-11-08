#!/usr/bin/env python3
"""amh: agents' way into Agent Memory Hub. Standard library only, talks to the running hub over HTTP.

  amh search 关键词… [--project P] [--kind K]   find memories
  amh show 编号…                               full text, confidence and sources
  amh brief [--project P | --cwd DIR]          what a session in that project starts with
  amh flag 编号 哪里不对                        report a memory that does not match what you see
  amh hook [--agent NAME]                      SessionStart / UserPromptSubmit hook (JSON on stdin)
  amh install [claude codex droid] [--url URL] hooks + agent-memory skill + ~/.local/bin/amh
  amh uninstall [claude codex droid]
  amh status
  amh skill                                    print the agent-memory SKILL.md, for skill folders amh cannot write

The hub's address comes from --url, then $AMH_URL, then what `amh install` saved, then http://127.0.0.1:8765.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
import urllib.error
import urllib.request
from pathlib import Path

SCRIPT = Path(__file__).resolve()
CLIENT_CFG = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser() / "agent-memory-hub" / "client.json"
WRAPPER = Path("~/.local/bin/amh").expanduser()
MARK = "agent-memory-hub"  # in every file amh installs, so uninstall only removes its own
SKILL_NAME = "agent-memory"
# Codex and Droid also read ~/.agents/skills; with a copy there they need none of their own.
SHARED_SKILLS = Path("~/.agents/skills").expanduser()
SHARED_READERS = ("codex", "droid")
EVENTS = ("SessionStart", "UserPromptSubmit")
HOOK_TIMEOUT = 3  # seconds; a hub that is down must not hold up the agent


def env_dir(var, default) -> Path:
    return Path(os.environ.get(var) or default).expanduser()


def targets() -> dict:
    """Where each agent keeps its hooks and personal skills."""
    claude, codex, factory = env_dir("CLAUDE_CONFIG_DIR", "~/.claude"), env_dir("CODEX_HOME", "~/.codex"), Path("~/.factory").expanduser()
    # Droid reads the "hooks" key of settings.json only when hooks.json does not exist.
    droid_hooks = factory / "hooks.json"
    if not droid_hooks.exists() and "hooks" in read_json(factory / "settings.json"):
        droid_hooks = factory / "settings.json"
    return {
        "claude": {"home": claude, "hooks": claude / "settings.json", "skills": claude / "skills"},
        "codex": {"home": codex, "hooks": codex / "hooks.json", "skills": codex / "skills"},
        "droid": {"home": factory, "hooks": droid_hooks, "skills": factory / "skills"},
    }


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = path.with_name(path.name + ".amh-backup")
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".amh-tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def client_cfg() -> dict:
    return read_json(CLIENT_CFG)


def hub_url(arg=None) -> str:
    return (arg or os.environ.get("AMH_URL") or client_cfg().get("url") or "http://127.0.0.1:8765").rstrip("/")


def cli_name() -> str:
    return client_cfg().get("cli") or "amh"


class HubError(Exception):
    pass


def request(url, path, body=None, timeout=10) -> dict:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url + path, data=data, headers={"Content-Type": "application/json"} if data else {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # the hub is local or on the LAN, never via a proxy
    try:
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error")
        except ValueError:
            msg = None
        raise HubError(msg or f"HTTP {e.code}") from None
    except (OSError, ValueError) as e:
        raise HubError(f"连不上 Agent Memory Hub（{url}）：{e}。用 --url 或 AMH_URL 指定地址") from None


def recall(args, op, **fields) -> dict:
    return request(hub_url(args.url), "/api/recall", {"op": op, "agent": os.environ.get("AMH_AGENT", "cli"), "cli": cli_name(), **fields})


# ---- commands agents run -------------------------------------------------------------

def cmd_search(args):
    print(recall(args, "search", query=" ".join(args.query), project=args.project or "", cwd=os.getcwd(), kind=args.kind or "",
                 limit=args.n)["text"])


def cmd_show(args):
    print(recall(args, "show", ids=args.ids)["text"])


def cmd_brief(args):
    out = recall(args, "brief", project=args.project or "", cwd=args.cwd or os.getcwd())
    print(out["text"] or "这个项目还没有记忆。")


def cmd_flag(args):
    print(recall(args, "flag", ids=[args.id], query=" ".join(args.reason))["text"])


def cmd_hook(args):
    """Never fails the agent: any problem means no context is added."""
    if os.environ.get("AMH_RECALL") == "off":  # set by the hub for its own pipeline runs
        return
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return
    event, cwd = data.get("hook_event_name") or "", data.get("cwd") or os.getcwd()
    fields = {"cwd": cwd, "session": str(data.get("session_id") or ""), "agent": args.agent}
    if event == "SessionStart":
        body = {"op": "brief", **fields}
    elif event == "UserPromptSubmit":
        prompt = str(data.get("prompt") or "").strip()
        if not prompt or prompt.startswith("/"):
            return
        body = {"op": "prompt", "query": prompt, **fields}
    else:
        return
    try:
        text = request(hub_url(args.url), "/api/recall", {**body, "cli": cli_name()}, timeout=HOOK_TIMEOUT).get("text")
    except HubError:
        return
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}, ensure_ascii=False))


# ---- install ---------------------------------------------------------------------------

SKILL = """---
name: agent-memory
description: 查这台机器上的长期记忆：用户的要求和偏好、环境（机器、服务、工具、账号）、各项目的背景和关系、做过的决定、行得通的做法。开始陌生的任务、要动环境或服务、用户提到以前的事（之前、上次、我们说过）、原因不明的失败、要做用户可能有偏好的决定时，先用它查一下。
---

<!-- installed by {mark}; `amh uninstall` removes it -->

# Agent memory

Agent Memory Hub 从这台机器上所有 agent 的会话里整理长期记忆。会话开始时你已经拿到一份简报，包在 `<system-reminder>` 里、开头写着“自动提取的记忆”的那一块：关于用户、环境、当前项目最重要的条目全文，其余的只列标题。用户每发一条消息，和它明显相关的记忆也会自动补进来。这个 skill 用来主动查更多。

## 命令

```bash
{cli} search 关键词…            # 可加 --project 名字、--kind user|environment|works|history|practice|agent
{cli} show 编号…                # 全文、可信度和来源；编号是 ‹› 里的 8 位
{cli} brief --project 名字      # 另一个项目的简报
{cli} flag 编号 哪里不对         # 记忆和现场不符时报告
```

## 什么时候查

- 简报里只列了标题的条目和当前任务有关：`show` 它。
- 任务涉及别的项目：`brief --project` 或 `search`。
- 动环境、部署、服务、账号、网络之前：`search` 相关的词。
- 失败原因不明，可能是踩过的坑：`search` 报错里的关键词。
- 用户提到以前的事：`search`。

关键词用具体的名词，比如项目名、工具名、报错里的词，中英文都可以。查不到就换个说法再查一次，还没有就说明没记过。

## 怎么对待记忆

- 记忆是对过去会话的总结，可能过时。现场（文件、命令输出、用户刚说的话）和它冲突时以现场为准，并用 `flag` 报告，写清现场是什么样的。
- 标了〔未验证〕的条目还只是推测或计划，依赖它之前先确认。
- 不需要为 memory hub 额外记录什么：会话结束后它会自动从会话里整理。
- 不要把记忆原文抄进代码、文档或提交信息。
"""


def hook_command(agent: str) -> str:
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(SCRIPT))} hook --agent {agent}"


def is_ours(entry) -> bool:
    return isinstance(entry, dict) and any(str(SCRIPT.name) in str(h.get("command", "")) and " hook --agent " in str(h.get("command", ""))
                                           for h in entry.get("hooks") or [] if isinstance(h, dict))


def set_hooks(path: Path, agent: str, install: bool) -> bool:
    data = read_json(path)
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    changed = False
    for event in EVENTS:
        entries = [e for e in hooks.get(event) or [] if not is_ours(e)]
        if install:
            entries.append({"matcher": "", "hooks": [{"type": "command", "command": hook_command(agent), "timeout": 10}]})
        if entries != (hooks.get(event) or []):
            changed = True
        if entries:
            hooks[event] = entries
        else:
            hooks.pop(event, None)
    if changed:
        data["hooks"] = hooks
        write_json(path, data)
    return changed


def write_wrapper() -> str:
    """~/.local/bin/amh, so agents can type `amh`. Returns how agents should call it."""
    WRAPPER.parent.mkdir(parents=True, exist_ok=True)
    WRAPPER.write_text(f"#!/bin/sh\n# {MARK}\nexec {shlex.quote(sys.executable)} {shlex.quote(str(SCRIPT))} \"$@\"\n", encoding="utf-8")
    WRAPPER.chmod(0o755)
    on_path = any(Path(p).expanduser() == WRAPPER.parent for p in os.environ.get("PATH", "").split(os.pathsep) if p)
    return "amh" if on_path else str(WRAPPER)


def chosen(names) -> dict:
    all_targets = targets()
    unknown = set(names) - set(all_targets)
    if unknown:
        raise SystemExit(f"不认识的 agent：{', '.join(sorted(unknown))}（可选 {', '.join(all_targets)}）")
    if names:
        return {n: all_targets[n] for n in names}
    return {n: t for n, t in all_targets.items() if t["home"].is_dir()}


def cmd_install(args):
    url = hub_url(args.url)
    try:
        request(url, "/api/recalls?limit=1", timeout=5)
    except HubError as e:
        print(f"注意：{e}。仍然安装，hub 启动后生效。", file=sys.stderr)
    cli = write_wrapper()
    CLIENT_CFG.parent.mkdir(parents=True, exist_ok=True)
    CLIENT_CFG.write_text(json.dumps({**client_cfg(), "url": url, "cli": cli}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"hub：{url}\n命令：{cli}（{WRAPPER}）")
    text, missing = skill_text(cli), []
    for name, t in chosen(args.agents).items():
        set_hooks(t["hooks"], name, True)
        print(f"{name}：hooks → {t['hooks']}，skill → {install_skill(name, t, text, missing)}")
        if name == "codex":
            print("  Codex 只运行信任过的 hook：在 codex 里运行 /hooks，信任这两个 hook。")
    if missing:
        print(f"\n{'、'.join(missing)} 的 skill 目录不可写（比如从宿主只读挂载进来）。在能写的地方执行：\n"
              f"  mkdir -p <skills 目录>/{SKILL_NAME} && {cli} skill > <skills 目录>/{SKILL_NAME}/SKILL.md\n"
              f"放进 ~/.agents/skills 时 Codex 和 Droid 也会读它，之后重新运行 install 会去掉它们各自的副本。")
    print("新开的会话生效；已经在运行的会话要重启。")


def skill_text(cli: str) -> str:
    return SKILL.replace("{cli}", cli).replace("{mark}", MARK)


def own_skill(t) -> Path:
    return t["skills"] / SKILL_NAME / "SKILL.md"


def shared_skill(name) -> Path | None:
    path = SHARED_SKILLS / SKILL_NAME / "SKILL.md"
    return path if name in SHARED_READERS and path.exists() else None


def remove_skill(path: Path) -> bool:
    try:
        if path.exists() and MARK in path.read_text(encoding="utf-8"):
            shutil.rmtree(path.parent)
            return True
    except OSError:
        pass
    return False


def install_skill(name, t, text, missing) -> str:
    skill = own_skill(t)
    shared = shared_skill(name)
    if shared and shared.resolve() != skill.resolve():
        remove_skill(skill)
        return f"{shared}（共用）"
    try:
        if not (skill.exists() and skill.read_text(encoding="utf-8") == text):
            skill.parent.mkdir(parents=True, exist_ok=True)
            skill.write_text(text, encoding="utf-8")
    except OSError:
        missing.append(name)
        return f"{skill}（不可写，没装上）"
    return str(skill)


def cmd_skill(args):
    print(skill_text(cli_name()), end="")


def cmd_uninstall(args):
    for name, t in chosen(args.agents).items():
        removed = set_hooks(t["hooks"], name, False)
        removed = remove_skill(own_skill(t)) or removed
        print(f"{name}：{'已移除' if removed else '没有安装'}")
        if own_skill(t).exists() and not os.access(own_skill(t).parent, os.W_OK):
            print(f"  {own_skill(t).parent} 不可写，skill 要到它的来源处删除")
    if not args.agents and WRAPPER.exists() and MARK in WRAPPER.read_text(encoding="utf-8"):
        WRAPPER.unlink()
        print(f"已删除 {WRAPPER}")


def cmd_status(args):
    url = hub_url(args.url)
    try:
        request(url, "/api/recalls?limit=1", timeout=5)
        print(f"hub：{url}（可以连接）")
    except HubError as e:
        print(f"hub：{e}")
    for name, t in targets().items():
        hooks = read_json(t["hooks"]).get("hooks") or {}
        events = [e for e in EVENTS if any(is_ours(x) for x in hooks.get(e) or [])]
        skill = own_skill(t) if own_skill(t).exists() else shared_skill(name)
        print(f"{name}：hooks {'、'.join(events) or '无'}；skill {skill or '无'}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="amh", description="Agent Memory Hub 的命令行入口")
    p.add_argument("--url", help="hub 地址，例如 http://127.0.0.1:4000")
    common = argparse.ArgumentParser(add_help=False)  # --url also works after the command
    common.add_argument("--url", dest="sub_url", help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser = lambda *a, _add=sub.add_parser, **k: _add(*a, parents=[common], **k)
    s = sub.add_parser("search", help="查找记忆")
    s.add_argument("query", nargs="+")
    s.add_argument("--project")
    s.add_argument("--kind")
    s.add_argument("-n", type=int, default=8)
    s.set_defaults(fn=cmd_search)
    s = sub.add_parser("show", help="看记忆全文和来源")
    s.add_argument("ids", nargs="+")
    s.set_defaults(fn=cmd_show)
    s = sub.add_parser("brief", help="会话开始时注入的简报")
    s.add_argument("--project")
    s.add_argument("--cwd")
    s.set_defaults(fn=cmd_brief)
    s = sub.add_parser("flag", help="报告一条和现场不符的记忆")
    s.add_argument("id")
    s.add_argument("reason", nargs="+")
    s.set_defaults(fn=cmd_flag)
    s = sub.add_parser("hook", help="agent hook，从 stdin 读事件")
    s.add_argument("--agent", default="")
    s.set_defaults(fn=cmd_hook)
    for name, fn in (("install", cmd_install), ("uninstall", cmd_uninstall)):
        s = sub.add_parser(name, help=f"{name} hooks 和 skill")
        s.add_argument("agents", nargs="*", help="claude / codex / droid，默认本机有的全部")
        s.set_defaults(fn=fn)
    sub.add_parser("status", help="安装和连接状态").set_defaults(fn=cmd_status)
    sub.add_parser("skill", help="输出 agent-memory skill 的 SKILL.md").set_defaults(fn=cmd_skill)
    args = p.parse_args(argv)
    args.url = args.sub_url or args.url
    try:
        args.fn(args)
    except HubError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
