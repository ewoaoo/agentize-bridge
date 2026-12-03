<sub>[文档](README.md) / HTTP API</sub>

# HTTP API

> 所有调用方式共用的基础接口，默认监听 `127.0.0.1:8765`。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/health` | 健康检查，返回 `{"status": "ok"}` |
| `GET` | `/commands` | 列出所有命令 |
| `POST` | `/command/{name}` | 调用命令 |

### `GET /commands`

```json
[
  {
    "name": "add",
    "description": "把两个数字相加。",
    "thread": "worker",
    "input_schema": { "type": "object", "properties": { "...": {} } },
    "output": { "kind": "json" }
  }
]
```

CLI 的 `list`、`describe` 和 MCP 的工具列表均使用这个接口。

`output.kind` 根据命令的返回注解推断。明确的 JSON 和二进制类别分别为 `json` 和 `binary`，其余为 `unknown`。

### `POST /command/{name}`

请求体必须是 JSON 对象，命令无参数时传 `{}`。可通过查询参数覆盖超时：

```bash
curl -X POST 'http://127.0.0.1:8765/command/add?timeout=10' \
  -H 'Content-Type: application/json' -d '{"a": 2, "b": 3}'
```

同一路由直接返回命令结果。普通结果使用 `application/json`，`BinaryResult` 以原始字节作为响应体，其 `Content-Type` 为 `image/png`、`image/jpeg` 或 `application/octet-stream`。Bridge 的 CLI 和 MCP 适配器最多读取 16 MiB 原始二进制数据。

调用方可以通过 `Accept` 限定接收的响应媒体类型。省略该请求头时，服务端根据命令的实际结果返回 JSON 或二进制。不匹配时返回 `406`。已知的输出类别与请求不匹配时，服务端会在执行命令前返回。如果只有执行后才能确定类别或具体媒体类型，就在返回响应前检查实际结果。

错误响应使用 JSON。

```json
{ "detail": "参数无效: b: Input should be a valid integer" }
```

#### 下载二进制结果

注册示例 `export_file` 命令后，用以下请求保存返回的文件。 [文件返回示例](commands.md#返回二进制数据)

```bash
curl --fail --silent --show-error -o export.bin \
  -H 'Content-Type: application/json' -H 'Accept: application/octet-stream' \
  -d '{}' 'http://127.0.0.1:8765/command/export_file'
```

## 状态码

| 状态码 | 含义 | 常见原因 |
| --- | --- | --- |
| `400` | `Host` 不被允许 | 使用了未授权的主机名访问 |
| `401` | 未通过身份验证 | 服务端开启了鉴权，但请求缺少、携带了错误或已过期的 `Authorization: Bearer <token>` |
| `403` | `Origin` 不被允许 | 浏览器页面发起的跨站请求 |
| `404` | 命令不存在 | 命令名拼错，或尚未注册 |
| `406` | 响应媒体类型不匹配 | 只接受 JSON，但命令返回二进制结果 |
| `422` | 参数未通过校验 | 缺少、多余或类型不符，命令未执行 |
| `500` | 命令执行失败 | 函数内抛出异常；实例方法找不到实例 |
| `503` | 暂时无法受理 | 主线程队列已满，或服务已关闭 |
| `504` | 等待超时 | 见[线程模型](threading.md#队列超时与取消) |

---

<div align="center">

[← 实例方法](instance-methods.md) · [CLI →](cli.md)

</div>
