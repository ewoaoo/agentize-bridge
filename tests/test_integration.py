import asyncio
import json
import sys
import threading
import time
from base64 import b64decode

import pytest
import uvicorn
from pydantic import BaseModel, PositiveInt

from mcp import Client, StdioServerParameters
from agentize_bridge import BinaryResult
from agentize_bridge._server.bridge import AgentizeServer
from agentize_bridge._core.registry import command, snapshot, clear
from agentize_bridge._adapters.http_client import HttpClient
from agentize_bridge._adapters.cli.app import run_cli
from agentize_bridge._adapters import mcp_server as mcp_adapter


_TEST_PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


class ScreenshotRegion(BaseModel):
    width: PositiveInt


class Calculator:
    def __init__(self, base: int):
        self.base = base

    def add_base(self, value: int) -> int:
        """Add a value to the base."""
        return self.base + value


class MethodTypeTester:
    def instance_m(self, x: int) -> str:
        return f"instance: {x}"

    @staticmethod
    def static_m(x: int) -> str:
        return f"static: {x}"

    @classmethod
    def class_m(cls, x: int) -> str:
        return f"class ({cls.__name__}): {x}"


class AsyncWorker:
    def __init__(self, prefix: str):
        self.prefix = prefix

    async def process(self, value: int) -> str:
        import asyncio
        await asyncio.sleep(0.01)
        return f"{self.prefix}: {value}"


@pytest.fixture
def running_server():
    clear()
    server = AgentizeServer(name="Integration Test")

    server.container.register("Calculator", Calculator(base=100))
    command(name="add_base", thread="worker")(Calculator.add_base)

    command(name="static_m", thread="worker")(MethodTypeTester.static_m)
    command(name="class_m", thread="worker")(MethodTypeTester.class_m)

    server.container.register("AsyncWorker", AsyncWorker("async_worker"))
    command(name="async_process", thread="worker")(AsyncWorker.process)

    @command(thread="worker")
    def add(a: int, b: int) -> int:
        """Add two numbers."""
        return a + b

    @command(thread="main")
    def get_state() -> dict:
        """Get application state."""
        return {"status": "ready"}

    @command()
    def screenshot(region: ScreenshotRegion) -> BinaryResult:
        assert region.width == 1
        return BinaryResult(_TEST_PNG, media_type="image/png")

    server._commands.update(snapshot())
    config = uvicorn.Config(
        server.fastapi_app,
        host="127.0.0.1",
        port=0,
        log_level="error",
    )
    http_server = uvicorn.Server(config)
    thread = threading.Thread(target=http_server.run, daemon=True)
    thread.start()

    try:
        deadline = time.monotonic() + 10

        while not http_server.started:
            if not thread.is_alive():
                raise RuntimeError("HTTP 测试服务器启动失败")
            if time.monotonic() >= deadline:
                raise TimeoutError("HTTP 测试服务器启动超时")
            time.sleep(0.01)

        port = http_server.servers[0].sockets[0].getsockname()[1]
        yield server, f"http://127.0.0.1:{port}"

    finally:
        http_server.should_exit = True
        thread.join(timeout=5)
        server.close()
        clear()


def test_http_client_end_to_end(running_server):
    _, base_url = running_server
    client = HttpClient(base_url)

    assert client.get("/health") == {"status": "ok"}

    commands = client.get("/commands")
    command_names = {command["name"] for command in commands}

    assert {"add"} <= command_names
    assert client.call_command("add", {"a": 2, "b": 3}, timeout=5) == 5


def test_cli_end_to_end(running_server, capsys):
    _, base_url = running_server

    assert run_cli(["status", "-u", base_url]) == 0
    status = capsys.readouterr()
    assert status.out == f"连接正常 {base_url}（--url）\n"
    assert status.err == ""

    assert run_cli(["--url", base_url, "list"]) == 0

    output = capsys.readouterr()
    commands = json.loads(output.out)

    assert {command["name"] for command in commands} >= {"add"}
    assert output.err == ""

    assert run_cli(["describe", "add", "-u", base_url]) == 0
    description = capsys.readouterr()
    assert "a  integer  必填" in description.out
    assert "输出类型: JSON\n\n参数:\n" in description.out
    assert "b  integer  必填" in description.out
    assert description.err == ""

    assert run_cli(["--url", base_url, "call", "add", "--args", '{"a": 10, "b": 20}']) == 0

    output = capsys.readouterr()
    assert json.loads(output.out) == 30
    assert output.err == ""

    assert run_cli(["call", "add", "-u", base_url, "-a", '{"a": 10}']) == 1
    error = capsys.readouterr()
    assert error.out == ""
    assert "HTTP 422" in error.err
    assert "b: Field required" in error.err


