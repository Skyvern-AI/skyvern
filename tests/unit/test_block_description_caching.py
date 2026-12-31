"""Tests for skipping block description LLM calls on for-loop iterations,
and for the content-hash cache that skips regeneration across runs.

Validates that execute_safe only dispatches description generation when
current_index is None (not in a loop) or 0 (first iteration), and skips
it for current_index > 0 (subsequent iterations). Also validates that
_generate_workflow_run_block_description serves identical block configs
from app.CACHE instead of re-calling the LLM every run.
"""

import asyncio
import re
from datetime import UTC, datetime
from typing import Any, get_args
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.workflow.block_description import BLOCK_DESCRIPTION_FIELDS
from skyvern.forge.sdk.workflow.models.agent_step_block import AgentStepBlock
from skyvern.forge.sdk.workflow.models.block import (
    ActionBlock,
    BaseTaskBlock,
    Block,
    BlockSubclasses,
    ComputerUseBlock,
    ConditionalBlock,
    DownloadToS3Block,
    ExtractionBlock,
    FileDownloadBlock,
    FileParserBlock,
    FileUploadBlock,
    HttpRequestBlock,
    HumanInteractionBlock,
    LoginBlock,
    NavigationBlock,
    PDFParserBlock,
    PrintPageBlock,
    SendEmailBlock,
    TaskBlock,
    TaskV2Block,
    TextPromptBlock,
    UploadToS3Block,
    UrlBlock,
    ValidationBlock,
    WaitBlock,
    WorkflowTriggerBlock,
)
from skyvern.forge.sdk.workflow.models.data_export_block import DataExportBlock
from skyvern.forge.sdk.workflow.models.email_inbox_block import EmailInboxBlock
from skyvern.forge.sdk.workflow.models.google_sheets_blocks import GoogleSheetsReadBlock, GoogleSheetsWriteBlock
from skyvern.forge.sdk.workflow.models.parameter import (
    AWSSecretParameter,
    OutputParameter,
    WorkflowParameter,
    WorkflowParameterType,
)
from skyvern.forge.sdk.workflow.models.pdf_fill_block import PdfFillBlock
from skyvern.forge.sdk.workflow.models.powerbi_query_block import PowerBIQueryBlock
from skyvern.forge.sdk.workflow.models.split_pdf_block import SplitPdfBlock
from skyvern.forge.sdk.workflow.models.terminate_block import TerminateBlock
from skyvern.schemas.workflows import BlockResult, BlockStatus, BlockType
from tests.unit.conftest import settle_or_fail, stalled_scrolling_capture
from tests.unit.force_stub_app import admit_block_dispatch


def _make_block() -> TaskBlock:
    now = datetime.now(UTC)
    return TaskBlock(
        label="test_block",
        output_parameter=OutputParameter(
            output_parameter_id="op_test",
            key="test_output",
            workflow_id="wf_test",
            created_at=now,
            modified_at=now,
        ),
    )


