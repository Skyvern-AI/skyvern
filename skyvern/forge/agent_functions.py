from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import os
import time
from collections.abc import AsyncIterator, Awaitable, Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AbstractContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import TYPE_CHECKING, Any, BinaryIO, Callable, Literal, Protocol, TypedDict, TypeVar
from uuid import uuid4

import httpx
import structlog
from azure.core.exceptions import ClientAuthenticationError
from cachetools import TTLCache
from google.oauth2.credentials import Credentials
from playwright.async_api import Frame, Page
from pydantic import JsonValue

from skyvern import analytics
from skyvern.config import CodeBlockMode, settings
from skyvern.constants import CUSTOMER_STORAGE_UPLOAD_MAX_BYTES, SKYVERN_ID_ATTR
from skyvern.core.script_generations.fuzzy_matcher import match_option_exact_or_stem_with_tier
from skyvern.errors.errors import UserDefinedError
from skyvern.exceptions import (
    AzureConfigurationError,
    DisabledBlockExecutionError,
    ScheduledDesktopTargetUnavailable,
    SkyvernHTTPException,
    StepUnableToExecuteError,
    TaskAlreadyTimeout,
    UploadFileMaxSizeExceeded,
)
from skyvern.forge import app
from skyvern.forge.async_operations import AsyncOperation
from skyvern.forge.failure_classifier import classify_from_failure_reason
from skyvern.forge.prompts import prompt_engine
from skyvern.forge.sdk.agents.skills import AvailableSkill, SkillWriteReason
from skyvern.forge.sdk.api.aws import AsyncAWSClient
from skyvern.forge.sdk.api.azure import AzureClientFactory
from skyvern.forge.sdk.api.email import PlatformEmailSender
from skyvern.forge.sdk.api.llm.api_handler import LLMAPIHandler
from skyvern.forge.sdk.api.llm.api_handler_factory import get_org_aware_secondary_llm_api_handler
from skyvern.forge.sdk.api.llm.exceptions import LLMProviderError
from skyvern.forge.sdk.artifact.models import Artifact
from skyvern.forge.sdk.cache.base import CACHE_EXPIRE_TIME, AsyncLock, BaseCache, NoopLock
from skyvern.forge.sdk.core import aiohttp_helper, skyvern_context
from skyvern.forge.sdk.core.http_request_authorization import GuardedHTTPHopResponse, GuardedHTTPHopStream
from skyvern.forge.sdk.credential_site_policy import LoginSite
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.forge.sdk.db.repositories.google_oauth import GoogleCredentialAccess
from skyvern.forge.sdk.db.repositories.microsoft_oauth import MicrosoftCredentialAccess
from skyvern.forge.sdk.ember.browser_ablation import EmberBrowserCodeMode
from skyvern.forge.sdk.ember.browser_code_contract import (
    BrowserCodeSession,
    BrowserCodeSessionUnavailableError,
)
from skyvern.forge.sdk.ember.code_block_preflight import CodeBlockScanFinding
from skyvern.forge.sdk.ember.config import (
    EmberConfig,
    EmberTestMachine,
    authoring_capability_for_request,
)
from skyvern.forge.sdk.encrypt.base import DEFAULT_ENCRYPT_METHOD
from skyvern.forge.sdk.experimentation.billing_tier import BillingTier
from skyvern.forge.sdk.integrations.catalog import integration_is_live
from skyvern.forge.sdk.integrations.google import tokens as google_tokens
from skyvern.forge.sdk.models import Step, StepStatus
from skyvern.forge.sdk.schemas.credentials import (
    CreateCredentialRequest,
    Credential,
    CredentialItem,
    CredentialType,
    CredentialVaultType,
    NonEmptyCreditCardCredential,
    NonEmptyPasswordCredential,
    SecretCredential,
    VaultPasskey,
)
from skyvern.forge.sdk.schemas.email_forwarding import ManagedAddressSetup
from skyvern.forge.sdk.schemas.feedback import AgentFeedback, FeedbackEvent
from skyvern.forge.sdk.schemas.files import FileInfo
from skyvern.forge.sdk.schemas.google_credential_authorization import (
    GoogleCredentialAccessDecision,
    GoogleCredentialAuthorization,
    GoogleCredentialAuthorizationContext,
)
from skyvern.forge.sdk.schemas.har_evidence import HarEvidence, HarEvidenceAvailability
from skyvern.forge.sdk.schemas.organizations import AzureClientSecretCredential, Organization, OrganizationAuthToken
from skyvern.forge.sdk.schemas.tasks import Task, TaskRequest, TaskStatus
from skyvern.forge.sdk.services import (
    google_drive_service,
    google_oauth_service,
    google_sheets_service,
    microsoft_oauth_service,
    sftp_service,
)
from skyvern.forge.sdk.services.audit_events import AuditEvent
from skyvern.forge.sdk.services.credentials import AuthenticatorTotpParseResult
from skyvern.forge.sdk.services.request_principal import (
    APIKeyAuthProfile,
    AuthKind,
    BearerIdentityResolution,
    BearerIdentityStatus,
    RequestPrincipal,
    get_request_principal,
    human_user_id,
    scoped_api_key_id_from_actor,
)
from skyvern.forge.sdk.services.request_reads import RequestReads
from skyvern.forge.sdk.trace import traced
from skyvern.forge.sdk.workflow.models.block import BaseTaskBlock, BlockTypeVar, CodeFailure, PageOperationBudget
from skyvern.forge.sdk.workflow.retry_policy import WORKFLOW_WEBHOOK_HTTP_TIMEOUT_SECONDS
from skyvern.schemas.emails import EmailOrganizeAction, OutlookTriggerEmail
from skyvern.schemas.run_enums import RunEngine, RunType
from skyvern.schemas.workflow_run_groups import DEFAULT_RUN_GROUP_LIMITS, RunGroupLimits
from skyvern.schemas.workflows import BlockResult, CodeBlockFailureKind, FileStorageType, FileUploadDestination
from skyvern.services.email.gmail_client import GmailAPIError
from skyvern.services.otp_email import (
    EmailOTPSearchError,
    EmailOTPSource,
    EmailOTPVerificationContext,
    build_email_otp_sources,
)
from skyvern.services.webhook_delivery import WebhookDeliveryAttempts, bound_webhook_request
from skyvern.services.workflow_run_group_service import schedule_advance_after_terminal
from skyvern.settings_manager import SettingsManager
from skyvern.utils.email_validation import normalize_identifier_if_email
from skyvern.utils.url_validators import pinned_ip_client
from skyvern.webeye.actions.actions import Action
from skyvern.webeye.browser_engine import UNSET_SELECTION, BrowserEngineSelection, resolve_engine_selection_for_task
from skyvern.webeye.browser_state import BrowserState
from skyvern.webeye.scraper.scraped_page import (
    ELEMENT_NODE_ATTRIBUTES,
    CleanupElementTreeFunc,
    ScrapedPage,
    json_to_html,
)
from skyvern.webeye.utils.challenge_signature import (
    ChallengeVendor,
    SolverExtensionCheck,
    SolverTimeLimit,
)
from skyvern.webeye.utils.challenge_solve_record import ChallengeSolveRecord
from skyvern.webeye.utils.dom import SkyvernElement
from skyvern.webeye.utils.page import SkyvernFrame, take_element_screenshot

if TYPE_CHECKING:
    from fastapi import Request
    from playwright.async_api import BrowserContext, Playwright
    from sqlalchemy.ext.asyncio import AsyncSession
    from starlette.requests import HTTPConnection

    from skyvern.forge.sdk.db.enums import WorkflowRunTriggerType
    from skyvern.forge.sdk.db.models import FolderModel, WorkflowRunModel
    from skyvern.forge.sdk.employees.budget import Month
    from skyvern.forge.sdk.integrations.action_runners import ActionRunner
    from skyvern.forge.sdk.integrations.catalog import (
        AccountsById,
        IntegrationEntry,
        IntegrationTrigger,
        IntegrationUnavailableReason,
    )
    from skyvern.forge.sdk.schemas.ember import EmberTurnControl
    from skyvern.forge.sdk.schemas.employees import FollowedAgent, StoredEmployee, StoredQuestion
    from skyvern.forge.sdk.schemas.persistent_browser_sessions import PersistentBrowserSession
    from skyvern.forge.sdk.schemas.totp_codes import OTPType
    from skyvern.forge.sdk.services.credential.credential_vault_service import CredentialVaultService
    from skyvern.forge.sdk.workflow.code_block_authorized_files import (
        AuthorizedFileMaterialization,
        BlockDownloadLog,
    )
    from skyvern.forge.sdk.workflow.context_manager import WorkflowRunContext
    from skyvern.forge.sdk.workflow.models.block import DownloadEvidenceProbe
    from skyvern.forge.sdk.workflow.models.code_block_recorder import (
        DocumentFailureReceipt,
        FillTimeoutObservation,
        NavigationObservation,
        RecordingPage,
        VisibilityWaitObservation,
    )
    from skyvern.forge.sdk.workflow.models.credential_release import CredentialReleaseRefusal
    from skyvern.forge.sdk.workflow.models.tags import CallerType
    from skyvern.forge.sdk.workflow.models.workflow import (
        Workflow,
        WorkflowDefinition,
        WorkflowRun,
        WorkflowRunStartedBy,
        WorkflowRunStatus,
    )
    from skyvern.forge.taskv3.answer_basis_audit import AnswerBasisAudit
    from skyvern.forge.taskv3.goal_composition import GoalSources
    from skyvern.forge.taskv3.intercepted_submission import InterceptedSubmission
    from skyvern.forge.taskv3.loop import ToolSpec
    from skyvern.forge.taskv3.recovery_capture_tools import CaptureFormat, RecoveryCapturePublisher
    from skyvern.forge.taskv3.tools import PageProvider
    from skyvern.schemas.runs import WorkflowRunRequest
    from skyvern.schemas.workflows import WorkflowStatus
    from skyvern.services.otp_service import OTPValue
    from skyvern.webeye.browser_artifacts import BrowserArtifacts, DownloadBinding
    from skyvern.webeye.browser_state import BrowserState
    from skyvern.webeye.computer_surface import ComputerSurface
    from skyvern.webeye.session_downloads import SessionDownload

LOG = structlog.get_logger()
_T = TypeVar("_T")
OUTBOUND_RESPONSE_LIMIT_BYTES = 25 * 1024 * 1024


def _bounded_response_headers(headers: dict[str, str]) -> dict[str, str]:
    request_headers = {name: value for name, value in headers.items() if name.lower() != "accept-encoding"}
    request_headers["Accept-Encoding"] = "gzip, deflate"
    return request_headers


async def record_request_audit_event(
    organization_id: str,
    action: str,
    resource_type: str,
    resource_id: str | None,
    *,
    changed_fields: tuple[str, ...] = (),
    related_resource_ids: tuple[str, ...] = (),
    metadata: Mapping[str, str | list[str]] | None = None,
) -> None:
    await app.AGENT_FUNCTION.record_audit_event(
        get_request_principal(),
        AuditEvent(
            organization_id,
            action,
            resource_type,
            resource_id,
            changed_fields,
            related_resource_ids,
            metadata=metadata or {},
        ),
    )


async def record_request_audit_event_strict(
    organization_id: str,
    action: str,
    resource_type: str,
    resource_id: str | None,
) -> None:
    await app.AGENT_FUNCTION.record_audit_event_strict(
        get_request_principal(),
        AuditEvent(organization_id, action, resource_type, resource_id),
    )


EMAIL_OTP_CREDENTIAL_REFRESH_INTERVAL_SECONDS = 30
EMAIL_OTP_MAX_RESULTS = 5
EMAIL_OTP_SEARCH_INTERVAL_SECONDS = 30
STANDALONE_BROWSER_SESSION_FEATURE_NAME = "standalone_browser_sessions"

_LLM_CALL_TIMEOUT_SECONDS = 30  # 30s

# Injected by kubelet and the ECS agent respectively.
_PACKAGED_DEPLOYMENT_ENV_MARKERS = (
    "KUBERNETES_SERVICE_HOST",
    "ECS_CONTAINER_METADATA_URI_V4",
    "ECS_CONTAINER_METADATA_URI",
)
# Docker writes the first, Podman the second. Neither is created by containerd or nerdctl, so this
# is a best-effort courtesy check and never an isolation boundary -- ENV is the boundary.
_PACKAGED_DEPLOYMENT_MARKER_FILES = ("/.dockerenv", "/run/.containerenv")


def running_in_packaged_deployment() -> bool:
    """Whether this process looks like a packaged deployment rather than a developer checkout."""
    if any(os.environ.get(marker) for marker in _PACKAGED_DEPLOYMENT_ENV_MARKERS):
        return True
    return any(os.path.exists(path) for path in _PACKAGED_DEPLOYMENT_MARKER_FILES)


def developer_checkout_opted_into_inline_ember_code() -> bool:
    # ENV alone cannot carry this: self-hosted Docker and Kubernetes are documented with
    # ENV=local, so a packaged deployment would look identical to a laptop.
    if settings.is_cloud_environment() or running_in_packaged_deployment():
        return False
    return settings.EMBER_ALLOW_INLINE_CODE_EXECUTION


USELESS_SHAPE_ATTRIBUTE = [SKYVERN_ID_ATTR, "id", "aria-describedby"]
SVG_SHAPE_CONVERTION_ATTEMPTS = 3
CSS_SHAPE_CONVERTION_ATTEMPTS = 1


def _get_org_aware_svg_css_converter_llm_api_handler() -> LLMAPIHandler | None:
    default_handler = app.SVG_CSS_CONVERTER_LLM_API_HANDLER
    if default_handler is not None:
        return get_org_aware_secondary_llm_api_handler(default=default_handler)
    context = skyvern_context.current()
    if context is not None and context.org_default_secondary_llm_key:
        return get_org_aware_secondary_llm_api_handler()
    return None


def _svg_css_converter_llm_api_handler_available() -> bool:
    if app.SVG_CSS_CONVERTER_LLM_API_HANDLER is not None:
        return True
    context = skyvern_context.current()
    return context is not None and bool(context.org_default_secondary_llm_key)


INVALID_SHAPE = "N/A"
DISABLE_SVG_CONVERT_CACHE_RESILIENCE_FLAG = "DISABLE_SVG_CONVERT_CACHE_RESILIENCE"
SVG_LOCAL_CACHE_MAX_ITEMS = 4096
SVG_LOCAL_NEGATIVE_CACHE_EXPIRE_TIME = timedelta(hours=1)
SVGLocalCacheValue = tuple[str, float | None]
PageOperationContracts = dict[str, dict[str, str | list[str]]]
CodeBlockExecutionLimits = dict[str, str | int]

# TTLCache has one global TTL, so each value also carries an optional shorter
# expiry timestamp for negative cache entries.
_SVG_LOCAL_SHAPE_CACHE: TTLCache[str, SVGLocalCacheValue] = TTLCache(
    maxsize=SVG_LOCAL_CACHE_MAX_ITEMS,
    ttl=CACHE_EXPIRE_TIME.total_seconds(),
)
# Best-effort single-flight cache: eviction under extreme distinct-key pressure can
# allow duplicate conversions, but does not affect conversion correctness.
_SVG_CONVERSION_LOCKS: TTLCache[str, asyncio.Lock] = TTLCache(
    maxsize=SVG_LOCAL_CACHE_MAX_ITEMS,
    ttl=CACHE_EXPIRE_TIME.total_seconds(),
)


@dataclass(frozen=True)
class RunDesktop:
    """The desktop machine a run works on, and how long a run queued for that machine waits before it fails."""

    machine_id: str
    queue_wait_minutes: int


@dataclass
class TOTPVerificationResponse:
    """Normalized response shape for the TOTP verification seam.

    Decouples the seam contract from any specific HTTP client so the OSS
    direct path (pinned httpx) and the cloud proxy path (NATEgressProxyClient)
    can both produce a response the helper consumes the same way.
    """

    status_code: int
    body: str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ScriptExecutionPolicyDecision:
    allowed: bool
    selection_reason: str
    flag_value: bool | None = None
    # Whether a denial must fail the run rather than degrade it. Reserved for integrity verdicts
    # (ADR-0012 mint-time validation); a rollout verdict sets this False so the run reaches the
    # agent instead. Defaults closed so a new denial reason has to opt into degrading.
    fail_closed: bool = True
    # A fail-open denial the policy issues on every run logs at debug; any other logs at warning so the
    # fail-open denial monitor sees it at production LOG_LEVEL=INFO.
    steady_state: bool = False


class EmberCandidateNetworkHop(TypedDict):
    url: str
    resource_type: str
    resolved_public_ips: list[str]
    connected_peer_ip: str
    enforcement_version: str


@dataclass(frozen=True)
class EmberOrganizationUsage:
    """A null field is one the deployment or account does not record; ``credits_note`` says why
    when nothing is recorded at all."""

    plan_tier: str | None = None
    current_period_start: str | None = None
    current_period_end: str | None = None
    included_credits: int | None = None
    consumed_credits: int | None = None
    remaining_credits: int | None = None
    topup_credits_remaining: int | None = None
    overage_enabled: bool | None = None
    credits_note: str | None = None
    billing_page_path: str | None = None


RunBrowserCategory = Literal["skyvern_run", "outside_provider"]
RunProxyKind = Literal["none", "residential", "isp", "custom"]


@dataclass(frozen=True)
class RunBrowserRecord:
    family: str | None
    # None when this build cannot place the recorded family in either category.
    category: RunBrowserCategory | None
    # None when the record does not say how the run went out, which is not the same as "none".
    proxy: RunProxyKind | None = None


EMBER_TRIGGERS_UNAVAILABLE = "Triggers are not available in this deployment."

# Each workflow input key maps to a JSON Pointer into the event, or to {"value": <JSON>} for a fixed value.
TriggerMapping = dict[str, str | dict[str, JsonValue]]


@dataclass(frozen=True)
class EmberTriggerSummary:
    event_trigger_id: str
    workflow_permanent_id: str
    source_kind: str
    mapping: TriggerMapping
    settings: dict[str, JsonValue]
    enabled: bool
    created_at: str
    note: str | None = None
    # Whether anyone has seen its signing secret; None for sources that never hand one out.
    secret_shown: bool | None = None
    # Whether its source starts runs by itself once on (a poller), so switching it on is the only step left.
    fires_on_its_own: bool = False
    # The connected account the source reads through, when it has one, so the card can name it.
    account_id: str | None = None
    # The source's settings as {"label", "value"} rows in plain words, for the user-facing trigger card.
    filters: list[dict[str, str]] = field(default_factory=list)
    # How reading its source goes, for a source that is polled: status, since, needs_person, last_polled_at, next_poll_at.
    poll: dict[str, JsonValue] | None = None


@dataclass(frozen=True)
class EmberTriggerSource:
    source_kind: str
    description: str
    # A source that keeps secrets is set up outside Copilot; `set_up_in` names where.
    creatable_in_ember: bool
    settings_schema: dict[str, JsonValue]
    example_event: dict[str, JsonValue]
    fires_on_its_own: bool
    set_up_in: str | None = None


TriggerMappingReasonCode = Literal[
    "mapping_path_missing",
    "invalid_mapping",
    "invalid_parameters",
    "owner_lookup_failed",
    "owner_not_authorized",
    "email_not_mapped",
]


@dataclass(frozen=True)
class EmberTriggerResult:
    error: str | None = None
    triggers: list[EmberTriggerSummary] = field(default_factory=list)
    resolved_parameters: dict[str, JsonValue] | None = None
    reason_code: TriggerMappingReasonCode | None = None
    after_create: str | None = None


EMBER_SKILLS_UNAVAILABLE = "Nothing was changed: skills cannot be saved in this deployment."
# Asked once every check has passed and right before the write, with the live version the write replaces or removes
# (None for a new skill) and whether the save keeps source run ids; False writes nothing.
SkillWriteConfirm = Callable[[int | None, bool], Awaitable[bool]]


@dataclass(frozen=True)
class EmberSkillWriteResult:
    error: str | None = None
    reason: SkillWriteReason | None = None
    version: int | None = None
    # The version that was live before this save; None when the skill was new or deleted.
    previous_version: int | None = None
    skill_md: str | None = None


@dataclass(frozen=True)
class FieldOptionResolution:
    matched_index: int | None
    matched_label: str | None
    matched_value: str | None
    confidence: float
    fallback_to_llm: bool
    matched_tier: Literal["exact", "stem"] | None = None


@dataclass
class CodeBlockEngineFailure:
    error_code: str | None
    safe_message: str | None
    failure_reason: str | None
    exception_class: str | None
    failing_line: int | None
    healability_hint: bool | None
    accepted_user_defined_error: UserDefinedError | None = None
    # exception_class narrowed to the runner's allowlist of denial guards; the only form of it
    # that may reach a user-facing payload.
    denied_exception_class: str | None = None
    final_url: str | None = None
    page_title: str | None = None
    covering_element: str | None = None
    # Read by the worker from the driver's own error, so a consumer can tell a real browser verdict
    # from a sentence describing one.
    nav_error_code: str | None = None
    # The owned page the failing operation ran on; final_url stays the block's own page.
    receiver_url: str | None = None
    # Whether the page the failing operation ran on showed a sign-in form, read by the worker before it
    # closes the runner's owned pages; None when the worker could not tie the failure to a page.
    sign_in_form_visible: bool | None = None
    # Unredacted; associated_navigation_output masks it where it is persisted.
    document_failure: DocumentFailureReceipt | None = None
    navigation_observation: NavigationObservation | None = None
    # Both read by the worker, for the block row only.
    visibility_wait_observation: VisibilityWaitObservation | None = None
    fill_timeout_observation: FillTimeoutObservation | None = None
    # Unmasked; credential_refusal_output masks it where it is persisted, on the block row only.
    credential_refusal: CredentialReleaseRefusal | None = None
    # Worker-measured non-strict match count of the failed locator and how the probe resolved
    # ("counted"/"timeout"/"error"); internal operation-attribution evidence, never user-facing.
    locator_match_count: int | None = None
    locator_probe_status: str | None = None
    # Bare native worker exception class for operation attribution, so secure events are comparable
    # to inline ones; distinct from the healing-facing exception_class above.
    native_exception_class: str | None = None
    # Decided by the executor from the runner's typed code, so it survives when redaction empties the reason.
    failure_kind: CodeBlockFailureKind | None = None
    code_failure: CodeFailure | None = None
    page_operation_budget: PageOperationBudget | None = None


DownloadClaimOutcome = Literal["returned_proven", "returned_unproven", "raised"]


@dataclass(frozen=True)
class CodeBlockDownloadOperationReceipt:
    """Structured proof that the secure runner invoked the brokered download operation.

    ``outcome`` records how the claim resolved so settlement can tell a proven delivery from the
    branch-5 placeholder return without string-matching the filename. ``None`` means an old producer
    that did not record it — settlement must leave the truthful-completion verdict unarmed."""

    operation: Literal["click_and_claim_download", "expect_download"] = "click_and_claim_download"
    outcome: DownloadClaimOutcome | None = None


