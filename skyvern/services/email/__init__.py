from skyvern.services.email import gmail, outlook
from skyvern.services.email.gmail_client import GmailAPIError
from skyvern.services.email.inbox import (
    EmailMatchResult,
    download_attachment,
    judge_email,
    list_folder_messages,
    match_email,
    match_emails,
)
from skyvern.services.email.outlook import OutlookAPIError
from skyvern.services.email.types import EmailAttachment, EmailMessage

__all__ = [
    "EmailAttachment",
    "EmailMatchResult",
    "EmailMessage",
    "GmailAPIError",
    "OutlookAPIError",
    "download_attachment",
    "gmail",
    "judge_email",
    "list_folder_messages",
    "match_email",
    "match_emails",
    "outlook",
]
