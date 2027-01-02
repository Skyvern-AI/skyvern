import ast
import asyncio
import base64
import functools
import hashlib
import importlib.util
import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncGenerator, Callable, Sequence, cast
from urllib.parse import quote

import libcst as cst
import structlog
from fastapi import HTTPException
from opentelemetry import metrics

from skyvern.config import settings
from skyvern.constants import (
    BROWSER_DOWNLOADING_SUFFIX,
    GET_DOWNLOADED_FILES_TIMEOUT,
)
from skyvern.core.script_generations.constants import SCRIPT_TASK_BLOCKS
from skyvern.core.script_generations.generate_script import _build_block_fn, create_or_update_script_block
from skyvern.core.script_generations.script_skyvern_page import script_run_context_manager
from skyvern.errors.errors import UserDefinedError, filter_to_user_defined_codes
from skyvern.exceptions import (
    BROWSER_CONNECTION_LOST_ERROR_CODE,
    CachedDownloadError,
    DownloadSaveIncompleteError,
    FailureWithShortReason,
    IllegitCompleteScriptTermination,
    InProcessScriptExecutionDenied,
    MissingBrowserState,
    ScriptTerminationException,
    StepTerminationError,
    TaskNotFound,
    WorkflowRunContextNotInitialized,
    WorkflowRunNotFound,
)
from skyvern.forge import app
from skyvern.forge.antibot_evidence import prompt_evidence_str
from skyvern.forge.prompts import prompt_engine
from skyvern.forge.sdk.api.files import (
    check_downloading_files_and_wait_for_download_to_complete,
    get_path_for_workflow_download_directory,
    list_files_in_directory,
    rename_file,
    resolve_run_download_id,
    wait_for_pending_renames,
)
from skyvern.forge.sdk.api.llm.api_handler_factory import (
    get_org_aware_primary_llm_api_handler,
    get_org_aware_secondary_llm_api_handler,
)
from skyvern.forge.sdk.api.llm.us_only import hold_context_to_us_only
from skyvern.forge.sdk.api.llm.utils import llm_response_log_metadata
from skyvern.forge.sdk.artifact.download_save_budget import download_save_timeout
from skyvern.forge.sdk.artifact.models import ArtifactType
from skyvern.forge.sdk.artifact.storage.base import get_download_retry_started_at, is_file_from_retry_attempt
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.hashing import diagnostic_fingerprint
from skyvern.forge.sdk.db import unstored_run_texts
from skyvern.forge.sdk.db.enums import TaskType, is_recipe_billing_workflow_run_trigger_type
from skyvern.forge.sdk.executor.run_liveness import (
    block_outcome_authority,
    run_lease_lost,
    run_lease_state,
    run_lease_tasks_enabled,
    run_write_authority,
)
from skyvern.forge.sdk.experimentation.workflow_block_engine import run_honors_chosen_engine
from skyvern.forge.sdk.integrations.credential_resolution import CONNECT_ACCOUNT_DIRECTLY
from skyvern.forge.sdk.models import Step, StepStatus
from skyvern.forge.sdk.schemas.files import FileInfo
from skyvern.forge.sdk.schemas.tasks import Task, TaskOutput, TaskStatus
from skyvern.forge.sdk.schemas.workflow_runs import WorkflowRunBlock
from skyvern.forge.sdk.workflow.block_notes import strip_inert_block_fields
from skyvern.forge.sdk.workflow.code_block_safety import is_safe_script_code, validate_stored_script_source
from skyvern.forge.sdk.workflow.context_manager import (
    BlockMetadata,
    WorkflowRunContext,
    register_secret_derived_output,
)
from skyvern.forge.sdk.workflow.exceptions import (
    RENDER_FAILURE_OUTPUT_KEY,
    FailedToFormatJinjaStyleParameter,
    InsecureCodeDetected,
    MissingJinjaVariables,
)
from skyvern.forge.sdk.workflow.loop_download_filter import (
    filter_downloaded_files_for_current_iteration as _filter_downloaded_files_for_current_iteration,
)
from skyvern.forge.sdk.workflow.loop_download_filter import (
    to_downloaded_file_signature as _to_downloaded_file_signature,
)
from skyvern.forge.sdk.workflow.models.block import (
    CURRENT_DATE_FORMAT,
    DEFAULT_MAX_LOOP_ITERATIONS,
    ActionBlock,
    BaseTaskBlock,
    CodeBlock,
    ExtractionBlock,
    FileDownloadBlock,
    FileParserBlock,
    FileUploadBlock,
    ForLoopBlock,
    HttpRequestBlock,
    JinjaBranchCriteria,
    LoginBlock,
    NavigationBlock,
    PDFParserBlock,
    PromptBranchCriteria,
    SendEmailBlock,
    TaskBlock,
    TextPromptBlock,
    UrlBlock,
    ValidationBlock,
    WhileLoopBlock,
    WorkflowTriggerBlock,
    get_all_blocks,
    render_failure_reason,
    render_failure_record,
    task_block_failure_category,
    without_explanations,
)
from skyvern.forge.sdk.workflow.models.parameter import (
    PARAMETER_TYPE,
    UNUSED_CUSTOM_SMTP_PLACEHOLDER_AWS_KEY,
    AWSSecretParameter,
    OutputParameter,
    ParameterType,
)
from skyvern.forge.sdk.workflow.models.workflow import Workflow
from skyvern.forge.sdk.workflow.page_derived_templates import (
    JINJA_NEWLINE_RE,
    NO_RENDER_RECORD,
    PageDerivedRender,
    RootClass,
    loop_source_is_page_derived,
    render_page_derived,
)
from skyvern.forge.sdk.workflow.unsaved_downloads import save_landed_downloads, unsaved_downloads_failure_reason
from skyvern.forge.taskv3.new_account_password import with_password_record
from skyvern.schemas.emails import EmailBodyFormat, EmailTransport
from skyvern.schemas.runs import RunEngine
from skyvern.schemas.scripts import (
    FileEncoding,
    FileNode,
    Script,
    ScriptFile,
    ScriptFileCreate,
    ScriptStatus,
)
from skyvern.schemas.steps import AgentStepOutput
from skyvern.schemas.workflows import BlockResult, BlockStatus, BlockType, FileDownloadTarget, FileStorageType, FileType
from skyvern.utils.contained_effects import contained_effect
from skyvern.utils.run_data_scrub import log_if_scrub_changes_output
from skyvern.utils.script_file_paths import SCRIPT_FILE_PATH_ERROR, normalize_script_file_path
from skyvern.utils.templating import WorkflowSandboxedEnvironment, reject_jinja_transformations_on_variable
from skyvern.utils.url_validators import validate_fetch_url
from skyvern.webeye.actions.action_types import ActionType
from skyvern.webeye.actions.actions import Action, DecisiveAction, reasoning_is_turn_scoped
from skyvern.webeye.browser_state import get_browser_connection_loss, raise_if_browser_connection_lost
from skyvern.webeye.cdp_download_interceptor import (
    ORIGINAL_FILENAME_MARKER,
    ORIGINAL_FILENAME_TEMPLATE_VARIABLE,
    download_filename_from_suffix,
    real_download_extension,
)
from skyvern.webeye.scraper.scraped_page import ElementTreeFormat
from skyvern.webeye.typed_logins import begin_block

LOG = structlog.get_logger()
jinja_sandbox_env = WorkflowSandboxedEnvironment()


class ScriptRender(str):
    """Text a cached script rendered in a workflow run, carrying the template and data that produced it."""

    def __new__(cls, text: str, template: str, data: dict[str, Any]) -> "ScriptRender":
        rendered = super().__new__(cls, text)
        rendered.template = template
        rendered.data = data
        return rendered

    template: str
    data: dict[str, Any]

    def __reduce__(self) -> tuple[type[str], tuple[str]]:
        # A copy or a pickle is plain text: the record only travels with the render that made it.
        return (str, (str(self),))


IN_PROCESS_SCRIPT_EXECUTION_COUNTER = "skyvern.script.in_process_execution"


@functools.cache
def _in_process_script_execution_counter() -> Any | None:
    if not settings.OTEL_METRICS_ENABLED:
        return None
    try:
        return metrics.get_meter("skyvern.script_service").create_counter(
            IN_PROCESS_SCRIPT_EXECUTION_COUNTER,
            unit="{evaluation}",
            description="In-process script execution gate evaluations by seam and outcome",
        )
    except Exception as exc:
        LOG.warning("Failed to initialize in-process script execution counter", error=str(exc))
        return None


def _record_in_process_script_execution(*, seam: str, outcome: str, selection_reason: str) -> None:
    try:
        counter = _in_process_script_execution_counter()
        if counter is not None:
            counter.add(1, {"seam": seam, "outcome": outcome, "selection_reason": selection_reason})
    except Exception as exc:
        LOG.warning("Failed to record in-process script execution", error=str(exc))


# Synthetic failure_reason recorded on a fallback episode when the AI fallback
# ended `completed` with zero actions taken — i.e. the AI's complete-verify
# accepted what the script's complete-verify rejected, so the agent didn't
# actually do anything. Shared between the two episode writers
# (script_service._fallback_to_ai_run + workflow/service.py:_execute_single_block)
# so they stay in sync.
VERIFIER_SWAP_FAILURE_REASON = (
    "AI fallback ended completed with 0 actions — complete-verify accepted what the script's complete-verify rejected"
)

# Max wait for any download signal after a cached click; downstream
# .crdownload polling handles in-progress completion separately. (SKY-9431)
CACHED_DOWNLOAD_NO_FILE_GRACE_SECONDS = 60
_MAX_SCRIPT_FILE_BYTES = 10 * 1024 * 1024
_BLOCKED_SCRIPT_FILE_EXTENSIONS = frozenset(
    {".dylib", ".egg", ".pickle", ".pkl", ".pth", ".pyc", ".pyd", ".pyo", ".so", ".whl", ".zip"}
)


class SkyvernLoopItem:
    def __init__(
        self,
        index: int,
        value: Any,
    ):
        self.current_index = index
        self.current_value = value
        self.current_item = value

    def __repr__(self) -> str:
        return f"SkyvernLoopItem(current_value={self.current_value}, current_index={self.current_index})"


def _decode_uploaded_script_file(file: ScriptFileCreate) -> bytes:
    if file.encoding == FileEncoding.BASE64:
        try:
            return base64.b64decode(file.content, validate=True)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"File {file.path!r} is not valid base64") from exc
    return file.content.encode("utf-8")


def _validate_python_file(
    file: ScriptFileCreate,
    content_bytes: bytes,
    *,
    allow_invalid_python_syntax: bool = False,
) -> None:
    if Path(file.path).suffix.lower() != ".py":
        return
    try:
        source = content_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"Python file {file.path!r} is not valid UTF-8") from exc

    try:
        is_safe_script_code(source, error_factory=ValueError)
    except SyntaxError as exc:
        if allow_invalid_python_syntax:
            return
        raise HTTPException(status_code=400, detail=f"Python file {file.path!r} does not parse") from exc
    except (MemoryError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail=f"Python file {file.path!r} does not parse") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Python file {file.path!r} is not allowed: {exc}") from exc


def _validate_script_files(
    files: list[ScriptFileCreate],
    *,
    allow_invalid_python_syntax: bool = False,
) -> dict[str, bytes]:
    file_bytes_by_path: dict[str, bytes] = {}
    for file in files:
        try:
            normalize_script_file_path(file.path)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"File path {file.path!r} is invalid: {SCRIPT_FILE_PATH_ERROR}",
            ) from exc
        file_path = Path(file.path)
        file_extension = file_path.suffix.lower() or file_path.name.lower()
        if file_extension in _BLOCKED_SCRIPT_FILE_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"File {file.path!r} has prohibited extension {file_extension!r}",
            )
        if file.path in file_bytes_by_path:
            raise HTTPException(status_code=400, detail=f"Duplicate script file path {file.path!r}")
        content_bytes = _decode_uploaded_script_file(file)
        if len(content_bytes) > _MAX_SCRIPT_FILE_BYTES:
            raise HTTPException(
                status_code=400,
                detail=f"File {file.path!r} exceeds maximum size of {_MAX_SCRIPT_FILE_BYTES} bytes",
            )
        _validate_python_file(file, content_bytes, allow_invalid_python_syntax=allow_invalid_python_syntax)
        file_bytes_by_path[file.path] = content_bytes
    return file_bytes_by_path


# Written by ensure_static_script as the first line of a platform static pin's main.py.
STATIC_MODULE_MARKER = "# __static_module__: "


def validate_uploaded_script_files(
    files: list[ScriptFileCreate],
    *,
    allow_static_module_marker: bool = False,
) -> dict[str, bytes]:
    file_bytes_by_path = _validate_script_files(files)
    if not allow_static_module_marker:
        for file_path, content_bytes in file_bytes_by_path.items():
            if content_bytes.startswith(STATIC_MODULE_MARKER.encode("utf-8")):
                raise HTTPException(
                    status_code=400,
                    detail=f"File {file_path!r} starts with a reserved platform header line",
                )
    return file_bytes_by_path


async def build_file_tree(
    files: list[ScriptFileCreate],
    organization_id: str,
    script_id: str,
    script_version: int,
    script_revision_id: str,
    pending: bool = False,
    file_bytes_by_path: dict[str, bytes] | None = None,
    allow_invalid_python_syntax: bool = False,
) -> dict[str, FileNode]:
    """Build a hierarchical file tree from a list of files and upload the files to s3 with the same tree structure."""
    file_tree: dict[str, FileNode] = {}
    if file_bytes_by_path is None:
        file_bytes_by_path = _validate_script_files(
            files,
            allow_invalid_python_syntax=allow_invalid_python_syntax,
        )

    for file in files:
        # Decode content to calculate size and hash
        content_bytes = file_bytes_by_path[file.path]
        content_hash = hashlib.sha256(content_bytes).hexdigest()
        file_size = len(content_bytes)

        # Create artifact and upload to S3
        try:
            if pending:
                # get the script file object
                script_file = await app.DATABASE.scripts.get_script_file_by_path(
                    script_revision_id=script_revision_id,
                    file_path=file.path,
                    organization_id=organization_id,
                )
                if script_file:
                    if not script_file.artifact_id:
                        LOG.error(
                            "Failed to update file. An existing script file has no artifact id",
                            script_file_id=script_file.file_id,
                        )
                        continue
                    artifact = await app.DATABASE.artifacts.get_artifact_by_id(script_file.artifact_id, organization_id)
                    if artifact:
                        # override the actual file in the storage
                        await app.ARTIFACT_MANAGER.overwrite_artifact_data(artifact, content_bytes)
                        # Record the new hash only after a successful store, matching
                        # generate_script: content_hash must describe the bytes in
                        # storage, otherwise later hash-based dedup can skip an upload
                        # and leave stale contents.
                        await app.DATABASE.scripts.update_script_file(
                            script_file_id=script_file.file_id,
                            organization_id=organization_id,
                            content_hash=f"sha256:{content_hash}",
                        )
                    else:
                        artifact_id = await app.ARTIFACT_MANAGER.create_script_file_artifact(
                            organization_id=organization_id,
                            script_id=script_id,
                            script_version=script_version,
                            file_path=file.path,
                            data=content_bytes,
                        )
                        # update the artifact_id in the script file
                        await app.DATABASE.scripts.update_script_file(
                            script_file_id=script_file.file_id,
                            organization_id=organization_id,
                            artifact_id=artifact_id,
                        )
                else:
                    artifact_id = await app.ARTIFACT_MANAGER.create_script_file_artifact(
                        organization_id=organization_id,
                        script_id=script_id,
                        script_version=script_version,
                        file_path=file.path,
                        data=content_bytes,
                    )
                    LOG.debug(
                        "Created script file artifact",
                        artifact_id=artifact_id,
                        file_path=file.path,
                        script_id=script_id,
                        script_version=script_version,
                    )
                    # create a script file record
                    await app.DATABASE.scripts.create_script_file(
                        script_revision_id=script_revision_id,
                        script_id=script_id,
                        organization_id=organization_id,
                        file_path=file.path,
                        file_name=file.path.split("/")[-1],
                        file_type="file",
                        content_hash=f"sha256:{content_hash}",
                        file_size=file_size,
                        mime_type=file.mime_type,
                        artifact_id=artifact_id,
                    )
            else:
                artifact_id = await app.ARTIFACT_MANAGER.create_script_file_artifact(
                    organization_id=organization_id,
                    script_id=script_id,
                    script_version=script_version,
                    file_path=file.path,
                    data=content_bytes,
                )
                LOG.debug(
                    "Created script file artifact",
                    artifact_id=artifact_id,
                    file_path=file.path,
                    script_id=script_id,
                    script_version=script_version,
                )
                # create a script file record
                await app.DATABASE.scripts.create_script_file(
                    script_revision_id=script_revision_id,
                    script_id=script_id,
                    organization_id=organization_id,
                    file_path=file.path,
                    file_name=file.path.split("/")[-1],
                    file_type="file",
                    content_hash=f"sha256:{content_hash}",
                    file_size=file_size,
                    mime_type=file.mime_type,
                    artifact_id=artifact_id,
                )
        except Exception:
            LOG.exception(
                "Failed to create script file artifact",
                file_path=file.path,
                script_id=script_id,
                script_version=script_version,
                script_revision_id=script_revision_id,
            )
            raise

        # Split path into components
        path_parts = file.path.split("/")
        current_level = file_tree

        # Create directory structure
        for _, part in enumerate(path_parts[:-1]):
            if part not in current_level:
                current_level[part] = FileNode(type="directory", created_at=datetime.utcnow(), children={})
            elif current_level[part].type == "file":
                # Convert file to directory if needed
                current_level[part] = FileNode(type="directory", created_at=current_level[part].created_at, children={})

            current_level = current_level[part].children or {}

        # Add the file
        filename = path_parts[-1]
        current_level[filename] = FileNode(
            type="file",
            size=file_size,
            mime_type=file.mime_type,
            content_hash=f"sha256:{content_hash}",
            created_at=datetime.utcnow(),
        )

    return file_tree


async def load_scripts(
    script: Script,
    script_files: list[ScriptFile],
) -> set[str]:
    """Copy a revision's files locally and return the paths actually written by this call.

    Callers gate on this set rather than os.path.exists because a failed or expired artifact read
    must not let a cached copy stand in for a file that was not loaded for this revision.
    """
    organization_id = script.organization_id
    written: set[str] = set()
    for file in script_files:
        # retrieve the artifact
        if not file.artifact_id:
            continue
        artifact = await app.DATABASE.artifacts.get_artifact_by_id(file.artifact_id, organization_id)
        if not artifact:
            LOG.error("Artifact not found", artifact_id=file.artifact_id, script_id=script.script_id)
            continue
        file_content = await app.ARTIFACT_MANAGER.retrieve_artifact(artifact)
        file_path = os.path.join(settings.TEMP_PATH, script.script_id, script.script_revision_id, file.file_path)
        if not file_content:
            continue
        # create the directory if it doesn't exist
        os.makedirs(os.path.dirname(file_path), exist_ok=True)

        # Determine the encoding to use
        encoding = "utf-8"

        try:
            # Try to decode as text
            if file.mime_type and file.mime_type.startswith("text/"):
                # Text file - decode as string
                with open(file_path, "w", encoding=encoding) as f:
                    f.write(file_content.decode(encoding))
            else:
                # Binary file - write as bytes
                with open(file_path, "wb") as f:
                    f.write(file_content)
        except UnicodeDecodeError:
            # Fallback to binary mode if text decoding fails
            with open(file_path, "wb") as f:
                f.write(file_content)
        written.add(file_path)
    return written


def _validate_stored_script_sources(main_script_path: str) -> None:
    main_path = Path(main_script_path)
    if not main_path.is_file():
        raise InsecureCodeDetected("stored script files are unavailable")
    for script_path in main_path.parent.rglob("*"):
        if script_path.is_file() and script_path.suffix.lower() == ".py":
            validate_stored_script_source(script_path.read_text(encoding="utf-8"))


async def _take_workflow_run_block_screenshot(
    workflow_run_id: str,
    organization_id: str,
    workflow_run_block: WorkflowRunBlock,
) -> None:
    """
    This function is a copy of the block screenshot logic from the execute_safe function in the block.py file.
    """
    browser_state = app.BROWSER_MANAGER.get_for_workflow_run(workflow_run_id)
    if not browser_state:
        LOG.info("No browser state found when creating workflow_run_block", workflow_run_id=workflow_run_id)
    else:
        try:
            screenshot = await browser_state.take_fullpage_screenshot()
        except Exception:
            LOG.warning(
                "Failed to take screenshot before executing the block, ignoring the exception",
                workflow_run_id=workflow_run_id,
                workflow_run_block_id=workflow_run_block.workflow_run_block_id,
            )
            screenshot = None
        if screenshot:
            await app.ARTIFACT_MANAGER.create_workflow_run_block_artifact(
                workflow_run_block=workflow_run_block,
                artifact_type=ArtifactType.SCREENSHOT_LLM,
                data=screenshot,
            )


def _build_fallback_navigation_payload(context: skyvern_context.SkyvernContext) -> dict[str, Any] | None:
    """Navigation payload for a cached block's agent fallback task.

    Beyond the workflow-level ``script_run_parameters``, this threads the current loop
    iteration's value (``current_value`` / ``current_index`` / ``current_item``) into the
    payload. Without it the fallback agent only sees the rendered goal prose, so select/search
    interactions inside a loop resolve to a page-visible label instead of the intended value
    (SKY-10708).
    """
    payload: dict[str, Any] = dict(context.script_run_parameters or {})
    if context.loop_metadata:
        for key in ("current_value", "current_index", "current_item"):
            if key in context.loop_metadata:
                payload[key] = context.loop_metadata[key]
    return payload or None


def _noted_block_system_prompt(workflow_run_id: str, label: str | None) -> str | None:
    """Without notes the cached task keeps no system prompt, as before notes existed."""
    try:
        workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
        return workflow_run_context.resolve_noted_block_system_prompt(label)
    except WorkflowRunContextNotInitialized:
        return None
    except Exception:
        # A prompt that fails to render must not turn into a missing task/step row, which skips credit admission.
        LOG.warning(
            "Failed to resolve block notes system prompt", workflow_run_id=workflow_run_id, label=label, exc_info=True
        )
        return None


