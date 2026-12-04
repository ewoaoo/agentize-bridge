import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread, get_ident

import pytest
from fastapi.testclient import TestClient

from agentize_bridge import BinaryResult
from agentize_bridge._server.bridge import AgentizeServer, ServerClosedError
from agentize_bridge._runtime.executor import (
    CommandExecutionError,
    CommandNotFoundError,
)
from agentize_bridge._core.registry import command, snapshot, clear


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


@pytest.fixture
def client(server):
    return TestClient(server.fastapi_app, raise_server_exceptions=False)


class GreeterForServerTest:
    def __init__(self, prefix: str):
        self.prefix = prefix

    def greet(self, name: str) -> str:
        return f"{self.prefix}, {name}"


# -------------------- 命令注册 --------------------

def test_register_command(server):
    @command()
    def greet(name: str):
        return f"Hello, {name}"

    server._commands.update(snapshot())

    assert "greet" in server._commands
    assert server._commands["greet"].fn is greet


def test_register_command_with_custom_options(server):
    @command(
        name="custom-greet",
        description="Custom greeting",
        thread="worker",
        timeout=5.0
    )
    def greet(name: str):
        return f"Hello, {name}"

    server._commands.update(snapshot())
    cmd = server._commands["custom-greet"]

    assert cmd.fn is greet
    assert cmd.description == "Custom greeting"
    assert cmd.thread == "worker"
    assert cmd.timeout == 5.0


def test_register_command_uses_docstring(server):
    @command()
    def greet(name: str):
        """Greet someone."""
        return f"Hello, {name}"

    server._commands.update(snapshot())

    assert server._commands["greet"].description == "Greet someone."


def test_register_command_rejects_duplicate_name(server):
    @command(name="duplicate")
    def first():
        pass

    with pytest.raises(ValueError, match="已经被注册"):
        @command(name="duplicate")
        def second():
            pass


def test_register_command_rejects_invalid_command(server):
    with pytest.raises(ValueError, match="无效的命令名称"):
        @command(name="invalid name")
        def process():
            pass


# -------------------- 命令列表与健康检查 --------------------

def test_health_endpoint(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_list_commands_endpoint(server, client):
    @command(description="Add two numbers")
    def add(a: int, b: int):
        return a + b

    server._commands.update(snapshot())
    response = client.get("/commands")

    assert response.status_code == 200

    commands = response.json()
    assert len(commands) == 1
    assert commands[0]["name"] == "add"
    assert commands[0]["description"] == "Add two numbers"
    assert commands[0]["thread"] == "worker"
    assert commands[0]["input_schema"]["required"] == ["a", "b"]


def test_list_commands_returns_empty_list(client):
    response = client.get("/commands")

    assert response.status_code == 200
    assert response.json() == []


# -------------------- worker 命令执行 --------------------

def test_dispatch_worker_command_returns_result(server):
    @command(thread="worker")
    def add(a: int, b: int):
        return a + b

    server._commands.update(snapshot())
    result = asyncio.run(server._dispatch("add", {"a": 2, "b": 3}, timeout=2))

    assert result == 5


def test_worker_command_runs_in_worker_thread(server):
    main_thread_id = get_ident()

    @command(thread="worker")
    def get_thread_id():
        return get_ident()

    server._commands.update(snapshot())
    worker_thread_id = asyncio.run(server._dispatch("get_thread_id", {}, timeout=2))

    assert worker_thread_id != main_thread_id


def test_dispatch_worker_command_wraps_execution_error(server):
    @command(thread="worker")
    def fail():
        raise ValueError("test failure")

    server._commands.update(snapshot())
    with pytest.raises(CommandExecutionError, match="test failure"):
        asyncio.run(server._dispatch("fail", {}, timeout=2))


# -------------------- main 命令调度 --------------------

def test_dispatch_main_command_waits_for_run_pending(server):
    @command(thread="main")
    def add(a: int, b: int):
        return a + b

    server._commands.update(snapshot())

    def run_dispatch():
        return asyncio.run(server._dispatch("add", {"a": 2, "b": 3}, timeout=2))

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run_dispatch)

        deadline = time.monotonic() + 1
        while server._queue.qsize() == 0:
            if time.monotonic() >= deadline:
                pytest.fail("命令没有进入队列")
            time.sleep(0.001)

        assert not future.done()

        processed = server.run_pending()

        assert processed == 1
        assert future.result(timeout=1) == 5


