import asyncio
import os
import time
from collections.abc import Awaitable, Callable, Collection
from datetime import UTC
from functools import partial
from pathlib import Path
from typing import Any, ClassVar, Literal
from urllib.parse import quote

import httpx
import structlog
from pydantic import Field, field_validator

from skyvern.config import settings
from skyvern.constants import BROWSER_DOWNLOADING_SUFFIX, EMBER_TEST_RUN_UNSUPPORTED_CODE
from skyvern.exceptions import SkyvernContextWindowExceededError
from skyvern.forge import app
from skyvern.forge.sdk.api.files import get_path_for_workflow_download_directory, resolve_run_download_id
from skyvern.forge.sdk.api.llm.exceptions import BaseLLMError
from skyvern.forge.sdk.artifact.storage.base import get_download_retry_started_at, is_file_from_retry_attempt
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.db.enums import WorkflowRunStatus
from skyvern.forge.sdk.integrations.credential_resolution import CONNECT_ACCOUNT_DIRECTLY, is_retired_account_id
from skyvern.forge.sdk.schemas.files import FileInfo
from skyvern.forge.sdk.services import google_oauth_service, microsoft_oauth_service
from skyvern.forge.sdk.workflow.context_manager import WorkflowRunContext
from skyvern.forge.sdk.workflow.models.block import (
    Block,
    get_all_blocks,
    register_workflow_downloads,
    render_failure_reason,
    sanitize_filename,
)
from skyvern.forge.sdk.workflow.models.integration_action_block import runnable_blocks
from skyvern.forge.sdk.workflow.models.parameter import PARAMETER_TYPE
from skyvern.schemas.emails import (
    CONNECTED_ACCOUNT_EMBER_TEST_RUN_REASON,
    CONNECTED_ACCOUNT_OWNER_UNCONFIRMED_REASON,
    CONNECTED_ACCOUNT_RESAVE_REASON,
    GMAIL_ORGANIZE_UNCERTAIN_ERROR_CODE,
    GMAIL_TRIGGER_EMAIL_UNAVAILABLE_ERROR_CODE,
    ORGANIZE_MESSAGE_ID_REASON,
    OUTLOOK_TRIGGER_EMAIL_UNAVAILABLE_ERROR_CODE,
    RECEIVED_AFTER_UNPARSEABLE_REASON,
    EmailOrganizeAction,
    GmailHopRefusal,
    normal_sender,
    parse_received_after,
)
from skyvern.schemas.workflows import BlockResult, BlockStatus, BlockType
from skyvern.services import email
from skyvern.services.email.gmail import KnownSender, _message_from_gmail, is_listed_sender
from skyvern.services.email.gmail_client import GMAIL_API_BASE, get_json
from skyvern.services.email.response_limits import run_side_by_side

LOG = structlog.get_logger()
_WAIT_CHECK_INTERVAL_SECONDS = 15
# ponytail: the organize route takes the latest 1000 judged ids; past that an older one can be listed and judged again.
_MAX_EXCLUDED_MESSAGE_IDS = 1000
_MAX_CHECKED_EMAILS_PER_RUN = 500
_CONCURRENT_MATCHES = 8


def _emails_per_read(max_results: int) -> int:
    return max(1, min(max_results, 100))


_CONNECTED_ACCOUNT_UNAVAILABLE_REASON = (
    "The selected Gmail account is not available to this run. Choose an account you connected on the Integrations "
    "page directly in this block, and keep its folder, sender and subject free of template variables."
)
_TRIGGER_EMAIL_UNAVAILABLE_REASON = (
    "This step changes only the email that started the run, and no {provider} trigger on this step's account started "
    "this run. Nothing was changed. Send a matching email to test it."
)
_EMPTY_MESSAGE_ID_REASON = (
    'The message ID was empty, so nothing was read. Outside a Gmail-triggered run, set the email input to {"id": '
    '"<message ID>"}.'
)
# Refusals whose message is the whole failure reason, with no HTTP status wrapped around it.
_CONNECTED_ACCOUNT_REFUSAL_CODES = frozenset(
    {
        "resave_required",
        "owner_unconfirmed",
        EMBER_TEST_RUN_UNSUPPORTED_CODE,
        "organize_failed",
        GMAIL_ORGANIZE_UNCERTAIN_ERROR_CODE,
        GMAIL_TRIGGER_EMAIL_UNAVAILABLE_ERROR_CODE,
    }
)


class _OutlookSenderRules:
    def __init__(self, access_token: str, skip_senders: list[str], skip_known_senders: bool) -> None:
        self.access_token = access_token
        self.skip_senders = skip_senders
        self.skip_known_senders = skip_known_senders
        self._addresses: asyncio.Task[set[str]] | None = None

    async def rule(self, client: httpx.AsyncClient, message: email.EmailMessage) -> str | None:
        if self.skip_senders and (not message.from_email or is_listed_sender(message, self.skip_senders)):
            return "keep_list" if message.from_email else KnownSender.no_address
        if not self.skip_known_senders:
            return None
        _, domain = email.outlook.sender_for_lookup(message)
        if domain and self._addresses is None:
            self._addresses = asyncio.create_task(
                email.outlook.mailbox_addresses(client, access_token=self.access_token)
            )
        try:
            return await email.outlook.known_sender(
                client,
                access_token=self.access_token,
                message=message,
                own_addresses=await self._addresses if self._addresses is not None else set(),
            )
        except email.OutlookAPIError as exc:
            # Graph can echo an address in its message.
            LOG.warning("Outlook sender check failed", status=exc.status, code=exc.code)
            raise


