import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class StdioTest(unittest.IsolatedAsyncioTestCase):
    async def test_agent_searches_and_reads_local_work(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Market History.txt").write_text(
                "London trading began early.", encoding="utf-8"
            )
            parameters = StdioServerParameters(
                command=sys.executable,
                args=[str(Path(__file__).resolve().parents[1] / "server.py")],
                env={"RESEARCH_LIBRARY_DIR": directory},
            )
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(
                    read, write, read_timeout_seconds=timedelta(seconds=5)
                ) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    self.assertEqual(
                        {tool.name for tool in listed.tools},
                        {
                            "search_works",
                            "read_passages",
                        },
                    )
                    found = await session.call_tool("search_works", {"query": "market history"})
                    self.assertFalse(found.isError)
                    assert found.structuredContent is not None
                    work_id = found.structuredContent["works"][0]["id"]
                    passages = await session.call_tool("read_passages", {"work_id": work_id})
                    self.assertFalse(passages.isError)
                    assert passages.structuredContent is not None
                    self.assertEqual(
                        passages.structuredContent["passages"][0]["text"],
                        "London trading began early.",
                    )
