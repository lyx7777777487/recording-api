"""通过 HTTP 验收上传、查询和任务操作，仅替换两个耗时的外部步骤。"""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.llm import Summary, SummaryError
from app.main import create_app

TRANSCRIPT = "周五上线，林工负责回归。"
SUMMARY = Summary(summary="确定周五上线。", key_points=["周五上线"], todos=["林工回归"])


async def transcribe(path: Path) -> str:
    return TRANSCRIPT


async def summarize(transcript, on_delta):
    assert transcript == TRANSCRIPT
    on_delta(SUMMARY.model_dump_json())
    return SUMMARY


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path, max_retries=0, concurrency=3, poll_interval=0.02)


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings, transcribe=transcribe, summarize=summarize)) as api:
        yield api


def upload(client, name="meeting.wav", content=b"audio", **kwargs):
    return client.post("/v1/recordings", files={"file": (name, content)}, **kwargs)


def assert_error(response, status):
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] and error["message"]


def wait_for_status(client, task_id, expected):
    deadline = time.monotonic() + 5
    while True:
        task = client.get(f"/v1/tasks/{task_id}").raise_for_status().json()
        if task["status"] == expected:
            return task
        assert time.monotonic() < deadline and task["status"] not in ("failed", "done"), task
        time.sleep(0.01)


def test_upload_finishes_before_asr_and_delete_cleans_up(settings):
    release = Event()
    files = []

    async def blocked_asr(path):
        files.append(path)
        assert await asyncio.to_thread(release.wait, 5)
        return TRANSCRIPT

    with TestClient(create_app(settings, transcribe=blocked_asr, summarize=summarize)) as api:
        response = upload(api, "../../采访.MP3")
        assert response.status_code == 202
        result = response.json()
        assert set(result) == {"recording_id", "task_id", "status"}
        assert result["status"] == "pending"
        tid = result["task_id"]
        url = f"/v1/recordings/{result['recording_id']}"
        wait_for_status(api, tid, "transcribing")
        assert_error(api.post(f"/v1/tasks/{tid}/retry"), 409)
        release.set()
        task = wait_for_status(api, tid, "done")
        assert task["error"] is None and task["retry_count"] == 0
        assert files[0].read_bytes() == b"audio"
        detail = api.get(url).json()
        assert detail["filename"] == "采访.MP3" and detail["size_bytes"] == 5
        assert detail["transcript"] == TRANSCRIPT and detail["summary"] == SUMMARY.model_dump()
        assert_error(api.post(f"/v1/tasks/{tid}/retry"), 409)

        assert api.delete(url).status_code == 204
        assert not files[0].exists()
        assert api.get("/v1/recordings").json()["total"] == 0
        assert_error(api.get(url), 404)
        assert_error(api.get(f"/v1/tasks/{tid}"), 404)
        assert_error(api.post(f"/v1/tasks/{tid}/retry"), 404)
        assert_error(api.delete(url), 404)


def test_delete_while_summarizing(settings):
    release = Event()
    started = Event()

    async def blocked_summary(transcript, on_delta):
        started.set()
        assert await asyncio.to_thread(release.wait, 5)
        return await summarize(transcript, on_delta)

    with TestClient(create_app(settings, transcribe=transcribe, summarize=blocked_summary)) as api:
        job = upload(api).json()
        url = f"/v1/recordings/{job['recording_id']}"
        try:
            assert started.wait(5)
            wait_for_status(api, job["task_id"], "summarizing")
            assert api.get(url).json()["summary"] is None
            assert api.delete(url).status_code == 204
        finally:
            release.set()
        assert_error(api.get(url), 404)
        assert_error(api.get(f"/v1/tasks/{job['task_id']}"), 404)


def test_retry_only_once_and_resume_at_summary(settings):
    files = []
    calls = 0

    async def capture_asr(path):
        files.append(path)
        return TRANSCRIPT

    async def fail_once(transcript, on_delta):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise SummaryError("llm_timeout", "摘要超时")
        return await summarize(transcript, on_delta)

    with TestClient(create_app(settings, transcribe=capture_asr, summarize=fail_once)) as api:
        tid = upload(api).json()["task_id"]
        task = wait_for_status(api, tid, "failed")
        assert task["error"]["code"] == "llm_timeout"
        assert api.get("/v1/recordings").json()["items"][0]["status"] == "failed"
        url = f"/v1/tasks/{tid}/retry"
        retry = api.post(url)
        assert retry.status_code == 202 and retry.json()["task_id"] == tid
        assert_error(api.post(url), 409)
        assert wait_for_status(api, tid, "done")["error"] is None
        assert len(files) == 1 and calls == 2


