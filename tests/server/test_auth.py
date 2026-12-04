"""AgentizeServer 鉴权与本地凭据文件测试。"""
import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentize_bridge._core.registry import clear, command, snapshot
from agentize_bridge._server import bridge as bridge_module
from agentize_bridge._server import credentials as credentials_module
from agentize_bridge._server.bridge import AgentizeServer
from agentize_bridge._server.credentials import (
    DEFAULT_TOKEN_TTL,
    load_or_create_credential,
    parse_auth_setting,
)


@pytest.fixture(autouse=True)
def clean_registry():
    clear()
    yield
    clear()


def _write_token_json(path: Path, payload: object, mode: int = 0o600) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, mode)


# -------------------- auth 参数解析 --------------------

def test_parse_auth_setting_variants():
    assert parse_auth_setting(False) == (False, None)
    assert parse_auth_setting(True) == (True, DEFAULT_TOKEN_TTL)
    assert parse_auth_setting("never") == (True, None)
    assert parse_auth_setting(timedelta(days=7)) == (True, timedelta(days=7))


@pytest.mark.parametrize("bad_value", [
    timedelta(0),
    timedelta(seconds=-1),
    "30d",
    "",
    None,
    1,
    30,
])
def test_parse_auth_setting_rejects_invalid_values(bad_value):
    with pytest.raises(ValueError):
        parse_auth_setting(bad_value)


# -------------------- 凭据文件生成、复用、轮换与安全校验 --------------------

def test_load_or_create_creates_private_token_file(tmp_path):
    path = tmp_path / "bridge-token.json"

    credential = load_or_create_credential(path, DEFAULT_TOKEN_TTL)

    assert path.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["token"] == credential.token
    assert len(credential.token) >= 32
    assert datetime.fromisoformat(raw["issued_at"]) == credential.issued_at
    assert credential.issued_at.tzinfo == UTC


def test_load_or_create_reuses_valid_credential_without_rewriting(tmp_path):
    path = tmp_path / "bridge-token.json"
    first = load_or_create_credential(path, timedelta(days=30))
    original_text = path.read_text(encoding="utf-8")

    # 保持 30 天或切换为无限期、或缩短为仍未过期的 7 天，都应复用同一份凭据且不改写文件
    assert load_or_create_credential(path, timedelta(days=30)) == first
    assert load_or_create_credential(path, None) == first
    assert load_or_create_credential(path, timedelta(days=7)) == first
    assert path.read_text(encoding="utf-8") == original_text


def test_load_or_create_rotates_expired_credential_on_startup(tmp_path):
    path = tmp_path / "bridge-token.json"
    old_token = "old-token-0123456789abcdef"
    old_issued_at = datetime.now(UTC) - timedelta(days=10)
    _write_token_json(path, {"token": old_token, "issued_at": old_issued_at.isoformat()})

    # 30 天仍有效：沿用旧凭据
    reused = load_or_create_credential(path, timedelta(days=30))
    assert reused.token == old_token

    # 启动时覆盖为 7 天：已过期，应自动轮换为新凭据
    rotated = load_or_create_credential(path, timedelta(days=7))
    assert rotated.token != old_token
    assert rotated.issued_at > old_issued_at
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["token"] == rotated.token


def test_load_or_create_concurrent_initialization_converges_on_single_token(tmp_path):
    path = tmp_path / "bridge-token.json"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: load_or_create_credential(path, timedelta(days=30)), range(8)))

    tokens = {cred.token for cred in results}
    assert len(tokens) == 1


@pytest.mark.parametrize("payload", [
    "not-json",
    {},
    {"token": "short", "issued_at": datetime.now(UTC).isoformat()},
    {"token": "has space 0123456789abcdef", "issued_at": datetime.now(UTC).isoformat()},
    {"token": "valid-token-0123456789abcdef", "issued_at": "2026-01-01T00:00:00"},  # 无时区
    {"token": "valid-token-0123456789abcdef", "issued_at": "invalid-date"},
])
def test_load_or_create_rejects_corrupted_file_and_preserves_it(tmp_path, payload):
    path = tmp_path / "bridge-token.json"
    content = payload if isinstance(payload, str) else json.dumps(payload)
    path.write_text(content, encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)

    with pytest.raises(ValueError, match="格式无效"):
        load_or_create_credential(path, timedelta(days=30))

    # 损坏文件保留现场供排查
    assert path.read_text(encoding="utf-8") == content


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permission & symlink checks")
def test_load_or_create_rejects_loose_permissions_and_symlinks(tmp_path):
    loose = tmp_path / "loose.json"
    _write_token_json(
        loose,
        {"token": "valid-token-0123456789abcdef", "issued_at": datetime.now(UTC).isoformat()},
        mode=0o644,
    )
    with pytest.raises(PermissionError, match="禁止其他账户访问"):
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


