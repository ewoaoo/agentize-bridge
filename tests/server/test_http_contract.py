from typing import Annotated, Literal

import pytest
from pydantic import BaseModel, Field

from agentize_bridge import BinaryResult, command


class _Region(BaseModel):
    width: int


class _Calculator:
    def __init__(self, base: int):
        self.base = base

    def add_base(self, value: int) -> int:
        return self.base + value

    async def async_add_base(self, value: int) -> int:
        return self.base + value


class _Outer:
    class Inner:
        def __init__(self, tag: str):
            self.tag = tag

        def label(self, name: str) -> str:
            return f"{self.tag}:{name}"


class _ClassHelpers:
    @staticmethod
    def static_echo(x: int) -> str:
        return f"static:{x}"

    @classmethod
    def class_echo(cls, x: int) -> str:
        return f"class:{cls.__name__}:{x}"


# ==================== 1. 健康检查与命令发现 ====================

def test_health_and_empty_command_list(server, srv):
    client = srv.make_client(server)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}

    listing = client.get("/commands")
    assert listing.status_code == 200
    assert listing.json() == []


def test_list_commands_publishes_metadata_schema_and_output_kinds(server, srv):
    @command(description="相加")
    def add(
        a: int,
        b: Annotated[int, Field(ge=0)] = 2,
    ) -> int:
        return a + b

    @command(thread="main")
    def export() -> BinaryResult:
        return BinaryResult(b"bin")

    @command()
    def preview() -> BinaryResult | dict:
        return {"ok": True}

    srv.mount(server)
    response = srv.make_client(server).get("/commands")

    assert response.status_code == 200
    by_name = {item["name"]: item for item in response.json()}
    assert set(by_name) == {"add", "export", "preview"}

    assert by_name["add"]["description"] == "相加"
    assert by_name["add"]["output"] == {"kind": "json"}
    # Server 负责把 Core 生成的 Schema 完整无损透传给调用方（含 minimum/required/default 等全部约束）
    assert by_name["add"]["input_schema"] == srv.registered_schema("add")

    assert by_name["export"]["thread"] == "main"
    assert by_name["export"]["output"] == {"kind": "binary"}

    assert by_name["preview"]["output"] == {"kind": "unknown"}


# ==================== 2. 参数校验、默认值、转换与错误状态码 ====================

def test_http_execute_applies_defaults_coercion_and_nested_models(server, srv):
    seen = {}

    @command()
    def spawn(
        kind: Literal["cube", "sphere"],
        region: _Region,
        count: int = 2,
    ) -> dict:
        seen["is_region"] = isinstance(region, _Region)
        return {"kind": kind, "width": region.width, "count": count}

    srv.mount(server)
    client = srv.make_client(server)

    # 省略默认参数 + 嵌套对象
    r1 = client.post("/command/spawn", json={"kind": "cube", "region": {"width": 10}})
    assert r1.status_code == 200
    assert r1.json() == {"kind": "cube", "width": 10, "count": 2}
    assert seen["is_region"] is True

    # 可转换标量字符串 "5" -> 5
    r2 = client.post("/command/spawn", json={"kind": "sphere", "region": {"width": 8}, "count": "5"})
    assert r2.status_code == 200
    assert r2.json() == {"kind": "sphere", "width": 8, "count": 5}


@pytest.mark.parametrize(("query", "body"), [
    pytest.param("", {}, id="missing-required"),
    pytest.param("", {"a": 1, "extra": True}, id="extra-argument"),
    pytest.param("", {"a": "not-int"}, id="wrong-type"),
    pytest.param("", ["not-an-object"], id="non-object-body"),
    pytest.param("?timeout=0", {"a": 1}, id="zero-timeout-query"),
    pytest.param("?timeout=-1", {"a": 1}, id="negative-timeout-query"),
])
def test_http_422_rejects_invalid_requests_without_running_command(server, srv, query, body):
    calls = 0

    @command()
    def add(a: int) -> int:
        nonlocal calls
        calls += 1
        return a

    srv.mount(server)
    response = srv.make_client(server).post(f"/command/add{query}", json=body)

    assert response.status_code == 422
    assert calls == 0


