import asyncio
from io import BytesIO
from threading import Event
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.llm import Summary, SummaryError
from app.main import create_app
from app.queue import TaskQueue
from app.storage import stage_upload
from app.store import Store
from app.worker import MockASR, WorkerPool

SUMMARY = Summary(summary="上线前完成测试。", key_points=["发布计划"], todos=["测试"])


def enqueue(store, count):
    ids = []
    for _ in range(count):
        with stage_upload(store.audio, "test.wav", BytesIO(b"audio")) as upload:
            row, _ = store.create(upload, None)
            ids.append(row["task_id"])
    return ids


@pytest.mark.parametrize(("n", "fails"), [(0.199, True), (0.2, False)])
async def test_mock_asr_defaults(tmp_path, monkeypatch, n, fails):
    sleep = AsyncMock()
    monkeypatch.setattr("app.worker.asyncio.sleep", sleep)
    monkeypatch.setattr("app.worker.random.random", lambda: n)
    audio = tmp_path / "sample.wav"
    audio.touch()
    asr = MockASR(Settings(_env_file=None, asr_failure_rate=0.2).asr_failure_rate)
    if fails:
        with pytest.raises(RuntimeError):
            await asr(audio)
    else:
        assert await asr(audio)
    assert 5 <= sleep.await_args.args[0] <= 15


async def test_exponential_backoff_and_shared_budget(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    (tid,) = enqueue(store, 1)
    queue = TaskQueue(store)
    clock = 2_000_000_000
    monkeypatch.setattr("app.queue.time.time", lambda: clock)
    asr = AsyncMock(side_effect=[RuntimeError(), "文字"])
    llm = AsyncMock(side_effect=SummaryError("llm_timeout", "超时"))
    settings = Settings(data_dir=tmp_path, max_retries=3, retry_base_seconds=1)
    pool = WorkerPool(settings, queue, asr, llm)
    for count, delay in enumerate([1, 2, 4], start=1):
        job = queue.claim()
        await pool.execute(job)
        if count == 2:  # 第二次转写成功，后两次重试留给摘要
            await pool.execute(queue.claim())
        task = store.task(tid)
        assert task["retry_count"] == count
        assert task["next_run_at"] == clock + delay
        assert queue.claim() is None
        clock += delay
    await pool.execute(queue.claim())
    task = store.task(tid)
    assert task["status"] == "failed" and task["error"]["code"] == "llm_timeout"
    assert task["next_run_at"] is None and queue.claim() is None
    assert asr.await_count == 2 and llm.await_count == 3


async def test_three_workers_leave_remaining_jobs_queued(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    enqueue(store, 5)
    barrier = asyncio.Event()
    running = 0

    async def blocked(path):
        nonlocal running
        running += 1
        if running == 3:
            barrier.set()
        await asyncio.Event().wait()

    config = Settings(data_dir=tmp_path, concurrency=3)
    pool = WorkerPool(config, TaskQueue(store), blocked, AsyncMock())
    workers = [asyncio.create_task(pool.run()) for _ in range(config.concurrency)]
    try:
        await asyncio.wait_for(barrier.wait(), timeout=3)
        states = [r["status"] for r in store.page(1, 10)["items"]]
        assert running == 3 and states.count("pending") == 2
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


def test_restart_during_summary_does_not_repeat_transcription(tmp_path):
    settings = Settings(data_dir=tmp_path, poll_interval=0.01)
    asr = AsyncMock(return_value="文字")
    entered = Event()

    async def interrupted(transcript, send):
        send("未完成")
        entered.set()
        await asyncio.Event().wait()

    with TestClient(create_app(settings, transcribe=asr, summarize=interrupted)) as client:
        result = client.post("/v1/recordings", files={"file": ("a.wav", b"abc")}).json()
        assert entered.wait(3)
    llm = AsyncMock(return_value=SUMMARY)
    with TestClient(create_app(settings, transcribe=asr, summarize=llm)) as client:
        url = "/v1/recordings/" + result["recording_id"]
        response = client.get(url + "/summary/stream")
        assert "event: done" in response.text and "未完成" not in response.text
        assert client.get(url).json()["summary"] == SUMMARY.model_dump()
        assert asr.await_count == llm.await_count == 1
