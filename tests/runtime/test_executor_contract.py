import asyncio
from typing import Any

import pytest
from pydantic import BaseModel

from agentize_bridge._runtime.executor import (
    CommandArgumentsError,
    CommandExecutionError,
)


class _Item(BaseModel):
    title: str


class _Calculator:
    def __init__(self, base: int):
        self.base = base

    def add_base(self, *, value: int) -> int:
        return self.base + value

    async def async_add_base(self, *, value: int) -> int:
        await asyncio.sleep(0)
        return self.base + value


class _Outer:
    class Inner:
        def __init__(self, prefix: str):
            self.prefix = prefix

        def format(self, text: str) -> str:
            return f"{self.prefix}:{text}"


class _MethodVariants:
    @staticmethod
    def static_op(x: int) -> str:
        return f"static:{x}"

    @classmethod
    def class_op(cls, x: int) -> str:
        return f"class:{cls.__name__}:{x}"


def _module_op(x: int) -> str:
    return f"module:{x}"


# ==================== 1. 合法执行、参数交付保真与异步兼容 ====================

def test_execute_passes_keyword_args_defaults_coercions_and_nested_model_instances(
    executor, compile_command
):
    received: dict[str, Any] = {}

    def process(*, item: _Item, count: int, tag: str = "default") -> dict[str, Any]:
        received["item"] = item
        received["count"] = count
        received["tag"] = tag
        return {"title": item.title, "count": count, "tag": tag}

    cmd = compile_command(process)
    result = executor.execute(cmd, {"item": {"title": "模型"}, "count": "3"})

    assert result == {"title": "模型", "count": 3, "tag": "default"}
    # 关键边界：Runtime 必须交付真正的宿主模型实例（而非被 model_dump() 降级成 dict）
    assert isinstance(received["item"], _Item)
    assert received["count"] == 3 and type(received["count"]) is int
    assert received["tag"] == "default"


def test_execute_supports_none_async_and_sync_returning_coroutine(executor, compile_command):
    none_calls: list[int] = []

    def returns_none() -> None:
        none_calls.append(1)
        return None

    async def async_double(value: int) -> int:
        await asyncio.sleep(0)
        return value * 2

    def sync_returning_coro(value: int):
        async def compute() -> int:
            await asyncio.sleep(0)
            return value + 1

        return compute()

    assert executor.execute(compile_command(returns_none), {}) is None
    assert none_calls == [1]
    assert executor.execute(compile_command(async_double, thread="worker"), {"value": 21}) == 42
    assert executor.execute(compile_command(sync_returning_coro), {"value": 41}) == 42


# ==================== 2. 非法参数前置拦截（零副作用与错误分类隔离） ====================

@pytest.mark.parametrize("bad_arguments", [
    pytest.param(None, id="none"),
    pytest.param([], id="non-object-list"),
    pytest.param({}, id="missing-required"),
    pytest.param({"value": 1, "extra": True}, id="unexpected-key"),
    pytest.param({"value": "not-an-int"}, id="wrong-type"),
])
def test_invalid_arguments_raise_arguments_error_without_running_command(
    executor, compile_command, bad_arguments
):
    calls = 0

    def target(*, value: int) -> int:
        nonlocal calls
        calls += 1
        return value

    cmd = compile_command(target)

    with pytest.raises(CommandArgumentsError):
        executor.execute(cmd, bad_arguments)

    assert calls == 0


# ==================== 3. 执行异常包装与原始信息透出 ====================

@pytest.mark.parametrize("kind", ["sync", "async"])
def test_command_failure_raises_execution_error_preserving_reason(executor, compile_command, kind):
    calls = 0

    if kind == "sync":
        def failing() -> None:
            nonlocal calls
            calls += 1
            raise ValueError("boom-sync")

        cmd = compile_command(failing)
        expected_reason = "boom-sync"
    else:
        async def failing() -> None:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0)
            raise RuntimeError("boom-async")

        cmd = compile_command(failing, thread="worker")
        expected_reason = "boom-async"

    with pytest.raises(CommandExecutionError) as exc_info:
        executor.execute(cmd, {})

    assert expected_reason in str(exc_info.value)
    # 失败后不得自动重试，保持执行唯一性
    assert calls == 1


# ==================== 4. 实例方法动态绑定与非实例方法免注入 ====================

def test_instance_method_resolves_dynamically_across_container_lifecycle(
    executor, container, compile_command
):
    sync_cmd = compile_command(_Calculator.add_base, name="sync_add_base")
    async_cmd = compile_command(_Calculator.async_add_base, name="async_add_base", thread="worker")

    # 1. 缺实例时执行失败（且不会落成参数错误）
    with pytest.raises(CommandExecutionError):
        executor.execute(sync_cmd, {"value": 5})

    # 2. 注册实例后，同步与异步实例方法均可执行
    container.register("_Calculator", _Calculator(base=100))
    assert executor.execute(sync_cmd, {"value": 5}) == 105
    assert executor.execute(async_cmd, {"value": 7}) == 107

    # 3. 注销后立刻失效，证明未在编译期静态绑定
    container.unregister("_Calculator")
    with pytest.raises(CommandExecutionError):
        executor.execute(sync_cmd, {"value": 5})

    # 4. 注册新实例后立刻切换到新实例状态
    container.register("_Calculator", _Calculator(base=200))
    assert executor.execute(sync_cmd, {"value": 5}) == 205


def test_nested_class_instance_method_resolves_by_innermost_class_name(
    executor, container, compile_command
):
    cmd = compile_command(_Outer.Inner.format, name="inner_format")

    with pytest.raises(CommandExecutionError):
        executor.execute(cmd, {"text": "hi"})

    container.register("Inner", _Outer.Inner("nested"))
    assert executor.execute(cmd, {"text": "hi"}) == "nested:hi"


def test_non_instance_callables_execute_without_container_entries(executor, compile_command):
    def make_local():
        def local_op(x: int) -> str:
            return f"local:{x}"

        return local_op

    # 容器全程为空，任何误触发实例解析都会导致 KeyError -> CommandExecutionError
    assert executor.execute(compile_command(_module_op), {"x": 1}) == "module:1"
    assert executor.execute(compile_command(_MethodVariants.static_op), {"x": 2}) == "static:2"
    assert (
        executor.execute(compile_command(_MethodVariants.class_op), {"x": 3})
        == "class:_MethodVariants:3"
    )
    assert executor.execute(compile_command(make_local()), {"x": 4}) == "local:4"
