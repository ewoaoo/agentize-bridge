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
| `describe <name>` | 查看指定命令的说明、参数和输出类别 |
| `call <name> -a '<JSON>'` | 调用命令。参数必须是 JSON 对象，默认 `{}` |

`list` 在交互终端默认显示表格，在管道和重定向中默认输出 JSON。可以用 `--table` 或 `--json` 显式指定格式。

`call` 将普通结果以带缩进的 JSON 写入标准输出，中文会直接显示。错误信息写入标准错误。

`status` 收到 `/health` 返回的 `status: ok` 时报告连接正常。`azb -v` 和 `azb --version` 都读取本地版本，可离线运行。

## 保存二进制结果

用 `describe` 查看命令的「输出类型」。对于输出类型为「二进制文件」的命令，`describe` 会显示保存示例或提示。 [文件返回示例](commands.md#返回二进制数据)

```bash
azb describe export_file
azb call export_file -o export.bin
```

带 `-o` 或 `--output` 的调用只接收二进制结果。CLI 最多读取 16 MiB，保存成功后会显示路径，并替换同名文件。未指定 `-o` 时 CLI 只接收 JSON，调用二进制命令会收到 `406` 并提示保存方式。若 HTTP 已返回成功而本地文件写入失败，HTTP 访问日志记录 `200`，CLI 会报告保存错误。 [HTTP 状态码](http-api.md#状态码)

## 选项

| 选项 | 默认值 | 说明 |
| --- | --- | --- |
| `-u` / `--url` | `http://127.0.0.1:8765` | 显式指定服务地址，优先于环境变量 `AGENTIZE_BRIDGE_URL` |
| `-T` / `--token-file` | | 客户端本地凭据文件的路径，优先于环境变量 |
| `-t` / `--timeout` | `status` 为 3 秒，其他命令为 30 秒 | 每次查询的网络等待上限，或 `call` 的服务端等待上限 |
| `-a` / `--args` | `{}` | `call` 的 JSON 参数 |
| `-o` / `--output` | | `call` 的二进制结果保存路径 |
| `-h` / `--help` | | 查看顶层或子命令帮助 |
| `-v` / `--version` | | 查看 CLI 自身的版本 |

服务端开启鉴权时，可用 `-T` / `--token-file` 指定当前机器上的凭据文件。也可以通过下列环境变量提供凭据。

- `AGENTIZE_BRIDGE_TOKEN`：直接传入 Bearer Token 字符串（适合跨机使用，优先级更高）
- `AGENTIZE_BRIDGE_TOKEN_FILE`：指向客户端可读取的凭据文件，如 `bridge-token.json`

环境变量里的凭据只用于 `AGENTIZE_BRIDGE_URL` 指定的地址，省略该变量时用于默认地址。用 `--url` 切换到其他目标时，可以同时用 `-T` / `--token-file` 指定本次凭据。

`--url`、`--token-file` 与 `--timeout` 可写在子命令前后，重复时取最后一次。

```bash
azb -u http://127.0.0.1:9000 status
azb call get_state -u http://127.0.0.1:9000 -t 10
azb status -u https://bridge.example.com -T ~/private/bridge-token.json
```

## 退出码

| 退出码 | 含义 |
| --- | --- |
| `0` | 成功，包括直接运行 `azb` 显示帮助 |
| `1` | 连接失败、HTTP 错误、响应格式错误、参数 JSON 无效或二进制结果保存失败 |
| `2` | 命令行用法错误，例如缺少子命令的必填参数或超时选项无效 |

> [!NOTE]
> `call` 将等待上限发给服务端，省略 `-t` 时也会发送 30 秒。客户端为接收响应额外保留约 5 秒网络余量。收到 `504` 后，已经开始的命令可能仍在运行。

---

<div align="center">

[← HTTP API](http-api.md) · [MCP →](mcp.md)

</div>
