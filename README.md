# Agent Memory Hub

本地优先的 coding-agent 会话采集与通用记忆工具。采集器是一个可注册的 adapter registry：内置 Codex、Claude Code、Factory Droid、Devin，并可通过配置增加任意 JSONL、JSON 或命令型来源。

## 启动

```bash
python3 app.py
# http://127.0.0.1:8765
# 局域网访问：HOST=0.0.0.0 PORT=8765 python3 app.py
```

为防止浏览器里打开的其他网页操作这个服务，请求只接受 IP、`localhost` 或本机主机名作为访问地址。写操作必须是 JSON，并且来自 UI 自身的源。通过其他域名访问时（如 `mac-mini.local`、Tailscale），把它加进白名单，开头带点表示匹配所有子域名：

```bash
AMH_ALLOWED_HOSTS=mac-mini.local,.ts.net HOST=0.0.0.0 python3 app.py
```

这只防浏览器发起的攻击。监听 `0.0.0.0` 时，局域网里的其他设备仍然可以直接调用 API。

在其他机器上部署、后台常驻运行（launchd、systemd、服务控制台、cc-portable 容器），见 [docs/deploy.md](docs/deploy.md)。

没有第三方依赖。第一次启动会创建 `data/config.json` 与 `data/agent_memory.db`（可用 `AMH_DATA` 指定其他目录）。

测试：`python3 -m unittest discover -s tests`

## Code agent

在 Settings 中填写本地 code agent 命令，推荐：

```text
claude -p --output-format json --tools "" --no-session-persistence
```

另外可以给会话摘要单独配一个更便宜的模型（Digest agent command，例如加 `--model haiku`）。工具把 prompt 通过 stdin 发给命令，要求返回 JSON。命令在 `data/memory-agent/` 下运行；以这个目录为工作目录的会话，以及以内部 prompt 标记开头的会话都不会被采集，避免读到自己的输出。

点 **Update memory** 手动运行；或在 Settings 打开自动运行，每次扫描后按阈值执行（会消耗 agent 额度）。

在设置里可点击 **使用 Codex** 或 **使用 Claude** 填入命令预设，再点 **保存设置**。Codex 预设为：

```text
codex exec --skip-git-repo-check --ephemeral --sandbox read-only --color never -
```

**使用 Droid** 的预设为 `droid exec -f /dev/stdin -o text`，`droid exec` 默认只读，可以加 `-m <模型>`。droid 从环境变量 `FACTORY_API_KEY` 读 key，要保证运行服务的进程本身就有它：在 cc-portable 里写进 `.env`，由 compose 注入；只写在 `~/.bashrc` 里不够，后台服务不经过交互式 shell。它的运行记录写在 `~/.factory/sessions` 下 `data/memory-agent` 对应的目录里，droid 来源会跳过。

需要先在运行服务的环境完成 Codex 登录。此命令从 stdin 读取 prompt，只把最终回复输出到 stdout；不要加 `--json`（它输出的是事件流）。可自行加 `--model <模型名>`。摘要命令留空时跟随记忆命令，也可以单独指定。

**自定义 Prompt** 可分别填写会话摘要、记忆更新、记忆整理和工作日志的补充要求，例如“优先记录用户明确表达的长期偏好”。这些要求分别保存为 `digest_instructions`、`consolidate_instructions`、`compact_instructions`、`rollup_instructions`，在该阶段下一次运行时生效，留空恢复默认。内置 JSON 输出结构、证据规则及会话防回采标记仍保留；内置模板位于 `pipeline.py`。

## 流程

1. **采集 + 裁剪**（每 15 分钟，不调用模型）：每个 source adapter 把原始会话映射为统一事件，入库前裁剪：
   - 删除：工具输出、thinking/reasoning、注入的系统提示（system-reminder、AGENTS.md、environment_context、斜杠命令回显、压缩续接摘要）、子代理会话（Claude sidechain、Codex subagent）以及各种元数据记录。
   - 工具调用只保留一行摘要（如 `Bash: npm test`），失败的工具结果保留简短错误。
   - 长消息截断，密钥类内容脱敏。

   JSONL 按字节偏移增量读取。Claude Code 和 Codex 自己的记忆目录也会读取，只在“Agent 自带记忆”页展示，不写进这里的记忆。
2. **记忆流水线**（规则见 [docs/memory-design.md](docs/memory-design.md)）：
   - 会话空闲后写摘要。
   - 每天（或攒够输入后）把摘要合并进长期记忆，分为关于你、环境、项目、经历、做法、agent 六类；隐私和说明文件里已写过的内容不记。模型只提议 add / confirm / revise / supersede / retire 操作，由程序校验证据后执行，并保留版本历史。
   - 定期复查已有记忆：对照证据和之后的会话，改正、改分类或撤掉过时的。
   - 每周整理重复条目。
   - 按周、按月汇总摘要。
   - 过期、归档、清除按策略表自动进行。
3. **审核**：UI 里可以固定、编辑、归档、删除记忆，查看每条的证据和历史，审批模型对固定或明确表达过的记忆提出的修改；删除会话会连同摘要和证据一起忘掉。`GET /api/memories/export?scope=<scope>` 导出 Markdown（怎么用记忆还在设计中）。

改了摘要提示词之后，可以在设置里点 **重新摘要近期会话**（`POST /api/redigest`）：删除 `summarize_since_days` 内会话的旧摘要，下次更新记忆时按当前提示词重写。记忆和证据不受影响，因为证据指向会话行号而不是摘要。

扫描会持久保存来源指纹（文件列表、大小和修改时间等），无变化时跳过内容读取与解析；重建索引可强制重读。仍会轻量检查文件元数据，以发现新增会话。命令来源没有可检查的文件时间，需要运行命令后按记录去重。

没有符合条件的待摘要会话或待合并输入时，会跳过记忆更新，不调用模型。仍会处理已积压的输入、失败后待重试的任务，以及达到空闲时间的会话；自动模式继续遵守原有合并阈值。记忆过期、归档等本地规则检查独立执行。

所有来源都只读访问。
