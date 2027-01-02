"""A file read that another thread can end."""

import io
import os
import threading
from typing import Any


class StoppableFile(io.FileIO):
    def __init__(self, file_path: str | os.PathLike[str], stop: threading.Event | None) -> None:
        super().__init__(file_path)
        self._stop = stop

    def readinto(self, buffer: Any, /) -> int:
        if self._stop is not None and self._stop.is_set():
            raise InterruptedError("The caller stopped waiting for this checksum")
        return super().readinto(buffer) or 0
