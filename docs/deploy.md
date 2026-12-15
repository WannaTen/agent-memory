# 在其他机器上部署

Memory Hub 只读**它所在机器**上的 agent 会话目录，所以要收集哪台机器的会话，就在哪台机器上跑一份。各台机器的记忆互相独立，目前不支持合并。

## 1. 准备

| 需要 | 说明 |
|---|---|
| Python 3.11 及以上 | 只用标准库，不用装任何依赖。macOS 自带的 `python3` 就可以（第一次用会提示安装 Xcode 命令行工具） |
| 会话来源 | 可选任意智能体导出的 JSONL / JSON，或使用内置适配器。全新安装需手动开启来源 |
| 模型 | 生成摘要和长期记忆时需要。可用 Hub 能执行的 CLI 或[兼容 API](quickstart.md) |

## 2. 获取代码

从可信来源获取完整源码，包括顶层 Python 模块、`docs/memory-policy.md`、`web/`、`skills/` 和示例文件。不要复制其他用户的 `data/` 或环境变量文件。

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
| `AMH_ALLOWED_HOSTS` | 空 | 逗号分隔的精确域名，例如 `hub.example.org`。不支持通配后缀 |
| `AMH_TOKEN` | 空 | 随机生成的高强度管理密码。通过服务管理器安全注入，客户端也要配置 |
| `AMH_LOCAL_FORWARDER` | 空 | 仅限回环发布的 Docker 端口。可填精确转发 IP，或像官方模板一样用 `docker-gateway` 在启动时读取唯一默认 IPv4 网关。无法确定时仅允许回环来源免密。仍校验回环 Host 和转发头 |

该转发 IP 将获得本机配置权限。确认没有不可信流量能共用此来源或将 Host 改写为 localhost。不要对公网、局域网或通用代理启用。Docker 网络重建后如地址变化需重新核验。

**升级前检查**：未设密码时仅允许本机请求及明确配置的本机转发。已有 AMH_TOKEN 不会自动清空。启用后全部请求需 HTTP Basic 认证，用户名为 `amh`。远程部署前移除 AMH_DESKTOP、AMH_LOCAL_FORWARDER，配置密码并同步更新客户端和健康检查。

远程访问必须使用 HTTPS，在可信代理上终止 TLS，保留原始 Host，阻止外部直连后端。代理不得把外部请求改写为 localhost。仅在 Hub 本机通过回环地址修改配置，远程不能提交 `/api/config`。其他获授权的操作仍含读取、更新和删除记忆，仅向本人开放。

## 4. 第一次配置

运行 `python3 amh.py setup` 查看 Hub 进程能找到的工具。首次配置时按[接入指南](agent-setup.md)确认长期记忆整理工具、模型以及摘要是否共用。在「概览 → 引导与处理范围」保存选择，也可仅建索引。新库首次扫描会在本机索引已有对话，默认只将新增消息交给摘要模型。升级用户保留原窗口。按[处理指南](processing.md)预览后再扩大范围。

1. 在「来源」添加一个 JSONL 目录或启用所需适配器，然后立即扫描并核对会话。
2. 需要生成摘要时先测试已保存的模型。确认允许处理真实会话后再手动更新，核对结果后决定是否开启自动更新。模型可能产生费用。
3. 全新安装的全局 `instruction_files` 为空。需要去重的说明文件可显式添加。已有来源和说明文件列表沿用原配置。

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

### 容器部署

只读挂载需要采集的目录，单独持久化 `AMH_DATA`，避免共享整个 HOME。需要跨容器访问时，配置管理密码和 HTTPS 代理。用精确域名访问并核验认证、健康检查和客户端召回。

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
| 别的设备打不开 | 检查管理密码、HTTPS 代理转发的 Host 和精确域名白名单 |
| 页面提示 `host ... not allowed` | 同上，把这个域名加进 `AMH_ALLOWED_HOSTS` |
| 更新记忆报找不到命令或退出码非 0 | 后台服务的 `PATH` 里没有这个 CLI，或者它没登录。先在终端里手动运行一次设置里的命令 |
| 来源扫描出 0 个会话 | 来源路径不对，或者这台机器上的 agent 用了别的数据目录（比如设置了 `CLAUDE_CONFIG_DIR`） |
| 模型调用超时 | 在设置里调大超时，或者在摘要阶段改用更快的模型命令 |
