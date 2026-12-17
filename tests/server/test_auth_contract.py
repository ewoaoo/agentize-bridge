"""AgentizeServer 鉴权与本地凭据文件契约测试。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import stat
import threading

import pytest

from agentize_bridge import AgentizeServer, command
from agentize_bridge._server import bridge as bridge_module
from agentize_bridge._server import credentials as credentials_module
from agentize_bridge._server.credentials import load_or_create_credential


def _write_token_json(path: Path, payload: object, mode: int = 0o600) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, mode)


# ==================== 1. 公开构造入口拒绝非法 auth 配置 ====================

@pytest.mark.parametrize("bad_value", [
    timedelta(0),
    timedelta(seconds=-1),
    "30d",
    None,
    1,
])
def test_server_rejects_invalid_auth_setting(bad_value):
    with pytest.raises(ValueError):
        AgentizeServer(auth=bad_value)


# ==================== 2. 凭据文件生成、复用、轮换、并发收敛与安全底线 ====================

def test_load_or_create_creates_private_token_file_and_reuses_while_valid(tmp_path):
    path = tmp_path / "bridge-token.json"

    first = load_or_create_credential(path, timedelta(days=30))
    assert path.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["token"] == first.token
    assert len(first.token) >= 16 and first.token.isascii()
    assert datetime.fromisoformat(raw["issued_at"]) == first.issued_at
    assert first.issued_at.tzinfo == UTC

    # 未过期时无论保持、改无限期还是缩短为仍未过期的 TTL，都复用同一份凭据且不改写文件
    original_text = path.read_text(encoding="utf-8")
    assert load_or_create_credential(path, timedelta(days=30)) == first
    assert load_or_create_credential(path, None) == first
    assert load_or_create_credential(path, timedelta(days=7)) == first
    assert path.read_text(encoding="utf-8") == original_text


def test_load_or_create_rotates_expired_credential(tmp_path):
    path = tmp_path / "bridge-token.json"
    old_token = "old-token-0123456789abcdef"
    old_issued_at = datetime.now(UTC) - timedelta(days=10)
    _write_token_json(path, {"token": old_token, "issued_at": old_issued_at.isoformat()})

    # 30 天内仍有效：沿用旧凭据
    assert load_or_create_credential(path, timedelta(days=30)).token == old_token

    # 缩短为 7 天后已过期：自动轮换并落盘
    rotated = load_or_create_credential(path, timedelta(days=7))
    assert rotated.token != old_token
    assert rotated.issued_at > old_issued_at
    assert json.loads(path.read_text(encoding="utf-8"))["token"] == rotated.token


def test_load_or_create_concurrent_initialization_converges_on_single_token(tmp_path):
    path = tmp_path / "bridge-token.json"
    workers = 8
    barrier = threading.Barrier(workers)

    def init_once(_index: int):
        barrier.wait(timeout=5)
        return load_or_create_credential(path, timedelta(days=30))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(init_once, range(workers)))

    assert len({cred.token for cred in results}) == 1


@pytest.mark.parametrize("payload", [
    "not-json",
    {},
    {"token": "short", "issued_at": datetime.now(UTC).isoformat()},
    {"token": "has space 0123456789abcdef", "issued_at": datetime.now(UTC).isoformat()},
    {"token": "valid-token-0123456789abcdef", "issued_at": "2026-01-01T00:00:00"},
    {"token": "valid-token-0123456789abcdef", "issued_at": "invalid-date"},
])
def test_load_or_create_rejects_corrupted_file_and_preserves_it(tmp_path, payload):
    path = tmp_path / "bridge-token.json"
    content = payload if isinstance(payload, str) else json.dumps(payload)
    path.write_text(content, encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)

    with pytest.raises(ValueError):
        load_or_create_credential(path, timedelta(days=30))

    # 损坏现场不得被静默覆盖
    assert path.read_text(encoding="utf-8") == content


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permission & symlink checks")
def test_load_or_create_rejects_loose_permissions_and_symlinks(tmp_path):
    loose = tmp_path / "loose.json"
    _write_token_json(
        loose,
        {"token": "valid-token-0123456789abcdef", "issued_at": datetime.now(UTC).isoformat()},
        mode=0o644,
    )
    with pytest.raises(PermissionError):
        load_or_create_credential(loose, timedelta(days=30))

    real = tmp_path / "real.json"
    _write_token_json(
        real,
        {"token": "valid-token-0123456789abcdef", "issued_at": datetime.now(UTC).isoformat()},
        mode=0o600,
    )
    link = tmp_path / "link.json"
    link.symlink_to(real)
    with pytest.raises(OSError):
        load_or_create_credential(link, timedelta(days=30))


def test_load_or_create_rejects_directory_path(tmp_path):
    directory = tmp_path / "bridge-token.json"
    directory.mkdir()

    with pytest.raises((ValueError, IsADirectoryError, PermissionError)):
        load_or_create_credential(directory, timedelta(days=30))


# ==================== 3. HTTP Bearer 鉴权中间件、时效、顺序与脱敏 ====================

def test_server_default_disables_auth_and_creates_no_token_file(tmp_path, monkeypatch, srv):
    monkeypatch.chdir(tmp_path)

    with AgentizeServer() as server:
        client = srv.make_client(server)
        assert client.get("/health").status_code == 200
        assert client.get("/commands").status_code == 200

    assert not (tmp_path / "bridge-token.json").exists()


def test_server_auth_protects_all_endpoints_before_body_parsing(tmp_path, monkeypatch, srv):
    monkeypatch.chdir(tmp_path)
    calls: list[int] = []

    @command(name="ping")
    def ping(value: int) -> int:
        calls.append(value)
        return value + 1

    with AgentizeServer(auth=True) as server:
        srv.mount(server)
        token_path = tmp_path / "bridge-token.json"
        assert token_path.is_file()
        token = json.loads(token_path.read_text(encoding="utf-8"))["token"]
        client = srv.make_client(server)

        # 畸形请求体先拦 401（不进 422）；合法请求体仅因缺少/错误令牌也必须拦 401 且零副作用
        for method, path, kwargs in (
            ("GET", "/health", {}),
            ("GET", "/commands", {}),
            ("POST", "/command/ping", {"content": b"not-json"}),
            ("POST", "/command/ping", {"json": {"value": 1}}),
        ):
            resp = client.request(method, path, **kwargs)
            assert resp.status_code == 401
            assert resp.headers.get("www-authenticate") == "Bearer"
            assert resp.json().get("detail")

        # 错误 scheme / 错误 token / 重复 Authorization 头（携带合法请求体）均被拒绝且不执行命令
        assert client.post(
            "/command/ping", json={"value": 1}, headers={"Authorization": f"Basic {token}"}
        ).status_code == 401
        assert client.post(
            "/command/ping", json={"value": 1}, headers={"Authorization": "Bearer wrong-token"}
        ).status_code == 401
        assert client.post(
            "/command/ping",
            json={"value": 1},
            headers=[("Authorization", f"Bearer {token}"), ("Authorization", f"Bearer {token}")],
        ).status_code == 401
        assert calls == []

        # 有效 Bearer 令牌放行（scheme 大小写不敏感）
        headers = {"Authorization": f"bearer {token}"}
        assert client.get("/health", headers=headers).json() == {"status": "ok"}
        assert len(client.get("/commands", headers=headers).json()) == 1
        assert client.post("/command/ping", json={"value": 41}, headers=headers).json() == 42
        assert calls == [41]


def test_server_runtime_expiration_and_never_mode(tmp_path, monkeypatch, srv):
    monkeypatch.chdir(tmp_path)
    base_time = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)

    class FakeDateTime(datetime):
        current = base_time

        @classmethod
        def now(cls, tz=None):
            return cls.current if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(credentials_module, "datetime", FakeDateTime)
    monkeypatch.setattr(bridge_module, "datetime", FakeDateTime)

    with AgentizeServer(auth=timedelta(hours=1)) as server:
        token = json.loads((tmp_path / "bridge-token.json").read_text(encoding="utf-8"))["token"]
        client = srv.make_client(server)

        assert client.get("/health", headers={"Authorization": f"Bearer {token}"}).status_code == 200

        # 推进到过期点：有效令牌因过期被拒，错误令牌不得泄漏“已过期”状态
        FakeDateTime.current = base_time + timedelta(hours=1)
        expired_resp = client.get("/health", headers={"Authorization": f"Bearer {token}"})
        wrong_resp = client.get("/health", headers={"Authorization": "Bearer wrong-token-012345"})
        assert expired_resp.status_code == 401
        assert wrong_resp.status_code == 401
        assert expired_resp.json()["detail"] != wrong_resp.json()["detail"]

    # auth="never" 在长期推进后依然有效
    (tmp_path / "bridge-token.json").unlink()
    FakeDateTime.current = base_time
    with AgentizeServer(auth="never") as server:
        token = json.loads((tmp_path / "bridge-token.json").read_text(encoding="utf-8"))["token"]
        FakeDateTime.current = base_time + timedelta(days=3650)
        assert srv.make_client(server).get("/health", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_server_auth_access_log_never_leaks_attempted_token(tmp_path, monkeypatch, capsys, srv):
    monkeypatch.chdir(tmp_path)
    secret_attempt = "my-secret-attempt-token-12345"

    with AgentizeServer(auth=True) as server:
        with srv.make_client(server, with_access_log=True) as client:
            resp = client.get("/health", headers={"Authorization": f"Bearer {secret_attempt}"})

    assert resp.status_code == 401
    line, = capsys.readouterr().out.splitlines()
    assert line.startswith("WARNING:")
    assert '"GET /health" 401' in line
    assert secret_attempt not in line


def test_local_guard_runs_before_token_auth(tmp_path, monkeypatch, srv):
    monkeypatch.chdir(tmp_path)

    with AgentizeServer(auth=True) as server:
        srv.mount(server, guard=("127.0.0.1", 8765))
        client = srv.make_client(server, base_url="http://127.0.0.1:8765")

        # 跨站 Origin 在鉴权前先被 403 拦截
        assert client.get("/health", headers={"Origin": "http://evil.example.com"}).status_code == 403
        # 合法本地请求未带令牌返回 401
        assert client.get("/health").status_code == 401