# -------------------- AgentizeServer HTTP 鉴权中间件 --------------------

def test_server_default_disables_auth_and_creates_no_token_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    with AgentizeServer() as server:
        client = TestClient(server.fastapi_app)
        assert client.get("/health").status_code == 200
        assert client.get("/commands").status_code == 200

    assert not (tmp_path / "bridge-token.json").exists()


def test_server_auth_protects_all_endpoints_and_blocks_before_body_parsing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    calls = []

    @command(name="ping")
    def ping(value: int) -> int:
        calls.append(value)
        return value + 1

    with AgentizeServer(auth=True) as server:
        server._commands.update(snapshot())
        token_path = tmp_path / "bridge-token.json"
        assert token_path.is_file()
        token = json.loads(token_path.read_text(encoding="utf-8"))["token"]

        client = TestClient(server.fastapi_app, raise_server_exceptions=False)

        # 未携带令牌：所有端点均 401，且不会进入参数校验（不返回 422）
        for method, path, kwargs in [
            ("GET", "/health", {}),
            ("GET", "/commands", {}),
            ("POST", "/command/ping", {"content": b"not-json"}),
        ]:
            resp = client.request(method, path, **kwargs)
            assert resp.status_code == 401
            assert resp.headers.get("www-authenticate") == "Bearer"
            assert resp.json() == {"detail": "缺少有效的访问令牌"}

        # 错误 scheme / 错误 token / 重复 Authorization 头均被拒绝
        assert client.get("/health", headers={"Authorization": f"Basic {token}"}).status_code == 401
        assert client.get("/health", headers={"Authorization": "Bearer wrong-token"}).status_code == 401
        assert client.get("/health", headers=[("Authorization", f"Bearer {token}"), ("Authorization", f"Bearer {token}")]).status_code == 401
        assert calls == []

        # 有效 Bearer 令牌放行（scheme 大小写不敏感）
        headers = {"Authorization": f"bearer {token}"}
        assert client.get("/health", headers=headers).json() == {"status": "ok"}
        assert len(client.get("/commands", headers=headers).json()) == 1
        assert client.post("/command/ping", json={"value": 41}, headers=headers).json() == 42
        assert calls == [41]


def test_server_runtime_expiration_checks_token_before_expiry(tmp_path, monkeypatch):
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
        client = TestClient(server.fastapi_app)

        assert client.get("/health", headers={"Authorization": f"Bearer {token}"}).status_code == 200

        # 推进到过期时间
        FakeDateTime.current = base_time + timedelta(hours=1)
        expired_resp = client.get("/health", headers={"Authorization": f"Bearer {token}"})
        assert expired_resp.status_code == 401
        assert expired_resp.json() == {"detail": "访问令牌已过期"}

        # 错误 token 不会泄漏“已过期”状态
        wrong_resp = client.get("/health", headers={"Authorization": "Bearer wrong-token-012345"})
        assert wrong_resp.status_code == 401
        assert wrong_resp.json() == {"detail": "缺少有效的访问令牌"}


def test_server_auth_never_does_not_expire(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    base_time = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)

    class FakeDateTime(datetime):
        current = base_time

        @classmethod
        def now(cls, tz=None):
            return cls.current if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(credentials_module, "datetime", FakeDateTime)
    monkeypatch.setattr(bridge_module, "datetime", FakeDateTime)

    with AgentizeServer(auth="never") as server:
        token = json.loads((tmp_path / "bridge-token.json").read_text(encoding="utf-8"))["token"]
        FakeDateTime.current = base_time + timedelta(days=3650)

        client = TestClient(server.fastapi_app)
        assert client.get("/health", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_server_auth_access_log_records_detail_without_leaking_token(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    secret_attempt = "my-secret-attempt-token-12345"

    with AgentizeServer(auth=True) as server:
        with TestClient(server._http_app) as client:
            resp = client.get("/health", headers={"Authorization": f"Bearer {secret_attempt}"})

    assert resp.status_code == 401
    line, = capsys.readouterr().out.splitlines()
    assert line.startswith("WARNING:")
    assert '"GET /health" 401' in line
    assert line.endswith(" | 缺少有效的访问令牌")
    assert secret_attempt not in line


def test_local_guard_runs_before_token_auth(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    with AgentizeServer(auth=True) as server:
        server._install_local_guard("127.0.0.1", 8765)
        client = TestClient(server.fastapi_app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)

        # 跨站 Origin 在鉴权之前就被 403 拦截
        resp = client.get("/health", headers={"Origin": "http://evil.example.com"})
        assert resp.status_code == 403

        # 合法本地请求未带 token 返回 401
        assert client.get("/health").status_code == 401
