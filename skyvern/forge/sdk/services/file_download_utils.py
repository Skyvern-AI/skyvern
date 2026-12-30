import itertools
import os
from collections.abc import Iterator
from pathlib import Path


def download_name_candidates(filename: str) -> Iterator[str]:
    """``filename``, then ``name (1).ext``, ``name (2).ext``, and so on."""
    yield filename
    path = Path(filename)
    for number in itertools.count(1):
        yield str(path.with_name(f"{path.stem} ({number}){path.suffix}"))


def publish_unique_download(temporary_path: Path, destination_dir: Path, filename: str) -> Path:
    """Atomically publish a download without replacing an earlier run artifact."""
    names = download_name_candidates(filename)
    while True:
        destination_path = destination_dir / next(names)
        try:
            os.link(temporary_path, destination_path)
        except FileExistsError:
            continue
        temporary_path.unlink()
        return destination_path
