import asyncio
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mcp import Client, StdioServerParameters
from pydantic import BaseModel, PositiveInt
import pytest

from agentize_bridge import AgentizeServer, BinaryResult, command
from agentize_bridge._adapters import mcp_server as mcp_adapter
from agentize_bridge._adapters.cli.app import run_cli
from agentize_bridge._core.registry import clear

_TEST_PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


class _ScreenshotRegion(BaseModel):
    width: PositiveInt


class _AsyncWorker:
    def __init__(self, prefix: str):
        self.prefix = prefix

    async def process(self, value: int) -> str:
        await asyncio.sleep(0)
        return f"{self.prefix}: {value}"


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    clear()
    monkeypatch.delenv("AGENTIZE_BRIDGE_URL", raising=False)
    monkeypatch.delenv("AGENTIZE_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("AGENTIZE_BRIDGE_TOKEN_FILE", raising=False)
    yield
    clear()


@contextmanager
def _started_server(**server_kwargs):
    """通过公开 start_http(port=0) 启动真实服务，动态端口读取仅收敛于此夹具内。"""
    server = AgentizeServer(**server_kwargs)
    try:
        server.start_http(host="127.0.0.1", port=0)
        port = server._http_server.servers[0].sockets[0].getsockname()[1]
        yield server, f"http://127.0.0.1:{port}"
    finally:
        server.close()


def _http_request(method: str, url: str, *, payload=None, headers=None) -> tuple[int, bytes]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    request = Request(url, data=data, headers=req_headers, method=method)
    try:
        with urlopen(request, timeout=5) as response:
            return response.status, response.read()
    except HTTPError as exc:
        with exc:
            return exc.code, exc.read()


# ==================== 1. start_http 真实启停、快照冻结与本地守卫安装 ====================

def test_start_http_freezes_snapshot_installs_guard_and_enforces_lifecycle():
    @command(thread="worker")
    def inspect_args(name: str, count: int) -> dict:
        return {"name": name, "count": count}

    with _started_server(name="Lifecycle Integration") as (server, base_url):
        # 同一实例禁止重复启动
        with pytest.raises(RuntimeError):
            server.start_http(host="127.0.0.1", port=0)

        # 启动后注册的新命令不得出现在已启动服务中
        @command(thread="worker")
        def late() -> str:
            return "too-late"

        status, health_body = _http_request("GET", f"{base_url}/health")
        assert status == 200
        assert json.loads(health_body) == {"status": "ok"}

        status, list_body = _http_request("GET", f"{base_url}/commands")
        assert status == 200
        assert [item["name"] for item in json.loads(list_body)] == ["inspect_args"]

        payload = {"name": "测试对象", "count": 3}
        status, echo_body = _http_request("POST", f"{base_url}/command/inspect_args", payload=payload)
        assert status == 200
        assert json.loads(echo_body) == payload

        status, _ = _http_request("POST", f"{base_url}/command/late", payload={})
        assert status == 404

        # 证明 start_http 真实安装了 Origin 本地守卫
        status, _ = _http_request(
            "GET", f"{base_url}/health", headers={"Origin": "http://evil.example.com"}
        )
        assert status == 403

        # close 幂等，且关闭后不可重新启动
        server.close()
        server.close()
        with pytest.raises(RuntimeError):
            server.start_http(host="127.0.0.1", port=0)


# ==================== 2. 真实 HTTP 主线程归属与启动后实例注册 ====================

def test_real_http_main_thread_and_post_start_instance_wiring():
    recorded_tids: list[int] = []

    @command(thread="main")
    def get_state() -> dict:
        recorded_tids.append(threading.get_ident())
        return {"status": "ready"}

    command(name="async_process", thread="worker")(_AsyncWorker.process)

    with _started_server(name="Threading Integration") as (server, base_url):
        # 服务启动后再向容器注册实例，验证动态实例解析链路
        server.container.register("_AsyncWorker", _AsyncWorker("async_worker"))
        status, body = _http_request(
            "POST", f"{base_url}/command/async_process", payload={"value": 99}
        )
        assert status == 200
        assert json.loads(body) == "async_worker: 99"

        # 按宿主真实主循环方式轮询 run_pending，确认命令在宿主消费线程执行且结果通过 TCP 返回
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                future = pool.submit(
                    _http_request, "POST", f"{base_url}/command/get_state", payload={}
                )
                host_tid = threading.get_ident()
                deadline = time.monotonic() + 5.0
                while not future.done() and time.monotonic() < deadline:
                    server.run_pending(limit=1)
                    time.sleep(0.01)
                status, state_body = future.result(timeout=3)
            finally:
                server.close()

        assert status == 200
        assert json.loads(state_body) == {"status": "ready"}
        assert recorded_tids == [host_tid]


# ==================== 3. 真实 HTTP → CLI 与真实 MCP stdio 子进程 JSON/图像往返 ====================

def test_real_http_cli_and_mcp_stdio_json_and_binary_roundtrip(tmp_path, capsys):
    @command(thread="worker")
    def inspect_args(name: str, count: int) -> dict:
        """Echo received arguments."""
        return {"name": name, "count": count}

    @command(thread="worker")
    def screenshot(region: _ScreenshotRegion) -> BinaryResult:
        assert region.width == 1
        return BinaryResult(_TEST_PNG, media_type="image/png")

    with _started_server(name="Adapter Roundtrip") as (_server, base_url):
        # CLI 完整端到端链路
        assert run_cli(["status", "-u", base_url]) == 0
        assert base_url in capsys.readouterr().out

        assert run_cli(["--url", base_url, "list"]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert {item["name"] for item in listed} == {"inspect_args", "screenshot"}

        assert run_cli(["describe", "inspect_args", "-u", base_url]) == 0
        assert "inspect_args" in capsys.readouterr().out

        cli_payload = {"name": "测试对象", "count": 3}
        assert run_cli(["--url", base_url, "call", "inspect_args", "-a", json.dumps(cli_payload)]) == 0
        assert json.loads(capsys.readouterr().out) == cli_payload

        assert run_cli(["call", "inspect_args", "-u", base_url, "-a", '{"name": "缺count"}']) == 1
        assert "HTTP 422" in capsys.readouterr().err

        # CLI 二进制协商与落盘
        arguments = {"region": {"width": 1}}
        assert run_cli(["call", "screenshot", "-u", base_url, "-a", json.dumps(arguments)]) == 1
        assert "HTTP 406" in capsys.readouterr().err

        output = tmp_path / "screenshot.png"
        output.write_bytes(b"previous")
        assert (
            run_cli(
                ["call", "screenshot", "-u", base_url, "-a", json.dumps(arguments), "-o", str(output)]
            )
            == 0
        )
        assert output.read_bytes() == _TEST_PNG
        capsys.readouterr()

        # 真实 MCP stdio 子进程端到端链路（JSON + 错误 + PNG ImageContent）
        async def verify_mcp_stdio():
            transport = StdioServerParameters(
                command=sys.executable,
                args=["-m", mcp_adapter.__name__, "--url", base_url],
            )
            async with Client(transport, read_timeout_seconds=10) as client:
                tools = await client.list_tools()
                assert {t.name for t in tools.tools} == {"inspect_args", "screenshot"}

                mcp_payload = {"name": "MCP对象", "count": 7}
                ok = await client.call_tool("inspect_args", mcp_payload)
                assert ok.is_error is False
                assert json.loads(ok.content[0].text) == mcp_payload

                bad = await client.call_tool("inspect_args", {"name": "bad", "count": "not-int"})
                assert bad.is_error is True
                assert "422" in bad.content[0].text

                shot = await client.call_tool("screenshot", arguments)
                assert shot.is_error is False
                image, = shot.content
                assert image.type == "image"
                assert image.mime_type == "image/png"
                assert b64decode(image.data, validate=True) == _TEST_PNG

        asyncio.run(verify_mcp_stdio())


# ==================== 4. 真实鉴权链路（Server + CLI + MCP stdio 子进程） ====================

def test_real_authenticated_server_cli_and_mcp_stdio_roundtrip(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    @command(thread="worker")
    def inspect_args(name: str, count: int) -> dict:
        return {"name": name, "count": count}

    with _started_server(name="Auth Integration", auth=True) as (_server, base_url):
        token_file = tmp_path / "bridge-token.json"
        assert token_file.is_file()

        # 无凭据被 401 拒绝
        assert run_cli(["--url", base_url, "status"]) == 1
        assert "HTTP 401" in capsys.readouterr().err

        # CLI 持服务端生成的凭据文件调用成功
        cli_payload = {"name": "鉴权对象", "count": 6}
        assert (
            run_cli([
                "--url", base_url,
                "--token-file", str(token_file),
                "call", "inspect_args", "-a", json.dumps(cli_payload),
            ])
            == 0
        )
        assert json.loads(capsys.readouterr().out) == cli_payload

        # 真实 MCP stdio 子进程持同一凭据文件端到端调用成功
        async def verify_auth_mcp():
            transport = StdioServerParameters(
                command=sys.executable,
                args=[
                    "-m", mcp_adapter.__name__,
                    "--url", base_url,
                    "--token-file", str(token_file),
                ],
            )
            async with Client(transport, read_timeout_seconds=10) as client:
                mcp_payload = {"name": "MCP鉴权", "count": 9}
                result = await client.call_tool("inspect_args", mcp_payload)
                assert result.is_error is False
                assert json.loads(result.content[0].text) == mcp_payload

        asyncio.run(verify_auth_mcp())