def test_run_pending_respects_limit(server):
    @command()
    def identity(value: int):
        return value

    server._commands.update(snapshot())

    futures = [
        server._queue.submit("identity", {"value": value})
        for value in range(3)
    ]

    assert server.run_pending(limit=2) == 2
    assert futures[0].result() == 0
    assert futures[1].result() == 1
    assert not futures[2].done()

    assert server.run_pending() == 1
    assert futures[2].result() == 2


def test_run_pending_returns_zero_when_queue_is_empty(server):
    assert server.run_pending() == 0


def test_run_pending_handles_unknown_command(server):
    future = server._queue.submit("missing", {})

    assert server.run_pending() == 1

    with pytest.raises(CommandNotFoundError, match="找不到命令"):
        future.result()


def test_run_pending_handles_command_execution_error(server):
    @command()
    def fail():
        raise ValueError("test failure")

    server._commands.update(snapshot())
    future = server._queue.submit("fail", {})

    assert server.run_pending() == 1

    with pytest.raises(CommandExecutionError, match="test failure"):
        future.result()


def test_run_pending_preserves_result_order(server):
    @command()
    def identity(value: int):
        return value

    server._commands.update(snapshot())
    futures = [
        server._queue.submit("identity", {"value": value})
        for value in range(3)
    ]

    assert server.run_pending() == 3
    assert [future.result() for future in futures] == [0, 1, 2]


# -------------------- HTTP 命令调用 --------------------

def test_http_execute_worker_command(server, client):
    @command(thread="worker")
    def add(a: int, b: int):
        return a + b

    server._commands.update(snapshot())
    response = client.post(
        "/command/add",
        json={"a": 2, "b": 3},
    )

    assert response.status_code == 200
    assert response.json() == 5


def test_http_execute_returns_raw_binary_result(server, client):
    content = b"\x00\xff"

    @command()
    def export() -> BinaryResult:
        return BinaryResult(content)

    server._commands.update(snapshot())
    response = client.post("/command/export", json={})

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.content == content


def test_http_rejects_unacceptable_output_before_dispatch(server, capsys):
    calls = []

    @command()
    def export() -> BinaryResult:
        calls.append("export")
        return BinaryResult(b"data", media_type="image/png")

    server._commands.update(snapshot())
    with TestClient(server._http_app) as client:
        response = client.post("/command/export", json={}, headers={"Accept": "application/json"})
        assert client.get("/commands").json()[0]["output"] == {"kind": "binary"}

    message = "请求已收到，但客户端只接收 JSON，二进制文件未保存"
    assert response.status_code == 406
    assert calls == []
    assert response.json()["detail"] == message
    warning, = capsys.readouterr().out.splitlines()
    assert warning.startswith("WARNING:")
    assert '"POST /command/export" 406' in warning
    assert warning.endswith(f" | {message}")


def test_http_checks_actual_output_type_for_mixed_return(server, client):
    @command()
    def export() -> BinaryResult | dict:
        return BinaryResult(b"data", media_type="image/png")

    server._commands.update(snapshot())
    response = client.post(
        "/command/export", json={}, headers={"Accept": "image/png;q=0, image/*;q=0.8"},
    )

    assert response.status_code == 406
    assert response.json()["detail"] == "请求已收到，但客户端不接收 image/png，文件未保存"
    assert client.get("/commands").json()[0]["output"] == {"kind": "unknown"}
    accepted = client.post("/command/export", json={}, headers={"Accept": "image/*;q=0.8"})
    assert accepted.status_code == 200
    assert accepted.content == b"data"


def test_http_execute_unknown_command(client):
    response = client.post(
        "/command/missing",
        json={},
    )

    assert response.status_code == 404
    assert "找不到命令" in response.json()["detail"]


def test_http_execute_command_with_missing_argument(server, client):
    @command(thread="worker")
    def greet(name: str):
        return f"Hello, {name}"

    server._commands.update(snapshot())
    response = client.post(
        "/command/greet",
        json={},
    )

    assert response.status_code == 422


def test_http_execute_command_with_extra_argument(server, client):
    @command(thread="worker")
    def greet(name: str):
        return f"Hello, {name}"

    server._commands.update(snapshot())
    response = client.post(
        "/command/greet",
        json={"name": "Alice", "extra": True},
    )

    assert response.status_code == 422