async def _create_workflow_block_run_and_task(
    block_type: BlockType,
    prompt: str | None = None,
    schema: dict[str, Any] | list | str | None = None,
    url: str | None = None,
    label: str | None = None,
    model: dict[str, Any] | None = None,
    created_by: str | None = None,
    totp_verification_url: str | None = None,
    totp_identifier: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """
    Create a workflow block run and optionally a task if workflow_run_id is available in context.
    Returns (workflow_run_block_id, task_id) tuple.
    """
    context = skyvern_context.current()
    if not context or not context.workflow_run_id or not context.organization_id:
        return None, None, None
    context.typing_block = None
    workflow_run_id = context.workflow_run_id
    organization_id = context.organization_id

    # if there's a parent_workflow_run_block_id and loop_metadata, update_block_metadata
    if context.parent_workflow_run_block_id and context.loop_metadata and label:
        _register_loop_metadata(context, workflow_run_id, label)

    current_value_str = None
    current_index_val = None
    if context.loop_metadata:
        cv = context.loop_metadata.get("current_value")
        current_value_str = str(cv) if cv is not None else None
        current_index_val = context.loop_metadata.get("current_index")

    workflow_run_block = await app.DATABASE.observer.create_workflow_run_block(
        workflow_run_id=workflow_run_id,
        attempt_number=app.WORKFLOW_CONTEXT_MANAGER.get_attempt_number(workflow_run_id),
        parent_workflow_run_block_id=context.parent_workflow_run_block_id,
        organization_id=organization_id,
        block_type=block_type,
        label=label,
        current_value=current_value_str,
        current_index=current_index_val,
        # Blocks created here always execute from a cached script and never resolve an engine,
        # so `engine IS NULL` alone cannot distinguish them from an agent block whose engine was
        # never written. Stamping the initial (no-fallback-yet) state at creation makes
        # `script_run` the execution-mode marker; the fallback paths overwrite it with True.
        # Mirrors the run-level `ai_fallback_triggered=False` initialization in `_mark_script_run_loaded`.
        ai_fallback_triggered=False,
    )

    workflow_run_block_id = workflow_run_block.workflow_run_block_id

    task: Task | None = None
    step: Step | None = None
    task_id: str | None = None
    step_id: str | None = None

    try:
        # Create workflow run block with appropriate parameters based on block type
        # TODO: support engine in the future

        # Create task for task-based blocks
        if block_type in SCRIPT_TASK_BLOCKS:
            # Create task
            if prompt:
                # The row keeps the goal that runs, so the fallback's record still matches it.
                prompt, _ = _render_once_for_script(prompt, label)
            if url:
                url = _render_template_with_label(url, label)
            # Include script parameters as navigation_payload so handlers
            # (e.g. file upload) can find URLs like resume_link in the payload,
            # plus the current loop value so a fallback search uses the intended value.
            nav_payload = _build_fallback_navigation_payload(context)
            terminate_criterion, error_code_mapping = await _resolve_block_termination_config(label)
            task = await app.DATABASE.tasks.create_task(
                # fix HACK: changed the type of url to str | None to support None url. url is not used in the script right now.
                url=url or "",
                title=f"Script {block_type.value} task",
                navigation_goal=prompt,
                complete_criterion=None,
                terminate_criterion=terminate_criterion,
                error_code_mapping=error_code_mapping,
                data_extraction_goal=prompt if block_type == BlockType.EXTRACTION else None,
                extracted_information_schema=schema,
                navigation_payload=nav_payload,
                totp_verification_url=totp_verification_url,
                totp_identifier=totp_identifier,
                status="running",
                organization_id=organization_id,
                workflow_run_id=workflow_run_id,
                attempt_number=app.WORKFLOW_CONTEXT_MANAGER.get_attempt_number(workflow_run_id),
                model=model,
                # always use the action history for validation in caching/script run
                include_action_history_in_verification=True,
                workflow_system_prompt=_noted_block_system_prompt(workflow_run_id, label),
            )

            task_id = task.task_id

            # Create the step in the only state from which recipe admission can
            # atomically claim execution authority.
            step = await app.DATABASE.tasks.create_step(
                task_id=task_id,
                order=0,
                retry_index=0,
                organization_id=organization_id,
                status=StepStatus.created,
                created_by=created_by,
            )
            step_id = step.step_id
            # Persist task authority before recipe classification or admission.
            await app.DATABASE.observer.update_workflow_run_block(
                workflow_run_block_id=workflow_run_block_id,
                task_id=task_id,
                organization_id=organization_id,
            )

    except Exception as e:
        if getattr(e, "status_code", None) == 402:
            raise
        trigger_type = context.trigger_type
        if trigger_type is None:
            try:
                workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
                    workflow_run_id=workflow_run_id,
                    organization_id=organization_id,
                )
            except Exception as trigger_lookup_error:
                LOG.warning(
                    "Failed to resolve workflow run trigger after task/step creation failure",
                    workflow_run_id=workflow_run_id,
                    error=str(trigger_lookup_error),
                    exc_info=True,
                )
                raise e from trigger_lookup_error
            trigger_type = workflow_run.trigger_type if workflow_run else None
        if is_recipe_billing_workflow_run_trigger_type(trigger_type):
            raise e
        LOG.warning(
            "Failed to create workflow block run and task",
            error=str(e),
            block_type=block_type,
            workflow_run_id=context.workflow_run_id,
            exc_info=True,
        )
        return None, None, None

    # Resolve recipe authority immediately after task and step persistence.
    # Keep this outside generic creation catches so denial or lookup failures
    # cannot be converted into the sentinel that permits cached execution.
    recipe_admission_required = False
    if task is not None and step is not None:
        recipe_admission_required = await app.AGENT_FUNCTION.is_recipe_step_attempt(task, step)
        if recipe_admission_required:
            admitted = await app.AGENT_FUNCTION.admit_recipe_step_attempt(task, step, is_cached=True)
            if not admitted:
                raise RuntimeError("Recipe step was not admitted")
        else:
            try:
                await app.AGENT_FUNCTION.validate_step_execution(task, step)
            except StepTerminationError as e:
                await _update_workflow_block(
                    workflow_run_block_id,
                    BlockStatus.failed,
                    task_id=task_id,
                    task_status=TaskStatus.failed,
                    failure_reason=e.message,
                    step_id=step_id,
                    step_status=StepStatus.failed,
                    label=label,
                )
                raise

    # The agent path settles a prior failed block's owned capture in execute_safe; a cached
    # successor reaches the same browser here, so it settles it before its own reads. Kept above
    # the creation try for the same reason recipe admission is: a failure here must surface, not
    # become the sentinel that says this block has no run-block row.
    if app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(workflow_run_id):
        await app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id).cancel_failure_evidence_capture()

    try:
        if task is not None and step is not None:
            # Reset the action order only after recipe admission has committed.
            context.action_order = 0
            if not recipe_admission_required:
                step = await app.DATABASE.tasks.update_step(
                    step_id=step.step_id,
                    task_id=task.task_id,
                    organization_id=organization_id,
                    status=StepStatus.running,
                    write_authority_for_run=run_write_authority,
                )
            await _create_video_artifact(
                task=task,
                step=step,
            )

        await _take_workflow_run_block_screenshot(
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            workflow_run_block=workflow_run_block,
        )

        context.step_id = step_id
        context.task_id = task_id
        if task_id:
            with contained_effect("typed login block"):
                start_url = url
                if not start_url and (script_run := script_run_context_manager.get_run_context()):
                    start_url = script_run.page.url
                begin_block(context, task_id, block_type, start_url, scripted=True, given_url=url, label=label)
        # Set for archive accumulator DB rows. Overwritten at the start of each block,
        # so no explicit clear is needed between sequential blocks.
        context.workflow_run_block_id = workflow_run_block_id

    except Exception as e:
        if getattr(e, "status_code", None) == 402:
            raise
        LOG.warning(
            "Failed to create workflow block run and task",
            error=str(e),
            block_type=block_type,
            workflow_run_id=context.workflow_run_id,
            exc_info=True,
        )
        return None, None, None

    return workflow_run_block_id, task_id, step_id


async def _create_video_artifact(
    task: Task,
    step: Step,
) -> None:
    workflow_run_id = task.workflow_run_id
    if not workflow_run_id:
        return None
    browser_state = app.BROWSER_MANAGER.get_for_workflow_run(workflow_run_id)
    if not browser_state:
        return None
    if browser_state.browser_artifacts:
        # Recording file is still open during block execution — skip the ffmpeg remux;
        # the finalized upload happens after browser_context.close() in cleanup.
        video_artifacts = await app.BROWSER_MANAGER.get_video_artifacts(
            task_id=task.task_id, browser_state=browser_state, finalize=False
        )
        for idx, video_artifact in enumerate(video_artifacts):
            if video_artifact.video_artifact_id:
                continue
            video_artifact_id = await app.ARTIFACT_MANAGER.create_artifact(
                step=step,
                artifact_type=ArtifactType.RECORDING,
                data=video_artifact.video_data,
                file_extension=video_artifact.video_file_extension,
            )
            video_artifacts[idx].video_artifact_id = video_artifact_id
        app.BROWSER_MANAGER.set_video_artifact_for_task(task, video_artifacts)


async def _record_output_parameter_value(
    workflow_run_id: str,
    workflow_id: str,
    organization_id: str,
    output: dict[str, Any] | list | str | None,
    stored_output: dict[str, Any] | list | str | None,
    label: str | None = None,
) -> OutputParameter | None:
    if not label:
        return None
    # TODO support this in the future
    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
    # get the workflow
    workflow = await app.DATABASE.workflows.get_workflow(workflow_id=workflow_id, organization_id=organization_id)
    if not workflow:
        return None

    # get the output_paramter
    output_parameter = workflow.get_output_parameter(label)
    if not output_parameter:
        # NOT sure if this is legit hack to create output parameter like this
        label = label or f"block_{uuid.uuid4()}"
        output_parameter = OutputParameter(
            output_parameter_id=str(uuid.uuid4()),
            key=f"{label}_output",
            workflow_id=workflow_id,
            created_at=datetime.now(),
            modified_at=datetime.now(),
            parameter_type=ParameterType.OUTPUT,
        )

    await workflow_run_context.register_output_parameter_value_post_execution(
        parameter=output_parameter,
        value=output,
    )
    await app.DATABASE.workflow_runs.create_or_update_workflow_run_output_parameter(
        workflow_run_id=workflow_run_id,
        output_parameter_id=output_parameter.output_parameter_id,
        value=stored_output,
    )
    unstored_run_texts.hand_to_parent(
        output_parameter.output_parameter_id, output, row_is_whole=stored_output is output
    )
    return output_parameter


async def _handle_script_termination(
    e: ScriptTerminationException,
    block_kind: str,
    workflow_run_block_id: str | None,
    task_id: str | None,
    step_id: str | None,
    cache_key: str,
) -> None:
    """Persist the block as failed (verifier-rejected complete) or terminated (intentional terminate).

    StepStatus uses `failed` for both: the enum has no `terminated` value (only created/running/failed/completed/canceled), and `failed` is the existing codebase convention for non-completed steps.
    """
    if isinstance(e, IllegitCompleteScriptTermination):
        LOG.info("Script complete() rejected by verifier", block_kind=block_kind, cache_key=cache_key)
        block_status = BlockStatus.failed
        task_status = TaskStatus.failed
    else:
        LOG.info(
            "Script requested termination, not falling back to AI",
            block_kind=block_kind,
            cache_key=cache_key,
        )
        block_status = BlockStatus.terminated
        task_status = TaskStatus.terminated
    if workflow_run_block_id:
        await _update_workflow_block(
            workflow_run_block_id,
            block_status,
            task_id=task_id,
            task_status=task_status,
            step_id=step_id,
            step_status=StepStatus.failed,
            label=cache_key,
            failure_reason=str(e),
            user_defined_errors=e.user_defined_errors,
            error_codes=[error.error_code for error in e.user_defined_errors or []],
        )


async def _update_workflow_block(
    workflow_run_block_id: str,
    status: BlockStatus,
    task_id: str | None = None,
    task_status: TaskStatus = TaskStatus.completed,
    step_id: str | None = None,
    step_status: StepStatus = StepStatus.completed,
    is_last: bool | None = True,
    label: str | None = None,
    failure_reason: str | None = None,
    output: dict[str, Any] | list | str | None = None,
    ai_fallback_triggered: bool | None = None,
    user_defined_errors: list[UserDefinedError] | None = None,
    error_codes: list[str] | None = None,
    short_failure_reason: str | None = None,
) -> None:
    """Update workflow_run_block status, optionally setting `script_run`.

    `ai_fallback_triggered` is three-valued: `None` = no assertion (no
    write); `True`/`False` = explicit fallback signal, written to
    `workflow_run_blocks.script_run` as `{"ai_fallback_triggered": <bool>}`.
    """
    try:
        context = skyvern_context.current()
        if not context or not context.organization_id or not context.workflow_run_id or not context.workflow_id:
            return

        # Flush accumulated step artifacts into a single ZIP before finalizing the step.
        # This mirrors the agent path (agent.py flush_step_archive at step completion).
        # Known limitation: if flush fails (e.g. S3 timeout), accumulated artifacts for
        # this step are lost. This matches the agent path's behavior.
        if step_id:
            try:
                await app.ARTIFACT_MANAGER.flush_step_archive(step_id)
            except Exception:
                LOG.warning("Failed to flush step archive for cached block", step_id=step_id, exc_info=True)

        final_output = output
        if task_id:
            lease_state = await run_lease_state(context.workflow_run_id)
            lease_lost = lease_state == "lost"
            final_write_blocked = lease_state != "held" if task_status.is_final() else lease_lost
            if step_id:
                # Build step output from script actions similar to agent flow
                step_output = None
                run_context = script_run_context_manager.get_run_context()
                if run_context and run_context.actions_and_results:
                    # Extract errors from DecisiveActions (similar to agent flow)
                    errors: list[UserDefinedError] = []
                    for action, _ in run_context.actions_and_results:
                        if isinstance(action, DecisiveAction):
                            errors.extend(action.errors)

                    # Create AgentStepOutput similar to how agent does it
                    step_output = AgentStepOutput(
                        actions_and_results=run_context.actions_and_results,
                        action_results=[result for _, results in run_context.actions_and_results for result in results],
                        errors=errors,
                    )

                if not final_write_blocked:
                    await app.DATABASE.tasks.update_step(
                        step_id=step_id,
                        task_id=task_id,
                        organization_id=context.organization_id,
                        status=step_status,
                        is_last=is_last,
                        output=step_output,
                        write_authority_for_run=run_write_authority,
                    )
            if lease_lost and not task_status.is_final():
                updated_task = await app.DATABASE.tasks.get_task(task_id, context.organization_id)
                if updated_task is None:
                    raise TaskNotFound(task_id)
            else:
                updated_task = await app.DATABASE.tasks.update_task(
                    task_id=task_id,
                    organization_id=context.organization_id,
                    status=task_status,
                    failure_reason=failure_reason,
                    extracted_information=output,
                    errors=[error.model_dump() for error in user_defined_errors] if user_defined_errors else None,
                    keep_final_status=final_write_blocked,
                )
            final_write_refused = final_write_blocked and updated_task.status != task_status
            if lease_lost and step_id and updated_task.status == task_status:
                await app.DATABASE.tasks.update_step(
                    step_id=step_id,
                    task_id=task_id,
                    organization_id=context.organization_id,
                    status=step_status,
                    is_last=is_last,
                    output=step_output,
                    write_authority_for_run=run_write_authority,
                )
            if run_lease_tasks_enabled() and (lease_lost or final_write_refused):
                return
            downloaded_files: list[FileInfo] | None = None
            try:
                async with asyncio.timeout(GET_DOWNLOADED_FILES_TIMEOUT):
                    downloaded_files = await app.STORAGE.get_current_attempt_downloaded_files(
                        organization_id=context.organization_id,
                        run_id=context.workflow_run_id,
                    )
            except asyncio.TimeoutError:
                LOG.warning("Timeout getting downloaded files", task_id=task_id)
            if downloaded_files is not None:
                downloaded_files = _filter_downloaded_files_for_current_iteration(
                    downloaded_files,
                    context.loop_internal_state,
                    aliases=app.STORAGE.get_downloaded_file_signature_aliases,
                )

            task_screenshot_artifacts = await app.WORKFLOW_SERVICE.get_recent_task_screenshot_artifacts(
                organization_id=context.organization_id,
                task_id=task_id,
            )
            workflow_screenshot_artifacts = await app.WORKFLOW_SERVICE.get_recent_workflow_screenshot_artifacts(
                workflow_run_id=context.workflow_run_id,
                organization_id=context.organization_id,
            )

            task_output = TaskOutput.from_task(
                updated_task,
                downloaded_files,
                task_screenshot_artifact_ids=[a.artifact_id for a in task_screenshot_artifacts],
                workflow_screenshot_artifact_ids=[a.artifact_id for a in workflow_screenshot_artifacts],
            )
            task_output.failure_category = task_block_failure_category(
                task_output.failure_category, updated_task.status, updated_task.failure_reason
            )
            if updated_task.status == TaskStatus.completed:
                task_output.limit_reached = context.task_limits_reached.get(task_id)
            final_output = task_output.model_dump()
            final_output = with_password_record(final_output)
            step_for_billing: Step | None = None
            if step_id:
                step_for_billing = await app.DATABASE.tasks.get_step(
                    step_id=step_id,
                    organization_id=context.organization_id,
                )
            if step_for_billing:
                try:
                    # Explicit `is not True` — `None` means "caller made no
                    # assertion" and falls through to billing like False.
                    if ai_fallback_triggered is not True:
                        await app.AGENT_FUNCTION.post_cache_step_execution(
                            updated_task,
                            step_for_billing,
                        )
                except Exception as billing_error:
                    LOG.warning(
                        "Cached step billing failed; marking workflow block as failed.",
                        organization_id=context.organization_id,
                        task_id=task_id,
                        step_id=step_id,
                        error_type=type(billing_error).__name__,
                        exc_info=True,
                    )
                    status = BlockStatus.failed
                    failure_reason = "Cached step billing failed."
                    short_failure_reason = None
                    final_output = None
        else:
            # Non-task blocks (conditionals, etc.) — preserve the output as-is.
            # final_output is already set to `output` at line 596.
            pass

        if run_lease_tasks_enabled() and await run_lease_lost(context.workflow_run_id):
            return
        # User-defined codes stay on the task row (run details read both rows), but the lost-browser code has no
        # task record, so a failed row carries it for workflow retry and credential fallback.
        browser_connection_lost = (
            status == BlockStatus.failed
            and get_browser_connection_loss(app.BROWSER_MANAGER.get_for_workflow_run(context.workflow_run_id))
            is not None
        )
        if browser_connection_lost:
            error_codes = list(dict.fromkeys([*(error_codes or []), BROWSER_CONNECTION_LOST_ERROR_CODE]))
        stored_output = final_output
        if workflow_run_block_id == context.parent_workflow_run_block_id:
            stored_output = _stored_loop_output(context.workflow_run_id, context.organization_id, label, final_output)
        updated_block = await app.DATABASE.observer.update_workflow_run_block(
            workflow_run_block_id=workflow_run_block_id,
            organization_id=context.organization_id if context else None,
            status=status,
            failure_reason=failure_reason,
            output=stored_output,
            ai_fallback_triggered=ai_fallback_triggered,
            error_codes=[BROWSER_CONNECTION_LOST_ERROR_CODE] if browser_connection_lost else None,
            outcome_authority_for_run=block_outcome_authority,
            short_failure_reason=short_failure_reason,
        )

        # The row carries the block label even when the caller passed none (a cached wait block).
        if updated_block.label:
            try:
                app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(context.workflow_run_id).record_block_outcome(
                    updated_block.label, status, error_codes or [], failure_reason
                )
            except Exception:
                LOG.warning(
                    "Failed to record cached block outcome", workflow_run_block_id=workflow_run_block_id, exc_info=True
                )

        if run_lease_tasks_enabled() and await run_lease_lost(context.workflow_run_id):
            return
        recorded_output_parameter = await _record_output_parameter_value(
            context.workflow_run_id,
            context.workflow_id,
            context.organization_id,
            final_output,
            stored_output,
            label,
        )

        # If executing inside a for_loop, collect this block's output for loop aggregation.
        # Guard: skip if this is the loop block's own _update_workflow_block call.
        if (
            context.loop_output_values is not None
            and context.parent_workflow_run_block_id
            and workflow_run_block_id != context.parent_workflow_run_block_id
        ):
            _append_to_loop_output(final_output, label, output_parameter=recorded_output_parameter)

        if recorded_output_parameter:
            await log_if_scrub_changes_output(stored_output, context.workflow_run_id, updated_block.block_type)

    except Exception as e:
        LOG.warning(
            "Failed to update workflow block status",
            workflow_run_block_id=workflow_run_block_id,
            status=status,
            error=str(e),
            exc_info=True,
        )


def _raise_if_browser_connection_lost(outcome: BlockResult | BlockStatus | None) -> None:
    # Generated statements and loop iterations run in sequence, so a child that failed after the run lost its
    # browser stops the script here; its outcome is already published.
    context = skyvern_context.current()
    if not context or not context.workflow_run_id:
        return
    connection_loss = get_browser_connection_loss(app.BROWSER_MANAGER.get_for_workflow_run(context.workflow_run_id))
    if connection_loss is None:
        return
    status = outcome.status if isinstance(outcome, BlockResult) else outcome
    if status == BlockStatus.failed:
        raise MissingBrowserState(
            workflow_run_id=context.workflow_run_id,
            diagnostic=connection_loss,
            detected_at=datetime.now(timezone.utc),
            failure_reason=BROWSER_CONNECTION_LOST_ERROR_CODE,
        )


def _refuse_statement_after_browser_connection_loss() -> None:
    # A loss can latch between statements, with no browser call in flight; the next statement must not start.
    context = skyvern_context.current()
    if context and context.workflow_run_id:
        raise_if_browser_connection_lost(
            app.BROWSER_MANAGER.get_for_workflow_run(context.workflow_run_id), workflow_run_id=context.workflow_run_id
        )


