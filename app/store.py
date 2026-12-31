import json
import logging
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .errors import NotFound, ServiceError
from .storage import Upload

log = logging.getLogger("uvicorn.error.recordings")
ITEM_FIELDS = "recording_id, task_id, status, filename, size_bytes, created_at"
JOIN = "FROM recordings JOIN tasks USING(recording_id)"


def now() -> str:
    return datetime.now(UTC).isoformat()


class Store:
    def __init__(self, directory: Path):
        self.database = directory / "recordings.sqlite3"
        self.audio = directory / "audio"

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.database, timeout=5)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn

    def initialize(self) -> None:
        self.audio.mkdir(parents=True, exist_ok=True)
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        with closing(sqlite3.connect(self.database)) as conn:
            conn.executescript(schema)
            names = {row[0] for row in conn.execute("SELECT storage_name FROM recordings")}
        # 只在持有目录锁、尚未接收请求时处理本服务生成的文件。
        for path in self.audio.iterdir():
            if not re.fullmatch(r"[0-9a-f]{32}\.(wav|mp3|m4a|aac|part)(\.trash)?", path.name):
                continue
            if path.suffix == ".trash" and path.stem in names:
                path.rename(path.with_suffix(""))
            elif path.name not in names:
                path.unlink()

    def create(self, upload: Upload, key: str | None) -> tuple[dict, bool]:
        task_id = uuid4().hex
        rid = upload.recording_id
        moved = False
        try:
            with self.transaction(write=True) as conn:
                if key is not None:
                    existing = conn.execute(
                        f"SELECT recording_id, task_id, status, sha256 {JOIN} WHERE idempotency_key=?",
                        (key,),
                    ).fetchone()
                    if existing:
                        result = dict(existing)
                        if result.pop("sha256") != upload.digest:
                            raise ServiceError(409, "key_conflict", "该幂等键已用于不同文件")
                        return result, False
                conn.execute(
                    """INSERT INTO recordings
                       (recording_id, filename, storage_name, size_bytes, sha256, idempotency_key, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        rid,
                        upload.filename,
                        upload.target.name,
                        upload.size,
                        upload.digest,
                        key,
                        now(),
                    ),
                )
                conn.execute(
                    """INSERT INTO tasks (task_id, recording_id, status, next_run_at, updated_at)
                       VALUES (?, ?, 'pending', ?, ?)""",
                    (task_id, rid, time.time(), now()),
                )
                upload.temp.rename(upload.target)
                moved = True
        except Exception:
            if moved:
                upload.target.unlink(missing_ok=True)
            raise
        log.info("task_id=%s recording_id=%s status=pending bytes=%d", task_id, rid, upload.size)
        return {"recording_id": rid, "task_id": task_id, "status": "pending"}, True

    def page(self, page: int, page_size: int) -> dict:
        with self.transaction() as conn:
            total = conn.execute("SELECT count(*) FROM recordings").fetchone()[0]
            rows = conn.execute(
                f"""SELECT {ITEM_FIELDS} {JOIN}
                    ORDER BY created_at DESC, recording_id DESC LIMIT ? OFFSET ?""",
                (page_size, (page - 1) * page_size),
            )
            return dict(items=[dict(r) for r in rows], total=total, page=page, page_size=page_size)

    def detail(self, rid: str) -> dict:
        with self.transaction() as conn:
            row = conn.execute(
                f"SELECT {ITEM_FIELDS}, transcript, summary {JOIN} WHERE recording_id=?", (rid,)
            ).fetchone()
        if not row:
            raise NotFound("录音")
        result = dict(row)
        if result["summary"]:
            result["summary"] = json.loads(result["summary"])
        return result

    def task(self, task_id: str) -> dict:
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if not row:
            raise NotFound("任务")
        result = dict(row)
        code, message = result.pop("error_code"), result.pop("error_message")
        result["error"] = {"code": code, "message": message} if code else None
        return result

    def delete(self, rid: str) -> str:
        # 先移到回收路径。提交失败可复原，进程崩溃则在下次启动时根据数据库裁决。
        moved = False
        try:
            with self.transaction(write=True) as conn:
                row = conn.execute(
                    f"SELECT storage_name, task_id {JOIN} WHERE recording_id=?", (rid,)
                ).fetchone()
                if not row:
                    raise NotFound("录音")
                path = self.audio / row["storage_name"]
                trash = path.with_name(path.name + ".trash")
                conn.execute("DELETE FROM recordings WHERE recording_id=?", (rid,))
                if path.exists():
                    path.rename(trash)
                    moved = True
        except Exception:
            if moved:
                trash.rename(path)
            raise
        trash.unlink(missing_ok=True)
        log.info("task_id=%s recording_id=%s deleted", row["task_id"], rid)
        return row["task_id"]
