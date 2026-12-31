"""模型增量只在进程内转发，最终结果以 SQLite 中通过校验的版本为准。"""

import asyncio
import json
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager

from .errors import NotFound
from .store import Store


def event(name: str, payload: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


class Streams:
    def __init__(self):
        self.listeners: dict[str, set[asyncio.Queue[str]]] = defaultdict(set)
        self.active: dict[str, list[str]] = {}

    def publish(self, rid: str, message: str) -> None:
        for listener in self.listeners.get(rid, ()):
            listener.put_nowait(message)

    @contextmanager
    def generation(self, rid: str) -> Iterator[Callable[[str], None]]:
        parts: list[str] = []
        self.active[rid] = parts
        self.publish(rid, event("reset", {}))

        def send(text: str) -> None:
            parts.append(text)
            self.publish(rid, event("delta", {"text": text}))

        try:
            yield send
        finally:
            self.active.pop(rid, None)

    async def listen(self, store: Store, rid: str) -> AsyncIterator[str]:
        listener: asyncio.Queue[str] = asyncio.Queue()
        self.listeners[rid].add(listener)
        last_status = None
        heartbeat = asyncio.get_running_loop().time()
        try:
            if rid in self.active:  # 中途订阅先补齐本次生成的前缀
                yield event("delta", {"text": "".join(self.active[rid])})
            while True:
                row = await asyncio.to_thread(store.detail, rid)
                while not listener.empty():
                    yield listener.get_nowait()
                if row["status"] == "done":
                    yield event("done", row["summary"])
                    return
                if row["status"] == "failed":
                    task = await asyncio.to_thread(store.task, row["task_id"])
                    if task["status"] == "failed":
                        yield event("failed", task["error"])
                        return
                    continue
                if row["status"] != last_status:
                    last_status = row["status"]
                    yield event("status", {"status": last_status})
                # 生成过程中直接转发，间歇期才查数据库。断线会通过 finally 取消订阅。
                try:
                    while True:
                        yield await asyncio.wait_for(listener.get(), timeout=0.5)
                except TimeoutError:
                    if asyncio.get_running_loop().time() - heartbeat >= 10:
                        heartbeat = asyncio.get_running_loop().time()
                        yield ": keep-alive\n\n"
        except NotFound:
            yield event("deleted", {"recording_id": rid})
        finally:
            self.listeners[rid].discard(listener)
            if not self.listeners[rid]:
                del self.listeners[rid]
