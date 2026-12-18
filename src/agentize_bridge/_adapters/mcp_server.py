import argparse
import asyncio
import base64
import json
from pathlib import Path
from typing import Any

from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ImageContent,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool
)

from ..__version__ import __version__
from .bridge_client import (
    BRIDGE_URL_ENV,
    DEFAULT_BRIDGE_URL,
    DEFAULT_TIMEOUT,
    IMAGE_MEDIA_TYPES,
    BinaryResponse,
    BridgeClient,
    BridgeClientError,
    ClientConfig,
)

_MAX_IMAGE_BASE64_BYTES = 1024 * 1024


def _tool_error(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


def _create_server(client: BridgeClient, commands: list[dict[str, Any]]) -> Server:
    """用 /commands 返回的元数据构建 MCP Server。

    input_schema 原样透传；参数校验只由 HTTP 服务端负责。
    """
    tools = {
        command["name"]: Tool(
            name=command["name"],
            description=command.get("description", ""),
            input_schema=command.get("input_schema", {"type": "object", "properties": {}}),
        )
        for command in commands
    }

    async def list_tools(ctx: ServerRequestContext, params: PaginatedRequestParams | None) -> ListToolsResult:
        return ListToolsResult(tools=list(tools.values()))

    async def call_tool(ctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
        if params.name not in tools:
            raise ValueError(f"未知的工具: {params.name}")
        try:
            result = await asyncio.to_thread(client.call_command, params.name, params.arguments)
        except BridgeClientError as exc:
            # 低层 Server 会把 handler 里抛出的异常变成通用的协议错误，模型读不到原因；
            # 这里改为返回 is_error 结果，让模型看到服务端的校验信息并自行重试。
            return _tool_error(str(exc))

        if not isinstance(result, BinaryResponse):
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))])

        if result.media_type not in IMAGE_MEDIA_TYPES:
            return _tool_error("此命令返回二进制文件，请使用 CLI 的 --output 保存")
        if not result.data:
            return _tool_error("命令返回了空图片")

        encoded_size = 4 * ((len(result.data) + 2) // 3)
        if encoded_size > _MAX_IMAGE_BASE64_BYTES:
            return _tool_error("图片编码后超过 1 MiB，请请求更小的图片或使用 CLI 的 --output 保存")

        return CallToolResult(content=[
            ImageContent(
                type="image",
                data=base64.b64encode(result.data).decode("ascii"),
                mime_type=result.media_type,
            ),
        ])

    return Server("agentize-bridge-mcp", version=__version__, on_list_tools=list_tools, on_call_tool=call_tool)


async def _serve(config: ClientConfig) -> None:
    client = BridgeClient(config)
    commands = await asyncio.to_thread(client.list_commands)
    server = _create_server(client, commands)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    parser = argparse.ArgumentParser(prog="agentize-bridge-mcp")
    parser.add_argument(
        "--url",
        default=None,
        help=f"正在运行的 Agentize Bridge 服务器的基础 URL（默认读取 {BRIDGE_URL_ENV} 或 {DEFAULT_BRIDGE_URL}）",
    )
    parser.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help="从指定文件读取访问令牌，优先于环境变量",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help=f"command timeout in seconds (default: {DEFAULT_TIMEOUT})",
    )
    options = parser.parse_args()
    config = ClientConfig.from_env(
        url=options.url,
        timeout=options.timeout,
        token_file=options.token_file,
    )
    asyncio.run(_serve(config))


if __name__ == "__main__":
    main()