def test_idempotency_key_checks_content(client):
    headers = {"Idempotency-Key": "upload-1"}
    first = upload(client, headers=headers)
    replay = upload(client, headers=headers)
    assert first.status_code == 202 and replay.status_code == 200
    for key in ("recording_id", "task_id"):
        assert replay.json()[key] == first.json()[key]
    assert_error(upload(client, content=b"different", headers=headers), 409)
    assert client.get("/v1/recordings").json()["total"] == 1
    assert client.delete(f"/v1/recordings/{first.json()['recording_id']}").status_code == 204
    assert upload(client, headers=headers).status_code == 202


def test_concurrent_uploads_share_one_task(client):
    def submit():
        return upload(client, headers={"Idempotency-Key": "same-request"})

    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = [pool.submit(submit) for _ in range(4)]
        responses = [future.result() for future in pending]
    assert sorted(r.status_code for r in responses) == [200, 200, 200, 202]
    assert len({r.json()["task_id"] for r in responses}) == 1
    assert client.get("/v1/recordings").json()["total"] == 1


def test_page_order_and_status(client):
    ids = []
    for name in ("one.wav", "two.m4a", "three.aac"):
        result = upload(client, name).json()
        ids.append(result["recording_id"])
        wait_for_status(client, result["task_id"], "done")
    rows = []
    for page in (1, 2):
        data = client.get(f"/v1/recordings?page={page}&page_size=2").json()
        assert (data["page"], data["page_size"], data["total"]) == (page, 2, 3)
        assert len(data["items"]) == (2 if page == 1 else 1)
        rows.extend(data["items"])
    assert [row["recording_id"] for row in rows] == ids[::-1]
    assert all(row["status"] == "done" and row["task_id"] and row["created_at"] for row in rows)


@pytest.mark.parametrize("query", ["page=0", "page=x", "page_size=-1", "page_size=101"])
def test_invalid_pagination(client, query):
    assert_error(client.get(f"/v1/recordings?{query}"), 400)


def test_missing_empty_and_unsupported_file(client):
    assert_error(client.post("/v1/recordings"), 400)
    assert_error(upload(client, content=b""), 400)
    assert_error(upload(client, "note.wav.exe"), 400)
    assert_error(upload(client, "no-extension"), 400)
    assert client.get("/v1/recordings").json()["total"] == 0


def test_size_limit_counts_file_bytes_only(client, tmp_path):
    limit = 50 * 1024**2
    with (tmp_path / "boundary.wav").open("w+b") as audio:
        audio.truncate(limit)
        assert upload(client, content=audio).status_code == 202
        audio.truncate(limit + 1)
        audio.seek(0)
        assert_error(upload(client, content=audio), 413)
    assert client.get("/v1/recordings").json()["total"] == 1


def test_stream_finished_recording_and_missing(client):
    job = upload(client).json()
    wait_for_status(client, job["task_id"], "done")
    url = f"/v1/recordings/{job['recording_id']}/summary/stream"
    response = client.get(url)
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "event: done" in response.text and SUMMARY.summary in response.text
    assert_error(client.get("/v1/recordings/missing/summary/stream"), 404)


@pytest.mark.parametrize("key", [" ", "a" * 129])
def test_invalid_idempotency_key(client, key):
    assert_error(upload(client, headers={"Idempotency-Key": key}), 400)
    assert client.get("/v1/recordings").json()["total"] == 0


def test_openapi_matches_error_contract(client):
    paths = client.get("/openapi.json").json()["paths"]
    upload_responses = paths["/v1/recordings"]["post"]["responses"]
    assert {"200", "202", "400", "409", "413"} <= upload_responses.keys()
    assert "422" not in upload_responses
    stream = paths["/v1/recordings/{recording_id}/summary/stream"]["get"]
    assert "text/event-stream" in stream["responses"]["200"]["content"]
    assert_error(client.get("/v1/unknown"), 404)
    assert_error(client.put("/v1/recordings"), 405)
