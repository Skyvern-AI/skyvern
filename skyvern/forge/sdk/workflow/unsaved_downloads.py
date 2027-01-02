import asyncio
from collections.abc import Collection, Mapping
from contextlib import suppress
from pathlib import Path

import structlog

from skyvern.constants import BROWSER_DOWNLOADING_SUFFIX, GET_DOWNLOADED_FILES_TIMEOUT
from skyvern.forge import app
from skyvern.forge.sdk.api.files import calculate_sha256_for_file
from skyvern.forge.sdk.artifact.download_save_budget import download_save_timeout
from skyvern.forge.sdk.schemas.files import FileInfo

LOG = structlog.get_logger()

_MAX_NAMED_FILES = 5


async def _checksums_by_name(paths: Collection[Path]) -> dict[str, str]:
    checksums: dict[str, str] = {}
    for path in paths:
        try:
            checksums[path.name] = await asyncio.to_thread(calculate_sha256_for_file, str(path))
        except OSError:
            continue
    return checksums


async def _names_without_a_saved_copy(
    organization_id: str, run_ids: Collection[str], landed: Mapping[str, int], checksums: Mapping[str, str]
) -> set[str] | None:
    saved: list[FileInfo] = []
    for run_id in run_ids:
        try:
            async with asyncio.timeout(GET_DOWNLOADED_FILES_TIMEOUT):
                saved += await app.STORAGE.get_current_attempt_downloaded_files(
                    organization_id=organization_id, run_id=run_id
                )
        except Exception:
            LOG.warning("Could not read the run's saved downloads", run_id=run_id, exc_info=True)
            return None

    def is_copy_of(file: FileInfo, name: str, size: int) -> bool:
        return (
            file.filename == name
            and file.file_size in (size, None)
            and (name not in checksums or file.checksum in (checksums[name], None))
        )

    return {name for name, size in landed.items() if not any(is_copy_of(file, name, size) for file in saved)}


async def save_landed_downloads(
    organization_id: str,
    run_id: str,
    downloads: Collection[Path],
    replaced: Collection[Path] = (),
    other_run_ids: Collection[str] = (),
) -> list[str]:
    """Save again the downloads that have no saved copy, and return the names that still have none.

    A file counts as unsaved only when that second save fails too and the run's saved files can be read. The files in
    ``replaced`` took the name of an earlier one, so their content must match the saved copy as well. A
    copy saved under one of ``other_run_ids`` counts too."""
    landed: dict[str, int] = {}
    for path in downloads:
        if not path.name.endswith(BROWSER_DOWNLOADING_SUFFIX):
            with suppress(OSError):
                landed[path.name] = path.stat().st_size
    if not landed:
        return []
    checksums = await _checksums_by_name(replaced)
    run_ids = {run_id, *other_run_ids}
    missing = await _names_without_a_saved_copy(organization_id, run_ids, landed, checksums)
    if missing is None:
        missing = set(landed)
    if not missing:
        return []
    try:
        async with download_save_timeout():
            await app.STORAGE.save_downloaded_files(
                organization_id=organization_id,
                run_id=run_id,
                files={path.name: str(path) for path in downloads if path.name in missing},
            )
        return []
    except Exception:
        LOG.warning("Second save of the step's downloads failed", run_id=run_id, exc_info=True)
    unsaved = sorted(await _names_without_a_saved_copy(organization_id, run_ids, landed, checksums) or ())
    if unsaved:
        LOG.error("Downloaded files could not be saved", run_id=run_id, unsaved_file_count=len(unsaved))
    return unsaved


def unsaved_downloads_failure_reason(names: list[str]) -> str:
    listed = ", ".join(names[:_MAX_NAMED_FILES])
    if len(names) > _MAX_NAMED_FILES:
        listed += f" and {len(names) - _MAX_NAMED_FILES} more"
    return f"The download finished, but Skyvern could not save it, so it is missing from the run's files: {listed}."
