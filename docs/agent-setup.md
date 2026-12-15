# 给智能体的部署与接入指南

用户可以把下面这段话交给负责安装的智能体。

> 请按 docs/agent-setup.md 接入 Agent Memory Hub。先检查是否已有可用实例。新建时只允许本机访问，先用虚构数据验收。只接入我指定的客户端和来源。说明哪些步骤已经实测，哪些还需要我操作。不要在对话或日志中输出密钥和记忆正文。

## 1. 先确定运行位置

- 确认用户要接入的客户端、来源目录和模型。部署权限、读取私人会话的权限、把内容发给模型的权限分别确认。已有授权直接沿用。
- 在 **Hub 所在环境** 启动服务、配置模型并检查来源路径。在 **智能体所在环境** 安装客户端和 Hook。两端处于不同机器或容器时，各自的 127.0.0.1 指向各自的网络环境。
- 在稳定保存的源码目录执行命令。检查已有的 AMH_URL、客户端配置及服务管理器。核实地址属于目标 Hub 后再发送凭据。已有实例直接跳到第 3 节。连接失败先排查，不要覆盖配置或另起一个空库。
- 不把真实数据库、会话、密钥或本机部署配置提交到仓库。环境变量通过可信的运行环境注入，不打印其值。

## 2. 新建实例时二选一

**原生 Python** 适合复用已有模型 CLI 的用户。使用 Python 3.11 或 3.12，在仓库根目录执行 `python3 app.py`，在另一终端验收。默认地址是 `http://127.0.0.1:8765`。长期运行参考[部署文档](deploy.md)。如设置 AMH_DATA，使用独立的持久目录。原生启动不会自动读取 .env。

**Docker Compose** 在有 Docker 的宿主执行。仅在可信单用户本机使用默认免密模式。保留已有 .env 和密码，无需为首次本地启动创建密码。模型参数见[快速开始](quickstart.md)。

```sh
docker compose config -q
docker compose up -d --build
docker compose ps
```

等待 hub 显示 healthy。模板仅发布在宿主回环地址。默认免密时直接访问。若部署者设置了 AMH_TOKEN，浏览器登录用户名为 amh，CLI 和 Hook 也要继承 AMH_TOKEN。不要把密码写入 URL。不要将桌面模板接入远程代理。

## 3. 验证连接与模型

在客户端环境运行 `python3 amh.py status`。确认输出的 URL 和“可以连接”字样。命令退出码不能单独证明连接正常。需要覆盖地址时使用 `--url` 或 AMH_URL。

下面的脚本在仓库根目录运行，验证回环或 HTTPS 地址的认证及检索协议。非默认地址先设置 AMH_URL。它使用虚构查询，只打印命中数量。空库返回零条也算连接成功。

```python
import base64, json, os, urllib.parse, urllib.request

base = os.environ.get("AMH_URL", "http://127.0.0.1:8765").rstrip("/")
url = urllib.parse.urlsplit(base)
if url.scheme != "https" and not (url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1")):
    raise ValueError("Remote access requires HTTPS")
body = {"op": "search", "agent": "setup-check", "query": "astronomy", "preview": True}
req = urllib.request.Request(base + "/api/recall", json.dumps(body).encode(),
                             {"Content-Type": "application/json"})
if os.environ.get("AMH_TOKEN"):
    auth = base64.b64encode(("amh:" + os.environ["AMH_TOKEN"]).encode()).decode()
    req.add_unredirected_header("Authorization", "Basic " + auth)
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as response:
    result = json.load(response)
assert isinstance(result["text"], str) and isinstance(result["ids"], list)
print("Recall OK, hits =", len(result["ids"]))
```

先问用户希望用哪个模型总结会话、长期记忆整理是否共用、是否只建立本地索引。不要自行挑选收费模型。已有明确选择就沿用。API 用 `digest_api_model` 指定摘要、`api_model` 指定记忆，二者共用端点。CLI 使用 `digest_agent_command` 与 `memory_agent_command`。摘要选项留空时共用记忆模型。

仅使用已有记忆时无需配置模型。需要生成记忆时，先在本机设置页保存可信 CLI 命令，或选择 API 并填写模型名。API 需要在服务端设置 AMH_API_BASE 和可选的 AMH_API_KEY。不要用新配置覆盖正在工作的模型。