_SECRET = "SENTINEL"
_URL = f"https://user:{_SECRET}@shop.example.com/{_SECRET}?{_SECRET}={_SECRET}#{_SECRET}"
_URL_FORMS = [_URL, f"shop.example.com/{_SECRET}?{_SECRET}={_SECRET}", f"https://shop.example.com\\{_SECRET}"]
_TASK_VALUES = {"url": _URL, "totp_verification_url": _URL, "totp_identifier": _SECRET}
_STORAGE_VALUES = {
    "s3_bucket": _SECRET,
    "aws_access_key_id": _SECRET,
    "azure_storage_account_name": _SECRET,
    "azure_tenant_id": _SECRET,
    "azure_client_id": _SECRET,
    "azure_blob_container_name": _SECRET,
    "google_drive_folder_id": _SECRET,
    "sftp_host": _SECRET,
    "sftp_username": _SECRET,
    "sftp_remote_path": _SECRET,
    "path": _SECRET,
}
_EMAIL_VALUES = {"recipients": [f"{_SECRET}@example.com"], "subject": _SECRET, "body": _SECRET}
_CREDENTIAL_CASES: list[tuple[type[Block], dict[str, Any]]] = [
    (TaskBlock, _TASK_VALUES),
    (NavigationBlock, {**_TASK_VALUES, "navigation_goal": "Open the orders page"}),
    (ActionBlock, _TASK_VALUES),
    (ExtractionBlock, {**_TASK_VALUES, "data_extraction_goal": "Read the order total"}),
    (LoginBlock, _TASK_VALUES),
    (ValidationBlock, _TASK_VALUES),
    (FileDownloadBlock, {**_TASK_VALUES, **_STORAGE_VALUES}),
    (UrlBlock, _TASK_VALUES),
    (ComputerUseBlock, {**_TASK_VALUES, "navigation_goal": "Open the orders page"}),
    (TaskV2Block, {**_TASK_VALUES, "prompt": "Check the order status"}),
    (DownloadToS3Block, {"url": _URL}),
    (FileParserBlock, {"file_url": _URL}),
    (PDFParserBlock, {"file_url": _URL}),
    (PdfFillBlock, {"file_url": _URL, "prompt": "Fill in the form", "payload": {"api_key": _SECRET}}),
    (SplitPdfBlock, {"file_url": _URL, "prompt": "Split by invoice"}),
    (GoogleSheetsReadBlock, {"spreadsheet_url": _URL}),
    (GoogleSheetsWriteBlock, {"spreadsheet_url": _URL, "values": _SECRET}),
    (WorkflowTriggerBlock, {"workflow_permanent_id": "wpid_1", "payload": {"api_key": _SECRET}}),
    (FileUploadBlock, _STORAGE_VALUES),
    (
        ConditionalBlock,
        {
            "branch_conditions": [
                {"criteria": {"criteria_type": "jinja2_template", "expression": f"{{{{ key == '{_SECRET}' }}}}"}},
                {"criteria": {"criteria_type": "prompt", "expression": "the order is paid", "description": _SECRET}},
                {"is_default": True, "description": _SECRET},
            ]
        },
    ),
    (SendEmailBlock, {**_EMAIL_VALUES, "sender": f"{_SECRET}@example.com"}),
    (HumanInteractionBlock, {**_EMAIL_VALUES, "instructions": _SECRET}),
    (
        HttpRequestBlock,
        {"method": _SECRET, "url": _URL, "headers": {"Authorization": _SECRET}, "body": {"api_key": _SECRET}},
    ),
    (
        EmailInboxBlock,
        {"email_client": "gmail", "sender": _SECRET, "subject": _SECRET, "folder": _SECRET, "prompt": "an invoice"},
    ),
    (PowerBIQueryBlock, {"connection_id": _SECRET, "dataset_id": _SECRET, "query": _SECRET}),
    (DataExportBlock, {"data": _SECRET, "data_schema": {"type": "object"}, "file_name": _SECRET}),
    (PrintPageBlock, {"custom_filename": _SECRET}),
    (UploadToS3Block, {"path": _SECRET}),
    (TerminateBlock, {"reason": _SECRET, "error_code": _SECRET}),
    (TextPromptBlock, {"prompt": "Summarize the order"}),
    (AgentStepBlock, {"prompt": "Check the order", "data_schema": {"type": "object"}}),
    (WaitBlock, {"wait_sec": 1}),
]


def _block_type(block_class: type[Block]) -> BlockType:
    return block_class.model_fields["block_type"].default


_CASE_IDS = [_block_type(case[0]) for case in _CREDENTIAL_CASES]
_URL_CASES = [case for case in _CREDENTIAL_CASES if "url" in (BLOCK_DESCRIPTION_FIELDS[_block_type(case[0])] or ())]


def _block(block_class: type[Block], fields: dict[str, Any]) -> Block:
    now = datetime.now(UTC)
    values: dict[str, Any] = {"label": "test_block", "output_parameter": _make_block().output_parameter, **fields}
    if "parameters" in block_class.model_fields:
        values["parameters"] = [
            WorkflowParameter(
                workflow_parameter_id="wp_test",
                workflow_parameter_type=WorkflowParameterType.STRING,
                key="api_key",
                workflow_id="wf_test",
                default_value=_SECRET,
                created_at=now,
                modified_at=now,
            )
        ]
    if block_class is SendEmailBlock:
        for name in ("smtp_host", "smtp_port", "smtp_username", "smtp_password"):
            values[name] = AWSSecretParameter(
                aws_secret_parameter_id=f"asp_{name}",
                workflow_id="wf_test",
                key=name,
                aws_key=_SECRET,
                created_at=now,
                modified_at=now,
            )
    return block_class(**values)


def _mock_workflow_run_block() -> MagicMock:
    wrb = MagicMock()
    wrb.workflow_run_block_id = "wrb_test"
    return wrb


def _block_result() -> BlockResult:
    now = datetime.now(UTC)
    return BlockResult(
        success=True,
        output_parameter=OutputParameter(
            output_parameter_id="op_result",
            key="result",
            workflow_id="wf_test",
            created_at=now,
            modified_at=now,
        ),
        status=BlockStatus.completed,
    )


