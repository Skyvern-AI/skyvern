import re
from collections.abc import Collection
from datetime import datetime

import httpx
import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from skyvern.forge import app
from skyvern.forge.prompts import prompt_engine
from skyvern.forge.sdk.api.llm.api_handler_factory import LLMAPIHandlerFactory, get_org_aware_secondary_llm_api_handler
from skyvern.forge.sdk.api.llm.config_registry import LLMConfigRegistry
from skyvern.forge.sdk.core import skyvern_context
from skyvern.services.email import gmail, outlook
from skyvern.services.email.types import EmailMessage

LOG = structlog.get_logger()

MATCH_BODY_LIMIT = 4000


class EmailMatchResult(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    reasoning: str
    matches: bool
    reason: str | None = Field(default=None, repr=False)

    @field_validator("reason", mode="before")
    @classmethod
    def clean_reason(cls, value: object) -> str | None:
        if not isinstance(value, str) or "@" in value or re.search(r"://|\bwww\.|\b[\w-]+\.[a-z]{2,}\b", value, re.I):
            return None
        reason = " ".join(value.split()[:4])[:40].rstrip()
        return reason if reason and reason.isprintable() else None


async def list_folder_messages(
    *,
    email_client: str,
    access_token: str,
    folder: str,
    sender: str | None,
    subject: str | None,
    newer_than_days: int | None,
    max_results: int,
    include_body: bool,
    include_attachments: bool = False,
    unread_only: bool = False,
    skip_label: str | None = None,
    received_after: datetime | None = None,
    exclude_ids: Collection[str] = (),
    client: httpx.AsyncClient | None = None,
) -> list[EmailMessage]:
    if email_client == "gmail":
        return await gmail.list_folder_messages(
            access_token=access_token,
            label=folder,
            sender=sender,
            subject=subject,
            newer_than_days=newer_than_days,
            unread_only=unread_only,
            skip_label=skip_label,
            received_after=received_after,
            max_results=max_results,
            include_body=include_body,
            include_attachments=include_attachments,
            exclude_ids=exclude_ids,
            client=client,
        )
    if email_client == "outlook":
        return await outlook.list_folder_messages(
            access_token=access_token,
            folder=folder,
            sender=sender,
            subject=subject,
            newer_than_days=newer_than_days,
            unread_only=unread_only,
            skip_label=skip_label,
            received_after=received_after,
            max_results=max_results,
            include_body=include_body,
            include_attachments=include_attachments,
            exclude_ids=exclude_ids,
            client=client,
        )
    raise ValueError(f"Unsupported email_client: {email_client}")


async def download_attachment(
    *,
    email_client: str,
    access_token: str,
    message_id: str,
    attachment_id: str,
    max_size_bytes: int,
    client: httpx.AsyncClient | None = None,
) -> bytes:
    if email_client == "gmail":
        return await gmail.download_attachment(
            access_token=access_token,
            message_id=message_id,
            attachment_id=attachment_id,
            max_size_bytes=max_size_bytes,
            client=client,
        )
    if email_client == "outlook":
        return await outlook.download_attachment(
            access_token=access_token,
            message_id=message_id,
            attachment_id=attachment_id,
            max_size_bytes=max_size_bytes,
            client=client,
        )
    raise ValueError(f"Unsupported email_client: {email_client}")


async def judge_email(
    *, criteria: str, email: EmailMessage, organization_id: str, with_reason: bool = False, llm_key: str | None = None
) -> EmailMatchResult | None:
    body = email.body_text or email.body_html or ""
    prompt = prompt_engine.load_prompt(
        "match-email",
        with_reason=with_reason,
        criteria=criteria,
        subject=email.subject,
        sender=email.from_email,
        snippet=email.snippet,
        body=body[:MATCH_BODY_LIMIT],
    )
    handler = get_org_aware_secondary_llm_api_handler(default=app.SECONDARY_LLM_API_HANDLER)
    context = skyvern_context.current()
    if llm_key and not (context and context.org_default_secondary_llm_key) and LLMConfigRegistry.is_registered(llm_key):
        handler = LLMAPIHandlerFactory.get_override_llm_api_handler(llm_key, default=handler)
    resp = await handler(
        prompt=prompt,
        prompt_name="match-email",
        organization_id=organization_id,
    )
    if not isinstance(resp, dict):
        LOG.warning(
            "Failed to match email with LLM",
            organization_id=organization_id,
            response_type=type(resp).__name__,
        )
        return None
    try:
        return EmailMatchResult.model_validate(resp)
    except ValidationError as exc:
        # The error repeats the model's answer, which can quote the email.
        LOG.warning(
            "Failed to match email with LLM",
            organization_id=organization_id,
            error_type=type(exc).__name__,
        )
        return None


async def match_email(*, criteria: str, email: EmailMessage, organization_id: str) -> bool:
    result = await judge_email(criteria=criteria, email=email, organization_id=organization_id)
    return result is not None and result.matches