def test_main_thread_command_runs_through_http(running_server):
    server, base_url = running_server
    client = HttpClient(base_url, timeout=5)

    result = {}
    errors = []

    def call_command():
        try:
            result["value"] = client.call_command("get_state", {}, timeout=5)
        except Exception as exc:
            errors.append(exc)

    caller = threading.Thread(target=call_command)
    caller.start()

    deadline = time.monotonic() + 3

    try:
        while caller.is_alive() and time.monotonic() < deadline:
            server.run_pending(limit=1)
            time.sleep(0.01)
    finally:
        caller.join(timeout=5)

    assert not caller.is_alive(), "主线程命令调用未能结束"
    assert errors == []
    assert result["value"] == {"status": "ready"}


def test_mcp_tool_end_to_end(running_server):
    _, base_url = running_server

    async def run_test():
        client = HttpClient(base_url, timeout=5)
        commands = await asyncio.to_thread(client.get, "/commands")
        server = mcp_adapter._create_server(client, commands, timeout=5)

        async with Client(server) as mcp_client:
            result = await mcp_client.call_tool("add", {"a": 7, "b": 8})
            assert json.loads(result.content[0].text) == 15

            bad = await mcp_client.call_tool("add", {"a": "x", "b": 1})
            assert bad.is_error is True
            assert "422" in bad.content[0].text

    asyncio.run(run_test())


def test_screenshot_result_through_http_cli_and_mcp_stdio(running_server, tmp_path, capsys):
    _, base_url = running_server
    arguments = {"region": {"width": 1}}
    response = HttpClient(base_url).call_command("screenshot", arguments, timeout=5)
    assert response == (_TEST_PNG, "image/png")

    assert run_cli(["call", "screenshot", "-u", base_url, "-a", json.dumps(arguments)]) == 1
    error = capsys.readouterr()
    assert "HTTP 406" in error.err
    assert "-o PATH" in error.err

    output = tmp_path / "screenshot.png"
    output.write_bytes(b"previous")
    assert run_cli(["call", "screenshot", "-u", base_url, "-a", json.dumps(arguments), "-o", str(output)]) == 0
    assert output.read_bytes() == _TEST_PNG
    assert str(output) in capsys.readouterr().out

    async def verify_mcp():
        transport = StdioServerParameters(
            command=sys.executable,
            args=["-m", mcp_adapter.__name__, "--url", base_url],
        )
        async with Client(transport, read_timeout_seconds=10) as client:
            result = await client.call_tool("screenshot", arguments)
            assert result.is_error is False
            image, = result.content
            assert image.type == "image"
            assert image.mime_type == "image/png"
            assert b64decode(image.data, validate=True) == _TEST_PNG

    asyncio.run(verify_mcp())


def test_http_client_end_to_end_with_di(running_server):
    _, base_url = running_server
    client = HttpClient(base_url)

    assert client.call_command("add_base", {"value": 5}, timeout=5) == 105


def test_cli_end_to_end_with_di(running_server, capsys):
    _, base_url = running_server

    assert run_cli(["--url", base_url, "call", "add_base", "--args", '{"value": 20}']) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == 120
    assert output.err == ""


def test_mcp_tool_end_to_end_with_di(running_server):
    _, base_url = running_server

    async def run_test():
        client = HttpClient(base_url, timeout=5)
        commands = await asyncio.to_thread(client.get, "/commands")
        server = mcp_adapter._create_server(client, commands, timeout=5)

        async with Client(server) as mcp_client:
            result_injected = await mcp_client.call_tool("add_base", {"value": 7})
            assert json.loads(result_injected.content[0].text) == 107

    asyncio.run(run_test())


def test_http_client_static_and_class_methods(running_server):
    _, base_url = running_server
    client = HttpClient(base_url)

    # 测试静态方法
    assert client.call_command("static_m", {"x": 10}, timeout=5) == "static: 10"

    # 测试类方法
    assert client.call_command("class_m", {"x": 20}, timeout=5) == "class (MethodTypeTester): 20"


