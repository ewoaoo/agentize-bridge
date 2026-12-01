<sub>[文档](README.md) / CLI</sub>

# CLI

> CLI 通过 HTTP 连接运行中的 Bridge。安装后可用短入口 `azb`，也可用 `agentize-bridge`。

## 命令

```bash
azb --help
azb status
azb --version
azb list
azb describe add
azb call add -a '{"a": 2, "b": 3}'
```

| 子命令 | 说明 |
| --- | --- |
| `status` | 检查当前地址的 `/health` 响应，显示实际地址和地址来源 |
| `list` | 列出命令名和简介，或输出完整的 JSON 元数据及参数 Schema |
| `describe <name>` | 查看指定命令的说明、参数类型、必填项和默认值 |
| `call <name> -a '<JSON>'` | 调用命令。参数必须是 JSON 对象，默认 `{}` |

`list` 在交互终端默认显示表格，在管道和重定向中默认输出 JSON。可以用 `--table` 或 `--json` 显式指定格式。

`call` 的成功结果以带缩进的 JSON 写入标准输出，中文会直接显示。错误信息写入标准错误。

`status` 收到 `/health` 返回的 `status: ok` 时报告连接正常。`azb -v` 和 `azb --version` 都读取本地版本，可离线运行。

## 选项

| 选项 | 默认值 | 说明 |
| --- | --- | --- |
| `-u` / `--url` | `http://127.0.0.1:8765` | 显式指定服务地址，优先于环境变量 `AGENTIZE_BRIDGE_URL` |
| `-t` / `--timeout` | `status` 为 3 秒，其他命令为 30 秒 | 每次查询的网络等待上限，或 `call` 的服务端等待上限 |
| `-a` / `--args` | `{}` | `call` 的 JSON 参数 |
| `-h` / `--help` | | 查看顶层或子命令帮助 |
| `-v` / `--version` | | 查看 CLI 自身的版本 |

`--url` 与 `--timeout` 可写在子命令前后，重复时取最后一次。

```bash
azb -u http://127.0.0.1:9000 status
azb call get_state -u http://127.0.0.1:9000 -t 10
```

## 退出码

| 退出码 | 含义 |
| --- | --- |
| `0` | 成功，包括直接运行 `azb` 显示帮助 |
| `1` | 连接失败、HTTP 错误、响应格式错误，或 `--args` 无法解析成 JSON 对象 |
| `2` | 命令行用法错误，例如缺少子命令的必填参数或超时选项无效 |

> [!NOTE]
> `call` 将等待上限发给服务端，省略 `-t` 时也会发送 30 秒。客户端为接收响应额外保留约 5 秒网络余量。收到 `504` 后，已经开始的命令可能仍在运行。

---

<div align="center">

[← HTTP API](http-api.md) · [MCP →](mcp.md)

</div>