def _authored_login_block(workflow: Workflow, label: str) -> LoginBlock | None:
    matches = [block for block in get_all_blocks(workflow.workflow_definition.blocks) if block.label == label]
    if len(matches) == 1 and isinstance(matches[0], LoginBlock):
        return matches[0]
    return None


async def _record_authored_login_credentials(label: str) -> None:
    context = skyvern_context.current()
    if not context or not context.workflow_run_id or not context.organization_id:
        return
    try:
        workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(context.workflow_run_id)
    except WorkflowRunContextNotInitialized:
        return
    if workflow_run_context.workflow is not None:
        authored_login = _authored_login_block(workflow_run_context.workflow, label)
        if authored_login is not None:
            await authored_login.record_login_credentials(workflow_run_context, context.organization_id)


async def _run_cached_function(cached_fn: Callable, *, login_label: str | None = None) -> Any:
    _refuse_statement_after_browser_connection_loss()
    run_context = script_run_context_manager.ensure_run_context()
    if login_label is not None:
        await _record_authored_login_credentials(login_label)
    return await cached_fn(page=run_context.page, context=run_context)


def _stored_loop_output(workflow_run_id: str, organization_id: str, label: str | None, output: Any) -> Any:
    """The copy of a loop's output that the database keeps; the running workflow keeps the whole one."""
    if app.AGENT_FUNCTION.may_record_runs(organization_id):
        return output
    workflow = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id).workflow
    loop_block = _find_block_definition(workflow.workflow_definition.blocks, label) if workflow and label else None
    return without_explanations(loop_block, output)


def _append_to_loop_output(
    output: Any,
    label: str | None = None,
    output_parameter: OutputParameter | None = None,
) -> None:
    """If executing inside a for_loop, collect this block's output for loop aggregation.

    Emits the legacy ``List[List[{loop_value, output_parameter, output_value}]]`` shape so
    cached-path webhook payloads match the agentic ForLoopBlock.execute contract that
    downstream consumers parse against. When ``output_parameter`` is provided we preserve
    the real persisted ID; otherwise we synthesize a key-only fallback.
    """
    context = skyvern_context.current()
    if not context or context.loop_output_values is None or context.loop_metadata is None:
        return
    if not label:
        # No label = no output_parameter.key to route on; emit a warning so the
        # drop is visible (callers passing label="" defensively still get logged).
        LOG.warning("Skipping loop output append: missing block label")
        return

    loop_value = context.loop_metadata.get("current_value")

    if output_parameter is None:
        # Fallback when the caller can't hand us the workflow's persisted
        # OutputParameter. Synthesizes the same key the legacy path uses so
        # consumers that read .key still match; consumers that read
        # output_parameter_id get a fresh UUID rather than the persisted one.
        output_parameter = OutputParameter(
            output_parameter_id=str(uuid.uuid4()),
            key=f"{label}_output",
            workflow_id=context.workflow_id or "",
            created_at=datetime.now(),
            modified_at=datetime.now(),
            parameter_type=ParameterType.OUTPUT,
        )

    # Defensive: the loop generator should have appended the current iteration's
    # sub-list before yielding, but if an inner block calls this before that
    # happened, fall back to creating one rather than raising IndexError.
    if not context.loop_output_values:
        context.loop_output_values.append([])
    context.loop_output_values[-1].append(
        {
            "loop_value": loop_value,
            "output_parameter": output_parameter.model_dump(mode="json"),
            "output_value": output,
        }
    )


def _determine_action_ai_mode(
    action: Action,
    merged_value: str | None,
) -> str:
    """
    Decide whether to run an input/select action in proactive or fallback mode.
    """
    if action.has_mini_agent:
        return "proactive"
    # context = action.input_or_select_context
    # if isinstance(context, dict) and any(
    #     context.get(flag) for flag in ("is_location_input", "is_date_related", "date_format")
    # ):
    #     return "proactive"
    # if getattr(action, "totp_code_required", False):
    #     return "proactive"
    if action.totp_timing_info and action.totp_timing_info.get("is_totp_sequence"):
        return "proactive"
    if merged_value and str(merged_value).strip():
        return "fallback"
    return "proactive"


def _clear_cached_block_overrides(cache_key: str) -> None:
    context = skyvern_context.current()
    if not context:
        return
    context.action_ai_overrides.pop(cache_key, None)
    context.action_counters.pop(cache_key, None)


async def _prepare_cached_block_inputs(cache_key: str, prompt: str | None, step_id: str | None = None) -> None:
    """
    Fetch merged LLM inputs for a cached block and seed action-level AI overrides/parameters.
    """
    context = skyvern_context.current()
    if not context or not context.organization_id or not context.script_revision_id:
        return

    try:
        script_block = await app.DATABASE.scripts.get_script_block_by_label(
            organization_id=context.organization_id,
            script_revision_id=context.script_revision_id,
            script_block_label=cache_key,
        )
    except Exception:
        return

    input_fields: list[str] = []
    workflow_run_block_id = None
    if script_block:
        input_fields = script_block.input_fields or []
        workflow_run_block_id = script_block.workflow_run_block_id

    if not input_fields or not workflow_run_block_id:
        return

    try:
        source_block = await app.DATABASE.observer.get_workflow_run_block(
            workflow_run_block_id=workflow_run_block_id,
            organization_id=context.organization_id,
        )
    except Exception:
        return

    task_id = source_block.task_id
    if not task_id:
        return

    try:
        # actios are ordered by created_at
        actions = await app.DATABASE.tasks.get_task_actions_hydrated(
            task_id=task_id, organization_id=context.organization_id
        )
    except Exception:
        return

    input_actions = [action for action in actions if action.action_type in {ActionType.INPUT_TEXT}]
    # TODO: how to support select_option actions?
    # input_actions = [
    #     action for action in actions if action.action_type in {ActionType.INPUT_TEXT, ActionType.SELECT_OPTION}
    # ]

    if not input_actions:
        return

    # Map actions to field names using stored field_name when present; otherwise consume in order from input_fields.
    field_iter = iter(input_fields)
    action_entries: list[tuple[Action, str | None]] = []
    for action in input_actions:
        field_name = None
        try:
            field_name = next(field_iter, None)
        except StopIteration:
            field_name = None
        action_entries.append((action, field_name))

    merged_values: dict[str, Any] = {}
    run_context = script_run_context_manager.get_run_context()
    if not run_context:
        return

    # A caller's input or an upstream output is never model-filled; a value this merge wrote earlier is asked again.
    provided = {
        key
        for key, value in run_context.parameters.items()
        if value and run_context.model_filled_parameters.get(key) != value
    }
    # Clear an earlier iteration's answer first, so a blank or failed answer leaves the field empty instead of stale.
    for field_name in {name for _, name in action_entries if name and name not in provided}:
        if run_context.model_filled_parameters.pop(field_name, None) is not None:
            run_context.parameters[field_name] = ""
    parameters = {key: str(value) for key, value in run_context.parameters.items() if value}
    try:
        serialized_params = json.dumps(parameters)
        field_prompts = []
        for action, field_name in action_entries:
            if not field_name or field_name in provided:
                continue
            # A v3 row's reasoning is the whole turn's text, shared across the round — not a
            # per-field prompt; using it would give N fields one prompt naming all N. Its intention is
            # a timeline display label ("Typed into a text field"), not a prompt either.
            turn_scoped = reasoning_is_turn_scoped(action.description)
            per_action_reasoning = None if turn_scoped else action.reasoning
            per_action_intention = None if turn_scoped else action.intention
            prompt_text = per_action_intention or per_action_reasoning or ""
            if action.input_or_select_context and action.input_or_select_context.intention:
                prompt_text = action.input_or_select_context.intention
            field_prompts.append({"name": field_name, "prompt": prompt_text})

        if field_prompts:
            merged_prompt = (
                "You are helping fill web form fields for a workflow block.\n"
                f"Block prompt/context:\n{prompt or ''}\n\n"
                f"Workflow parameters (as JSON):\n{serialized_params}\n\n"
                "Return a JSON object mapping field_name -> value for the following fields.\n"
                "Leave value empty string if it cannot be determined.\n"
                f"Fields:\n{json.dumps(field_prompts)}"
            )
            step = None
            if step_id:
                step = await app.DATABASE.tasks.get_step(step_id=step_id, organization_id=context.organization_id)
            llm_response = await get_org_aware_secondary_llm_api_handler(default=app.SCRIPT_GENERATION_LLM_API_HANDLER)(
                prompt=merged_prompt,
                prompt_name="merged-block-inputs",
                step=step,
            )
            if isinstance(llm_response, dict):
                merged_values = llm_response
            elif isinstance(llm_response, str):
                try:
                    merged_values = json.loads(llm_response)
                except Exception:
                    merged_values = {}
            else:
                merged_values = {}
    except Exception:
        merged_values = {}

    overrides: dict[int, str] = {}
    for idx, (action, field_name) in enumerate(action_entries, start=1):
        merged_value = merged_values.get(field_name, "") if field_name else ""
        ai_mode = _determine_action_ai_mode(action, merged_value)
        overrides[idx] = ai_mode

        if ai_mode == "fallback" and field_name and field_name not in provided and isinstance(merged_value, str):
            # Seed the run context parameters with merged values for cached execution.
            run_context.parameters[field_name] = merged_value
            run_context.model_filled_parameters[field_name] = merged_value

    # if overrides:
    #     context.action_ai_overrides[cache_key] = overrides
    #     context.action_counters[cache_key] = 0


async def _detect_user_defined_errors(
    task: Task,
    step: Step,
    workflow_run_id: str,
    error_code_mapping: dict[str, str],
    prompt: str | None = None,
) -> list[UserDefinedError]:
    """
    Detect user-defined errors using LLM when error_code_mapping is provided.
    Returns a list of UserDefinedError objects if any errors are detected.
    """
    try:
        run_context = script_run_context_manager.ensure_run_context()
        skyvern_page = run_context.page
        scraped_page = await skyvern_page.scraped_page.refresh()
        skyvern_page.scraped_page = scraped_page
        current_url = scraped_page.url

        # Build element tree
        element_tree_format = ElementTreeFormat.HTML
        elements = scraped_page.build_element_tree(element_tree_format)

        screenshots = scraped_page.screenshots

        # Build the prompt using the surface-user-defined-errors template
        context = skyvern_context.current()
        tz_info = datetime.now().astimezone().tzinfo
        if context and context.tz_info:
            tz_info = context.tz_info
        prompt_name = "surface-user-defined-errors"
        error_detection_prompt = prompt_engine.load_prompt(
            prompt_name,
            error_code_mapping_str=json.dumps(error_code_mapping),
            navigation_goal=prompt or task.navigation_goal or "",
            navigation_payload_str=json.dumps(task.navigation_payload or {}),
            elements=elements,
            current_url=current_url,
            action_history=[],
            antibot_evidence_str=prompt_evidence_str(task),
            local_datetime=datetime.now(tz_info).isoformat(),
            reasoning=None,
        )

        # Call LLM to detect errors
        json_response = await get_org_aware_primary_llm_api_handler(default=app.EXTRACTION_LLM_API_HANDLER)(
            prompt=error_detection_prompt,
            screenshots=screenshots,
            step=step,
            prompt_name=prompt_name,
        )

        # Parse the response and extract errors
        errors_list = json_response.get("errors", [])
        user_defined_errors = []

        for error_dict in errors_list:
            try:
                user_defined_error = UserDefinedError.model_validate(error_dict)
                user_defined_errors.append(user_defined_error)
            except Exception:
                LOG.warning(
                    "Failed to validate user-defined error",
                    **llm_response_log_metadata(error_dict),
                )

        user_defined_errors, dropped = filter_to_user_defined_codes(user_defined_errors, error_code_mapping)
        if dropped:
            LOG.warning(
                "Dropped LLM-returned error codes not in user error_code_mapping",
                task_id=task.task_id,
                step_id=step.step_id,
                dropped_count=len(dropped),
                allowed_codes_count=len(error_code_mapping or {}),
            )

        LOG.info(
            "Detected user-defined errors",
            task_id=task.task_id,
            step_id=step.step_id,
            error_count=len(user_defined_errors),
        )

        return user_defined_errors

    except Exception as e:
        LOG.exception(
            "Failed to detect user-defined errors",
            task_id=task.task_id,
            step_id=step.step_id,
            error=str(e),
        )
        return []


def _resolve_original_block_engine(cache_key: str, workflow: Workflow, workflow_run_id: str | None) -> RunEngine | None:
    # Recursive: a cached block inside a for/while loop must keep its engine too (labels are
    # validated globally unique, so the first match is the block). Resolved rather than read, so an
    # unset engine follows the run's routing like the block itself would.
    for block in get_all_blocks(workflow.workflow_definition.blocks):
        if block.label == cache_key:
            return block.resolve_engine(workflow_run_id) if isinstance(block, BaseTaskBlock) else None
    return None


def _script_block_engine(workflow: Workflow, label: str) -> RunEngine | None:
    # In a run that honors chosen engines the helper's block carries the stored choice, pin or unset. Elsewhere
    # unset routes exactly as the skyvern-1.0 these helpers used to set, so nothing changes before the cutoff.
    context = skyvern_context.current()
    if not run_honors_chosen_engine(context.workflow_run_id if context else None):
        return None
    for block in get_all_blocks(workflow.workflow_definition.blocks):
        if block.label == label and isinstance(block, BaseTaskBlock):
            return block.engine
    return None


def _render_once_for_script(prompt: str, cache_key: str | None) -> tuple[str, ScriptRender | None]:
    """On a block that runs on Task V3 a prompt the script already rendered is used as it is, so the goal has had
    exactly one render and that render's record travels with it. Every other prompt renders as it always has."""
    if isinstance(prompt, ScriptRender) and _block_runs_on_task_v3(cache_key):
        return prompt, prompt
    rendered = _render_template_with_label(prompt, cache_key)
    return rendered, rendered if isinstance(rendered, ScriptRender) else None


def _block_runs_on_task_v3(cache_key: str | None) -> bool:
    context = skyvern_context.current()
    if not cache_key or not context or not context.workflow_run_id:
        return False
    try:
        workflow = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(context.workflow_run_id).workflow
    except WorkflowRunContextNotInitialized:
        return False
    if workflow is None:
        return False
    # The fallback resolves its engine the same way; were they ever to disagree, the goal reads as unverified.
    return _resolve_original_block_engine(cache_key, workflow, context.workflow_run_id) == RunEngine.skyvern_v3


def _keep_script_render(
    block: BaseTaskBlock, field: str, value: str | None, workflow: Workflow, workflow_run_id: str
) -> BaseTaskBlock:
    """A block the script builds itself runs a goal the script already rendered as it is, with that render's record;
    a render whose template is not the workflow block's own goal has none, so it reads as unverified."""
    if isinstance(value, ScriptRender):
        render = _script_render_record(workflow, block.label, field, value, value, workflow_run_id)
        block.record_prerendered_field(field, render or NO_RENDER_RECORD)
    return block


def _script_parameter_payload(block: BaseTaskBlock) -> str:
    # The suffix the script generator appended to a block's goal for its parameters (generate_script.py).
    return str({parameter.key: "{{" + parameter.key + "}}" for parameter in block.parameters})


def _carry_script_render(
    task_block: TaskBlock, workflow: Workflow, workflow_run_id: str, script_render: ScriptRender | None
) -> None:
    """The fallback's goal is the cached script's render; it keeps that render's record, when there is one."""
    goal = task_block.navigation_goal
    render = _script_render_record(workflow, task_block.label, "navigation_goal", goal, script_render, workflow_run_id)
    if render is not None:
        task_block.record_page_derived_render("navigation_goal", render)


def _script_render_record(
    workflow: Workflow,
    label: str,
    field: str,
    goal: str | None,
    script_render: ScriptRender | None,
    workflow_run_id: str,
) -> PageDerivedRender | None:
    """The owner and page parts of ``goal``, taken from the render that produced it, when that render's template is the
    workflow block's own goal; anything the generator appended stays data."""
    block = next((b for b in get_all_blocks(workflow.workflow_definition.blocks) if b.label == label), None)
    if not isinstance(block, BaseTaskBlock) or not goal:
        return None
    authored = block.navigation_goal if field == "navigation_goal" else block.data_extraction_goal
    if not authored:
        return None
    if script_render is None:
        if goal != authored:
            return None
        # The script passed the block's own text through unrendered: a goal with no template.
        template, data = goal, {}
    elif str(script_render) != goal:
        return None
    else:
        template, data = script_render.template, script_render.data
    payload = f"\n{_script_parameter_payload(block)}" if block.parameters else None
    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
    try:
        if template == authored:
            return render_page_derived(template, goal, jinja_sandbox_env, data, workflow_run_context, block.label)
        if payload is not None and template == authored + payload:
            return _render_with_payload_as_data(template, goal, data, workflow_run_context, block)
        return None
    except Exception:
        LOG.warning("Page-derived template capture failed", block_label=block.label, exc_info=True)
        return PageDerivedRender(status="unmarked", reason="marked_render_error")


def _render_with_payload_as_data(
    template: str, goal: str, data: dict[str, Any], workflow_run_context: WorkflowRunContext, block: BaseTaskBlock
) -> PageDerivedRender:
    # The script's own template is classified whole, so its render is the one that produced the goal. The payload's
    # parameters are marked as data only on the payload's own source line, which whitespace control cannot move, so
    # the authored goal reads exactly as it does without the payload.
    payload_roots: dict[str, RootClass] = dict.fromkeys(
        (parameter.key for parameter in block.parameters), "script_parameter_payload"
    )
    payload_line = len(JINJA_NEWLINE_RE.findall(template[: len(template) - len(_script_parameter_payload(block))])) + 1
    return render_page_derived(
        template,
        goal,
        jinja_sandbox_env,
        data,
        workflow_run_context,
        block.label,
        appended_data=(payload_line, payload_roots),
    )


