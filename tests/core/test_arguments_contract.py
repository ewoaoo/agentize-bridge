from dataclasses import dataclass
import inspect
from typing import Annotated, Any, Literal

import pytest
from pydantic import BaseModel, Field


class Item(BaseModel):
    title: str


class Scene:
    def rename(self, *, title: str) -> None: ...


def _no_args() -> str:
    return "ok"


def _spawn(
    kind: Literal["cube", "sphere"],
    count: Annotated[int, Field(ge=1, le=100, description="创建数量")] = 1,
) -> list[str]: ...


def _publish(item: Item, default: Any = {"title": "示例"}) -> dict: ...


def _forward_ref(item: "Item") -> dict: ...


@dataclass(frozen=True)
class CommandShape:
    id: str
    fn: Any
    minimal_payload: dict[str, Any]
    instance: Any = None


COMMAND_SHAPES = [
    CommandShape("no-args", _no_args, {}),
    CommandShape("constrained-with-default", _spawn, {"kind": "cube"}),
    CommandShape("instance-method-kwonly", Scene.rename, {"title": "新场景"}, instance=Scene()),
    CommandShape("nested-model-and-schema-keywords", _publish, {"item": {"title": "发布内容"}}),
    CommandShape("forward-reference", _forward_ref, {"item": {"title": "前向引用"}}),
]
SHAPES_WITH_REQUIRED = [shape for shape in COMMAND_SHAPES if shape.minimal_payload]


# ==================== 通用定律：覆盖所有命令形态 ====================

@pytest.mark.parametrize("shape", COMMAND_SHAPES, ids=lambda s: s.id)
def test_every_shape_is_well_formed_binds_cleanly_and_applies_signature_defaults(contract, shape):
    _, cmd = contract.register_and_get(shape.fn)
    contract.assert_well_formed(cmd, shape.fn)

    kwargs = contract.assert_accepts_and_binds(cmd, shape.minimal_payload, instance=shape.instance)

    # 默认值一致性：省略的可选参在运行时补出的值必须与函数签名默认值一致，且 Schema 公布该默认值
    target = shape.fn.__get__(shape.instance) if shape.instance is not None else shape.fn
    for name, param in inspect.signature(target).parameters.items():
        if name not in shape.minimal_payload:
            assert param.default is not inspect.Parameter.empty
            assert kwargs[name] == param.default
            assert cmd.input_schema["properties"][name]["default"] == param.default


@pytest.mark.parametrize("shape", SHAPES_WITH_REQUIRED, ids=lambda s: s.id)
def test_omitting_any_required_parameter_is_rejected_on_both_surfaces(contract, shape):
    _, cmd = contract.register_and_get(shape.fn)
    target = shape.fn.__get__(shape.instance) if shape.instance is not None else shape.fn
    required_names = [
        name for name, p in inspect.signature(target).parameters.items()
        if p.default is inspect.Parameter.empty
    ]
    assert required_names

    for missing in required_names:
        incomplete = {k: v for k, v in shape.minimal_payload.items() if k != missing}
        contract.assert_rejects_both(cmd, incomplete)


@pytest.mark.parametrize("shape", COMMAND_SHAPES, ids=lambda s: s.id)
def test_any_undeclared_parameter_is_rejected_on_both_surfaces(contract, shape):
    _, cmd = contract.register_and_get(shape.fn)

    contract.assert_rejects_both(cmd, {**shape.minimal_payload, "__undeclared__": 1})
    if shape.instance is not None:
        contract.assert_rejects_both(cmd, {**shape.minimal_payload, "self": "spoofed"})


# ==================== 明确的机制边界：约束、宽松转换、域类型保真、非干扰 ====================

def test_constraints_and_coercion_contract(contract):
    _, cmd = contract.register_and_get(_spawn)

    # 边界上下限合法且可绑定
    assert contract.assert_accepts_and_binds(cmd, {"kind": "cube", "count": 1}) == {
        "kind": "cube",
        "count": 1,
    }
    assert contract.assert_accepts_and_binds(cmd, {"kind": "sphere", "count": 100}) == {
        "kind": "sphere",
        "count": 100,
    }
    assert cmd.input_schema["properties"]["count"]["description"] == "创建数量"

    # 枚举外 / 越界 / 类型不符 -> 两面同拒
    for bad in (
        {"kind": "cone"},
        {"kind": "cube", "count": 0},
        {"kind": "cube", "count": 101},
        {"kind": "cube", "count": 1.5},
        {"kind": "cube", "count": "xyz"},
    ):
        contract.assert_rejects_both(cmd, bad)

    # 明示差异：可转换标量 Schema 严拒、运行时转换并交付目标类型
    kwargs = contract.assert_accepts_and_binds(
        cmd,
        {"kind": "cube", "count": "3"},
        schema_must_accept=False,
    )
    assert kwargs["count"] == 3 and type(kwargs["count"]) is int


@pytest.mark.parametrize("fn", [
    pytest.param(_publish, id="direct-annotation"),
    pytest.param(_forward_ref, id="forward-reference"),
])
def test_nested_model_and_forward_ref_preserve_domain_type_and_schema_keywords(contract, fn):
    _, cmd = contract.register_and_get(fn)

    kwargs = contract.assert_accepts_and_binds(cmd, {"item": {"title": "发布内容"}})
    assert isinstance(kwargs["item"], Item)
    assert kwargs["item"].title == "发布内容"
    if fn is _publish:
        assert kwargs["default"] == {"title": "示例"}

    # 嵌套模型中的 title 字段约束不得被 Schema 清理或前向引用解析破坏
    contract.assert_rejects_both(cmd, {"item": {}})
    contract.assert_rejects_both(cmd, {"item": {"title": 42}})
