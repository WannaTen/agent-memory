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

没有第三方依赖。第一次启动会创建 `data/config.json` 与 `data/agent_memory.db`（可用 `AMH_DATA` 指定其他目录）。

测试：`python3 -m unittest discover -s tests`

## Code agent

在 Settings 中填写本地 code agent 命令，推荐：

```text
claude -p --output-format json --tools "" --no-session-persistence
```

另外可以给会话摘要单独配一个更便宜的模型（Digest agent command，例如加 `--model haiku`）。工具把 prompt 通过 stdin 发给命令，要求返回 JSON。命令在 `data/memory-agent/` 下运行；以这个目录为工作目录的会话，以及以内部 prompt 标记开头的会话都不会被采集，避免读到自己的输出。

点 **Update memory** 手动运行；或在 Settings 打开自动运行，每次扫描后按阈值执行（会消耗 agent 额度）。

## 流程

1. **采集 + 裁剪**（每 15 分钟，不调用模型）：每个 source adapter 把原始会话映射为统一事件，入库前裁剪：
   - 删除：工具输出、thinking/reasoning、注入的系统提示（system-reminder、AGENTS.md、environment_context、斜杠命令回显、压缩续接摘要）、子代理会话（Claude sidechain、Codex subagent）以及各种元数据记录。
   - 工具调用只保留一行摘要（如 `Bash: npm test`），失败的工具结果保留简短错误。
   - 长消息截断，密钥类内容脱敏。

   JSONL 按字节偏移增量读取。Claude Code 和 Codex 自己的记忆目录也会作为一类来源导入。
2. **记忆流水线**（规则见 [docs/memory-design.md](docs/memory-design.md)）：
   - 会话空闲后写摘要。
   - 每天（或攒够输入后）把摘要和导入的记忆合并进长期记忆：模型只提议 add / confirm / revise / supersede / retire 操作，由程序校验证据后执行，并保留版本历史。
   - 每周整理重复条目。
   - 按周、按月汇总摘要。
   - 过期、归档、清除按策略表自动进行。
3. **审核**：UI 里可以固定、编辑、归档、删除记忆，查看每条的证据和历史，审批模型对固定或明确表达过的记忆提出的修改；删除会话会连同摘要和证据一起忘掉。`GET /api/memories/export?scope=<scope>` 导出 Markdown（怎么用记忆还在设计中）。

所有来源都只读访问。
