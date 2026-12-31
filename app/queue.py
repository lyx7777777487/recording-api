"""用 SQLite 保存可执行时间。每次只认领一个阶段，外部调用不占用数据库事务。"""

import time
from dataclasses import dataclass
from pathlib import Path

from .errors import NotFound, ServiceError
from .store import JOIN, Store, log, now


@dataclass(frozen=True)
class Job:
    task_id: str
    recording_id: str
    stage: str
    run_no: int
    retry_count: int
    path: Path
    transcript: str | None


class TaskQueue:
    def __init__(self, store: Store):
        self.store = store

    def recover(self) -> None:
        # 调用方持有数据目录独占锁，未完成且没有调度时间的任务均由上次进程留下。
        with self.store.transaction(write=True) as conn:
            rows = conn.execute(
                """SELECT task_id, status FROM tasks WHERE next_run_at IS NULL
                   AND status IN ('transcribing', 'summarizing')"""
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE tasks SET next_run_at=?, updated_at=? WHERE task_id=?",
                    (time.time(), now(), row["task_id"]),
                )
                log.info("task_id=%s recovered stage=%s", row["task_id"], row["status"])

    def claim(self) -> Job | None:
        with self.store.transaction(write=True) as conn:
            row = conn.execute(
                f"""SELECT task_id, recording_id, run_no, retry_count, storage_name, transcript
                    {JOIN} WHERE next_run_at <= ? ORDER BY next_run_at LIMIT 1""",
                (time.time(),),
            ).fetchone()
            if row is None:
                return None
            # 手动重试和重启都按已提交的转写结果选择起点。
            stage = "summarizing" if row["transcript"] is not None else "transcribing"
            conn.execute(
                """UPDATE tasks SET status=?, next_run_at=NULL, updated_at=?,
                   error_code=NULL, error_message=NULL WHERE task_id=?""",
                (stage, now(), row["task_id"]),
            )
            return Job(
                row["task_id"],
                row["recording_id"],
                stage,
                row["run_no"],
                row["retry_count"],
                self.store.audio / row["storage_name"],
                row["transcript"],
            )

    def advance(self, job: Job, result: str) -> None:
        transcribed = job.stage == "transcribing"
        status = "summarizing" if transcribed else "done"
        with self.store.transaction(write=True) as conn:
            updated = conn.execute(
                """UPDATE tasks SET status=?, next_run_at=?, updated_at=?
                   WHERE task_id=? AND run_no=? AND status=? AND next_run_at IS NULL""",
                (
                    status,
                    time.time() if transcribed else None,
                    now(),
                    job.task_id,
                    job.run_no,
                    job.stage,
                ),
            )
            if not updated.rowcount:
                return  # 执行期间录音已被删除，丢弃迟到的结果
            column = "transcript" if transcribed else "summary"
            conn.execute(
                f"UPDATE recordings SET {column}=? WHERE recording_id=?",
                (result, job.recording_id),
            )
        log.info("task_id=%s run=%d status=%s", job.task_id, job.run_no, status)

    def fail(self, job: Job, code: str, message: str, delay: float | None) -> None:
        status = "failed" if delay is None else job.stage
        due = None if delay is None else time.time() + delay
        with self.store.transaction(write=True) as conn:
            updated = conn.execute(
                """UPDATE tasks SET status=?, error_code=?, error_message=?, next_run_at=?,
                   retry_count=retry_count+?, updated_at=?
                   WHERE task_id=? AND run_no=? AND status=? AND next_run_at IS NULL""",
                (
                    status,
                    code,
                    message,
                    due,
                    int(delay is not None),
                    now(),
                    job.task_id,
                    job.run_no,
                    job.stage,
                ),
            )
        if updated.rowcount:
            log.warning(
                "task_id=%s run=%d stage=%s error=%s status=%s retry_in_seconds=%s",
                job.task_id,
                job.run_no,
                job.stage,
                code,
                status,
                delay,
            )

    def retry(self, task_id: str) -> dict:
        with self.store.transaction(write=True) as conn:
            row = conn.execute(
                "SELECT recording_id, status, run_no FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if not row:
                raise NotFound("任务")
            if row["status"] != "failed":
                raise ServiceError(409, "not_failed", "只有失败的任务可以重试")
            conn.execute(
                """UPDATE tasks SET status='pending', run_no=run_no+1, retry_count=0,
                   error_code=NULL, error_message=NULL, next_run_at=?, updated_at=?
                   WHERE task_id=?""",
                (time.time(), now(), task_id),
            )
        log.info("task_id=%s manual_retry run=%d status=pending", task_id, row["run_no"] + 1)
        return {"recording_id": row["recording_id"], "task_id": task_id, "status": "pending"}
