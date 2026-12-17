import asyncio
import inspect
from typing import Annotated, Any

import pytest
from pydantic import BaseModel

from agentize_bridge import BinaryResult, command


# ==================== 1. 装饰器透明律 ====================

def test_decorator_preserves_direct_call_behavior():
    @command()
    def sync_add(a: int, b: int = 2) -> int:
        return a + b

    @command(thread="worker")
    async def async_double(x: int) -> int:
        return x * 2

    class Counter:
        def __init__(self, base: int):
            self.base = base

        @command()
        def plus(self, delta: int) -> int:
            return self.base + delta

    assert sync_add(3) == 5
    assert sync_add(3, 4) == 7
    assert asyncio.run(async_double(6)) == 12
    assert Counter(10).plus(5) == 15


# ==================== 2. 注册原子性与快照隔离 ====================

def _valid_fn(): ...
def _unannotated(value): ...
def _positional_only(value: int, /): ...
def _varargs(*values: int): ...
def _kwargs(**values: int): ...
async def _async_fn(): ...


@pytest.mark.parametrize(("bad_register", "exc_type"), [
    pytest.param(lambda: command(name="bad/name")(_valid_fn), ValueError, id="name-slash"),
    pytest.param(lambda: command(name="bad name")(_valid_fn), ValueError, id="name-space"),
    pytest.param(lambda: command(name="中文")(_valid_fn), ValueError, id="name-non-ascii"),
    pytest.param(lambda: command(thread="other")(_valid_fn), ValueError, id="unknown-thread"),
    pytest.param(lambda: command(timeout=0)(_valid_fn), ValueError, id="zero-timeout"),
    pytest.param(lambda: command(timeout=-1)(_valid_fn), ValueError, id="negative-timeout"),
    pytest.param(lambda: command(timeout=float("inf"))(_valid_fn), ValueError, id="inf-timeout"),
    pytest.param(lambda: command(timeout=float("nan"))(_valid_fn), ValueError, id="nan-timeout"),
    pytest.param(lambda: command(timeout="10")(_valid_fn), ValueError, id="non-numeric-timeout"),
    pytest.param(lambda: command()("not_callable"), TypeError, id="non-callable"),
    pytest.param(lambda: command()(_unannotated), TypeError, id="missing-annotation"),
    pytest.param(lambda: command()(_positional_only), TypeError, id="positional-only"),
    pytest.param(lambda: command()(_varargs), TypeError, id="varargs"),
    pytest.param(lambda: command()(_kwargs), TypeError, id="kwargs"),
    pytest.param(lambda: command(thread="main")(_async_fn), TypeError, id="async-on-main"),
    pytest.param(lambda: command(name="sentinel")(_valid_fn), ValueError, id="duplicate-name"),
])
def test_any_invalid_registration_leaves_registry_untouched(contract, bad_register, exc_type):
    @command(name="sentinel", thread="main")
    def sentinel(): ...

    contract.assert_atomic_rejection(bad_register, exc_type)


def test_failed_registration_does_not_lock_command_name(contract):
    async def refresh(): ...

    contract.assert_atomic_rejection(lambda: command(thread="main")(refresh), TypeError)
    _, cmd = contract.register_and_get(refresh, thread="worker")
    contract.assert_well_formed(cmd, refresh)


def test_snapshot_is_isolated_from_subsequent_mutations(contract):
    @command(name="edit", thread="main")
    def v1(): ...

    # 直接持有生产 snapshot() 返回的原始对象，避免测试层自行拷贝掩盖隔离失效
    frozen = contract.raw_snapshot()

    @command(name="added")
    def extra(): ...

    assert set(frozen) == {"edit"}

    contract.reset_registry()

    @command(name="edit", thread="worker")
    def v2(): ...

    assert set(frozen) == {"edit"}
    assert frozen["edit"].thread == "main"
    assert contract.raw_snapshot()["edit"].thread == "worker"


# ==================== 3. 配置机制：范围与覆盖，不锁死易变默认值 ====================

def test_optional_config_uses_valid_defaults_and_allows_overrides(contract):
    def bare_fn(): ...

    def documented_fn():
        """首行说明。
        第二行补充细节。
        """

    # 无 docstring、无显式配置：不阻断注册，且满足所有范围不变量（不锁具体默认 timeout/thread/回退文案）
    _, bare = contract.register_and_get(bare_fn)
    contract.assert_well_formed(bare, bare_fn)
    assert bare.name == "bare_fn"

    # 动态构造与默认不同的合法配置，验证“显式覆盖机制”而非固定默认值
    alt_thread = next(mode for mode in contract.VALID_THREAD_MODES if mode != bare.thread)
    alt_timeout = bare.timeout / 2

    _, overridden = contract.register_and_get(
        documented_fn,
        name="scene.read_state-v2",
        description="显式说明",
        thread=alt_thread,
        timeout=alt_timeout,
    )
    contract.assert_well_formed(overridden, documented_fn)
    assert overridden.name == "scene.read_state-v2"
    assert overridden.description == "显式说明"
    assert overridden.thread == alt_thread
    assert overridden.timeout == alt_timeout

    # 未显式传 description 但有 docstring：正确提取单行说明且不混入后续行
    _, from_doc = contract.register_and_get(documented_fn)
    contract.assert_well_formed(from_doc, documented_fn)
    assert from_doc.description.strip()
    assert "\n" not in from_doc.description
    assert "第二行" not in from_doc.description


# ==================== 4. 输出类别保守安全律 ====================

class _Payload(BaseModel):
    value: int


def _make_annotated_fn(return_type):
    def fn(): ...
    if return_type is not inspect._empty:
        fn.__annotations__ = {"return": return_type}
    return fn


@pytest.mark.parametrize(("return_type", "expected_kind"), [
    # 长期稳定的 JSON 类型族
    (dict, "json"),
    (list[str], "json"),
    (_Payload, "json"),
    (None, "json"),
    # 长期稳定的 Binary 类型
    (BinaryResult, "binary"),
    # 保守安全底线：混合、Any、无注解绝不能误判为确定类型（否则下游前置 406 误杀）
    (BinaryResult | dict, "unknown"),
    (Any, "unknown"),
    (inspect._empty, "unknown"),
])
def test_output_kind_is_conservative_and_transparent_to_annotated(contract, return_type, expected_kind):
    fn = _make_annotated_fn(return_type)
    _, cmd = contract.register_and_get(fn, name="plain")
    assert cmd.output_kind == expected_kind

    # 透明律：Annotated[T, ...] 不得改变 T 的分类
    if return_type is not inspect._empty:
        wrapped = _make_annotated_fn(Annotated[return_type, "metadata"])
        _, wrapped_cmd = contract.register_and_get(wrapped, name="wrapped")
        assert wrapped_cmd.output_kind == cmd.output_kind