class EmailInboxBlock(Block):
    block_type: Literal[BlockType.EMAIL_INBOX] = BlockType.EMAIL_INBOX  # type: ignore

    email_client: Literal["gmail", "outlook"]
    credential_source: Literal["native", "nango"] = "native"
    connection_id: str | None = None
    credential_id: str | None = None
    message_id: str | None = None
    # Organize only the email whose trigger delivery started this run. The id comes from that delivery record.
    trigger_email: bool = False
    folder: str | None = None
    prompt: str | None = None
    sender: str | None = None
    subject: str | None = None
    newer_than_days: int | None = None
    max_results: int = 25
    include_body: bool = True
    download_attachments: bool = False
    # Applied to every matched email; never templated, so the run's capability can bind the exact change.
    organize_action: EmailOrganizeAction | None = None
    organize_label: str | None = None
    unread_only: bool = False
    skip_label: str | None = None
    received_since_run_start: bool = False
    received_after: str | None = None
    max_wait_seconds: int | None = None
    # Applied where the connected-account listing is made, so a known sender's email never gets an organize grant.
    skip_known_senders: bool = False
    # Addresses and domains. The listing reads the latest saved list, not the one the run started with.
    skip_senders: list[str] = Field(default=[], exclude_if=lambda senders: not senders)
    # With this label the step keeps each email's ID, verdict and short reason, without sender, subject or text.
    checked_label: str | None = Field(default=None, exclude_if=lambda label: label is None)
    parameters: list[PARAMETER_TYPE] = []

    TEMPLATABLE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"credential_id", "folder", "prompt", "sender", "subject", "message_id", "skip_label", "received_after"}
    )

    # Never refuses, so that a saved agent always opens. A save refuses a bad entry.
    @field_validator("skip_senders")
    @classmethod
    def _normal_skip_senders(cls, senders: list[str]) -> list[str]:
        return list(dict.fromkeys(normal_sender(sender) for sender in senders))

    def get_all_parameters(self, workflow_run_id: str) -> list[PARAMETER_TYPE]:
        return self.parameters

    def _render_templates(self, workflow_run_context: WorkflowRunContext) -> None:
        if self.credential_id:
            self.credential_id = self.render_templatable_field(
                "credential_id", self.credential_id, workflow_run_context
            )
        if self.message_id:
            self.message_id = self.render_templatable_field("message_id", self.message_id, workflow_run_context).strip()
        if self.folder:
            self.folder = self.render_templatable_field("folder", self.folder, workflow_run_context)
        if self.prompt:
            self.prompt = self.render_templatable_field("prompt", self.prompt, workflow_run_context)
        if self.sender:
            self.sender = self.render_templatable_field("sender", self.sender, workflow_run_context)
        if self.subject:
            self.subject = self.render_templatable_field("subject", self.subject, workflow_run_context)
        # An organize step's listing is checked against the saved block, so its filters stay literal.
        if self.organize_action is None:
            if self.skip_label:
                self.skip_label = self.render_templatable_field("skip_label", self.skip_label, workflow_run_context)
            if self.received_after:
                self.received_after = self.render_templatable_field(
                    "received_after", self.received_after, workflow_run_context
                )

    async def _failure(
        self,
        *,
        failure_reason: str,
        workflow_run_block_id: str,
        organization_id: str | None,
        output_parameter_value: dict[str, Any] | None = None,
        error_codes: list[str] | None = None,
    ) -> BlockResult:
        return await self.build_block_result(
            success=False,
            failure_reason=failure_reason,
            output_parameter_value=output_parameter_value,
            error_codes=error_codes,
            # Only an uncertain organize must stop the run; a refusal code is reported but keeps the block's setting.
            can_continue_after_failure=False
            if error_codes and GMAIL_ORGANIZE_UNCERTAIN_ERROR_CODE in error_codes
            else None,
            status=BlockStatus.failed,
            workflow_run_block_id=workflow_run_block_id,
            organization_id=organization_id,
        )

    async def _download_matched_attachments(
        self,
        messages: list[email.EmailMessage],
        *,
        access_token: str | None,
        organization_id: str,
        workflow_run_context: WorkflowRunContext,
        workflow_run_id: str,
        workflow_run_block_id: str,
    ) -> tuple[list[dict[str, Any]], list[FileInfo]]:
        failed = next((message for message in messages if message.attachment_list_error), None)
        if failed is not None:
            raise email.OutlookAPIError(
                status=502,
                code=failed.attachment_list_error,
                message="Could not list every attachment on a matched email",
            )
        email_outputs = [message.model_dump(mode="json") for message in messages]
        if not any(message.attachments for message in messages):
            return email_outputs, []

        run_download_id = resolve_run_download_id(skyvern_context.current(), fallback_run_id=workflow_run_id)
        download_dir = get_path_for_workflow_download_directory(run_download_id)
        # A retried run keeps earlier attempts' files; only this attempt's files count toward the caps.
        attempt_started_at = await get_download_retry_started_at(organization_id, run_download_id)
        existing_files = [
            path
            for path in download_dir.iterdir()
            if path.is_file()
            and not path.is_symlink()
            and not path.name.endswith(BROWSER_DOWNLOADING_SUFFIX)
            and is_file_from_retry_attempt(str(path), attempt_started_at)
        ]
        file_count = len(existing_files)
        run_size = sum(path.stat().st_size for path in existing_files)
        file_limit = settings.BROWSER_DOWNLOAD_MAX_FILE_SIZE_BYTES
        run_limit = settings.BROWSER_DOWNLOAD_MAX_RUN_SIZE_BYTES
        count_limit = settings.BROWSER_DOWNLOAD_MAX_FILES_PER_RUN
        loop_index = workflow_run_context.get_block_metadata(self.label).get("current_index")
        saved_names: set[str] = set()

        headers = email.outlook.IMMUTABLE_ID_HEADERS if self.email_client == "outlook" and self.trigger_email else None
        async with httpx.AsyncClient(timeout=20.0, headers=headers) as client:
            for message, email_output in zip(messages, email_outputs):
                attachment_outputs = email_output.get("attachments") or []
                for attachment, attachment_output in zip(message.attachments, attachment_outputs):
                    if attachment.is_inline:
                        attachment_output["download_error"] = "inline_attachment_skipped"
                        continue
                    if not attachment.attachment_id and attachment.embedded_data is None:
                        attachment_output["download_error"] = "missing_attachment_id"
                        continue
                    if attachment.size is not None and attachment.size < 0:
                        attachment_output["download_error"] = "invalid_size"
                        continue
                    if file_count >= count_limit:
                        attachment_output["download_error"] = "file_count_limit"
                        continue
                    if attachment.size is not None:
                        if attachment.size > file_limit:
                            attachment_output["download_error"] = "file_size_limit"
                            continue
                        if run_size + attachment.size > run_limit:
                            attachment_output["download_error"] = "run_size_limit"
                            continue

                    # None means the bytes are streamed from a connected account straight into the file below.
                    content: bytes | None = None
                    try:
                        if attachment.embedded_data is not None:
                            content = email.gmail.decode_attachment_data(
                                attachment.embedded_data, max_size_bytes=file_limit
                            )
                        elif self.email_client == "gmail" and self.organize_action is not None:
                            if not attachment.download_grant:
                                attachment_output["download_error"] = "missing_attachment_id"
                                continue
                        else:
                            content = await email.download_attachment(
                                email_client=self.email_client,
                                access_token=access_token or "",
                                message_id=message.id,
                                attachment_id=attachment.attachment_id or "",
                                max_size_bytes=file_limit,
                                client=client,
                            )
                    except (email.GmailAPIError, email.OutlookAPIError) as exc:
                        if exc.code == "reconnect_required":
                            safe_message = f"Reconnect the {self.email_client.title()} account to download attachments"
                            if isinstance(exc, email.GmailAPIError):
                                raise email.GmailAPIError(
                                    status=exc.status, code=exc.code, message=safe_message
                                ) from exc
                            raise email.OutlookAPIError(status=exc.status, code=exc.code, message=safe_message) from exc
                        attachment_output["download_error"] = (
                            "file_size_limit" if exc.code == "file_size_limit" else "download_failed"
                        )
                        continue

                    if content is not None and len(content) > file_limit:
                        attachment_output["download_error"] = "file_size_limit"
                        continue
                    if content is not None and run_size + len(content) > run_limit:
                        attachment_output["download_error"] = "run_size_limit"
                        continue
                    max_bytes = min(file_limit, run_limit - run_size)

                    # Split before sanitizing: its 200-character cap would otherwise cut off a long name's extension.
                    raw_stem, raw_extension = os.path.splitext(attachment.name)
                    stem = sanitize_filename(raw_stem, default="attachment")
                    extension = sanitize_filename(raw_extension, default="")
                    extension = f".{extension}" if extension else ""
                    if extension.lower() == BROWSER_DOWNLOADING_SUFFIX:
                        # The download subsystem treats this suffix as an in-progress browser download.
                        stem, extension = f"{stem}_{extension[1:]}", ""
                    # sanitize_filename bounds characters, but the filesystem limit (255) is in bytes.
                    extension = extension.encode()[:32].decode(errors="ignore")
                    stem = stem.encode()[: 200 - len(extension.encode())].decode(errors="ignore") or "attachment"
                    if isinstance(loop_index, int) and not isinstance(loop_index, bool):
                        stem = f"{stem}-{loop_index + 1:04d}"
                    suffix = 1
                    saved_path: Path | None = None
                    while True:
                        filename = f"{stem}{extension}" if suffix == 1 else f"{stem}-{suffix:04d}{extension}"
                        path = download_dir / filename
                        file_created = False
                        try:
                            with path.open("xb") as file:
                                file_created = True
                                if content is None:
                                    written = await app.AGENT_FUNCTION.download_gmail_attachment_for_run(
                                        organization_id=organization_id,
                                        workflow_run_id=workflow_run_id,
                                        workflow_run_block_id=workflow_run_block_id,
                                        connection_id=self.credential_id or "",
                                        hop_token=workflow_run_context.get_gmail_hop_token(self.label),
                                        message_id=message.id,
                                        attachment_id=attachment.attachment_id or "",
                                        download_grant=attachment.download_grant or "",
                                        max_bytes=max_bytes,
                                        destination=file,
                                    )
                                    if attachment.size is not None and written != attachment.size:
                                        raise email.GmailAPIError(
                                            status=502, code="download_failed", message="Incomplete attachment"
                                        )
                                else:
                                    file.write(content)
                                    written = len(content)
                            saved_path = path
                            break
                        except FileExistsError:
                            suffix += 1
                        except (OSError, email.GmailAPIError) as exc:
                            if not isinstance(exc, email.GmailAPIError):
                                attachment_output["download_error"] = "save_failed"
                            elif exc.code == "file_size_limit":
                                # ponytail: the stream stops at the tighter bound, so name the limit that set it.
                                attachment_output["download_error"] = (
                                    "file_size_limit" if max_bytes == file_limit else "run_size_limit"
                                )
                            else:
                                attachment_output["download_error"] = "download_failed"
                            if file_created:
                                try:
                                    path.unlink()
                                except FileNotFoundError:
                                    pass
                                except OSError:
                                    LOG.warning(
                                        "Failed to remove incomplete email attachment download",
                                        workflow_run_block_id=workflow_run_block_id,
                                    )
                            if isinstance(exc, email.GmailAPIError) and exc.code == "reconnect_required":
                                raise email.GmailAPIError(
                                    status=exc.status,
                                    code=exc.code,
                                    message="Reconnect the Gmail account to download attachments",
                                ) from exc
                            break
                        except BaseException:
                            # A cancelled run must not leave a partial file under a final name: run cleanup
                            # would persist it as a complete download.
                            if file_created:
                                try:
                                    path.unlink(missing_ok=True)
                                except OSError:
                                    LOG.warning(
                                        "Failed to remove incomplete email attachment download",
                                        workflow_run_block_id=workflow_run_block_id,
                                    )
                            raise
                    if saved_path is None:
                        continue
                    file_count += 1
                    run_size += written
                    saved_names.add(saved_path.name)
                    attachment_output["file_name"] = saved_path.name
                    attachment_output["file_path"] = str(saved_path)

        registered_files = (
            await register_workflow_downloads(
                organization_id=organization_id,
                run_download_id=run_download_id,
                workflow_run_id=workflow_run_id,
                workflow_run_block_id=workflow_run_block_id,
            )
            if saved_names
            else []
        )
        registered_by_name = {file.filename: file for file in registered_files if file.filename in saved_names}
        for email_output in email_outputs:
            for attachment_output in email_output.get("attachments") or []:
                file_info = registered_by_name.get(attachment_output.get("file_name"))
                if file_info:
                    attachment_output["url"] = file_info.url
        block_files = [file for file in registered_files if file.filename in saved_names]
        return email_outputs, block_files

    async def _latest_skip_senders(self, context: WorkflowRunContext, organization_id: str) -> list[str]:
        workflow = await app.DATABASE.workflows.get_workflow_by_permanent_id(
            context.workflow_permanent_id, organization_id=organization_id
        )
        if workflow is not None:
            saved = [
                block for block in get_all_blocks(workflow.workflow_definition.blocks) if block.label == self.label
            ]
            for block in runnable_blocks(saved):
                if isinstance(block, EmailInboxBlock) and block.credential_id == self.credential_id:
                    return block.skip_senders
        return self.skip_senders

    async def execute(
        self,
        workflow_run_id: str,
        workflow_run_block_id: str,
        organization_id: str | None = None,
        browser_session_id: str | None = None,
        **kwargs: Any,
    ) -> BlockResult:
        workflow_run_context = self.get_workflow_run_context(workflow_run_id)

        if self.credential_source == "nango":
            return await self._failure(
                failure_reason=CONNECT_ACCOUNT_DIRECTLY,
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
            )

        reads_by_id = bool(self.message_id)
        try:
            self._render_templates(workflow_run_context)
        except Exception as e:
            return await self._template_format_failure_result(
                e,
                render_failure_reason(
                    "Failed to format jinja template:", e, self.secret_redactor(workflow_run_context)
                ),
                workflow_run_context,
                workflow_run_id,
                workflow_run_block_id,
                organization_id,
            )

        if self.email_client not in {"gmail", "outlook"}:
            return await self._failure(
                failure_reason=f"Unsupported email_client: {self.email_client}",
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
            )
        if reads_by_id and self.email_client != "gmail":
            return await self._failure(
                failure_reason="Fetching by message ID requires a native Gmail connection",
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
            )
        if reads_by_id and not self.message_id:
            return await self._failure(
                failure_reason=_EMPTY_MESSAGE_ID_REASON,
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
            )
        if self.organize_action is not None and self.message_id:
            return await self._failure(
                failure_reason=ORGANIZE_MESSAGE_ID_REASON,
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
            )
        outlook_organize = self.email_client == "outlook" and self.organize_action is not None
        if outlook_organize and self.checked_label is not None:
            return await self._failure(
                failure_reason="Checked labels require Gmail.",
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
            )
        if self.trigger_email and self.organize_action is None:
            return await self._failure(
                failure_reason="trigger_email is only used with organize_action",
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
            )
        received_after = parse_received_after(self.received_after) if self.received_after else None
        if self.received_after and received_after is None:
            return await self._failure(
                failure_reason=RECEIVED_AFTER_UNPARSEABLE_REASON,
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
            )
        if not self.credential_id:
            return await self._failure(
                failure_reason="credential_id is required",
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
            )

        effective_org_id = organization_id or workflow_run_context.organization_id
        if not effective_org_id:
            return await self._failure(
                failure_reason="organization_id is required to load email credentials",
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
            )

        access_token: str | None = None
        gmail_organize = self.email_client == "gmail" and self.organize_action is not None
        folder_used = None if self.message_id else self.folder or ("INBOX" if self.email_client == "gmail" else "inbox")
        if self.received_since_run_start:
            run = await app.DATABASE.workflow_runs.get_workflow_run(workflow_run_id, organization_id=effective_org_id)
            if run is None:
                return await self._failure(
                    failure_reason="Could not read when this run started, so no email was read.",
                    workflow_run_block_id=workflow_run_block_id,
                    organization_id=organization_id,
                )
            run_start = run.started_at or run.created_at
            run_start = run_start.replace(tzinfo=UTC) if run_start.tzinfo is None else run_start.astimezone(UTC)
            received_after = max(filter(None, (received_after, run_start)))
        criteria = self.prompt.strip() if self.prompt else ""

        delivery = None
        own_folder = None
        rules = None
        if outlook_organize:
            assert self.credential_id is not None
            # No account gives a run the email that a trigger delivered, so a missing one is the cause it reports.
            if self.trigger_email:
                delivery = await app.AGENT_FUNCTION.outlook_trigger_email(
                    effective_org_id, workflow_run_id, self.credential_id
                )
                if delivery is None:
                    return await self._failure(
                        failure_reason=_TRIGGER_EMAIL_UNAVAILABLE_REASON.format(provider="Outlook"),
                        error_codes=[OUTLOOK_TRIGGER_EMAIL_UNAVAILABLE_ERROR_CODE],
                        workflow_run_block_id=workflow_run_block_id,
                        organization_id=organization_id,
                    )
                # The editor shows the folder only on a move. The other actions save a default that nobody chose.
                own_folder = (self.folder or None) if self.organize_action == EmailOrganizeAction.MOVE else None
                folder_used = own_folder or delivery.folder_id
            try:
                access_token = await app.AGENT_FUNCTION.get_microsoft_credentials(
                    organization_id=effective_org_id,
                    credential_id=self.credential_id,
                    required_scopes=["Mail.ReadWrite"],
                    scope_profile="outlook_mail",
                    force_refresh=True,
                    workflow_run_id=workflow_run_id,
                )
            except microsoft_oauth_service.MicrosoftSendRunRefused as exc:
                return await self._failure(
                    failure_reason=str(exc),
                    workflow_run_block_id=workflow_run_block_id,
                    organization_id=organization_id,
                )
            if not access_token:
                return await self._failure(
                    failure_reason="Reconnect the Outlook account and allow Skyvern to organize email. On Integrations, "
                    "choose Enable email organization on this account. "
                    "Nothing was changed.",
                    workflow_run_block_id=workflow_run_block_id,
                    organization_id=organization_id,
                )
            skip_senders = await self._latest_skip_senders(workflow_run_context, effective_org_id)
            if skip_senders or self.skip_known_senders:
                rules = _OutlookSenderRules(access_token, skip_senders, self.skip_known_senders)
            if delivery is not None and delivery.counts_only:
                return await self._organize_for_filter(
                    access_token=access_token,
                    rules=rules,
                    message_id=delivery.message_id,
                    criteria=criteria,
                    folder=folder_used or "inbox",
                    workflow_run_context=workflow_run_context,
                    workflow_run_id=workflow_run_id,
                    workflow_run_block_id=workflow_run_block_id,
                    organization_id=organization_id,
                    effective_org_id=effective_org_id,
                )

        async def _check(
            limit: int = self.max_results,
            excluded: Collection[str] | None = None,
            outlook_client: "httpx.AsyncClient | None" = None,
        ) -> list[email.EmailMessage] | BlockResult:
            nonlocal access_token
            if gmail_organize:
                hop_connection_id = self.credential_id
                if not hop_connection_id or any(marker in hop_connection_id for marker in ("{{", "{%", "{#")):
                    raise email.GmailAPIError(
                        status=404, code="integration_unavailable", message="Gmail integration unavailable"
                    )
                assert folder_used is not None
                if not workflow_run_context.get_gmail_hop_token(self.label):
                    refusal = workflow_run_context.get_gmail_hop_refusal(self.label)
                    if refusal is None and not await app.AGENT_FUNCTION.google_gmail_organize_available():
                        refusal = GmailHopRefusal.organize_unavailable
                    if refusal == GmailHopRefusal.organize_scope_required:
                        raise email.GmailAPIError(
                            status=403,
                            code="organize_failed",
                            message="Reconnect this Gmail account and allow email organization on Integrations. "
                            "Nothing was changed.",
                        )
                    if refusal == GmailHopRefusal.organize_unavailable:
                        raise email.GmailAPIError(
                            status=403,
                            code="organize_failed",
                            message="Gmail organize is not available in this deployment. Nothing was changed.",
                        )
                    if refusal == GmailHopRefusal.trigger_email_unavailable:
                        raise email.GmailAPIError(
                            status=403,
                            code=GMAIL_TRIGGER_EMAIL_UNAVAILABLE_ERROR_CODE,
                            message=_TRIGGER_EMAIL_UNAVAILABLE_REASON.format(provider="Gmail"),
                        )
                    if refusal == GmailHopRefusal.resave_required:
                        raise email.GmailAPIError(
                            status=403, code="resave_required", message=CONNECTED_ACCOUNT_RESAVE_REASON
                        )
                    if refusal == GmailHopRefusal.owner_unconfirmed:
                        raise email.GmailAPIError(
                            status=403, code="owner_unconfirmed", message=CONNECTED_ACCOUNT_OWNER_UNCONFIRMED_REASON
                        )
                    if refusal in (GmailHopRefusal.run_not_supported, GmailHopRefusal.account_unavailable):
                        raise email.GmailAPIError(
                            status=403,
                            code="organize_failed",
                            message=await google_oauth_service.describe_credential_failure(
                                effective_org_id,
                                hop_connection_id,
                                visible_reason=_CONNECTED_ACCOUNT_UNAVAILABLE_REASON,
                            )
                            + " Nothing was changed.",
                        )
                    if refusal == GmailHopRefusal.ember_test_run:
                        raise email.GmailAPIError(
                            status=403,
                            code=EMBER_TEST_RUN_UNSUPPORTED_CODE,
                            message=CONNECTED_ACCOUNT_EMBER_TEST_RUN_REASON.format(provider="Gmail"),
                        )
                    raise email.GmailAPIError(
                        status=404, code="integration_unavailable", message="Gmail integration unavailable"
                    )
                data = await app.AGENT_FUNCTION.execute_gmail_inbox_for_run(
                    organization_id=effective_org_id,
                    workflow_run_id=workflow_run_id,
                    workflow_run_block_id=workflow_run_block_id,
                    connection_id=hop_connection_id,
                    hop_token=workflow_run_context.get_gmail_hop_token(self.label),
                    folder=folder_used,
                    sender=self.sender,
                    subject=self.subject,
                    newer_than_days=max(1, self.newer_than_days) if self.newer_than_days is not None else None,
                    max_results=_emails_per_read(self.max_results),
                    include_body=self.include_body,
                    include_attachments=self.download_attachments,
                    unread_only=self.unread_only,
                    skip_label=self.skip_label,
                    received_since_run_start=self.received_since_run_start,
                    received_after=self.received_after,
                    skip_known_senders=self.skip_known_senders,
                    checked_label=self.checked_label,
                    exclude_message_ids=list(seen)[-_MAX_EXCLUDED_MESSAGE_IDS:],
                    **({"has_skip_senders": True} if self.skip_senders else {}),
                )
                try:
                    candidates = [email.EmailMessage.model_validate(item) for item in data]
                except Exception:  # noqa: BLE001 - validation errors may contain message content.
                    raise email.GmailAPIError(
                        status=502, code="provider_unavailable", message="Gmail read unavailable"
                    ) from None
            else:
                assert self.credential_id is not None
                if self.email_client == "gmail":
                    creds = await app.AGENT_FUNCTION.get_google_workspace_credentials(
                        organization_id=effective_org_id,
                        credential_id=self.credential_id,
                        required_scopes=list(google_oauth_service.GOOGLE_GMAIL_SCOPES),
                    )
                    access_token = creds.token if creds else None
                elif not outlook_organize:
                    access_token = await app.AGENT_FUNCTION.get_microsoft_credentials(
                        organization_id=effective_org_id,
                        credential_id=self.credential_id,
                        required_scopes=["Mail.Read"],
                    )
                if not access_token and is_retired_account_id(self.credential_id):
                    return await self._failure(
                        failure_reason=CONNECT_ACCOUNT_DIRECTLY,
                        workflow_run_block_id=workflow_run_block_id,
                        organization_id=organization_id,
                    )
                if not access_token:
                    return await self._failure(
                        failure_reason=(
                            await google_oauth_service.describe_credential_failure(effective_org_id, self.credential_id)
                            if self.email_client == "gmail"
                            else await microsoft_oauth_service.describe_credential_failure(
                                effective_org_id, self.credential_id
                            )
                        ),
                        workflow_run_block_id=workflow_run_block_id,
                        organization_id=organization_id,
                    )
                if delivery is not None:
                    message = await email.outlook.get_message(
                        access_token=access_token,
                        message_id=delivery.message_id,
                        source_folder=own_folder,
                        source_folder_id=delivery.folder_id
                        if self.organize_action in (EmailOrganizeAction.MOVE, EmailOrganizeAction.ARCHIVE)
                        else None,
                        include_body=self.include_body,
                        include_attachments=self.download_attachments,
                        client=outlook_client,
                    )
                    return [message] if message is not None else []
                if self.message_id:
                    async with httpx.AsyncClient() as client:
                        raw = await get_json(
                            client,
                            f"{GMAIL_API_BASE}/users/me/messages/{quote(self.message_id, safe='')}",
                            access_token=access_token,
                            params={"format": "full" if self.include_body or self.download_attachments else "metadata"},
                        )
                    message = _message_from_gmail(raw, self.include_body, include_attachments=self.download_attachments)
                    if message is None:
                        raise email.GmailAPIError(status=502, code=None, message="Invalid Gmail response")
                    candidates = [message]
                else:
                    assert folder_used is not None
                    candidates = await email.list_folder_messages(
                        email_client=self.email_client,
                        access_token=access_token,
                        folder=folder_used,
                        sender=self.sender,
                        subject=self.subject,
                        newer_than_days=self.newer_than_days,
                        unread_only=self.unread_only,
                        skip_label=self.skip_label,
                        received_after=received_after,
                        max_results=limit,
                        include_body=self.include_body,
                        include_attachments=self.download_attachments,
                        exclude_ids=seen if excluded is None else excluded,
                        client=outlook_client,
                    )
            return candidates

        # Emails a check already judged are left out of later listings, so they cannot keep an older match out of
        # the newest max_results. A dict keeps the order they were seen in.
        seen: dict[str, None] = {}
        skipped: dict[str, email.EmailMessage] = {}
        left_alone_count = 0

        async def _check_senders(rules: _OutlookSenderRules) -> list[email.EmailMessage] | BlockResult:
            nonlocal left_alone_count
            limit = _emails_per_read(self.max_results)
            excluded = set(seen)
            candidates: list[email.EmailMessage] = []
            headers = email.outlook.IMMUTABLE_ID_HEADERS if self.trigger_email else None
            async with email.outlook.mailbox_client(headers=headers) as client:
                while len(candidates) < limit:
                    listed = await _check(limit - len(candidates), excluded, client)
                    if isinstance(listed, BlockResult):
                        return listed
                    batch = []
                    for message in listed:
                        if message.id not in excluded:
                            excluded.add(message.id)
                            batch.append(message)
                    if not batch:
                        break
                    answers = await run_side_by_side(partial(rules.rule, client), batch, at_once=2)
                    for message, rule in zip(batch, answers, strict=True):
                        if rule:
                            seen[message.id] = None
                            left_alone_count += 1
                        else:
                            candidates.append(message)
                    if self.trigger_email:
                        break
            return candidates

        if self.email_client == "gmail" and self.checked_label:
            return await self._organize_unchecked(
                _check,
                seen,
                criteria=criteria,
                folder=folder_used or "INBOX",
                workflow_run_context=workflow_run_context,
                workflow_run_id=workflow_run_id,
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
                effective_org_id=effective_org_id,
            )
        deadline = time.monotonic() + self.max_wait_seconds if self.max_wait_seconds else None
        while True:
            try:
                checked = await _check_senders(rules) if rules is not None else await _check()
            except email.GmailAPIError as e:
                return await self._api_failure(
                    provider="Gmail",
                    exc=e,
                    workflow_run_context=workflow_run_context,
                    workflow_run_id=workflow_run_id,
                    workflow_run_block_id=workflow_run_block_id,
                    organization_id=organization_id,
                )
            except email.OutlookAPIError as e:
                return await self._api_failure(
                    provider="Outlook",
                    exc=e,
                    workflow_run_context=workflow_run_context,
                    workflow_run_id=workflow_run_id,
                    workflow_run_block_id=workflow_run_block_id,
                    organization_id=organization_id,
                )
            if isinstance(checked, BlockResult):
                return checked
            # A Gmail message too large to read in full is left out, but named in the output so the skip is visible;
            # the id stays out of logs.
            candidate_count = len(checked) + (len(seen) if rules is not None else 0)
            skipped |= {c.id: c for c in checked if c.attachment_list_error == "message_too_large"}
            candidates = [c for c in checked if c.attachment_list_error != "message_too_large" and c.id not in seen]
            seen.update(dict.fromkeys(c.id for c in checked))
            matched = (
                await email.match_emails(criteria=criteria, emails=candidates, organization_id=effective_org_id)
                if criteria
                else candidates
            )
            if matched or deadline is None:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return await self._failure(
                    failure_reason=f"No matching email arrived within {self.max_wait_seconds} seconds.",
                    workflow_run_block_id=workflow_run_block_id,
                    organization_id=organization_id,
                )
            await asyncio.sleep(min(_WAIT_CHECK_INTERVAL_SECONDS, remaining))
            run = await app.DATABASE.workflow_runs.get_workflow_run(workflow_run_id, organization_id=effective_org_id)
            if run is None or run.status != WorkflowRunStatus.running:
                return await self._failure(
                    failure_reason="The run ended while waiting for email.",
                    workflow_run_block_id=workflow_run_block_id,
                    organization_id=organization_id,
                )
        if skipped:
            LOG.warning(
                "Skipped Gmail messages over the read size limit",
                workflow_run_block_id=workflow_run_block_id,
                skipped_count=len(skipped),
            )
        emails = [message.model_dump(mode="json") for message in matched]
        downloaded_files: list[FileInfo] = []
        if self.download_attachments:
            assert access_token is not None or gmail_organize
            try:
                emails, downloaded_files = await self._download_matched_attachments(
                    matched,
                    access_token=access_token,
                    organization_id=effective_org_id,
                    workflow_run_context=workflow_run_context,
                    workflow_run_id=workflow_run_id,
                    workflow_run_block_id=workflow_run_block_id,
                )
            except email.GmailAPIError as e:
                return await self._api_failure(
                    provider="Gmail",
                    exc=e,
                    workflow_run_context=workflow_run_context,
                    workflow_run_id=workflow_run_id,
                    workflow_run_block_id=workflow_run_block_id,
                    organization_id=organization_id,
                )
            except email.OutlookAPIError as e:
                return await self._api_failure(
                    provider="Outlook",
                    exc=e,
                    workflow_run_context=workflow_run_context,
                    workflow_run_id=workflow_run_id,
                    workflow_run_block_id=workflow_run_block_id,
                    organization_id=organization_id,
                )
        if self.email_client == "outlook" and self.organize_action is not None and matched:
            assert access_token is not None and folder_used is not None
            try:
                message_ids = await email.outlook.organize_messages(
                    access_token=access_token,
                    messages=matched,
                    action=self.organize_action,
                    label=self.organize_label,
                    folder=folder_used,
                    immutable_ids=self.trigger_email,
                )
            except email.OutlookAPIError as e:
                return await self._api_failure(
                    provider="Outlook",
                    exc=e,
                    workflow_run_context=workflow_run_context,
                    workflow_run_id=workflow_run_id,
                    workflow_run_block_id=workflow_run_block_id,
                    organization_id=organization_id,
                    counts={"organized_count": e.organized_count},
                )
            for email_output, message_id in zip(emails, message_ids, strict=True):
                email_output["id"] = message_id
        elif self.organize_action is not None and matched:
            assert folder_used is not None
            try:
                await app.AGENT_FUNCTION.organize_gmail_for_run(
                    organization_id=effective_org_id,
                    workflow_run_id=workflow_run_id,
                    workflow_run_block_id=workflow_run_block_id,
                    connection_id=self.credential_id,
                    hop_token=workflow_run_context.get_gmail_hop_token(self.label),
                    action=self.organize_action,
                    label=self.organize_label,
                    folder=folder_used,
                    message_ids=[message.id for message in matched],
                    grants=[message.organize_grant or "" for message in matched],
                )
            except email.GmailAPIError as e:
                return await self._api_failure(
                    provider="Gmail",
                    exc=e,
                    workflow_run_context=workflow_run_context,
                    workflow_run_id=workflow_run_id,
                    workflow_run_block_id=workflow_run_block_id,
                    organization_id=organization_id,
                )
        output_data: dict[str, Any] = {
            "email_client": self.email_client,
            "folder": folder_used if delivery is None else own_folder,
            "candidate_count": candidate_count,
            "matched_count": len(matched),
            "emails": emails,
        }
        if self.organize_action is not None:
            output_data["organize_action"] = self.organize_action.value
            output_data["organized_count"] = len(matched)
        if rules is not None:
            output_data["left_alone_count"] = left_alone_count
        if skipped:
            output_data["skipped_messages"] = [{"id": c_id, "reason": "message_too_large"} for c_id in skipped]
        if self.download_attachments:
            output_data["downloaded_files"] = [file.model_dump() for file in downloaded_files]
            output_data["downloaded_file_urls"] = [file.url for file in downloaded_files]
        await self.record_output_parameter_value(workflow_run_context, workflow_run_id, output_data)
        return await self.build_block_result(
            success=True,
            failure_reason=None,
            output_parameter_value=output_data,
            status=BlockStatus.completed,
            workflow_run_block_id=workflow_run_block_id,
            organization_id=organization_id,
        )

    async def _organize_for_filter(
        self,
        *,
        access_token: str,
        rules: _OutlookSenderRules | None,
        message_id: str,
        criteria: str,
        folder: str,
        workflow_run_context: WorkflowRunContext,
        workflow_run_id: str,
        workflow_run_block_id: str,
        organization_id: str | None,
        effective_org_id: str,
    ) -> BlockResult:
        counts = {
            "candidate_count": 0,
            "matched_count": 0,
            "judged_count": 0,
            "left_alone_count": 0,
            "undecided_count": 0,
            "organized_count": 0,
        }
        decisions: list[dict[str, str | bool | None]] = []

        async def still_in_folder() -> email.EmailMessage | None:
            return await email.outlook.get_message(
                access_token=access_token,
                message_id=message_id,
                source_folder=folder,
                include_body=False,
                include_attachments=False,
            )

        try:
            async with email.outlook.mailbox_client(headers=email.outlook.IMMUTABLE_ID_HEADERS) as client:
                message = await email.outlook.get_message(
                    access_token=access_token,
                    message_id=message_id,
                    source_folder=folder,
                    include_body=True,
                    include_attachments=False,
                    client=client,
                )
                counts["candidate_count"] = int(message is not None)
                rule = await rules.rule(client, message) if rules is not None and message is not None else None
            if message is not None and rule:
                counts["left_alone_count"] = 1
                decisions.append({"id": message.id, "matched": False, "reason": None, "rule": rule})
            elif message is not None:
                llm_key = await app.AGENT_FUNCTION.get_email_judge_llm_key(
                    organization_id=effective_org_id,
                    workflow_permanent_id=workflow_run_context.workflow_permanent_id,
                    credential_id=self.credential_id,
                    checked_label=self.checked_label,
                )
                try:
                    verdict = await email.judge_email(
                        criteria=criteria,
                        email=message,
                        organization_id=effective_org_id,
                        with_reason=True,
                        llm_key=llm_key,
                    )
                except (BaseLLMError, SkyvernContextWindowExceededError):
                    verdict = None
                counts["undecided_count"] = int(verdict is None)
                counts["judged_count"] = int(verdict is not None)
                if verdict is not None and verdict.matches:
                    counts["matched_count"] = 1
                    current = await still_in_folder()
                    if current is not None:
                        assert self.organize_action is not None
                        try:
                            await email.outlook.organize_messages(
                                access_token=access_token,
                                messages=[current],
                                action=self.organize_action,
                                label=self.organize_label,
                                folder=folder,
                                immutable_ids=True,
                            )
                        except email.OutlookAPIError as exc:
                            if exc.code != GMAIL_ORGANIZE_UNCERTAIN_ERROR_CODE:
                                raise
                            # Without a clear answer from Outlook, the email moved if it left the folder.
                            try:
                                moved = await still_in_folder() is None
                            except Exception:  # noqa: BLE001 - whatever fails here, the error of the move counts.
                                moved = False
                            if not moved:
                                # Outlook can still finish the move, so the lists go by the folder that the email is in.
                                decisions.append(
                                    {
                                        "id": message.id,
                                        "matched": True,
                                        "reason": verdict.reason,
                                        "rule": None,
                                        "unconfirmed": True,
                                    }
                                )
                                raise
                        counts["organized_count"] = 1
                # The page and the summary show a match as an email that left the inbox.
                if verdict is not None and (counts["organized_count"] or not verdict.matches):
                    decisions.append(
                        {"id": message.id, "matched": verdict.matches, "reason": verdict.reason, "rule": None}
                    )
        except email.OutlookAPIError as exc:
            counts["organized_count"] = exc.organized_count
            # Graph can echo message details in an error. Only local error codes are safe to record.
            safe_codes = ("reconnect_required", "organize_failed", GMAIL_ORGANIZE_UNCERTAIN_ERROR_CODE)
            return await self._api_failure(
                provider="Outlook",
                exc=email.OutlookAPIError(
                    status=exc.status,
                    code=exc.code if exc.code in safe_codes else None,
                    message=f"Outlook request failed (HTTP {exc.status}).",
                ),
                workflow_run_context=workflow_run_context,
                workflow_run_id=workflow_run_id,
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
                counts=counts,
                decisions=decisions,
            )

        output_data: dict[str, Any] = {"emails": decisions, **counts}
        await self.record_output_parameter_value(workflow_run_context, workflow_run_id, output_data)
        if counts["undecided_count"]:
            return await self._failure(
                failure_reason="The AI model did not answer, so the email stayed in the inbox.",
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
                output_parameter_value=output_data,
            )
        return await self.build_block_result(
            success=True,
            failure_reason=None,
            output_parameter_value=output_data,
            status=BlockStatus.completed,
            workflow_run_block_id=workflow_run_block_id,
            organization_id=organization_id,
        )

    async def _organize_unchecked(
        self,
        check: Callable[[], Awaitable[list[email.EmailMessage] | BlockResult]],
        seen: dict[str, None],
        *,
        criteria: str,
        folder: str,
        workflow_run_context: WorkflowRunContext,
        workflow_run_id: str,
        workflow_run_block_id: str,
        organization_id: str | None,
        effective_org_id: str,
    ) -> BlockResult:
        """Judge the emails without the checked label, and label each batch before the next one is read."""

        semaphore = asyncio.Semaphore(_CONCURRENT_MATCHES)
        decisions: list[dict[str, str | bool | None]] = []
        llm_key = await app.AGENT_FUNCTION.get_email_judge_llm_key(
            organization_id=effective_org_id,
            workflow_permanent_id=workflow_run_context.workflow_permanent_id,
            credential_id=self.credential_id,
            checked_label=self.checked_label,
        )

        async def judge(candidate: email.EmailMessage) -> email.EmailMatchResult | None:
            async with semaphore:
                try:
                    return await email.judge_email(
                        criteria=criteria,
                        email=candidate,
                        organization_id=effective_org_id,
                        with_reason=True,
                        llm_key=llm_key,
                    )
                except (BaseLLMError, SkyvernContextWindowExceededError):
                    return None

        async def change(
            messages: list[email.EmailMessage], verdicts: dict[str, email.EmailMatchResult], *, checked_only: bool
        ) -> None:
            if not messages:
                return
            assert self.credential_id is not None and self.organize_action is not None
            await app.AGENT_FUNCTION.organize_gmail_for_run(
                organization_id=effective_org_id,
                workflow_run_id=workflow_run_id,
                workflow_run_block_id=workflow_run_block_id,
                connection_id=self.credential_id,
                hop_token=workflow_run_context.get_gmail_hop_token(self.label),
                action=self.organize_action,
                label=self.organize_label,
                folder=folder,
                message_ids=[message.id for message in messages],
                grants=[
                    (message.check_grant if checked_only else message.organize_grant) or "" for message in messages
                ],
                **({"checked_only": True} if checked_only else {}),
            )
            for message in messages:
                verdict = verdicts.get(message.id)
                decisions.append(
                    {
                        "id": message.id,
                        "matched": not checked_only,
                        "reason": verdict.reason if verdict else None,
                        "rule": None if verdict else message.keep_rule or "known_sender",
                    }
                )

        counts = {"judged_count": 0, "left_alone_count": 0, "undecided_count": 0, "organized_count": 0}
        model_down = False
        try:
            while len(seen) < _MAX_CHECKED_EMAILS_PER_RUN and not model_down:
                listed = await check()
                if isinstance(listed, BlockResult):
                    return listed
                remaining = _MAX_CHECKED_EMAILS_PER_RUN - len(seen)
                batch = [message for message in listed if message.id not in seen][:remaining]
                if not batch:
                    break
                seen.update(dict.fromkeys(message.id for message in batch))
                candidates = [message for message in batch if message.organize_grant]
                answers = await asyncio.gather(*(judge(message) for message in candidates))
                verdicts = {m.id: answer for m, answer in zip(candidates, answers) if answer is not None}
                undecided = len(candidates) - len(verdicts)
                counts["judged_count"] += len(verdicts)
                counts["undecided_count"] += undecided
                matched = [m for m in candidates if m.id in verdicts and verdicts[m.id].matches]
                await change(matched, verdicts, checked_only=False)
                counts["organized_count"] += len(matched)
                # No verdict leaves no label, so the next run looks at that email again.
                kept = [m for m in batch if not m.organize_grant or (m.id in verdicts and not verdicts[m.id].matches)]
                await change(kept, verdicts, checked_only=True)
                counts["left_alone_count"] += len(batch) - len(candidates)
                model_down = bool(candidates) and undecided == len(candidates)
                # A read that returned fewer emails than it asked for has listed all of them, so another read
                # would find nothing.
                if len(listed) < _emails_per_read(self.max_results):
                    break
        except email.GmailAPIError as e:
            return await self._api_failure(
                provider="Gmail",
                exc=e,
                workflow_run_context=workflow_run_context,
                workflow_run_id=workflow_run_id,
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
                counts=counts,
                decisions=decisions or None,
            )

        output_data: dict[str, Any] = {
            "email_client": self.email_client,
            "folder": folder,
            "candidate_count": len(seen),
            "matched_count": counts["organized_count"],
            "emails": decisions,
            "organize_action": self.organize_action.value if self.organize_action else None,
            **counts,
        }
        await self.record_output_parameter_value(workflow_run_context, workflow_run_id, output_data)
        if model_down:
            return await self._failure(
                failure_reason="The AI model did not answer, so some emails were not judged. They stay where they are, "
                "and the next run judges them.",
                workflow_run_block_id=workflow_run_block_id,
                organization_id=organization_id,
                output_parameter_value=output_data,
            )
        return await self.build_block_result(
            success=True,
            failure_reason=None,
            output_parameter_value=output_data,
            status=BlockStatus.completed,
            workflow_run_block_id=workflow_run_block_id,
            organization_id=organization_id,
        )

    async def _api_failure(
        self,
        *,
        provider: str,
        exc: email.GmailAPIError | email.OutlookAPIError,
        workflow_run_context: WorkflowRunContext,
        workflow_run_id: str,
        workflow_run_block_id: str,
        organization_id: str | None,
        counts: dict[str, int] | None = None,
        decisions: list[dict[str, str | bool | None]] | None = None,
    ) -> BlockResult:
        error_data: dict[str, Any] = {
            "status_code": exc.status,
            "code": exc.code,
            "error": exc.message,
            **(counts or {}),
        }
        if decisions is not None:
            error_data["emails"] = decisions
        await self.record_output_parameter_value(workflow_run_context, workflow_run_id, error_data)
        if isinstance(exc, email.OutlookAPIError) and self.organize_action is not None and exc.status in (401, 403):
            failure_reason = (
                "Reconnect the Outlook account and allow Skyvern to organize email. "
                "On Integrations, choose Enable email organization."
            )
        elif isinstance(exc, email.OutlookAPIError) and counts is not None:
            failure_reason = f"Could not organize Outlook email. {exc.message}"
        elif exc.code == "reconnect_required":
            failure_reason = f"Reconnect the {provider} account: {exc.message}"
        elif exc.code in _CONNECTED_ACCOUNT_REFUSAL_CODES:
            failure_reason = exc.message
        else:
            failure_reason = f"{provider} email fetch failed (HTTP {exc.status}): {exc.message}"
        if counts and (organized := counts["organized_count"]):
            failure_reason += f" Before that, this run organized {organized} email{'s' if organized != 1 else ''}."
        return await self._failure(
            failure_reason=failure_reason,
            workflow_run_block_id=workflow_run_block_id,
            organization_id=organization_id,
            output_parameter_value=error_data,
            error_codes=[exc.code]
            if exc.code
            and exc.code
            in (
                GMAIL_ORGANIZE_UNCERTAIN_ERROR_CODE,
                EMBER_TEST_RUN_UNSUPPORTED_CODE,
                GMAIL_TRIGGER_EMAIL_UNAVAILABLE_ERROR_CODE,
            )
            else None,
        )