def _setup_mocks(mock_app: MagicMock) -> None:
    """Set up the common mocks needed by execute_safe."""
    mock_app.DATABASE.observer.create_workflow_run_block = AsyncMock(return_value=_mock_workflow_run_block())
    mock_app.DATABASE.observer.update_workflow_run_block = AsyncMock()
    mock_app.DATABASE.workflow_runs.admit_workflow_run_block_dispatch = admit_block_dispatch()
    mock_app.BROWSER_MANAGER.get_for_workflow_run.return_value = None
    workflow_run_context = MagicMock()
    workflow_run_context.cancel_failure_evidence_capture = AsyncMock()
    mock_app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context.return_value = workflow_run_context


class TestDescriptionSkippedOnLoopIterations:
    @pytest.mark.asyncio
    async def test_skips_description_in_script_mode(self) -> None:
        block = _make_block()

        with (
            patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app,
            patch(
                "skyvern.forge.sdk.workflow.models.block.skyvern_context.current",
                return_value=SkyvernContext(script_mode=True),
            ),
            patch.object(BaseTaskBlock, "execute", new_callable=AsyncMock, return_value=_block_result()),
            patch.object(Block, "_generate_workflow_run_block_description", new_callable=AsyncMock) as mock_gen_desc,
        ):
            _setup_mocks(mock_app)

            await block.execute_safe(workflow_run_id="wr_1")

            mock_gen_desc.assert_not_called()

    @pytest.mark.asyncio
    async def test_description_called_once_across_multiple_iterations(self) -> None:
        """Simulates a 5-iteration loop — description generated only for index 0."""
        block = _make_block()

        with (
            patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app,
            patch.object(BaseTaskBlock, "execute", new_callable=AsyncMock, return_value=_block_result()),
            patch.object(Block, "_generate_workflow_run_block_description", new_callable=AsyncMock) as mock_gen_desc,
        ):
            _setup_mocks(mock_app)

            for i in range(5):
                await block.execute_safe(workflow_run_id="wr_1", current_index=i)

            assert mock_gen_desc.call_count == 1


class TestDescriptionContentHashCache:
    def _patch_app(self, mock_app: MagicMock, cached: object = None, cache_error: bool = False) -> AsyncMock:
        mock_app.DATABASE.observer.update_workflow_run_block = AsyncMock()
        if cache_error:
            mock_app.CACHE.get = AsyncMock(side_effect=RuntimeError("redis down"))
            mock_app.CACHE.set = AsyncMock(side_effect=RuntimeError("redis down"))
        else:
            mock_app.CACHE.get = AsyncMock(return_value=cached)
            mock_app.CACHE.set = AsyncMock()
        llm = AsyncMock(return_value={"summary": "fresh summary"})
        mock_app.SECONDARY_LLM_API_HANDLER = llm
        return llm

    async def _prompt(self, block: Block) -> str:
        prompts: list[str] = []

        async def llm(prompt: str, **_: object) -> dict[str, str]:
            prompts.append(prompt)
            return {"summary": "fresh summary"}

        with patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app:
            self._patch_app(mock_app)
            mock_app.SECONDARY_LLM_API_HANDLER = llm

            await block._generate_workflow_run_block_description("wrb_1", "org_1")

        [prompt] = prompts
        return prompt

    @pytest.mark.asyncio
    async def test_cache_hit_skips_llm_call(self) -> None:
        cache: dict[str, str] = {}
        written: list[str] = []
        saved: dict[str, str] = {}

        async def llm(prompt: str, **_: object) -> dict[str, str]:
            written.append(prompt)
            return {"summary": f"summary {len(written)}"}

        async def cache_get(key: str) -> str | None:
            return cache.get(key)

        async def cache_set(key: str, value: str) -> None:
            cache[key] = value

        async def save(workflow_run_block_id: str, description: str, **_: object) -> None:
            saved[workflow_run_block_id] = description

        with patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app:
            mock_app.SECONDARY_LLM_API_HANDLER = llm
            mock_app.CACHE.get, mock_app.CACHE.set = cache_get, cache_set
            mock_app.DATABASE.observer.update_workflow_run_block = save

            await _make_block()._generate_workflow_run_block_description("wrb_1", "org_1")
            await _make_block()._generate_workflow_run_block_description("wrb_2", "org_1")

        assert len(written) == 1
        assert saved == {"wrb_1": "summary 1", "wrb_2": "summary 1"}

    @pytest.mark.asyncio
    async def test_cache_errors_fall_through_to_generation(self) -> None:
        block = _make_block()
        with patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app:
            llm = self._patch_app(mock_app, cache_error=True)

            await block._generate_workflow_run_block_description("wrb_1", "org_1")

            llm.assert_awaited_once()
            mock_app.DATABASE.observer.update_workflow_run_block.assert_awaited_once()
            assert (
                mock_app.DATABASE.observer.update_workflow_run_block.await_args.kwargs["description"] == "fresh summary"
            )

    @pytest.mark.parametrize(("block_class", "fields"), _CREDENTIAL_CASES, ids=_CASE_IDS)
    @pytest.mark.asyncio
    async def test_prompt_holds_no_value_of_a_field_that_can_carry_a_credential(
        self, block_class: type[Block], fields: dict[str, Any]
    ) -> None:
        """Catches a credential or an email typed into a block field going into the description prompt and LLM logs."""
        prompt = await self._prompt(_block(block_class, fields))

        assert _SECRET not in prompt

    @pytest.mark.parametrize(("block_class", "fields"), _URL_CASES, ids=[_block_type(case[0]) for case in _URL_CASES])
    @pytest.mark.parametrize("url", _URL_FORMS, ids=["full", "no-scheme", "backslash-path"])
    @pytest.mark.asyncio
    async def test_url_reaches_prompt_as_scheme_and_host_only(
        self, block_class: type[Block], fields: dict[str, Any], url: str
    ) -> None:
        """Catches a token in a URL's path or query string going into the description prompt and LLM logs."""
        prompt = await self._prompt(_block(block_class, {**fields, "url": url}))

        assert set(re.findall(r"https?://[^\s'\"]+", prompt)) == {"https://shop.example.com"}
        assert _SECRET.lower() not in prompt.lower()


