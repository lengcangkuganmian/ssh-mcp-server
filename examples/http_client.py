"""Discover nodes and display the four tools without opening an SSH connection.

Select an authorized node explicitly, call connect_node(name), save its session_id,
then use execute_command(session_id, command) and close_session(session_id).
Each command is an independent exec; session_id is unrelated to Mcp-Session-Id.
An unknown remote outcome must never trigger automatic command replay.
"""
import argparse
import asyncio
import os

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def main() -> None:
    """List tools and all public nodes using only explicit process environment."""
    token = os.environ["SSH_MCP_BEARER_TOKEN"]
    url = os.environ.get("SSH_MCP_URL", "http://127.0.0.1:8765/mcp")
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + token}, trust_env=False,
    ) as http:
        async with streamable_http_client(url, http_client=http) as (read, write, get_mcp_session_id):
            async with ClientSession(read, write) as session:
                await session.initialize()
                assert get_mcp_session_id() is None
                tools = await session.list_tools()
                print("Tools:", ", ".join(tool.name for tool in tools.tools))
                # {} is equivalent. Never automatically connect to the first node.
                result = await session.call_tool("list_nodes")
                print(result.structuredContent)
                # Check ok before selecting a name for an explicit connect_node call.
                # Save data.session_id; execute/close accept that ID, never a name.
                # close_session defaults to force=False; force is local cleanup only.


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Read-only MCP tool/node discovery; does not connect to SSH or run commands.",
        epilog="Uses SSH_MCP_BEARER_TOKEN and optional SSH_MCP_URL from the process; never reads .env.",
    )
    parser.parse_args()
    asyncio.run(main())