async def _fallback_to_ai_run(
    block_type: BlockType,
    cache_key: str,
    prompt: str | None = None,
    url: str | None = None,
    engine: RunEngine = RunEngine.skyvern_v1,
    complete_criterion: str | None = None,
    terminate_criterion: str | None = None,
    data_extraction_goal: str | None = None,
    schema: dict[str, Any] | list | str | None = None,
    error_code_mapping: dict[str, str] | None = None,
    max_steps: int | None = None,
    complete_on_download: bool = False,
    download_suffix: str | None = None,
    totp_url: str | None = None,
    totp_identifier: str | None = None,
    complete_verification: bool = True,
    include_action_history_in_verification: bool = False,
    error: Exception | None = None,
    workflow_run_block_id: str | None = None,
    login_label: str | None = None,
    script_render: ScriptRender | None = None,
    dialogs_since: float | None = None,
) -> BlockStatus | None:
    context = skyvern_context.current()
    if not (
        context
        and context.organization_id
        and context.workflow_run_id
        and context.workflow_id
        and context.task_id
        and context.step_id
    ):
        return None
    organization_id = context.organization_id
    workflow_id = context.workflow_id
    workflow_run_id = context.workflow_run_id
    workflow_permanent_id = context.workflow_permanent_id
    task_id = context.task_id
    script_step_id = context.step_id
    try:
        LOG.info(
            "Script block failed, checking AI fallback",
            cache_key=cache_key,
            block_type=block_type.value if hasattr(block_type, "value") else str(block_type),
            error=str(error) if error else None,
            organization_id=organization_id,
            workflow_run_id=workflow_run_id,
        )
        # 1. fail the previous step
        previous_step = await app.DATABASE.tasks.update_step(
            step_id=script_step_id,
            task_id=task_id,
            organization_id=organization_id,
            status=StepStatus.failed,
            write_authority_for_run=run_write_authority,
        )
        if get_browser_connection_loss(app.BROWSER_MANAGER.get_for_workflow_run(workflow_run_id)) is not None:
            LOG.warning("Browser connection lost: script failure will not be retried by agent", cache_key=cache_key)
            if workflow_run_block_id:
                await _update_workflow_block(
                    workflow_run_block_id,
                    BlockStatus.failed,
                    task_id=task_id,
                    task_status=TaskStatus.failed,
                    failure_reason=str(error),
                    step_id=script_step_id,
                    step_status=StepStatus.failed,
                    label=cache_key,
                    error_codes=[BROWSER_CONNECTION_LOST_ERROR_CODE],
                )
            return BlockStatus.failed
        # 2. run execute_step
        organization = await app.DATABASE.organizations.get_organization(organization_id=organization_id)
        if not organization:
            raise Exception(f"Organization is missing organization_id={organization_id}")
        task = await app.DATABASE.tasks.get_task(task_id=context.task_id, organization_id=organization_id)
        if not task:
            raise Exception(f"Task is missing task_id={context.task_id}")
        workflow = await app.DATABASE.workflows.get_workflow(
            workflow_id=context.workflow_id, organization_id=organization_id
        )
        if not workflow:
            return None
        workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
            workflow_run_id=workflow_run_id, organization_id=organization_id
        )
        if not workflow_run:
            return None
        # Use workflow_run.ai_fallback if explicitly set, otherwise fall back to workflow.ai_fallback
        effective_ai_fallback = (
            workflow_run.ai_fallback if workflow_run.ai_fallback is not None else workflow.ai_fallback
        )
        if not effective_ai_fallback:
            LOG.info(
                "AI fallback disabled — script failure will not be retried by agent",
                cache_key=cache_key,
                workflow_permanent_id=workflow_permanent_id,
                workflow_run_id=workflow_run_id,
            )

            # If error_code_mapping is provided, detect user-defined errors using LLM
            detected_errors: list[UserDefinedError] = []
            if error_code_mapping:
                LOG.info(
                    "Error code mapping provided, detecting user-defined errors",
                    workflow_run_id=workflow_run_id,
                    task_id=task_id,
                )
                detected_errors = await _detect_user_defined_errors(
                    task=task,
                    step=previous_step,
                    workflow_run_id=workflow_run_id,
                    error_code_mapping=error_code_mapping,
                    prompt=prompt,
                )

                # Update task errors if any errors were detected
                if detected_errors:
                    task_errors = task.errors or []
                    task_errors.extend([error.model_dump() for error in detected_errors])
                    await app.DATABASE.tasks.update_task(
                        task_id=task_id,
                        organization_id=organization_id,
                        errors=task_errors,
                    )
                    LOG.info(
                        "Updated task with detected user-defined errors",
                        task_id=task_id,
                        error_codes=[e.error_code for e in detected_errors],
                    )

            # Update workflow block with failure reason (include detected errors if any)
            task_failure_reason = str(error)
            error_codes = [e.error_code for e in detected_errors]
            if error_codes:
                task_failure_reason = f"{task_failure_reason}. Detected errors: {', '.join(error_codes)}"

            if workflow_run_block_id:
                # No `ai_fallback_triggered` here — the script step failed
                # before the AI agent ran, so no fallback actually fired.
                await _update_workflow_block(
                    workflow_run_block_id,
                    BlockStatus.failed,
                    task_id=task_id,
                    task_status=TaskStatus.failed,
                    failure_reason=task_failure_reason,
                    step_id=script_step_id,
                    step_status=StepStatus.failed,
                    label=cache_key,
                    error_codes=error_codes,
                )
            return BlockStatus.failed

        # 2. create a new step for ai run
        ai_step = await app.DATABASE.tasks.create_step(
            task_id=task_id,
            organization_id=organization_id,
            order=previous_step.order + 1,
            retry_index=0,
        )
        context.step_id = ai_step.step_id
        ai_step_id = ai_step.step_id

        # get the output_paramter
        output_parameter = workflow.get_output_parameter(cache_key)
        if not output_parameter:
            # NOT sure if this is legit hack to create output parameter like this
            output_parameter = OutputParameter(
                output_parameter_id=str(uuid.uuid4()),
                key=f"{cache_key}_output",
                workflow_id=workflow_id,
                created_at=datetime.now(),
                modified_at=datetime.now(),
                parameter_type=ParameterType.OUTPUT,
            )
        LOG.info(
            "Falling back to agent for block — script failed, AI will re-run",
            cache_key=cache_key,
            block_type=block_type.value if hasattr(block_type, "value") else str(block_type),
            organization_id=organization_id,
            workflow_id=workflow_id,
            workflow_run_id=workflow_run_id,
            task_id=task_id,
            step_id=script_step_id,
        )

        # Inherit the original block's engine when the caller left it at default; fail open to v1 on any miss.
        if engine == RunEngine.skyvern_v1:
            try:
                resolved_engine = _resolve_original_block_engine(cache_key, workflow, workflow_run_id)
                if resolved_engine is not None and resolved_engine != RunEngine.skyvern_v1:
                    engine = resolved_engine
                    LOG.debug(
                        "Resolved original block engine for AI fallback",
                        cache_key=cache_key,
                        engine=engine.value,
                        workflow_id=workflow_id,
                        workflow_run_id=workflow_run_id,
                    )
            except Exception:
                LOG.debug(
                    "Failed to resolve original block engine for AI fallback, defaulting to v1",
                    cache_key=cache_key,
                    workflow_id=workflow_id,
                    workflow_run_id=workflow_run_id,
                    exc_info=True,
                )

        task_block = TaskBlock(
            label=cache_key,
            url=task.url,
            navigation_goal=prompt,
            output_parameter=output_parameter,
            title=cache_key,
            engine=engine,
            complete_criterion=complete_criterion,
            terminate_criterion=terminate_criterion,
            data_extraction_goal=data_extraction_goal,
            data_schema=schema,
            error_code_mapping=error_code_mapping,
            max_steps_per_run=max_steps,
            complete_on_download=complete_on_download,
            download_suffix=download_suffix,
            totp_verification_url=totp_url,
            totp_identifier=totp_identifier,
            complete_verification=complete_verification,
            include_action_history_in_verification=include_action_history_in_verification,
        )
        if engine == RunEngine.skyvern_v3:
            _carry_script_render(task_block, workflow, workflow_run_id, script_render)
        if workflow_run_block_id and engine == RunEngine.skyvern_v3:
            # The row was created for cached code with no engine; script generation and the reviewer
            # read this column to keep a v3 run's actions out of the workflow's script. Not swallowed:
            # a v3 fallback whose row still reads v1 could be minted into a dead-selector script.
            await app.DATABASE.observer.update_workflow_run_block(
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
                engine=engine.value,
            )
        if (
            block_type == BlockType.LOGIN
            and workflow_run_block_id
            and login_label is not None
            and get_browser_connection_loss(app.BROWSER_MANAGER.get_for_workflow_run(workflow_run_id)) is None
        ):
            await _record_authored_login_credentials(login_label)
        await app.agent.execute_step(
            organization=organization,
            task=task,
            step=ai_step,
            task_block=task_block,
            # The dispatch gate reads the engine PARAM, not task_block.engine — without this the
            # inherited engine is inert and every fallback runs the default.
            engine=engine,
            dialogs_since=dialogs_since,
        )

        # update workflow run to indicate that there's a script run
        if workflow_run_id:
            await app.DATABASE.workflow_runs.update_workflow_run(
                workflow_run_id=workflow_run_id,
                ai_fallback_triggered=True,
            )

        # Update block status to completed if workflow block was created
        fallback_status: BlockStatus | None = None
        if workflow_run_block_id:
            # refresh the task
            failure_reason = None
            refreshed_task = await app.DATABASE.tasks.get_task(task_id=task_id, organization_id=organization_id)
            if refreshed_task:
                task = refreshed_task
            if task.status in [TaskStatus.terminated, TaskStatus.failed]:
                failure_reason = task.failure_reason
            error_codes = [
                error["error_code"]
                for error in task.errors or []
                if isinstance(error, dict) and isinstance(error.get("error_code"), str)
            ]
            fallback_status = BlockStatus(task.status.value)
            await _update_workflow_block(
                workflow_run_block_id,
                fallback_status,
                task_id=task_id,
                failure_reason=failure_reason,
                label=cache_key,
                ai_fallback_triggered=True,
                error_codes=error_codes,
            )

        # 5. After successful AI execution, regenerate the script block and create new version
        try:
            await _regenerate_script_block_after_ai_fallback(
                block_type=block_type,
                cache_key=cache_key,
                task_id=context.task_id,
                script_step_id=ai_step_id,
                ai_step_id=ai_step_id,
                organization_id=organization_id,
                workflow=workflow,
                workflow_run_id=context.workflow_run_id,
                prompt=prompt,
                url=url,
                engine=engine,
                complete_criterion=complete_criterion,
                terminate_criterion=terminate_criterion,
                data_extraction_goal=data_extraction_goal,
                schema=schema,
                error_code_mapping=error_code_mapping,
                max_steps=max_steps,
                complete_on_download=complete_on_download,
                download_suffix=download_suffix,
                totp_verification_url=totp_url,
                totp_identifier=totp_identifier,
                complete_verification=complete_verification,
                include_action_history_in_verification=include_action_history_in_verification,
            )
        except Exception as e:
            LOG.warning("Failed to regenerate script block after AI fallback", error=str(e), exc_info=True)
            # Don't fail the entire fallback process if script regeneration fails

        return fallback_status
    except Exception as e:
        LOG.warning("Failed to fallback to AI run", cache_key=cache_key, exc_info=True)
        # Update block status to failed if workflow block was created
        if workflow_run_block_id:
            await _update_workflow_block(
                workflow_run_block_id,
                BlockStatus.failed,
                task_id=context.task_id,
                task_status=TaskStatus.failed,
                label=cache_key,
                failure_reason=str(e),
                ai_fallback_triggered=True,
            )
        raise e


async def _regenerate_script_block_after_ai_fallback(
    block_type: BlockType,
    cache_key: str,
    task_id: str,
    script_step_id: str,
    ai_step_id: str,
    organization_id: str,
    workflow: Workflow,
    workflow_run_id: str,
    prompt: str | None = None,
    url: str | None = None,
    engine: RunEngine = RunEngine.skyvern_v1,
    complete_criterion: str | None = None,
    terminate_criterion: str | None = None,
    data_extraction_goal: str | None = None,
    schema: dict[str, Any] | list | str | None = None,
    error_code_mapping: dict[str, str] | None = None,
    max_steps: int | None = None,
    complete_on_download: bool = False,
    download_suffix: str | None = None,
    totp_verification_url: str | None = None,
    totp_identifier: str | None = None,
    complete_verification: bool = True,
    include_action_history_in_verification: bool = False,
) -> None:
    """
    Regenerate the script block after a successful AI fallback and create a new script version.
    Only the specific block that fell back to AI is regenerated; all other blocks remain unchanged.

    1. get the latest cashed script for the workflow
    2. create a completely new script, with only the current block's script being different as it's newly generated.
      -
    """
    # TODO: Re-enable inline script regeneration after the script reviewer (workflow_script_service)
    # handles post-run review. This code path is intentionally disabled — the reviewer-based approach
    # in workflow_script_service.py is the preferred mechanism for script improvement.
    LOG.info("skipping script regeneration after AI fallback")
    return None
    try:
        # Get the current script for this workflow and cache key value
        # Render the cache_key_value from workflow run parameters (same logic as generate_script_for_workflow)
        cache_key_value = ""
        if workflow.cache_key:
            try:
                parameter_tuples = await app.DATABASE.workflow_runs.get_workflow_run_parameters(
                    workflow_run_id=workflow_run_id
                )
                parameters = {wf_param.key: run_param.value for wf_param, run_param in parameter_tuples}
                cache_key_value = jinja_sandbox_env.from_string(workflow.cache_key).render(parameters)
            except Exception as e:
                LOG.warning("Failed to render cache key for script regeneration", error=str(e), exc_info=True)
                # Fallback to using cache_key as cache_key_value
                cache_key_value = cache_key

        if not cache_key_value:
            cache_key_value = cache_key  # Fallback

        existing_script, _is_pinned = await app.DATABASE.scripts.get_workflow_script_by_cache_key_value(
            organization_id=organization_id,
            workflow_permanent_id=workflow.workflow_permanent_id,
            cache_key_value=cache_key_value,
            cache_key=workflow.cache_key,
            statuses=[ScriptStatus.published],
        )

        if not existing_script:
            LOG.error("No existing script found to regenerate", cache_key=cache_key, cache_key_value=cache_key_value)
            return

        current_script = existing_script
        LOG.info(
            "Regenerating script block after AI fallback",
            script_id=current_script.script_id,
            script_version=current_script.version,
            cache_key=cache_key,
            cache_key_value=cache_key_value,
        )

        # Create a new script version
        new_script = await app.DATABASE.scripts.create_script(
            organization_id=organization_id,
            run_id=workflow_run_id,
            script_id=current_script.script_id,  # Use same script_id for versioning
            version=current_script.version + 1,
        )

        # deprecate the current workflow script
        await app.DATABASE.scripts.delete_workflow_cache_key_value(
            organization_id=organization_id,
            workflow_permanent_id=workflow.workflow_permanent_id,
            cache_key_value=cache_key_value,
        )

        # Create workflow script mapping for the new version
        await app.DATABASE.scripts.create_workflow_script(
            organization_id=organization_id,
            script_id=new_script.script_id,
            workflow_permanent_id=workflow.workflow_permanent_id,
            cache_key=workflow.cache_key or "",
            cache_key_value=cache_key_value,
            workflow_id=workflow.workflow_id,
            workflow_run_id=workflow_run_id,
        )

        # Get all existing script blocks from the previous version
        existing_script_blocks = await app.DATABASE.scripts.get_script_blocks_by_script_revision_id(
            script_revision_id=current_script.script_revision_id,
            organization_id=organization_id,
        )

        # Copy all existing script blocks to the new version (except the one we're regenerating)
        block_file_contents = []
        starter_block_file_content_bytes = b""
        block_file_content: bytes | str = ""
        for existing_block in existing_script_blocks:
            if existing_block.script_block_label == cache_key:
                # Skip this block - we'll regenerate it
                block_file_content = await _generate_block_code_from_task(
                    block_type=block_type,
                    cache_key=cache_key,
                    task_id=task_id,
                    script_step_id=script_step_id,
                    ai_step_id=ai_step_id,
                    organization_id=organization_id,
                    workflow=workflow,
                    workflow_run_id=workflow_run_id,
                )
            else:
                # Copy the existing block to the new version
                # Get the script file content for this block and copy a new script block for it
                if existing_block.script_file_id:
                    script_file = await app.DATABASE.scripts.get_script_file_by_id(
                        script_revision_id=current_script.script_revision_id,
                        file_id=existing_block.script_file_id,
                        organization_id=organization_id,
                    )

                    if script_file and script_file.artifact_id:
                        # Retrieve the artifact content
                        artifact = await app.DATABASE.artifacts.get_artifact_by_id(
                            script_file.artifact_id, organization_id
                        )
                        if artifact:
                            file_content = await app.ARTIFACT_MANAGER.retrieve_artifact(artifact)
                            if file_content:
                                block_file_content = file_content
                            else:
                                LOG.warning(
                                    "Failed to retrieve artifact content for existing block",
                                    block_label=existing_block.script_block_label,
                                )
                        else:
                            LOG.warning(
                                "Artifact not found for existing block", block_label=existing_block.script_block_label
                            )
                    else:
                        LOG.warning(
                            "Script file or artifact not found for existing block",
                            block_label=existing_block.script_block_label,
                        )
                else:
                    LOG.warning("No script file ID for existing block", block_label=existing_block.script_block_label)

            if not block_file_content:
                LOG.warning(
                    "No block file content found for existing block", block_label=existing_block.script_block_label
                )
                continue

            await create_or_update_script_block(
                block_code=block_file_content,
                script_revision_id=new_script.script_revision_id,
                script_id=new_script.script_id,
                organization_id=organization_id,
                block_label=existing_block.script_block_label,
                workflow_run_id=existing_block.workflow_run_id,
                workflow_run_block_id=existing_block.workflow_run_block_id,
                input_fields=existing_block.input_fields,
            )
            block_file_content_bytes = (
                block_file_content if isinstance(block_file_content, bytes) else block_file_content.encode("utf-8")
            )
            if existing_block.script_block_label == settings.WORKFLOW_START_BLOCK_LABEL:
                starter_block_file_content_bytes = block_file_content_bytes
            else:
                block_file_contents.append(block_file_content_bytes)

        if starter_block_file_content_bytes:
            block_file_contents.insert(0, starter_block_file_content_bytes)
        else:
            LOG.error("Starter block file content not found")

        # 4) Persist script and files, then record mapping
        python_src = "\n\n".join([block_file_content.decode("utf-8") for block_file_content in block_file_contents])
        content_bytes = python_src.encode("utf-8")
        content_b64 = base64.b64encode(content_bytes).decode("utf-8")
        files = [
            ScriptFileCreate(
                path="main.py",
                content=content_b64,
                encoding=FileEncoding.BASE64,
                mime_type="text/x-python",
            )
        ]

        # Upload script file(s) as artifacts and create rows
        await build_file_tree(
            files=files,
            organization_id=workflow.organization_id,
            script_id=new_script.script_id,
            script_version=new_script.version,
            script_revision_id=new_script.script_revision_id,
        )

    except Exception as e:
        LOG.error("Failed to regenerate script block after AI fallback", error=str(e), exc_info=True)
        raise


async def _get_block_definition_by_label(
    label: str, workflow: Workflow, task_id: str, organization_id: str
) -> dict[str, Any] | None:
    final_dump = None
    for block in workflow.workflow_definition.blocks:
        if block.label == label:
            final_dump = strip_inert_block_fields(block.model_dump())
            break
    if not final_dump:
        return None

    task = await app.DATABASE.tasks.get_task(task_id=task_id, organization_id=organization_id)
    if task:
        task_dump = task.model_dump()
        final_dump.update({k: v for k, v in task_dump.items() if k not in final_dump})

        # Add run block execution metadata
        final_dump.update(
            {
                "task_id": task_id,
                "output": task.extracted_information,
            }
        )

    return final_dump


async def _generate_block_code_from_task(
    block_type: BlockType,
    cache_key: str,
    task_id: str,
    script_step_id: str,
    ai_step_id: str,
    organization_id: str,
    workflow: Workflow,
    workflow_run_id: str,
) -> str:
    block_data = await _get_block_definition_by_label(cache_key, workflow, task_id, organization_id)
    if not block_data:
        return ""
    try:
        # Now regenerate only the specific block that fell back to AI
        task_actions = await app.DATABASE.tasks.get_task_actions_hydrated(
            task_id=task_id,
            organization_id=organization_id,
        )

        # Filter actions by step_id and exclude the final action that failed before ai fallback
        actions_to_cache = []
        for index, task_action in enumerate(task_actions):
            # if this action is the last action of the script step, right before ai fallback, we should not include it
            if (
                index < len(task_actions) - 1
                and task_action.step_id == script_step_id
                and task_actions[index + 1].step_id == ai_step_id
            ):
                continue
            action_dump = task_action.model_dump()
            action_dump["xpath"] = task_action.get_xpath()
            is_data_extraction_goal = "data_extraction_goal" in block_data and "data_extraction_goal" in action_dump
            if is_data_extraction_goal:
                # use the raw data extraction goal which is potentially a template
                action_dump["data_extraction_goal"] = block_data["data_extraction_goal"]
            actions_to_cache.append(action_dump)

        if not actions_to_cache:
            LOG.warning("No actions found in successful step for script block regeneration")
            return ""

        # Generate the new block function
        block_fn_def = _build_block_fn(block_data, actions_to_cache)

        # Convert the FunctionDef to code using a temporary module
        temp_module = cst.Module(body=[block_fn_def])
        block_code = temp_module.code

        return block_code

    except Exception as block_gen_error:
        LOG.error("Failed to generate block function", error=str(block_gen_error), exc_info=True)
        # Even if block generation fails, we've created the new script version
        # which can be useful for debugging
        return ""


def _render_block_otp_value(raw_value: str | None, label: str | None) -> str | None:
    """Rendered OTP identifier/URL for a script block, or None when it cannot be resolved.
    An unrendered template must never reach the totp_codes lookup — it would match
    nothing for the entire poll and the run would fail as "no code found"."""
    if not raw_value:
        return None
    rendered = raw_value
    if "{{" in raw_value:
        try:
            rendered = _render_template_with_label(raw_value, label)
        except Exception:
            LOG.warning("Failed to render block OTP template", label=label, exc_info=True)
            return None
    rendered = rendered.strip()
    if not rendered or "{{" in rendered:
        return None
    return rendered


def _find_block_definition(blocks: list[Any], label: str) -> Any | None:
    stack = list(blocks)
    while stack:
        block = stack.pop()
        if getattr(block, "label", None) == label:
            return block
        stack.extend(getattr(block, "loop_blocks", None) or [])
    return None


async def _resolve_block_termination_config(label: str | None) -> tuple[str | None, dict[str, str] | None]:
    context = skyvern_context.current()
    if (
        not label
        or not context
        or not context.workflow_id
        or not context.organization_id
        or not context.workflow_run_id
    ):
        return None, None
    workflow = await app.DATABASE.workflows.get_workflow(
        workflow_id=context.workflow_id, organization_id=context.organization_id
    )
    if not workflow:
        return None, None
    block = _find_block_definition(workflow.workflow_definition.blocks, label)
    if not isinstance(block, BaseTaskBlock):
        return None, None
    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(context.workflow_run_id)
    criterion = block.terminate_criterion
    if criterion:
        criterion = block.render_templatable_field("terminate_criterion", criterion, workflow_run_context)
    mapping = block.error_code_mapping
    workflow_mapping = workflow.workflow_definition.error_code_mapping
    if mapping or workflow_mapping:
        mapping = block._render_error_code_mapping(
            mapping, workflow_mapping, workflow_run_context, for_generated_code=False
        )
    return criterion, mapping


async def _resolve_block_otp_config(
    label: str | None,
    totp_identifier: str | None,
    totp_url: str | None,
) -> tuple[str | None, str | None]:
    """OTP config for a script block, inherited from the workflow definition when the
    call site carries none. A synthesized run_signature (static-script pinning) omits
    the block's totp fields, which silently strips 2FA polling from the whole block —
    the workflow definition still knows them, so resolve from there by label."""
    if totp_identifier or totp_url:
        return _render_block_otp_value(totp_identifier, label), _render_block_otp_value(totp_url, label)
    if not label:
        return None, None
    context = skyvern_context.current()
    if not context or not context.workflow_id or not context.organization_id:
        return None, None
    try:
        workflow = await app.DATABASE.workflows.get_workflow(
            workflow_id=context.workflow_id, organization_id=context.organization_id
        )
    except Exception:
        LOG.warning("Failed to load workflow for block OTP inheritance", label=label, exc_info=True)
        return None, None
    if not workflow:
        return None, None
    block = _find_block_definition(workflow.workflow_definition.blocks, label)
    if block is None:
        return None, None
    inherited_identifier = _render_block_otp_value(getattr(block, "totp_identifier", None), label)
    inherited_url = _render_block_otp_value(getattr(block, "totp_verification_url", None), label)
    if inherited_identifier or inherited_url:
        LOG.info(
            "Inherited OTP config from workflow block definition",
            label=label,
            has_totp_identifier=bool(inherited_identifier),
            has_totp_verification_url=bool(inherited_url),
        )
    return inherited_identifier, inherited_url


