from typing import TYPE_CHECKING

from ._core.result import BinaryResult

if TYPE_CHECKING:
    from ._core.registry import command
    from ._server.bridge import AgentizeServer
    from ._version import __version__

__all__ = ["AgentizeServer", "BinaryResult", "command"]


def __getattr__(name: str):
    """按需加载宿主接口和版本信息，减少 CLI 启动开销。"""
    if name == "__version__":
        from ._version import __version__
        globals()[name] = __version__
        return __version__

    if name == "AgentizeServer":
        from ._server.bridge import AgentizeServer
        globals()[name] = AgentizeServer
        return AgentizeServer

    if name == "command":
        from ._core.registry import command
        globals()[name] = command
        return command

    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__) | {"__version__"})
