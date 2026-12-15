# Architecture

| 文件 | 职责 |
|---|---|
| `adapters.py` | 各来源格式 → 统一事件 `(kind, role, body)`，裁剪与脱敏都在这里，不碰数据库 |
| `imports.py` | 读取 Claude Code / Codex 自己的记忆文件，切成导入单元 |
| `store.py` | 配置、SQLite schema、按 cursor 增量扫描各类 source |
| `memory.py` | 记忆核心，不调用模型：校验并执行操作、证据、版本、生命周期、整理、用户操作 |
| `intake.py` | 来源边界、处理策略、未处理消息区间、历史预览 |
| `digest_queue.py` | 持久化摘要队列、暂停与恢复、错误隔离和重试 |
| `pipeline.py` | 调用模型的步骤（摘要、合并、整理、汇总）和后台任务 |
| `agent.py` | 调用模型命令并解析 JSON |
| `model_setup.py` | 只读检测 Hub 端 CLI，校验用户明确选择的工具和模型，生成配置字段 |
| `model_api.py` | 选择摘要与长期记忆的模型，调用兼容 API |
| `onboarding.py` | 测试已保存的模型，在独立临时库演示处理流程 |
| `diagnose.py` | 溯源，不调用模型：一句话从会话、摘要、合并批次到记忆的经过，或一条记忆的来源和变化 |
| `remember.py` | 用户要求记住：核对原话，立刻用合并规则处理那段对话，不该记的交给用户审核 |
| `forget.py` | 用户要求忘掉：核对原话，归档点名的记忆并留作教训，列出依据同一段原话的记忆 |
| `manage.py` | 管理命令（案例、重放），在 hub 所在机器上直接读写数据库，不随 skill 分发 |
| `replay.py` | 案例库和重放：用当前或试用的规则重跑案例，只看模型会怎么做，不写入记忆 |
| `recall.py` | 把记忆交给 agent：会话简报、按消息补充、搜索、展开、报告，不调用模型 |
| `skills/agent-memory/` | 独立的 skill 包，可以用 `npx skills` 安装：`SKILL.md` 和 agent 端命令 `scripts/amh.py`（只用标准库，经 HTTP 调用 hub：hook 处理、`search` / `show` / `flag`、安装 hooks） |
| `amh.py` | 指向 `skills/agent-memory/scripts/amh.py` 的快捷入口 |
| `app.py` | HTTP API 与后台定时扫描 |
| `web/index.html` | 单页 UI，按服务端能力加载 `workflow.js` 与 `workflow.css` |

## Source kinds

`config.json` 的每个 source 都是独立 adapter，新增 agent 一般只需改配置：

| kind | 输入 | 说明 |
|---|---|---|
| `claude` | `~/.claude/projects/**/*.jsonl` | 跳过 sidechain、isMeta、斜杠命令回显 |
| `codex` | `~/.codex/sessions/**/*.jsonl` | 读 `response_item`，跳过 subagent 会话和注入的 AGENTS.md |
| `droid` | `~/.factory/sessions/**/*.jsonl` | 首行 `session_start` 带 cwd，之后按 message/content 解析；droid 1.6 真实数据验证过 |
| `devin` | SQLite `sessions` + `message_nodes` | 只读打开（尚未用真实数据验证） |
| `jsonl` / `json` | 任意文件 | 用 `map` 做字段映射 |
| `command` | 命令输出 | JSON / JSONL 记录用 `map` 映射；非 JSON 输出整段作为一个事件，内容变化时新增 |
| `claude-memory` | `~/.claude/projects/*/memory/*.md` | 其他 agent 自己的记忆，只在 UI 展示，不进入合并 |
| `codex-memory` | `~/.codex/memories/MEMORY.md` | 同上，按标题切分（尚未用真实数据验证） |

```json
{
  "sources": {
    "my-agent": {"kind": "jsonl", "enabled": true, "path": "~/.my-agent/sessions",
                 "map": {"role": "author.role", "content": "parts", "ts": "created"}},
    "remote-agent": {"kind": "command", "enabled": true, "command": "my-agent export --jsonl",
                     "map": {"session": "conversation"}}
  }
}
```

`map` 的字段：`session`、`ts`、`role`、`content`、`cwd`、`title`、`records`（JSON 文件里消息数组的位置）。值是点分路径，`a|b.c` 表示依次尝试；默认值见 `adapters.GENERIC_MAP`。role 不是 user / assistant（human / ai 会被识别）的记录一律丢弃。

## 数据

表结构和记忆的更新、压缩、删除规则见 [docs/memory-design.md](docs/memory-design.md)。要点：

- `sessions.last_seq` / `digested_seq`：摘要进度，按记录序号（JSONL 行号）记录。重建索引保留进度。选定历史范围时以 `session_intake.covered` 的已处理区间为准。
- `events`：只存裁剪后的正文和当时的工作目录，不存原始记录；需要追溯时用 `source_path` 加行号回到原文件。
- `sessions.cwd` / `project`：会话的启动目录及其项目。摘要各自记录归属项目（`digests.project`）和涉及的项目（`digests.projects`）。
- `evidence`、`memory_versions`：只追加，每条记忆可以追溯到具体会话的行号范围和原话。