async def run_task(
    prompt: str,
    url: str | None = None,
    max_steps: int | None = None,
    download_suffix: str | None = None,
    totp_identifier: str | None = None,
    totp_url: str | None = None,
    label: str | None = None,
    cache_key: str | None = None,
    engine: RunEngine = RunEngine.skyvern_v1,
    model: dict[str, Any] | None = None,
    error_code_mapping: dict[str, str] | None = None,
) -> dict[str, Any] | list | str | None:
    cache_key = cache_key or label
    cached_fn = script_run_context_manager.get_cached_fn(cache_key)

    context: skyvern_context.SkyvernContext | None = None
    if cache_key and cached_fn:
        _refuse_statement_after_browser_connection_loss()
        dialogs_since = time.monotonic()
        # Auto-create workflow block run and task if workflow_run_id is available.
        # Use `label` (the workflow block label) for the block run so the
        # framework can match it, and `cache_key` to look up the cached function.
        block_label = label or cache_key
        totp_identifier, totp_url = await _resolve_block_otp_config(block_label, totp_identifier, totp_url)
        workflow_run_block_id, task_id, step_id = await _create_workflow_block_run_and_task(
            block_type=BlockType.NAVIGATION,
            prompt=prompt,
            url=url,
            label=block_label,
            model=model,
            created_by="script",
            totp_verification_url=totp_url,
            totp_identifier=totp_identifier,
        )
        prompt, script_render = _render_once_for_script(prompt, cache_key)
        # set the prompt in the RunContext
        context = skyvern_context.ensure_context()
        context.prompt = prompt
        context.cached_block_label = block_label
        try:
            # Navigate to the target URL before running cached code, just like
            # NavigationBlock does in the non-cached path.
            if url:
                run_context = script_run_context_manager.ensure_run_context()
                await run_context.page.goto(url)

            await _prepare_cached_block_inputs(cache_key, prompt)
            output = await _run_cached_function(cached_fn)

            # Update block status to completed if workflow block was created
            if workflow_run_block_id:
                await _update_workflow_block(
                    workflow_run_block_id,
                    BlockStatus.completed,
                    task_id=task_id,
                    output=output,
                    step_id=step_id,
                    label=cache_key,
                )
            return output

        except ScriptTerminationException as e:
            await _handle_script_termination(e, "task block", workflow_run_block_id, task_id, step_id, cache_key)
            raise
        except Exception as e:
            LOG.warning("Failed to run task block. Falling back to AI run.", exc_info=True)
            fallback_status = await _fallback_to_ai_run(
                dialogs_since=dialogs_since,
                script_render=script_render,
                block_type=BlockType.NAVIGATION,
                cache_key=cache_key,
                prompt=prompt,
                url=url,
                max_steps=max_steps,
                totp_identifier=totp_identifier,
                totp_url=totp_url,
                error=e,
                workflow_run_block_id=workflow_run_block_id,
                error_code_mapping=error_code_mapping,
            )
            _raise_if_browser_connection_lost(fallback_status)
            return None
        finally:
            # clear the prompt in the RunContext
            context.prompt = None
            context.cached_block_label = None
            _clear_cached_block_overrides(cache_key)
    else:
        block_validation_output = await _validate_and_get_output_parameter(label)
        task_block = NavigationBlock(
            label=block_validation_output.label,
            output_parameter=block_validation_output.output_parameter,
            url=url,
            navigation_goal=prompt,
            max_steps_per_run=max_steps,
            totp_identifier=totp_identifier,
            totp_verification_url=totp_url,
            include_action_history_in_verification=True,
            engine=_script_block_engine(block_validation_output.workflow, block_validation_output.label),
            model=model,
        )
        block_output = await _keep_script_render(
            task_block,
            "navigation_goal",
            prompt,
            block_validation_output.workflow,
            block_validation_output.workflow_run_id,
        ).execute_safe(
            workflow_run_id=block_validation_output.workflow_run_id,
            parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
            organization_id=block_validation_output.organization_id,
            browser_session_id=block_validation_output.browser_session_id,
        )
        _append_to_loop_output(
            block_output.output_parameter_value,
            label,
            output_parameter=block_validation_output.output_parameter,
        )
        _raise_if_browser_connection_lost(block_output)
        return block_output.output_parameter_value


async def download(
    prompt: str,
    url: str | None = None,
    complete_on_download: bool = True,
    download_suffix: str | None = None,
    max_steps: int | None = None,
    totp_identifier: str | None = None,
    totp_url: str | None = None,
    label: str | None = None,
    cache_key: str | None = None,
    model: dict[str, Any] | None = None,
    error_code_mapping: dict[str, str] | None = None,
    navigation_goal: str | None = None,
    download_target: str = "website",
    s3_bucket: str | None = None,
    aws_access_key_id: str | None = None,
    aws_secret_access_key: str | None = None,
    region_name: str | None = None,
    endpoint_url: str | None = None,
    azure_storage_account_name: str | None = None,
    azure_storage_account_key: str | None = None,
    azure_tenant_id: str | None = None,
    azure_client_id: str | None = None,
    azure_client_secret: str | None = None,
    azure_blob_container_name: str | None = None,
    google_credential_id: str | None = None,
    google_drive_folder_id: str | None = None,
    sftp_host: str | None = None,
    sftp_port: int | None = None,
    sftp_username: str | None = None,
    sftp_password: str | None = None,
    sftp_private_key: str | None = None,
    sftp_private_key_passphrase: str | None = None,
    sftp_remote_path: str | None = None,
    sftp_host_key: str | None = None,
    sftp_source_path: str | None = None,
    path: str | None = None,
    continue_on_empty: bool | None = None,
) -> None:
    cache_key = cache_key or label
    navigation_prompt = navigation_goal or prompt
    destination_prompt = prompt if navigation_goal is not None else None
    if s3_bucket:
        s3_bucket = _render_template_with_label(s3_bucket, cache_key)
    if aws_access_key_id:
        aws_access_key_id = _render_template_with_label(aws_access_key_id, cache_key)
    if aws_secret_access_key:
        aws_secret_access_key = _render_template_with_label(aws_secret_access_key, cache_key)
    if region_name:
        region_name = _render_template_with_label(region_name, cache_key)
    if endpoint_url:
        endpoint_url = _render_template_with_label(endpoint_url, cache_key)
    if azure_storage_account_name:
        azure_storage_account_name = _render_template_with_label(azure_storage_account_name, cache_key)
    if azure_storage_account_key:
        azure_storage_account_key = _render_template_with_label(azure_storage_account_key, cache_key)
    if azure_tenant_id:
        azure_tenant_id = _render_template_with_label(azure_tenant_id, cache_key)
    if azure_client_id:
        azure_client_id = _render_template_with_label(azure_client_id, cache_key)
    if azure_client_secret:
        azure_client_secret = _render_template_with_label(azure_client_secret, cache_key)
    if azure_blob_container_name:
        azure_blob_container_name = _render_template_with_label(azure_blob_container_name, cache_key)
    if google_credential_id:
        google_credential_id = _render_template_with_label(google_credential_id, cache_key)
    if google_drive_folder_id:
        google_drive_folder_id = _render_template_with_label(google_drive_folder_id, cache_key)
    if sftp_host:
        sftp_host = _render_template_with_label(sftp_host, cache_key)
    if sftp_username:
        sftp_username = _render_template_with_label(sftp_username, cache_key)
    if sftp_password:
        sftp_password = _render_template_with_label(sftp_password, cache_key)
    if sftp_private_key:
        sftp_private_key = _render_template_with_label(sftp_private_key, cache_key)
    if sftp_private_key_passphrase:
        sftp_private_key_passphrase = _render_template_with_label(sftp_private_key_passphrase, cache_key)
    if sftp_remote_path:
        sftp_remote_path = _render_template_with_label(sftp_remote_path, cache_key)
    if sftp_host_key:
        sftp_host_key = _render_template_with_label(sftp_host_key, cache_key)
    if sftp_source_path:
        sftp_source_path = _render_template_with_label(sftp_source_path, cache_key)
    if destination_prompt:
        destination_prompt = _render_template_with_label(destination_prompt, cache_key)
    if path:
        path = _render_template_with_label(path, cache_key)

    resolved_download_target = FileDownloadTarget(download_target)
    destination_block_kwargs = {
        "download_target": resolved_download_target,
        "s3_bucket": s3_bucket,
        "aws_access_key_id": aws_access_key_id,
        "aws_secret_access_key": aws_secret_access_key,
        "region_name": region_name,
        "endpoint_url": endpoint_url,
        "azure_storage_account_name": azure_storage_account_name,
        "azure_storage_account_key": azure_storage_account_key,
        "azure_tenant_id": azure_tenant_id,
        "azure_client_id": azure_client_id,
        "azure_client_secret": azure_client_secret,
        "azure_blob_container_name": azure_blob_container_name,
        "google_credential_id": google_credential_id,
        "google_drive_folder_id": google_drive_folder_id,
        "sftp_host": sftp_host,
        "sftp_port": sftp_port,
        "sftp_username": sftp_username,
        "sftp_password": sftp_password,
        "sftp_private_key": sftp_private_key,
        "sftp_private_key_passphrase": sftp_private_key_passphrase,
        "sftp_remote_path": sftp_remote_path,
        "sftp_host_key": sftp_host_key,
        "sftp_source_path": sftp_source_path,
        "prompt": destination_prompt,
        "path": path,
        "continue_on_empty": continue_on_empty if continue_on_empty is not None else False,
    }
    cached_fn = None if sftp_source_path else script_run_context_manager.get_cached_fn(cache_key)
    context: skyvern_context.SkyvernContext | None
    if cache_key and cached_fn:
        _refuse_statement_after_browser_connection_loss()
        dialogs_since = time.monotonic()
        # Auto-create workflow block run and task if workflow_run_id is available
        workflow_run_block_id, task_id, step_id = await _create_workflow_block_run_and_task(
            block_type=BlockType.FILE_DOWNLOAD,
            prompt=navigation_prompt,
            url=url,
            label=cache_key,
            model=model,
            created_by="script",
        )
        navigation_prompt, script_render = _render_once_for_script(navigation_prompt, cache_key)
        context = skyvern_context.ensure_context()
        context.download_suffix_applied_files.clear()
        if download_suffix:
            workflow_values = (
                app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(context.workflow_run_id).values
                if context.workflow_run_id
                else {}
            )
            script_parameters = context.script_run_parameters
            if not (
                isinstance(workflow_values, dict)
                and ORIGINAL_FILENAME_TEMPLATE_VARIABLE in workflow_values
                or isinstance(script_parameters, dict)
                and ORIGINAL_FILENAME_TEMPLATE_VARIABLE in script_parameters
            ):
                reject_jinja_transformations_on_variable(
                    download_suffix,
                    ORIGINAL_FILENAME_TEMPLATE_VARIABLE,
                    jinja_sandbox_env,
                )
        cached_download_suffix = (
            quote(
                _render_template_with_label(
                    download_suffix,
                    cache_key,
                    extra_template_data={ORIGINAL_FILENAME_TEMPLATE_VARIABLE: ORIGINAL_FILENAME_MARKER},
                ),
                safe="",
            )
            if download_suffix
            else None
        )
        previous_download_suffix = context.download_suffix
        # Cached downloads use the CDP target-path hook too, so stamp the suffix before the click for provenance.
        context.download_suffix = cached_download_suffix
        file_download_block: FileDownloadBlock | None = None
        storage_type: FileStorageType | None = None
        destination_delivery_started = False
        if resolved_download_target != FileDownloadTarget.WEBSITE:
            file_download_block = FileDownloadBlock.model_construct(
                label=cache_key,
                output_parameter=None,
                **destination_block_kwargs,
            )
            storage_type = FileStorageType(resolved_download_target.value)
            missing_parameters = file_download_block._validate_destination_fields(storage_type)
            if missing_parameters:
                failure_reason = f"Missing download destination values: {', '.join(missing_parameters)}"
                LOG.error(
                    "Cached download destination configuration is invalid",
                    block_label=cache_key,
                    download_target=resolved_download_target,
                    missing_parameters=missing_parameters,
                )
                if workflow_run_block_id:
                    await _update_workflow_block(
                        workflow_run_block_id,
                        BlockStatus.failed,
                        task_id=task_id,
                        task_status=TaskStatus.failed,
                        step_id=step_id,
                        step_status=StepStatus.failed,
                        label=cache_key,
                        failure_reason=failure_reason,
                    )
                _clear_cached_block_overrides(cache_key)
                # Halt the cached script: run_script does not stop on a recorded failed status, so a
                # plain return would let later generated statements run after this misconfiguration.
                raise ScriptTerminationException(failure_reason)

        async def dispatch_to_destination(files_to_upload: list[str]) -> None:
            if file_download_block is None or storage_type is None:
                return
            if destination_prompt and destination_prompt.strip():
                files_to_upload, _ = await FileDownloadBlock._select_files_to_upload_with_prompt(
                    file_download_block,
                    prompt=destination_prompt,
                    files_to_upload=files_to_upload,
                    workflow_run_block_id=workflow_run_block_id or "",
                    organization_id=context.organization_id,
                )
            if files_to_upload:
                workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(
                    context.workflow_run_id or ""
                )
                await file_download_block._dispatch_files_to_storage(
                    storage_type=storage_type,
                    files_to_upload=files_to_upload,
                    workflow_run_id=context.workflow_run_id or "",
                    workflow_run_block_id=workflow_run_block_id or "",
                    organization_id=context.organization_id,
                    workflow_run_context=workflow_run_context,
                )

        # set the prompt in the RunContext
        context.prompt = navigation_prompt
        context.cached_block_label = cache_key
        download_run_id = resolve_run_download_id(context, fallback_run_id=context.workflow_run_id or "") or (
            context.workflow_run_id or ""
        )

        attempt_started_at = await get_download_retry_started_at(context.organization_id, download_run_id)

        def current_attempt_local_files(directory: Path) -> list[str]:
            if not directory.exists():
                return []
            return [
                file_path
                for file_path in list_files_in_directory(directory)
                if attempt_started_at is None or is_file_from_retry_attempt(file_path, attempt_started_at)
            ]

        try:
            await _prepare_cached_block_inputs(cache_key, navigation_prompt)

            # Count downloaded files before running cached function so we can
            # verify that the download actually produced a new file.
            org_id = context.organization_id or ""
            # Use the resolved download run id for storage baseline/save/verify too, so they match
            # the directory the browser actually writes to (the inherited parent for child runs).
            run_id = download_run_id
            files_before: list = []
            files_before_ok = False
            try:
                async with asyncio.timeout(GET_DOWNLOADED_FILES_TIMEOUT):
                    files_before = await app.STORAGE.get_downloaded_files(
                        organization_id=org_id,
                        run_id=run_id,
                    )
                files_before_ok = True
            except asyncio.TimeoutError:
                LOG.warning(
                    "Timeout getting downloaded files before cached download",
                    organization_id=org_id,
                    workflow_run_id=run_id,
                )

            # Track local files before download for renaming with download_suffix
            local_download_dir = get_path_for_workflow_download_directory(download_run_id)
            await wait_for_pending_renames(local_download_dir)
            local_files_before = current_attempt_local_files(local_download_dir)
            local_file_signatures_before: dict[str, tuple[int, int]] = {}
            for file_path in local_files_before:
                try:
                    file_stat = Path(file_path).stat()
                except OSError:
                    continue
                local_file_signatures_before[file_path] = (file_stat.st_mtime_ns, file_stat.st_size)
            newly_downloaded_files: list[str] = []
            replaced_downloaded_files: list[str] = []

            await _run_cached_function(cached_fn)

            # Wait for any in-flight browser downloads (including multiple concurrent CDP
            # downloads from a single click) to finish before snapshotting, matching the agent
            # path. Returns immediately when nothing is downloading, so the fast single-file
            # case keeps passing without added latency.
            await check_downloading_files_and_wait_for_download_to_complete(
                download_dir=local_download_dir,
                organization_id=org_id,
                browser_session_id=context.browser_session_id,
                attempt_started_at=attempt_started_at,
            )

            # Poll local filesystem for newly downloaded files.
            #
            # Two download mechanisms exist with different write patterns:
            #   1. CDP Fetch interceptor (primary): streams body to memory, then
            #      writes the complete file atomically. File is usually on disk by
            #      the time page.click() returns.
            #   2. Browser native download: creates a .crdownload temp file that
            #      grows incrementally, then renames to the final name on completion.
            #
            # Strategy:
            #   - Check immediately (catches fast CDP atomic writes).
            #   - If a .crdownload is detected, a browser-native download is in
            #     progress — keep polling until it completes or times out.
            #   - If nothing appears within the grace period, the cached click
            #     likely did nothing (e.g. download_selector() returned None).
            # Grace accommodates slow report-generation backends; in-progress
            # timeout is anchored at first detection so the grace doesn't eat
            # the download budget. (SKY-9431)
            _POLL_INTERVAL = 2  # seconds between filesystem checks
            _DOWNLOAD_TIMEOUT = 300  # max seconds to wait for an in-progress download
            _DISAPPEARED_TIMEOUT = 30  # seconds to wait after .crdownload vanishes without completion
            _download_detected = False
            _disappeared_at: float | None = None
            _first_detected_at: float | None = None
            _loop = asyncio.get_running_loop()
            _poll_start = _loop.time()

            while True:
                await wait_for_pending_renames(local_download_dir)
                _now = _loop.time()
                _elapsed = _now - _poll_start
                _local_files_now = current_attempt_local_files(local_download_dir)
                _new_files = [file_path for file_path in _local_files_now if file_path not in local_files_before]
                _changed_files = []
                for file_path in _local_files_now:
                    signature_before = local_file_signatures_before.get(file_path)
                    if signature_before is None:
                        continue
                    try:
                        file_stat = Path(file_path).stat()
                    except OSError:
                        continue
                    if (file_stat.st_mtime_ns, file_stat.st_size) != signature_before:
                        _changed_files.append(file_path)
                _download_candidates = [*_new_files, *_changed_files]
                _new_complete = [f for f in _download_candidates if not f.endswith(BROWSER_DOWNLOADING_SUFFIX)]
                _new_downloading = [f for f in _download_candidates if f.endswith(BROWSER_DOWNLOADING_SUFFIX)]

                # A .crdownload file exists — browser-native download in progress
                if _new_downloading:
                    if not _download_detected:
                        LOG.info(
                            "Download in progress — .crdownload file detected, waiting for completion",
                            workflow_run_id=run_id,
                            downloading_files=len(_new_downloading),
                        )
                        _first_detected_at = _now
                    _download_detected = True
                    _disappeared_at = None  # reset — file is (still) present
                    if _first_detected_at is not None and (_now - _first_detected_at) > _DOWNLOAD_TIMEOUT:
                        raise CachedDownloadError(
                            ".crdownload file never completed. "
                            f"Files before: {len(local_files_before)}, after: {len(_local_files_now)}"
                        )
                    await asyncio.sleep(_POLL_INTERVAL)
                    continue

                # A complete file appeared — download succeeded
                if _new_complete:
                    newly_downloaded_files = _new_complete
                    replaced_downloaded_files = [f for f in _changed_files if f in _new_complete]
                    break

                # Download was detected earlier but .crdownload disappeared without a
                # complete file replacing it (cancelled/failed). Use a shorter timeout
                # measured from when the file vanished, not from poll start.
                if _download_detected:
                    if _disappeared_at is None:
                        _disappeared_at = _now
                    if _now - _disappeared_at > _DISAPPEARED_TIMEOUT:
                        raise CachedDownloadError(
                            "Download disappeared without completing. "
                            f"Files before: {len(local_files_before)}, after: {len(_local_files_now)}"
                        )
                    await asyncio.sleep(_POLL_INTERVAL)
                    continue

                # Nothing new at all — wait a grace period then give up
                if _elapsed >= CACHED_DOWNLOAD_NO_FILE_GRACE_SECONDS:
                    LOG.warning(
                        "Cached download produced no file after grace period",
                        workflow_run_id=run_id,
                        elapsed=_elapsed,
                        files_before=len(local_files_before),
                        files_after=len(_local_files_now),
                    )
                    raise CachedDownloadError(
                        "No file produced after cached download. "
                        f"Files before: {len(local_files_before)}, after: {len(_local_files_now)}"
                    )

                await asyncio.sleep(_POLL_INTERVAL)

            # Rename newly downloaded files using download_suffix if provided.
            # Rename runs BEFORE S3 upload so that remote storage receives the
            # correctly-named file and subsequent blocks get the right URLs.
            # This matches the agent path ordering in agent.py.
            if cached_download_suffix and local_download_dir.exists():
                local_files_after = current_attempt_local_files(local_download_dir)
                files_to_rename = [file_path for file_path in newly_downloaded_files if file_path in local_files_after]
                newly_downloaded_files = []
                for file_path in files_to_rename:
                    local_basename = Path(file_path).name
                    # Skip incomplete downloads
                    if Path(local_basename).suffix == BROWSER_DOWNLOADING_SUFFIX:
                        continue
                    applied_download = context.download_suffix_applied_files.get(local_basename)
                    original_filename = applied_download[0] if applied_download else local_basename
                    existing_names = {
                        Path(f).name
                        for f in list_files_in_directory(local_download_dir)
                        if Path(f).name != local_basename
                    }
                    desired_name = download_filename_from_suffix(
                        cached_download_suffix,
                        real_download_extension(original_filename, file_path),
                        existing_names,
                        original_filename=original_filename,
                    )
                    # context suffix fields are omitted: cached-script mode bakes the suffix into the
                    # generated script (no per-step contextvar stamping), so there is no task_block-vs-
                    # context divergence to attribute; task_id/block_label give per-download attribution.
                    # finalize_* keys avoid the forge_log processor overwriting bare task_id/
                    # workflow_run_id with the ambient context's values (see agent finalize path).
                    LOG.info(
                        "download_suffix_finalize_rename",
                        execution_path="cached_script",
                        finalize_workflow_run_id=run_id,
                        finalize_task_id=task_id,
                        block_label=cache_key,
                        pre_rename_filename_fp=diagnostic_fingerprint(local_basename),
                        passed_download_suffix_fp=diagnostic_fingerprint(cached_download_suffix),
                        desired_name_fp=diagnostic_fingerprint(desired_name),
                        will_rename=local_basename != desired_name,
                    )
                    unnamed_path = file_path
                    if local_basename != desired_name:
                        file_path = rename_file(file_path, desired_name)
                    # rename_file returns the old path when it fails, so that file gets no receipt.
                    if file_path != unnamed_path or local_basename == desired_name:
                        await context.record_configured_download(str(file_path), download_run_id)
                    newly_downloaded_files.append(file_path)

            # Upload downloaded files from local filesystem to remote storage
            # so that get_downloaded_files() can find them for verification.
            save_ok = False
            save_complete = True
            try:
                async with download_save_timeout():
                    await app.STORAGE.save_downloaded_files(
                        organization_id=org_id,
                        run_id=run_id,
                    )
                save_ok = True
            except DownloadSaveIncompleteError as exc:
                # A partial save still verifies, because the files that saved are readable.
                LOG.warning(
                    "Some downloaded files were skipped during cached-download save",
                    organization_id=org_id,
                    workflow_run_id=run_id,
                    skipped_file_count=len(exc.skipped_files),
                )
                save_ok = True
                save_complete = False
            except asyncio.TimeoutError:
                LOG.warning(
                    "Timeout saving downloaded files after cached download, skipping verification",
                    organization_id=org_id,
                    workflow_run_id=run_id,
                )
            except Exception:
                LOG.warning(
                    "Failed to save downloaded files after cached download, skipping verification",
                    exc_info=True,
                    organization_id=org_id,
                    workflow_run_id=run_id,
                )

            if not (save_ok and save_complete) and org_id and run_id:
                unsaved = await save_landed_downloads(
                    org_id,
                    run_id,
                    [Path(path) for path in newly_downloaded_files],
                    replaced=[Path(path) for path in replaced_downloaded_files],
                )
                if unsaved:
                    raise DownloadSaveIncompleteError(unsaved)

            # Verify a new file was actually downloaded.
            # Retry briefly — file may not be visible in storage immediately after the click.
            # Skip entirely if save timed out — verification would fail and waste ~6s retrying.
            files_after: list = []
            files_after_ok = False
            if save_ok:
                for _attempt in range(3):
                    try:
                        async with asyncio.timeout(GET_DOWNLOADED_FILES_TIMEOUT):
                            files_after = await app.STORAGE.get_downloaded_files(
                                organization_id=org_id,
                                run_id=run_id,
                            )
                        files_after_ok = True
                    except asyncio.TimeoutError:
                        LOG.warning(
                            "Timeout getting downloaded files after cached download",
                            organization_id=org_id,
                            workflow_run_id=run_id,
                        )
                    if replaced_downloaded_files or len(files_after) > len(files_before):
                        break
                    if _attempt < 2:
                        await asyncio.sleep(2)

            # Only raise if all storage calls succeeded — if any timed out, skip
            # the check to avoid spurious AI fallbacks under degraded storage.
            if (
                files_before_ok
                and files_after_ok
                and len(files_after) <= len(files_before)
                and not replaced_downloaded_files
            ):
                raise Exception(
                    "Cached download function did not produce a new file. "
                    f"Files before: {len(files_before)}, after: {len(files_after)}"
                )

            if file_download_block is not None and storage_type is not None:
                destination_delivery_started = True
                await dispatch_to_destination(newly_downloaded_files)

            # Update block status to completed if workflow block was created
            if workflow_run_block_id:
                await _update_workflow_block(
                    workflow_run_block_id,
                    BlockStatus.completed,
                    task_id=task_id,
                    step_id=step_id,
                    label=cache_key,
                )

        except ScriptTerminationException as e:
            await _handle_script_termination(e, "download block", workflow_run_block_id, task_id, step_id, cache_key)
            raise
        except DownloadSaveIncompleteError as e:
            # An AI fallback would download the same file again and meet the same storage failure.
            if workflow_run_block_id:
                await _update_workflow_block(
                    workflow_run_block_id,
                    BlockStatus.failed,
                    task_id=task_id,
                    task_status=TaskStatus.failed,
                    step_id=step_id,
                    step_status=StepStatus.failed,
                    label=cache_key,
                    failure_reason=unsaved_downloads_failure_reason(e.skipped_files),
                )
            raise
        except Exception as e:
            if destination_delivery_started:
                LOG.exception("Failed to deliver cached download to destination")
                if workflow_run_block_id:
                    await _update_workflow_block(
                        workflow_run_block_id,
                        BlockStatus.failed,
                        task_id=task_id,
                        task_status=TaskStatus.failed,
                        step_id=step_id,
                        step_status=StepStatus.failed,
                        label=cache_key,
                        failure_reason=str(e),
                        short_failure_reason=e.short if isinstance(e, FailureWithShortReason) else None,
                    )
                raise

            LOG.warning("Failed to run download block. Falling back to AI run.", exc_info=True)
            fallback_download_dir = get_path_for_workflow_download_directory(download_run_id)
            await wait_for_pending_renames(fallback_download_dir)
            fallback_files_before = current_attempt_local_files(fallback_download_dir)
            fallback_file_signatures_before: dict[str, tuple[int, int]] = {}
            for file_path in fallback_files_before:
                try:
                    file_stat = Path(file_path).stat()
                except OSError:
                    continue
                fallback_file_signatures_before[file_path] = (file_stat.st_mtime_ns, file_stat.st_size)
            fallback_status = await _fallback_to_ai_run(
                dialogs_since=dialogs_since,
                script_render=script_render,
                block_type=BlockType.FILE_DOWNLOAD,
                cache_key=cache_key,
                prompt=navigation_prompt,
                url=url,
                max_steps=max_steps,
                complete_on_download=complete_on_download,
                download_suffix=cached_download_suffix,
                error=e,
                workflow_run_block_id=workflow_run_block_id,
                error_code_mapping=error_code_mapping,
            )
            _raise_if_browser_connection_lost(fallback_status)
            if file_download_block is not None and storage_type is not None:
                fallback_files_after = current_attempt_local_files(fallback_download_dir)
                fallback_downloaded_files = []
                for file_path in fallback_files_after:
                    signature_before = fallback_file_signatures_before.get(file_path)
                    try:
                        file_stat = Path(file_path).stat()
                    except OSError:
                        continue
                    if signature_before is None or (file_stat.st_mtime_ns, file_stat.st_size) != signature_before:
                        fallback_downloaded_files.append(file_path)

                if not fallback_downloaded_files:
                    if file_download_block.continue_on_empty:
                        return
                    failure_reason = (
                        f"AI fallback completed without a scoped local download; nothing was sent to {storage_type}."
                    )
                    if workflow_run_block_id:
                        await _update_workflow_block(
                            workflow_run_block_id,
                            BlockStatus.failed,
                            task_id=task_id,
                            task_status=TaskStatus.failed,
                            step_id=step_id,
                            step_status=StepStatus.failed,
                            label=cache_key,
                            failure_reason=failure_reason,
                            ai_fallback_triggered=True,
                        )
                    raise CachedDownloadError(failure_reason)

                try:
                    await dispatch_to_destination(fallback_downloaded_files)
                except Exception as dispatch_error:
                    LOG.exception("Failed to deliver AI fallback download to destination")
                    if workflow_run_block_id:
                        await _update_workflow_block(
                            workflow_run_block_id,
                            BlockStatus.failed,
                            task_id=task_id,
                            task_status=TaskStatus.failed,
                            step_id=step_id,
                            step_status=StepStatus.failed,
                            label=cache_key,
                            failure_reason=str(dispatch_error),
                            short_failure_reason=(
                                dispatch_error.short if isinstance(dispatch_error, FailureWithShortReason) else None
                            ),
                            ai_fallback_triggered=True,
                        )
                    raise
        finally:
            context.prompt = None
            context.cached_block_label = None
            context.download_suffix = previous_download_suffix
            _clear_cached_block_overrides(cache_key)
    else:
        block_validation_output = await _validate_and_get_output_parameter(label)
        file_download_block = FileDownloadBlock(
            label=block_validation_output.label,
            output_parameter=block_validation_output.output_parameter,
            url=url,
            complete_on_download=complete_on_download,
            navigation_goal=navigation_prompt,
            max_steps_per_run=max_steps,
            totp_identifier=totp_identifier,
            totp_verification_url=totp_url,
            include_action_history_in_verification=True,
            engine=_script_block_engine(block_validation_output.workflow, block_validation_output.label),
            model=model,
            download_suffix=download_suffix,
            **destination_block_kwargs,
        )
        download_result = await _keep_script_render(
            file_download_block,
            "navigation_goal",
            navigation_prompt,
            block_validation_output.workflow,
            block_validation_output.workflow_run_id,
        ).execute_safe(
            workflow_run_id=block_validation_output.workflow_run_id,
            parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
            organization_id=block_validation_output.organization_id,
            browser_session_id=block_validation_output.browser_session_id,
        )
        if not download_result.success:
            _raise_if_browser_connection_lost(download_result)
            if download_result.unsaved_files:
                raise DownloadSaveIncompleteError(download_result.unsaved_files)
            # Halt the script on a failed download/delivery instead of ignoring the result, matching
            # the cached path; otherwise later generated statements would run after the failure.
            raise ScriptTerminationException(download_result.failure_reason or "File download block failed")


