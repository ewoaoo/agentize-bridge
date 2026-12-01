import asyncio
import inspect
from types import FunctionType
from typing import Any, Mapping, cast

from pydantic import ValidationError

from .container import Container
from .util import get_instance_class_name
from agentize_bridge.core import Command


class CommandNotFoundError(LookupError):
    pass


class CommandArgumentsError(ValueError):
    pass


class CommandExecutionError(RuntimeError):
    pass


class CommandExecutor:
    def __init__(self, container: Container):
        self.container = container

    def execute(self, command: Command, arguments: Mapping[str, Any]) -> Any:
        if not isinstance(arguments, Mapping):
            raise CommandArgumentsError("命令参数必须是一个 JSON 对象")

        try:
            validated = command.args_model.model_validate(dict(arguments))
        except ValidationError as exc:
            summary = "; ".join(f"{'.'.join(map(str, e['loc'])) or '<root>'}: {e['msg']}" for e in exc.errors())
            raise CommandArgumentsError(f"参数无效: {summary}") from exc
        # getattr 而不是 model_dump()：保留嵌套模型 / dataclass 实例
        kwargs = {name: getattr(validated, name) for name in type(validated).model_fields}

        try:
            fn = command.fn

            class_name = get_instance_class_name(fn)
            if class_name:
                instance = self.container.resolve(class_name)
                fn = cast(FunctionType, fn).__get__(instance)

            result = fn(**kwargs)
            if inspect.iscoroutine(result):
                result = asyncio.run(result)
            return result
        except Exception as exc:
            raise CommandExecutionError(f"命令 {command.name!r} 运行失败: {exc}") from exc
