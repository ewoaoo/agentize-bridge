import inspect
import math
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Annotated, Any, Callable, Literal, get_args, get_origin

from pydantic import BaseModel

from .result import BinaryResult
from .schema import build_args_model_and_return_type, input_schema

ThreadMode = Literal["main", "worker"]
OutputKind = Literal["json", "binary", "unknown"]

DEFAULT_TIMEOUT: float = 30.0


@dataclass(frozen=True)
class Command:
    name: str
    fn: Callable[..., Any]
    description: str
    input_schema: dict[str, Any]
    thread: ThreadMode  # "main": 只能在主线程执行; "worker": 可以在工作线程上执行
    timeout: float
    args_model: type[BaseModel]  # 同一个模型：既生成 schema，也用来校验参数
    output_kind: OutputKind


@dataclass(slots=True)
class CommandRequest:
    name: str
    arguments: dict[str, Any]
    future: Future[Any]


def create_command(
        fn: Callable[..., Any],
        *,
        name: str = "",
        description: str = "",
        thread: ThreadMode = "worker",
        timeout: float = DEFAULT_TIMEOUT
):
    if thread not in ("main", "worker"):
        raise ValueError("线程必须是 'main' 或 'worker' 其中之一")
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout 必须是大于 0 的有点数字")
    if not callable(fn):
        raise TypeError("命令必须是可调用的")
    if inspect.iscoroutinefunction(fn) and thread == "main":
        raise TypeError("异步命令不能使用 thread='main'；请使用 thread='worker'，以便协程可以在工作线程上运行")

    args_model, return_type = build_args_model_and_return_type(fn)

    doc = inspect.getdoc(fn) or ""
    resolved_name = name or fn.__name__
    if not resolved_name or not all(c.isascii() and (c.isalnum() or c in "_.-") for c in resolved_name):
        raise ValueError(f"无效的命令名称: {resolved_name!r}")
    return Command(
        name=resolved_name,
        fn=fn,
        description=description or doc.splitlines()[0] if (description or doc) else resolved_name,
        input_schema=input_schema(args_model),
        thread=thread,
        timeout=timeout,
        args_model=args_model,
        output_kind=_infer_output_kind(return_type)
    )


def _infer_output_kind(annotation: Any) -> OutputKind:
    while get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]

    result_type = get_origin(annotation) or annotation
    if isinstance(result_type, type):
        if issubclass(result_type, BinaryResult):
            return "binary"
        if issubclass(result_type, (BaseModel, dict, list, tuple, str, int, float, type(None))):
            return "json"
    return "unknown"
