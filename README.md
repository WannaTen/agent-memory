# Agent Memory Hub

[English](README.en.md) · [交给智能体部署与接入](docs/agent-setup.md) · [v0.2 会话处理](docs/processing.md) · [部署](docs/deploy.md) · [隐私与删除](docs/privacy.md) · [记忆治理规则](docs/memory-policy.md) · [贡献指南](CONTRIBUTING.md)

为通用智能体提供本地优先、可追溯的跨会话记忆。学习助手可以延续上次约定的授课方式，研究助手可以记住你对证据和引用的要求。你可以核对原话、修正结论、查看历史，决定哪些记忆继续生效。

## 快速开始

**Docker Compose** 在仓库根目录运行 `docker compose up -d --build`，打开 [本机界面](http://127.0.0.1:8765)。默认仅发布到宿主回环地址，无需创建 .env 或输入密码。已有 `AMH_TOKEN` 仍会生效。模型 API 和可选的登录密码见[容器与模型配置](docs/quickstart.md)。

**直接运行** 可在终端设置上述模型环境变量后执行 `python3 app.py`。已有 CLI 用户可以沿用原命令。直接运行不会读取 `.env`。

**交给智能体安装时**，让它读[部署与接入指南](docs/agent-setup.md)，运行 `python3 amh.py setup --json`。首次配置要先问你用哪个 Code Agent 整理长期记忆、用默认模型还是指定模型、会话摘要是否共用。接入记忆的客户端可以与整理工具不同。

自行配置时打开「概览 → 引导与处理范围」。选择 Hub 检测到的 Codex、Claude Code、Droid，或使用自定义命令、兼容 API、仅建本地索引。检测和保存不调用模型。点击「试用临时示例」可在临时库演示生成与召回，会消耗模型额度。

**新安装只处理各来源首次扫描后的新增消息。** 本地索引会保留已授权来源的历史正文。若希望补录，在概览预览历史范围、项目和调用规模后确认。旧配置沿用原窗口。摘要可暂停、续跑、只重试失败项。工作机可按来源启用长期线索筛选，详见[会话处理指南](docs/processing.md)。

## 手动导入两段虚构会话

在仓库根目录运行以下命令。核心服务只依赖 Python 标准库。

```bash
python3 app.py
```

1. 打开 [本机界面](http://127.0.0.1:8765)。新安装默认关闭所有来源和自动模型调用。
2. 在「来源」添加名为 `demo` 的来源，选 `jsonl`，路径填 `examples/sessions`，启用并保存。点击立即扫描。
3. 在会话中核对学习助手和研究助手的两段对话，共六条消息。到这一步无需模型。导入只建立索引，搜索摘要和长期记忆前需要配置[模型命令](#模型命令)并更新记忆。
4. 仅在独立空库试用时，选择「全部历史」并限定到 `sessions` 项目。预览并确认后，配置模型并手动更新。默认需要两条用户消息且会话空闲 60 分钟才生成摘要。只想快速体验可直接用上面的临时示例。

## 接入任意智能体

每段对话保存为一个 JSONL 文件，每行一个包含 `role` 和 `content` 的 JSON 对象。可选 `title` 和 ISO 8601 格式的 `timestamp`。JSONL 按来源名和相对文件路径划分会话。也支持 JSON、字段映射、命令来源和内置适配器。

已有智能体可以在会话开始调用 `brief`，处理消息时按需调用 `prompt` 或 `search`，用 `show` 依据编号展开。以下请求只预览搜索结果。

```bash
curl --noproxy '*' http://127.0.0.1:8765/api/recall \
  -H 'Content-Type: application/json' \
  -d '{"op":"search","agent":"tutor","query":"astronomy","preview":true}'
```

返回的 `text` 为可读上下文，`ids` 为命中编号，`project` 为当前范围。没有匹配结果时允许为空。把召回内容当作待核对的历史材料，不能用它替代当前授权。也可以直接执行 `python3 amh.py search astronomy`。自动安装 Hook 仅覆盖下文列出的客户端。

## 部署与升级

本机默认监听回环地址。远程访问需配置 `AMH_TOKEN`、HTTPS 和精确域名，升级前请阅读[部署说明](docs/deploy.md)。本服务供同一用户信任的智能体共享，项目范围不提供用户隔离。不要公开数据目录。

启动时从 [治理规则](docs/memory-policy.md) 读取写入和复查标准。修改规则后重启生效。部署需包含该文件和 `quality.py`。

`amh search` 的会话条目和 `amh show s编号` 会在展示时只读查询 `~/.paseo/agents/*/*.json`，按 provider 和原生 sessionId 匹配 Paseo agent，显示其 ID、标题、最后保存的状态及归档标记。同一会话对应多个 agent 时全部列出。映射不入库、不跨请求缓存；agent 删除后下次查询即不再显示。没有对应文件、无权读取或 JSON 损坏时跳过，不影响会话摘要，也不读取 Paseo 凭据或连接 daemon。

## 最近工作接口

`GET /api/recent-work?days=7&project=research&q=关键词&limit=20` 返回 JSON，供常驻插件等程序读取。示例（省略项目和关键词时查询全部项目）：

```bash
curl --noproxy '*' --get 'http://127.0.0.1:8765/api/recent-work' \
  --data-urlencode 'days=7' --data-urlencode 'project=research' \
  --data-urlencode 'q=工具' --data-urlencode 'limit=20'
```

- `days` 默认 7，范围 1–3650；`limit` 默认 20，范围 1–100。非法参数返回 HTTP 400。
- `project` 可选，与 search 展示的摘要项目名精确匹配，不从调用者 cwd 推断。`q` 可选，忽略大小写，空白分隔的词须全部出现在完整摘要、会话标题或项目名中；先筛选，再截断。
- 时间窗口是最近 `days × 24` 小时，含两端，不包括未来；按摘要 `ts_end` 倒序，同一时间按摘要编号倒序。缺结束时间时依次用 `ts_start`、`created_at`；旧会话后来补写摘要不会因此变成最近工作。长会话的每段摘要分别返回，不合并。
- 响应字段为 `items`、`days`、`since`、`until`、`project`、`query`、`limit`、`has_more`。时间统一为 UTC ISO 8601；`has_more` 表示范围和筛选条件下还有条目。
- 每条包含 `id`（`sNNN`）、`time`、`provider`、`project`、`cwd`、`session_id`（provider 侧索引编号）、`session_title`、`paseo_agents`（`id/title/status/archived` 的数组）、`goals`、`results`、`open_items`、`notes`、`truncated`、`truncated_fields`。缺值用空字符串，未匹配 Paseo 时数组为空；同一 provider 会话匹配多个 Paseo agent 时全部列出。状态是文件最后保存的状态，需要现场确认时再查 Paseo。
- `goals/results/open_items` 分别提取“目标／结果／遗留”行，重复标签按原顺序以换行连接；其他标签及无标签内容保留在 `notes`，不推测目标或结论。
- 每条自然语言文本（以上四个正文、会话标题、所有 Paseo 标题和状态）合计不超过 280 字符；ID、cwd 等定位字段保留完整，不计入这个文字预算。截断处带 `…`，`truncated=true`，`truncated_fields` 列出字段名（包括 `paseo_agents.0.title` 等路径）。全文用 `amh show sNNN` 查看。

接口只读取现有摘要和 Paseo agent 文件，不调用模型、不修改摘要、不连接 Paseo daemon。部署后需重启 hub 才能加载新接口。

## 模型命令

运行 `python3 amh.py setup` 只读查看 **Hub 服务进程** 能找到的工具。部署前用 `--local` 可检查当前终端。检测到命令不代表已登录。默认 Docker 镜像不带这些工具。可在概览选择内置工具，模型名留空表示使用工具默认模型。取消摘要共用后，可以选另一个工具或模型。

自定义命令需通过标准输入接收提示并返回 JSON。例如，已安装 Claude CLI 时可以使用以下命令。

```text
claude -p --output-format json --tools "" --no-session-persistence
```

另外可以给会话摘要单独配一个更便宜的模型（Digest agent command，例如加 `--model haiku`）。工具把 prompt 通过 stdin 发给命令，要求返回 JSON。命令在 `data/memory-agent/` 下运行；以这个目录为工作目录的会话，以及以内部 prompt 标记开头的会话都不会被采集，避免读到自己的输出。

点 **Update memory** 手动运行；或在 Settings 打开自动运行，每次扫描后按阈值执行（会消耗 agent 额度）。

在设置里可点击 **使用 Codex** 或 **使用 Claude** 填入命令预设，再点 **保存设置**。Codex 预设为：

```text
codex exec --skip-git-repo-check --ephemeral --sandbox read-only --color never -
```

**使用 Droid** 的预设为 `droid exec -f /dev/stdin -o text`，`droid exec` 默认只读，可以加 `-m <模型>`。droid 从环境变量 `FACTORY_API_KEY` 读 key，要保证运行服务的进程本身就有它：通过服务管理器注入；只写在 `~/.bashrc` 里不够，后台服务不经过交互式 shell。它的运行记录写在 `~/.factory/sessions` 下 `data/memory-agent` 对应的目录里，droid 来源会跳过。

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
   - 每天（或攒够输入后）把摘要合并进长期记忆，分为关于你、环境、项目、经历、做法、agent 六类；隐私和说明文件里已写过的内容不记。模型只提议 add / confirm / revise / supersede / retire 操作，由程序校验证据后执行，并保留版本历史。合并必须返回含 ops 数组的对象，空数组表示没有变更。结构错误或操作被拒绝时整批回滚，保留摘要供下次重试。
   - 定期复查已有记忆：对照证据和之后的会话，改正、改分类或撤掉过时的。
   - 每周整理重复条目。
   - 按周、按月汇总摘要。
   - 过期、归档、清除按策略表自动进行。
3. **审核**：UI 里可以固定、编辑、归档、删除记忆，查看每条的证据和历史，审批模型对固定或明确表达过的记忆提出的修改；删除会话会连同摘要和证据一起忘掉。`GET /api/memories/export?scope=<scope>` 导出 Markdown。
4. **使用**：见下一节。

## 让 agent 用上记忆

在 agent 运行的地方执行一次（地址换成 hub 的实际地址；“调用”页上有现成的命令）：

```bash
python3 /path/to/agent-memory-hub/amh.py install --url http://127.0.0.1:8765
```

它给本机有的 Claude Code、Codex、Droid 各装两个 hook 和一个 `agent-memory` skill，并把 `amh` 命令放进 `~/.local/bin`。只接入一个客户端时可指定目标，例如 `python3 amh.py install codex`。安装会提示首次配置该问哪些问题，不替用户选择模型，也不修改 Hub 的模型设置。

skill 也是一个独立的包（`skills/agent-memory/`，里面带着 `amh` 脚本），可以交给 `npx skills` 管理，hooks 仍由 `amh install` 安装，它发现 skill 已经装好就不再另装：

```bash
npx skills add /path/to/agent-memory-hub -g --skill agent-memory -a claude-code codex droid -y
python3 ~/.agents/skills/agent-memory/scripts/amh.py install --url http://127.0.0.1:8765
```

细节见 [skills/agent-memory/README.md](skills/agent-memory/README.md)。三种用法：

| 时机 | 机制 | 内容 |
|---|---|---|
| 会话开始、`/clear`、压缩之后 | `SessionStart` hook，自动 | 简报：关于你、环境、当前项目、做法的重要条目全文，其余只列标题，再列出别的项目有多少条 |
| 每条用户消息 | `UserPromptSubmit` hook，自动 | 和这条消息明显相关、这个会话里还没给过的记忆，最多 3 条，没有就什么都不加 |
| agent 觉得需要时 | 直接用 `amh search / show / brief / flag` | 查找记忆和以前的会话、看全文和来源、看别的项目、报告和现场不符的记忆 |
| 你明确要求忘掉时 | skill + `amh forget 编号 --said "原话"` | 核对原话后归档，退出自动注入、记忆搜索和展开。历史会话摘要仍可查 |
| 你明确要求记住时 | skill + `amh remember "要点" --said "原话"` | hub 核对你的原话后立刻整理，结果当场告诉你；不该记的放进“待审核”由你决定 |

- hub 没开或出错时 hook 什么都不输出，不影响 agent。hub 自己调用模型时设置 `AMH_RECALL=off`，不会把记忆注入到整理记忆的模型里。
- Codex 只运行信任过的 hook：装完在 Codex 里打开一次 `/hooks` 信任它们。
- `amh status` 显示安装情况和 Hub 最近记录的简报请求、消息命中时间。消息未命中时没有日志，服务端记录也不能证明客户端已展示。`amh uninstall` 全部移除；改过的配置文件第一次修改前备份为 `*.amh-backup`。
- skill 目录不可写时（例如容器使用只读挂载），install 会跳过它，提示在宿主上用 `npx skills` 安装。`~/.agents/skills` 里有这份 skill 时，Codex 和 Droid 直接读它，不再各装一份；npx skills 或手动装的 skill，`amh` 不改也不删。
- 动环境或服务、排查不明故障、回顾以前的工作时，直接用 `amh search 关键词`。默认最多 5 条记忆片段和 3 个会话摘要片段，`--full` 返回完整记忆和更多会话片段，`--project` 给指定项目加权。用 `amh show 编号` 查全文与来源。
- 简报和消息补充的总字符上限分别由 `recall.brief_total_chars` 和 `recall.prompt_chars` 控制，默认 3800 和 1400，包含提示与标签。超长补充会提示按编号展开。
- CLI 优先读取 `AMH_SESSION_ID`，其次为 `CODEX_THREAD_ID`、`CLAUDE_SESSION_ID`。记住或忘掉时先扫描，再核对当前会话的用户原话。缺少会话编号时按当前项目匹配，跨会话歧义会被拒绝。
- “调用”页可以预览每个项目的简报、试搜索，看 agent 最近调用了什么；Settings 里的 Recall 一节调整注入的长度和阈值，或者关掉注入。
- 被 `amh flag` 报告的记忆会在下一次复查时优先处理，复查的模型能看到报告内容。

规则细节见 [docs/memory-design.md](docs/memory-design.md#6-使用)。

## 为什么记住了、为什么没记住

```bash
amh trace 你说过的原话          # 会话 → 摘要 → 合并批次 → 记忆，第一个打 ✗ 的环节就是原因
amh trace 87a017d5              # 一条记忆的来源和经过
python3 manage.py case add 原话 --expect record|skip [--kinds user]   # 存成案例（在 hub 所在的机器上）
python3 manage.py replay [--instructions "试用的补充要求"]            # 用案例检查规则，不写入记忆（调用模型）
```

见 [docs/memory-design.md](docs/memory-design.md#7-诊断和改进)。产品定位和路线图见 [docs/roadmap.md](docs/roadmap.md)。

「设置 → 重新摘要所选范围」（`POST /api/redigest`）会删除所选范围内的旧摘要并重置处理进度。已有记忆和证据保留。下次更新记忆时重新调用模型，请先核对范围。

扫描会持久保存来源指纹（文件列表、大小和修改时间等），无变化时跳过内容读取与解析；重建索引可强制重读。仍会轻量检查文件元数据，以发现新增会话。命令来源没有可检查的文件时间，需要运行命令后按记录去重。

没有符合条件的会话、待整理输入、到期复查或主动请求时会跳过模型调用。失败的摘要可显式重试。自动模式继续遵守合并阈值，本地生命周期检查独立执行。

所有来源都只读访问。

## 许可证

[MIT](LICENSE)
