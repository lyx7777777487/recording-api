import asyncio
import json

import httpx
import pytest

from app.llm import OllamaSummarizer, Summary, SummaryError

RESULT = {
    "summary": "评审已通过。",
    "key_points": ["评审通过"],
    "todos": ["小李周五发布"],
}
TEXT = json.dumps(RESULT, ensure_ascii=False)


def chunk(text: str, done: bool = False) -> str:
    return json.dumps({"message": {"content": text}, "done": done}, ensure_ascii=False) + "\n"


@pytest.mark.parametrize("model", ["qwen2.5:1.5b", "qwen3.5:9b"])
async def test_streaming_summary(model):
    transcript = "评审已通过，小李周五发布。"
    deltas = []
    pieces = [TEXT[:15], TEXT[15:]]

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            # 网络分片可以恰好落在一个汉字的中间。
            first = chunk(pieces[0]).encode()
            split = first.index("评".encode()) + 1
            yield first[:split]
            yield first[split:]
            assert deltas == [pieces[0]]
            yield ("\n" + chunk(pieces[1], done=True)).encode()

    def respond(request):
        assert request.method == "POST" and request.url.path == "/api/chat"
        body = json.loads(request.content)
        assert body["model"] == model and body["stream"] is True
        assert body["messages"][-1] == {"role": "user", "content": transcript}
        assert body["format"] == Summary.model_json_schema()
        if model.startswith("qwen3"):
            assert body["think"] is False
        else:
            assert "think" not in body
        return httpx.Response(200, stream=Stream())

    async with httpx.AsyncClient(
        base_url="http://ollama", transport=httpx.MockTransport(respond)
    ) as client:
        summarize = OllamaSummarizer(client, model, 10)
        result = await summarize(transcript, deltas.append)
    assert result.model_dump() == RESULT
    assert deltas == pieces


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (404, "no model", "llm_model_not_found"),
        (503, "server error", "llm_unavailable"),
        (200, '{"error":"runtime error"}', "llm_unavailable"),
        (200, "not NDJSON", "llm_invalid_response"),
        (200, "{}", "llm_invalid_response"),
        (200, chunk(TEXT), "llm_invalid_response"),
        (200, chunk(TEXT) + '{"done":true,"done_reason":"length"}', "llm_invalid_response"),
        (200, chunk("not JSON", True), "llm_invalid_response"),
        (200, chunk('{"summary":"只有一句话"}', True), "llm_invalid_response"),
        (200, chunk(json.dumps({**RESULT, "extra": 1}), True), "llm_invalid_response"),
        (200, chunk(json.dumps({**RESULT, "summary": " "}), True), "llm_invalid_response"),
        (200, chunk(json.dumps({**RESULT, "key_points": [1]}), True), "llm_invalid_response"),
        (200, chunk(json.dumps({**RESULT, "todos": "无"}), True), "llm_invalid_response"),
    ],
)
async def test_reject_bad_responses(status, body, code):
    transport = httpx.MockTransport(lambda request: httpx.Response(status, text=body))
    async with httpx.AsyncClient(base_url="http://ollama", transport=transport) as client:
        with pytest.raises(SummaryError) as error:
            await OllamaSummarizer(client, "test", 10)("转写", lambda _: None)
    assert error.value.code == code


@pytest.mark.parametrize("cause", ["httpx", "total"])
async def test_timeout(cause):
    async def respond(request):
        if cause == "httpx":
            raise httpx.ReadTimeout("read timed out")
        await asyncio.Event().wait()

    async with httpx.AsyncClient(
        base_url="http://ollama", transport=httpx.MockTransport(respond)
    ) as client:
        summarize = OllamaSummarizer(client, "test", 0.02)
        async with asyncio.timeout(1):
            with pytest.raises(SummaryError) as error:
                await summarize("转写", lambda _: None)
    assert error.value.code == "llm_timeout"
