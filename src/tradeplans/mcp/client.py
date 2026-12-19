"""Discover and call the demo tools from a separate Python process."""
import asyncio

from mcp import Client


async def main():
    async with Client("http://127.0.0.1:8000/mcp") as client:
        tools = await client.list_tools()
        for tool in tools.tools:
            print(f"{tool.name}: {tool.description}")

        for name, arguments in (("hello", {"name": "Rich"}),
                                ("generate_random_number", {"maximum": 100})):
            reply = await client.call_tool(name, arguments)
            if reply.is_error or reply.structured_content is None:
                raise RuntimeError(f"{name} failed: {reply.content}")
            print(reply.structured_content["result"])


if __name__ == "__main__":
    asyncio.run(main())
