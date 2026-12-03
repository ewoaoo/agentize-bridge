<sub>[文档](README.md) / 安全与限制</sub>

# 安全与限制

> [!WARNING]
> **身份验证默认关闭**（`auth=False`）。未开启鉴权时，任何能访问端口的人都能调用已注册的所有命令。跨机使用或监听非本机地址时，请开启鉴权；如果没有明确的可信网络，也请保持默认的 `127.0.0.1`。

## 访问鉴权（Bearer Token）

在创建 `AgentizeServer` 时通过 `auth` 参数按需开启鉴权（默认关闭，不在机制上强制限制，但跨机或非本机使用时请开启）：

```python
from datetime import timedelta
from agentize_bridge import AgentizeServer

# 开启鉴权，默认 30 天有效，在当前目录读写 bridge-token.json
server = AgentizeServer("My App", auth=True)

# 启动时覆盖为 7 天有效
server = AgentizeServer("My App", auth=timedelta(days=7))

# 启动时覆盖为无限期
server = AgentizeServer("My App", auth="never")
```

- **凭据文件**：开启鉴权后，默认在当前工作目录生成或读取 `bridge-token.json`（POSIX 权限 `0600`），内容仅包含 `token` 与首次签发时间 `issued_at`。请记得将 `bridge-token.json` 加入宿主项目的 `.gitignore`。
- **时效与覆盖**：每次启动按 `issued_at + 当前配置的时效` 计算到期时间，并在每次请求时校验。未过期时重启会复用原有令牌；若文件已过期（含调短时效后过期），重启时会自动轮换为新令牌。需要提前撤销旧副本时，删除 `bridge-token.json` 并重启宿主即可。
- **防护范围**：开启后，`/health`、`/commands` 和 `/command/{name}` 均在解析请求体前校验 `Authorization: Bearer <token>`，失败返回 `401`。直接用 `uvicorn` 运行 `fastapi_app` 时同样生效。
- **客户端传递**：CLI 可用 `-u` / `--url` 指定服务地址，并用 `-T` / `--token-file` 指定客户端本地的凭据文件；MCP 同样支持 `--token-file`。使用 `AGENTIZE_BRIDGE_TOKEN` 或 `AGENTIZE_BRIDGE_TOKEN_FILE` 连接非默认地址时，一并设置 `AGENTIZE_BRIDGE_URL`。跨机器传输令牌时使用 HTTPS 或加密隧道。

## 已有的防护

`start_http()` 会自动启用两项校验：

| 校验 | 拦截对象 | 状态码 |
| --- | --- | --- |
| `Host` | DNS rebinding | `400` |
| `Origin` | 浏览器网页发起的跨站请求 | `403` |

允许的主机是 `127.0.0.1`、`localhost` 以及传给 `start_http` 的 `host`。

> [!NOTE]
> 自行使用 uvicorn 运行 `fastapi_app` 时，这两项校验**不会启用**。

## 注意事项

- **异常文本会返回给调用方。** 命令异常的消息会出现在 `500` 响应中，并被 AI 读取。异常类型和消息也可能出现在访问日志中，配置了 `log_file` 时会写入本地文件。异常信息中不应包含路径、密钥等敏感内容。
- **命令即权限。** 注册的命令即为对外开放的能力，应避免暴露可执行任意代码或读写任意文件的命令。
- **绑定非本机地址会向所有能访问该地址的人开放。** 跨机使用时，请通过 `AgentizeServer(auth=True)` 开启鉴权。

## 暂不支持

| 能力 | 状态 |
| --- | --- |
| 细粒度命令权限 / 多角色 | 无（支持基于 Bearer Token 的访问鉴权，默认关闭） |
| TLS | 无 |
| 限流 | 无 |
| 流式输出 | 无 |
| 长任务 ID 与进度查询 | 无 |
| 完整返回值 Schema | 命令元数据提供 `output.kind` 输出类别 |

项目仍在快速迭代，部分功能可能不稳定，接口也可能调整。

---

<div align="center">

[← MCP](mcp.md) · [开发 →](development.md)

</div>
