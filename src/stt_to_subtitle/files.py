"""Small filesystem helpers used by both services."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
from typing import Any, Iterator, Sequence
from uuid import uuid4


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def exclusive_file_lock(path: Path) -> Iterator[None]:
    """Serialize publication work across web processes on the same volume."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def write_json_atomic(path: Path, payload: Any) -> None:
    """Write UTF-8 JSON and replace the target only after a complete flush."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(
                payload,
                stream,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def copy_files_atomic(
    pairs: Sequence[tuple[Path, Path]],
    *,
    overwrite: bool,
) -> None:
    """Stage complete file copies before replacing a related target set."""
    if not overwrite:
        for _source, target in pairs:
            if target.exists():
                raise FileExistsError(f"file already exists: {target}")
    staged: list[tuple[Path, Path]] = []
    originals: dict[Path, Path | None] = {}
    installed: list[Path] = []
    try:
        for source, target in pairs:
            if target.is_symlink():
                raise ValueError(f"refusing to replace symlink: {target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(
                f".{target.name}.{os.getpid()}.{uuid4().hex}.tmp"
            )
            staged.append((target, temporary))
            with source.open("rb") as source_stream, temporary.open(
                "wb"
            ) as target_stream:
                shutil.copyfileobj(source_stream, target_stream)
                target_stream.flush()
                os.fsync(target_stream.fileno())
        if not overwrite:
            for target, _temporary in staged:
                if target.exists():
                    raise FileExistsError(f"file already exists: {target}")
        # A rename is atomic for one file only. Preserve each preceding
        # target so a failed later rename cannot leave a mixed subtitle pair.
        for target, temporary in staged[:-1]:
            original = temporary.with_suffix(".previous") if target.exists() else None
            originals[target] = original
            if original is not None:
                shutil.copyfile(target, original)
        try:
            for target, temporary in staged:
                temporary.replace(target)
                installed.append(target)
        except OSError:
            for target in reversed(installed):
                original = originals.pop(target)
                if original is None:
                    target.unlink(missing_ok=True)
                else:
                    original.replace(target)
            raise
    finally:
        for _target, temporary in staged:
            temporary.unlink(missing_ok=True)
        for original in originals.values():
            if original is not None:
                original.unlink(missing_ok=True)