async def action(
    prompt: str,
    url: str | None = None,
    max_steps: int | None = None,
    download_suffix: str | None = None,
    totp_identifier: str | None = None,
    totp_url: str | None = None,
    label: str | None = None,
    cache_key: str | None = None,
    model: dict[str, Any] | None = None,
    error_code_mapping: dict[str, str] | None = None,
) -> None:
    context: skyvern_context.SkyvernContext | None
    cache_key = cache_key or label
    cached_fn = script_run_context_manager.get_cached_fn(cache_key)
    if cache_key and cached_fn:
        _refuse_statement_after_browser_connection_loss()
        dialogs_since = time.monotonic()
        # Auto-create workflow block run and task if workflow_run_id is available
        workflow_run_block_id, task_id, step_id = await _create_workflow_block_run_and_task(
            block_type=BlockType.ACTION,
            prompt=prompt,
            url=url,
            label=cache_key,
            model=model,
            created_by="script",
            totp_verification_url=totp_url,
            totp_identifier=totp_identifier,
        )
        prompt, script_render = _render_once_for_script(prompt, cache_key)
        # set the prompt in the RunContext
        context = skyvern_context.ensure_context()
        context.prompt = prompt
        context.cached_block_label = cache_key

        try:
            await _prepare_cached_block_inputs(cache_key, prompt)
            await _run_cached_function(cached_fn)

            # Update block status to completed if workflow block was created
            if workflow_run_block_id:
                await _update_workflow_block(
                    workflow_run_block_id,
                    BlockStatus.completed,
                    task_id=task_id,
                    step_id=step_id,
                    label=cache_key,
                )

        except ScriptTerminationException as e:
            await _handle_script_termination(e, "action block", workflow_run_block_id, task_id, step_id, cache_key)
            raise
        except Exception as e:
            LOG.warning("Failed to run action block. Falling back to AI run.", exc_info=True)
            fallback_status = await _fallback_to_ai_run(
                dialogs_since=dialogs_since,
                script_render=script_render,
                block_type=BlockType.ACTION,
                cache_key=cache_key,
                prompt=prompt,
                url=url,
                max_steps=max_steps,
                download_suffix=download_suffix,
                totp_identifier=totp_identifier,
                totp_url=totp_url,
                error=e,
                workflow_run_block_id=workflow_run_block_id,
                error_code_mapping=error_code_mapping,
            )
            _raise_if_browser_connection_lost(fallback_status)
        finally:
            context.prompt = None
            context.cached_block_label = None
            _clear_cached_block_overrides(cache_key)
    else:
        block_validation_output = await _validate_and_get_output_parameter(label)
        action_block = ActionBlock(
            label=block_validation_output.label,
            engine=_script_block_engine(block_validation_output.workflow, block_validation_output.label),
            output_parameter=block_validation_output.output_parameter,
            task_type=TaskType.action,
            url=url,
            navigation_goal=prompt,
            max_steps_per_run=max_steps,
            totp_identifier=totp_identifier,
            totp_verification_url=totp_url,
            model=model,
            download_suffix=download_suffix,
        )
        action_result = await _keep_script_render(
            action_block,
            "navigation_goal",
            prompt,
            block_validation_output.workflow,
            block_validation_output.workflow_run_id,
        ).execute_safe(
            workflow_run_id=block_validation_output.workflow_run_id,
            parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
            organization_id=block_validation_output.organization_id,
            browser_session_id=block_validation_output.browser_session_id,
        )
        _raise_if_browser_connection_lost(action_result)


async def login(
    prompt: str,
    url: str | None = None,
    max_steps: int | None = None,
    totp_identifier: str | None = None,
    totp_url: str | None = None,
    label: str | None = None,
    cache_key: str | None = None,
    model: dict[str, Any] | None = None,
    error_code_mapping: dict[str, str] | None = None,
) -> None:
    context: skyvern_context.SkyvernContext | None
    cache_key = cache_key or label
    cached_fn = script_run_context_manager.get_cached_fn(cache_key)
    authored_label = label if label is not None else cache_key
    if cache_key and cached_fn:
        _refuse_statement_after_browser_connection_loss()
        dialogs_since = time.monotonic()
        # Auto-create workflow block run and task if workflow_run_id is available
        # render template with label
        prompt, script_render = _render_once_for_script(prompt, cache_key) if prompt else (prompt, None)
        if totp_url:
            totp_url = _render_template_with_label(totp_url, cache_key)
        if totp_identifier:
            totp_identifier = _render_template_with_label(totp_identifier, cache_key)
        workflow_run_block_id, task_id, step_id = await _create_workflow_block_run_and_task(
            block_type=BlockType.LOGIN,
            prompt=prompt,
            url=url,
            label=cache_key,
            model=model,
            created_by="script",
            totp_verification_url=totp_url,
            totp_identifier=totp_identifier,
        )

        # set the prompt in the RunContext
        context = skyvern_context.ensure_context()
        context.prompt = prompt
        context.cached_block_label = cache_key
        try:
            await _prepare_cached_block_inputs(cache_key, prompt)
            await _run_cached_function(
                cached_fn,
                login_label=authored_label if workflow_run_block_id else None,
            )

            # Update block status to completed if workflow block was created
            if workflow_run_block_id:
                await _update_workflow_block(
                    workflow_run_block_id,
                    BlockStatus.completed,
                    task_id=task_id,
                    step_id=step_id,
                    label=cache_key,
                )

        except ScriptTerminationException as e:
            await _handle_script_termination(e, "login block", workflow_run_block_id, task_id, step_id, cache_key)
            raise
        except Exception as e:
            LOG.exception("Failed to run login block")
            fallback_status = await _fallback_to_ai_run(
                dialogs_since=dialogs_since,
                script_render=script_render,
                block_type=BlockType.LOGIN,
                cache_key=cache_key,
                prompt=prompt,
                url=url,
                max_steps=max_steps,
                totp_identifier=totp_identifier,
                totp_url=totp_url,
                error=e,
                workflow_run_block_id=workflow_run_block_id,
                login_label=authored_label,
                error_code_mapping=error_code_mapping,
            )
            _raise_if_browser_connection_lost(fallback_status)
        finally:
            context.prompt = None
            context.cached_block_label = None
            _clear_cached_block_overrides(cache_key)
    else:
        block_validation_output = await _validate_and_get_output_parameter(label)
        login_block = LoginBlock(
            label=block_validation_output.label,
            engine=_script_block_engine(block_validation_output.workflow, block_validation_output.label),
            output_parameter=block_validation_output.output_parameter,
            url=url,
            navigation_goal=prompt,
            max_steps_per_run=max_steps,
            totp_identifier=totp_identifier,
            totp_verification_url=totp_url,
            model=model,
        )
        login_block._built_by_script = True
        if label is not None:
            login_block._script_login_credential_source = _authored_login_block(block_validation_output.workflow, label)
        login_result = await _keep_script_render(
            login_block,
            "navigation_goal",
            prompt,
            block_validation_output.workflow,
            block_validation_output.workflow_run_id,
        ).execute_safe(
            workflow_run_id=block_validation_output.workflow_run_id,
            parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
            organization_id=block_validation_output.organization_id,
            browser_session_id=block_validation_output.browser_session_id,
        )
        _raise_if_browser_connection_lost(login_result)


async def extract(
    prompt: str,
    schema: dict[str, Any] | list | str | None = None,
    url: str | None = None,
    max_steps: int | None = None,
    label: str | None = None,
    cache_key: str | None = None,
    model: dict[str, Any] | None = None,
) -> dict[str, Any] | list | str | None:
    output: dict[str, Any] | list | str | None = None

    context: skyvern_context.SkyvernContext | None
    cache_key = cache_key or label
    cached_fn = script_run_context_manager.get_cached_fn(cache_key)
    if cache_key and cached_fn:
        _refuse_statement_after_browser_connection_loss()
        # Auto-create workflow block run and task if workflow_run_id is available
        workflow_run_block_id, task_id, step_id = await _create_workflow_block_run_and_task(
            block_type=BlockType.EXTRACTION,
            prompt=prompt,
            schema=schema,
            url=url,
            label=cache_key,
            model=model,
            created_by="script",
        )
        prompt, _ = _render_once_for_script(prompt, cache_key)
        # set the prompt in the RunContext
        context = skyvern_context.ensure_context()
        context.prompt = prompt
        context.cached_block_label = cache_key
        try:
            output = cast(dict[str, Any] | list | str | None, await _run_cached_function(cached_fn))

            # Update block status to completed if workflow block was created
            if workflow_run_block_id:
                await _update_workflow_block(
                    workflow_run_block_id,
                    BlockStatus.completed,
                    task_id=task_id,
                    step_id=step_id,
                    output=output,
                    label=cache_key,
                )
            return output
        except Exception as e:
            # Update block status to failed if workflow block was created
            if workflow_run_block_id:
                await _update_workflow_block(
                    workflow_run_block_id,
                    BlockStatus.failed,
                    task_id=task_id,
                    task_status=TaskStatus.failed,
                    step_id=step_id,
                    step_status=StepStatus.failed,
                    failure_reason=str(e),
                    output=output,
                    label=cache_key,
                )
            raise
        finally:
            context.prompt = None
            context.cached_block_label = None
    else:
        block_validation_output = await _validate_and_get_output_parameter(label)
        extraction_block = ExtractionBlock(
            label=block_validation_output.label,
            engine=_script_block_engine(block_validation_output.workflow, block_validation_output.label),
            url=url,
            data_extraction_goal=prompt,
            max_steps_per_run=max_steps,
            data_schema=schema,
            output_parameter=block_validation_output.output_parameter,
            model=model,
        )
        block_result = await _keep_script_render(
            extraction_block,
            "data_extraction_goal",
            prompt,
            block_validation_output.workflow,
            block_validation_output.workflow_run_id,
        ).execute_safe(
            workflow_run_id=block_validation_output.workflow_run_id,
            parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
            organization_id=block_validation_output.organization_id,
            browser_session_id=block_validation_output.browser_session_id,
        )
        _append_to_loop_output(
            block_result.output_parameter_value,
            label,
            output_parameter=block_validation_output.output_parameter,
        )
        _raise_if_browser_connection_lost(block_result)
        return block_result.output_parameter_value


async def conditional(
    label: str,
) -> dict[str, Any]:
    """Evaluate a conditional block using cached Python code instead of an LLM call.

    The cached function (registered via @skyvern.cached) evaluates the branch condition
    in pure Python and returns {"next_block_label": "...", "branch_index": N}.
    """
    cached_fn = script_run_context_manager.get_cached_fn(label)
    if not cached_fn:
        raise Exception(f"No cached function for conditional block '{label}'")
    _refuse_statement_after_browser_connection_loss()

    # Create workflow run block entry (no task needed for conditional blocks)
    workflow_run_block_id, _, _ = await _create_workflow_block_run_and_task(
        block_type=BlockType.CONDITIONAL,
        label=label,
    )

    # Inject upstream block outputs into run_context.parameters so the cached
    # function can access them (e.g., context.parameters["extract_docs_output"])
    run_context = script_run_context_manager.ensure_run_context()
    context = skyvern_context.current()
    if context and context.workflow_run_id:
        workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(context.workflow_run_id)
        for key, value in workflow_run_context.values.items():
            if key not in run_context.parameters:
                run_context.parameters[key] = value

    try:
        _refuse_statement_after_browser_connection_loss()
        result = await cached_fn(page=run_context.page, context=run_context)
        if not isinstance(result, dict) or "next_block_label" not in result:
            raise Exception(f"Conditional function '{label}' must return dict with 'next_block_label', got: {result}")

        # Build branch_metadata in the format ConditionalBlock.execute() produces
        branch_metadata: dict[str, Any] = {
            "branch_taken": result.get("next_block_label"),
            "branch_index": result.get("branch_index"),
            "next_block_label": result.get("next_block_label"),
        }

        if workflow_run_block_id:
            await _update_workflow_block(
                workflow_run_block_id,
                BlockStatus.completed,
                output=branch_metadata,
                label=label,
            )
        return branch_metadata

    except Exception:
        if workflow_run_block_id:
            await _update_workflow_block(
                workflow_run_block_id,
                BlockStatus.failed,
                failure_reason="Conditional code evaluation failed",
                label=label,
            )
        raise


async def validate(
    complete_criterion: str | None = None,
    terminate_criterion: str | None = None,
    error_code_mapping: dict[str, str] | None = None,
    label: str | None = None,
    model: dict[str, Any] | None = None,
) -> None:
    """Validate function that behaves like a ValidationBlock"""
    if not complete_criterion and not terminate_criterion:
        raise Exception("Both complete criterion and terminate criterion are empty")

    result = await execute_validation(complete_criterion, terminate_criterion, error_code_mapping, label, model)
    if result.status == BlockStatus.terminated:
        raise ScriptTerminationException(result.failure_reason)
    _raise_if_browser_connection_lost(result)


async def execute_validation(
    complete_criterion: str | None,
    terminate_criterion: str | None,
    error_code_mapping: dict[str, str] | None,
    label: str | None = None,
    model: dict[str, Any] | None = None,
    notes_label: str | None = None,
) -> BlockResult:
    block_validation_output = await _validate_and_get_output_parameter(label)
    validation_block = ValidationBlock(
        label=block_validation_output.label,
        engine=_script_block_engine(block_validation_output.workflow, block_validation_output.label),
        output_parameter=block_validation_output.output_parameter,
        task_type=TaskType.validation,
        complete_criterion=complete_criterion,
        terminate_criterion=terminate_criterion,
        error_code_mapping=error_code_mapping,
        max_steps_per_run=2,
        model=model,
    )
    validation_block._notes_label = notes_label
    result = await validation_block.execute_safe(
        workflow_run_id=block_validation_output.workflow_run_id,
        parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
        organization_id=block_validation_output.organization_id,
        browser_session_id=block_validation_output.browser_session_id,
    )
    _append_to_loop_output(
        result.output_parameter_value,
        label,
        output_parameter=block_validation_output.output_parameter,
    )
    _raise_if_browser_connection_lost(result)
    return result


async def wait(seconds: int, label: str | None = None) -> None:
    _refuse_statement_after_browser_connection_loss()
    # Auto-create workflow block run if workflow_run_id is available (wait block doesn't create tasks)
    workflow_run_block_id, _, _ = await _create_workflow_block_run_and_task(block_type=BlockType.WAIT, label=label)

    try:
        await asyncio.sleep(seconds)

        # Update block status to completed if workflow block was created
        if workflow_run_block_id:
            await _update_workflow_block(workflow_run_block_id, BlockStatus.completed)

    except Exception as e:
        # Update block status to failed if workflow block was created
        if workflow_run_block_id:
            await _update_workflow_block(workflow_run_block_id, BlockStatus.failed, failure_reason=str(e))
        raise


