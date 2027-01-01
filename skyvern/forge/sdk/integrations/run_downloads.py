"""Saves the files a catalog action downloaded as files of its workflow run."""

from __future__ import annotations

from typing import Any

from skyvern.forge import app

MAX_ITEMS = 1000
MAX_TOTAL_BYTES = 1024 * 1024 * 1024


async def save_run_downloads(
    *,
    organization_id: str,
    run_download_id: str | None,
    workflow_run_id: str,
    files: list[dict[str, Any]],
    errors: list[dict[str, str]],
    failure: str,
    workflow_run_block_id: str = "",
) -> dict[str, Any]:
    """Save ``files`` (each an ``id`` and a local ``path``) to the run and return the step's output. If any item could
    not be downloaded or saved, raise ``failure`` with that output after saving the rest."""
    # The action runner imports the modules that call this, and the block module imports the integration action block.
    from skyvern.forge.sdk.integrations.action_runners import ActionRunFailed
    from skyvern.forge.sdk.workflow.models.block import name_run_files, register_workflow_downloads

    try:
        held = (
            await app.STORAGE.get_current_attempt_downloaded_files(
                organization_id=organization_id, run_id=run_download_id
            )
            if files
            else []
        )
    except Exception as exc:
        raise ActionRunFailed(
            "Could not check existing workflow files before saving downloads.",
            {
                "files": [],
                "downloaded_file_urls": [],
                "errors": [*errors, *({"item": item["id"], "error": "registration_failed"} for item in files)],
            },
        ) from exc
    names, paths = name_run_files([item["path"] for item in files], held)
    registered = (
        await register_workflow_downloads(
            organization_id=organization_id,
            run_download_id=run_download_id,
            workflow_run_id=workflow_run_id,
            workflow_run_block_id=workflow_run_block_id,
            files=paths,
        )
        if paths
        else held
    )
    by_name = {item.filename: item for item in [*held, *registered]}
    output: dict[str, Any] = {"files": [], "errors": errors, "downloaded_file_urls": []}
    for item in files:
        name, checksum = names[item["path"]]
        file = by_name.get(name)
        if file is None or (file.checksum and file.checksum != checksum):
            output["errors"].append({"item": item["id"], "error": "registration_failed"})
            continue
        output["files"].append({"id": item["id"], "filename": file.filename, "url": file.url})
        output["downloaded_file_urls"].append(file.url)
    if output["errors"]:
        raise ActionRunFailed(failure, output)
    return output
