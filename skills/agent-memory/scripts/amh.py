#!/usr/bin/env python3
"""amh: agents' way into Agent Memory Hub. Standard library only, talks to the running hub over HTTP.

  amh search 关键词… [--project P] [--kind K]   memories, then past sessions (--memories / --sessions for one)
  amh show 编号…                               a memory with its sources, or a session digest (s123)
  amh brief [--project P | --cwd DIR]          what a session in that project starts with
  amh flag 编号 哪里不对                        report a memory that does not match what you see
  amh trace 原话或编号                          why something was or was not remembered: session → digest → batch → memory
  amh remember "要记的内容" --said "用户原话"      the user asked to remember something: the hub checks their words and consolidates now
  amh forget 编号… --said "用户原话"             the user asked to forget these memories: they are archived and kept as a lesson
  amh hook [--agent NAME]                      SessionStart / UserPromptSubmit hook (JSON on stdin)
  amh setup [--json] [--local]                 check model options without changing settings
  amh install [claude codex droid] [--url URL] hooks + agent-memory skill + ~/.local/bin/amh
  amh uninstall [claude codex droid]
  amh status
  amh skill                                    where the skill folder is, for agents whose skill folder amh cannot write

The hub's address comes from --url, then $AMH_URL, then what `amh install` saved, then http://127.0.0.1:8765.
"""
from __future__ import annotations