def test_http_execute_command_with_invalid_body(server, client):
    @command(thread="worker")
    def greet(name: str):
        return f"Hello, {name}"

    response = client.post(
        "/command/greet",
        json=["Alice"],
    )

    assert response.status_code == 422


def test_http_execute_command_with_timeout(server, client):
    @command(thread="worker")
    def slow():
        time.sleep(0.1)
        return "done"

    server._commands.update(snapshot())
    response = client.post(
        "/command/slow?timeout=0.01",
        json={},
    )

    assert response.status_code == 504
    assert response.json()["detail"] == "command 'slow' timed out"


def test_http_execute_command_rejects_nonpositive_timeout(server, client):
    @command(thread="worker")
    def process():
        return "done"

    response = client.post(
        "/command/process?timeout=0",
        json={},
    )

    assert response.status_code == 422


# -------------------- 生命周期 --------------------

def test_dispatch_rejects_calls_after_close():
    server = AgentizeServer()
    server.close()

    with pytest.raises(ServerClosedError, match="已经关闭"):
        asyncio.run(server._dispatch("missing", {}))


def test_run_pending_returns_zero_after_close():
    server = AgentizeServer()
    server.close()

    assert server.run_pending() == 0


def test_run_pending_does_not_consume_requests_after_close(server):
    @command()
    def task():
        return "done"

    future = server._queue.submit("task", {})
    server.close()

    assert server.run_pending() == 0
    with pytest.raises(ServerClosedError, match="已关闭"):
        future.result(timeout=1)


def test_close_fails_queued_main_request(server):
    @command(thread="main")
    def task():
        return "done"

    future = server._queue.submit("task", {})
    server.close()

    with pytest.raises(ServerClosedError, match="已关闭"):
        future.result(timeout=1)


def test_http_returns_503_after_close(server, client):
    @command(thread="worker")
    def ping():
        return "pong"

    server.close()

    response = client.post("/command/ping", json={})

    assert response.status_code == 503
    assert "关闭" in response.json()["detail"]


def test_close_during_in_flight_dispatch_does_not_hang(server, monkeypatch):
    @command(thread="main")
    def task():
        return "done"

    server._commands.update(snapshot())
    entered = Event()
    release = Event()
    original_submit = server._queue.submit

    def slow_submit(name, arguments):
        entered.set()
        assert release.wait(2)
        return original_submit(name, arguments)

    monkeypatch.setattr(server._queue, "submit", slow_submit)

    errors = []

    def dispatch():
        try:
            asyncio.run(server._dispatch("task", {}, timeout=2))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    caller = Thread(target=dispatch)
    caller.start()
    assert entered.wait(1)

    closer = Thread(target=server.close)
    closer.start()
    release.set()

    caller.join(timeout=2)
    closer.join(timeout=2)

    assert not caller.is_alive()
    assert not closer.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], ServerClosedError)


def test_close_is_idempotent(server):
    server.close()
    server.close()

    assert server._closed


def test_command_registration_does_not_start_http_server(server):
    @command()
    def process():
        pass

    assert server._http_server is None
    assert server._http_thread is None


# -------------------- DI 容器集成 --------------------

def test_http_execute_injected_command(server, client):
    # 1. 向 Server 的容器注册实例（依赖类名）
    server.container.register("GreeterForServerTest", GreeterForServerTest("Hello"))

    # 2. 直接把未绑定的方法注册为指令
    command(name="injected_greet")(GreeterForServerTest.greet)
    server._commands.update(snapshot())

    # 3. 客户端无需感知 self
    response = client.post("/command/injected_greet", json={"name": "Alice"})

    assert response.status_code == 200
    assert response.json() == "Hello, Alice"


# -------------------- 异步命令调度边界 --------------------

def test_http_execute_async_worker_command(server, client):
    @command(thread="worker")
    async def async_add(a: int, b: int):
        import asyncio
        await asyncio.sleep(0.01)
        return a + b

    server._commands.update(snapshot())
    response = client.post(
        "/command/async_add",
        json={"a": 10, "b": 20},
    )

    assert response.status_code == 200
    assert response.json() == 30


def test_register_async_command_on_main_thread_rejected(server):
    with pytest.raises(TypeError, match="异步命令不能使用 thread='main'"):
        @command(thread="main")
        async def invalid_async():
            pass
