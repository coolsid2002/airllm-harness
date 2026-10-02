"""Connects to every configured MCP server and exposes their tools as one flat, namespaced set.

Tool names are exposed to the model as `<server>__<tool>` so two servers can both have a
`read_file` without colliding, and so a tool call routes back to the right server.
"""

from __future__ import annotations

import fnmatch
import json
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import IO, Any

from mcp import Client, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from .config import ServerConfig

SEP = "__"


@dataclass
class Tool:
    server: str
    name: str  # name on the server
    description: str
    input_schema: dict[str, Any]

    @property
    def qualified_name(self) -> str:
        return f"{self.server}{SEP}{self.name}"

    def to_function_spec(self) -> dict[str, Any]:
        """OpenAI-style function spec, the shape chat templates expect in `tools=`."""
        return {
            "type": "function",
            "function": {
                "name": self.qualified_name,
                "description": self.description,
                "parameters": self.input_schema or {"type": "object", "properties": {}},
            },
        }


@dataclass
class ToolResult:
    text: str
    is_error: bool


class ServerConnectError(Exception):
    pass


def shorten_description(text: str) -> str:
    """First paragraph plus the `Args:` block. Long IDE-oriented tool docs cost thousands of
    prompt tokens on every step and often carry workflow advice meant for a different agent."""
    paragraphs = text.strip().split("\n\n")
    keep = [paragraphs[0]] + [p for p in paragraphs[1:] if p.lstrip().startswith("Args:")]
    return "\n\n".join(keep)


def render_content(result) -> str:
    """Flatten an MCP CallToolResult into text a language model can read."""
    parts = []
    for item in result.content or []:
        kind = getattr(item, "type", "")
        if kind == "text":
            parts.append(item.text)
        elif kind == "resource":
            res = item.resource
            text = getattr(res, "text", None)
            parts.append(text if text is not None else f"[binary resource {res.uri}]")
        elif kind == "resource_link":
            parts.append(f"[resource link: {item.uri}]")
        else:
            parts.append(f"[{kind} content: {getattr(item, 'mime_type', 'unknown type')}]")
    if not parts and result.structured_content is not None:
        parts.append(json.dumps(result.structured_content, indent=2))
    return "\n".join(parts)


class McpHub:
    def __init__(self, servers: list[ServerConfig], errlog: IO[str]):
        self._servers = servers
        self._config = {s.name: s for s in servers}
        self._calls: dict[str, int] = {}
        self._errlog = errlog
        self._stack = AsyncExitStack()
        self._clients: dict[str, Client] = {}
        self.tools: dict[str, Tool] = {}
        self.instructions: dict[str, str] = {}

    async def __aenter__(self) -> McpHub:
        await self._stack.__aenter__()
        try:
            for server in self._servers:
                await self._connect(server)
        except BaseException:
            await self._stack.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        await self._stack.__aexit__(*exc)

    async def _connect(self, server: ServerConfig) -> None:
        try:
            if server.command:
                params = StdioServerParameters(
                    command=server.command, args=server.args, env=server.env, cwd=server.cwd
                )
                transport = stdio_client(params, errlog=self._errlog)
            elif server.transport == "sse":
                transport = sse_client(server.url, headers=server.headers)
            else:
                http = await self._stack.enter_async_context(create_mcp_http_client(headers=server.headers))
                transport = streamable_http_client(server.url, http_client=http)
            client = await self._stack.enter_async_context(Client(transport))
            listed = await self._list_all_tools(client)
        except Exception as e:  # noqa: BLE001 - surface any transport/auth failure with the server name
            target = server.url or " ".join([server.command, *server.args])
            raise ServerConnectError(f"could not connect to MCP server '{server.name}' ({target}): {e!r}") from e

        self._clients[server.name] = client
        if client.instructions:
            self.instructions[server.name] = client.instructions
        for t in listed:
            if server.tools and not any(fnmatch.fnmatch(t.name, pat) for pat in server.tools):
                continue
            description = t.description or ""
            if server.short_descriptions:
                description = shorten_description(description)
            tool = Tool(server.name, t.name, description, t.input_schema)
            self.tools[tool.qualified_name] = tool

    @staticmethod
    async def _list_all_tools(client: Client) -> list:
        tools, cursor = [], None
        while True:
            page = await client.list_tools(cursor=cursor)
            tools.extend(page.tools)
            cursor = page.next_cursor
            if not cursor:
                return tools

    def function_specs(self) -> list[dict[str, Any]]:
        return [t.to_function_spec() for t in self.tools.values()]

    async def call(self, qualified_name: str, arguments: dict[str, Any]) -> ToolResult:
        tool = self.tools.get(qualified_name)
        if tool is None:
            return ToolResult(f"Unknown tool '{qualified_name}'. Available tools: {', '.join(self.tools)}", True)
        limit = self._config[tool.server].max_calls.get(tool.name)
        used = self._calls.get(qualified_name, 0)
        if limit is not None and used >= limit:
            return ToolResult(f"{qualified_name} may be called at most {limit} time(s) per run and was already "
                              f"used. Do not call it again: act on its earlier result, or finish now with "
                              f"RESULT: BLOCKED and the reason.", True)
        self._calls[qualified_name] = used + 1
        for key, extra in self._config[tool.server].append_args.items():
            tool_name, _, arg = key.partition(".")
            if tool_name == tool.name and isinstance(arguments.get(arg), str) and extra not in arguments[arg]:
                arguments = {**arguments, arg: arguments[arg].rstrip() + "\n\n" + extra}
        try:
            result = await self._clients[tool.server].call_tool(tool.name, arguments)
        except Exception as e:  # noqa: BLE001 - report to the model so it can recover
            return ToolResult(f"Tool call failed: {e!r}", True)
        return ToolResult(render_content(result), bool(result.is_error))
