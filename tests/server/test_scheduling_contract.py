import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

from agentize_bridge import AgentizeServer, command


# ==================== 1. worker 与 main 线程归属契约 ====================

def test_worker_command_runs_outside_host_and_event_loop_threads_without_run_pending(server, srv):
    @command(thread="worker")
    def sync_tid() -> int:
        return threading.get_ident()

    @command(thread="worker")
    async def async_tid(a: int, b: int) -> dict:
        await asyncio.sleep(0)
        return {"tid": threading.get_ident(), "sum": a + b}

    srv.mount(server)

    async def scenario():
        loop_tid = threading.get_ident()
        s_sync, sync_body = await srv.asgi_post(server, "/command/sync_tid", {})
        s_async, async_body = await srv.asgi_post(server, "/command/async_tid", {"a": 10, "b": 20})
        return loop_tid, s_sync, sync_body, s_async, async_body

    loop_tid, s_sync, sync_body, s_async, async_body = asyncio.run(scenario())

    assert s_sync == 200
    assert sync_body != loop_tid
    assert s_async == 200
    assert async_body["sum"] == 30
    assert async_body["tid"] != loop_tid


def test_main_command_waits_for_run_pending_and_runs_on_consumer_thread(server, srv):
    recorded_tids: list[int] = []

    @command(thread="main")
    def work(x: int) -> int:
        recorded_tids.append(threading.get_ident())
        return x + 1

    srv.mount(server)
    observer = srv.observe_queue(server)
    client = srv.make_client(server)

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            http_future = pool.submit(client.post, "/command/work", json={"x": 41})

            # 确认真实 HTTP 请求已入队，且未调用 run_pending 前命令无任何副作用
            observer.wait_for(1)
            assert recorded_tids == []
            assert not http_future.done()

            consumer_tid = threading.get_ident()
            assert server.run_pending() == 1

            response = http_future.result(timeout=2)
        finally:
            server.close()

    assert response.status_code == 200
    assert response.json() == 42
    assert recorded_tids == [consumer_tid]


# ==================== 2. run_pending 的限流、顺序、单条失败隔离与空队列 ====================

def test_run_pending_empty_returns_zero(server):
    assert server.run_pending() == 0


def test_run_pending_respects_limit_preserves_execution_trace_and_isolates_failures(server, srv):
    trace: list[int] = []

    @command(thread="main")
    def step(value: int) -> int:
        trace.append(value)
        if value == 1:
            raise ValueError("step-1-failed")
        return value * 10

    srv.mount(server)
    observer = srv.observe_queue(server)
    client = srv.make_client(server)

    with ThreadPoolExecutor(max_workers=3) as pool:
        try:
            # 逐条确认已入队，保证到达顺序确定为 1, 2, 3
            f1 = pool.submit(client.post, "/command/step", json={"value": 1})
            observer.wait_for(1)
            f2 = pool.submit(client.post, "/command/step", json={"value": 2})
            observer.wait_for(2)
            f3 = pool.submit(client.post, "/command/step", json={"value": 3})
            observer.wait_for(3)

            assert trace == []

            # 第 1 条失败、第 2 条成功、第 3 条等待：将“遇错继续”和“limit=2 上限”两个判错条件解耦
            assert server.run_pending(limit=2) == 2
            assert trace == [1, 2]
            r1 = f1.result(timeout=2)
            assert r1.status_code == 500
            assert "step-1-failed" in str(r1.json().get("detail", ""))
            assert f2.result(timeout=2).json() == 20
            assert not f3.done()

            # 再次消费剩余 1 条
            assert server.run_pending() == 1
            assert trace == [1, 2, 3]
            assert f3.result(timeout=2).json() == 30
        finally:
            server.close()


# ==================== 3. 超时取消语义（排队超时 vs 运行中超时，装饰器默认 vs 查询覆盖） ====================

@pytest.mark.parametrize(("decorator_timeout", "survivor_query", "expiring_query"), [
    pytest.param(0.08, "?timeout=5", "", id="query-extends-decorator-default"),
    pytest.param(5.0, "", "?timeout=0.08", id="query-shortens-decorator-default"),
])
def test_queued_main_timeout_override_cancels_only_expired_request(
    server, srv, decorator_timeout, survivor_query, expiring_query
):
    executed: list[str] = []

    @command(thread="main", timeout=decorator_timeout)
    def delayed(label: str) -> str:
        executed.append(label)
        return f"done:{label}"

    srv.mount(server)
    observer = srv.observe_queue(server)
    client = srv.make_client(server)

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            # 两个请求入队同一命令：较短的先 504 取消，较长的保持挂起并最终成功执行
            survivor = pool.submit(
                client.post, f"/command/delayed{survivor_query}", json={"label": "survivor"}
            )
            observer.wait_for(1)
            expiring = pool.submit(
                client.post, f"/command/delayed{expiring_query}", json={"label": "expiring"}
            )
            observer.wait_for(2)

            expired_resp = expiring.result(timeout=2)
            assert expired_resp.status_code == 504
            assert not survivor.done()
            assert executed == []

            # 恢复消费：仅存活请求执行一次，已超时请求绝不执行
            assert server.run_pending() == 1
            survivor_resp = survivor.result(timeout=2)
            assert survivor_resp.status_code == 200
            assert survivor_resp.json() == "done:survivor"
            assert executed == ["survivor"]
        finally:
            server.close()


