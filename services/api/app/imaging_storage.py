"""Private local paths: only server-generated UUID components, never upload names."""

import hashlib
import os
import shutil
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from fastapi import HTTPException

from .config import Settings


def storage(settings: Settings) -> Path:
    if not settings.imaging_root:
        raise HTTPException(503, "IMAGING_DISABLED")
    root = Path(settings.imaging_root)
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    return root


def job_path(settings: Settings, job_id: UUID) -> Path:
    return storage(settings) / str(job_id)


def write_private(path: Path, data: bytes | BinaryIO):
    # Only the temporary copy can be incomplete after a crash.
    temp = path.with_suffix(".part")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as target:
        if isinstance(data, bytes):
            target.write(data)
        else:
            shutil.copyfileobj(data, target, length=1024**2)
    temp.replace(path)


def checksum(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()
