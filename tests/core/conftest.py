from dataclasses import dataclass
import inspect
import math
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from agentize_bridge import command
from agentize_bridge._core.registry import clear, snapshot


class ArgumentContractError(Exception):
    """测试视角的参数校验失败抽象，隔离底层校验库（如 Pydantic）。"""


@dataclass(frozen=True)
class CommandView:
    """Core 测试只读视图：把对内部 Command 字段布局的依赖收敛到唯一一处。"""

    name: str
    description: str
    thread: str
    timeout: float
    output_kind: str
    input_schema: dict[str, Any]
    _raw: Any

    @classmethod
    def from_raw(cls, raw: Any) -> "CommandView":
        return cls(
            name=raw.name,
            description=raw.description,
            thread=raw.thread,
            timeout=raw.timeout,
            output_kind=raw.output_kind,
            input_schema=raw.input_schema,
            _raw=raw,
        )


class CoreContract:
    """封装 Core 私有适配层与通用机制校验器，供 tests/core 各契约测试复用。"""

    VALID_THREAD_MODES = frozenset({"main", "worker"})
    VALID_OUTPUT_KINDS = frozenset({"json", "binary", "unknown"})

    # -------------------- 1. 唯一接触 _core 私有实现的薄适配层 --------------------

    def raw_snapshot(self) -> dict[str, Any]:
        """直接返回生产 snapshot() 的原始字典对象，用于验证生产快照自身的隔离性。"""
        return snapshot()

    def take_snapshot(self) -> dict[str, CommandView]:
        """拷贝当前注册表为测试侧对照视图，用于对比失败前后的状态不变性。"""
        return {name: CommandView.from_raw(raw) for name, raw in snapshot().items()}

    def reset_registry(self) -> None:
        clear()

    def register_and_get(self, fn, **options) -> tuple[Any, CommandView]:
        """经公开 @command 注册，并取出新增命令的只读视图。"""
        before = set(snapshot())
        decorated = command(**options)(fn)
        after = snapshot()
        added = set(after) - before
        assert len(added) == 1, "单次注册应恰好新增 1 条命令"
        return decorated, CommandView.from_raw(after[next(iter(added))])

    def unpack_arguments(self, view: CommandView, payload: dict[str, Any]) -> dict[str, Any]:
        """Core 运行时参数契约：原始 JSON 对象 -> 传给目标函数的 kwargs。"""
        try:
            validated = view._raw.args_model.model_validate(payload)
        except ValidationError as exc:
            raise ArgumentContractError(str(exc)) from exc
        return {name: getattr(validated, name) for name in type(validated).model_fields}

    # -------------------- 2. 通用机制不变量校验器 --------------------

    def assert_well_formed(self, view: CommandView, original_fn) -> None:
        """任意成功注册的命令必须满足的机制后置条件（不锁死可调默认策略值）。"""
        assert isinstance(view.name, str) and view.name
        assert all(c.isascii() and (c.isalnum() or c in "_.-") for c in view.name)

        # description 非必填，缺失不是机制错误，仅约束其为字符串类型
        assert isinstance(view.description, str)

        # thread 必须落入合法调度模式；协程命令不可落入主线程
        assert view.thread in self.VALID_THREAD_MODES
        if inspect.iscoroutinefunction(original_fn):
            assert view.thread == "worker"

        # timeout 只圈定合理范围（有限正数），不锁死默认具体秒数
        assert isinstance(view.timeout, (int, float)) and not isinstance(view.timeout, bool)
        assert math.isfinite(view.timeout) and view.timeout > 0

        assert view.output_kind in self.VALID_OUTPUT_KINDS

        # Schema 必须是合法 Draft 2020-12 对象协议
        Draft202012Validator.check_schema(view.input_schema)
        assert view.input_schema.get("type") == "object"

        # 未绑定实例方法的 self 绝不对外暴露
        params = list(inspect.signature(original_fn).parameters.values())
        if params and params[0].name == "self":
            assert "self" not in view.input_schema.get("properties", {})

    def assert_accepts_and_binds(
        self,
        view: CommandView,
        payload: dict[str, Any],
        *,
        instance: Any = None,
        schema_must_accept: bool = True,
    ) -> dict[str, Any]:
        """声称即兑现律：Schema 放行 -> 校验解包成功 -> kwargs 严格绑定目标函数签名。"""
        validator = Draft202012Validator(view.input_schema)
        if schema_must_accept:
            validator.validate(payload)
        else:
            assert not validator.is_valid(payload)

        kwargs = self.unpack_arguments(view, payload)

        target = view._raw.fn.__get__(instance) if instance is not None else view._raw.fn
        bound = inspect.signature(target).bind(**kwargs)
        bound.apply_defaults()
        assert set(kwargs) == set(bound.arguments)
        return kwargs

    def assert_rejects_both(self, view: CommandView, payload: dict[str, Any]) -> None:
        """封闭边界律：非法载荷在声明面与校验面必须同时被拒绝。"""
        assert not Draft202012Validator(view.input_schema).is_valid(payload)
        with pytest.raises(ArgumentContractError):
            self.unpack_arguments(view, payload)

    def assert_atomic_rejection(self, action, expected_exc: type[Exception]) -> None:
        """注册原子性不变量：任何失败都不得新增残留项或覆盖已有命令。"""
        before = self.take_snapshot()
        with pytest.raises(expected_exc):
            action()
        assert self.take_snapshot() == before


@pytest.fixture(autouse=True)
def clean_registry():
    clear()
    yield
    clear()


@pytest.fixture
def contract() -> CoreContract:
    return CoreContract()