@dataclass
class CodeBlockEngineResult:
    block_result: BlockResult | None
    failure: CodeBlockEngineFailure | None
    download_operation_receipt: CodeBlockDownloadOperationReceipt | None = None


# Opens a cold secure CodeBlock run's page for the URL its code first navigates to; a failure is the block's result.
CodeBlockPageOpener = Callable[
    [str | None],
    Awaitable[
        "tuple[RecordingPage, DownloadBinding | None, DownloadEvidenceProbe | None, BlockDownloadLog] | BlockResult"
    ],
]


def _remove_rect(element: dict) -> None:
    if "rect" in element:
        del element["rect"]


def _should_css_shape_convert(element: dict) -> bool:
    if "id" not in element:
        return False

    tag_name = element.get("tagName")
    if tag_name not in ["a", "span", "i", "button"]:
        return False

    # should be without children
    if len(element.get("children", [])) > 0:
        return False

    # should be no text
    if element.get("text"):
        return False

    # if <span> and <i>  we try to convert the shape
    if tag_name in ["span", "i", "button"]:
        return True

    # if <a>, it should be no text, no href/target attribute
    if tag_name == "a":
        attributes = element.get("attributes", {})
        if "href" in attributes:
            return False

        if "target" in attributes:
            return False
        return True

    return False


def _get_svg_cache_key(hash: str) -> str:
    return f"skyvern:svg:{hash}"


def _get_shape_cache_key(hash: str) -> str:
    return f"skyvern:shape:{hash}"


def _get_svg_conversion_lock(svg_key: str) -> asyncio.Lock:
    lock = _SVG_CONVERSION_LOCKS.get(svg_key)
    if lock is None:
        lock = asyncio.Lock()
        _SVG_CONVERSION_LOCKS[svg_key] = lock
    return lock


@asynccontextmanager
async def _svg_conversion_lock_scope(svg_key: str, *, use_lock: bool) -> AsyncIterator[None]:
    if not use_lock:
        yield
        return

    async with _get_svg_conversion_lock(svg_key):
        yield


async def _is_svg_convert_cache_resilience_disabled() -> bool:
    context = skyvern_context.current()
    if context is None:
        return False

    distinct_id = context.run_id or context.workflow_run_id or context.task_id
    organization_id = context.organization_id
    if not distinct_id or not organization_id:
        return False

    experimentation_provider = getattr(app, "EXPERIMENTATION_PROVIDER", None)
    if not experimentation_provider:
        return False

    try:
        flag_enabled = await experimentation_provider.is_feature_enabled_cached(
            DISABLE_SVG_CONVERT_CACHE_RESILIENCE_FLAG,
            distinct_id,
            properties={"organization_id": organization_id},
        )
    except Exception:
        LOG.warning(
            "Failed to evaluate SVG convert cache resilience flag; defaulting to enabled",
            exc_info=True,
            distinct_id=distinct_id,
            organization_id=organization_id,
        )
        return False

    return bool(flag_enabled)


def _get_local_cache_ttl_seconds(svg_shape: str, ex: int | timedelta | None) -> float | None:
    if ex is None:
        ttl_seconds = None
    else:
        ttl_seconds = ex.total_seconds() if isinstance(ex, timedelta) else float(ex)

    if svg_shape == INVALID_SHAPE:
        negative_ttl_seconds = SVG_LOCAL_NEGATIVE_CACHE_EXPIRE_TIME.total_seconds()
        if ttl_seconds is None:
            return negative_ttl_seconds
        return min(ttl_seconds, negative_ttl_seconds)
    return ttl_seconds


def _get_local_cache_expires_at(svg_shape: str, ex: int | timedelta | None) -> float | None:
    ttl_seconds = _get_local_cache_ttl_seconds(svg_shape, ex)
    if ttl_seconds is None:
        return None
    return time.monotonic() + max(ttl_seconds, 0.0)


def _get_svg_shape_from_local_cache(svg_key: str) -> str | None:
    cached_value = _SVG_LOCAL_SHAPE_CACHE.get(svg_key)
    if cached_value is None:
        return None

    svg_shape, expires_at = cached_value
    if expires_at is not None and expires_at <= time.monotonic():
        _SVG_LOCAL_SHAPE_CACHE.pop(svg_key, None)
        return None
    return svg_shape


def _cache_svg_shape_locally(
    svg_key: str,
    svg_shape: str | None,
    *,
    ex: int | timedelta | None = CACHE_EXPIRE_TIME,
) -> None:
    if svg_shape:
        _SVG_LOCAL_SHAPE_CACHE[svg_key] = (svg_shape, _get_local_cache_expires_at(svg_shape, ex))


async def _get_cached_svg_shape(svg_key: str, *, use_local_cache: bool = True) -> str | None:
    if use_local_cache:
        local_shape = _get_svg_shape_from_local_cache(svg_key)
        if local_shape:
            return local_shape

    try:
        cached_svg_shape = await app.CACHE.get(svg_key)
    except Exception:
        LOG.warning(
            "Failed to loaded SVG cache",
            exc_info=True,
            key=svg_key,
        )
        if use_local_cache:
            return _get_svg_shape_from_local_cache(svg_key)
        return None

    svg_shape = cached_svg_shape if isinstance(cached_svg_shape, str) else None
    if use_local_cache:
        _cache_svg_shape_locally(svg_key, svg_shape)
    return svg_shape


def _unshared_key(key: str) -> str:
    """Where this process keeps a description that no other organization may get."""
    return f"unshared-{skyvern_context.ensure_context().organization_id}-{key}"


async def _set_svg_cache(
    svg_key: str,
    svg_shape: str,
    *,
    ex: int | timedelta | None = CACHE_EXPIRE_TIME,
    cache_locally: bool = True,
    shared: bool = True,
) -> None:
    if cache_locally:
        _cache_svg_shape_locally(svg_key if shared else _unshared_key(svg_key), svg_shape, ex=ex)
    if not shared:
        return
    try:
        await app.CACHE.set(svg_key, svg_shape, ex=ex)
    except Exception:
        LOG.warning(
            "Failed to store SVG cache",
            exc_info=True,
            key=svg_key,
        )


async def _set_css_shape_cache(
    shape_key: str,
    css_shape: str,
    *,
    ex: int | timedelta | None = CACHE_EXPIRE_TIME,
    shared: bool = True,
) -> None:
    if not shared:
        _cache_svg_shape_locally(_unshared_key(shape_key), css_shape, ex=ex)
        return
    try:
        await app.CACHE.set(shape_key, css_shape, ex=ex)
    except Exception:
        LOG.warning(
            "Failed to store CSS shape cache",
            exc_info=True,
            key=shape_key,
        )


def _remove_skyvern_attributes(element: dict) -> dict:
    """
    To get the original HTML element without skyvern attributes
    """
    element_copied = copy.deepcopy(element)
    for attr in ELEMENT_NODE_ATTRIBUTES:
        if element_copied.get(attr):
            del element_copied[attr]

    if "attributes" in element_copied:
        attributes: dict = copy.deepcopy(element_copied.get("attributes", {}))
        for key in attributes.keys():
            if key in USELESS_SHAPE_ATTRIBUTE:
                del element_copied["attributes"][key]

    children: list[dict] | None = element_copied.get("children", None)
    if children is None:
        return element_copied

    trimmed_children = []
    for child in children:
        trimmed_children.append(_remove_skyvern_attributes(child))

    element_copied["children"] = trimmed_children
    return element_copied


def _add_to_dropped_css_svg_element_map(hashed_key: str | None) -> None:
    context = skyvern_context.ensure_context()
    if hashed_key:
        context.dropped_css_svg_element_map[hashed_key] = True


def _is_element_already_dropped(hashed_key: str) -> bool:
    context = skyvern_context.ensure_context()
    return hashed_key in context.dropped_css_svg_element_map


def _mark_element_as_dropped(element: dict, *, hashed_key: str | None) -> None:
    _add_to_dropped_css_svg_element_map(hashed_key)
    if "children" in element:
        del element["children"]
    element["isDropped"] = True


def _resolve_engine_selection(task: Task | None) -> BrowserEngineSelection | None:
    """Resolve the run's pinned engine without touching the browser manager on the task-less path.

    Element scraping runs the SVG/CSS-shape conversions with ``task=None`` (e.g. cache-warm passes),
    where no run is registered. Reading ``app.BROWSER_MANAGER`` eagerly would break those callers when
    the manager is absent, so short-circuit before dereferencing it.
    """
    if task is None:
        return None
    return resolve_engine_selection_for_task(task, app.BROWSER_MANAGER)


async def _check_svg_eligibility(
    skyvern_frame: SkyvernFrame,
    element: dict,
    task: Task | None = None,
    step: Step | None = None,
    always_drop: bool = False,
) -> bool:
    """Check if an SVG element is eligible for conversion."""
    if element.get("tagName") != "svg":
        return False

    if element.get("isDropped", False):
        return False

    if always_drop:
        _mark_element_as_dropped(element, hashed_key=None)
        return False

    element_id = element.get("id", "")

    try:
        locater = skyvern_frame.get_frame().locator(f'[{SKYVERN_ID_ATTR}="{element_id}"]')
        if await locater.count() == 0:
            _mark_element_as_dropped(element, hashed_key=None)
            return False

        if not await locater.is_visible(timeout=settings.BROWSER_ACTION_TIMEOUT_MS):
            _mark_element_as_dropped(element, hashed_key=None)
            return False

        skyvern_element = SkyvernElement(
            locator=locater,
            frame=skyvern_frame.get_frame(),
            static_element=element,
            engine_selection=skyvern_frame.engine_selection,
        )

        _, blocked = await skyvern_frame.get_blocking_element_id(
            await skyvern_element.get_element_handler(timeout=1000)
        )
        if not skyvern_element.is_interactable() and blocked:
            _mark_element_as_dropped(element, hashed_key=None)
            return False
    except Exception:
        LOG.warning(
            "Failed to get the blocking element for the svg, going to continue parsing the svg",
            exc_info=True,
        )

    return True


def _svg_cache_inputs(element: dict) -> tuple[str, str]:
    svg_html = json_to_html(_remove_skyvern_attributes(element))
    svg_hash = hashlib.sha256(svg_html.encode("utf-8")).hexdigest()
    return svg_html, _get_svg_cache_key(svg_hash)


def _svg_cache_key_for_element(element: dict) -> str:
    return _svg_cache_inputs(element)[1]


def _partition_svgs_by_cache_key(
    elements: list[dict],
    key_fn: Callable[[dict], str] = _svg_cache_key_for_element,
) -> tuple[list[dict], list[dict]]:
    """Split SVG elements into one representative per unique cache key plus the duplicates.

    Converting the representatives first warms the cache, so the duplicates resolve from cache
    instead of each firing its own identical svg-convert LLM call (the thundering-herd flood).
    """
    seen: set[str] = set()
    representatives: list[dict] = []
    duplicates: list[dict] = []
    for element in elements:
        try:
            key = key_fn(element)
        except Exception:
            representatives.append(element)
            continue
        if key in seen:
            duplicates.append(element)
        else:
            seen.add(key)
            representatives.append(element)
    return representatives, duplicates


async def _convert_svg_to_string(
    element: dict,
    task: Task | None = None,
    step: Step | None = None,
    *,
    svg_html: str | None = None,
    svg_key: str | None = None,
    llm_api_handler: LLMAPIHandler | None = None,
    shared: bool = True,
) -> None:
    """Convert an SVG element to a string description. Assumes element has already passed eligibility checks."""
    element_id = element.get("id", "")

    if svg_html is None or svg_key is None:
        svg_html, svg_key = _svg_cache_inputs(element)

    svg_shape: str | None = None
    refresh_svg_cache = False
    use_cache_resilience = not await _is_svg_convert_cache_resilience_disabled()
    async with _svg_conversion_lock_scope(svg_key, use_lock=use_cache_resilience):
        svg_shape = None if shared else _get_svg_shape_from_local_cache(_unshared_key(svg_key))
        svg_shape = svg_shape or await _get_cached_svg_shape(svg_key, use_local_cache=use_cache_resilience)

        if svg_shape:
            LOG.debug("SVG loaded from cache", element_id=element_id, key=svg_key, shape=svg_shape)
            refresh_svg_cache = True
        else:
            if _is_element_already_dropped(svg_key):
                LOG.debug("SVG is already dropped, going to abort conversion", element_id=element_id, key=svg_key)
                _mark_element_as_dropped(element, hashed_key=svg_key)
                return

            if len(svg_html) > settings.SVG_MAX_LENGTH:
                # TODO: implement a fallback solution for "too large" case, maybe convert by screenshot
                LOG.warning(
                    "SVG element is too large to convert, going to drop the svg element.",
                    element_id=element_id,
                    length=len(svg_html),
                    key=svg_key,
                )
                _mark_element_as_dropped(element, hashed_key=svg_key)
                return

            LOG.debug("call LLM to convert SVG to string shape", element_id=element_id)
            svg_convert_prompt = prompt_engine.load_prompt("svg-convert", svg_element=svg_html)
            if llm_api_handler is None:
                llm_api_handler = _get_org_aware_svg_css_converter_llm_api_handler()

            for retry in range(SVG_SHAPE_CONVERTION_ATTEMPTS):
                try:
                    async with asyncio.timeout(_LLM_CALL_TIMEOUT_SECONDS):
                        if llm_api_handler is None:
                            raise Exception("To enable svg shape conversion, please set the Secondary LLM key")
                        json_response = await llm_api_handler(
                            prompt=svg_convert_prompt, step=step, prompt_name="svg-convert"
                        )
                    svg_shape = json_response.get("shape", "")
                    recognized = json_response.get("recognized", False)
                    if not svg_shape or not recognized:
                        raise Exception("Empty or unrecognized SVG shape replied by secondary llm")
                    LOG.info("SVG converted by LLM", element_id=element_id, key=svg_key, shape=svg_shape)
                    await _set_svg_cache(svg_key, svg_shape, cache_locally=use_cache_resilience, shared=shared)
                    break
                except LLMProviderError:
                    LOG.info(
                        "Failed to convert SVG to string due to llm error. Will retry if haven't met the max try attempt.",
                        exc_info=True,
                        element_id=element_id,
                        key=svg_key,
                        retry=retry,
                    )
                    if retry == SVG_SHAPE_CONVERTION_ATTEMPTS - 1:
                        # set the invalid css shape to cache to avoid retry in the near future
                        await _set_svg_cache(
                            svg_key,
                            INVALID_SHAPE,
                            ex=timedelta(hours=1),
                            cache_locally=use_cache_resilience,
                            shared=shared,
                        )
                    else:
                        await asyncio.sleep(0.5 * (2**retry))
                except asyncio.TimeoutError:
                    LOG.warning(
                        "Timeout to call LLM to parse SVG. Going to drop the svg element directly.",
                        element_id=element_id,
                        key=svg_key,
                    )
                    _mark_element_as_dropped(element, hashed_key=svg_key)
                    return
                except Exception:
                    LOG.info(
                        "Failed to convert SVG to string shape by secondary llm. Will retry if haven't met the max try attempt.",
                        exc_info=True,
                        element_id=element_id,
                        retry=retry,
                    )
                    if retry == SVG_SHAPE_CONVERTION_ATTEMPTS - 1:
                        # set the invalid css shape to cache to avoid retry in the near future
                        await _set_svg_cache(
                            svg_key,
                            INVALID_SHAPE,
                            ex=timedelta(weeks=1),
                            cache_locally=use_cache_resilience,
                            shared=shared,
                        )
                    else:
                        await asyncio.sleep(0.5 * (2**retry))
            else:
                LOG.warning(
                    "Reaching the max try to convert svg element, going to drop the svg element.",
                    element_id=element_id,
                    key=svg_key,
                    length=len(svg_html),
                )
                _mark_element_as_dropped(element, hashed_key=svg_key)
                return

    element["attributes"] = dict()
    if svg_shape != INVALID_SHAPE:
        # refresh the cache expiration
        if refresh_svg_cache:
            await _set_svg_cache(svg_key, svg_shape, cache_locally=use_cache_resilience, shared=shared)
        element["attributes"]["alt"] = svg_shape
    if "children" in element:
        del element["children"]
    return


async def _convert_css_shape_to_string(
    skyvern_frame: SkyvernFrame,
    element: dict,
    task: Task | None = None,
    step: Step | None = None,
    *,
    llm_api_handler: LLMAPIHandler | None = None,
    screenshot_admission: asyncio.Semaphore | None = None,
    shared: bool = True,
) -> None:
    element_id: str = element.get("id", "")

    shape_element = _remove_skyvern_attributes(element)
    svg_html = json_to_html(shape_element)
    hash_object = hashlib.sha256()
    hash_object.update(svg_html.encode("utf-8"))
    shape_hash = hash_object.hexdigest()
    shape_key = _get_shape_cache_key(shape_hash)

    css_shape: str | None = None if shared else _get_svg_shape_from_local_cache(_unshared_key(shape_key))
    try:
        css_shape = css_shape or await app.CACHE.get(shape_key)
    except Exception:
        LOG.warning(
            "Failed to loaded CSS shape cache",
            exc_info=True,
            key=shape_key,
        )

    if css_shape:
        LOG.debug("CSS shape loaded from cache", element_id=element_id, key=shape_key, shape=css_shape)
    else:
        if _is_element_already_dropped(shape_key):
            LOG.debug("CSS shape is already dropped, going to abort conversion", element_id=element_id, key=shape_key)
            return None
        try:
            locater = skyvern_frame.get_frame().locator(f'[{SKYVERN_ID_ATTR}="{element_id}"]')
            if await locater.count() == 0:
                LOG.info(
                    "No locater found to convert css shape",
                    element_id=element_id,
                    key=shape_key,
                )
                return None

            skyvern_element = SkyvernElement(
                locator=locater,
                frame=skyvern_frame.get_frame(),
                static_element=element,
                engine_selection=skyvern_frame.engine_selection,
            )

            _, blocked = await skyvern_frame.get_blocking_element_id(await skyvern_element.get_element_handler())
            if blocked:
                LOG.debug(
                    "element is blocked by another element, going to abort conversion",
                    element_id=element_id,
                    key=shape_key,
                )
                return None

            try:
                await locater.scroll_into_view_if_needed(timeout=settings.BROWSER_ACTION_TIMEOUT_MS)
                await locater.wait_for(state="visible", timeout=settings.BROWSER_ACTION_TIMEOUT_MS)
            except Exception:
                LOG.info(
                    "Failed to make the element visible, going to abort conversion",
                    exc_info=True,
                    element_id=element_id,
                    key=shape_key,
                )
                return None

            LOG.debug("call LLM to convert css shape to string shape", element_id=element_id)
            # A capture failure (FailedToTakeScreenshot) falls through to the outer handler below, which stops
            # converting this shape for the rest of the run; the element itself stays in the tree.
            # A page takes one screenshot at a time and the timeout counts the wait, so a batch admits one capture.
            async with screenshot_admission or contextlib.nullcontext():
                screenshot = await take_element_screenshot(
                    locater,
                    timeout=settings.BROWSER_ACTION_TIMEOUT_MS,
                    engine_selection=skyvern_frame.engine_selection,
                )
            prompt = prompt_engine.load_prompt("css-shape-convert")
            if llm_api_handler is None:
                llm_api_handler = _get_org_aware_svg_css_converter_llm_api_handler()

            # TODO: we don't retry the css shape conversion today
            for retry in range(CSS_SHAPE_CONVERTION_ATTEMPTS):
                try:
                    async with asyncio.timeout(_LLM_CALL_TIMEOUT_SECONDS):
                        if llm_api_handler is None:
                            raise Exception("To enable css shape conversion, please set the Secondary LLM key")
                        json_response = await llm_api_handler(
                            prompt=prompt, screenshots=[screenshot], step=step, prompt_name="css-shape-convert"
                        )
                    css_shape = json_response.get("shape", "")
                    recognized = json_response.get("recognized", False)
                    if not css_shape or not recognized:
                        raise Exception("Empty or unrecognized css shape replied by secondary llm")
                    LOG.info("CSS Shape converted by LLM", element_id=element_id, key=shape_key, shape=css_shape)
                    await _set_css_shape_cache(shape_key, css_shape, shared=shared)
                    break
                except LLMProviderError:
                    LOG.info(
                        "Failed to convert css shape due to llm error. Will retry if haven't met the max try attempt.",
                        exc_info=True,
                        element_id=element_id,
                        retry=retry,
                        key=shape_key,
                    )
                    if retry == CSS_SHAPE_CONVERTION_ATTEMPTS - 1:
                        # set the invalid css shape to cache to avoid retry in the near future
                        await _set_css_shape_cache(shape_key, INVALID_SHAPE, ex=timedelta(hours=1), shared=shared)
                except asyncio.TimeoutError:
                    LOG.warning(
                        "Timeout to call LLM to parse css shape. Going to abort the convertion directly.",
                        element_id=element_id,
                        key=shape_key,
                    )
                    _add_to_dropped_css_svg_element_map(shape_key)
                    return None
                except Exception:
                    LOG.info(
                        "Failed to convert css shape to string shape by secondary llm. Will retry if haven't met the max try attempt.",
                        exc_info=True,
                        element_id=element_id,
                        retry=retry,
                        key=shape_key,
                    )
                    if retry == CSS_SHAPE_CONVERTION_ATTEMPTS - 1:
                        # set the invalid css shape to cache to avoid retry in the near future
                        await _set_css_shape_cache(shape_key, INVALID_SHAPE, ex=timedelta(weeks=1), shared=shared)
            else:
                LOG.info(
                    "Max css shape convertion retry, going to abort the convertion.",
                    element_id=element_id,
                    key=shape_key,
                )
                _add_to_dropped_css_svg_element_map(shape_key)
                return None
        except Exception:
            LOG.warning(
                "Failed to convert css shape to string shape by LLM",
                key=shape_key,
                element_id=element_id,
                exc_info=True,
            )
            _add_to_dropped_css_svg_element_map(shape_key)
            return None

    if "attributes" not in element:
        element["attributes"] = dict()
    if css_shape != INVALID_SHAPE:
        # refresh the cache expiration
        await _set_css_shape_cache(shape_key, css_shape, shared=shared)
        element["attributes"]["shape-description"] = css_shape
    return None


@dataclass(frozen=True)
class ProxyProviderRefusal:
    status: int
    reason: str


@dataclass(frozen=True)
class RecordingVideoSizeResolution:
    """Outcome of resolving the recording resolution for a run.

    ``record_video_size`` is the Playwright/Patchright ``record_video_size`` (a feature-selected
    profile is capped to the effective viewport; an operator override passes through untouched).
    ``raw_output_bound`` is the UNCAPPED selection — the raw profile or the operator override — used
    as the whole-display recorder's FFmpeg output bound so it never inherits the viewport-capped
    Playwright size (which would fit the window twice). ``None`` on either field means "unchanged":
    keep the existing ``record_video_size`` / fall back to the static display-recording default."""

    record_video_size: dict[str, int] | None
    raw_output_bound: dict[str, int] | None


