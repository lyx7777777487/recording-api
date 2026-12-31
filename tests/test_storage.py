from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pytest

from app.errors import NotFound
from app.storage import stage_upload
from app.store import Store


def test_identical_uploads_are_serialized(tmp_path):
    store = Store(tmp_path)
    store.initialize()

    def send(_):
        with stage_upload(store.audio, "../../demo.WAV", BytesIO(b"audio")) as upload:
            return store.create(upload, "same-key")

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(send, range(6)))
    assert sum(created for _, created in results) == 1
    assert len({row["task_id"] for row, _ in results}) == 1
    (path,) = store.audio.iterdir()
    row = results[0][0]
    assert path == store.audio / (row["recording_id"] + ".wav")
    assert store.detail(row["recording_id"])["filename"] == "demo.WAV"
    store.delete(row["recording_id"])
    assert not list(store.audio.iterdir())
    with pytest.raises(NotFound):
        store.task(row["task_id"])


def test_restore_interrupted_delete_and_clean_orphans(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    with stage_upload(store.audio, "test.wav", BytesIO(b"audio")) as upload:
        store.create(upload, None)
    upload.target.rename(upload.target.with_suffix(".wav.trash"))
    for suffix in [".mp3", ".aac.trash", ".part"]:
        (store.audio / ("a" * 32 + suffix)).touch()
    unrelated = store.audio / "other.wav"
    unrelated.touch()
    store.initialize()
    assert sorted(store.audio.iterdir()) == sorted([upload.target, unrelated])
    assert upload.target.read_bytes() == b"audio"


def test_transaction_rolls_back_when_file_cannot_be_published(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()

    def fail_rename(path, target):
        raise OSError("模拟磁盘故障")

    with pytest.raises(OSError, match="磁盘故障"):
        with stage_upload(store.audio, "test.wav", BytesIO(b"audio")) as upload:
            monkeypatch.setattr(type(upload.temp), "rename", fail_rename)
            store.create(upload, "disk-error")
    assert store.page(1, 10)["total"] == 0
    assert not list(store.audio.iterdir())
    with store.transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
