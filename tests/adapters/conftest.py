import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from email.message import Message
from io import BytesIO
import json
import sys
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
import pytest

from agentize_bridge._adapters import bridge_client as bridge_client_module
from agentize_bridge._adapters import mcp_server as mcp_adapter


@pytest.fixture(autouse=True)
def clean_bridge_env(monkeypatch):
    """隔离宿主机环境变量，避免本地配置污染适配器测试。"""
    monkeypatch.delenv("AGENTIZE_BRIDGE_URL", raising=False)
    monkeypatch.delenv("AGENTIZE_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("AGENTIZE_BRIDGE_TOKEN_FILE", raising=False)


@dataclass(frozen=True)
class RecordedRequest:
    method: str
    url: str
    base_url: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    unredirected_headers: dict[str, str]
    body_bytes: bytes | None
    json_body: Any
    socket_timeout: float | None


@dataclass(frozen=True)
class WireResponse:
    status: int = 200
    body: bytes = b""
    headers: tuple[tuple[str, str], ...] = ()


class _FakeHTTPResponse:
    def __init__(self, body: bytes, headers: tuple[tuple[str, str], ...]):
        self._buffer = BytesIO(body)
        self.headers = Message()
        for name, value in headers:
            self.headers[name] = value

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size: int = -1) -> bytes:
        return self._buffer.read(size)


class FakeHttpWire:
    """纯内存 HTTP 线协议桩：只在底层 urlopen 边界拦截，让 CLI/MCP 跑完整生产代码。"""

    def __init__(self) -> None:
        self.requests: list[RecordedRequest] = []
        self._routes: dict[tuple[str, str], Any] = {}
        self._default: Any = None

    @staticmethod
    def json(data: Any, *, status: int = 200, headers: tuple[tuple[str, str], ...] = ()) -> WireResponse:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        return WireResponse(
            status=status,
            body=body,
            headers=(("Content-Type", "application/json"), *headers),
        )

    @staticmethod
    def binary(
        data: bytes,
        *,
        media_type: str = "application/octet-stream",
        status: int = 200,
        headers: tuple[tuple[str, str], ...] = (),
    ) -> WireResponse:
        return WireResponse(
            status=status,
            body=data,
            headers=(("Content-Type", media_type), *headers),
        )

    @staticmethod
    def raw(
        body: bytes,
        *,
        status: int = 200,
        headers: tuple[tuple[str, str], ...] = (),
    ) -> WireResponse:
        return WireResponse(status=status, body=body, headers=headers)

    def on(self, method: str, path: str, responder: WireResponse | Exception | Callable[[RecordedRequest], Any]) -> None:
        self._routes[(method.upper(), path)] = responder

    def on_any(self, responder: WireResponse | Exception | Callable[[RecordedRequest], Any]) -> None:
        self._default = responder

    def handle(self, request, timeout: float | None = None):
        split = urlsplit(request.full_url)
        headers = {k.lower(): v for k, v in request.header_items()}
        unredirected_headers = {k.lower(): v for k, v in request.unredirected_hdrs.items()}
        body_bytes = request.data
        json_body = None
        if body_bytes is not None:
            with suppress(ValueError):
                json_body = json.loads(body_bytes.decode("utf-8"))

        recorded = RecordedRequest(
            method=request.get_method().upper(),
            url=request.full_url,
            base_url=f"{split.scheme}://{split.netloc}",
            path=split.path,
            query=parse_qs(split.query),
            headers=headers,
            unredirected_headers=unredirected_headers,
            body_bytes=body_bytes,
            json_body=json_body,
            socket_timeout=timeout,
        )
        self.requests.append(recorded)

        responder = self._routes.get((recorded.method, recorded.path), self._default)
        if responder is None:
            raise AssertionError(f"未预期的 HTTP 请求: {recorded.method} {recorded.url}")

        result = responder(recorded) if callable(responder) else responder
        if isinstance(result, BaseException):
            raise result

        if result.status >= 400:
            hdrs = Message()
            for name, value in result.headers:
                hdrs[name] = value
            raise HTTPError(
                url=request.full_url,
                code=result.status,
                msg="HTTP Error",
                hdrs=hdrs,
                fp=BytesIO(result.body),
            )

        return _FakeHTTPResponse(result.body, result.headers)


@pytest.fixture
def wire(monkeypatch) -> FakeHttpWire:
    stub = FakeHttpWire()
    monkeypatch.setattr(bridge_client_module, "urlopen", stub.handle)
    return stub


@pytest.fixture
def run_mcp(wire, monkeypatch):
    """通过真实 mcp_server.main() + 内存 stdio 流驱动完整 MCP 协议会话。"""

    def _run(argv: list[str], action):
        async def scenario():
            captured_coro = None

            def capture_coro(coro):
                nonlocal captured_coro
                captured_coro = coro

            with monkeypatch.context() as patch:
                patch.setattr(sys, "argv", ["agentize-bridge-mcp", *argv])
                patch.setattr(mcp_adapter.asyncio, "run", capture_coro)
                mcp_adapter.main()
            assert captured_coro is not None

            async with create_client_server_memory_streams() as (
                (client_read, client_write),
                (server_read, server_write),
            ):
                @asynccontextmanager
                async def fake_stdio():
                    yield server_read, server_write

                with monkeypatch.context() as patch:
                    patch.setattr(mcp_adapter, "stdio_server", fake_stdio)
                    server_task = asyncio.create_task(captured_coro)
                    try:
                        async with ClientSession(client_read, client_write) as session:
                            await session.initialize()
                            result = await action(session)
                        await client_write.aclose()
                        await asyncio.wait_for(server_task, timeout=5)
                        return result
                    finally:
                        if not server_task.done():
                            server_task.cancel()
                            with suppress(BaseException):
                                await server_task

        try:
            return asyncio.run(scenario())
        except BaseExceptionGroup as group:
            exc: BaseException = group
            while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
                exc = exc.exceptions[0]
            raise exc from None

    return _run