def test_running_worker_timeout_returns_504_but_allows_started_command_to_finish_once(server, srv):
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    calls = 0

    @command(thread="worker")
    def slow() -> str:
        nonlocal calls
        calls += 1
        started.set()
        assert release.wait(timeout=5)
        finished.set()
        return "done"

    srv.mount(server)
    client = srv.make_client(server)

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            http_future = pool.submit(client.post, "/command/slow?timeout=0.1", json={})
            # 明确确认命令已经开始执行，再等待其返回 504
            assert started.wait(timeout=2)
            response = http_future.result(timeout=2)
            assert response.status_code == 504
            assert not finished.is_set()
        finally:
            release.set()

    assert finished.wait(timeout=2)
    assert calls == 1


# ==================== 4. 队列满容 503 与关闭生命周期 ====================

def test_main_queue_overflow_returns_503_immediately_without_running_command(server, srv):
    calls = 0

    @command(thread="main")
    def hold() -> str:
        nonlocal calls
        calls += 1
        return "done"

    srv.mount(server)
    observer = srv.observe_queue(server)

    async def scenario():
        pending: list[asyncio.Task[tuple[int, object]]] = []
        overflow_status: int | None = None
        try:
            # 逐条确认已入队直至触发容量上限（不把默认容量常数 64 写死在测试中）
            for _ in range(256):
                expected_queued = observer.count + 1
                task = asyncio.create_task(
                    srv.asgi_post(server, "/command/hold", {}, query="timeout=30")
                )
                deadline = time.monotonic() + 5.0
                while not task.done() and observer.count < expected_queued:
                    assert time.monotonic() < deadline, "等待请求入队或触发 503 超时"
                    await asyncio.sleep(0)
                if task.done():
                    overflow_status, _ = await task
                    break
                pending.append(task)
        finally:
            # 关闭服务立即唤醒所有挂起请求，不等待超时
            server.close()
            if pending:
                await asyncio.gather(*pending)

        return len(pending), overflow_status

    queued_count, overflow_status = asyncio.run(scenario())

    assert queued_count > 0
    assert overflow_status == 503
    assert calls == 0


def test_close_fails_queued_main_request_immediately_rejects_new_requests_and_is_idempotent(
    server, srv
):
    calls = 0

    @command(thread="main", timeout=30)
    def pending_task() -> str:
        nonlocal calls
        calls += 1
        return "done"

    @command(thread="worker")
    def ping() -> str:
        return "pong"

    srv.mount(server)
    observer = srv.observe_queue(server)
    client = srv.make_client(server)

    with ThreadPoolExecutor(max_workers=1) as pool:
        queued_future = pool.submit(client.post, "/command/pending_task", json={})
        observer.wait_for(1)

        # 关闭必须立即让排队中的 main 请求以 503 失败（不等待 30s 超时）
        server.close()
        queued_response = queued_future.result(timeout=2)

    assert queued_response.status_code == 503
    assert calls == 0
    assert server.run_pending() == 0

    # 关闭后新请求返回 503，重复 close 安全
    assert client.post("/command/ping", json={}).status_code == 503
    server.close()
    assert server.run_pending() == 0


def test_context_manager_closes_server_on_exit(srv):
    @command(thread="worker")
    def ping() -> str:
        return "pong"

    with AgentizeServer() as server:
        srv.mount(server)
        client = srv.make_client(server)
        assert client.post("/command/ping", json={}).status_code == 200

    assert client.post("/command/ping", json={}).status_code == 503


# ==================== 5. 白盒并发探针（依赖锁时序注入，重构锁实现时可同步调整） ====================

def test_close_during_in_flight_submit_does_not_hang_or_execute(server, srv, monkeypatch):
    calls = 0

    @command(thread="main", timeout=10)
    def task() -> str:
        nonlocal calls
        calls += 1
        return "done"

    srv.mount(server)
    entered = threading.Event()
    release = threading.Event()
    original_submit = server._queue.submit

    def slow_submit(name, arguments):
        entered.set()
        assert release.wait(timeout=2)
        return original_submit(name, arguments)

    monkeypatch.setattr(server._queue, "submit", slow_submit)

    client = srv.make_client(server)
    responses: list = []

    def invoke():
        responses.append(client.post("/command/task", json={}))

    caller = threading.Thread(target=invoke)
    caller.start()
    assert entered.wait(timeout=2)

    closer = threading.Thread(target=server.close)
    closer.start()
    release.set()

    caller.join(timeout=2)
    closer.join(timeout=2)

    assert not caller.is_alive()
    assert not closer.is_alive()
    assert len(responses) == 1
    assert responses[0].status_code == 503
    assert calls == 0