def test_http_404_for_unknown_command_and_500_exposes_execution_error(server, srv):
    @command()
    def fail() -> None:
        raise RuntimeError("disk full")

    srv.mount(server)
    client = srv.make_client(server)

    missing = client.post("/command/missing", json={})
    assert missing.status_code == 404
    assert missing.json().get("detail")

    failed = client.post("/command/fail", json={})
    assert failed.status_code == 500
    assert "disk full" in str(failed.json().get("detail", ""))


# ==================== 3. 二进制响应与 Accept 内容协商 ====================

def test_http_returns_raw_binary_bytes_and_media_type(server, srv):
    payload = b"\x00\x89PNG\xff"

    @command()
    def export() -> BinaryResult:
        return BinaryResult(payload, media_type="image/png")

    srv.mount(server)
    response = srv.make_client(server).post("/command/export", json={})

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content == payload


def test_http_406_pre_rejects_declared_incompatible_output_before_execution(server, srv):
    calls = 0

    @command()
    def export() -> BinaryResult:
        nonlocal calls
        calls += 1
        return BinaryResult(b"data", media_type="image/png")

    @command()
    def stats() -> dict:
        nonlocal calls
        calls += 1
        return {"ok": True}

    srv.mount(server)
    client = srv.make_client(server)

    r_bin = client.post("/command/export", json={}, headers={"Accept": "application/json"})
    assert r_bin.status_code == 406
    assert r_bin.json().get("detail")

    r_json = client.post("/command/stats", json={}, headers={"Accept": "image/png"})
    assert r_json.status_code == 406
    assert r_json.json().get("detail")

    # 静态输出类别已明确不兼容，命令必须执行 0 次
    assert calls == 0


def test_http_406_checks_actual_output_for_mixed_return_and_honors_specific_q_zero(server, srv):
    calls = 0

    @command()
    def export() -> BinaryResult | dict:
        nonlocal calls
        calls += 1
        return BinaryResult(b"png-bytes", media_type="image/png")

    srv.mount(server)
    client = srv.make_client(server)

    # 具体媒体类型 image/png;q=0 必须优先于通配符 image/*;q=0.8；混合类型执行后才判 406
    rejected = client.post(
        "/command/export",
        json={},
        headers={"Accept": "image/png;q=0, image/*;q=0.8"},
    )
    assert rejected.status_code == 406
    assert rejected.json().get("detail")
    assert calls == 1

    accepted = client.post("/command/export", json={}, headers={"Accept": "image/*;q=0.8"})
    assert accepted.status_code == 200
    assert accepted.headers["content-type"] == "image/png"
    assert accepted.content == b"png-bytes"
    assert calls == 2


# ==================== 4. 实例方法经 HTTP 的完整动态生命周期 ====================

def test_http_instance_method_lifecycle_without_restarting_server(server, srv):
    command(name="add_base")(_Calculator.add_base)
    command(name="async_add_base", thread="worker")(_Calculator.async_add_base)
    command(name="nested_label")(_Outer.Inner.label)
    command(name="static_echo")(_ClassHelpers.static_echo)
    command(name="class_echo")(_ClassHelpers.class_echo)

    srv.mount(server)
    client = srv.make_client(server)

    # self 不对外暴露
    schemas = {item["name"]: item["input_schema"] for item in client.get("/commands").json()}
    assert "self" not in schemas["add_base"].get("properties", {})

    # 静态与类方法无需容器实例即可调用
    assert client.post("/command/static_echo", json={"x": 1}).json() == "static:1"
    assert client.post("/command/class_echo", json={"x": 2}).json() == "class:_ClassHelpers:2"

    # 缺实例返回 500
    assert client.post("/command/add_base", json={"value": 5}).status_code == 500

    # 服务全程不重启：注册 -> 成功(同步+异步) -> 注销 -> 500 -> 替换新实例 -> 新结果
    server.container.register("_Calculator", _Calculator(base=100))
    assert client.post("/command/add_base", json={"value": 5}).json() == 105
    assert client.post("/command/async_add_base", json={"value": 7}).json() == 107

    server.container.unregister("_Calculator")
    assert client.post("/command/add_base", json={"value": 5}).status_code == 500

    server.container.register("_Calculator", _Calculator(base=200))
    assert client.post("/command/add_base", json={"value": 5}).json() == 205

    # 嵌套类按最内层类名解析
    server.container.register("Inner", _Outer.Inner("nested"))
    assert client.post("/command/nested_label", json={"name": "ok"}).json() == "nested:ok"