async def ensure_in_process_script_execution_allowed(
    *,
    seam: str,
    organization_id: str | None,
    workflow_run_id: str | None,
    workflow_permanent_id: str | None = None,
    workflow_id: str | None = None,
    script_id: str | None = None,
    script_revision_id: str | None = None,
) -> None:
    decision = await app.AGENT_FUNCTION.resolve_in_process_script_execution_policy(
        organization_id=organization_id,
        workflow_run_id=workflow_run_id,
        workflow_permanent_id=workflow_permanent_id,
        workflow_id=workflow_id,
        script_id=script_id,
    )

    _record_in_process_script_execution(
        seam=seam,
        outcome="allowed" if decision.allowed else "denied",
        selection_reason=decision.selection_reason,
    )
    if decision.allowed:
        return

    # The steady-state denial stays at debug to keep out of indexed logs; every other denial must reach the
    # denial monitors, which only see INFO and above in production.
    if decision.fail_closed:
        log_denial = LOG.error
    elif decision.steady_state:
        log_denial = LOG.debug
    else:
        log_denial = LOG.warning
    log_denial(
        "script.in_process_execution_denied",
        seam=seam,
        selection_reason=decision.selection_reason,
        flag_value=decision.flag_value,
        fail_closed=decision.fail_closed,
        organization_id=organization_id,
        workflow_run_id=workflow_run_id,
        workflow_permanent_id=workflow_permanent_id,
        workflow_id=workflow_id,
        script_id=script_id,
        script_revision_id=script_revision_id,
    )
    raise InProcessScriptExecutionDenied(
        seam=seam,
        selection_reason=decision.selection_reason,
        fail_closed=decision.fail_closed,
    )


async def run_script(
    path: str,
    parameters: dict[str, Any] | None = None,
    organization_id: str | None = None,
    workflow_run_id: str | None = None,
    browser_session_id: str | None = None,
    script_id: str | None = None,
    script_revision_id: str | None = None,
) -> None:
    # register the script run
    context = skyvern_context.current()
    if not context:
        organization = await app.DATABASE.organizations.get_organization(organization_id) if organization_id else None
        context = skyvern_context.SkyvernContext()
        skyvern_context.set(context)
        if organization is not None:
            hold_context_to_us_only(organization)

    context.browser_session_id = browser_session_id
    if organization_id:
        context.organization_id = organization_id
    if script_id:
        context.script_id = script_id
    if script_revision_id:
        context.script_revision_id = script_revision_id

    if workflow_run_id and organization_id:
        workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
            workflow_run_id=workflow_run_id, organization_id=organization_id
        )
        if not workflow_run:
            raise WorkflowRunNotFound(workflow_run_id=workflow_run_id)
        # update workfow run to indicate that there's a script run
        workflow_run = await app.DATABASE.workflow_runs.update_workflow_run(
            workflow_run_id=workflow_run_id,
            ai_fallback_triggered=False,
            script_id=script_id,
            script_revision_id=script_revision_id,
        )
        context.workflow_run_id = workflow_run_id
        context.organization_id = organization_id

    await ensure_in_process_script_execution_allowed(
        seam="script_service.run_script",
        organization_id=organization_id,
        workflow_run_id=workflow_run_id,
        script_id=script_id,
        script_revision_id=script_revision_id,
    )

    spec = importlib.util.spec_from_file_location("user_script", path)
    if not spec or not spec.loader:
        raise Exception(f"Failed to import script from {path}")
    if script_id is not None:
        try:
            _validate_stored_script_sources(path)
        except Exception as exc:
            LOG.warning(
                "Refusing to load unsafe stored script body",
                script_id=script_id,
                script_revision_id=script_revision_id,
                reason="safety_validation_failed",
                error_type=type(exc).__name__,
            )
            raise InsecureCodeDetected("stored script safety validation failed") from None
    user_script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(user_script)

    try:
        if hasattr(user_script, "run_workflow"):
            # If parameters is None, pass an empty dict
            if parameters:
                await user_script.run_workflow(parameters=parameters)
            else:
                await user_script.run_workflow(parameters={})
        else:
            raise Exception(f"No 'run_workflow' function found in {path}")
    finally:
        # A standalone script pins its browser under script_id via get_or_create_for_script; this is
        # its terminal boundary, so reclaim the script-keyed page and engine owner here. The
        # workflow-backed path keys its browser under workflow_run_id and is cleaned by
        # cleanup_for_workflow_run, so it is skipped.
        if script_id and not workflow_run_id:
            try:
                await app.BROWSER_MANAGER.cleanup_for_script(
                    script_id,
                    # Release the session the script actually acquired, under the org it was acquired with:
                    # setup() records both on context, which may differ from this call's args (e.g. an
                    # explicit setup session, or a pre-existing context org, while run_script got None).
                    browser_session_id=context.browser_session_id,
                    organization_id=context.organization_id,
                )
            except Exception:
                # Terminal cleanup is best-effort: an ordinary failure (alternate BrowserManager impls may
                # raise) must not replace the script's own result/exception. CancelledError (BaseException)
                # is not caught, so an original script cancellation stays cancellation.
                LOG.warning("Failed to clean up script browser resources", script_id=script_id, exc_info=True)


def _render_template_with_label(
    template: str, label: str | None = None, *, extra_template_data: dict[str, Any] | None = None
) -> str:
    template_data = {}
    context = skyvern_context.current()
    if context and context.workflow_run_id:
        workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(context.workflow_run_id)
        template_data = workflow_run_context.values.copy()
        if label:
            block_reference_data = workflow_run_context.get_block_metadata(label)
            if label in template_data:
                current_value = template_data[label]
                if isinstance(current_value, dict):
                    block_reference_data.update(current_value)
                else:
                    LOG.debug(
                        f"Script service: Parameter {label} has a registered reference value, going to overwrite it by block metadata"
                    )

            template_data[label] = block_reference_data

            # inject the forloop metadata as global variables
            if "current_index" in block_reference_data:
                template_data["current_index"] = block_reference_data["current_index"]
            if "current_item" in block_reference_data:
                template_data["current_item"] = block_reference_data["current_item"]
            if "current_value" in block_reference_data:
                template_data["current_value"] = block_reference_data["current_value"]
        if "workflow_title" not in template_data:
            template_data["workflow_title"] = workflow_run_context.workflow_title
        if "workflow_id" not in template_data:
            template_data["workflow_id"] = workflow_run_context.workflow_id
        if "workflow_permanent_id" not in template_data:
            template_data["workflow_permanent_id"] = workflow_run_context.workflow_permanent_id
        if "workflow_run_id" not in template_data:
            template_data["workflow_run_id"] = workflow_run_context.workflow_run_id
        if "current_date" not in template_data:
            template_data["current_date"] = datetime.now(timezone.utc).strftime(CURRENT_DATE_FORMAT)
        if "browser_session_id" not in template_data:
            template_data["browser_session_id"] = workflow_run_context.browser_session_id or ""
    if extra_template_data:
        template_data = {**extra_template_data, **template_data}
    return render_template(template, data=template_data)


def render_template(template: str, data: dict[str, Any] | None = None) -> str:
    """
    Refer to  Block.format_block_parameter_template_from_workflow_run_context

    TODO: complete this function so that block code shares the same template rendering logic
    """
    template_data = data.copy() if data else {}
    jinja_template = jinja_sandbox_env.from_string(template)
    context = skyvern_context.current()
    run_secrets: dict[str, Any] | None = None
    excluded_secret_ids: set[str] | None = None
    username_secret_ids: set[str] = set()
    login_identifier_secret_ids: set[str] = set()
    if context:
        template_data.update(context.script_run_parameters)
        if context.workflow_run_id:
            workflow_run_id = context.workflow_run_id
            workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
            template_data.update(workflow_run_context.values)
            if template in template_data:
                return template_data[template]
            run_secrets = workflow_run_context.secrets
            excluded_secret_ids = workflow_run_context.agent_unmasked_platform_secret_ids()
            username_secret_ids = workflow_run_context.username_secret_ids
            login_identifier_secret_ids = workflow_run_context.login_identifier_secret_ids
        # Inject for_loop / while_loop metadata (current_value, current_index, current_item) so
        # that cached function bodies inside script loops can resolve {{ current_value }}
        # in page.goto() and other template-rendered calls. while_loop only sets current_index.
        if context.loop_metadata:
            for key in ("current_value", "current_index", "current_item"):
                if key in context.loop_metadata:
                    template_data[key] = context.loop_metadata[key]
    rendered = jinja_template.render(template_data)
    if run_secrets is not None:
        register_secret_derived_output(
            run_secrets,
            jinja_template,
            template,
            template_data,
            rendered,
            excluded_secret_ids=excluded_secret_ids,
            username_secret_ids=username_secret_ids,
            login_identifier_secret_ids=login_identifier_secret_ids,
        )
    if context and context.workflow_run_id and rendered != template:
        return ScriptRender(rendered, template, template_data)
    return rendered


def render_list(template: str, data: dict[str, Any] | None = None) -> list[str]:
    rendered_value = render_template(template, data)
    list_value = ast.literal_eval(rendered_value)
    if isinstance(list_value, list):
        return list_value
    else:
        return [list_value]


# Non-task-based blocks
## Non-task-based block helpers
@dataclass
class BlockValidationOutput:
    context: skyvern_context.SkyvernContext
    label: str
    output_parameter: OutputParameter
    input_parameters: list[PARAMETER_TYPE]
    workflow: Workflow
    workflow_id: str
    workflow_run_id: str
    organization_id: str
    browser_session_id: str | None = None


def _register_loop_metadata(context: skyvern_context.SkyvernContext, workflow_run_id: str, label: str) -> None:
    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
    workflow_run_context.update_block_metadata(label, context.loop_metadata or {})
    # The label's loop value is page text exactly when the active loop iterates over page text.
    if context.active_loop_label in workflow_run_context.page_derived_loop_labels:
        workflow_run_context.page_derived_loop_labels.add(label)
    else:
        workflow_run_context.page_derived_loop_labels.discard(label)


async def _validate_and_get_output_parameter(
    label: str | None = None, parameter_keys: list[str] | None = None
) -> BlockValidationOutput:
    _refuse_statement_after_browser_connection_loss()
    context = skyvern_context.ensure_context()
    workflow_id = context.workflow_id
    workflow_run_id = context.workflow_run_id
    organization_id = context.organization_id
    browser_session_id = context.browser_session_id
    if not workflow_id:
        raise Exception("Workflow ID is required")
    if not workflow_run_id:
        raise Exception("Workflow run ID is required")
    if not organization_id:
        raise Exception("Organization ID is required")
    workflow = await app.DATABASE.workflows.get_workflow(workflow_id=workflow_id, organization_id=organization_id)
    if not workflow:
        raise Exception("Workflow not found")
    label = label or f"block_{uuid.uuid4()}"
    if context.loop_metadata:
        _register_loop_metadata(context, workflow_run_id, label)
    output_parameter = workflow.get_output_parameter(label)
    if not output_parameter:
        # NOT sure if this is legit hack to create output parameter like this
        output_parameter = OutputParameter(
            output_parameter_id=str(uuid.uuid4()),
            key=f"{label}_output",
            workflow_id=workflow_id,
            created_at=datetime.now(),
            modified_at=datetime.now(),
            parameter_type=ParameterType.OUTPUT,
        )
    input_parameters = []
    if parameter_keys:
        for parameter_key in parameter_keys:
            parameter = workflow.get_parameter(parameter_key)
            if parameter:
                input_parameters.append(parameter)

    return BlockValidationOutput(
        context=context,
        label=label,
        output_parameter=output_parameter,
        input_parameters=input_parameters,
        workflow=workflow,
        workflow_id=workflow_id,
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
        browser_session_id=browser_session_id,
    )


async def run_code(
    code: str,
    label: str | None = None,
    parameters: list[str] | None = None,
) -> dict[str, Any]:
    block_validation_output = await _validate_and_get_output_parameter(label, parameters)
    definition = _find_block_definition(
        block_validation_output.workflow.workflow_definition.blocks, block_validation_output.label
    )
    code_block = CodeBlock(
        code=code,
        label=block_validation_output.label,
        parameters=block_validation_output.input_parameters,
        output_parameter=block_validation_output.output_parameter,
        totp_verification_url=definition.totp_verification_url if isinstance(definition, CodeBlock) else None,
        waits_for_page=definition.waits_for_page if isinstance(definition, CodeBlock) else None,
    )
    block_result = await code_block.execute_safe(
        workflow_run_id=block_validation_output.workflow_run_id,
        parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
        organization_id=block_validation_output.organization_id,
        browser_session_id=block_validation_output.browser_session_id,
    )
    _append_to_loop_output(
        block_result.output_parameter_value,
        label,
        output_parameter=block_validation_output.output_parameter,
    )
    _raise_if_browser_connection_lost(block_result)
    return cast(dict[str, Any], block_result.output_parameter_value)


async def upload_file(
    label: str | None = None,
    parameters: list[str] | None = None,
    storage_type: FileStorageType = FileStorageType.S3,
    s3_bucket: str | None = None,
    aws_access_key_id: str | None = None,
    aws_secret_access_key: str | None = None,
    region_name: str | None = None,
    endpoint_url: str | None = None,
    azure_storage_account_name: str | None = None,
    azure_storage_account_key: str | None = None,
    azure_tenant_id: str | None = None,
    azure_client_id: str | None = None,
    azure_client_secret: str | None = None,
    azure_blob_container_name: str | None = None,
    google_credential_id: str | None = None,
    google_drive_folder_id: str | None = None,
    sftp_host: str | None = None,
    sftp_port: int | None = None,
    sftp_username: str | None = None,
    sftp_password: str | None = None,
    sftp_private_key: str | None = None,
    sftp_private_key_passphrase: str | None = None,
    sftp_remote_path: str | None = None,
    sftp_host_key: str | None = None,
    path: str | None = None,
    prompt: str | None = None,
) -> None:
    block_validation_output = await _validate_and_get_output_parameter(label, parameters)
    if s3_bucket:
        s3_bucket = _render_template_with_label(s3_bucket, label)
    if aws_access_key_id:
        aws_access_key_id = _render_template_with_label(aws_access_key_id, label)
    if aws_secret_access_key:
        aws_secret_access_key = _render_template_with_label(aws_secret_access_key, label)
    if region_name:
        region_name = _render_template_with_label(region_name, label)
    if endpoint_url:
        endpoint_url = _render_template_with_label(endpoint_url, label)
    if azure_storage_account_name:
        azure_storage_account_name = _render_template_with_label(azure_storage_account_name, label)
    if azure_storage_account_key:
        azure_storage_account_key = _render_template_with_label(azure_storage_account_key, label)
    if azure_tenant_id:
        azure_tenant_id = _render_template_with_label(azure_tenant_id, label)
    if azure_client_id:
        azure_client_id = _render_template_with_label(azure_client_id, label)
    if azure_client_secret:
        azure_client_secret = _render_template_with_label(azure_client_secret, label)
    if azure_blob_container_name:
        azure_blob_container_name = _render_template_with_label(azure_blob_container_name, label)
    if google_credential_id:
        google_credential_id = _render_template_with_label(google_credential_id, label)
    if google_drive_folder_id:
        google_drive_folder_id = _render_template_with_label(google_drive_folder_id, label)
    if sftp_host:
        sftp_host = _render_template_with_label(sftp_host, label)
    if sftp_username:
        sftp_username = _render_template_with_label(sftp_username, label)
    if sftp_password:
        sftp_password = _render_template_with_label(sftp_password, label)
    if sftp_private_key:
        sftp_private_key = _render_template_with_label(sftp_private_key, label)
    if sftp_private_key_passphrase:
        sftp_private_key_passphrase = _render_template_with_label(sftp_private_key_passphrase, label)
    if sftp_remote_path:
        sftp_remote_path = _render_template_with_label(sftp_remote_path, label)
    if sftp_host_key:
        sftp_host_key = _render_template_with_label(sftp_host_key, label)
    if prompt:
        prompt = _render_template_with_label(prompt, label)
    if path:
        path = _render_template_with_label(path, label)
    # Read from the current definition, not the generated call: a cached script outlives edits to this switch.
    definition = _find_block_definition(
        block_validation_output.workflow.workflow_definition.blocks, block_validation_output.label
    )
    google_drive_save_as_sheet = isinstance(definition, FileUploadBlock) and definition.google_drive_save_as_sheet
    file_upload_block = FileUploadBlock(
        label=block_validation_output.label,
        output_parameter=block_validation_output.output_parameter,
        parameters=block_validation_output.input_parameters,
        storage_type=FileStorageType(storage_type),
        s3_bucket=s3_bucket,
        aws_access_key_id=aws_access_key_id,
        aws_secret_access_key=aws_secret_access_key,
        region_name=region_name,
        endpoint_url=endpoint_url,
        azure_storage_account_name=azure_storage_account_name,
        azure_storage_account_key=azure_storage_account_key,
        azure_tenant_id=azure_tenant_id,
        azure_client_id=azure_client_id,
        azure_client_secret=azure_client_secret,
        azure_blob_container_name=azure_blob_container_name,
        google_credential_id=google_credential_id,
        google_drive_folder_id=google_drive_folder_id,
        google_drive_save_as_sheet=google_drive_save_as_sheet,
        sftp_host=sftp_host,
        sftp_port=sftp_port,
        sftp_username=sftp_username,
        sftp_password=sftp_password,
        sftp_private_key=sftp_private_key,
        sftp_private_key_passphrase=sftp_private_key_passphrase,
        sftp_remote_path=sftp_remote_path,
        sftp_host_key=sftp_host_key,
        prompt=prompt,
        path=path,
    )
    upload_result = await file_upload_block.execute_safe(
        workflow_run_id=block_validation_output.workflow_run_id,
        parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
        organization_id=block_validation_output.organization_id,
        browser_session_id=block_validation_output.browser_session_id,
    )
    _raise_if_browser_connection_lost(upload_result)


async def _send_email_via_connected_account(
    block_validation_output: BlockValidationOutput, credential_id: str | None, transport: EmailTransport
) -> None:
    # The message comes from the workflow definition, never from the generated call, so recipients, subject
    # and body stay out of the cached script and the logs that print it.
    definition = _find_block_definition(
        block_validation_output.workflow.workflow_definition.blocks, block_validation_output.label
    )
    if not isinstance(definition, SendEmailBlock) or definition.transport != transport:
        raise Exception("No matching connected-account send_email block exists in the workflow")
    if (credential_id or "") != (definition.credential_id or ""):
        raise Exception("The cached script names a different connection than the workflow block")
    context = block_validation_output.context
    loop_metadata = context.loop_metadata or {}
    current_value = loop_metadata.get("current_value")
    send_email_block = definition.model_copy(deep=True)
    result = await send_email_block.execute_safe(
        workflow_run_id=block_validation_output.workflow_run_id,
        parent_workflow_run_block_id=context.parent_workflow_run_block_id,
        organization_id=block_validation_output.organization_id,
        browser_session_id=block_validation_output.browser_session_id,
        current_value=str(current_value) if current_value is not None else None,
        current_index=loop_metadata.get("current_index"),
    )
    _append_to_loop_output(
        result.output_parameter_value,
        block_validation_output.label,
        output_parameter=block_validation_output.output_parameter,
    )
    _raise_if_browser_connection_lost(result)
    if not result.success and not send_email_block.continue_on_failure:
        raise Exception(result.failure_reason or "Connected-account send failed")


async def send_email(
    sender: str = "",
    recipients: list[str] | str | None = None,
    subject: str = "",
    body: str = "",
    file_attachments: list[str] = [],
    label: str | None = None,
    parameters: list[str] | None = None,
    custom_smtp_host: str | None = None,
    custom_smtp_port: int | None = None,
    custom_smtp_username: str | None = None,
    custom_smtp_password: str | None = None,
    body_format: EmailBodyFormat = EmailBodyFormat.TEXT,
    transport: EmailTransport | None = None,
    credential_id: str | None = None,
) -> None:
    block_validation_output = await _validate_and_get_output_parameter(label, parameters)
    if transport in (EmailTransport.GMAIL, EmailTransport.OUTLOOK):
        await _send_email_via_connected_account(block_validation_output, credential_id, transport)
        return
    definition = _find_block_definition(
        block_validation_output.workflow.workflow_definition.blocks, block_validation_output.label
    )
    if isinstance(definition, SendEmailBlock) and definition.transport in (
        EmailTransport.GMAIL,
        EmailTransport.OUTLOOK,
    ):
        # A stale script must not send a connected-account message over SMTP.
        raise Exception("The cached script predates this block's connected email transport")
    if isinstance(definition, SendEmailBlock) and definition.credential_source == "nango":
        raise Exception(CONNECT_ACCOUNT_DIRECTLY)
    sender = _render_template_with_label(sender, label)
    recipients = recipients or []
    if isinstance(recipients, str):
        recipients = render_list(_render_template_with_label(recipients, label))
    subject = _render_template_with_label(subject, label)
    body = _render_template_with_label(body, label)
    workflow = block_validation_output.workflow

    # A regular workflow input may collide with the canonical names (e.g. an input called
    # "smtp_host"); only actual AWS-secret parameters satisfy the block model.
    def _smtp_secret_parameter(key: str) -> AWSSecretParameter | None:
        parameter = workflow.get_parameter(key)
        return parameter if isinstance(parameter, AWSSecretParameter) else None

    smtp_host_parameter = _smtp_secret_parameter("smtp_host")
    smtp_port_parameter = _smtp_secret_parameter("smtp_port")
    smtp_username_parameter = _smtp_secret_parameter("smtp_username")
    smtp_password_parameter = _smtp_secret_parameter("smtp_password")
    if not smtp_host_parameter or not smtp_port_parameter or not smtp_username_parameter or not smtp_password_parameter:
        if not custom_smtp_host:
            raise Exception("SMTP host, port, username, and password parameters are required")

        # Custom SMTP path: the block never reads the default smtp_* secret parameters, but
        # the model requires them structurally. Inert placeholders let a workflow authored
        # without the platform sender's parameters still send through its own server.
        def _placeholder_smtp_parameter(key: str) -> AWSSecretParameter:
            now = datetime.now(timezone.utc)
            return AWSSecretParameter(
                parameter_type=ParameterType.AWS_SECRET,
                key=key,
                description="Unused placeholder; this block sends via custom SMTP.",
                aws_key=UNUSED_CUSTOM_SMTP_PLACEHOLDER_AWS_KEY,
                aws_secret_parameter_id=f"placeholder_{key}",
                workflow_id=workflow.workflow_id,
                created_at=now,
                modified_at=now,
            )

        smtp_host_parameter = smtp_host_parameter or _placeholder_smtp_parameter("smtp_host")
        smtp_port_parameter = smtp_port_parameter or _placeholder_smtp_parameter("smtp_port")
        smtp_username_parameter = smtp_username_parameter or _placeholder_smtp_parameter("smtp_username")
        smtp_password_parameter = smtp_password_parameter or _placeholder_smtp_parameter("smtp_password")
    send_email_block = SendEmailBlock(
        smtp_host=smtp_host_parameter,
        smtp_port=smtp_port_parameter,
        smtp_username=smtp_username_parameter,
        smtp_password=smtp_password_parameter,
        custom_smtp_host=custom_smtp_host,
        custom_smtp_port=custom_smtp_port,
        custom_smtp_username=custom_smtp_username,
        custom_smtp_password=custom_smtp_password,
        sender=sender,
        recipients=recipients,
        subject=subject,
        body=body,
        body_format=body_format,
        file_attachments=file_attachments,
        label=block_validation_output.label,
        output_parameter=block_validation_output.output_parameter,
        parameters=block_validation_output.input_parameters,
    )
    send_email_result = await send_email_block.execute_safe(
        workflow_run_id=block_validation_output.workflow_run_id,
        parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
        organization_id=block_validation_output.organization_id,
        browser_session_id=block_validation_output.browser_session_id,
    )
    _raise_if_browser_connection_lost(send_email_result)


