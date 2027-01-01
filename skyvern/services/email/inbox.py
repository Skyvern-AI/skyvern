import re
from collections.abc import Collection, Sequence
from contextlib import suppress
from datetime import datetime

import httpx
import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from skyvern.exceptions import SkyvernContextWindowExceededError
from skyvern.forge import app
from skyvern.forge.prompts import prompt_engine
from skyvern.forge.sdk.api.llm.api_handler_factory import LLMAPIHandlerFactory, get_org_aware_secondary_llm_api_handler
from skyvern.forge.sdk.api.llm.config_registry import LLMConfigRegistry
from skyvern.forge.sdk.api.llm.exceptions import BaseLLMError, LLMProviderErrorRetryableTask
from skyvern.forge.sdk.core import skyvern_context
from skyvern.services.email import gmail, outlook
from skyvern.services.email.gmail_client import body_text
from skyvern.services.email.response_limits import run_side_by_side
from skyvern.services.email.types import EmailMessage

LOG = structlog.get_logger()

MATCH_BODY_LIMIT = 4000
# With MATCH_BODY_LIMIT, one call holds at most 100,000 characters of email bodies.
_EMAILS_PER_CALL = 25
_CONCURRENT_CALLS = 8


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


def match_body(message: EmailMessage) -> str:
    """What the model reads of the body of an email."""
    body = message.body_text
    if message.body_html and not body.strip():
        body = message.body_html
        # HTML can start with more styling than the limit holds. Where the parser finds no text or fails, HTML stays.
        with suppress(Exception):
            body = body_text(body, "text/html") or body
    return body[:MATCH_BODY_LIMIT]


def _prompt_fields(message: EmailMessage) -> dict[str, str]:
    fields = {
        # On one line each: a line break in them could pass for the start of another email.
        "subject": " ".join(message.subject.split()),
        "sender": " ".join(message.from_email.split()),
        "snippet": message.snippet,
        "body": match_body(message),
    }
    return {name: text[:MATCH_BODY_LIMIT] for name, text in fields.items()}


async def judge_email(
    *, criteria: str, email: EmailMessage, organization_id: str, with_reason: bool = False, llm_key: str | None = None
) -> EmailMatchResult | None:
    prompt = prompt_engine.load_prompt(
        "match-email", with_reason=with_reason, criteria=criteria, **_prompt_fields(email)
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


async def _judge_together(*, criteria: str, emails: Sequence[EmailMessage], organization_id: str) -> list[bool]:
    """One verdict for each email, from one model call. Empty when the call is refused or its answer is not complete."""
    prompt = prompt_engine.load_prompt("match-emails", criteria=criteria, emails=[*map(_prompt_fields, emails)])
    handler = get_org_aware_secondary_llm_api_handler(default=app.SECONDARY_LLM_API_HANDLER)
    try:
        resp = await handler(prompt=prompt, prompt_name="match-emails", organization_id=organization_id)
    except LLMProviderErrorRetryableTask:
        # The provider is down: a call for each email would only make the run wait again.
        raise
    except (BaseLLMError, SkyvernContextWindowExceededError) as exc:
        LOG.warning("Failed to match emails together", error_type=type(exc).__name__, email_count=len(emails))
        return []
    answers = {key: value for key, value in resp.items() if key.isdigit()} if isinstance(resp, dict) else {}
    verdicts = [answers.get(str(number)) for number in range(1, len(emails) + 1)]
    # A number too few or too many can mean that the answer is off by one for every email after it.
    if len(answers) != len(emails) or not all(isinstance(verdict, bool) for verdict in verdicts):
        LOG.warning("Joint email answer is not complete", email_count=len(emails), answer_count=len(answers))
        return []
    return [verdict is True for verdict in verdicts]


async def match_emails(*, criteria: str, emails: Sequence[EmailMessage], organization_id: str) -> list[EmailMessage]:
    """The emails that match the criteria, in the order given."""
    verdicts: dict[int, bool] = {}

    async def judge(batch: list[int]) -> None:
        together = [emails[index] for index in batch]
        if len(together) == 1:
            answers = [await match_email(criteria=criteria, email=together[0], organization_id=organization_id)]
        else:
            answers = await _judge_together(criteria=criteria, emails=together, organization_id=organization_id)
        verdicts.update(zip(batch, answers))

    # Emails without a usable joint verdict are judged alone: read as "no match", they would be lost without an error.
    for size in (_EMAILS_PER_CALL, 1):
        left = [index for index in range(len(emails)) if index not in verdicts]
        batches = [left[start : start + size] for start in range(0, len(left), size)]
        await run_side_by_side(judge, batches, at_once=_CONCURRENT_CALLS)
    return [message for index, message in enumerate(emails) if verdicts[index]]