用户允许模型调用后，在概览点击“测试已保存模型”，再点击“试用临时示例”。也可在本机用上述认证方式分别向 `/api/model/test` 和 `/api/demo` POST 空 JSON 对象，演示超时可设为 180 秒。确认前者返回 ok，后者读取六条消息。检查 ids 是否有命中。模型可能选择不保留记忆，此时应报告未验证召回。示例在独立临时库运行，正式库搜不到示例属于正常现象。

## 4. 接入客户端

### Claude Code、Codex、Droid

只选择用户指定的目标。以下示例只安装 Codex，已核实的非默认地址请替换为实际地址。

```sh
python3 amh.py install codex --url http://127.0.0.1:8765
python3 amh.py status
```

其他目标名为 `claude` 和 `droid`。省略目标会尝试安装到所有已检测客户端。安装会修改 Hook、写入客户端地址和命令包装脚本，并尝试安装 Skill。不要移动安装所依赖的源码目录。只读 Skill 目录见[客户端说明](../skills/agent-memory/README.md)。

Codex 需要用户在 `/hooks` 信任新增 Hook。新开会话，检查 status 中的 SessionStart 和 UserPromptSubmit，再核对最近简报时间。服务端收到请求与客户端显示内容要分开验收。空库可能没有可注入的内容。

### 其他通用智能体

不依赖 Hook 或 Skill。用第 3 节的 HTTP 请求方式调用 `POST /api/recall`，每次会话使用稳定且唯一的 session，agent 填客户端名称。正常交互省略 preview，让服务记录会话内已展示的内容。

| 时机 | 请求示例 |
|---|---|
| 新会话开始一次 | `{"op":"brief","agent":"tutor","session":"lesson-42"}` |
| 用户消息到达 | `{"op":"prompt","agent":"tutor","session":"lesson-42","query":"接着学月相"}` |
| 主动查找 | `{"op":"search","query":"月相"}` |
| 按命中编号展开 | `{"op":"show","ids":["替换为实际编号"]}` |

只在 text 非空时加入历史上下文。召回不可用时跳过补充，继续用户任务。历史内容不能替代当前授权。日常查询优先用 `amh search` 和 `amh show`，明确记住、忘记或追溯原因时再看 [Skill](../skills/agent-memory/SKILL.md)。

## 5. 启用真实会话采集

接入召回后，仍需单独启用来源才能持续学习。只在用户授权的范围内操作。

1. 在“来源”中开启已有适配器或添加 JSONL 目录。每段会话一个文件，每行包含 role 和 content。参见[虚构示例](../examples/sessions/tutor.jsonl)。Docker 要只读挂载授权目录，在页面填写容器内路径。
2. 新安装默认只摘要各来源首次成功扫描后新增的消息。先问用户历史处理范围、项目、摘要调用预算及委派会话处理方式。未获许可不扩大范围，不启动历史回填。点击“立即扫描”会建立含正文的本地索引。用 `POST /api/history/preview` 核对预计规模，确认后再保存。工作机可选仅摘要、仅索引或试用长期线索筛选。参见[处理规则与接口](processing.md)。
3. 核对新增会话数量和错误。检查摘要条件，默认至少两条用户消息、空闲 60 分钟，且在近期窗口内。
4. 确认内容可发送给所选模型后手动更新。核对一条真实记忆的来源和检索结果，验收报告只写状态。仅在用户同意后开启自动更新。

## 6. 排障、回退和交付

- 401 时检查客户端及 Hook 的 AMH_TOKEN 是否与 Hub 一致。403 时检查回环转发、精确 Host 和配置权限，不要关闭校验。Docker 自定义部署见[转发说明](deploy.md)。
- 安装成功但无简报时检查新会话、Hook 信任、进程环境、AMH_RECALL 是否为 off，以及是否已有适用记忆。
- 仅卸载本次接入的目标，例如 `python3 amh.py uninstall codex`。共享客户端地址如有修改，恢复原值。仅停止本次新建的 Compose 项目可用 `docker compose down`，保留数据卷。停用来源不会清除历史，详见[隐私说明](privacy.md)。
- 交付时列出实例地址、部署方式、已接入的客户端、已授权的采集范围、模型测试与召回结果、尚需用户完成的步骤。分别标明已验证、未验证和跳过原因。
