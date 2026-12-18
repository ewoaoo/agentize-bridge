<sub>[文档](README.md) / 开发</sub>

# 开发

> 测试、构建与代码结构。

## 常用命令

```bash
uv sync                                                 # 安装依赖（含测试与构建工具）
uv run pytest                                           # 运行测试
uv run pytest --cov=agentize_bridge                     # 同时统计覆盖率
uv run pytest tests/server/test_access_log_contract.py  # 单独运行访问日志测试
uv run pytest --ignore=tests/test_integration.py        # 运行无需监听端口的测试
uv run python examples/demo.py                          # 启动示例应用
uv build                                                # 在本地构建发行包
```

## 持续集成

指向 `main` 的 PR 和推送到 `main` 的提交会触发 GitHub Actions。CI 分别用 Python 3.11 和 3.14 执行 `uv run --locked pytest -q`。在本地也可以运行这条命令，使用锁定依赖执行同一套测试。 [CI 工作流](../.github/workflows/ci.yml)

## 测试组织

测试按业务契约组织，预期来自命令声明、文档和宿主可观察的行为。例如，[主线程调度测试](../tests/server/test_scheduling_contract.py)会确认命令入队后仍在等待，直到宿主调用 `run_pending()`，并记录命令实际执行的线程。

`tests/` 下的 `core/`、`runtime/`、`server/` 和 `adapters/` 分别验证各层契约。`BridgeClient`、CLI 和 MCP 测试在 HTTP 边界检查请求和响应处理。[集成测试](../tests/test_integration.py)启动真实 HTTP 服务，通过 CLI 和 MCP 子进程调用宿主命令。

## 代码结构

Python 集成从 `agentize_bridge` 导入公开对象 `AgentizeServer`、`BinaryResult` 和 `command`。顶层入口位于 `src/agentize_bridge/__init__.py`。内部实现按下图分层，包内使用相对导入直接引用实现模块。

```mermaid
flowchart TD
    adapters["_adapters/<br/>CLI、MCP、Bridge 客户端"]
    server["_server/<br/>HTTP 服务、调度、访问日志"]
    runtime["_runtime/<br/>命令执行、实例容器、主线程队列"]
    core["_core/<br/>命令定义、注册、参数 Schema"]

    adapters -->|通过 HTTP 调用| server
    server -->|读取命令注册快照| core
    server -->|提交队列或调用执行器| runtime
    runtime -->|使用命令模型| core
```

| 文件 | 职责 |
| --- | --- |
| [`_core/command.py`](../src/agentize_bridge/_core/command.py) | 创建命令并从返回注解推断输出类别 |
| [`_core/registry.py`](../src/agentize_bridge/_core/registry.py) | 提供 `@command()` 装饰器，维护命令注册表 |
| [`_core/result.py`](../src/agentize_bridge/_core/result.py) | 定义命令的二进制返回类型 `BinaryResult` |
| [`_core/schema.py`](../src/agentize_bridge/_core/schema.py) | 从函数注解生成参数模型和 JSON Schema |
| [`_runtime/executor.py`](../src/agentize_bridge/_runtime/executor.py) | 校验参数、绑定实例并执行单条命令 |
| [`_runtime/container.py`](../src/agentize_bridge/_runtime/container.py) | 注册和查找宿主实例 |
| [`_runtime/queues.py`](../src/agentize_bridge/_runtime/queues.py) | 管理等待主线程处理的命令请求 |
| [`_runtime/util.py`](../src/agentize_bridge/_runtime/util.py) | 识别未绑定的实例方法及其所属类 |
| [`_server/bridge.py`](../src/agentize_bridge/_server/bridge.py) | 提供 `AgentizeServer`，管理 HTTP 路由、线程分流、超时和服务启停 |
| [`_server/accept.py`](../src/agentize_bridge/_server/accept.py) | 协商命令响应的媒体类型 |
| [`_server/access_log.py`](../src/agentize_bridge/_server/access_log.py) | 在 ASGI 入口记录 HTTP 访问日志 |
| [`_adapters/bridge_client.py`](../src/agentize_bridge/_adapters/bridge_client.py) | 提供 CLI 和 MCP 共用的 Bridge 客户端与连接配置 |

## 设计要点

- **一份注解，两个用途。** 参数模型用于生成对外的 JSON Schema，也负责调用前的校验。运行时允许部分类型转换。例如，`count: int` 在 Schema 中要求整数，调用时传入的字符串 `"3"` 可以转换为整数 `3`。
- **适配器保持轻量。** CLI 与 MCP 仅做协议转换，校验与调度只在服务端完成一次。

---

<div align="center">

[← 安全与限制](security.md) · [回到目录](README.md)

</div>
