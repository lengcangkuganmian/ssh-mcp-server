"""Read-only discovery for the stateless two-tool name/command intermediate release."""
import asyncio
import os

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def main() -> None:
    token = os.environ["SSH_MCP_BEARER_TOKEN"]
    url = os.environ.get("SSH_MCP_URL", "http://127.0.0.1:8765/mcp")
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + token}, trust_env=False,
    ) as http:
        async with streamable_http_client(url, http_client=http) as (read, write, get_mcp_session_id):
            async with ClientSession(read, write) as session:
                await session.initialize()
                assert get_mcp_session_id() is None
                # {} is equivalent; after checking ok, select data.nodes names before operations.
                result = await session.call_tool("list_nodes")
                print(result.structuredContent)


if __name__ == "__main__":
    asyncio.run(main())
