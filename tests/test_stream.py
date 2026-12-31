import asyncio
import json

from app.stream import Streams


class Snapshot:
    def __init__(self):
        self.row = {"status": "summarizing"}

    def detail(self, rid):
        return self.row


async def test_live_sse_retry_and_late_subscriber():
    streams = Streams()
    store = Snapshot()
    first = streams.listen(store, "r")
    async with asyncio.timeout(3):
        assert "event: status" in await anext(first)
        with streams.generation("r") as send:
            send("第一段\n")
            assert "event: reset" in await anext(first)
            assert "第一段\\n" in await anext(first)
        with streams.generation("r") as send:
            send("新的")
            assert "event: reset" in await anext(first)
            second = streams.listen(store, "r")
            assert "新的" in await anext(second)
            await second.aclose()
            assert "新的" in await anext(first)
            send("结果")
            assert "结果" in await anext(first)
        store.row = {"status": "done", "summary": {"summary": "新的结果"}}
        remaining = [msg async for msg in first]
        assert json.loads(remaining[-1].split("data: ")[1]) == store.row["summary"]
        assert not streams.active and not streams.listeners
