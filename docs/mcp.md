<sub>[文档](README.md) / MCP</sub>

# MCP

> 每个命令对应 AI 客户端中的一个工具。

`agentize-bridge-mcp` 通过 stdio 运行，启动时读取 `/commands`，把每个命令注册成一个 MCP 工具。参数 Schema 原样透传，校验仍由 HTTP 服务端负责。

## 配置 Claude Desktop

```json
{
  "mcpServers": {
    "my-app": {
      "command": "agentize-bridge-mcp",
      "args": ["--url", "http://127.0.0.1:8765"]
    }
  }
}
```

未将命令安装到 `PATH` 时，可改用 `uv` 启动：

```json
{
  "mcpServers": {
    "my-app": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/agentize-bridge",
               "agentize-bridge-mcp", "--url", "http://127.0.0.1:8765"]
    }
  }
}
```

## 选项

| 选项 | 默认值 | 说明 |
| --- | --- | --- |
| `--url` | `http://127.0.0.1:8765` | 服务地址，也可用环境变量 `AGENTIZE_BRIDGE_URL` |
| `--token-file` | | 客户端本地凭据文件的路径，优先于环境变量（支持热加载） |
| `--timeout` | `30` | 单次调用的等待上限（秒） |

服务端开启鉴权时，可在 `args` 中用 `--token-file` 指定凭据文件，或在 MCP 配置的 `env` 中设置 `AGENTIZE_BRIDGE_TOKEN`（直接传令牌字符串，优先）或 `AGENTIZE_BRIDGE_TOKEN_FILE`（指向 `bridge-token.json`，支持热加载，换发令牌后无需重启 MCP 进程）。

使用环境变量凭据连接非默认地址时，在同一份 `env` 配置中用 `AGENTIZE_BRIDGE_URL` 指定凭据对应的服务地址。

## 行为

- 普通结果以 JSON 文本返回。对于宿主用 `BinaryResult` 返回的 PNG 或 JPEG，MCP 适配器将原始字节编码为 Base64，并封装到一个 `ImageContent` 内容块中。支持图像工具结果的客户端可以将图片直接交给模型。 [二进制返回类型](commands.md#返回二进制数据)
- MCP 图片的 Base64 数据上限为 1 MiB，对应最多 768 KiB 原始图片。超限时，可以请求宿主返回更小的图片，或用 CLI 下载不超过 16 MiB 的文件。更大的文件可直接通过 HTTP 下载。 [CLI 保存](cli.md#保存二进制结果) · [HTTP 下载](http-api.md#下载二进制结果)
- 空图片、超限图片和 `application/octet-stream` 会返回工具错误。通用文件可以用 CLI 保存。参数校验、命令异常和超时等错误也会将原因返回给模型。

> [!IMPORTANT]
> 工具列表在进程启动时读取**一次**。服务端增删命令后，需要重启 MCP 进程（在 Claude Desktop 中即重启该应用）后才会生效。启动时若应用尚未运行，MCP 进程将连接失败。

---

<div align="center">

[← CLI](cli.md) · [安全与限制 →](security.md)

</div>