TASK_V3_OBSERVE_SCREENSHOT_WIDTH_MIN = 256
TASK_V3_OBSERVE_SCREENSHOT_WIDTH_MAX = 1024


def observe_screenshot_width(value: int, *, source: str) -> int:
    if TASK_V3_OBSERVE_SCREENSHOT_WIDTH_MIN <= value <= TASK_V3_OBSERVE_SCREENSHOT_WIDTH_MAX:
        return value
    if value != 0:
        LOG.warning("taskv3 observe screenshot width invalid; off", width=value, source=source)
    return 0


OnePasswordTelemetryEvent = Literal[
    "onepassword.token_saved",
    "onepassword.token_cleared",
    "onepassword.items_loaded",
]
OnePasswordTelemetryErrorClass = Literal["invalid_token", "rate_limited", "timeout", "upstream", "internal"]


class EmberCancelSignals(Protocol):
    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str, *, ex: timedelta) -> None: ...


class AgentFunction:
    async def workflow_run_started_by(self, organization_id: str, workflow_run_id: str) -> WorkflowRunStartedBy | None:
        return None

    def strict_otp_execution_available(self) -> bool:
        return False

    def report_plaintext_totp_write(self) -> None:
        return None

    async def google_gmail_organize_available(self) -> bool:
        return False

    async def get_email_judge_llm_key(
        self, *, organization_id: str, workflow_permanent_id: str, credential_id: str | None, checked_label: str | None
    ) -> str | None:
        return None

    async def get_run_browser_records(self, organization_id: str, run_ids: list[str]) -> dict[str, RunBrowserRecord]:
        return {}

    def saved_runs_without_proxy_go_residential(self) -> bool:
        return False

    async def prepare_gmail_hop_tokens(self, *, workflow_run: WorkflowRun, workflow: Workflow) -> None:
        return None

    async def request_gmail_hop_tokens(self, *, organization_id: str, workflow_run_id: str, workflow: Workflow) -> None:
        """Ask whichever process may mint to issue this run's capabilities; a run can start where it cannot mint."""
        return None

    async def execute_gmail_inbox_for_run(
        self,
        *,
        organization_id: str,
        workflow_run_id: str,
        workflow_run_block_id: str,
        connection_id: str,
        hop_token: str | None,
        folder: str,
        sender: str | None,
        subject: str | None,
        newer_than_days: int | None,
        max_results: int,
        include_body: bool,
        include_attachments: bool = False,
        unread_only: bool = False,
        skip_label: str | None = None,
        received_since_run_start: bool = False,
        received_after: str | None = None,
        skip_known_senders: bool = False,
        has_skip_senders: bool = False,
        checked_label: str | None = None,
        exclude_message_ids: list[str] | None = None,
    ) -> list[dict[str, object]]:
        raise GmailAPIError(status=404, code="integration_unavailable", message="Gmail integration unavailable")

    async def download_gmail_attachment_for_run(
        self,
        *,
        organization_id: str,
        workflow_run_id: str,
        workflow_run_block_id: str,
        connection_id: str,
        hop_token: str | None,
        message_id: str,
        attachment_id: str,
        download_grant: str,
        max_bytes: int,
        destination: BinaryIO,
    ) -> int:
        """Stream one attachment of a connected account into destination and return the bytes written."""
        raise GmailAPIError(status=404, code="integration_unavailable", message="Gmail integration unavailable")

    async def organize_gmail_for_run(
        self,
        *,
        organization_id: str,
        workflow_run_id: str,
        workflow_run_block_id: str,
        connection_id: str,
        hop_token: str | None,
        action: EmailOrganizeAction,
        label: str | None,
        folder: str,
        message_ids: list[str],
        grants: list[str],
        checked_only: bool = False,
    ) -> None:
        """Apply the block's saved organize action to emails its own connected-account listing returned.

        With ``checked_only`` the emails get the block's checked label and no other change.
        """
        raise GmailAPIError(status=404, code="integration_unavailable", message="Gmail integration unavailable")

    async def hidden_integration_ids(self, organization_id: str) -> frozenset[str]:
        """Catalog entries this organization must not see at all, not even as coming soon."""
        return frozenset()

    async def integration_unavailable_reasons(self, organization_id: str) -> dict[str, IntegrationUnavailableReason]:
        """Entries the Integrations page shows disabled with a reason, even when they are otherwise hidden."""
        return {}

    async def prepare_powerbi_query_hop_tokens(self, *, workflow_run: WorkflowRun, workflow: Workflow) -> None:
        return None

    async def get_powerbi_query_hop_tokens(
        self, *, organization_id: str, workflow_run_id: str, block_labels: list[str]
    ) -> dict[str, str]:
        return {}

    async def get_powerbi_query_hop_refusals(
        self, *, organization_id: str, workflow_run_id: str, block_labels: list[str]
    ) -> dict[str, str]:
        """Per-block ``PowerBIHopRefusal`` values recorded when a run was issued no capability."""
        return {}

    async def ensure_email_forwarding_available(
        self, organization_id: str | None = None, *, fresh: bool = True
    ) -> bool:
        """Cloud may hide OSS email-forwarding routes until its ingress is configured."""
        return True

    async def managed_address_setup(
        self, principal: RequestPrincipal | None, credential: Credential, has_seed: bool
    ) -> ManagedAddressSetup:
        """Read whether ``credential`` has its own Skyvern-minted address; open source mints none."""
        return ManagedAddressSetup(status="unavailable", reason="not_offered")

    async def ensure_email_forwarding_management_available(self, organization_id: str) -> bool:
        """Whether the organization may use the shared email-forwarding management routes."""
        return await self.ensure_email_forwarding_available(organization_id)

    def report_download_failure(self, reason: str, *, failure_key: str | None = None) -> None:
        return None

    def resolve_download_failure(self, failure_key: str) -> None:
        return None

    def classify_failure(
        self,
        failure_reason: str | None,
        exception: Exception | None = None,
        fallback_to_unknown: bool = False,
        exception_name: str | None = None,
        unsolved_captcha_exception: str | None = None,
        *,
        status: str | None = None,
        block_type: str | None = None,
    ) -> list[dict] | None:
        """Failure categories for one failure (a task's, a block's, or a tool error), most likely first.

        ``status`` and ``block_type`` describe where the failure happened; the default implementation is the rule
        classifier and does not use them."""
        return classify_from_failure_reason(
            failure_reason,
            exception=exception,
            fallback_to_unknown=fallback_to_unknown,
            exception_name=exception_name,
            unsolved_captcha_exception=unsolved_captcha_exception,
        )

    def should_log_request_bodies(self, organization_id: str) -> bool:
        return True

    def platform_email_sender(self, requested_sender: str) -> PlatformEmailSender:
        return PlatformEmailSender.for_address(requested_sender)

    async def accessible_workflow_folder_ids(self, principal: RequestPrincipal | None) -> set[str] | None:
        """Return visible folder IDs for Cloud request lists; OSS keeps organization-wide visibility."""
        return None

    async def workflow_folders_restricted(self, organization_id: str) -> bool:
        """Cloud reports folder restrictions; OSS has no workflow-folder ACLs."""
        return False

    async def accessible_workflow_reference_ids(
        self, principal: RequestPrincipal | None, action: str, references: set[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        """Return references visible to this principal; OSS has no workflow-folder ACLs."""
        return references

    async def accessible_credential_folder_ids(self, principal: RequestPrincipal | None) -> set[str] | None:
        """Return visible credential-folder IDs for Cloud request lists; OSS keeps organization-wide visibility."""
        return None

    async def credential_folders_restricted(self, organization_id: str) -> bool:
        """Cloud reports folder restrictions; OSS has no credential-folder ACLs."""
        return False

    async def credential_folder_admin_bypass(self, principal: RequestPrincipal | None) -> bool:
        """Cloud reports the credential-folder Admin bypass; OSS has no credential-folder ACLs."""
        return False

    async def accessible_credential_ids(
        self, principal: RequestPrincipal | None, action: str, credential_ids: set[str]
    ) -> set[str]:
        """Return credentials visible for an action; OSS has no credential-folder ACLs."""
        return credential_ids

    async def credential_ids_bound_to_workflow_references(
        self, organization_id: str, references: set[tuple[str, str]]
    ) -> dict[tuple[str, str], set[str] | None]:
        """Return the credentials each workflow, run or task reference uses (None when unresolved); OSS binds none."""
        return {reference: set() for reference in references}

    async def accessible_browser_session_ids(
        self, principal: RequestPrincipal | None, organization_id: str, browser_session_ids: set[str]
    ) -> set[str]:
        """Return sessions whose associated workflow credentials are usable; OSS has no credential-folder ACLs."""
        return browser_session_ids

    async def redact_inaccessible_browser_session_artifacts(
        self, principal: RequestPrincipal | None, organization_id: str
    ) -> bool:
        return False

    async def should_check_browser_session_artifacts(
        self, principal: RequestPrincipal | None, organization_id: str
    ) -> bool:
        return False

    async def can_access_browser_session_artifacts(
        self, principal: RequestPrincipal | None, organization_id: str, browser_session_id: str
    ) -> bool:
        return True

    async def readable_run_artifact_ids(
        self,
        organization_id: str,
        workflow_run_id: str | None,
        artifacts: Sequence[Artifact],
        *,
        task_id: str | None = None,
    ) -> set[str]:
        """Ids of the artifacts the run's own subject may read; OSS has no folder or session ACLs.

        ``task_id`` names a task that runs outside a workflow run, when there is no ``workflow_run_id``.
        """
        return {artifact.artifact_id for artifact in artifacts}

    def forget_authorization_decisions(self) -> None:
        """Drop cached permission decisions in the current context. OSS caches none."""

    async def role_allows(self, principal: RequestPrincipal | None, action: str) -> bool:
        """Whether an enforced role grant allows ``action``; deployments without roles allow everything."""
        return True

    async def can_access_sessionless_artifacts(
        self,
        principal: RequestPrincipal | None,
        organization_id: str,
        workflow_run_id: str | None,
        runnable_ids: list[str],
    ) -> bool:
        return True

    async def browser_session_ids_authorized_for_connect(
        self,
        principal: RequestPrincipal | None,
        organization_id: str,
        browser_session_ids: set[str],
        *,
        propagate_lookup_errors: bool = False,
    ) -> set[str]:
        """Return sessions whose client address may include a connect token; OSS has no RBAC enforcement."""
        return browser_session_ids

    async def should_redact_unresolved_browser_session_address(
        self, principal: RequestPrincipal | None, organization_id: str
    ) -> bool:
        """Return whether an unresolvable address must be withheld; OSS has no RBAC enforcement."""
        return False

    async def enforce_folder_access(
        self, principal: RequestPrincipal | None, action: str, resource: Mapping[str, object]
    ) -> None:
        """Cloud raises 403 when a workflow folder denies the action; OSS has no folder ACLs."""
        return None

    async def enforce_workflow_delete(
        self, principal: RequestPrincipal | None, workflow_permanent_id: str, organization_id: str
    ) -> tuple[str, str | None] | None:
        """Cloud enforces RBAC and folder permissions for workflow deletion; OSS has no RBAC policy."""
        return None

    async def enforce_workflow_deletes(
        self, principal: RequestPrincipal | None, workflow_permanent_ids: set[str], organization_id: str
    ) -> None:
        for workflow_permanent_id in workflow_permanent_ids:
            await self.enforce_workflow_delete(principal, workflow_permanent_id, organization_id)

    async def enforce_folder_access_for_references(
        self, principal: RequestPrincipal | None, action: str, payload: Mapping[str, object]
    ) -> None:
        """Cloud raises 403 when any resource named anywhere in the payload is in a folder that denies the action."""
        return None

    async def enforce_folder_access_for_ids(
        self, principal: RequestPrincipal | None, action: str, references: set[tuple[str, str]]
    ) -> None:
        """Cloud raises 403 when a folder denies the action on any (resource key, id) pair; OSS allows."""
        return None

    async def enforce_folder_access_everywhere(self, principal: RequestPrincipal | None, action: str) -> None:
        """Cloud raises 403 unless the action is allowed in every restricted folder; OSS allows."""
        return None

    async def enforce_folder_access_for_runs(
        self, principal: RequestPrincipal | None, action: str, run_ids: Sequence[str]
    ) -> None:
        """Cloud raises 403 when a folder denies the action on any of the runs, checked in one pass; OSS allows."""
        return None

    async def browser_profile_source_rules_apply(
        self, principal: RequestPrincipal | None, organization_id: str
    ) -> bool:
        """Whether any rule could hide a saved profile's source from this caller; OSS has no folder ACLs."""
        return False

    async def hidden_browser_profile_ids(
        self, principal: RequestPrincipal | None, organization_id: str, browser_profile_ids: set[str]
    ) -> set[str]:
        """Profiles whose source session or run the caller cannot access; OSS has no folder ACLs."""
        return set()

    async def workflow_run_can_use_browser_profile(
        self, organization_id: str, workflow_run_id: str | None, browser_profile_id: str
    ) -> bool:
        """Cloud checks the run's principal (the requester before a run exists) against the folder of the profile's
        workflow; OSS has no folder ACLs."""
        return True

    async def enforce_credential_folder_access_for_ids(
        self,
        principal: RequestPrincipal | None,
        action: str,
        references: set[tuple[str, str]],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        """Cloud raises 403 when a credential folder denies the action on any referenced credential or folder."""
        return None

    async def enforce_workflow_context_credential_use(
        self,
        organization_id: str,
        workflow_run_id: str,
        *,
        credential_ids: set[str],
        vault_item_ids: set[tuple[str, str | None, str]],
        refresh: bool,
        unresolved_vault_item: bool = False,
        deny_platform_smtp: bool = False,
    ) -> set[str]:
        """Cloud enforces RBAC and credential-folder access; OSS has no RBAC policy."""
        return set(credential_ids)

    async def platform_smtp_scoping_required(self, organization_id: str) -> bool:
        """Cloud scopes platform SMTP parameters when RBAC enforcement is active."""
        return False

    async def enforce_credential_use(
        self,
        organization_id: str,
        credential_id: str,
        *,
        principal: RequestPrincipal | None = None,
        workflow_run_id: str | None = None,
        requested_by: str | None = None,
        propagate_lookup_errors: bool = False,
    ) -> None:
        """Cloud checks folder use before releasing a credential secret; OSS has no credential-folder ACLs."""

    async def enforce_platform_azure_vault_item_ownership(
        self, organization_id: str, vault_name: str, item_ids: set[str], azure_client_factory: AzureClientFactory
    ) -> None:
        return None

    async def enforce_platform_bitwarden_item_ownership(
        self,
        organization_id: str,
        item_ids: set[str],
        collection_ids: set[str],
        *,
        allow_own_token: bool = False,
    ) -> bool:
        """Return whether collection searches must be restricted to the validated collection."""
        return False

    def bitwarden_refetch_email(self, selected_email: str | None) -> str | None:
        """Keep the legacy self-hosted refetch behavior."""
        return None

    def get_injected_platform_smtp_secret(self, aws_key: str) -> str | None:
        """Return an already injected platform SMTP value when the deployment supports it."""
        return None

    async def enforce_platform_aws_secret_ownership(
        self, organization_id: str | None, aws_key: str, *, bitwarden: bool = False
    ) -> str:
        return aws_key

    async def enforce_scoped_credential_use(
        self,
        organization_id: str,
        workflow_run_id: str | None,
        *,
        requested_by: str | None = None,
    ) -> RequestPrincipal | None:
        if scoped_api_key_id_from_actor(requested_by):
            raise PermissionError("credential not accessible")
        return None

    async def enforce_totp_identifier_credential_use(
        self,
        organization_id: str,
        totp_identifier: str,
        *,
        workflow_run_id: str | None = None,
        requested_by: str | None = None,
    ) -> None:
        """Cloud checks credentials bound to a TOTP identifier; OSS has no credential-folder ACLs."""

    async def enforce_browser_session_credential_use(
        self, principal: RequestPrincipal | None, browser_session_id: str
    ) -> None:
        """Cloud checks the credential linked to a saved profile before session access; OSS has no folder ACLs."""

    async def enforce_task_totp_credential_use(
        self, principal: RequestPrincipal | None, organization_id: str, totp_identifier: str
    ) -> None:
        """Cloud checks a standalone task's TOTP identifier against linked credentials."""

    async def enforce_request_credential_use(
        self, principal: RequestPrincipal | None, organization_id: str, credential_id: str
    ) -> None:
        """Cloud checks the caller's role and the credential's folder before a request binds the credential."""

    def is_sign_in_provider_host(self, host: str) -> bool:
        """Whether ``host`` serves a known identity provider's sign-in page. Cloud holds the list."""
        return False

    def confine_task_credentials_to_saved_sites(self, task: Task) -> bool:
        """Whether a block task may type its credentials only on their saved websites."""
        return False

    async def enforce_task_credential_use(self, task: Task, browser_session_id: str | None) -> None:
        """Cloud revalidates a standalone task's recorded requester before browser access."""

    async def enforce_workflow_run_credential_use(
        self,
        principal: RequestPrincipal | None,
        workflow_run_id: str,
        *,
        organization_id: str | None = None,
        browser_profile_id: str | None = None,
        browser_session_id: str | None = None,
        requested_by: str | None = None,
        as_viewer: bool = False,
    ) -> None:
        """Cloud checks credentials attached to run browser state; OSS has no credential-folder ACLs."""

    async def enforce_run_stream_view(self, principal: RequestPrincipal | None, workflow_run_id: str) -> None:
        """Cloud refuses a run's live view to a viewer without a grant the run needs, such as watching its machine."""

    async def hidden_workflow_permanent_ids(
        self, principal: RequestPrincipal | None, organization_id: str
    ) -> frozenset[str] | None:
        """Cloud returns the workflows in folders the caller cannot see; OSS hides nothing."""
        return None

    async def on_folder_created(
        self, session: AsyncSession, folder: FolderModel, principal: RequestPrincipal | None
    ) -> None:
        """Cloud uses this transaction hook to initialize folder ACLs; OSS has no ACL store."""
        return None

    async def require_browser_embed_admin(self, principal: RequestPrincipal | None, organization_id: str) -> None:
        pass

    async def allow_browser_embed_request(self, key: str, request: Request | None = None) -> bool:
        """Cloud limits the requests a minute for one embed or browser and, with a request, for one address."""
        return True

    async def is_organization_closed(self, organization_id: str) -> bool:
        """Cloud says yes for an organization that is banned or whose account is being deleted."""
        return False

    async def record_audit_event(self, principal: RequestPrincipal | None, event: AuditEvent) -> None:
        """OSS has no customer audit store; cloud overrides this best-effort hook."""
        return None

    async def record_audit_event_strict(self, principal: RequestPrincipal | None, event: AuditEvent) -> None:
        """OSS has no customer audit store; cloud overrides this strict hook."""
        return None

    async def record_request_reads(
        self,
        principal: RequestPrincipal | None,
        *,
        method: str,
        action: str | None,
        resource: Mapping[str, object],
        reads: RequestReads,
        client_ip: str | None = None,
    ) -> None:
        """Called after a request's handler returns; OSS has no customer audit store, so it records nothing."""
        return None

    async def authorize_request(
        self,
        principal: RequestPrincipal | None,
        action: str,
        resource: Mapping[str, object],
    ) -> str | None:
        return None

    async def enforce_request_authorization(
        self, principal: RequestPrincipal | None, action: str, *, always_enforce: bool = False
    ) -> None:
        return None

    async def authorize_ui_session_mint(self, organization_id: str, bearer_token: str | None) -> None:
        """Raising refuses the mint; OSS has no user identity provider, so it refuses any bearer it is given."""
        if bearer_token is None:
            return
        LOG.warning(
            "UI session refused: sign-in is configured on the UI server, but this API build cannot verify it. "
            "Unset OIDC_ISSUER_URL on the UI server and put your own authentication in front of it, "
            "or run an API build that verifies sign-in.",
            organization_id=organization_id,
        )
        raise SkyvernHTTPException(
            "Sign-in is turned on for this UI, but the Skyvern API it connects to cannot verify sign-ins. "
            "Signing in again will not help. Contact the person who runs this Skyvern server.",
            status_code=401,
            error_code="sign_in_not_supported",
        )

    async def enforce_request_role(
        self,
        principal: RequestPrincipal,
        action: str | None,
        bearer_identity_status: BearerIdentityStatus | None,
    ) -> None:
        """Runs inside auth, before the handler; action is None when the route recorded none. Raising rejects."""
        return None

    async def enforce_stream_request_role(
        self,
        principal: RequestPrincipal,
        action: str | None,
        bearer_identity_status: BearerIdentityStatus | None,
    ) -> None:
        await self.enforce_request_role(principal, action, bearer_identity_status)

    async def should_redact_organization_credential_secrets(
        self,
        principal: RequestPrincipal | None,
        organization_id: str,
    ) -> bool:
        # OSS has no cloud role policy; preserve its existing response behavior.
        return False

    async def authorize_browser_session_stream(
        self, principal: RequestPrincipal | None, organization_id: str, browser_session_id: str
    ) -> bool:
        """Cloud enforces connect permission and origin-folder access; OSS preserves existing stream behavior."""
        return True

    async def browser_session_console_enabled(
        self, principal: RequestPrincipal | None, organization_id: str, browser_session_id: str | None = None
    ) -> bool:
        """Whether this principal may run JavaScript in the session's page from the live view."""
        return False

    async def browser_session_stream_reauthorization_required(
        self, principal: RequestPrincipal | None, organization_id: str
    ) -> bool:
        """OSS has no dynamic browser-session stream authorization to recheck."""
        return False

    async def browser_session_stream_enforcement_monitor_required(
        self, principal: RequestPrincipal | None, organization_id: str
    ) -> bool:
        return False

    async def reauthorize_browser_session_stream(
        self,
        principal: RequestPrincipal | None,
        organization_id: str,
        browser_session_id: str,
        *,
        action: str = "browser_session.connect",
        folder_action: str = "workflow_run.run",
        check_membership: bool = False,
    ) -> bool:
        """Recheck a stream when its session state changes; OSS retains its allow-by-default behavior."""
        return await self.authorize_browser_session_stream(principal, organization_id, browser_session_id)

    async def reauthorize_workflow_run_stream(
        self,
        principal: RequestPrincipal | None,
        organization_id: str,
        workflow_run_id: str,
        action: str,
        *,
        folder_action: str | None = None,
        check_membership: bool = False,
        browser_session_id: str | None = None,
    ) -> bool:
        return True

    # OSS default honors the requested engine; cloud overrides to A/B-route eligible
    # traffic onto the native task_v3 engine.
    async def resolve_run_engine(
        self,
        *,
        requested_engine: RunEngine,
        task: TaskRequest,
        organization: Organization,
        task_id: str,
        ab_eligible: bool = True,
    ) -> RunEngine:
        return requested_engine

    # OSS has no billing tiers; cloud overrides with the organization_pricing lookup. UNKNOWN keeps
    # a tier-targeted experiment condition from matching rather than guessing a tier for everyone.
    async def resolve_billing_tier(self, organization_id: str | None) -> BillingTier:
        return BillingTier.UNKNOWN

    # Whether the error code v3's model chose on finish is stored in place of the post-run page guess. The model is
    # offered the codes either way. The setting forces it on; where it is off, cloud gates this per organization.
    async def task_v3_error_code_on_finish(self, *, organization_id: str) -> bool:
        return settings.TASK_V3_ERROR_CODE_ON_FINISH

    # Whether finish requires one of the task's error codes. Where it does not, the detector also searches the reason of
    # a finish without one for the name of a code.
    def task_v3_error_code_required(self, *, organization_id: str | None) -> bool:
        return True

    # Width of the viewport picture a v3 observe attaches, 0 for none. Read once per task.
    async def task_v3_observe_screenshot_width(self, *, organization_id: str | None) -> int:
        return observe_screenshot_width(SettingsManager.get_settings().TASK_V3_OBSERVE_SCREENSHOT_WIDTH, source="env")

    # Read once when a run group is submitted; the group stores its bound, so a later change never reaches it.
    async def workflow_run_group_limits(self, *, organization_id: str) -> RunGroupLimits:
        return DEFAULT_RUN_GROUP_LIMITS

    # Whether a v3 run holds its first terminated verdict once for what prevents the task. Read once per run.
    async def task_v3_justify_hold_enabled(self, *, task_id: str | None, organization_id: str | None) -> bool:
        return not settings.DISABLE_TASK_V3_JUSTIFY_HOLD

    # (text appended to a page-aware v3 run's task message or None, reason logged on the loop-finished line), given
    # the run's payload. OSS supplies no default.
    def task_v3_age_default(self, parameters: dict[str, Any] | None) -> tuple[str | None, str] | None:
        return None

    # Same contract as task_v3_age_default, for the job-application availability, experience and disclosure defaults.
    def task_v3_application_defaults(self, parameters: dict[str, Any] | None) -> tuple[str | None, str] | None:
        return None

    # A run that declares its own application context: the text its task message carries whatever it declares, then the
    # age and application texts a declared yes delivers (the age text None when withheld). OSS has none, so no such run.
    def task_v3_application_context_texts(
        self, parameters: dict[str, Any] | None
    ) -> tuple[str | None, str | None, str] | None:
        return None

    # The submissions a page-level interceptor in this process held for the browser context, oldest first. Must stay a
    # local read with no page or CDP call: the finish tool reads it on every non-completed verdict. OSS has none.
    def task_v3_intercepted_submissions(self, browser_context: Any) -> tuple[InterceptedSubmission, ...]:
        return ()

    # An audit of the answers a run entered, consulted before the form moves on, or None (OSS: none). `declaring`: the
    # run may arm it later by declaring an application, so it is supplied even when the payload does not qualify.
    async def task_v3_answer_basis_audit(
        self,
        parameters: dict[str, Any] | None,
        *,
        goal: str,
        organization_id: str | None,
        step: Step | None,
        declaring: bool = False,
        goal_sources: GoalSources | None = None,
    ) -> AnswerBasisAudit | None:
        return None

    # The v3 code tool, or None when this deployment cannot run model-authored code under a sandbox.
    # Uncalled while frame perception withholds the code tool on every run; it stays as the seam for
    # when the action ledger records code-driven work. OSS ships no runner and always returns None.
    async def build_task_v3_code_tool(
        self,
        *,
        page_provider: PageProvider,
        organization_id: str | None,
        execution_id: str,
    ) -> ToolSpec | None:
        return None

    # Recognition of submit controls whose submission is wired in JS (rendered type=button); base recognizes none.
    async def is_recognized_submit_control(self, element: SkyvernElement) -> bool:
        return False

    async def record_run_duration(
        self,
        run_type: str,
        status: str,
        duration_seconds: float,
        workflow_run_id: str | None = None,
        organization_id: str | None = None,
        excluded_reason: str | None = None,
        finalized_by: str | None = None,
    ) -> None:
        """Cloud overrides this to emit run-duration telemetry; the OSS default is a no-op.

        workflow_run_id/organization_id let the override refine run_type (e.g. a
        workflow run that backs a task_v2) without the caller paying for the lookup.
        excluded_reason marks a run whose duration must not count as compute (e.g.
        it never started); the override records it as an exclusion, not as minutes.
        finalized_by names the writer when it is not the run's own finalizer, so the
        override can bound a duration that measures the row's age rather than compute.
        """
        return None

    async def record_server_assigned_address_navigation_failure(
        self,
        *,
        browser_address: str,
        nav_error_code: str | None,
        run_id: str | None,
        workflow_permanent_id: str | None = None,
    ) -> None:
        """Report a failed navigation on a browser address this deployment assigned to the run."""
        return None

    async def record_server_assigned_address_navigation_success(
        self,
        *,
        browser_address: str,
        run_id: str | None,
    ) -> None:
        """Clear navigation-failure strikes after a server-assigned browser address navigates."""
        return None

    async def proxy_unreachable_target_status(self, *, host: str, since: float) -> int | None:
        """The upstream status the run's proxy provider refused a CONNECT to ``host`` with at or after ``since``
        (``time.monotonic()``), when that status says the host did not accept the provider's connection."""
        return None

    async def proxy_provider_refusal(
        self, *, browser_session_id: str, host: str, since_wall: float
    ) -> ProxyProviderRefusal | None:
        """The refusal, with the reason it stated, the proxy provider gave this browser's connection to ``host`` at
        or after ``since_wall`` (``time.time()``)."""
        return None

    async def read_workflow_authority_epoch(self, organization_id: str, workflow_permanent_id: str) -> int | None:
        return None

    async def read_template_workflow_authority_epoch(
        self, workflow_permanent_id: str, workflow_id: str | None, version: int | None
    ) -> tuple[str, str, int | None] | None:
        return None

    async def capture_workflow_run_authority(
        self, session: AsyncSession, run: WorkflowRunModel, workflow: Workflow | None
    ) -> None:
        return None

    async def capture_workflow_run_created(
        self,
        *,
        workflow_run_id: str,
        organization_id: str,
        workflow_permanent_id: str,
        trigger_type: WorkflowRunTriggerType,
    ) -> None:
        """Capture Cloud run-creation telemetry; OSS builds have no product analytics sink."""
        return None

    def is_backup_queue_organization(self, organization_id: str) -> bool:
        return False

    async def scheduled_run_skip_reason(self, organization_id: str) -> str | None:
        """Let a deployment name a reason to skip a recurring schedule's fire."""
        return None

    workflow_schedules_enabled: bool = settings.ENABLE_WORKFLOW_SCHEDULES
    """Whether the workflow scheduler routes should serve traffic on this build.

    OSS Skyvern uses a local background scheduler by default. Set
    ENABLE_WORKFLOW_SCHEDULES=false to disable the routes and scheduler.
    Cloud overrides the local scheduler flag and provides the Temporal-backed
    implementations below.
    """
    workflow_schedules_use_local_scheduler: bool = settings.ENABLE_WORKFLOW_SCHEDULES
    """Whether the API process should run the built-in local scheduler loop."""

    def credential_routes_accept_ui_session(self) -> bool:
        return True

    async def is_onepassword_instance_default_allowed(self, organization_id: str) -> bool:
        return True

    def get_cloud_integration_entries(self) -> list[IntegrationEntry]:
        return []

    def get_cloud_oauth_providers(self) -> frozenset[str]:
        """OAuth provider ids that cloud entries name in `oauth_provider`, besides Google and Microsoft."""
        return frozenset()

    def get_cloud_integration_action_runners(self) -> Mapping[str, ActionRunner]:
        """Runners for the ``runner:<name>`` actions of the cloud entries, by name. A built-in runner name wins."""
        return {}

    async def more_integration_entries(self, known: list[IntegrationEntry]) -> list[IntegrationEntry]:
        """Request-only apps the Integrations page lists after the catalog; Ember and pickers never see them."""
        return []

    def get_cloud_integration_triggers(self) -> dict[str, list[IntegrationTrigger]]:
        """Triggers cloud adds to entries it does not define, keyed by entry id."""
        return {}

    def integration_setup_path(self, entry: IntegrationEntry) -> str | None:
        """App path Copilot links for setting up this catalog entry, or None to link no page."""
        return None

    async def get_cloud_integration_accounts(self, organization_id: str, user_id: str | None = None) -> AccountsById:
        return {}

    def onepassword_instance_default_policy_mode(self) -> str:
        return "unrestricted"

    def supports_sequential_credentials(self) -> bool:
        """Whether this deployment can execute credentials marked run_sequentially."""
        return False

    def is_wait_time_optimization_enabled(self) -> bool:
        return False

    def build_proxy_session_extra_http_headers(self, proxy_session_id: str | None) -> dict[str, str] | None:
        return None

    def has_legacy_proxy_session_header(self, extra_http_headers: dict[str, str] | None) -> bool:
        return False

    def proxy_session_id_from_headers(self, extra_http_headers: dict[str, str] | None) -> str | None:
        return None

    def has_proxy_session_extra_http_headers(self, extra_http_headers: dict[str, str] | None) -> bool:
        return False

    def strip_proxy_session_extra_http_headers(
        self,
        extra_http_headers: dict[str, str] | None,
    ) -> dict[str, str] | None:
        return extra_http_headers

    def merge_proxy_session_extra_http_headers(
        self,
        extra_http_headers: dict[str, str] | None,
        proxy_session_id: str | None,
    ) -> dict[str, str] | None:
        proxy_session_headers = self.build_proxy_session_extra_http_headers(proxy_session_id)
        if not proxy_session_headers:
            return extra_http_headers

        headers = dict(extra_http_headers or {})
        for key, value in proxy_session_headers.items():
            headers.setdefault(key, value)
        return headers

    async def resolve_browser_session_connect_url(
        self,
        *,
        organization_id: str,
        browser_session_id: str,
        browser_address: str | None,
        upstream_cdp_url: str | None,
    ) -> str | None:
        return browser_address

    async def supports_live_view(self, browser_session_id: str, *, ip_address: str | None) -> bool:
        """Whether this session's browser runs somewhere that can serve a live view stream.

        Always yes here: a self-hosted deployment runs every browser itself.
        """
        return True

    async def browser_session_ids_with_live_view(
        self, browser_sessions: Sequence[PersistentBrowserSession]
    ) -> set[str]:
        """``supports_live_view`` for a list of sessions, so that an override can answer it with one read."""
        return {
            browser_session.persistent_browser_session_id
            for browser_session in browser_sessions
            if await self.supports_live_view(
                browser_session.persistent_browser_session_id, ip_address=browser_session.ip_address
            )
        }

    async def select_browser_session_recordings(
        self,
        *,
        organization_id: str,
        browser_session_id: str,
        recordings: list[FileInfo],
        browser_vendor: str | None = None,
    ) -> list[FileInfo]:
        return recordings

    def get_flex_llm_key(self, llm_key: str | None) -> str | None:
        """Return a flex-tier router key for the given LLM key, or None if no flex twin exists.

        Cloud overrides this with the Gemini family → flex+GPT-5-fallback mapping.
        OSS no-op so self-hosted users without flex routers see no behavior change.
        """
        return None

    def get_non_flex_llm_key(self, llm_key: str | None) -> str | None:
        """Return a non-flex router twin for the given LLM key, or None if no twin exists.

        Cloud overrides this with the flex-router → standard-router mapping.
        OSS no-op so self-hosted users without flex routers see no behavior change.
        """
        return None

    def get_standard_tier_twin_llm_key(self, llm_key: str | None) -> str | None:
        """Return a standard-tier twin for the given LLM key, or None if no twin exists."""
        return None

    def get_task_v3_llm_route_treatment_key(self, llm_key: str) -> str | None:
        """Return the registered key a Task V3 run on ``llm_key`` uses in the LLM route arm's treatment, or None."""
        return None

    def get_fallback_llm_key(self, llm_key: str | None) -> str | None:
        """Return a provider-fallback router twin for the given LLM key, or None if none exists.

        Cloud overrides this with the bare-Gemini-key → *_WITH_FALLBACK mapping so a
        provider-specific failure falls over to another provider. OSS has no fallback
        routers, so the default no-op leaves the caller's key untouched.
        """
        return None

    async def should_use_flex_llm_routing(
        self,
        *,
        trigger_type: WorkflowRunTriggerType | None,
        organization: Organization,
        workflow_permanent_id: str,
        workflow_run_id: str,
    ) -> bool:
        """Decide whether a given workflow run is eligible for flex-tier LLM routing.

        Receives the full Organization so implementations can gate on org attributes.
        Cloud overrides this to consult its experimentation provider; OSS has no flex
        routers so the default returns False."""
        return False

    async def mark_streaming_viewer_active(self, organization_id: str, file_name: str) -> None:
        """Record that a live-view consumer is currently polling this stream key.

        Cloud overrides this with a TTL'd presence marker that frame publishers
        consult via should_publish_streaming_frame. OSS no-op: frames always publish."""
        return None

    async def should_publish_streaming_frame(self, organization_id: str, file_name: str) -> bool:
        """Whether a frame publisher should capture+upload a frame for this stream key.

        Cloud gates this on viewer presence so unwatched runs skip uploads entirely.
        OSS default keeps the historical always-publish behavior."""
        return True

    def may_record_runs(self, organization_id: str | None) -> bool:
        """Whether this organization's runs may be recorded: videos, pictures, page copies, model text, console logs
        and network logs, as files, in the database or in our logs. Inputs, results, script files, PDFs and downloads
        always stay."""
        return True

    async def resolve_recording_video_size(
        self,
        current_size: dict[str, int] | None,
        *,
        distinct_id: str | None,
        organization_id: str | None,
        workflow_permanent_id: str | None = None,
        viewport: dict[str, int] | None = None,
    ) -> RecordingVideoSizeResolution:
        """Resolve the browser recording resolution for this run.

        Returns ``current_size`` unchanged as both the Playwright size and the raw output bound (an
        operator-set ``BROWSER_RECORDING_WIDTH/HEIGHT`` is the only selection OSS knows). Cloud
        overrides this to opt runs into an elevated resolution behind a feature flag.
        """
        return RecordingVideoSizeResolution(current_size, current_size)

    async def should_upgrade_to_code_mode(
        self,
        *,
        workflow: Workflow,
        workflow_run: WorkflowRun,
    ) -> bool:
        return False

    async def should_replace_cached_script(
        self,
        *,
        workflow: Workflow,
        workflow_run: WorkflowRun,
        script: Any,
    ) -> bool:
        return False

    async def should_use_codeblock_runner(
        self,
        *,
        workflow_run_id: str,
        workflow_run_block_id: str,
        workflow_run_context: WorkflowRunContext,
        organization_id: str | None,
        block_label: str | None,
        browser_session_id: str | None,
        code: str | None = None,
    ) -> bool:
        """Whether a workflow CodeBlock run should execute in the secure runner.

        Gating lives here, at the block-execution call site, rather than inside
        execute_code_block_override so the override only runs the runner. OSS has no
        runner and returns False; cloud overrides to consult SECURE_CODEBLOCK_ENABLED.
        The runner brokers against the run's persistent session when one exists, else
        the worker's local browser.
        """
        return False

    def on_origin_scoped_headers_route_installed(
        self, browser_context: BrowserContext, target_origin: tuple[str, str, int] | None
    ) -> None:
        """A context route now rewrites headers for requests to ``target_origin``.

        Cloud registers an exemption so its CodeBlock egress filter yields matching requests
        back to that route instead of fulfilling them itself; OSS has no such filter.
        """
        return None

    def serialize_codeblock_parameters(self, parameters: dict[str, Any]) -> dict[str, Any]:
        """Cloud overrides this with the runner's canonical parameter serialization."""
        return parameters

    def codeblock_credential_redaction_parameters(
        self, parameters: dict[str, Any], credential_parameter_keys: Collection[str]
    ) -> dict[str, Any]:
        """Cloud overrides this with the runner's redaction form, which drops credential field names."""
        return parameters

    def page_operation_contracts(self) -> PageOperationContracts | None:
        return None

    async def codeblock_execution_limits(
        self, *, organization_id: str, workflow_permanent_id: str
    ) -> CodeBlockExecutionLimits | None:
        """Cloud reports the secure runner's limits when this session's test runs will execute
        under them; OSS has no runner, so its budget is unknown rather than unlimited."""
        return None

    def redact_codeblock_parameter_values(
        self,
        value: Any,
        parameters: dict[str, Any],
        *,
        max_disclosure_chars: int | None = None,
        max_disclosure_nodes: int | None = None,
    ) -> Any:
        """Cloud overrides this with the runner's canonical parameter scrubber."""
        return value

    def can_redact_codeblock_parameter_values(self) -> bool:
        return False

    def prepare_codeblock_control_flow_exception(self, exception: BaseException) -> bool:
        if type(exception) not in {asyncio.CancelledError, GeneratorExit, KeyboardInterrupt, SystemExit}:
            return False
        exception.args = ()
        exception.__traceback__ = exception.__context__ = exception.__cause__ = None
        exception.__notes__ = []
        if type(exception) is SystemExit:
            exception.code = None
        return True

    async def resolve_in_process_script_execution_policy(
        self,
        *,
        organization_id: str | None,
        workflow_run_id: str | None,
        workflow_permanent_id: str | None = None,
        workflow_id: str | None = None,
        script_id: str | None = None,
    ) -> ScriptExecutionPolicyDecision:
        return ScriptExecutionPolicyDecision(allowed=True, selection_reason="oss_default")

    async def should_route_to_secure_codeblock_runner(
        self,
        *,
        workflow_run_id: str,
        organization_id: str | None,
        workflow_permanent_id: str | None = None,
        workflow_id: str | None = None,
        pin_verdict: bool = False,
    ) -> bool:
        """Whether a run containing a CodeBlock must route to a worker pool that has the runner.

        ``pin_verdict`` asks the resolver to freeze an authoritative verdict onto the run, and is
        for the caller whose routing decision depends on it. OSS has nothing to pin.

        OSS has no runner and returns False; cloud overrides to consult the same env/flag gate as
        should_use_codeblock_runner.
        """
        return False

    async def pin_secure_runner_verdict(self, *, workflow_run_id: str, enabled: bool) -> None:
        """Record the secure-runner verdict a run was routed on, so later gates honor it.

        OSS no-op: with no runner there is no routing decision to keep consistent. Cloud overrides
        to store it on the run, because the publisher and the gates that consume the verdict run in
        different processes and would otherwise re-resolve a rollout flag that moved in between.
        """
        return None

    async def execute_code_block_override(
        self,
        *,
        block: Any,
        workflow_run_id: str,
        workflow_run_block_id: str,
        organization_id: str | None,
        browser_session_id: str | None,
        workflow_run_context: WorkflowRunContext,
        parameter_values: dict[str, Any],
        credential_parameter_keys: set[str],
        authorized_file_materializations: dict[str, AuthorizedFileMaterialization] | None = None,
        recording_page: RecordingPage | None = None,
        download_run_id: str | None = None,
        download_binding: DownloadBinding | None = None,
        download_evidence: DownloadEvidenceProbe | None = None,
        download_log: BlockDownloadLog | None = None,
        authored_code: str | None = None,
        open_root_page: CodeBlockPageOpener | None = None,
    ) -> CodeBlockEngineResult | None:
        """Run a CodeBlock through the secure runner.

        Callers must gate on should_use_codeblock_runner first. Once the runner is selected,
        None means that it returned no result, and the block fails.
        """
        return None

    async def should_dispatch_ember_block_run_to_worker(
        self,
        *,
        organization_id: str,
        workflow_permanent_id: str,
    ) -> bool:
        """Base no-op; callers fail closed when worker dispatch is unavailable."""
        return False

    async def ember_browser_code_mode(
        self, *, organization_id: str, workflow_permanent_id: str
    ) -> EmberBrowserCodeMode:
        """Whether run_browser_code joins the copilot surface, and whether it replaces the browser tools;
        OSS has no isolated interpreter to host it."""
        return EmberBrowserCodeMode.OFF

    def ember_browser_pattern_accepting_calls(self) -> tuple[str, ...]:
        return ()

    async def agent_skills(
        self, *, organization_id: str, workflow_permanent_id: str | None, agent: str, run_id: str | None = None
    ) -> list[AvailableSkill]:
        return []

    async def agent_skills_enabled(self, *, organization_id: str) -> bool:
        return False

    async def record_agent_skill_load(
        self,
        *,
        organization_id: str,
        workflow_permanent_id: str | None,
        skill_workflow_permanent_id: str | None,
        name: str,
        version: int,
        workflow_run_id: str | None,
        ember_chat_id: str | None,
    ) -> None:
        return None

    async def save_ember_skill(
        self,
        *,
        organization_id: str,
        workflow_permanent_id: str | None,
        name: str,
        skill_md: str,
        ember_chat_id: str | None,
        confirm: SkillWriteConfirm | None,
    ) -> EmberSkillWriteResult:
        """Saves SKILL.md as the skill's next version for the signed-in requester; never raises."""
        return EmberSkillWriteResult(error=EMBER_SKILLS_UNAVAILABLE)

    async def delete_ember_skill(
        self,
        *,
        organization_id: str,
        workflow_permanent_id: str | None,
        name: str,
        ember_chat_id: str | None,
        confirm: SkillWriteConfirm | None,
    ) -> EmberSkillWriteResult:
        return EmberSkillWriteResult(error=EMBER_SKILLS_UNAVAILABLE)

    async def open_ember_browser_code_session(
        self,
        *,
        page: Page,
        lifetime_seconds: float,
        organization_id: str,
        chat_id: str,
        turn_id: str,
        browser_session_id: str | None,
    ) -> BrowserCodeSession:
        raise BrowserCodeSessionUnavailableError(
            "Browser code is not available on this deployment.", error_code="unavailable"
        )

    async def get_organization_usage_quota(
        self,
        *,
        organization_id: str,
    ) -> EmberOrganizationUsage:
        """OSS keeps no billing records; cloud overrides this with the authenticated read."""
        del organization_id
        return EmberOrganizationUsage(credits_note="This deployment does not track billing.")

    async def ember_run_stop_rule(self, *, organization_id: str) -> str | None:
        """The billing check that stops this organization's runs, in one sentence; None when it cannot be stated."""
        del organization_id
        return None

    async def ember_trigger_sources(self, organization_id: str) -> list[EmberTriggerSource]:
        return []

    async def create_ember_trigger(
        self,
        *,
        organization_id: str,
        workflow_permanent_id: str,
        source_kind: str,
        settings: dict[str, JsonValue],
        mapping: TriggerMapping,
        enabled: bool,
    ) -> EmberTriggerResult:
        return EmberTriggerResult(error=EMBER_TRIGGERS_UNAVAILABLE)

    async def dry_run_ember_trigger_mapping(
        self,
        *,
        organization_id: str,
        workflow_permanent_id: str,
        source_kind: str,
        mapping: TriggerMapping,
        payload: dict[str, JsonValue] | None,
    ) -> EmberTriggerResult:
        return EmberTriggerResult(error=EMBER_TRIGGERS_UNAVAILABLE)

    async def list_ember_workflow_triggers(
        self, *, organization_id: str, workflow_permanent_id: str
    ) -> EmberTriggerResult:
        return EmberTriggerResult(error=EMBER_TRIGGERS_UNAVAILABLE)

    def resolve_ember_dispatch_trigger_type(self) -> WorkflowRunTriggerType | None:
        """Base no-op (no dispatch routing hint); overridden per deployment."""
        return None

    async def scan_code_block_source(
        self,
        code: str,
        *,
        organization_id: str | None = None,
        timeout_seconds: float = 3.0,
    ) -> list[CodeBlockScanFinding]:
        """Advisory code-scanner findings for author-time surfaces (copilot diagnostics, MCP lint).

        Findings are warnings, never refusals, and finding text must come from scanner rule
        metadata only — never the matched snippet. Implementations must never raise: fail open
        to an empty list on scanner error, timeout, or unavailability. OSS has no scanner and
        returns no findings; cloud overrides with its bounded, cached advisory scan.
        """
        return []

    def allow_ember_inline_code_execution(self) -> bool:
        """Whether a copilot block test run may execute in the API process when sandbox dispatch is
        unavailable. Open source has no sandbox and already runs every workflow in the API process."""
        return True

    async def is_workflow_tagging_enabled(self, organization_id: str) -> bool:
        """OSS always-on; cloud overrides to gate per-org for staged rollout."""
        return True

    async def get_analytics_warmable_organization_ids(self, statement_timeout_seconds: int = 10) -> list[str]:
        """Return org IDs whose analytics summary cache should be kept warm.

        OSS returns all org IDs. Cloud overrides with enterprise pricing filter.
        """
        orgs = await app.DATABASE.organizations.get_all_organizations()
        return [org.organization_id for org in orgs]

    async def record_workflow_run_metadata(
        self,
        *,
        workflow_run_id: str,
        organization_id: str,
        run_metadata: dict[str, str] | None,
    ) -> None:
        """Persist per-run analytics metadata. OSS builds have no sidecar table."""
        return None

    async def get_workflow_run_metadata(
        self,
        *,
        workflow_run_id: str,
        organization_id: str,
    ) -> dict[str, str] | None:
        """Fetch per-run analytics metadata. OSS builds have no sidecar table."""
        return None

    def capture_ember_message_feedback(
        self,
        *,
        organization_id: str,
        workflow_copilot_chat_id: str,
        workflow_copilot_chat_message_id: str,
        workflow_permanent_id: str | None,
        turn_id: str | None,
        run_id: str | None,
        rating: str | None,
        has_reason: bool,
    ) -> None:
        """Forward a thumbs rating to product analytics. OSS builds have no product analytics sink."""

    async def capture_onepassword_telemetry(
        self,
        *,
        organization_id: str,
        event: OnePasswordTelemetryEvent,
        success: bool,
        item_count: int | None = None,
        error_class: OnePasswordTelemetryErrorClass | None = None,
    ) -> None:
        """Capture safe 1Password funnel telemetry; OSS has no product analytics sink."""

    async def get_workflow_run_execution_status(
        self, workflow_run: WorkflowRun
    ) -> Literal["running", "terminal", "absent", "unknown"]:
        return "unknown" if workflow_run.job_id else "absent"

    async def is_block_scoped_workflow_run(self, workflow_run: WorkflowRun) -> bool:
        """Return whether this workflow run was created for scoped block execution."""
        return workflow_run.debug_session_id is not None

    async def bank_credential_profile_after_login(
        self,
        workflow_run: WorkflowRun,
        browser_state: BrowserState,
        credential_id: str | None,
        performed_fresh_login: bool,
        login_url: str | None,
    ) -> None:
        """Bank a verified login into the run's credential living-profile at login-block success.

        No-op in OSS — auto-create + banking is a cloud feature. CloudAgentFunction overrides this to
        auto-create the credential's profile on first verified sign-in and write the session (whole-dir
        when the run was seeded from that profile, cookie-only union otherwise), behind the
        browser_memory_engine kill-switch.
        """
        return None

    async def bank_credential_profile_on_healthy_run(
        self,
        workflow_run: WorkflowRun,
        browser_state: BrowserState,
    ) -> None:
        """Whole-dir write the run's credential living-profile at healthy (completed) run end, only
        when the run was seeded from that profile (seed==sink). No-op in OSS; cloud overrides."""
        return None

    async def capture_external_browser_state(self, workflow_run: WorkflowRun) -> None:
        """Record an external browser's storage state before cleanup releases it. No-op in OSS."""
        return None

    async def persist_external_browser_profile(
        self,
        workflow_run: WorkflowRun,
        browser_state: BrowserState | None,
        workflow_run_status: WorkflowRunStatus,
    ) -> bool:
        """Save an external browser's state to the run's sink; True skips the directory write-back. OSS no-op."""
        return False

    async def should_apply_banked_cookies(self, organization_id: str | None) -> bool:
        """Whether a profile's banked-cookie sidecar should be injected at boot. Default True (OSS
        never writes the sidecar, so this is moot there); cloud gates it on the browser_memory_engine
        kill-switch so a rollback also stops applying previously banked login state."""
        return True

    async def should_skip_debug_profile_writeback(self, workflow_run: WorkflowRun) -> bool:
        """Whether to skip the legacy own-memory profile write-back for a debug (Studio) play. Default
        False keeps today's behavior in OSS and flag-off orgs; cloud returns True for debug sessions
        once the engine is enabled, so a debug play never overwrites known-good memory."""
        return False

    async def is_browser_memory_engine_enabled(self, workflow_run: WorkflowRun) -> bool:
        """Whether the browser-memory engine's sink-driven write-back is active for this run's org.
        Default False in OSS and flag-off orgs keeps today's legacy own-memory write-back; cloud gates
        on the browser_memory_engine kill-switch, so the run writes only its resolved sink profile."""
        return False

    async def is_browser_memory_engine_enabled_for_org(self, organization_id: str) -> bool:
        """Org-scoped variant of is_browser_memory_engine_enabled for paths without a WorkflowRun (the
        credential-delete reap). Default False in OSS and flag-off orgs so no irreversible profile
        deletion fires until the kill-switch is on."""
        return False

    # Phrases that indicate a magic-link confirmation page meant to be closed.
    # Keep lowercase; matching is case-insensitive.
    MAGIC_LINK_CLOSE_SIGNALS: tuple[str, ...] = (
        "close this page",
        "close this tab",
        "close this window",
        "you can close",
        "you may now close",
        "safe to close",
        "return to the original page",
        "return to the original tab",
    )

    def get_mcp_oauth_issuer_url(self) -> str | None:
        """Return the cloud OAuth issuer URL when the build provides one.

        OSS builds do not ship a remote OAuth issuer, so the base implementation
        returns None and callers should treat OAuth validation as unavailable.
        """
        return None

    def get_mcp_request_organization_id(self) -> str | None:
        return None

    async def get_mcp_oauth_jwt_key(self) -> Any | None:
        """Return the current signing key/JWK for MCP OAuth token validation.

        Cloud builds override this to provide the identity-provider signing key.
        OSS builds return None.
        """
        return None

    async def is_mcp_oauth_token_signed_out(self, user_id: str, issued_at: float) -> bool:
        return False

    def build_azure_client_factory(self, factory: AzureClientFactory) -> AzureClientFactory:
        return factory

    def resolve_mcp_oauth_org_lookups(self, db: object) -> tuple[Any, Any] | None:
        """Return ``(get_organization_entities, get_valid_org_auth_token)`` callables
        bound to the cloud DB's nested organizations repository.

        OSS no-op — the OSS path in ``_get_oauth_org_auth_methods`` probes the
        flat shape directly. Cloud overrides this to expose the
        ``CloudAgentDB.organizations`` repository's methods so the OSS-synced
        ``mcp_http_auth`` module doesn't need to know about cloud-specific
        DB layout.
        """
        return None

    async def resolve_mcp_oauth_member_api_key(
        self, organization_id: str, payload: dict[str, Any]
    ) -> tuple[str, str] | None:
        return None

    async def ensure_api_key_issuance_allowed(self, organization_id: str) -> None:
        """Raise HTTPException when the organization may not be handed an API key."""
        return None

    async def user_display_name(self, user_id: str) -> str | None:
        return None

    async def resolve_member_api_key_user_id(self, organization_id: str, token_id: str) -> str | None:
        return None

    async def resolve_api_key_profile(self, organization_id: str, token_id: str) -> APIKeyAuthProfile | None:
        return APIKeyAuthProfile("full_org", None, True)

    async def resolve_api_key_by_lookup_digest(
        self, db: AgentDB, organization_id: str, lookup_digest: str, *, include_revoked: bool = False
    ) -> OrganizationAuthToken | None:
        return None

    async def resolve_api_key_state(
        self, db: AgentDB, organization_id: str, token_id: str
    ) -> tuple[bool, datetime | None] | None:
        return None

    def api_key_fix_hint(self, *, expired: bool) -> str | None:
        return None

    async def resolve_org_api_key(self, organization_id: str) -> str | None:
        """Return an org-scoped API key; returns None in the base implementation."""
        return None

    async def resolve_ember_loopback_api_key(
        self, principal: RequestPrincipal | None, organization_id: str, request_key: str | None
    ) -> str | None:
        """The key Copilot's tools send to the API on behalf of the chat user; raises HTTPException to refuse."""
        return request_key

    async def ember_check_back_principal(self, organization_id: str, user_id: str | None) -> RequestPrincipal | None:
        """Who a check-back's turn runs as: the person who set it, re-read now, or the organization key when user_id is
        None; None when the person can no longer act in the organization."""
        if user_id is None:
            return RequestPrincipal(organization_id, AuthKind.api_key, api_key_access_mode="full_org")
        return RequestPrincipal(organization_id, AuthKind.bearer, user_id)

    def new_ember_turn_id(self) -> str:
        """Generate the opaque identifier used by the turn and its response transports."""
        return uuid4().hex

    def ember_credential_pause_cache(self, turn_id: str) -> BaseCache | None:
        """Select the cache used by both sides of one credential pause."""
        return getattr(app, "CACHE", None)

    def ember_cancel_signals(self) -> EmberCancelSignals | None:
        """Transport for early and active turn cancellation flags."""
        return getattr(app, "CACHE", None)

    def ember_steer_signal_cache(self, turn_id: str | None) -> BaseCache | None:
        """Doorbell authority for steering a known durable turn."""
        return getattr(app, "CACHE", None)

    async def ember_turn_control_allowed(
        self,
        principal: RequestPrincipal | None,
        organization_id: str,
        starter_user_id: str | None,
        control: EmberTurnControl,
    ) -> bool:
        """Whether the caller may steer, answer or cancel a running Copilot turn."""
        return True

    async def authorize_skill_card_approval(
        self,
        principal: RequestPrincipal | None,
        organization_id: str,
        action: Literal["save", "delete"],
        from_runs: bool,
    ) -> None:
        """Cloud raises 403 unless the approving caller may make the card's organization skill change now."""

    async def should_retire_debug_prewarm(
        self, *, browser_vendor: str | None, organization_id: str, workflow_permanent_id: str
    ) -> bool:
        """Whether the published prewarm is incompatible with the workflow's browser policy."""
        return False

    async def browser_context_route_handlers_allowed(self, **_: Any) -> bool:
        return True

    async def has_retained_browser_egress_guard(self, browser_context: Any) -> bool:
        """Whether cloud-only retained init scripts still require this context's guard."""
        return False

    async def setup_browser_context_extensions(self, browser_context: Any, **kwargs: Any) -> None:
        """Attach cloud-only listeners/route handlers to a fresh BrowserContext. OSS no-op."""

    def is_residential_browser_egress(self, browser_context: BrowserContext) -> bool:
        return False

    def note_page_action(self, page: Page, action: Action) -> None:
        return None

    async def get_computer_surface(self, task: Task) -> ComputerSurface | None:
        return None

    async def on_browser_context_acquired(
        self,
        browser_context: Any,
        workflow_run_id: str | None,
    ) -> None:
        return

    def note_browser_relaunch(self, browser_state: BrowserState | None, reason: str) -> None:
        """The next browser creation in this task replaces an earlier one of the same run. OSS no-op."""

    def note_working_page_ready(self, browser_context: BrowserContext, page: Page) -> None:
        """The state's working page is in place: its other pages are closed and any first navigation has run.
        An override may only schedule work, never wait on it. OSS no-op."""

    def on_browser_run_released(self, browser_context: BrowserContext | BrowserArtifacts | None) -> None:
        """A run released a browser that no other run shares. OSS no-op."""

    def set_browser_run_http_cache(
        self, browser_context: BrowserContext, generation: str | None, *, fresh_run: bool = False
    ) -> None:
        """Start a fresh run-scoped static response store on this context, or turn it off with None. OSS no-op."""

    def on_browser_context_retired(self, browser_context: BrowserContext) -> None:
        """A replacement took over from this context, which no run uses again; it may never emit close. OSS no-op."""

    def on_browser_context_abandoned(self, browser_context: BrowserContext) -> None:
        """Creation failed after this context was created, so no run ever acquired it. OSS no-op."""

    def on_raw_har_read(self, path: str, writer: Playwright | BrowserContext | None) -> None:
        """Nothing reads the unmasked HAR file after this, but the driver of ``writer`` may still write it after a
        cancelled close. Self-hosted installations keep the file."""

    async def on_run_har_captured(
        self,
        browser_state: BrowserState,
        har_data: bytes,
        organization_id: str,
        workflow_run_id: str | None,
        task_id: str | None,
        browser_session_id: str | None,
        attempt_number: int | None = None,
    ) -> HarEvidence:
        """A finished run's redacted HAR is in hand at cleanup, before it is archived. Cleanup awaits this, so an
        override should do only bounded work, must not raise, and must let cancellation propagate. OSS collects
        nothing."""
        return HarEvidence.unavailable(HarEvidenceAvailability.not_collected)

    async def validate_step_execution(
        self,
        task: Task,
        step: Step,
    ) -> None:
        """
        Checks if the step can be executed. It is called before the step is executed.
        :return: A tuple of whether the step can be executed and a list of reasons why it can't be executed.
        """
        reasons = []
        if task.status == TaskStatus.timed_out:
            raise TaskAlreadyTimeout(task_id=task.task_id)

        # can't execute if task status is not running
        has_valid_task_status = task.status == TaskStatus.running
        if not has_valid_task_status:
            reasons.append(f"invalid_task_status:{task.status}")
        # can't execute if the step is already running or completed
        has_valid_step_status = step.status in [StepStatus.created, StepStatus.failed]
        if not has_valid_step_status:
            reasons.append(f"invalid_step_status:{step.status}")
        # can't execute if the task has another step that is running
        steps = await app.DATABASE.tasks.get_task_steps(task_id=task.task_id, organization_id=task.organization_id)
        has_no_running_steps = not any(step.status == StepStatus.running for step in steps)
        if not has_no_running_steps:
            reasons.append(f"another_step_is_running_for_task:{task.task_id}")

        can_execute = has_valid_task_status and has_valid_step_status and has_no_running_steps
        if not can_execute:
            raise StepUnableToExecuteError(step_id=step.step_id, reason=f"Cannot execute step. Reasons: {reasons}")

    async def get_workflow_run_retry_refusal(self, workflow_run: WorkflowRun) -> str | None:
        return None

    async def before_workflow_run_start(
        self,
        workflow_run: WorkflowRun,
        *,
        attempt_number: int,
        dispatch_claim_started_at: datetime | None,
    ) -> None:
        return

    async def before_run_target_dispatch(
        self,
        *,
        organization_id: str,
        run_id: str,
        run_kind: str,
        computer_use_engines: frozenset[RunEngine] | None = None,
        fits_machine: bool = False,
    ) -> bool:
        """Cloud may bind the run to a desktop machine; True means it did, so the run must never get a hosted browser.
        `fits_machine` means every browser the workflow opens would be the machine's; `computer_use_engines` is None
        when some block needs that browser."""
        return False

    async def get_run_target_browser(
        self, organization_id: str, workflow_run_id: str | None, task_id: str | None
    ) -> tuple[str, dict[str, str]] | None:
        """The CDP address and connect headers of the machine browser a targeted run must use; None for any other run."""
        return None

    async def on_run_target_terminal(self, *, organization_id: str, run_id: str, run_kind: str) -> None:
        """Cloud may request desktop input stop after a run becomes terminal."""
        return

    async def is_run_desktop_targeted(self, *, organization_id: str, workflow_run_id: str) -> bool:
        return False

    async def get_run_desktop(self, *, organization_id: str, workflow_run_id: str) -> RunDesktop | None:
        """The desktop machine this process runs the workflow run on; None for a run on any other browser."""
        return None

    def share_run_desktop(
        self, *, organization_id: str, workflow_run_id: str, child_workflow_run_id: str
    ) -> AbstractContextManager[None]:
        """While open, a child run its parent waits on uses the parent's machine and the one browser open there."""
        return nullcontext()

    async def create_child_run_on_desktop(
        self,
        *,
        organization_id: str,
        desktop_machine_id: str,
        workflow: Workflow,
        create: Callable[[str], Awaitable[_T]],
    ) -> _T:
        """Cloud binds a new run id to the parent's machine, then calls `create` with that id."""
        raise SkyvernHTTPException("Desktop machines are not available on this server.", status_code=400)

    async def start_desktop_targeted_workflow_run(
        self,
        *,
        organization_id: str,
        desktop_machine_id: str,
        workflow_run_request: WorkflowRunRequest,
        create: Callable[[str], Awaitable[_T]],
        started_by: str | None = None,
    ) -> _T:
        """Cloud authorizes the caller for the machine, binds a new run id to it, then calls `create` with that id."""
        raise SkyvernHTTPException("Desktop machines are not available on this server.", status_code=400)

    async def desktop_machine_for_browser_session(self, organization_id: str, browser_session_id: str) -> str | None:
        """The machine hosting a browser session; None for a hosted or external one."""
        return None

    async def check_browser_session_fits_run(
        self, *, organization_id: str, browser_session_id: str, misfit: str | None
    ) -> None:
        """Cloud refuses a run whose `misfit` step a machine-hosted browser session can't run."""
        return None

    async def start_browser_session_run(
        self,
        *,
        organization_id: str,
        browser_session_id: str,
        drives_desktop: Callable[[], Awaitable[bool]],
        create: Callable[[], Awaitable[WorkflowRun]],
    ) -> WorkflowRun:
        """Cloud checks the caller may drive the desktop of a machine hosting the session before creating the run."""
        return await create()

    async def bind_browser_session_desktop(
        self, *, organization_id: str, run_id: str, browser_session_id: str, engines: frozenset[RunEngine]
    ) -> bool:
        """Cloud gives a run's computer_use blocks the desktop of the machine hosting `browser_session_id`, under
        that session's lease; False when no machine hosts it."""
        return False

    async def check_desktop_machine_browser_session(
        self, *, organization_id: str, desktop_machine_id: str, replacing: str | None
    ) -> None:
        """Cloud refuses a move onto the machine before the current browser is closed."""
        raise SkyvernHTTPException("Desktop machines are not available on this server.", status_code=400)

    async def create_desktop_machine_browser_session(
        self, *, organization_id: str, desktop_machine_id: str, timeout_minutes: int
    ) -> PersistentBrowserSession:
        """Cloud opens a browser session hosted by the machine's own browser, holding the machine until it closes."""
        raise SkyvernHTTPException("Desktop machines are not available on this server.", status_code=400)

    async def authorize_desktop_targeted_schedule(
        self, *, organization_id: str, desktop_machine_id: str, workflow: Workflow
    ) -> None:
        """Cloud checks the caller may schedule runs of `workflow` on the machine."""
        raise SkyvernHTTPException("Desktop machines are not available on this server.", status_code=400)

    async def create_scheduled_run_on_desktop_machine(
        self,
        *,
        organization_id: str,
        desktop_machine_id: str,
        workflow_schedule_id: str,
        workflow_run_id: str,
        workflow: Workflow,
        create: Callable[[], Awaitable[_T]],
    ) -> _T:
        """Cloud checks `workflow` fits the machine, binds the fire's run id, then calls `create`; never a hosted run."""
        raise ScheduledDesktopTargetUnavailable(workflow_schedule_id)

    async def ember_test_machine(
        self,
        *,
        organization_id: str,
        workflow: Workflow,
        requested: str | None,
        preferred: str | None = None,
        labels: Collection[str] | None = None,
    ) -> EmberTestMachine | str:
        """Cloud picks the machine an Ember test of `workflow` (only the `labels` blocks, when given) runs on: the
        active one `requested` names (by name or id), else `preferred` when it is free and Ready, else the first free
        Ready machine by name. A string says why none can, for the model to read."""
        del organization_id, workflow, requested, preferred, labels
        return "This server has no desktop machines, so a workflow with computer_use blocks cannot be test-run here."

    async def create_ember_test_run_on_machine(
        self,
        *,
        organization_id: str,
        desktop_machine_id: str,
        workflow_permanent_id: str,
        create: Callable[[str], Awaitable[_T]],
    ) -> _T:
        """Cloud binds a new run id to the machine, then calls `create` with it, so the run can only use that machine."""
        raise SkyvernHTTPException("Desktop machines are not available on this server.", status_code=400)

    def desktop_machine_workflow_refusal(self, workflow: Workflow) -> str | None:
        """Cloud returns why `workflow`'s blocks cannot run on a desktop machine, or None if they can."""
        return None

    async def was_scheduled_run_refused(self, *, organization_id: str, workflow_run_id: str) -> bool:
        """Cloud reports whether the run carries the terminal marker of a refused desktop fire."""
        return False

    async def mark_scheduled_run_refused(self, *, organization_id: str, workflow_run_id: str) -> None:
        """Cloud records that a scheduled fire was refused its machine, so the run can never be retried or dispatched."""
        return None

    async def queued_workflow_run_reason(self, *, organization_id: str, workflow_run_id: str) -> str | None:
        """Cloud says what a queued run is waiting on, such as its desktop machine, when it knows."""
        return None

    async def should_defer_workflow_browser_creation(self, workflow_run: WorkflowRun) -> bool:
        return False

    def generate_root_workflow_run_id(self, trigger_type: WorkflowRunTriggerType | None) -> str | None:
        """Return the ID for a new root workflow run; None keeps the default ``wr_`` ID."""
        return None

    async def admit_recipe_step_attempt(
        self,
        task: Task,
        step: Step,
        *,
        is_cached: bool,
    ) -> bool:
        """Atomically admit a cloud recipe step; OSS has no recipe billing."""
        del task, step, is_cached
        return False

    async def is_recipe_step_attempt(self, task: Task, step: Step) -> bool:
        """Return persisted recipe authority; OSS has no recipe billing."""
        del task, step
        return False

    async def validate_block_execution(
        self, block: BlockTypeVar, workflow_run_id: str, workflow_run_block_id: str, organization_id: str | None
    ) -> None:
        return

    async def block_refusal_reason(self, organization_id: str | None) -> str | None:
        """Why no block of this organization may execute now, or None. Asked right before every block executes."""
        return None

    async def validate_task_execution(
        self, organization_id: str, task_id: str | None = None, task_version: str | None = None
    ) -> None:
        return

    async def validate_enterprise_feature_access(
        self,
        organization_id: str | None = None,
        feature_names: set[str] | None = None,
    ) -> None:
        return

    def browser_session_create_admission(
        self, organization_id: str, *, ember: bool = False
    ) -> AbstractAsyncContextManager[None]:
        """Held around a browser-session create; a deployment refuses it by raising TooManyStartingBrowserSessions."""
        return nullcontext()

    def browser_session_creation_disallows_fallback(self, error: Exception) -> bool:
        return False

    def is_fixed_ip_browser_session_incompatibility(self, error: Exception) -> bool:
        return False

    def unavailable_browser_session_requirement(self, error: Exception) -> str | None:
        """What no available browser infrastructure can start a session with, when that refused the session."""
        return None

    async def browser_session_has_external_downloads(self, browser_session_id: str) -> bool:
        return False

    async def refuse_replacement_browser(self, browser_session_id: str) -> None:
        """Raise when a new browser must not stand in for this session's own. OSS no-op."""

    def browser_session_profile_capture_fixed(self, browser_session: PersistentBrowserSession) -> bool:
        """Whether the session's infrastructure was chosen for its profile-capture setting, which then cannot change."""
        return False

    def browser_session_profile_saved_at_teardown(self, browser_session: PersistentBrowserSession) -> bool:
        """Whether teardown writes the session's new-profile archive, so a retried teardown would write it again."""
        return False

    async def parse_enterprise_totp_secret(
        self,
        totp_secret: str,
        organization_id: str | None = None,
    ) -> str | None:
        return None

    async def validate_credential_write(
        self,
        *,
        organization_id: str,
        credential_type: CredentialType,
        credential: NonEmptyPasswordCredential | NonEmptyCreditCardCredential | SecretCredential,
        existing_credential: Credential | None = None,
    ) -> None:
        return

    async def prepare_credential_update(
        self,
        *,
        credential_service: CredentialVaultService,
        existing_credential: Credential,
        data: CreateCredentialRequest,
    ) -> CreateCredentialRequest:
        return data

    async def should_lock_credential_write(
        self,
        *,
        credential: NonEmptyPasswordCredential | NonEmptyCreditCardCredential | SecretCredential | None,
        existing_credential: Credential,
    ) -> bool:
        return False

    def credential_write_lock(
        self,
        *,
        organization_id: str,
        credential_id: str,
    ) -> AbstractAsyncContextManager[None]:
        return nullcontext()

    async def on_credential_item_orphaned(
        self,
        *,
        organization_id: str,
        item_id: str,
        vault_type: CredentialVaultType,
    ) -> bool:
        return False

    async def register_bitwarden_passkeys(
        self,
        *,
        workflow_run_id: str,
        organization_id: str,
        source_id: str,
        vault_passkeys: list[VaultPasskey],
        login_sites: list[LoginSite] | None,
    ) -> None:
        return None

    async def process_registered_credential_item(
        self,
        *,
        workflow_run_id: str | None,
        db_credential: Credential,
        credential_item: CredentialItem,
    ) -> CredentialItem:
        return credential_item.model_copy(update={"passkeys": []})

    async def get_extra_extract_action_guidance(self, task: Task) -> str | None:
        return None

    async def parse_enterprise_totp_secret_result(
        self,
        totp_secret: str,
        organization_id: str | None = None,
    ) -> AuthenticatorTotpParseResult:
        return AuthenticatorTotpParseResult()

    async def prepare_step_execution(
        self,
        organization: Organization | None,
        task: Task,
        step: Step,
        browser_state: BrowserState,
    ) -> list[Action] | None:
        """
        Get prepared for the step execution. It's called at the first beginning when step running.

        Returns:
            A list of actions to inject into the step (skipping LLM), or None for normal flow.
        """
        return None

    async def post_step_execution(self, task: Task, step: Step) -> None:
        if step.status == StepStatus.completed:
            await self._maybe_close_magic_link_page(task)

    async def bind_page_reload_owner(self, *, task: Task, browser_state: BrowserState) -> None:
        """Bind `task` to its browser, so a page-level handler finishing later raises the reload signal only for
        the task and page document that sent its request."""
        return None

    async def settle_page_reload_signal(
        self, *, task: Task, raise_signal: bool = True, accept: bool = False
    ) -> bool | None:
        """None means ordinary recovery; False withholds a private request; True prepares its checked executor."""
        return None

    async def page_submission_evidence(self, *, task: Task) -> str | None:
        return None

    async def release_page_reload_owner(self, *, task: Task) -> None:
        return None

    async def gate_step_completion(
        self,
        *,
        task: Task,
        step: Step,
        task_block: BaseTaskBlock | None,
        page: Page | None,
        browser_state: BrowserState,
    ) -> bool:
        """Gate whether an agent completion verdict for this step is accepted.

        Called once the parallel verifier has produced a CompleteAction, before the step
        and task are marked completed. Return True to accept; False to reject, which makes
        the agent keep going and fail safe at max steps rather than falsely completing. Task V3
        takes one rejection per run: a completed verdict its model sends after that stands.
        OSS accepts everything; a deployment may override to hold specific blocks (e.g. a
        submit block whose AI fallback would otherwise complete without a deterministic
        confirmation check) to a stricter gate. Raising CompletionGateTerminationError ends the
        task as terminated with its reason, so callers must catch it before any broad except.
        """
        return True

    async def _maybe_close_magic_link_page(self, task: Task) -> None:
        """Close a magic-link confirmation page if it shows close/return signals.

        Some magic-link flows open a new tab for verification.
        After the user clicks "Allow", the page says "close this page and return
        to the original page".  The LLM may miss the CLOSE_PAGE action, leaving
        the tab open.  This fallback detects such confirmation pages and closes
        them so subsequent workflow blocks see the original page.
        """
        context = skyvern_context.current()
        if not context:
            return

        if not context.has_magic_link_page(task.task_id):
            return

        page = context.magic_link_pages[task.task_id]

        try:
            visible_text = (await page.inner_text("body", timeout=5000)).lower()
        except Exception:
            LOG.warning(
                "Failed to read magic link page content, skipping auto-close",
                task_id=task.task_id,
                exc_info=True,
            )
            return

        matched_signal = next(
            (signal for signal in self.MAGIC_LINK_CLOSE_SIGNALS if signal in visible_text),
            None,
        )
        if matched_signal is None:
            LOG.debug(
                "Magic link page does not contain close signals, keeping open",
                task_id=task.task_id,
                page_url=page.url,
            )
            return

        LOG.info(
            "Magic link confirmation page detected, auto-closing",
            task_id=task.task_id,
            page_url=page.url,
            matched_signal=matched_signal,
        )
        try:
            async with asyncio.timeout(5):
                await page.close()
        except Exception:
            # Intentionally keep the stale reference so the next completed step
            # retries the close.  Eventually page.is_closed() will return True
            # and the entry will be cleaned up at the top of this method.
            LOG.warning(
                "Failed to close magic link page, will retry on next step",
                task_id=task.task_id,
                exc_info=True,
            )
            return

        context.magic_link_pages.pop(task.task_id, None)
        LOG.info(
            "Magic link page closed successfully",
            task_id=task.task_id,
        )

    async def post_cache_step_execution(self, task: Task, step: Step) -> None:
        return

    async def post_code_block_execution(self, task: Task, step: Step, *, is_first_successful_execution: bool) -> None:
        """Billing seam for a code block's container task, called only after a successful execution.
        is_first_successful_execution is True the first time the block's label reaches this hook in a run attempt."""
        return

    async def post_agent_step_execution(
        self, organization_id: str | None, workflow_run_id: str, workflow_run_block_id: str, decisions: int
    ) -> None:
        """Billing seam for an agent block's own tool calls, called once per block run; must not raise."""
        return

    async def wait_for_challenge_solver(self, page: Page) -> None:
        """Wait for a cloud-managed challenge solver if one is attached to the page."""
        return None

    async def on_step_scrape_persisted(self, task: Task, step: Step, scraped_page: ScrapedPage) -> None:
        """Called once a step's scrape artifacts are persisted; must not raise or block the step."""
        return None

    def should_capture_scrape_origin(self, url: str) -> bool:
        """Whether a scrape of the page at ``url`` also captures its origin for on_step_scrape_persisted: a DOM change
        witness, the html read with its tree and the origin binding. Only True opts in; must not block."""
        return False

    async def should_shadow_extraction_cache_hit(self, task: Task) -> bool:
        """Cloud-overridable sample gate for extract-information shadow mode. OSS no-op."""
        return False

    async def collect_virtualized_grid_rows(self, *, task: Task, page: Page) -> str | None:
        """Harvest the complete row set of a server-windowed virtualized data grid and
        serialize it for prompt injection, or None when no such grid is present or
        collection is disabled. OSS no-op; a deployment may override with a
        framework-specific collector."""
        return None

    def build_workflow_schedule_id(self, workflow_schedule_id: str) -> str | None:
        """Return the backend-specific schedule id used by the execution engine.

        OSS uses a deterministic local backend id. Cloud overrides this to derive
        a Temporal schedule id.
        """
        return f"local-wf-sched-{workflow_schedule_id}"

    async def upsert_workflow_schedule(
        self,
        backend_schedule_id: str,
        organization_id: str,
        workflow_permanent_id: str,
        workflow_schedule_id: str,
        cron_expression: str | None,
        timezone: str,
        enabled: bool,
        parameters: dict[str, Any] | None = None,
        max_elapsed_time_minutes: int | None = None,
        interval_seconds: int | None = None,
        first_fire_at: datetime | None = None,
        run_at: datetime | None = None,
    ) -> None:
        """Upsert a cron, interval or one-time schedule with the execution backend (e.g. Temporal).

        OSS base is a no-op because the local scheduler scans the database.
        Cloud overrides this to register the schedule with Temporal.
        Implementations must be idempotent.
        """
        return None

    async def set_workflow_schedule_enabled(self, backend_schedule_id: str, enabled: bool) -> None:
        """Pause or resume a schedule on the execution backend. OSS no-op."""
        return None

    async def delete_workflow_schedule(self, backend_schedule_id: str) -> None:
        """Delete a schedule from the execution backend. OSS no-op."""
        return None

    async def calculate_workflow_run_total_cost(
        self,
        organization_id: str | None,
        credits_used: int,
        cached_credits_used: int,
    ) -> float | None:
        """Compute the user-facing ``total_cost`` for a workflow run. OSS returns None."""
        return None

    async def captcha_solving_available(self, organization_id: str | None, url: str | None) -> bool:
        """Whether a captcha on this page could be solved without a person."""
        return False

    async def running_captcha_token_requests(self, page: Page) -> list[float] | None:
        """How many seconds ago the page made each captcha token request that still runs, longest first. None when the
        page could not be read."""
        return []

    async def auto_solve_captchas(self, page: Page) -> bool:
        """Proactively detect and solve captchas on the current page.
        Returns True if a captcha was detected and solved.
        Cloud override provides actual solving; OSS base is a no-op."""
        return False

    async def solver_extension_check(
        self, page: Page, *, time_limit: SolverTimeLimit | None = None
    ) -> SolverExtensionCheck | None:
        """What the solver extension found and did on this page, or None when the deployment has none. Exceptions
        reach the caller. ``time_limit`` is the caller's own, which a check may extend."""
        return None

    async def page_after_challenge(self, page: Page) -> SolverExtensionCheck | None:
        """What is on the page now, after a look at its challenge that did not finish: the challenge (``found``), the
        page without it (``landed_on``), or neither when the page could not be read. None when the deployment does not
        read it."""
        return None

    async def solve_recaptcha_token(
        self,
        page: Page,
        *,
        organization_id: str | None = None,
        workflow_run_id: str | None = None,
        browser_session_id: str | None = None,
    ) -> bool | None:
        """Solve and apply a reCAPTCHA token; None when no token was requested. OSS has no solver client."""
        return None

    async def detect_vendor_challenge(self, page: Page | RecordingPage) -> ChallengeVendor | None:
        """The vendor whose challenge page this is, detect-only; raises when the page cannot be read, so an
        unreadable page is never taken for a cleared one. OSS has no vendor probe, so it never reports a read."""
        raise NotImplementedError

    async def run_vendor_challenge_handler(self, page: Page | RecordingPage, vendor: ChallengeVendor) -> None:
        """Run the deployment's handler for ``vendor``'s challenge page, keeping its own failures; the caller
        re-detects afterward rather than trusting it."""
        return None

    def build_recovery_capture_publisher(
        self,
        *,
        organization_id: str,
        download_run_id: str,
        browser_state: BrowserState | None,
        workflow_run_context: WorkflowRunContext,
        download_claim_outcome: DownloadClaimOutcome | None,
        formats: tuple[CaptureFormat, ...],
        full_page: bool,
    ) -> RecoveryCapturePublisher | None:
        """Where the Code block AI fallback publishes a page capture in ``formats``; None withholds the tool."""
        return None

    def supports_image_captcha_ocr(self) -> bool:
        """Whether read_image_captcha_text has a solver behind it. OSS has none."""
        return False

    async def image_captcha_ocr_enabled(self, organization_id: str | None = None, url: str | None = None) -> bool:
        """Whether this organization may send a captcha image to the solver right now."""
        return False

    async def read_image_captcha_text(
        self,
        image_png: bytes,
        *,
        organization_id: str | None = None,
        url: str | None = None,
    ) -> str | None:
        """Read the characters shown in an image-text captcha. OSS has no OCR solver."""
        return None

    def captcha_solver_lifecycle_scope(self, page: Page | RecordingPage) -> AbstractAsyncContextManager[None]:
        """Async scope entered exactly once around a captcha-solve ladder invocation.

        A deployment can bind a page-scoped solver lifecycle for the duration of the solve and always
        release it on exit; the OSS base is a no-op so a self-hosted build behaves exactly as before.
        """
        return nullcontext()

    def challenge_solve_recording(
        self,
        client: str,
        *,
        page: Any = None,
        task: Any = None,
        organization_id: str | None = None,
        task_id: str | None = None,
        workflow_run_id: str | None = None,
        browser_session_id: str | None = None,
    ) -> AbstractContextManager[ChallengeSolveRecord]:
        """Synchronous scope around one canonical challenge-solve call, yielding the record the call site fills in.

        A deployment schedules its solve-ledger writes here without awaiting them; the scope must never alter the
        call's result or exception. OSS records nothing."""
        return nullcontext(ChallengeSolveRecord())

    def is_custom_hosted_hcaptcha_frame_url(self, url: str) -> bool:
        """Whether a deployment recognizes this widget frame for failure reporting."""
        return False

    def resolve_captcha_solver_extension_timeout(self, page: Page | RecordingPage, default_timeout: float) -> float:
        """The wait budget for the direct ladder's solver-extension arm, resolved inside the solver scope.

        OSS returns the ladder's own default unchanged. A deployment whose solver runs a longer out-of-band
        verification while engaged overrides this to widen the window so a slow legitimate solve is not cut off.
        """
        return default_timeout

    async def recaptcha_challenge_solver_active(self, page: Page | RecordingPage) -> bool:
        """Whether a deployment solver is working reCAPTCHA image challenges on this page, so the direct ladder waits
        for a challenge its click opened instead of resetting it. OSS has no such solver."""
        return False

    async def is_captcha_solver_completion_confirmed(self, page: Page | RecordingPage, default_result: bool) -> bool:
        """Confirm a direct-ladder arm's own success verdict against a deployment's completion truth; OSS
        returns it unchanged. A vendor override narrows it (a token seeded while the challenge is still open
        is not yet a real completion) so the solver scope is not disarmed early."""
        return default_result

    async def member_display_name(self, organization_id: str, user_id: str) -> str | None:
        return None

    async def google_credential_access(
        self,
        organization_id: str,
        action: Literal["list", "use", "manage", "claim"],
        *,
        credential_id: str | None = None,
        authorization_context: GoogleCredentialAuthorizationContext | None = None,
    ) -> GoogleCredentialAccess | None:
        return None

    async def authorize_google_credential(
        self,
        organization_id: str,
        credential_id: str,
        action: Literal["list", "use", "manage", "revoke_departed_owner"],
        context: GoogleCredentialAuthorizationContext,
    ) -> GoogleCredentialAuthorization:
        return GoogleCredentialAuthorization(GoogleCredentialAccessDecision.SHARED, credential_id)

    async def invalidate_google_client_config(
        self, organization_id: str, context: GoogleCredentialAuthorizationContext
    ) -> int:
        raise NotImplementedError

    async def make_google_credential_personal(self, organization_id: str, credential_id: str) -> bool:
        return False

    async def share_google_credential(
        self, organization_id: str, credential_id: str
    ) -> Literal["shared", "already"] | None:
        return None

    async def can_share_google_credentials(self, organization_id: str) -> bool:
        return False

    async def can_make_google_credentials_personal(self, organization_id: str) -> bool:
        return False

    async def revoke_departed_google_credential(self, organization_id: str, credential_id: str) -> bool:
        return False

    async def count_google_client_config_impact(self, organization_id: str, client_id: str | None) -> int:
        return await app.DATABASE.google_oauth.count_active_mismatched_client(organization_id, client_id)

    async def google_client_config_affected_ids(self, organization_id: str, client_id: str | None) -> list[str]:
        return await app.DATABASE.google_oauth.list_active_mismatched_client_ids(organization_id, client_id)

    def google_oauth_cache(self) -> BaseCache:
        """Token-cache authority for refresh and invalidation."""
        return app.CACHE

    def google_oauth_lock(
        self, name: str, *, wait: int, lease: int, cache: BaseCache | None = None
    ) -> AsyncLock | AbstractAsyncContextManager[None]:
        authority = self.google_oauth_cache() if cache is None else cache
        get_lock = getattr(authority, "get_lock", None)
        if get_lock is None:
            return NoopLock(name)
        return get_lock(name, blocking_timeout=wait, timeout=lease)

    def google_client_config_requires_shared_lock(self) -> bool:
        return False

    async def apply_google_client_config(
        self, organization_id: str, client_id: str | None, config_payload: str | None
    ) -> tuple[int, list[str]]:
        if config_payload is None:
            changed = await app.DATABASE.organizations.invalidate_org_auth_tokens(
                organization_id=organization_id, token_type=OrganizationAuthTokenType.google_oauth_client_config
            )
        else:
            await app.DATABASE.organizations.replace_org_auth_token(
                organization_id=organization_id,
                token_type=OrganizationAuthTokenType.google_oauth_client_config,
                token=config_payload,
                encrypted_method=DEFAULT_ENCRYPT_METHOD,
            )
            changed = 1
        flipped = await app.DATABASE.google_oauth.mark_active_mismatched_client_as_error(
            organization_id=organization_id,
            new_client_id=client_id,
            now=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        return changed, flipped

    async def resolve_google_credential_id(self, organization_id: str, credential_id: str) -> str:
        """Accept a Google connection name or account email wherever a credential id is expected.

        The id is not surfaced outside the block editor's dropdown, so blocks written by hand or by
        an agent carry the connection's name instead. An unresolvable reference passes through so
        the caller's own not-found handling still runs.
        """
        try:
            return await google_oauth_service.resolve_credential_reference(organization_id, credential_id)
        except Exception:
            LOG.warning(
                "Failed to resolve Google connection reference",
                organization_id=organization_id,
                exc_info=True,
            )
            return credential_id

    async def get_or_mint_google_access_token(
        self,
        organization_id: str,
        credential_id: str,
        mint: Callable[[], Awaitable[str]],
        *,
        lock_wait_seconds: int = google_oauth_service.GOOGLE_ACCESS_TOKEN_CACHE_LOCK_BLOCKING_TIMEOUT_SECONDS,
        rejected_token: str | None = None,
        authorization_context: GoogleCredentialAuthorizationContext | None = None,
        required_scopes: list[str] | tuple[str, ...] | None = None,
    ) -> str:
        """Read-through access-token cache keyed on a stored credential id; ``mint`` errors propagate.
        A cached ``rejected_token`` is a miss, and a miss waits at most ``lock_wait_seconds`` for another minter."""
        return await mint()

    async def refresh_google_credential(
        self,
        organization_id: str,
        credential_id: str,
        operation: Callable[[], Awaitable[google_oauth_service.GoogleRefreshResult]],
        *,
        required_scopes: Sequence[str],
    ) -> google_oauth_service.GoogleRefreshResult:
        return await operation()

    async def get_google_sheets_credentials(
        self,
        organization_id: str,
        credential_id: str,
    ) -> str | None:
        result = await google_tokens.resolve_google_access_token(
            organization_id,
            credential_id,
            cache_hook=self.get_or_mint_google_access_token,
            resolve_reference=self.resolve_google_credential_id,
        )
        if result.status == google_tokens.GoogleTokenStatus.ENCRYPTION_NOT_CONFIGURED:
            LOG.error(
                "Google credential encryption is not configured; operators must enable ENABLE_ENCRYPTION",
                organization_id=organization_id,
                credential_id=result.credential_id,
            )
        elif result.status not in (
            google_tokens.GoogleTokenStatus.READY,
            google_tokens.GoogleTokenStatus.RECONNECT_REQUIRED,
        ):
            LOG.error(
                "Failed to get Google Sheets credentials",
                organization_id=organization_id,
                credential_id=result.credential_id,
            )
        return result.access_token

    async def microsoft_credential_access(
        self,
        organization_id: str,
        action: Literal["list", "use", "manage"],
        *,
        credential_id: str | None = None,
        authorization_context: GoogleCredentialAuthorizationContext | None = None,
    ) -> MicrosoftCredentialAccess | None:
        """None leaves access organization-wide here; a cloud override that returns None denies it."""
        return None

    async def authorize_microsoft_credential(
        self, organization_id: str, credential_id: str, context: GoogleCredentialAuthorizationContext | None = None
    ) -> GoogleCredentialAuthorization:
        """Whether the request or run may use this Microsoft account, for every account except Power BI."""
        return GoogleCredentialAuthorization(GoogleCredentialAccessDecision.SHARED, credential_id)

    async def can_share_microsoft_credentials(self, organization_id: str) -> bool:
        return False

    async def share_microsoft_credential(
        self, organization_id: str, credential_id: str
    ) -> Literal["shared", "already"] | None:
        return None

    async def make_microsoft_credential_personal(self, organization_id: str, credential_id: str) -> bool:
        return False

    async def revoke_departed_microsoft_credential(self, organization_id: str, credential_id: str) -> bool:
        return False

    async def outlook_trigger_email(
        self, organization_id: str, workflow_run_id: str, credential_id: str
    ) -> OutlookTriggerEmail | None:
        return None

    async def get_microsoft_credentials(
        self,
        organization_id: str,
        credential_id: str,
        required_scopes: list[str] | None = None,
        connection_id: str | None = None,
        initiating_user_id: str | None = None,
        custody_mode: str | None = None,
        *,
        scope_profile: str | None = None,
        principal: RequestPrincipal | None = None,
        force_refresh: bool = False,
        workflow_run_id: str | None = None,
        authorization_context: GoogleCredentialAuthorizationContext | None = None,
    ) -> str | None:
        # The SDK has no token cache, run-owner lookup or account sharing.
        del force_refresh, workflow_run_id, authorization_context
        powerbi_profile = microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ
        if scope_profile not in (
            None,
            microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL,
            powerbi_profile,
        ):
            return None
        is_powerbi = scope_profile == powerbi_profile
        authenticated_user_id = human_user_id(principal, organization_id) if is_powerbi else None
        if is_powerbi and (
            authenticated_user_id is None or (connection_id is not None and connection_id != credential_id)
        ):
            return None
        scopes_to_require = list(required_scopes or [])
        if is_powerbi and not microsoft_oauth_service.has_required_scopes(scopes_to_require, ["Dataset.Read.All"]):
            scopes_to_require.append("Dataset.Read.All")
        try:
            secrets = await microsoft_oauth_service.load_credential_secrets(
                organization_id=organization_id,
                credential_id=credential_id,
                scope_profile=scope_profile,
                authenticated_user_id=authenticated_user_id,
            )
            if scopes_to_require and not microsoft_oauth_service.has_required_scopes(secrets.scopes, scopes_to_require):
                LOG.info(
                    "Microsoft OAuth credential missing required scopes",
                    organization_id=organization_id,
                    credential_id=credential_id,
                    required_scopes=scopes_to_require,
                )
                return None
            return await microsoft_oauth_service.refresh_and_rotate(
                organization_id=organization_id,
                credential_id=credential_id,
                credential_secrets=secrets,
                connection_id=None if is_powerbi else connection_id,
                initiating_user_id=None if is_powerbi else initiating_user_id,
                custody_mode=None if is_powerbi else custody_mode,
            )
        except microsoft_oauth_service.MicrosoftOAuthAccessDenied:
            return None
        except Exception:
            LOG.exception(
                "Failed to get Microsoft credentials",
                organization_id=organization_id,
                credential_id=credential_id,
            )
            return None

    async def execute_powerbi_query_for_run(
        self,
        *,
        organization_id: str,
        workflow_run_id: str,
        workflow_run_block_id: str,
        connection_id: str,
        hop_token: str | None = None,
        dataset_id: str,
        query: str,
        max_rows: int = 1_000,
    ) -> list[dict[str, object]]:
        """Power BI reads require Cloud's persisted-run identity and audited execution facade."""
        raise NotImplementedError("Power BI workflow queries are only supported in Skyvern Cloud")

    async def ensure_powerbi_queries_available(self, organization_id: str) -> None:
        raise NotImplementedError("Power BI workflow queries are only supported in Skyvern Cloud")

    async def get_google_workspace_credentials(
        self,
        organization_id: str,
        credential_id: str,
        required_scopes: list[str] | None = None,
        rejected_token: str | None = None,
    ) -> Credentials | None:
        result = await google_tokens.resolve_google_credentials(
            organization_id,
            credential_id,
            required_scopes=required_scopes,
            resolve_reference=self.resolve_google_credential_id,
        )
        if result.status == google_tokens.GoogleTokenStatus.MISSING_SCOPE:
            LOG.info(
                "Google OAuth credential missing required scopes",
                organization_id=organization_id,
                credential_id=result.credential_id,
                required_scopes=required_scopes,
            )
        elif result.status == google_tokens.GoogleTokenStatus.ENCRYPTION_NOT_CONFIGURED:
            LOG.error(
                "Google credential encryption is not configured; operators must enable ENABLE_ENCRYPTION",
                organization_id=organization_id,
                credential_id=result.credential_id,
            )
        elif result.status not in (
            google_tokens.GoogleTokenStatus.READY,
            google_tokens.GoogleTokenStatus.RECONNECT_REQUIRED,
        ):
            LOG.error(
                "Failed to get Google Workspace credentials",
                organization_id=organization_id,
                credential_id=result.credential_id,
            )
        return result.credentials

    def get_extra_email_otp_sources(self) -> list[EmailOTPSource]:
        """Email code sources a deployment adds after the built-in inbox sources."""
        return []

    async def get_private_email_recipient(self, organization_id: str, workflow_run_id: str) -> str | None:
        """Return an address only the sender of this run's verification email can know."""
        return None

    async def get_otp_value_from_email(
        self,
        *,
        organization_id: str,
        totp_identifier: str,
        workflow_id: str | None = None,
        workflow_run_id: str | None = None,
        created_after: datetime | None = None,
        expected_otp_type: OTPType | None = None,
        context: EmailOTPVerificationContext | None = None,
    ) -> OTPValue | None:
        """Find an OTP in connected email inboxes (all configured sources) for a single polling window."""
        if "@" not in totp_identifier:
            return None

        from skyvern.forge.sdk.schemas.totp_codes import OTPType
        from skyvern.services.otp_service import (
            looks_like_magic_link,
            parse_otp_login,
        )

        lookup_context = context or EmailOTPVerificationContext()
        sources = build_email_otp_sources(self)
        async with httpx.AsyncClient(timeout=20.0) as client:
            for source in sources:
                source_context = lookup_context.for_source(source.name)
                if source.name == "gmail":
                    source_context.get_private_recipient = (
                        partial(self.get_private_email_recipient, organization_id, workflow_run_id)
                        if workflow_run_id and lookup_context.spam_sender_site
                        else None
                    )
                now = datetime.now(timezone.utc)
                credential_cache_age = (
                    (now - source_context.credential_ids_loaded_at).total_seconds()
                    if source_context.credential_ids_loaded_at
                    else None
                )
                if (
                    source_context.credential_ids is None
                    or credential_cache_age is None
                    or credential_cache_age >= EMAIL_OTP_CREDENTIAL_REFRESH_INTERVAL_SECONDS
                ):
                    # Marked before the await so a cancelled refresh is not mistaken for a
                    # completed one; CancelledError bypasses the handler below.
                    source_context.credential_list_refresh_failed = True
                    try:
                        source_context.credential_ids = await source.list_credential_ids(
                            organization_id, source_context
                        )
                        source_context.credential_ids_loaded_at = now
                        source_context.credential_list_refresh_failed = False
                        source_context.failed_credential_ids &= set(source_context.credential_ids)
                        source_context.completed_credential_ids &= set(source_context.credential_ids)
                    except Exception:
                        LOG.warning("Failed to list email OTP credentials", source=source.name, exc_info=True)
                        continue

                for credential_id in source_context.credential_ids or []:
                    last_searched_at = source_context.last_searched_at_by_credential.get(credential_id)
                    if (
                        last_searched_at
                        and (now - last_searched_at).total_seconds() < EMAIL_OTP_SEARCH_INTERVAL_SECONDS
                    ):
                        continue
                    source_context.last_searched_at_by_credential[credential_id] = now
                    try:
                        candidates = await source.search_recent_otp_messages(
                            organization_id=organization_id,
                            credential_id=credential_id,
                            totp_identifier=totp_identifier,
                            created_after=created_after,
                            max_results=EMAIL_OTP_MAX_RESULTS,
                            context=source_context,
                            client=client,
                        )
                    except EmailOTPSearchError as exc:
                        source_context.failed_credential_ids.add(credential_id)
                        LOG.warning(
                            "Email OTP lookup failed",
                            source=source.name,
                            credential_id=credential_id,
                            status=exc.status,
                            code=exc.code,
                        )
                        continue
                    except Exception:
                        source_context.failed_credential_ids.add(credential_id)
                        LOG.warning(
                            "Unexpected email OTP lookup failure",
                            source=source.name,
                            credential_id=credential_id,
                            exc_info=True,
                        )
                        continue

                    source_context.failed_credential_ids.discard(credential_id)
                    source_context.completed_credential_ids.add(credential_id)
                    for candidate in candidates:
                        if source_context.has_seen_message(credential_id, candidate.message_id):
                            continue
                        # Marked before the await so a wait cancelled mid-parse still shows the
                        # message reached the parser; CancelledError bypasses the handler below.
                        source_context.unreadable_message_keys.add((credential_id, candidate.message_id))
                        try:
                            otp_value = await parse_otp_login(
                                candidate.content,
                                organization_id,
                                enforced_otp_type=expected_otp_type,
                            )
                        except Exception as exc:
                            LOG.warning(
                                "Failed to parse email OTP candidate",
                                source=source.name,
                                credential_id=credential_id,
                                message_id=candidate.message_id,
                                exception_type=type(exc).__name__,
                            )
                            continue
                        source_context.unreadable_message_keys.discard((credential_id, candidate.message_id))
                        source_context.remember_message(credential_id, candidate.message_id)
                        if otp_value is None and expected_otp_type is OTPType.TOTP:
                            # An enforced parse reports "not found" rather than the type it did see,
                            # so a link arriving for a code-verb call is only visible by its shape.
                            if looks_like_magic_link(candidate.content):
                                lookup_context.observed_otp_types.add(OTPType.MAGIC_LINK)
                        if (
                            otp_value
                            and expected_otp_type is not None
                            and otp_value.get_otp_type() != expected_otp_type
                        ):
                            lookup_context.observed_otp_types.add(otp_value.get_otp_type())
                            continue
                        if otp_value:
                            try:
                                # Persist only the resolved OTP value to avoid retaining raw email bodies.
                                await app.DATABASE.otp.create_otp_code(
                                    organization_id,
                                    normalize_identifier_if_email(totp_identifier),
                                    otp_value.value,
                                    otp_value.value,
                                    otp_value.get_otp_type(),
                                    workflow_id=workflow_id,
                                    workflow_run_id=workflow_run_id,
                                    source=source.name,
                                )
                            except Exception:
                                LOG.warning(
                                    "Failed to persist email OTP code",
                                    source=source.name,
                                    credential_id=credential_id,
                                    exc_info=True,
                                )
                            return otp_value

        return None

    async def ensure_sheet_tab(
        self,
        *,
        access_token: str,
        spreadsheet_id: str,
        title: str,
    ) -> int | None:
        """Ensure a sheet tab with the given title exists in the spreadsheet."""
        try:
            tab = await google_sheets_service.create_sheet_tab(
                access_token=access_token,
                spreadsheet_id=spreadsheet_id,
                title=title,
            )
            return tab.sheet_id
        except google_sheets_service.GoogleSheetsAPIError as exc:
            if exc.status == 400 and exc.code in {"duplicate", "duplicateSheetTitle"}:
                return None
            raise

    async def google_sheets_values_get(
        self,
        *,
        access_token: str,
        spreadsheet_id: str,
        ranges: str,
        fields: str | None = None,
    ) -> dict[str, Any] | None:
        return await google_sheets_service.values_get(
            access_token=access_token,
            spreadsheet_id=spreadsheet_id,
            ranges=ranges,
            fields=fields,
        )

    async def google_sheets_values_append(
        self,
        *,
        access_token: str,
        spreadsheet_id: str,
        range_: str,
        values: list[list[Any]],
        insert_data_option: str = "INSERT_ROWS",
    ) -> dict[str, Any] | None:
        return await google_sheets_service.values_append(
            access_token=access_token,
            spreadsheet_id=spreadsheet_id,
            range_=range_,
            values=values,
            insert_data_option=insert_data_option,
        )

    async def google_sheets_values_update(
        self,
        *,
        access_token: str,
        spreadsheet_id: str,
        range_: str,
        values: list[list[Any]],
    ) -> dict[str, Any] | None:
        return await google_sheets_service.values_update(
            access_token=access_token,
            spreadsheet_id=spreadsheet_id,
            range_=range_,
            values=values,
        )

    async def google_sheets_batch_update(
        self,
        *,
        access_token: str,
        spreadsheet_id: str,
        requests: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        return await google_sheets_service.batch_update(
            access_token=access_token,
            spreadsheet_id=spreadsheet_id,
            requests=requests,
        )

    async def google_sheets_get_sheet_id(
        self,
        *,
        access_token: str,
        spreadsheet_id: str,
        sheet_title: str,
    ) -> int | None:
        return await google_sheets_service.get_sheet_id_by_title(
            access_token=access_token,
            spreadsheet_id=spreadsheet_id,
            sheet_title=sheet_title,
        )

    async def google_sheets_get_grid_properties(
        self,
        *,
        access_token: str,
        spreadsheet_id: str,
        sheet_title: str,
    ) -> Any | None:
        return await google_sheets_service.get_sheet_grid_properties(
            access_token=access_token,
            spreadsheet_id=spreadsheet_id,
            sheet_title=sheet_title,
        )

    async def google_sheets_get_grid_properties_by_id(
        self,
        *,
        access_token: str,
        spreadsheet_id: str,
        sheet_id: int,
    ) -> Any | None:
        return await google_sheets_service.get_sheet_grid_properties_by_id(
            access_token=access_token,
            spreadsheet_id=spreadsheet_id,
            sheet_id=sheet_id,
        )

    async def generate_async_operations(
        self,
        organization: Organization,
        task: Task,
        page: Page,
    ) -> list[AsyncOperation]:
        return []

    def cleanup_element_tree_factory(
        self,
        task: Task | None = None,
        step: Step | None = None,
        engine_selection: BrowserEngineSelection | None = UNSET_SELECTION,
    ) -> CleanupElementTreeFunc:
        MAX_ELEMENT_CNT = settings.SVG_MAX_PARSING_ELEMENT_CNT
        if engine_selection is UNSET_SELECTION:
            engine_selection = _resolve_engine_selection(task)
        # Shared by every batch this callback converts, so overlapping calls on one page still queue one capture.
        css_shape_screenshot_admission = asyncio.Semaphore(1)

        @traced(name="skyvern.agent.cleanup_element_tree")
        async def cleanup_element_tree_func(frame: Page | Frame, url: str, element_tree: list[dict]) -> list[dict]:
            """
            Remove rect and attribute.unique_id from the elements.
            The reason we're doing it is to
            1. reduce unnecessary data so that llm get less distrction
            TODO later: 2. reduce tokens sent to llm to save money
            :param elements: List of elements to remove xpaths from.
            :return: List of elements without xpaths.
            """
            context = skyvern_context.ensure_context()
            svg_css_converter_llm_api_handler = None
            if settings.ENABLE_CSS_SVG_PARSING and _svg_css_converter_llm_api_handler_available():
                svg_css_converter_llm_api_handler = _get_org_aware_svg_css_converter_llm_api_handler()
            # All organizations share the stored descriptions of icons, and one can repeat a text of the page.
            shared = self.may_record_runs(context.organization_id)
            # page won't be in the context.frame_index_map, so the index is going to be 0
            skyvern_frame = await SkyvernFrame.create_instance(frame=frame, engine_selection=engine_selection)
            current_frame_index = context.frame_index_map.get(frame, 0)

            queue = []
            element_cnt = 0
            eligible_svgs = []  # List to store eligible SVGs and their frames
            eligible_css_shapes = []  # List to store eligible CSS shapes for parallel conversion

            for element in element_tree:
                queue.append(element)

            while queue:
                queue_ele = queue.pop(0)

                element_cnt += 1
                if element_cnt == MAX_ELEMENT_CNT:
                    LOG.debug(f"Element reached max count {MAX_ELEMENT_CNT}, will stop converting svg and css element.")
                disable_conversion = element_cnt > MAX_ELEMENT_CNT
                if svg_css_converter_llm_api_handler is None:
                    disable_conversion = True

                if queue_ele.get("frame_index") != current_frame_index:
                    new_frame = next(
                        (k for k, v in context.frame_index_map.items() if v == queue_ele.get("frame_index")), frame
                    )
                    skyvern_frame = await SkyvernFrame.create_instance(
                        frame=new_frame,
                        engine_selection=engine_selection,
                    )
                    current_frame_index = queue_ele.get("frame_index", 0)

                _remove_rect(queue_ele)

                # Check SVG eligibility and store for later conversion
                if await _check_svg_eligibility(skyvern_frame, queue_ele, task, step, always_drop=disable_conversion):
                    eligible_svgs.append((queue_ele, skyvern_frame))

                if not disable_conversion and _should_css_shape_convert(element=queue_ele):
                    eligible_css_shapes.append((queue_ele, skyvern_frame))

                # TODO: we can come back to test removing the unique_id
                # from element attributes to make sure this won't increase hallucination
                # _remove_unique_id(queue_ele)
                if "children" in queue_ele:
                    queue.extend(queue_ele["children"])

            if eligible_css_shapes and task and step:
                await asyncio.gather(
                    *[
                        _convert_css_shape_to_string(
                            skyvern_frame=sf,
                            element=elem,
                            task=task,
                            step=step,
                            llm_api_handler=svg_css_converter_llm_api_handler,
                            screenshot_admission=css_shape_screenshot_admission,
                            shared=shared,
                        )
                        for elem, sf in eligible_css_shapes
                    ]
                )

            if eligible_svgs:
                svg_cache_inputs: dict[int, tuple[str, str]] = {}

                def cache_key(element: dict) -> str:
                    inputs = _svg_cache_inputs(element)
                    svg_cache_inputs[id(element)] = inputs
                    return inputs[1]

                async def convert_svg(element: dict) -> None:
                    svg_html, svg_key = svg_cache_inputs.get(id(element), (None, None))
                    await _convert_svg_to_string(
                        element,
                        task,
                        step,
                        svg_html=svg_html,
                        svg_key=svg_key,
                        llm_api_handler=svg_css_converter_llm_api_handler,
                        shared=shared,
                    )

                svg_representatives, svg_duplicates = _partition_svgs_by_cache_key(
                    [element for element, _frame in eligible_svgs],
                    key_fn=cache_key,
                )
                await asyncio.gather(*[convert_svg(element) for element in svg_representatives])
                if svg_duplicates:
                    await asyncio.gather(*[convert_svg(element) for element in svg_duplicates])

            return element_tree

        return cleanup_element_tree_func

    async def has_code_block_access(self, organization_id: str | None = None) -> bool:
        return settings.CODE_BLOCK_MODE is CodeBlockMode.enabled

    async def validate_code_block(self, organization_id: str | None = None) -> None:
        if not await self.has_code_block_access(organization_id):
            raise DisabledBlockExecutionError("CodeBlock is disabled")

    # TODO: Remove these methods if nothing calls them after verifying in production
    async def _post_action_execution(self, action: Action) -> None:
        """Post-action hook - now a no-op.

        Script generation moved to block-level via _generate_pending_script_for_block() in service.py.
        """

    async def session_downloads(
        self, *, organization_id: str, browser_session_id: str, run_id: str
    ) -> list[SessionDownload]:
        """The run's downloads that the browser session has begun and not stored, or has refused."""
        return []

    async def post_action_execution(self, action: Action) -> None:
        pass

    async def deliver_webhook(
        self,
        url: str,
        payload: str,
        headers: dict[str, str],
        timeout_seconds: float = WORKFLOW_WEBHOOK_HTTP_TIMEOUT_SECONDS,
        organization_id: str | None = None,
        run_id: str | None = None,
        resolved_ips: tuple[str, ...] | None = None,
        attempts: WebhookDeliveryAttempts | None = None,
    ) -> httpx.Response:
        """Deliver a webhook POST request to *url*.

        Returns the upstream ``httpx.Response``.  Cloud override routes NAT-org
        traffic through the egress proxy so it egresses from a static IP, and
        records the proxy-hop connects it retries on ``attempts``.

        ``resolved_ips`` pins the connection to addresses the caller already validated,
        closing the DNS-rebinding window between validation and connect.
        """
        async with bound_webhook_request(attempts, timeout_seconds), pinned_ip_client(resolved_ips) as client:
            async with client.stream(
                "POST",
                url,
                content=payload,
                headers=_bounded_response_headers(headers),
                timeout=httpx.Timeout(timeout_seconds),
            ) as response:
                body, _ = await aiohttp_helper.read_httpx_response_body_limited(response, OUTBOUND_RESPONSE_LIMIT_BYTES)
                return aiohttp_helper.buffered_httpx_response(response, body)

    async def relay_http_request_hop(
        self,
        *,
        organization_id: str | None = None,
        method: str,
        target_url: str,
        headers: dict[str, str] | None = None,
        data: Any | None = None,
        json_data: dict[str, Any] | None = None,
        files: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        timeout_seconds: float,
        response_limit_bytes: int,
        resolved_ips: Callable[[], tuple[str, ...]],
    ) -> GuardedHTTPHopResponse | None:
        """Relay one validated HTTP hop in Cloud; OSS keeps its guarded direct transport."""
        return None

    @asynccontextmanager
    async def relay_http_download_hop(
        self,
        *,
        organization_id: str | None = None,
        target_url: str,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        timeout_seconds: float,
        response_limit_bytes: int,
        resolved_ips: Callable[[], tuple[str, ...]],
    ) -> AsyncIterator[GuardedHTTPHopStream | None]:
        """Stream one validated download hop in Cloud; OSS keeps its guarded direct transport."""
        yield None

    async def post_totp_verification_request(
        self,
        url: str,
        payload: str,
        headers: dict[str, str],
        timeout_seconds: float = 30.0,
        organization_id: str | None = None,
        resolved_ips: tuple[str, ...] | None = None,
        method: str = "POST",
    ) -> TOTPVerificationResponse:
        # Redirects are left to the caller, which validates and pins each hop. httpx timeouts are per
        # operation, so a slow-drip endpoint needs the outer cap to stay within the budget.
        try:
            async with asyncio.timeout(timeout_seconds), pinned_ip_client(resolved_ips) as client:
                async with client.stream(
                    method,
                    url,
                    content=payload or None,
                    headers=_bounded_response_headers(headers),
                    timeout=httpx.Timeout(timeout_seconds),
                ) as upstream:
                    body, _ = await aiohttp_helper.read_httpx_response_body_limited(
                        upstream, OUTBOUND_RESPONSE_LIMIT_BYTES
                    )
                    response = aiohttp_helper.buffered_httpx_response(upstream, body)
                    response_text = await aiohttp_helper.decode_response_text_off_loop(
                        response.headers.get("content-type", ""), response.content
                    )
        except TimeoutError as e:
            raise httpx.ReadTimeout(f"TOTP verification request exceeded {timeout_seconds}s") from e
        return TOTPVerificationResponse(
            status_code=response.status_code,
            body=response_text,
            # Original casing, as the earlier aiohttp path returned; otp_service's Content-Type gate is case-sensitive.
            headers={key.decode("latin-1"): value.decode("latin-1") for key, value in response.headers.raw},
        )

    async def upload_file_to_customer_storage(
        self,
        file_path: str,
        destination: FileUploadDestination,
        organization_id: str | None = None,
        run_id: str | None = None,
    ) -> str:
        """Upload a single file to customer-specified cloud storage.

        Returns the customer-facing URI (``destination.customer_uri``).  The
        cloud override routes NAT-org traffic through the egress proxy so it
        egresses from a static IP; the OSS base path uploads directly via the
        AWS / Azure SDK.

        Enforces ``CUSTOMER_STORAGE_UPLOAD_MAX_BYTES`` (1 GB) regardless of
        route so the proxy pod and the customer's quota are both protected
        from runaway uploads.
        """
        await self._enforce_upload_size_cap(file_path)

        if destination.storage_type == FileStorageType.S3:
            aws_client = AsyncAWSClient(
                aws_access_key_id=destination.aws_access_key_id,
                aws_secret_access_key=destination.aws_secret_access_key,
                region_name=destination.aws_region_name,
                endpoint_url=destination.endpoint_url,
                endpoint_resolved_ips=destination.endpoint_resolved_ips,
            )
            await aws_client.upload_file_from_path(
                uri=destination.sdk_uri,
                file_path=file_path,
                raise_exception=True,
            )
            return destination.customer_uri

        if destination.storage_type == FileStorageType.AZURE:
            if not destination.azure_storage_account_name:
                raise AzureConfigurationError("Azure Storage is not configured")
            if destination.azure_uses_service_principal:
                try:
                    azure_client = app.AZURE_CLIENT_FACTORY.create_storage_client(
                        storage_account_name=destination.azure_storage_account_name,
                        service_principal=AzureClientSecretCredential(
                            tenant_id=destination.azure_tenant_id or "",
                            client_id=destination.azure_client_id or "",
                            client_secret=destination.azure_client_secret or "",
                        ),
                    )
                except ValueError as exc:
                    # azure.identity rejects a malformed tenant ID in the credential constructor.
                    raise AzureConfigurationError(f"Azure service principal settings are invalid: {exc}") from exc
            elif destination.azure_storage_account_key:
                azure_client = app.AZURE_CLIENT_FACTORY.create_storage_client(
                    storage_account_name=destination.azure_storage_account_name,
                    storage_account_key=destination.azure_storage_account_key,
                )
            else:
                raise AzureConfigurationError("Azure Storage is not configured")
            try:
                await azure_client.upload_file_from_path(destination.sdk_uri, file_path)
            except ClientAuthenticationError as exc:
                if not destination.azure_uses_service_principal:
                    raise
                raise AzureConfigurationError(
                    "Azure service principal sign-in failed: check the tenant ID, client ID and client secret"
                ) from exc
            finally:
                await azure_client.close()
            return destination.customer_uri

        if destination.storage_type == FileStorageType.GOOGLE_DRIVE:
            if not destination.google_access_token:
                raise ValueError("Google Drive destination is missing required fields")
            try:
                uploaded_file = await google_drive_service.upload_file(
                    access_token=destination.google_access_token,
                    file_path=file_path,
                    folder_id=destination.google_drive_folder_id,
                    save_as_sheet=destination.google_drive_save_as_sheet,
                )
            except google_drive_service.GoogleDriveAPIError as exc:
                explained = google_drive_service.explain_access_error(exc, operation="upload")
                if explained:
                    raise explained from None
                raise
            return uploaded_file.web_view_link or f"https://drive.google.com/file/d/{uploaded_file.id}/view"

        if destination.storage_type == FileStorageType.SFTP:
            if not destination.sftp_host or not destination.sftp_username:
                raise ValueError("SFTP destination is missing required fields")
            if not destination.sftp_password and not destination.sftp_private_key:
                raise ValueError("SFTP destination requires a password or private key")
            await sftp_service.upload_file(
                file_path=file_path,
                host=destination.sftp_host,
                port=destination.sftp_port if destination.sftp_port is not None else 22,
                username=destination.sftp_username,
                remote_path=destination.sftp_remote_path,
                password=destination.sftp_password,
                private_key=destination.sftp_private_key,
                private_key_passphrase=destination.sftp_private_key_passphrase,
                host_key=destination.sftp_host_key,
            )
            return destination.customer_uri

        raise ValueError(f"Unsupported storage type: {destination.storage_type}")

    async def download_file_from_sftp(
        self,
        *,
        output_dir: str,
        remote_path: str,
        host: str,
        port: int,
        username: str,
        password: str | None = None,
        private_key: str | None = None,
        private_key_passphrase: str | None = None,
        host_key: str | None = None,
        connect_timeout: int = 30,
    ) -> str:
        return await sftp_service.download_file(
            output_dir=output_dir,
            remote_path=remote_path,
            host=host,
            port=port,
            username=username,
            password=password,
            private_key=private_key,
            private_key_passphrase=private_key_passphrase,
            host_key=host_key,
            connect_timeout=connect_timeout,
        )

    @staticmethod
    async def _enforce_upload_size_cap(file_path: str) -> None:
        """Reject files larger than CUSTOMER_STORAGE_UPLOAD_MAX_BYTES.

        Centralized so direct and proxied paths share the same cap. Stat the
        file (fast, no IO of contents) and raise a typed exception so callers
        translate it into a clean block failure.
        """
        try:
            size = await asyncio.to_thread(os.path.getsize, file_path)
        except FileNotFoundError:
            raise
        if size > CUSTOMER_STORAGE_UPLOAD_MAX_BYTES:
            raise UploadFileMaxSizeExceeded(file_size_bytes=size, max_size_bytes=CUSTOMER_STORAGE_UPLOAD_MAX_BYTES)

    def ember_candidate_network_guard(
        self,
        browser_context: BrowserContext,
        *,
        expected_origin: str,
    ) -> AbstractAsyncContextManager[list[EmberCandidateNetworkHop]]:
        return self._unavailable_ember_candidate_network_guard(browser_context, expected_origin=expected_origin)

    @asynccontextmanager
    async def _unavailable_ember_candidate_network_guard(
        self,
        browser_context: BrowserContext,
        *,
        expected_origin: str,
    ) -> AsyncIterator[list[EmberCandidateNetworkHop]]:
        del browser_context, expected_origin
        raise RuntimeError("Ember candidate pre-connect enforcement is unavailable")
        yield []  # pragma: no cover

    def get_ember_config(self, code_block_mode: bool | None = None) -> EmberConfig | None:
        """Return an optional workflow copilot config override."""
        del code_block_mode
        return EmberConfig()

    async def ember_default_code_block_mode(self, organization_id: str | None) -> bool | None:
        """The mode for a turn whose request states none: False is agent blocks only, None lets the model
        choose per step, True is code blocks only."""
        del organization_id
        return None if settings.EMBER_CODE_BLOCK_MODE else False

    async def agent_step_enabled(self, organization_id: str | None) -> bool:
        del organization_id
        return False

    async def employees_enabled(self, organization_id: str) -> bool:
        del organization_id
        return False

    async def can_change_employee(self, principal: RequestPrincipal, created_by: str) -> bool:
        """Whether this person may change, start, pause, or remove an employee that `created_by` trained."""
        del principal, created_by
        return True

    async def remind_of_employee_questions(self, employee: StoredEmployee, questions: Sequence[StoredQuestion]) -> None:
        """Tell the person who trained this employee, or the account's admins once that person has left it, that these
        questions wait for an answer. After an error, the next job calls it again."""
        del employee, questions

    def employee_budget_used_up(self, employee: StoredEmployee, month: Month) -> None:
        """The budget has just kept a run from starting. The caller doesn't wait for what this does."""
        del employee, month

    async def followed_agents(
        self, organization_id: str, employees: Sequence[StoredEmployee]
    ) -> dict[str, list[FollowedAgent]]:
        """The agents whose results these employees read, by the id of the employee."""
        del organization_id, employees
        return {}

    async def follow_agent(
        self, principal: RequestPrincipal, employee: StoredEmployee, workflow_permanent_id: str
    ) -> None:
        """Call `agent_finished` of the employees' service after each run of this agent."""
        del principal, employee, workflow_permanent_id
        raise NotImplementedError

    async def unfollow_agents(self, employee: StoredEmployee, workflow_permanent_id: str | None = None) -> None:
        """Without an id, it follows no agent anymore."""
        del employee, workflow_permanent_id

    async def ember_desktop_machines_enabled(self, organization_id: str | None) -> bool:
        """Whether Ember may author `computer_use` blocks, which run only on the org's desktop machines."""
        del organization_id
        return False

    async def workflow_doc_editor_enabled(self, organization_id: str, user_id: str | None) -> bool:
        """Whether this person has the Doc editor, which decides if notes reach Copilot and PDF import."""
        del organization_id, user_id
        return False

    async def _resolve_ember_requested_code_block_mode(
        self,
        organization_id: str | None,
        code_block_mode: bool | None,
    ) -> bool:
        del organization_id
        # Code-first is an explicit per-request selection. Callers that omit
        # the field get plain Build instead of inheriting deployment state.
        return code_block_mode is True

    async def get_ember_config_for_request(
        self,
        organization_id: str | None = None,
        code_block_mode: bool | None = None,
    ) -> EmberConfig | None:
        """Return a request-scoped workflow copilot config override."""
        # The composer sends no mode, so the org's dial decides it; off is the rollback lever ADR-0011
        # names, taking every such turn to agent blocks only without a deploy.
        if code_block_mode is None:
            code_block_mode = await self.ember_default_code_block_mode(organization_id)
        requested_code_block_mode = await self._resolve_ember_requested_code_block_mode(
            organization_id,
            code_block_mode,
        )
        try:
            has_code_block_access = await self.has_code_block_access(organization_id)
        except Exception:
            LOG.warning(
                "Failed to resolve Ember code-block access; using non-code authoring",
                organization_id=organization_id,
                exc_info=True,
            )
            has_code_block_access = False
        effective_code_block_mode = requested_code_block_mode and has_code_block_access
        config = self.get_ember_config(effective_code_block_mode)
        if config is None:
            return None
        try:
            agent_step_enabled = await self.agent_step_enabled(organization_id)
        except Exception:
            LOG.warning(
                "Failed to resolve Ember agent_step access; leaving it unavailable",
                organization_id=organization_id,
                exc_info=True,
            )
            agent_step_enabled = False
        try:
            desktop_machines_enabled = await self.ember_desktop_machines_enabled(organization_id)
        except Exception:
            LOG.warning(
                "Failed to resolve Ember desktop machine access; leaving computer_use unavailable",
                organization_id=organization_id,
                exc_info=True,
            )
            desktop_machines_enabled = False
        config.authoring_capability = replace(
            authoring_capability_for_request(code_block_mode, has_code_block_access),
            agent_step=agent_step_enabled,
            desktop_machines=desktop_machines_enabled,
        )
        config.code_block_available = has_code_block_access
        config.effective_code_block_mode = effective_code_block_mode
        return config

    def detect_ats_platform(self, url_or_domain: str | None) -> str | None:
        """Detect if a URL belongs to a known ATS platform.

        Returns a platform key string or None.
        Override in cloud to provide platform detection.
        """
        return None

    def detect_platform_for_tagging(self, url_or_domain: str | None) -> str | None:
        """Detect a cloud platform for run tagging. OSS intentionally does not tag."""
        return None

    def match_field_to_canonical_category(self, field_label: str) -> Any:
        """Match a form field label to a canonical category for zero-LLM matching.

        Returns a CanonicalCategory object or None.
        Override in cloud to provide canonical field matching.
        """
        return None

    def get_canonical_category(self, name: str) -> Any:
        """Look up a canonical category by name.

        Returns a CanonicalCategory object or None.
        Override in cloud to provide canonical category lookup.
        """
        return None

    def try_import_static_script(self, script_path: str) -> Any | None:
        """Import the live platform module for a static (marker) pin.

        The loader calls this BEFORE exec-ing the stored script body, so marker
        pins always run the deployed module. Override in subclass for
        platform-specific import logic. Returns the loaded module, or None for
        a markerless (generated) script or a failed import.
        """
        return None

    async def static_script_module_for_run(self, workflow: Any, workflow_run: Any) -> str | None:
        """The platform module ensure_static_script would pin for this run; the loader trusts no other header."""
        return None

    def static_script_run_signatures(self, workflow: Any, loaded_module: Any) -> dict[str, str]:
        """Run signature per workflow block label for a module returned by try_import_static_script.

        The loader runs these in place of a static pin's stored signatures; a block missing here runs via the agent.
        """
        return {}

    async def ensure_static_script(
        self,
        workflow: Any,
        workflow_run: Any,
        organization_id: str,
    ) -> tuple[Any, dict[str, Any], Any] | None:
        """Ensure a static pre-built script exists in the DB for this platform.

        If the workflow targets a known platform (detected from block URLs),
        creates a pinned script in the DB from the static source file on first
        run.  On subsequent runs the cached script is returned normally.

        Returns ``(script, script_blocks_by_label, loaded_module)`` if a
        static script was created/loaded, or None if no static script applies.

        Override in cloud.  OSS returns None.
        """
        return None

    def build_ats_pipeline_block_fn(self, block: dict, ats_platform: str) -> Any:
        """Build an ATS-optimized script block for a detected platform.

        Returns a libcst FunctionDef or None.
        Override in cloud to provide the pipeline code generator.
        """
        return None

    def get_canonical_categories(self) -> list:
        """Return the list of all canonical categories.

        Returns an empty list in OSS. Override in cloud.
        """
        return []

    def get_form_field_mapper_hints(self) -> str | None:
        """Return platform-specific hints for the form-field-mapper LLM prompt.

        These hints are injected into the prompt template under
        ``{{ platform_hints }}``.  Use them to guide the LLM on
        field-to-data key mappings specific to a platform (e.g., ATS
        job applications).

        Returns None in OSS.  Override in cloud.
        """
        return None

    def get_form_field_extraction_js(self, url: str | None = None) -> str | None:
        """Return platform-specific JS to extend the base form field scanner.

        The returned JS is concatenated into the base extract_form_fields.js
        IIFE.  It can reference ``fields``, ``seen``, ``isVisible``,
        ``getLabel``, ``buildSelector``, ``buildOptionSelector``, and
        ``getGroupLabel`` defined in the base script.

        Args:
            url: Current page URL, used to select the right platform JS.

        Returns None in OSS (no platform-specific extraction).
        Override in cloud to inject platform-specific passes.
        """
        return None

    async def resolve_field_option(
        self,
        *,
        target_value: str,
        option_labels: list[str],
        option_values: list[str | None],
        field_context: Any,
        url: str | None,
        organization_id: str | None,
    ) -> FieldOptionResolution:
        """Resolve a requested field value against option labels.

        Only high-precision exact or whole-stem singular/plural matches are
        resolvable. A ``None`` match or ``fallback_to_llm=True`` means the
        caller must defer to the LLM path.
        """
        matched_index, matched_tier = match_option_exact_or_stem_with_tier(target_value, option_labels)
        if matched_index is None:
            return FieldOptionResolution(
                matched_index=None,
                matched_label=None,
                matched_value=None,
                confidence=0.0,
                fallback_to_llm=True,
                matched_tier=None,
            )

        matched_value = option_values[matched_index] if matched_index < len(option_values) else None
        return FieldOptionResolution(
            matched_index=matched_index,
            matched_label=option_labels[matched_index],
            matched_value=matched_value,
            confidence=1.0,
            fallback_to_llm=False,
            matched_tier=matched_tier,
        )

    async def fill_custom_widget(
        self,
        page: Any,
        field: dict,
        value: Any,
        label: str,
    ) -> bool | None:
        """Fill a platform-specific custom widget (e.g., hierarchical multiselect).

        Returns:
            True if the widget was filled successfully.
            False if the widget was recognized but filling failed.
            None if this field type is not a custom widget — caller should
            use default handling.

        Override in cloud to dispatch to platform-specific widget fillers.
        """
        return None

    async def validate_user_organization_membership(
        self,
        user_id: str,
        organization_id: str,
        bearer_token: str | None = None,
    ) -> bool | None:
        """Return whether the user belongs to the organization, or None when membership cannot be determined."""
        return None

    async def resolve_bearer_identity(
        self, bearer_token: str, organization_id: str, *, bearer_authenticated: bool = False
    ) -> BearerIdentityResolution:
        """Return a verified bearer identity or why it could not be resolved."""
        return BearerIdentityResolution(None, BearerIdentityStatus.identity_provider_unconfigured)

    async def mirror_organization_member(
        self,
        principal: RequestPrincipal,
        *,
        role_observed_at: datetime | None = None,
    ) -> None:
        pass

    async def on_workflow_saved(
        self,
        organization_id: str,
        edited_by: str | None,
        workflow_permanent_id: str | None = None,
        *,
        workflow: Workflow | None = None,
        version: int | None = None,
        status: WorkflowStatus | None = None,
        actor_user_id: str | None = None,
        created_via: str | None = None,
        previous_definition: WorkflowDefinition | None = None,
        previous_definition_known: bool = False,
    ) -> None:
        """Fired after a workflow is saved. Overrides must be best-effort and never raise."""
        return

    async def on_workflow_updated_by_user(
        self,
        organization_id: str,
        user_id: str | None,
        workflow: Workflow,
    ) -> None:
        """Fired after the update-agent routes save a new version. Overrides must be best-effort and never raise."""
        return

    async def on_workflow_run_completed(
        self,
        organization_id: str,
        workflow_id: str,
        status: WorkflowRunStatus | None = None,
        workflow_run_id: str | None = None,
        workflow_run: WorkflowRun | None = None,
    ) -> None:
        """Fired after a workflow run reaches a final status. The run may be supplied to avoid a fallback read."""
        return

    def schedule_workflow_run_group_advance(self, workflow_run: WorkflowRun) -> None:
        schedule_advance_after_terminal(workflow_run)

    async def on_task_completed(
        self,
        *,
        organization_id: str,
        task_id: str,
        status: TaskStatus,
    ) -> None:
        """Fired after a top-level (non-workflow) task is persisted as completed.

        Not exactly-once: concurrent finalizers can both observe the completed row, so overrides
        must be idempotent and must never raise.
        """
        return None

    async def on_credential_saved(
        self,
        *,
        organization_id: str,
        credential_id: str,
        credential_type: CredentialType,
        actor_user_id: str | None = None,
        vault: str | None = None,
    ) -> None:
        """Fired after a credential is persisted. Overrides must be best-effort and never raise."""
        return

    async def on_api_key_validated(
        self,
        organization_id: str,
        token_id: str,
        user_agent: str | None = None,
        fern_language: str | None = None,
    ) -> None:
        """Fired after an API key is successfully validated. Overrides must be best-effort."""
        return

    def request_client_ip(self, connection: HTTPConnection) -> str | None:
        """The client address a trusted load balancer added to the request; None where the caller could have chosen it."""
        return None

    def on_api_key_request(self, organization_id: str, token_id: str, client_ip: str) -> None:
        """Fired on the request path of every HTTP request an API key made through a load balancer, cached keys
        included. Overrides must not block."""
        return

    async def on_integration_connected(
        self,
        organization_id: str,
        provider: str,
        credential_id: str,
        is_reconnect: bool,
        actor_user_id: str | None,
        connected_at: datetime | None = None,
    ) -> None:
        """Fired after an OAuth credential is durably promoted. Overrides must be best-effort."""
        return

    async def on_run_created(
        self,
        *,
        organization_id: str,
        run_id: str,
        run_type: RunType,
        caller_type: CallerType,
    ) -> None:
        """Fired after any run type is created; run_type is attribution only. Overrides must be best-effort."""
        return

    async def on_workflow_run_terminal(
        self,
        *,
        workflow_run_id: str,
        organization_id: str,
        status: WorkflowRunStatus,
        is_final_attempt: bool = True,
    ) -> None:
        """Fired after a workflow attempt reaches a final status.

        ``is_final_attempt`` is false for an attempt that will be retried. Overrides must be
        best-effort and never raise.
        """
        return

    async def on_run_waiting_for_person(self, *, organization_id: str, workflow_run_id: str, need: str) -> None:
        """Fired once when a workflow run has waited a while for something only a person can give, such as a
        verification code. Overrides must return at once (the code poll waits on them) and never raise."""
        return

    async def on_workflow_run_final(
        self,
        *,
        workflow_run_id: str,
        organization_id: str,
        status: WorkflowRunStatus,
    ) -> None:
        """Fired once per logical run after its final retry decision.

        A process paused across a side-effect lease takeover may observe a second call only if it
        resumes between the fresh ownership check and this call. Overrides must be best-effort and
        never raise.
        """
        return

    async def on_workflow_run_settled(
        self, *, workflow_run_id: str, organization_id: str, unless_cleanup_settles: bool = False
    ) -> None:
        """Fired once a run's outcome is settled: after its finally block, its cleanup and any credential
        fallback decision. It can fire more than once for one run; overrides must be idempotent and never raise.
        With unless_cleanup_settles, it does nothing for a run whose clean_up_workflow claimed the settle.
        """
        return

    async def claim_workflow_run_settle(self, *, workflow_run_id: str) -> None:
        """Records, before the run's own process returns, that clean_up_workflow will fire the settled hook."""
        return

    # Called after a user rates a run or a copilot turn. OSS keeps the row and nothing else;
    # cloud overrides to fan the event out (Slack, product analytics).
    async def on_feedback_submitted(self, *, organization: Organization, event: FeedbackEvent) -> None:
        return None

    async def on_agent_feedback_submitted(
        self, *, organization: Organization, feedback: AgentFeedback, redacted: bool
    ) -> None:
        analytics.capture(
            "mcp_agent_feedback_submitted",
            data={
                "agent_feedback_id": feedback.agent_feedback_id,
                "category": feedback.category,
                "severity": feedback.severity or "unspecified",
                "has_tool_name": bool(feedback.tool_name),
                "has_details": bool(feedback.details),
                "redacted": redacted,
            },
            api_key=settings.MCP_POSTHOG_PROJECT_API_KEY,
            host=settings.MCP_POSTHOG_PROJECT_HOST,
        )

    async def powerbi_native_connections_available(self, organization_id: str) -> bool:
        """Whether this org may connect and query Power BI through its own Microsoft OAuth connection."""
        return integration_is_live("powerbi")
