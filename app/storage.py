import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from .errors import ServiceError

MAX_BYTES = 50 * 1024 * 1024
EXTENSIONS = {".wav", ".mp3", ".m4a", ".aac"}


@dataclass(frozen=True)
class Upload:
    recording_id: str
    filename: str
    size: int
    digest: str
    temp: Path
    target: Path


@contextmanager
def stage_upload(folder: Path, name: str, source: BinaryIO) -> Iterator[Upload]:
    """先在目标目录分块暂存，事务内只需重命名，重放或异常均清理临时文件。"""
    filename = Path(name.replace("\\", "/")).name
    suffix = Path(filename).suffix.lower()
    if suffix not in EXTENSIONS:
        raise ServiceError(400, "invalid_extension", "仅支持 wav、mp3、m4a、aac 文件")
    recording_id = uuid4().hex
    target = folder / (recording_id + suffix)
    temp = target.with_suffix(".part")
    digest = hashlib.sha256()
    size = 0
    try:
        with temp.open("xb") as out:
            while block := source.read(1024 * 1024):
                size += len(block)
                if size > MAX_BYTES:
                    raise ServiceError(413, "file_too_large", "文件大小不得超过 50 MiB")
                digest.update(block)
                out.write(block)
        if not size:
            raise ServiceError(400, "empty_file", "音频文件不能为空")
        yield Upload(recording_id, filename, size, digest.hexdigest(), temp, target)
    finally:
        temp.unlink(missing_ok=True)
