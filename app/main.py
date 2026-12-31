import asyncio
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import FastAPI, Header, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from filelock import FileLock
from starlette.exceptions import HTTPException

from .config import Settings
from .errors import ServiceError
from .llm import OllamaSummarizer
from .models import Detail, ErrorResponse, Page, Receipt, Task
from .queue import TaskQueue
from .storage import MAX_BYTES, stage_upload
from .store import Store, log
from .worker import MockASR, Summarize, Transcribe, WorkerPool


def error_response(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def errors(*statuses: int) -> dict:
    return {code: {"model": ErrorResponse} for code in statuses}


def create_app(
    settings: Settings | None = None,
    *,
    transcribe: Transcribe | None = None,
    summarize: Summarize | None = None,
) -> FastAPI:
    config = settings or Settings()
    store = Store(config.data_dir)
    queue = TaskQueue(store)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config.data_dir.mkdir(parents=True, exist_ok=True)
        # 避免第二个进程把本进程正在执行的任务当成遗留任务。
        with FileLock(config.data_dir / "worker.lock", timeout=0):
            store.initialize()
            queue.recover()
            async with httpx.AsyncClient(
                base_url=config.ollama_base_url, trust_env=False
            ) as client:
                pool = WorkerPool(
                    config,
                    queue,
                    transcribe or MockASR(config.asr_failure_rate),
                    summarize or OllamaSummarizer(client, config.ollama_model, config.llm_timeout),
                )
                app.state.pool = pool
                workers = [asyncio.create_task(pool.run()) for _ in range(config.concurrency)]
                app.state.workers = workers
                log.info("workers=%d model=%s", len(workers), config.ollama_model)
                try:
                    yield
                finally:
                    for worker in workers:
                        worker.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)

    api = FastAPI(
        title="录音转写与智能摘要",
        version="1.0.0",
        lifespan=lifespan,
        responses={**errors(500), "4XX": {"model": ErrorResponse, "description": "请求错误"}},
    )

    @api.exception_handler(ServiceError)
    async def service_error(request: Request, exc: ServiceError):
        return error_response(exc.status, exc.code, str(exc))

    @api.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, exc: RequestValidationError):
        field = exc.errors()[0]["loc"][-1]
        message = (
            "请用 multipart/form-data 上传 file 文件" if field == "file" else f"参数 {field} 无效"
        )
        return error_response(400, "invalid_request", message)

    @api.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return error_response(exc.status_code, "http_error", str(exc.detail))

    @api.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception):
        log.exception("request failed: %s %s", request.method, request.url.path)
        return error_response(500, "internal_error", "服务内部错误")

    @api.get("/health", responses=errors(503), summary="检查 API 和后台工作协程")
    async def health():
        if any(worker.done() for worker in api.state.workers):
            raise ServiceError(503, "worker_unavailable", "后台工作协程异常退出")
        return {"status": "ok"}

    @api.post(
        "/v1/recordings",
        status_code=202,
        response_model=Receipt,
        responses={200: {"model": Receipt, "description": "幂等重放"}, **errors(400, 409, 413)},
        summary="上传录音",
    )
    def upload(
        file: UploadFile,
        response: Response,
        idempotency_key: Annotated[str | None, Header(max_length=128)] = None,
    ):
        if file.size is not None and file.size > MAX_BYTES:
            raise ServiceError(413, "file_too_large", "文件大小不得超过 50 MiB")
        key = idempotency_key.strip() if idempotency_key is not None else None
        if key == "":
            raise ServiceError(400, "invalid_key", "幂等键不能为空")
        with stage_upload(store.audio, file.filename or "", file.file) as staged:
            receipt, created = store.create(staged, key)
        if not created:
            response.status_code = 200
        return receipt

    @api.get(
        "/v1/tasks/{task_id}",
        response_model=Task,
        responses=errors(404),
        summary="查询处理阶段和错误",
    )
    def task(task_id: str):
        return store.task(task_id)

    @api.post(
        "/v1/tasks/{task_id}/retry",
        status_code=202,
        response_model=Receipt,
        responses=errors(404, 409),
        summary="重试失败的任务",
    )
    def retry(task_id: str):
        return queue.retry(task_id)

    @api.get(
        "/v1/recordings", response_model=Page, responses=errors(400), summary="按创建时间倒序分页"
    )
    def recordings(
        page: Annotated[int, Query(ge=1, le=2**31 - 1)] = 1,
        page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    ):
        return store.page(page, page_size)

    @api.get(
        "/v1/recordings/{recording_id}",
        response_model=Detail,
        responses=errors(404),
        summary="查看转写与摘要",
    )
    def detail(recording_id: str):
        return store.detail(recording_id)

    @api.get(
        "/v1/recordings/{recording_id}/summary/stream",
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {}}}, **errors(404)},
        summary="订阅真实摘要增量（SSE）",
    )
    async def stream(recording_id: str):
        await asyncio.to_thread(store.detail, recording_id)  # 发出 SSE 响应头之前确定是否 404
        return StreamingResponse(
            api.state.pool.streams.listen(store, recording_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @api.delete(
        "/v1/recordings/{recording_id}",
        status_code=204,
        responses=errors(404),
        summary="删除录音、文件和任务",
    )
    async def delete(recording_id: str):
        task_id = await asyncio.to_thread(store.delete, recording_id)
        api.state.pool.cancel(task_id)

    return api


app = create_app()
