from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from .llm import Summary


class Problem(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: Problem


class Receipt(BaseModel):
    recording_id: str
    task_id: str
    status: Literal["pending", "transcribing", "summarizing", "done", "failed"]


class Task(Receipt):
    run_no: int
    retry_count: int
    next_run_at: float | None
    error: Problem | None
    updated_at: datetime


class Recording(Receipt):
    filename: str
    size_bytes: int
    created_at: datetime


class Detail(Recording):
    transcript: str | None
    summary: Summary | None


class Page(BaseModel):
    items: list[Recording]
    page: int
    page_size: int
    total: int