async def parse_pdf(
    file_url: str,
    schema: dict[str, Any] | None = None,
    label: str | None = None,
    parameters: list[str] | None = None,
) -> None:
    block_validation_output = await _validate_and_get_output_parameter(label, parameters)
    file_url = _render_template_with_label(file_url, label)
    pdf_parser_block = PDFParserBlock(
        file_url=file_url,
        json_schema=schema,
        label=block_validation_output.label,
        output_parameter=block_validation_output.output_parameter,
        parameters=block_validation_output.input_parameters,
    )
    parse_pdf_result = await pdf_parser_block.execute_safe(
        workflow_run_id=block_validation_output.workflow_run_id,
        parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
        organization_id=block_validation_output.organization_id,
        browser_session_id=block_validation_output.browser_session_id,
    )
    _raise_if_browser_connection_lost(parse_pdf_result)


async def parse_file(
    file_url: str,
    file_type: FileType,
    schema: dict[str, Any] | None = None,
    label: str | None = None,
    parameters: list[str] | None = None,
    model: dict[str, Any] | None = None,
    worksheet: str | None = None,
    force_ocr: bool = False,
) -> None:
    block_validation_output = await _validate_and_get_output_parameter(label, parameters)
    file_url = _render_template_with_label(file_url, label)
    if worksheet:
        worksheet = _render_template_with_label(worksheet, label)
    file_parser_block = FileParserBlock(
        file_url=file_url,
        file_type=file_type,
        json_schema=schema,
        worksheet=worksheet,
        force_ocr=force_ocr,
        label=block_validation_output.label,
        output_parameter=block_validation_output.output_parameter,
        parameters=block_validation_output.input_parameters,
        model=model,
    )
    parse_file_result = await file_parser_block.execute_safe(
        workflow_run_id=block_validation_output.workflow_run_id,
        parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
        organization_id=block_validation_output.organization_id,
        browser_session_id=block_validation_output.browser_session_id,
    )
    _raise_if_browser_connection_lost(parse_file_result)


async def http_request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: int = 30,
    follow_redirects: bool = True,
    label: str | None = None,
    parameters: list[str] | None = None,
    secret_response_paths: list[str] | None = None,
    max_retries: int = 0,
    retry_delay_seconds: int = 5,
    retry_non_idempotent: bool = False,
) -> None:
    block_validation_output = await _validate_and_get_output_parameter(label, parameters)
    method = _render_template_with_label(method, label)
    url = _render_template_with_label(url, label)
    http_request_block = HttpRequestBlock(
        method=method,
        url=url,
        headers=headers,
        body=body,
        timeout=timeout,
        follow_redirects=follow_redirects,
        secret_response_paths=secret_response_paths,
        max_retries=max_retries,
        retry_delay_seconds=retry_delay_seconds,
        retry_non_idempotent=retry_non_idempotent,
        label=block_validation_output.label,
        output_parameter=block_validation_output.output_parameter,
        parameters=block_validation_output.input_parameters,
    )
    http_request_result = await http_request_block.execute_safe(
        workflow_run_id=block_validation_output.workflow_run_id,
        parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
        organization_id=block_validation_output.organization_id,
        browser_session_id=block_validation_output.browser_session_id,
    )
    _raise_if_browser_connection_lost(http_request_result)


async def goto(
    url: str,
    label: str | None = None,
    parameters: list[str] | None = None,
) -> None:
    try:
        block_validation_output = await _validate_and_get_output_parameter(label, parameters)
        url = _render_template_with_label(url, label)
        goto_url_block = UrlBlock(
            url=url,
            label=block_validation_output.label,
            output_parameter=block_validation_output.output_parameter,
            parameters=block_validation_output.input_parameters,
        )
        goto_result = await goto_url_block.execute_safe(
            workflow_run_id=block_validation_output.workflow_run_id,
            parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
            organization_id=block_validation_output.organization_id,
            browser_session_id=block_validation_output.browser_session_id,
        )
    except Exception:
        try:
            candidate_url = _render_template_with_label(url, label)
        except Exception:
            candidate_url = url
        candidate_url = await asyncio.to_thread(validate_fetch_url, candidate_url)
        run_context = script_run_context_manager.ensure_run_context()
        await run_context.page.goto(candidate_url)
    else:
        _raise_if_browser_connection_lost(goto_result)


async def trigger_workflow(
    workflow_permanent_id: str,
    payload: dict[str, Any] | None = None,
    wait_for_completion: bool = True,
    use_parent_browser_session: bool = False,
    browser_session_id: str | None = None,
    label: str | None = None,
    parameters: list[str] | None = None,
) -> dict[str, Any] | None:
    """Execute a WorkflowTriggerBlock during cached script runs.

    The trigger block makes zero LLM calls — it's pure orchestration
    (template resolution, workflow dispatch, output collection). Safe to
    execute as-is without caching.
    """
    block_validation_output = await _validate_and_get_output_parameter(label, parameters)
    workflow_permanent_id = _render_template_with_label(workflow_permanent_id, label)
    if browser_session_id:
        browser_session_id = _render_template_with_label(browser_session_id, label)
    # payload is a dict; WorkflowTriggerBlock._render_templates_in_payload resolves templates internally
    trigger_block = WorkflowTriggerBlock(
        workflow_permanent_id=workflow_permanent_id,
        payload=payload,
        wait_for_completion=wait_for_completion,
        use_parent_browser_session=use_parent_browser_session,
        browser_session_id=browser_session_id,
        label=block_validation_output.label,
        output_parameter=block_validation_output.output_parameter,
        parameters=block_validation_output.input_parameters,
    )
    result = await trigger_block.execute_safe(
        workflow_run_id=block_validation_output.workflow_run_id,
        parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
        organization_id=block_validation_output.organization_id,
        browser_session_id=block_validation_output.browser_session_id,
    )
    _append_to_loop_output(
        result.output_parameter_value,
        label,
        output_parameter=block_validation_output.output_parameter,
    )
    _raise_if_browser_connection_lost(result)
    return result.output_parameter_value


async def prompt(
    prompt: str,
    schema: dict[str, Any] | None = None,
    label: str | None = None,
    parameters: list[str] | None = None,
    model: dict[str, Any] | None = None,
    notes_label: str | None = None,
) -> dict[str, Any] | list | str | None:
    block_validation_output = await _validate_and_get_output_parameter(label, parameters)
    prompt = _render_template_with_label(prompt, label)
    prompt_block = TextPromptBlock(
        prompt=prompt,
        json_schema=schema,
        label=block_validation_output.label,
        output_parameter=block_validation_output.output_parameter,
        parameters=block_validation_output.input_parameters,
        model=model,
    )
    prompt_block._notes_label = notes_label
    result = await prompt_block.execute_safe(
        workflow_run_id=block_validation_output.workflow_run_id,
        parent_workflow_run_block_id=block_validation_output.context.parent_workflow_run_block_id,
        organization_id=block_validation_output.organization_id,
        browser_session_id=block_validation_output.browser_session_id,
    )
    _append_to_loop_output(
        result.output_parameter_value,
        label,
        output_parameter=block_validation_output.output_parameter,
    )
    _raise_if_browser_connection_lost(result)
    return result.output_parameter_value


_LoopState = tuple[
    str | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
    list[list[dict[str, Any]]] | None,
    str | None,
]


def _capture_loop_state(context: skyvern_context.SkyvernContext) -> _LoopState:
    return (
        context.parent_workflow_run_block_id,
        context.loop_metadata,
        context.loop_internal_state,
        context.loop_output_values,
        context.active_loop_label,
    )


def _restore_loop_state(
    context: skyvern_context.SkyvernContext,
    loop_workflow_run_block_id: str | None,
    previous: _LoopState,
    label: str,
    output_parameter: OutputParameter,
) -> None:
    # A loop the script abandoned is finalized late by the garbage collector, after the context may have
    # moved on, so the enclosing loop's state is put back only while this loop still owns the context.
    if context.parent_workflow_run_block_id != loop_workflow_run_block_id:
        return
    finished_loop_output = context.loop_output_values
    (
        context.parent_workflow_run_block_id,
        context.loop_metadata,
        context.loop_internal_state,
        context.loop_output_values,
        context.active_loop_label,
    ) = previous
    # A nested loop's output is one entry of the enclosing iteration, as ForLoopBlock.execute records it.
    _append_to_loop_output(finished_loop_output, label, output_parameter=output_parameter)


async def loop(
    values: Sequence[Any] | str,
    complete_if_empty: bool = False,
    label: str | None = None,
) -> AsyncGenerator[SkyvernLoopItem, None]:
    _refuse_statement_after_browser_connection_loss()
    workflow_run_block_id, _, _ = await _create_workflow_block_run_and_task(block_type=BlockType.FOR_LOOP, label=label)
    # process values:
    loop_variable_reference = None
    loop_values = None
    if isinstance(values, list):
        loop_values = values
    elif isinstance(values, str):
        loop_variable_reference = values
    else:
        raise ValueError(f"Invalid values type: {type(values)}")

    # step. build the ForLoopBlock instance
    block_validation_output = await _validate_and_get_output_parameter(label)
    loop_block = ForLoopBlock(
        label=block_validation_output.label,
        output_parameter=block_validation_output.output_parameter,
        loop_variable_reference=loop_variable_reference,
        loop_blocks=[],
        complete_if_empty=complete_if_empty,
    )
    workflow_run_id = block_validation_output.workflow_run_id
    organization_id = block_validation_output.organization_id

    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
    if not loop_values:
        # step 2. if loop_values is empty, and we have workflow_run_block_id, get loop_values
        if workflow_run_block_id:
            loop_values = await loop_block.get_values_from_loop_variable_reference(
                workflow_run_context=workflow_run_context,
                workflow_run_id=workflow_run_id,
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
            )

    if not loop_values:
        # step 3. if loop_values is empty, record empty output parameter value
        LOG.info(
            "script service: No loop values found, terminating block",
            block_type=BlockType.FOR_LOOP,
            workflow_run_id=workflow_run_id,
            complete_if_empty=complete_if_empty,
        )
        await loop_block.record_output_parameter_value(workflow_run_context, workflow_run_id, [])
        # step 4. build response (success/failure) given the complete_if_empty value
        if complete_if_empty:
            empty_result = await loop_block.build_block_result(
                success=True,
                failure_reason=None,
                output_parameter_value=[],
                status=BlockStatus.completed,
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
            )
        else:
            empty_result = await loop_block.build_block_result(
                success=False,
                failure_reason="No iterable value found for the loop block",
                status=BlockStatus.terminated,
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
            )
        loop_block.record_result_outcome(workflow_run_id, empty_result)
        if not complete_if_empty:
            raise Exception("No iterable value found for the loop block")
        # An empty nested loop is still one entry of the enclosing iteration, as ForLoopBlock.execute records it.
        _append_to_loop_output(
            [], block_validation_output.label, output_parameter=block_validation_output.output_parameter
        )
        return

    loop_is_page_derived = loop_source_is_page_derived(
        loop_values,
        loop_block.loop_variable_reference,
        workflow_run_context,
        block_validation_output.label,
        jinja_sandbox_env,
    )
    if loop_is_page_derived:
        workflow_run_context.page_derived_loop_labels.add(block_validation_output.label)
    else:
        workflow_run_context.page_derived_loop_labels.discard(block_validation_output.label)

    # register the loop in the global context
    previous_loop_state = _capture_loop_state(block_validation_output.context)
    block_validation_output.context.parent_workflow_run_block_id = workflow_run_block_id
    block_validation_output.context.loop_output_values = []
    block_validation_output.context.active_loop_label = block_validation_output.label

    # step 5. start the loop
    try:
        # Iterates loop values; captures baseline files; yields items with metadata
        total_iterations = len(loop_values)
        for index, value in enumerate(loop_values):
            LOG.info(
                "skyvern.loop iteration",
                block_label=label,
                loop_index=index,
                total_iterations=total_iterations,
            )
            downloaded_file_signatures_before_iteration: list[tuple[str | None, str | None, str | None]] = []
            baseline_timed_out = False
            try:
                async with asyncio.timeout(GET_DOWNLOADED_FILES_TIMEOUT):
                    downloaded_file_signatures_before_iteration = [
                        _to_downloaded_file_signature(file_info)
                        for file_info in await app.STORAGE.get_current_attempt_downloaded_files(
                            organization_id=organization_id or "",
                            run_id=workflow_run_id,
                        )
                    ]
            except asyncio.TimeoutError:
                baseline_timed_out = True
                LOG.warning(
                    "Timeout getting baseline downloaded files for loop iteration",
                    workflow_run_id=workflow_run_id,
                    loop_index=index,
                )
            _refuse_statement_after_browser_connection_loss()

            # register current_value, current_item and current_index in workflow run context
            # Block metadata for template context (user-facing fields only)
            loop_metadata = {
                "current_index": index,
                "current_value": value,
                "current_item": value,
            }
            block_validation_output.context.loop_metadata = loop_metadata
            if baseline_timed_out:
                block_validation_output.context.loop_internal_state = None
            else:
                block_validation_output.context.loop_internal_state = {
                    "downloaded_file_signatures_before_iteration": downloaded_file_signatures_before_iteration,
                }
            workflow_run_context.update_block_metadata(block_validation_output.label, loop_metadata)
            # Open a fresh per-iteration sub-list so inner blocks aggregate into it,
            # matching ForLoopBlock.execute's outputs_with_loop_values shape.
            # Invariant: loop_output_values was just set to [] above (step 5 setup).
            assert block_validation_output.context.loop_output_values is not None
            block_validation_output.context.loop_output_values.append([])
            # Build the SkyvernLoopItem for this loop
            yield SkyvernLoopItem(index, value)

        _refuse_statement_after_browser_connection_loss()
        # build success output
        if workflow_run_block_id:
            await _update_workflow_block(
                workflow_run_block_id,
                BlockStatus.completed,
                output=block_validation_output.context.loop_output_values,
                label=label,
            )
    except Exception as e:
        # build failure output
        if workflow_run_block_id:
            await _update_workflow_block(
                workflow_run_block_id,
                BlockStatus.failed,
                failure_reason=str(e).strip() or type(e).__name__,
                output=block_validation_output.context.loop_output_values,
                label=label,
            )
        raise
    finally:
        _restore_loop_state(
            block_validation_output.context,
            workflow_run_block_id,
            previous_loop_state,
            block_validation_output.label,
            block_validation_output.output_parameter,
        )


def _while_loop_branch_criteria(
    condition: str, criteria_type: str | None
) -> JinjaBranchCriteria | PromptBranchCriteria:
    """Rehydrate persisted branch criteria for cached script replay (must match workflow definition)."""
    ct = "jinja2_template" if criteria_type is None else criteria_type
    if ct == "jinja2_template":
        return JinjaBranchCriteria(expression=condition)
    if ct == "prompt":
        return PromptBranchCriteria(expression=condition)
    raise ValueError(
        f"skyvern.while_loop: unsupported criteria_type {criteria_type!r} (expected 'jinja2_template' or 'prompt')"
    )


async def while_loop(
    condition: str,
    label: str | None = None,
    *,
    criteria_type: str | None = None,
) -> AsyncGenerator[SkyvernLoopItem, None]:
    _refuse_statement_after_browser_connection_loss()
    workflow_run_block_id, _, _ = await _create_workflow_block_run_and_task(
        block_type=BlockType.WHILE_LOOP,
        label=label,
    )
    block_validation_output = await _validate_and_get_output_parameter(label)
    workflow_run_id = block_validation_output.workflow_run_id
    organization_id = block_validation_output.organization_id

    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
    while_block = WhileLoopBlock(
        label=block_validation_output.label,
        output_parameter=block_validation_output.output_parameter,
        condition=_while_loop_branch_criteria(condition, criteria_type),
        loop_blocks=[],
    )

    previous_loop_state = _capture_loop_state(block_validation_output.context)
    block_validation_output.context.parent_workflow_run_block_id = workflow_run_block_id
    block_validation_output.context.loop_output_values = []
    block_validation_output.context.active_loop_label = block_validation_output.label

    loop_idx = 0
    render_failure: dict[str, Any] | None = None
    try:
        while True:
            _refuse_statement_after_browser_connection_loss()
            condition_metadata: BlockMetadata = {
                "current_index": loop_idx,
                "current_value": None,
                "current_item": None,
            }
            workflow_run_context.update_block_metadata(block_validation_output.label, condition_metadata)

            try:
                should_continue = await while_block._evaluate_condition(
                    workflow_run_context,
                    workflow_run_id=workflow_run_id,
                    workflow_run_block_id=workflow_run_block_id or "",
                    organization_id=organization_id,
                    browser_session_id=block_validation_output.browser_session_id,
                )
            except (FailedToFormatJinjaStyleParameter, MissingJinjaVariables) as exc:
                redact = while_block.secret_redactor(workflow_run_context)
                render_failure = render_failure_record(exc, redact)
                raise Exception(render_failure_reason("Failed to evaluate while-loop condition:", exc, redact)) from exc

            _refuse_statement_after_browser_connection_loss()
            if not should_continue:
                break

            if loop_idx >= DEFAULT_MAX_LOOP_ITERATIONS:
                failure_reason = f"Reached max_loop_iterations limit of {DEFAULT_MAX_LOOP_ITERATIONS}"
                if workflow_run_block_id:
                    await _update_workflow_block(
                        workflow_run_block_id,
                        BlockStatus.failed,
                        failure_reason=failure_reason,
                        output=block_validation_output.context.loop_output_values,
                        label=label,
                    )
                raise Exception(failure_reason)

            downloaded_file_signatures_before_iteration: list[tuple[str | None, str | None, str | None]] = []
            baseline_timed_out = False
            try:
                async with asyncio.timeout(GET_DOWNLOADED_FILES_TIMEOUT):
                    downloaded_file_signatures_before_iteration = [
                        _to_downloaded_file_signature(file_info)
                        for file_info in await app.STORAGE.get_current_attempt_downloaded_files(
                            organization_id=organization_id or "",
                            run_id=workflow_run_id,
                        )
                    ]
            except asyncio.TimeoutError:
                baseline_timed_out = True
                LOG.warning(
                    "Timeout getting baseline downloaded files for while loop iteration",
                    workflow_run_id=workflow_run_id,
                    loop_index=loop_idx,
                )
            _refuse_statement_after_browser_connection_loss()

            loop_metadata: BlockMetadata = {
                "current_index": loop_idx,
                "current_value": None,
                "current_item": None,
            }
            block_validation_output.context.loop_metadata = loop_metadata
            if baseline_timed_out:
                block_validation_output.context.loop_internal_state = None
            else:
                block_validation_output.context.loop_internal_state = {
                    "downloaded_file_signatures_before_iteration": downloaded_file_signatures_before_iteration,
                }
            workflow_run_context.update_block_metadata(block_validation_output.label, loop_metadata)

            # Open a fresh per-iteration sub-list so inner blocks aggregate into it,
            # matching ForLoopBlock.execute's outputs_with_loop_values shape.
            # Invariant: loop_output_values was set to [] before the while True loop.
            assert block_validation_output.context.loop_output_values is not None
            block_validation_output.context.loop_output_values.append([])
            LOG.info(
                "skyvern.while_loop iteration",
                block_label=label,
                loop_index=loop_idx,
            )
            yield SkyvernLoopItem(loop_idx, None)
            loop_idx += 1

        if workflow_run_block_id:
            await _update_workflow_block(
                workflow_run_block_id,
                BlockStatus.completed,
                output=block_validation_output.context.loop_output_values,
                label=label,
            )
    except Exception as e:
        if workflow_run_block_id:
            failure_reason = str(e).strip() or type(e).__name__
            loop_outputs = block_validation_output.context.loop_output_values
            await _update_workflow_block(
                workflow_run_block_id,
                BlockStatus.failed,
                failure_reason=failure_reason,
                output=loop_outputs
                if render_failure is None
                else {
                    "failure_reason": failure_reason,
                    RENDER_FAILURE_OUTPUT_KEY: render_failure,
                    "loop_output_values": loop_outputs,
                },
                label=label,
            )
        raise
    finally:
        _restore_loop_state(
            block_validation_output.context,
            workflow_run_block_id,
            previous_loop_state,
            block_validation_output.label,
            block_validation_output.output_parameter,
        )
