PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS recordings (
    recording_id    TEXT PRIMARY KEY NOT NULL,
    filename        TEXT NOT NULL,                 -- 仅展示，不参与磁盘路径拼接
    storage_name    TEXT UNIQUE NOT NULL,
    size_bytes      INTEGER NOT NULL CHECK (size_bytes BETWEEN 1 AND 52428800),
    sha256          TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,                   -- SQLite 允许多个 NULL
    created_at      TEXT NOT NULL,
    transcript      TEXT,
    summary         TEXT CHECK (summary IS NULL OR json_valid(summary))
);

CREATE INDEX IF NOT EXISTS recordings_by_time
    ON recordings (created_at DESC, recording_id DESC);

CREATE TABLE IF NOT EXISTS tasks (
    task_id       TEXT PRIMARY KEY NOT NULL,
    recording_id  TEXT NOT NULL UNIQUE REFERENCES recordings(recording_id) ON DELETE CASCADE,
    status        TEXT NOT NULL CHECK (status IN
                  ('pending', 'transcribing', 'summarizing', 'done', 'failed')),
    run_no        INTEGER NOT NULL DEFAULT 1,
    retry_count   INTEGER NOT NULL DEFAULT 0 CHECK (retry_count BETWEEN 0 AND 3),
    next_run_at   REAL,                           -- 到期可认领，执行中与终态均为空
    error_code    TEXT,
    error_message TEXT,
    updated_at    TEXT NOT NULL,
    CHECK (status NOT IN ('done', 'failed') OR next_run_at IS NULL),
    CHECK (status <> 'pending' OR next_run_at IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS tasks_due ON tasks (next_run_at) WHERE next_run_at IS NOT NULL;