import argparse
import base64
import urllib.parse
import json
import os
import shlex
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCRIPT = Path(__file__).resolve()
CLIENT_CFG = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser() / "agent-memory-hub" / "client.json"
WRAPPER = Path("~/.local/bin/amh").expanduser()
MARK = "agent-memory-hub"  # in the wrapper amh writes, so uninstall only removes its own
SKILL_NAME = "agent-memory"
SKILL_DIR = SCRIPT.parent.parent  # this script lives in the skill: agent-memory/scripts/amh.py
OURS = ".amh-installed"  # in skill folders amh copied; others (npx skills, by hand) are left alone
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
    # A standalone hooks.json is keyed directly by event name, with no "hooks" wrapper.
    droid_hooks = factory / "hooks.json"
    if not droid_hooks.exists() and "hooks" in read_json(factory / "settings.json"):
        droid_hooks = factory / "settings.json"
    return {
        "claude": {"home": claude, "hooks": claude / "settings.json", "skills": claude / "skills"},
        "codex": {"home": codex, "hooks": codex / "hooks.json", "skills": codex / "skills"},
        "droid": {"home": factory, "hooks": droid_hooks, "skills": factory / "skills", "flat": droid_hooks.name == "hooks.json"},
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
    token = os.environ.get("AMH_TOKEN")
    if token:
        target = urllib.parse.urlsplit(url)
        if target.scheme != "https" and target.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise HubError("远程使用 AMH_TOKEN 需要 HTTPS")
        auth = base64.b64encode(("amh:" + token).encode()).decode()
        req.add_unredirected_header("Authorization", "Basic " + auth)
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


def session_id():
    return os.environ.get("AMH_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_SESSION_ID", "")


def recall(args, op, **fields) -> dict:
    # A manually requested brief must not reset the current hook context.
    if op != "brief":
        fields["session"] = session_id()
    return request(hub_url(args.url), "/api/recall", {"op": op, "agent": os.environ.get("AMH_AGENT", "cli"), "cli": cli_name(), **fields})


# ---- commands agents run -------------------------------------------------------------

def cmd_search(args):
    layers = ["memories"] if args.memories else ["sessions"] if args.sessions else ["memories", "sessions"]
    print(recall(args, "search", query=" ".join(args.query), project=args.project or "", cwd=os.getcwd(), kind=args.kind or "",
                 limit=args.n or (8 if args.full else 5), layers=layers, full=args.full)["text"])


def cmd_show(args):
    print(recall(args, "show", ids=args.ids)["text"])


def cmd_brief(args):
    out = recall(args, "brief", project=args.project or "", cwd=args.cwd or os.getcwd())
    print(out["text"] or "这个项目还没有记忆。")


def cmd_flag(args):
    print(recall(args, "flag", ids=[args.id], query=" ".join(args.reason))["text"])


def cmd_trace(args):
    print(request(hub_url(args.url), "/api/trace", {"query": " ".join(args.query)}, timeout=60)["text"])


def cmd_remember(args):
    url = hub_url(args.url)
    out = request(url, "/api/remember", {"content": " ".join(args.content), "said": args.said, "cwd": os.getcwd(), "session": session_id(),
                                          "agent": os.environ.get("AMH_AGENT", "cli")}, timeout=60)
    print(out["text"])
    deadline = time.time() + max(0, args.wait)
    while time.time() < deadline:
        time.sleep(3)
        st = request(url, f"/api/remember/status?id={out['id']}")
        if st["status"] != "pending":
            print(st["text"])
            return
    print(f"还在整理（请求 #{out['id']}），可以稍后用 amh trace 加原话查看结果。")


def cmd_forget(args):
    print(request(hub_url(args.url), "/api/forget", {"ids": args.ids, "said": args.said, "cwd": os.getcwd(), "session": session_id(),
                                                       "agent": os.environ.get("AMH_AGENT", "cli")}, timeout=60)["text"])


def cmd_hook(args):
    """Never fails the agent: any problem means no context is added."""
    try:
        hook(args)
    except Exception:  # noqa: BLE001 - a broken hook must not get in the agent's way
        pass


def hook(args):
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

def hook_command(agent: str) -> str:
    # Exit 0 whatever happens: a missing script (skill removed first) would make python exit 2, which blocks the prompt.
    script = shlex.quote(str(SCRIPT))
    return f"[ -f {script} ] && {shlex.quote(sys.executable)} {script} hook --agent {agent} || true"


def is_ours(entry) -> bool:
    return isinstance(entry, dict) and any(str(SCRIPT.name) in str(h.get("command", "")) and " hook --agent " in str(h.get("command", ""))
                                           for h in entry.get("hooks") or [] if isinstance(h, dict))


def load_hooks(t) -> tuple[dict, dict, bool]:
    """The file's data, its event map, and whether an old wrapped layout was unwrapped."""
    data = read_json(t["hooks"])
    if not t.get("flat"):
        return data, data.get("hooks") if isinstance(data.get("hooks"), dict) else {}, False
    # Older amh wrapped Droid's hooks.json in "hooks", which Droid rejects as an unknown event.
    legacy = data.pop("hooks", None)
    for event, entries in (legacy if isinstance(legacy, dict) else {}).items():
        data[event] = (data.get(event) or []) + (entries or [])
    return data, data, legacy is not None


def set_hooks(t, agent: str, install: bool) -> bool:
    data, hooks, changed = load_hooks(t)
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
        if not t.get("flat"):
            data["hooks"] = hooks
        write_json(t["hooks"], data)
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


RUNNERS = {"codex": "Codex", "claude": "Claude Code", "droid": "Droid"}
SETUP_QUESTIONS = [
    "长期记忆整理由哪个 Code Agent 执行？也可选自定义命令、模型 API 或仅建本地索引。",
    "使用该工具的默认模型，还是指定模型？API 需填写模型 ID。",
    "会话摘要是否共用同一工具和模型？如需分开，请指定摘要工具和模型。",
]


def setup_options(url):
    info = request(url, "/api/model/options", timeout=5)
    if (not isinstance(info, dict) or info.get("status") not in ("configured", "unconfigured", "index")
            or not isinstance(info.get("available_agents"), list)
            or info.get("provider") not in ("api", "cli")
            or any(not isinstance(info.get(k), str) for k in ("memory_agent", "digest_agent"))):
        raise HubError("当前 Hub 无法提供模型选项")
    return info


def setup_hint(info):
    print("接入记忆的客户端与负责长期记忆整理的 Code Agent 可以不同。")
    if info:
        detected = [label for key, label in RUNNERS.items() if key in info.get("available_agents", [])]
        location = "当前进程" if info.get("local") else "Hub 端"
        print(location + ("检测到 " + "、".join(detected) if detected else "未检测到内置 CLI") + "（未验证登录或额度）")
        if info["status"] == "index":
            print("Hub 已选择仅建本地索引，保留现有选择。")
            return
        if info["status"] == "configured":
            cli = info.get("provider") == "cli"

            def label(stage):
                return RUNNERS.get(info.get(stage + "_agent"), "自定义命令") if cli else "模型 API"

            print(f"Hub 已配置长期记忆整理（{label('memory')}），会话摘要" +
                  ("与其共用。" if info.get("shared") else f"单独配置（{label('digest')}）。") +
                  "保留现有设置，变更前先询问用户。")
            if cli and any(info.get(k) in RUNNERS and info[k] not in info["available_agents"]
                           for k in ("memory_agent", "digest_agent")):
                print("已配置的命令在 Hub 的 PATH 中不可见，请核对运行环境。")
            if not cli and not info.get("api_base_set"):
                print("Hub 尚未设置 AMH_API_BASE。")
            return
    print("首次配置时请先询问用户，已有明确选择就沿用。")
    for number, question in enumerate(SETUP_QUESTIONS, 1):
        print(f"{number}. {question}")
    print("在 Hub「概览 → 引导与处理范围」保存选择。未经确认不调用模型。")


def cmd_setup(args):
    if args.local:
        if args.url:
            raise SystemExit("--local 仅检查当前进程，不能同时指定 --url")
        info = {"local": True, "status": "unknown", "available_agents": [key for key in RUNNERS if shutil.which(key)]}
    else:
        info = setup_options(hub_url(args.url))
    if args.json:
        info["questions"] = SETUP_QUESTIONS if info["status"] in ("unknown", "unconfigured") else []
        print(json.dumps(info, ensure_ascii=False))
    else:
        setup_hint(info)


def cmd_install(args):
    url = hub_url(args.url)
    info = None
    try:
        info = setup_options(url)
    except HubError as e:
        print(f"未能检查 Hub 模型配置（请检查连接和版本）：{e}。继续安装客户端。", file=sys.stderr)
    setup_hint(info)
    cli = write_wrapper()
    CLIENT_CFG.parent.mkdir(parents=True, exist_ok=True)
    CLIENT_CFG.write_text(json.dumps({**client_cfg(), "url": url, "cli": cli}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"hub：{url}\n命令：{cli}（{WRAPPER}）")
    missing = []
    for name, t in chosen(args.agents).items():
        set_hooks(t, name, True)
        print(f"{name}：hooks → {t['hooks']}，skill → {install_skill(name, t, missing)}")
        if name == "codex":
            print("  Codex 只运行信任过的 hook：在 codex 里运行 /hooks，信任这两个 hook。")
    if missing:
        print(f"\n{'、'.join(missing)} 的 skill 目录不可写（比如从宿主只读挂载进来）。在能写它的地方安装 skill：\n"
              f"  npx skills add <agent-memory-hub 目录> -g --skill {SKILL_NAME} -a claude-code codex droid -y\n"
              f"装进 ~/.agents/skills 后 Codex 和 Droid 也读它，再运行一次 install 会去掉它们各自的副本。")
    print("新开的会话生效；已经在运行的会话要重启。")


def own_skill(t) -> Path:
    return t["skills"] / SKILL_NAME


def shared_skill(name) -> Path | None:
    path = SHARED_SKILLS / SKILL_NAME
    return path if name in SHARED_READERS and (path / "SKILL.md").exists() else None


def is_amh_copy(folder: Path) -> bool:
    """Copied by amh: marked, or written by an older amh that put its name in SKILL.md."""
    try:
        return not folder.is_symlink() and ((folder / OURS).exists() or MARK in (folder / "SKILL.md").read_text(encoding="utf-8"))
    except OSError:
        return False


def remove_skill(folder: Path) -> bool:
    try:
        if is_amh_copy(folder):
            shutil.rmtree(folder)
            return True
    except OSError:
        pass
    return False


def install_skill(name, t, missing) -> str:
    folder, shared = own_skill(t), shared_skill(name)
    if shared and shared.resolve() != folder.resolve():
        remove_skill(folder)
        return f"{shared}（共用）"
    if folder.resolve() == SKILL_DIR.resolve():
        return f"{folder}（就是这份）"
    if (folder / "SKILL.md").exists() and not is_amh_copy(folder):
        return f"{folder}（已由 npx skills 或手动安装，不改动）"
    try:
        if folder.exists():
            shutil.rmtree(folder)
        shutil.copytree(SKILL_DIR, folder, ignore=shutil.ignore_patterns("__pycache__", OURS))
        (folder / OURS).write_text(f"copied by amh from {SKILL_DIR}; `amh uninstall` removes it\n", encoding="utf-8")
    except OSError:
        missing.append(name)
        return f"{folder}（不可写，{'保留现有的版本' if (folder / 'SKILL.md').exists() else '没装上'}）"
    return str(folder)


def cmd_skill(args):
    print(SKILL_DIR)


def cmd_uninstall(args):
    for name, t in chosen(args.agents).items():
        removed = set_hooks(t, name, False)
        removed = remove_skill(own_skill(t)) or removed
        print(f"{name}：{'已移除' if removed else '没有安装'}")
        if (own_skill(t) / "SKILL.md").exists() and not is_amh_copy(own_skill(t)):
            print(f"  {own_skill(t)} 不是 amh 装的，用 npx skills remove {SKILL_NAME} -g 或到它的来源处删除")
    if not args.agents and WRAPPER.exists() and MARK in WRAPPER.read_text(encoding="utf-8"):
        WRAPPER.unlink()
        print(f"已删除 {WRAPPER}")


def cmd_status(args):
    url = hub_url(args.url)
    activity = None
    try:
        request(url, "/api/recalls?limit=1", timeout=5)
        print(f"hub：{url}（可以连接）")
        try:
            activity = request(url, "/api/recall/activity", timeout=5)
        except HubError:
            pass  # older hubs do not have this endpoint
    except HubError as e:
        print(f"hub：{e}")
    for name, t in targets().items():
        hooks = load_hooks(t)[1]
        events = [e for e in EVENTS if any(is_ours(x) for x in hooks.get(e) or [])]
        skill = own_skill(t) if (own_skill(t) / "SKILL.md").exists() else shared_skill(name)
        print(f"{name}：hooks {'、'.join(events) or '无'}；skill {skill or '无'}")
        if activity is not None:
            last = activity.get(name, {})
            print(f"  Hub 最近记录的简报请求 {last.get('brief', '无')}，消息命中 {last.get('prompt', '无')}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="amh", description="Agent Memory Hub 的命令行入口")
    p.add_argument("--url", help="hub 地址，例如 http://127.0.0.1:8765")
    common = argparse.ArgumentParser(add_help=False)  # --url also works after the command
    common.add_argument("--url", dest="sub_url", help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser = lambda *a, _add=sub.add_parser, **k: _add(*a, parents=[common], **k)
    s = sub.add_parser("setup", help="只读检查 Hub 端可用的 Code Agent 和模型配置状态")
    s.add_argument("--local", action="store_true", help="部署前仅检查当前进程的 PATH，不连接 Hub")
    s.add_argument("--json", action="store_true", help="输出结构化选项，供部署智能体读取")
    s.set_defaults(fn=cmd_setup)
    s = sub.add_parser("search", help="查找记忆和以前的会话")
    s.add_argument("query", nargs="+")
    s.add_argument("--project")
    s.add_argument("--kind", help="只对记忆生效")
    s.add_argument("-n", type=int, help="记忆最多几条，默认 5 条")
    s.add_argument("--full", action="store_true", help="返回完整记忆和更多会话片段")
    only = s.add_mutually_exclusive_group()
    only.add_argument("--memories", action="store_true", help="只搜记忆")
    only.add_argument("--sessions", action="store_true", help="只搜以前的会话")
    s.set_defaults(fn=cmd_search)
    s = sub.add_parser("show", help="看记忆全文和来源，或 s 开头编号的会话摘要")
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
    s = sub.add_parser("trace", help="查一句话为什么被记住或没被记住，或一条记忆的来龙去脉")
    s.add_argument("query", nargs="+")
    s.set_defaults(fn=cmd_trace)
    s = sub.add_parser("remember", help="用户明确要求记住时：提交给 hub 立即整理")
    s.add_argument("content", nargs="+", help="要记的内容，一句话写清楚")
    s.add_argument("--said", required=True, help="用户的原话，逐字复制（可以只取关键的一段）")
    s.add_argument("--wait", type=int, default=150, help="最多等几秒整理结果")
    s.set_defaults(fn=cmd_remember)
    s = sub.add_parser("forget", help="用户明确要求忘掉某条记忆时：归档并留作教训")
    s.add_argument("ids", nargs="+", help="记忆编号，先用 amh search 找到")
    s.add_argument("--said", required=True, help="用户的原话，逐字复制（可以只取关键的一段）")
    s.set_defaults(fn=cmd_forget)
    s = sub.add_parser("hook", help="agent hook，从 stdin 读事件")
    s.add_argument("--agent", default="")
    s.set_defaults(fn=cmd_hook)
    for name, fn in (("install", cmd_install), ("uninstall", cmd_uninstall)):
        s = sub.add_parser(name, help=f"{name} hooks 和 skill")
        s.add_argument("agents", nargs="*", help="claude / codex / droid，默认本机有的全部")
        s.set_defaults(fn=fn)
    sub.add_parser("status", help="安装和连接状态").set_defaults(fn=cmd_status)
    sub.add_parser("skill", help="skill 文件夹的位置").set_defaults(fn=cmd_skill)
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
