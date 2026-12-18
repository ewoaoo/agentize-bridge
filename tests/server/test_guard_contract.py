"""Host / Origin 本地安全守卫契约测试。"""
import pytest

from agentize_bridge import command

HOST = "127.0.0.1"
PORT = 8765
DEFAULT_BASE_URL = f"http://{HOST}:{PORT}"


@pytest.fixture
def guarded(server, srv):
    calls: list[int] = []

    @command(name="ping")
    def ping() -> str:
        calls.append(1)
        return "pong"

    srv.mount(server, guard=(HOST, PORT))
    return server, calls


@pytest.mark.parametrize("base_url", [
    "http://127.0.0.1:8765",
    "http://localhost:8765",
    "http://127.0.0.1",
    "http://localhost",
])
def test_allowed_hosts_pass(guarded, srv, base_url):
    server, _ = guarded
    assert srv.make_client(server, base_url=base_url).get("/health").status_code == 200


@pytest.mark.parametrize("base_url", [
    "http://evil.example.com",
    "http://evil.example.com:8765",
    "http://127.0.0.1.evil.com:8765",
])
def test_foreign_host_is_rejected_before_command_runs(guarded, srv, base_url):
    server, calls = guarded

    response = srv.make_client(server, base_url=base_url).post("/command/ping", json={})

    assert response.status_code == 400
    assert calls == []


@pytest.mark.parametrize("origin", [
    "http://127.0.0.1:8765",
    "http://localhost:8765",
])
def test_same_origin_is_allowed(guarded, srv, origin):
    server, calls = guarded

    response = srv.make_client(server, base_url=DEFAULT_BASE_URL).post(
        "/command/ping",
        json={},
        headers={"Origin": origin},
    )

    assert response.status_code == 200
    assert response.json() == "pong"
    assert calls == [1]


@pytest.mark.parametrize("origin", [
    "http://evil.example.com",
    "http://127.0.0.1:9999",
    "https://127.0.0.1:8765",
    "null",
])
def test_foreign_origin_is_rejected_before_command_runs(guarded, srv, origin):
    server, calls = guarded

    response = srv.make_client(server, base_url=DEFAULT_BASE_URL).post(
        "/command/ping",
        json={},
        headers={"Origin": origin},
    )

    assert response.status_code == 403
    assert calls == []


def test_request_without_origin_is_allowed(guarded, srv):
    """CLI、curl、MCP 适配器均不带 Origin 头。"""
    server, calls = guarded

    response = srv.make_client(server, base_url=DEFAULT_BASE_URL).post("/command/ping", json={})

    assert response.status_code == 200
    assert calls == [1]
