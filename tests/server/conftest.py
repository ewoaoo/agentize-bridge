import json
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest

from agentize_bridge import AgentizeServer
from agentize_bridge._core.registry import clear, snapshot


@pytest.fixture(autouse=True)
def clean_registry():
    clear()
    yield
    clear()


@pytest.fixture
def server():
    instance = AgentizeServer()
    yield instance
    instance.close()


class QueueSubmitObserver:
    """只观测真实的 _queue.submit 调用，不替换或绕过生产调度逻辑。"""

    def __init__(self, server: AgentizeServer) -> None:
        self._cond = threading.Condition()
        self.count = 0
        original_submit = server._queue.submit

        def observed_submit(name: str, arguments: dict[str, Any]):
            future = original_submit(name, arguments)
            with self._cond:
                self.count += 1
                self._cond.notify_all()
            return future

        server._queue.submit = observed_submit  # type: ignore[method-assign]

    def wait_for(self, target: int, *, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self.count < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"等待入队数达到 {target} 超时（当前 {self.count}）")
                self._cond.wait(timeout=remaining)


class ServerFixtureHelper:
    """将进程内测试必须触碰的少量私有装载点集中隔离在唯一一处。"""

    def mount(
        self,
        server: AgentizeServer,
        *,
        guard: tuple[str, int] | None = None,
    ) -> AgentizeServer:
        server._commands.update(snapshot())
        if guard is not None:
            host, port = guard
            server._install_local_guard(host, port)
        return server

    def registered_schema(self, name: str) -> dict[str, Any]:
        """读取 Core 已编译的原始 Schema，供 HTTP 层验证无损透传。"""
        return snapshot()[name].input_schema

    def make_client(
        self,
        server: AgentizeServer,
        *,
        with_access_log: bool = False,
        base_url: str = "http://testserver",
    ) -> TestClient:
        app = server._http_app if with_access_log else server.fastapi_app
        return TestClient(app, base_url=base_url, raise_server_exceptions=False)

    def observe_queue(self, server: AgentizeServer) -> QueueSubmitObserver:
        return QueueSubmitObserver(server)

    async def asgi_post(
        self,
        server: AgentizeServer,
        path: str,
        payload: dict[str, Any],
        *,
        query: str = "",
    ) -> tuple[int, Any]:
        """纯 ASGI 3.0 POST 辅助函数，用于在单事件循环内并发驱动真实路由而无需额外依赖。"""
        body = json.dumps(payload).encode("utf-8")
        sent = False
        status_code = 0
        chunks: list[bytes] = []

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("ascii"),
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
            "client": ("127.0.0.1", 0),
            "server": ("testserver", 80),
        }
        await server.fastapi_app(scope, receive, send)
        raw = b"".join(chunks)
        return status_code, json.loads(raw) if raw else None


@pytest.fixture
def srv() -> ServerFixtureHelper:
    return ServerFixtureHelper()
