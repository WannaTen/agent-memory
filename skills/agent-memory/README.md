# agent-memory skill

Agent Memory Hub 的 agent 端：`SKILL.md` 告诉 agent 什么时候、怎么查记忆，`scripts/amh.py` 是它用的命令（只用 Python 标准库，经 HTTP 调用 hub）。

## 安装

skill 本身用 [`npx skills`](https://github.com/vercel-labs/skills) 管理：

```bash
npx skills add <agent-memory-hub 目录或仓库地址> -g --skill agent-memory -a claude-code codex droid -y
```

它把这个文件夹复制到 `~/.agents/skills/agent-memory`，Codex 和 Droid 直接读那里，Claude Code 得到一个指向它的软链接。

自动注入要靠 hooks，`npx skills` 不管 hooks，再执行一次：

```bash
python3 ~/.agents/skills/agent-memory/scripts/amh.py install --url http://127.0.0.1:8765
```

它给 Claude Code、Codex、Droid 加上 `SessionStart` 和 `UserPromptSubmit` 两个 hook，把 `amh` 放进 `~/.local/bin`，记下 hub 地址。skill 已经装好时不再另装一份。Codex 只运行信任过的 hook，装完在 Codex 里打开一次 `/hooks`。

## 更新和卸载

- 从本地目录安装的，更新时重新执行上面的 `npx skills add`；从 git 仓库安装的，`npx skills update agent-memory`。
- 卸载时先 `amh uninstall`，再 `npx skills remove agent-memory -g`。hook 在脚本不存在时什么都不做，顺序反了也不会卡住 agent。

远程 Hub 请使用 HTTPS，并在运行客户端和 Hook 的环境中配置 AMH_TOKEN。不要将凭据写入 URL 或 Hook 命令。