def test_http_client_end_to_end_with_async_di(running_server):
    _, base_url = running_server
    client = HttpClient(base_url)

    # 验证异步实例方法通过 HTTP -> worker 线程 -> executor 的链路
    assert client.call_command("async_process", {"value": 99}, timeout=5) == "async_worker: 99"


def test_cli_end_to_end_with_async_di(running_server, capsys):
    _, base_url = running_server

    assert run_cli([
        "--url", base_url,
        "call", "async_process",
        "--args", '{"value": 42}',
    ]) == 0

    output = capsys.readouterr()
    assert json.loads(output.out) == "async_worker: 42"
    assert output.err == ""


def test_mcp_tool_end_to_end_with_async_di(running_server):
    _, base_url = running_server

    async def run_test():
        client = HttpClient(base_url, timeout=5)
        commands = await asyncio.to_thread(client.get, "/commands")
        server = mcp_adapter._create_server(client, commands, timeout=5)

        async with Client(server) as mcp_client:
            result = await mcp_client.call_tool("async_process", {"value": 7})
            assert json.loads(result.content[0].text) == "async_worker: 7"

    asyncio.run(run_test())


def test_authenticated_end_to_end_http_cli_and_mcp(tmp_path, monkeypatch, capsys):
    clear()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTIZE_BRIDGE_URL", raising=False)
    monkeypatch.delenv("AGENTIZE_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("AGENTIZE_BRIDGE_TOKEN_FILE", raising=False)

    @command(thread="worker")
    def multiply(a: int, b: int) -> int:
        return a * b

    server = AgentizeServer(name="Auth Integration", auth=True)
    server._commands.update(snapshot())
    token_file = tmp_path / "bridge-token.json"
    token = json.loads(token_file.read_text(encoding="utf-8"))["token"]

    config = uvicorn.Config(server.fastapi_app, host="127.0.0.1", port=0, log_level="error")
    http_server = uvicorn.Server(config)
    thread = threading.Thread(target=http_server.run, daemon=True)
    thread.start()

    try:
        deadline = time.monotonic() + 10
        while not http_server.started:
            assert thread.is_alive()
            assert time.monotonic() < deadline
            time.sleep(0.01)

        port = http_server.servers[0].sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        # 无凭据请求被 401 拒绝
        assert run_cli(["--url", base_url, "status"]) == 1
        assert "HTTP 401" in capsys.readouterr().err

        # 通过 AGENTIZE_BRIDGE_TOKEN_FILE 调用 CLI
        monkeypatch.setenv("AGENTIZE_BRIDGE_TOKEN_FILE", str(token_file))
        assert run_cli(["--url", base_url, "status"]) == 1
        assert "HTTP 401" in capsys.readouterr().err
        monkeypatch.setenv("AGENTIZE_BRIDGE_URL", base_url)
        assert run_cli(["--url", base_url, "call", "multiply", "-a", '{"a": 6, "b": 7}']) == 0
        assert json.loads(capsys.readouterr().out) == 42

        # 通过 AGENTIZE_BRIDGE_TOKEN 直接传字符串调用 CLI
        monkeypatch.delenv("AGENTIZE_BRIDGE_TOKEN_FILE")
        monkeypatch.setenv("AGENTIZE_BRIDGE_TOKEN", token)
        assert run_cli(["--url", base_url, "status"]) == 0
        assert "连接正常" in capsys.readouterr().out

        # 指定其他目标时，使用这次调用显式指定的凭据文件
        monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "https://other.example")
        assert run_cli(["status", "--url", base_url, "--token-file", str(token_file)]) == 0
        assert "连接正常" in capsys.readouterr().out

        # MCP 客户端使用 token_file 端到端调用
        async def run_mcp():
            client = HttpClient(base_url, timeout=5, token_file=token_file)
            commands = await asyncio.to_thread(client.get, "/commands")
            mcp_srv = mcp_adapter._create_server(client, commands, timeout=5)
            async with Client(mcp_srv) as mcp_client:
                result = await mcp_client.call_tool("multiply", {"a": 3, "b": 9})
                assert json.loads(result.content[0].text) == 27

        asyncio.run(run_mcp())
    finally:
        http_server.should_exit = True
        thread.join(timeout=5)
        server.close()
        clear()
