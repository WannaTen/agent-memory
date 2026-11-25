# 在其他机器上部署

Memory Hub 只读**它所在机器**上的 agent 会话目录，所以要收集哪台机器的会话，就在哪台机器上跑一份。各台机器的记忆互相独立，目前不支持合并。

## 1. 准备

| 需要 | 说明 |
|---|---|
| Python 3.9 及以上 | 只用标准库，不用装任何依赖。macOS 自带的 `python3` 就可以（第一次用会提示安装 Xcode 命令行工具） |
| 本机有 agent 会话 | 默认读取 `~/.claude/projects`、`~/.codex/sessions`、`~/.factory/sessions`、Devin CLI 的数据库，不存在的目录会跳过 |
| 一个已登录的 code agent CLI | `claude` 或 `codex`，用来写摘要、更新记忆。只采集、不更新记忆的话可以不装 |

## 2. 获取代码

仓库目前没有远程，任选一种：

- 推到你的私有仓库，再在新机器上 `git clone`。
- 直接复制项目目录，但**不要带上 `data/`**，那是本机的数据库和配置。

```bash
rsync -a --exclude data/ --exclude __pycache__/ agent-memory-hub/ 新机器:~/code/agent-memory-hub/
```

建议放在 `~/code` 这类普通目录下。在 macOS 上，放在“文稿”“桌面”下面时，后台运行会被系统隐私权限拦下。

## 3. 启动

```bash
cd ~/code/agent-memory-hub
python3 app.py
# 打开 http://127.0.0.1:8765
```

第一次启动会创建 `data/config.json` 和 `data/agent_memory.db`。

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `HOST` | `127.0.0.1` | 只给本机用就保持默认；要从别的设备访问，改成 `0.0.0.0` |
| `PORT` | `8765` | 端口 |
| `AMH_DATA` | `./data` | 数据目录 |
| `AMH_ALLOWED_HOSTS` | 空 | 用域名访问时把域名加进来，例如 `mac-mini.local,.ts.net`，开头带点表示所有子域名 |

用 IP、`localhost` 或本机主机名访问不需要配置。请求只接受这几种地址，写操作必须是 JSON 并来自页面本身，这样可以防止你浏览器里的其他网页操作它。但这不是登录鉴权：监听 `0.0.0.0` 时，局域网里的其他设备可以直接调用接口，不要把端口暴露到公网。

## 4. 第一次配置

在页面的“设置”里：

1. **Code agent 命令**：点“使用 Codex”或“使用 Claude”填入预设命令，然后保存。保存前先在终端里确认这个命令能用，比如运行 `codex login status`，或者 `claude -p "hi"`。
2. **来源**：在“来源”页确认要采集的目录，路径不同的话改掉，不用的关掉。
3. **自动更新**：要不要每次扫描后自动更新记忆。开启后会持续消耗 agent 额度。
4. **说明文件**：`config.json` 里的 `instruction_files` 默认包含 `/etc/claude-code/CLAUDE.md`，这是 cc-portable 容器里才有的文件，在别的机器上不存在会自动跳过。如果这台机器有自己的全局说明文件，可以加进去。只交给某个项目的 agent 的说明（比如插件给它的 agent 的说明和规矩，不叫 CLAUDE.md / AGENTS.md）写成 `{"path": "~/.paseo/plugin-data/always-on/rules.md", "project": "always-on"}`，这样复述它的记忆不会被记下。路径要是 hub 进程看得到的路径。

然后点“立即扫描”，再点“更新记忆”。

最后让 agent 用上记忆：在 agent 运行的那个环境里执行一次 `python3 <项目目录>/amh.py install --url http://127.0.0.1:8765`（“调用”页上有现成的命令），新开的会话就会自动带上记忆。也可以先用 `npx skills` 装 skill，见 [skills/agent-memory/README.md](../skills/agent-memory/README.md)。Codex 还要在 `/hooks` 里信任一次。

## 5. 常驻运行

下面三种任选一种。都要注意一点：后台服务拿不到你在终端里的 `PATH`，找不到 `claude`、`codex` 时，记忆更新会报错。所以要在服务配置里写明 `PATH`，先用 `which codex claude` 查一下它们装在哪里。

### macOS：launchd

