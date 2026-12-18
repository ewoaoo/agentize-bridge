from collections.abc import Callable
from typing import Any

import pytest

from agentize_bridge import command
from agentize_bridge._core.registry import clear, snapshot
from agentize_bridge._runtime.container import Container
from agentize_bridge._runtime.executor import CommandExecutor


@pytest.fixture(autouse=True)
def clean_registry():
    clear()
    yield
    clear()


@pytest.fixture
def container() -> Container:
    return Container()


@pytest.fixture
def executor(container: Container) -> CommandExecutor:
    return CommandExecutor(container)


@pytest.fixture
def compile_command() -> Callable[..., Any]:
    """经公开 @command 编译命令对象，避免运行时测试耦合私有 create_command 构造细节。"""

    def _compile(fn: Callable[..., Any], **options: Any) -> Any:
        before = set(snapshot())
        command(**options)(fn)
        after = snapshot()
        added = set(after) - before
        assert len(added) == 1
        return after[next(iter(added))]

    return _compile
