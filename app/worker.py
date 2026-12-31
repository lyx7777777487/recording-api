import asyncio
import random
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from .config import Settings
from .llm import Summary, SummaryError
from .queue import Job, TaskQueue
from .store import log

Transcribe = Callable[[Path], Awaitable[str]]
Summarize = Callable[[str, Callable[[str], None]], Awaitable[Summary]]


@dataclass
class MockASR:
    failure_rate: float

    async def __call__(self, path: Path) -> str:
        await asyncio.sleep(random.uniform(5, 15))
        if not await asyncio.to_thread(path.is_file):
            raise FileNotFoundError
        if random.random() < self.failure_rate:
            raise RuntimeError("模拟转写失败")
        return (
            "今天的周会决定将录音检索功能推迟到下周三上线，先解决长录音上传中断的问题。"
            "小林在周五前补齐断点续传测试，小陈下周一整理测试报告。"
            "团队约定只有在连续一百次上传全部成功后，才开放灰度发布。"
        )


async def database_call(func, *args):
    # 数据库短暂繁忙时只重试读写操作，避免重复调用外部模型。
    while True:
        try:
            return await asyncio.to_thread(func, *args)
        except sqlite3.OperationalError:
            log.exception("database operation=%s failed, retry in 1s", func.__name__)
            await asyncio.sleep(1)


class WorkerPool:
    def __init__(
        self, settings: Settings, queue: TaskQueue, transcribe: Transcribe, summarize: Summarize
    ):
        self.settings = settings
        self.queue = queue
        self.transcribe = transcribe
        self.summarize = summarize
        self.active: dict[str, asyncio.Task] = {}
        # 每次摘要使用独立列表，SSE 只读取当前尝试的增量，不触发新的推理。
        self.fragments: dict[str, list[str]] = {}

    async def run(self) -> None:
        while True:
            job = await database_call(self.queue.claim)
            if job is None:
                await asyncio.sleep(self.settings.poll_interval)
                continue
            attempt = asyncio.create_task(self.execute(job))
            self.active[job.task_id] = attempt
            try:
                await attempt
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise  # 服务关闭时退出；删除单个任务时继续取下一个
            finally:
                if self.active.get(job.task_id) is attempt:
                    self.active.pop(job.task_id)

    def cancel(self, task_id: str) -> None:
        if attempt := self.active.get(task_id):
            attempt.cancel()

    async def execute(self, job: Job) -> None:
        log.info(
            "task_id=%s run=%d stage=%s retry_count=%d started",
            job.task_id,
            job.run_no,
            job.stage,
            job.retry_count,
        )
        if job.stage == "transcribing":
            try:
                result = await self.transcribe(job.path)
            except Exception:
                log.exception("task_id=%s transcription failed", job.task_id)
                await self.fail(job, "asr_failed", "音频转写失败")
                return
        else:
            parts: list[str] = []
            self.fragments[job.recording_id] = parts
            try:
                summary = await self.summarize(job.transcript, parts.append)
                result = summary.model_dump_json()
            except SummaryError as exc:
                await self.fail(job, exc.code, str(exc))
                return
            except Exception:
                log.exception("task_id=%s summary failed", job.task_id)
                await self.fail(job, "llm_error", "生成摘要时发生异常")
                return
            finally:
                if self.fragments.get(job.recording_id) is parts:
                    self.fragments.pop(job.recording_id)
        await database_call(self.queue.advance, job, result)

    async def fail(self, job: Job, code: str, message: str) -> None:
        delay = None
        if job.retry_count < self.settings.max_retries:
            delay = self.settings.retry_base_seconds * 2**job.retry_count
        await database_call(self.queue.fail, job, code, message, delay)