新建 `~/Library/LaunchAgents/local.agent-memory-hub.plist`，把路径换成你的：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>local.agent-memory-hub</string>
  <key>ProgramArguments</key>
  <array><string>/usr/bin/python3</string><string>app.py</string></array>
  <key>WorkingDirectory</key><string>/Users/你/code/agent-memory-hub</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PORT</key><string>8765</string>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/Users/你/code/agent-memory-hub/data/server.log</string>
  <key>StandardErrorPath</key><string>/Users/你/code/agent-memory-hub/data/server.log</string>
</dict>
</plist>
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.agent-memory-hub.plist   # 启动，登录后自动运行
launchctl kickstart -k gui/$(id -u)/local.agent-memory-hub                              # 重启
launchctl bootout gui/$(id -u)/local.agent-memory-hub                                   # 停止并取消自启
```

### Linux：systemd 用户服务

新建 `~/.config/systemd/user/agent-memory-hub.service`：

```ini
[Unit]
Description=Agent Memory Hub

[Service]
WorkingDirectory=%h/code/agent-memory-hub
ExecStart=/usr/bin/python3 app.py
Environment=PORT=8765
Environment=PATH=%h/.local/bin:%h/.npm-global/bin:/usr/local/bin:/usr/bin:/bin
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user enable --now agent-memory-hub
loginctl enable-linger "$USER"   # 不登录也保持运行
journalctl --user -u agent-memory-hub -f
```

### 用服务控制台管理

在 service-console 里登记一个“进程”类型的服务：

| 字段 | 填写 |
|---|---|
| 工作目录 | 项目目录的绝对路径 |
| 启动命令 | `env PORT=8765 python3 app.py` |
| 端口 | `8765` |

启动命令前面的 `env` 不能省：控制台会在命令前加 `exec`，`exec PORT=8765 ...` 会把 `PORT=8765` 当成程序名。

### 在 cc-portable 容器里

参照本机的做法，在 cc-portable 目录下的 `compose.override.yaml` 里加一个 `memory-hub` 服务，然后在宿主上执行 `docker compose up -d memory-hub`。它和 dev 共用 HOME 卷，能读到所有会话，用的也是 dev 里已登录的 agent。容器里要监听 `0.0.0.0`，端口要在 4000–4099 范围内。各容器共用网络和 HOME，所以在 dev 容器里执行一次 `amh.py install --url http://127.0.0.1:4000`，所有容器里的 agent 都能用上。容器里的 skill 目录是宿主 `AGENT_SKILLS_DIR` 的只读挂载，skill 要在宿主上用 `npx skills add` 装进那个目录。

## 6. 数据、迁移和升级

- **数据**：都在 `data/` 下：
  - `config.json`：配置；
  - `agent_memory.db`：会话索引、摘要、记忆和历史；
  - `memory-agent/`：调用模型时的工作目录。

  备份时复制整个目录即可，最好先停掉服务。
- **迁移已有记忆**：把旧机器的 `data/` 复制过去，然后到“来源”页检查路径。会话路径是按机器记录的，旧机器的会话在新机器上不会再更新，但已有的摘要和记忆都还在。
- **升级**：先 `git pull`（或重新复制代码，同样不带 `data/`），再重启服务。数据库结构会在启动时自动升级。改了摘要提示词之后，可以在设置里点“重新摘要近期会话”。

## 7. 常见问题

| 现象 | 处理 |
|---|---|
| 启动报端口被占用 | 换个 `PORT`，或用 `lsof -nP -i :8765` 看看是谁占着 |
| 别的设备打不开 | 确认 `HOST=0.0.0.0`，并检查防火墙；用域名访问时，把域名加进 `AMH_ALLOWED_HOSTS` |
| 页面提示 `host ... not allowed` | 同上，把这个域名加进 `AMH_ALLOWED_HOSTS` |
| 更新记忆报找不到命令或退出码非 0 | 后台服务的 `PATH` 里没有这个 CLI，或者它没登录。先在终端里手动运行一次设置里的命令 |
| 来源扫描出 0 个会话 | 来源路径不对，或者这台机器上的 agent 用了别的数据目录（比如设置了 `CLAUDE_CONFIG_DIR`） |
| 模型调用超时 | 在设置里调大超时，或者在摘要阶段改用更快的模型命令 |
