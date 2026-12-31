from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pytest

from app.errors import NotFound, ServiceError
from app.queue import TaskQueue
from app.storage import stage_upload
from app.store import Store


@pytest.fixture
def queue(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    with stage_upload(store.audio, "test.mp3", BytesIO(b"hello")) as upload:
        store.create(upload, None)
    return TaskQueue(store)


def test_exclusive_claim_and_crash_recovery(queue):
    with ThreadPoolExecutor(3) as pool:
        jobs = list(pool.map(lambda _: queue.claim(), range(3)))
    (job,) = [j for j in jobs if j]
    assert job.stage == "transcribing"
    queue.recover()
    assert queue.claim() == job
    queue.advance(job, "整理会议记录")
    summary_job = queue.claim()
    assert summary_job.stage == "summarizing"
    queue.recover()
    assert queue.claim() == summary_job
    assert summary_job.transcript == "整理会议记录"
    queue.advance(summary_job, '{"summary":"会议","todos":[],"key_points":[]}')
    queue.recover()
    assert queue.claim() is None
    assert queue.store.task(job.task_id)["status"] == "done"


def test_restart_keeps_backoff(queue):
    job = queue.claim()
    queue.fail(job, "timeout", "超时", 60)
    queue.recover()
    assert queue.claim() is None
    assert queue.store.task(job.task_id)["retry_count"] == 1


def test_concurrent_manual_retry_and_late_result(queue):
    job = queue.claim()
    queue.fail(job, "asr_failed", "转写失败", None)

    def retry(_):
        try:
            return queue.retry(job.task_id)["status"]
        except ServiceError as exc:
            assert exc.status == 409
            return "conflict"

    with ThreadPoolExecutor(5) as pool:
        statuses = list(pool.map(retry, range(5)))
    assert statuses.count("pending") == 1
    new_job = queue.claim()
    assert new_job.run_no == 2
    queue.advance(job, "过期的转写")
    assert queue.store.detail(job.recording_id)["transcript"] is None
    queue.store.delete(job.recording_id)
    queue.advance(new_job, "删除后完成")
    with pytest.raises(NotFound):
        queue.store.task(job.task_id)