def test_every_block_type_names_its_description_fields() -> None:
    """Catches a block type added with no list of the fields its description may use."""
    classes = {_block_type(block_class): block_class for block_class in get_args(BlockSubclasses)}

    assert (set(BlockType) | set(classes)) - set(BLOCK_DESCRIPTION_FIELDS) == set()
    for block_type, block_class in classes.items():
        assert set(BLOCK_DESCRIPTION_FIELDS[block_type] or ()) <= set(block_class.model_fields), block_type


class TestPreBlockCaptureBudget:
    """The optional pre-block capture goes through the real screenshot primitive with a stalled helper."""

    @pytest.mark.asyncio
    async def test_stalled_optional_capture_settles_in_budget_and_block_executes(self) -> None:
        block = _make_block()
        entered = asyncio.Event()

        with (
            patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app,
            patch.object(BaseTaskBlock, "execute", new_callable=AsyncMock, return_value=_block_result()) as execute,
            patch.object(Block, "_generate_workflow_run_block_description", new_callable=AsyncMock),
        ):
            _setup_mocks(mock_app)
            mock_app.ARTIFACT_MANAGER.create_workflow_run_block_artifact = AsyncMock()
            browser_state = MagicMock()
            browser_state.take_fullpage_screenshot = stalled_scrolling_capture(entered, timeout_ms=200)
            mock_app.BROWSER_MANAGER.get_for_workflow_run.return_value = browser_state

            task, elapsed = await settle_or_fail(block.execute_safe(workflow_run_id="wr_1"))

            assert task.result() is not None
            assert entered.is_set()
            assert elapsed < 2, elapsed
            execute.assert_awaited_once()
            mock_app.ARTIFACT_MANAGER.create_workflow_run_block_artifact.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cancel_during_stalled_capture_never_executes_the_block(self) -> None:
        block = _make_block()
        entered = asyncio.Event()

        with (
            patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app,
            patch.object(BaseTaskBlock, "execute", new_callable=AsyncMock, return_value=_block_result()) as execute,
            patch.object(Block, "_generate_workflow_run_block_description", new_callable=AsyncMock),
        ):
            _setup_mocks(mock_app)
            browser_state = MagicMock()
            browser_state.take_fullpage_screenshot = stalled_scrolling_capture(entered, timeout_ms=5000)
            mock_app.BROWSER_MANAGER.get_for_workflow_run.return_value = browser_state

            task = asyncio.ensure_future(block.execute_safe(workflow_run_id="wr_1"))
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            execute.assert_not_awaited()
            mock_app.DATABASE.observer.update_workflow_run_block.assert_not_awaited()
