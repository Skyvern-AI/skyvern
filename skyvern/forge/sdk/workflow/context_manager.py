import asyncio
import bisect
import copy
import difflib
import functools
import heapq
import itertools
import json
import os
import re
import string
import threading
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, NoReturn, Self, overload

import structlog
from cachetools import TTLCache
from jinja2 import Template, TemplateError
from jinja2 import meta as jinja2_meta
from onepassword import ItemFieldType

from skyvern.config import settings
from skyvern.constants import BROWSER_CLOSE_TIMEOUT, SCRUBBED_VALUE
from skyvern.exceptions import (
    AzureConfigurationError,
    BitwardenBaseError,
    BitwardenListItemsError,
    BitwardenVerificationRequiredError,
    CredentialItemNotFoundError,
    CredentialParameterNotFoundError,
    CredentialSourceNotConfiguredError,
    CredentialVaultNotConfiguredError,
    ImaginarySecretValue,
    InvalidCredentialId,
    RuntimeSequentialCredentialUnsupported,
    SkyvernException,
    SkyvernHTTPException,
    WorkflowRunContextNotInitialized,
    sanitize_credential_for_error,
)
from skyvern.forge import app
from skyvern.forge.failure_classifier import without_output_only_labels
from skyvern.forge.sdk.api.aws import AsyncAWSClient
from skyvern.forge.sdk.api.azure import AsyncAzureVaultClient
from skyvern.forge.sdk.api.files import _sibling_filename, resolve_run_download_id
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.credential_site_policy import LoginSite
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType, WorkflowRunStatus, WorkflowRunTriggerType
from skyvern.forge.sdk.schemas.credentials import CredentialType, CredentialVaultType, PasswordCredential
from skyvern.forge.sdk.schemas.files import FileInfo
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services.bitwarden import (
    BitwardenConstants,
    BitwardenItemSecret,
    BitwardenLoginSecret,
    BitwardenService,
)
from skyvern.forge.sdk.services.credential.connected_bitwarden_credential_vault_service import (
    CONNECTED_BITWARDEN_VAULT_ID,
)
from skyvern.forge.sdk.services.credential.onepassword_credential_vault_service import (
    is_onepassword_card_secret_field,
    onepassword_item_credential_type,
)
from skyvern.forge.sdk.services.credentials import (
    AzureVaultConstants,
    OnePasswordConstants,
    fetch_onepassword_item,
    format_resolved_lookup_context,
    is_totp_sentinel,
    is_unresolved_totp_placeholder,
    normalize_totp_config,
)
from skyvern.forge.sdk.services.onepassword_token_service import resolve_onepassword_token
from skyvern.forge.sdk.services.request_principal import scoped_api_key_id_from_actor
from skyvern.forge.sdk.workflow.block_notes import (
    NOTES_SECTION_HEADER,
    block_opts_out_of_workflow_prompt,
    definition_step_notes,
    format_notes_section,
)
from skyvern.forge.sdk.workflow.credential_fetch_outcome import CredentialFetch, record_credential_fetch
from skyvern.forge.sdk.workflow.credential_selection import select_credential_for_run
from skyvern.forge.sdk.workflow.exceptions import (
    InvalidWorkflowDefinition,
    MissingJinjaVariables,
    OutputParameterKeyCollisionError,
    RenderFailureKind,
    TemplateRenderCause,
)
from skyvern.forge.sdk.workflow.models._jinja import _JSON_TYPE_MARKER
from skyvern.forge.sdk.workflow.models.parameter import (
    BITWARDEN_AWS_KEY_DEFAULTS,
    PARAMETER_TYPE,
    PLATFORM_SMTP_AWS_KEYS,
    AWSSecretParameter,
    AzureSecretParameter,
    AzureVaultCredentialParameter,
    BitwardenCreditCardDataParameter,
    BitwardenLoginCredentialParameter,
    BitwardenSensitiveInformationParameter,
    ContextParameter,
    CredentialParameter,
    OnePasswordCredentialParameter,
    OutputParameter,
    Parameter,
    ParameterType,
    WorkflowParameter,
    WorkflowParameterSensitivity,
    WorkflowParameterType,
    is_secret_input_parameter,
)
from skyvern.forge.sdk.workflow.models.tags import (
    EVENT_INPUTS_RUN_TAG_KEY,
    EVERY_INPUT,
    event_input_names,
    event_inputs_of_run,
)
from skyvern.forge.sdk.workflow.page_derived_templates import (
    NO_RENDER_RECORD,
    PageDerivedRender,
    RootClass,
    classify_roots,
    owner_render,
    render_page_derived,
    strip_segments,
)
from skyvern.forge.sdk.workflow.response_value_caps import is_non_completed_envelope
from skyvern.schemas.emails import EmailTransport
from skyvern.schemas.workflows import BlockStatus, BlockType
from skyvern.utils.phone_validation import looks_like_phone_identifier, normalize_identifier
from skyvern.utils.redacted_input_values import (
    MAX_REDACTED_VALUES_PER_RUN,
    longest_redacted_values,
    redacted_value_leaves,
)
from skyvern.utils.redacted_value_parts import MAX_VALUE_PARTS_PER_RUN, read_value_parts
from skyvern.utils.secret_redaction import (
    MIN_NUMERIC_SECRET_LENGTH,
    MIN_SECRET_LENGTH,
    MIN_UNANCHORED_SECRET_LENGTH,
    collect_redactable_secret_values,
    collect_secret_values_at_any_length,
    is_redactable_secret_value,
)
from skyvern.utils.strings import canonical_uuid_or_original, generate_random_string, normalize_dns_name
from skyvern.utils.templating import (
    WorkflowSandboxedEnvironment,
    get_jinja_template_variable_roots,
    get_missing_variables,
)

if TYPE_CHECKING:
    from playwright.async_api import Page

    from skyvern.forge.sdk.workflow.models.block import SendEmailBlock
    from skyvern.forge.sdk.workflow.models.workflow import Workflow, WorkflowRunParameter
    from skyvern.webeye.browser_artifacts import DownloadBinding
    from skyvern.webeye.browser_state import BrowserState

LOG = structlog.get_logger()


def file_url_of(value: object) -> str | None:
    url = value.get("s3uri") if isinstance(value, dict) else value
    return (url.strip() or None) if isinstance(url, str) else None


def _is_platform_smtp_aws_key(aws_key: str, expected_key: str | None = None) -> bool:
    identifier = aws_key.strip().casefold()
    if identifier.startswith("arn:"):
        parts = identifier.split(":", 6)
        if len(parts) != 7 or parts[2] != "secretsmanager" or parts[5] != "secret":
            return False
        name = parts[6].split(":", 1)[0].strip()
        if re.search(r"-[a-z0-9]{6}$", name):
            name = name[:-7]
    else:
        name = identifier.split(":", 1)[0].strip()
    if expected_key is not None:
        return name == expected_key.casefold()
    return name in {key.casefold() for key in PLATFORM_SMTP_AWS_KEYS.values()}


def _platform_smtp_bindings(
    block: "SendEmailBlock", parameters: Sequence[Parameter], *, allow_missing: bool = False
) -> dict[str, AWSSecretParameter]:
    bindings = {
        "smtp_host": block.smtp_host,
        "smtp_port": block.smtp_port,
        "smtp_username": block.smtp_username,
        "smtp_password": block.smtp_password,
    }
    if any(p.aws_key != PLATFORM_SMTP_AWS_KEYS[field] for field, p in bindings.items()):
        return {}
    for binding in bindings.values():
        matches = [parameter for parameter in parameters if parameter.key == binding.key]
        if (not matches and not allow_missing) or any(
            not isinstance(parameter, AWSSecretParameter) or parameter.aws_key != binding.aws_key
            for parameter in matches
        ):
            return {}
    return bindings


def _references_parameter(value: object, key: str, *, exact: bool = True) -> bool:
    if isinstance(value, str):
        if exact and value == key:
            return True
        if key not in value or ("{{" not in value and "{%" not in value):
            return False
        try:
            return key in get_jinja_template_variable_roots(value)
        except TemplateError:
            return True
    if isinstance(value, dict):
        return any(
            _references_parameter(k, key, exact=False) or _references_parameter(v, key) for k, v in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_references_parameter(item, key) for item in value)
    return False


def _platform_email_parameter_usage(
    parameter: AWSSecretParameter,
    workflow: "Workflow | None",
    context_parameters: list[ContextParameter],
    inherited_workflow_system_prompt: str | None,
) -> Literal["denied", "email", "unused"]:
    if workflow is None:
        return "denied"

    from skyvern.forge.sdk.workflow.models.block import ForLoopBlock, SendEmailBlock, get_all_blocks

    definition = workflow.workflow_definition
    if _references_parameter(definition.model_dump(exclude={"parameters", "blocks"}), parameter.key):
        return "denied"
    if _references_parameter(inherited_workflow_system_prompt, parameter.key):
        return "denied"
    if any(
        _references_parameter(other.model_dump(), parameter.key)
        for other in (*definition.parameters, *context_parameters)
        if not isinstance(other, AWSSecretParameter) or other.key != parameter.key or other.aws_key != parameter.aws_key
    ):
        return "denied"

    referenced_by_email = False
    blocks = get_all_blocks(definition.blocks)
    for block in blocks:
        if isinstance(block, ForLoopBlock) and block.loop_variable_reference:
            expression = f"{{{{ {block.loop_variable_reference.strip(' {}')} | tojson }}}}"
            if _references_parameter(expression, parameter.key):
                return "denied"
        excluded_fields = {"loop_blocks"}
        if isinstance(block, SendEmailBlock):
            if block.transport in (EmailTransport.GMAIL, EmailTransport.OUTLOOK) or block.has_custom_smtp():
                excluded_fields.update(PLATFORM_SMTP_AWS_KEYS)
            else:
                for field, smtp_parameter in _platform_smtp_bindings(block, definition.parameters).items():
                    if smtp_parameter.key == parameter.key and smtp_parameter.aws_key == parameter.aws_key:
                        excluded_fields.add(field)
                        referenced_by_email = True
        if _references_parameter(block.model_dump(exclude=excluded_fields), parameter.key):
            return "denied"
    return "email" if referenced_by_email else "unused"


def _context_totp_values(current_context: skyvern_context.SkyvernContext | None) -> list[str]:
    if current_context is None:
        return []
    return [
        value
        for key, value in current_context.totp_codes.items()
        if isinstance(key, str) and not key.endswith(("_valid_from", "_valid_until")) and value is not None
    ]


def _normalize_credential_totp_identifier(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = normalize_identifier(value)
    if normalized.startswith("+") or not looks_like_phone_identifier(normalized):
        return normalized
    digits = re.sub(r"\D", "", normalized)
    if len(digits) == 10:
        return f"+1{digits}"
    return normalized


BlockMetadata = dict[str, str | int | float | bool | dict | list | None]
BitwardenCredentials = tuple[str | None, str | None, str | None, str | None]

BLOCK_OUTCOME_FAILURE_REASON_MAX_CHARS = 2000


@dataclass(frozen=True)
class BlockOutcome:
    """How a block ended, in one shape for every block type. A block that never ran has no record."""

    status: BlockStatus
    error_codes: list[str]
    failure_reason: str | None


@dataclass(frozen=True)
class TrueCondition:
    """A plain-language condition that was just found true, kept for the one block it leads to."""

    checked_by: str
    block_label: str
    # As the check's model was given it, so a secret is still its placeholder.
    text: str
    # The tab and address the check ended on.
    page: "Page"
    url: str

    def __deepcopy__(self, memo: dict[int, Any]) -> "TrueCondition":
        # A copy of a running block must not copy its live page.
        return self


jinja_sandbox_env = WorkflowSandboxedEnvironment()

RANDOM_SECRET_ID_PREFIX = "placeholder_"

_CREDENTIAL_PARAMETER_TYPES: tuple[type, ...] = (
    AzureVaultCredentialParameter,
    BitwardenCreditCardDataParameter,
    BitwardenLoginCredentialParameter,
    BitwardenSensitiveInformationParameter,
    CredentialParameter,
    OnePasswordCredentialParameter,
)

_SECRET_FIELD_KEY_PATTERN = re.compile(r"[^A-Za-z0-9_]+")

# Registered secrets are masked by substring across run outputs, so a low-entropy value corrupts
# unrelated text — a registered "visa" blanks that word wherever it appears. Only fields the safe
# credential API already returns belong here; billing fields are excluded from that API on purpose.
NON_SECRET_CREDENTIAL_FIELDS = frozenset({"card_brand"})

# Secrets shorter than this mask only on exact whole-string match: substring-replacing a short
# value (a CVV, a 2-digit expiry) corrupts unrelated scalars such as timestamp milliseconds.
SECRET_SUBSTRING_MIN_LENGTH = 5

# `placeholder_<random>_<field>` is a field of a saved credential. The fields left out only describe the login or card,
# and a short value of one is ordinary text elsewhere in a stored file.
_SAVED_SECRET_ID_RE = re.compile(
    rf"{RANDOM_SECRET_ID_PREFIX}[^_]+_"
    r"(?!(?:username|type|totp_identifier|secret_label|card_exp.*|card_holder_name|billing_.*)(?:_\d+)?\Z).+"
)
# A CVV is three digits.
_MIN_SAVED_CREDENTIAL_VALUE_LENGTH = 3
_VALUE_TYPE_BY_SAVED_FIELD = {
    "username": "login_username",
    "password": "login_password",
    "totp": "login_code",
    "totp_identifier": "login_code_address",
    "secret_value": "saved_secret",
}

# Credential fields whose plaintext must never be legible in a stored screenshot or recording, so
# they are visually masked regardless of the workflow's Mask Secrets opt-in. Expiry, cardholder
# name, and brand are deliberately absent: they do not authorize a charge on their own.
CARD_SECRET_FIELD_KEYS = frozenset({"card_number", "card_cvv"})


# A card's expiry date as a form takes it in one field: 05/30, 05 / 2030, 0530, 2030-05.
_EXPIRY_DATE_RE = re.compile(r"(\d{2})\s*(?:[/.-]\s*)?(?:20)?(\d{2})|20(\d{2})-(\d{2})")


def _holds_secret_value(text: str, secret: str) -> bool:
    """Whether typed text holds this secret value; a short one only as the whole text, as in a block's output."""
    return secret in text if len(secret) >= SECRET_SUBSTRING_MIN_LENGTH else bool(secret) and secret == text


def _ungrouped(value: object) -> str:
    """A card number without the spaces or dashes between its groups."""
    return re.sub(r"[\s-]", "", str(value or ""))


@dataclass
class _FailureEvidenceCapture:
    workflow_run_block_id: str
    authorization: asyncio.Event
    task: asyncio.Task[None]


def resolve_credential_parameter_binding(
    parameter: CredentialParameter,
    parameter_values: Mapping[str, Any],
    selected_credential_id: str | None = None,
) -> str:
    credential_id = (
        selected_credential_id
        if selected_credential_id is not None
        else parameter_values.get(parameter.credential_id, parameter.credential_id)
    )
    if not isinstance(credential_id, str):
        raise InvalidCredentialId(f"<non-string value of type {type(credential_id).__name__}>")
    if not credential_id:
        raise InvalidCredentialId(credential_id)
    return credential_id


def is_azure_login_left_empty(
    parameter: AzureVaultCredentialParameter, resolve: Callable[[str | None], object]
) -> bool:
    """Whether the run names none of the login's secrets, so it starts without that login."""
    return not any(resolve(key) for key in (parameter.username_key, parameter.password_key, parameter.totp_secret_key))


_BROAD_DERIVED_SPAN_CHARS = 1024
_RESYNC_ANCHOR_CHARS = 8
# A derived value is a transform of one secret; four times its length covers urlencode-style growth.
_RESYNC_WINDOW_PER_SECRET_CHAR = 4


def _canaries(secret: str) -> list[str]:
    """Two same-length canaries sharing no character with the secret, so a transform of one cannot match a
    transform of the other; digits for an all-digit secret so `| int` still renders."""
    folded = secret.casefold()
    pool = string.digits + string.ascii_lowercase if secret.isdigit() else string.ascii_lowercase + string.digits
    return [char * len(secret) for char in ([char for char in pool if char not in folded] + ["~", "#"])[:2]]


def _shaped_canary(secret: str) -> str:
    folded = secret.casefold()
    letter = next((char for char in string.ascii_lowercase if char not in folded), "q")
    digit = next((char for char in string.digits if char not in secret), "0")

    def shape(char: str) -> str:
        if char.isdigit():
            return digit
        if char.isalpha():
            return letter.upper() if char.isupper() else letter
        return char

    return "".join(map(shape, secret))


def _render_swapped(
    template: Template,
    template_data: Mapping[str, Any],
    referenced: set[str],
    secret: str,
    canary: str,
    *,
    whole_only: bool = False,
) -> str:
    swapped = {name: _swap_secret(template_data[name], secret, canary, whole_only=whole_only) for name in referenced}
    return template.render({**template_data, **swapped})


def _diff_spans(rendered: str, alternate: str, window: int) -> tuple[tuple[int, int], list[tuple[int, int]]] | None:
    """The covering span where `alternate` departs from `rendered`, and the changed segments inside it."""
    if alternate == rendered:
        return None
    prefix = len(os.path.commonprefix([rendered, alternate]))
    suffix = len(os.path.commonprefix([rendered[prefix:][::-1], alternate[prefix:][::-1]]))
    end = len(rendered) - suffix
    return (prefix, end), _changed_segments(
        rendered[prefix:end], alternate[prefix : len(alternate) - suffix], prefix, window
    )


def _swap_secret(
    value: Any, secret: str, canary: str, ancestors: frozenset[int] = frozenset(), *, whole_only: bool = False
) -> Any:
    if isinstance(value, str):
        if whole_only:
            return canary if value == secret else value
        return value.replace(secret, canary)
    if isinstance(value, (Mapping, list, tuple)):
        if id(value) in ancestors:
            # Raise instead of recursing to the interpreter's limit, where any finalizer a garbage collection runs
            # overflows too. The caller fails closed on this error.
            raise ValueError("Template data contains a reference cycle")
        ancestors = ancestors | {id(value)}
        if isinstance(value, Mapping):
            return {
                _swap_secret(key, secret, canary, ancestors, whole_only=whole_only): _swap_secret(
                    item, secret, canary, ancestors, whole_only=whole_only
                )
                for key, item in value.items()
            }
        return [_swap_secret(item, secret, canary, ancestors, whole_only=whole_only) for item in value]
    if isinstance(value, (int, float)) and not isinstance(value, bool) and str(value) == secret:
        return canary
    return value


def _held_only_by_login_identifiers(
    secrets: dict[str, Any], value: str, login_identifier_secret_ids: Collection[str]
) -> bool:
    if not login_identifier_secret_ids:
        return False
    login = {key: secret for key, secret in secrets.items() if key in login_identifier_secret_ids}
    other = {key: secret for key, secret in secrets.items() if key not in login_identifier_secret_ids}
    return value in collect_redactable_secret_values(login) and value not in collect_redactable_secret_values(other)


def _readable_username_ids(secrets: Mapping[str, Any], username_secret_ids: Collection[str]) -> set[str]:
    """The ids of the login usernames that an output shows. One that is also a hidden value, or has one inside it,
    stays hidden: a mask inside it would show which part of it is the hidden value."""
    if not username_secret_ids:
        return set()
    hidden = _secret_values_to_mask(secrets, username_secret_ids)
    hidden_parts = _maskable_substrings(hidden)
    return {
        key
        for key, value in secrets.items()
        if key in username_secret_ids
        and isinstance(value, str)
        and value not in hidden
        and not any(part in value for part in hidden_parts)
    }


def _username_only_values(secrets: Mapping[str, Any], username_secret_ids: Collection[str]) -> set[str]:
    return {secrets[key] for key in _readable_username_ids(secrets, username_secret_ids)}


def _secrets_below_redaction_floor(secrets: Mapping[str, Any], username_secret_ids: Collection[str]) -> set[str]:
    return {
        value
        for key, value in secrets.items()
        if key not in username_secret_ids
        and isinstance(value, str)
        and value
        and value not in secrets
        and not is_totp_sentinel(value)
        and not is_redactable_secret_value(value, secrets)
    }


class _DerivedText(NamedTuple):
    """What one secret changes in a rendered template."""

    leaves: set[str]
    segments: set[tuple[int, int]]
    covering: tuple[int, int] | None
    canary_render_failed: bool
    canary_error: str | None


def _derived_text(rendered: str, secret: str, render_with: Callable[[str], str]) -> _DerivedText:
    coverings: list[tuple[int, int]] = []
    segments: set[tuple[int, int]] = set()
    alternates: list[str] = []
    canary_error: str | None = None
    window = _RESYNC_WINDOW_PER_SECRET_CHAR * len(secret) + _RESYNC_ANCHOR_CHARS
    for canary in _canaries(secret):
        try:
            alternate = render_with(canary)
        except Exception as exc:
            canary_error = type(exc).__name__
            continue
        alternates.append(alternate)
        if diff := _diff_spans(rendered, alternate, window):
            coverings.append(diff[0])
            segments.update(diff[1])
    canary_render_failed = False
    if canary_error is not None:
        # A uniform canary loses the secret's punctuation (`split(':')` then raises); one that keeps it still
        # observes which parts of the output the secret's letters and digits produced.
        try:
            shaped = render_with(_shaped_canary(secret))
        except Exception:
            # Nothing rendered without the real secret: fail closed.
            canary_render_failed = True
        else:
            alternates.append(shaped)
            if diff := _diff_spans(rendered, shaped, window):
                coverings.append(diff[0])
                segments.update(diff[1])
    # A `| json` value reaches its consumer decoded, so its leaves are registered as whole values.
    real_leaves = _json_leaves(rendered) or []
    # Counted, not set membership: a derived leaf can equal an unrelated literal leaf.
    leaves = (
        set(real_leaves)
        if canary_render_failed
        else {
            leaf for alternate in alternates for leaf in Counter(real_leaves) - Counter(_json_leaves(alternate) or ())
        }
    )
    if canary_render_failed:
        coverings = [(0, len(rendered))]
    covering = (min(span[0] for span in coverings), max(span[1] for span in coverings)) if coverings else None
    return _DerivedText(leaves, segments, covering, canary_render_failed, canary_error)


def register_secret_derived_output(
    secrets: dict[str, Any],
    template: Template,
    source: str,
    template_data: Mapping[str, Any],
    rendered: str,
    *,
    username_secret_ids: set[str],
    login_identifier_secret_ids: Collection[str] = (),
    excluded_secret_ids: set[str] | None = None,
) -> None:
    """Register the span of `rendered` that changes when each secret is swapped for a canary, so redactors
    fed from the `secrets` registry also match a secret a Jinja filter transformed (`{{ token|reverse }}`).
    The id of a value that depends on login usernames alone joins `username_secret_ids`."""
    source_secrets = (
        {key: value for key, value in secrets.items() if key not in excluded_secret_ids}
        if excluded_secret_ids
        else secrets
    )
    present = collect_redactable_secret_values(source_secrets)
    if not present or not rendered:
        return
    parsed = template.environment.parse(source)
    referenced = jinja2_meta.find_undeclared_variables(parsed) & template_data.keys()
    if not referenced:
        return
    blob: str | None
    try:
        # One serialization pass; JSON escapes per character, so a secret's escaped form is in the blob
        # exactly when the secret is in the data.
        blob = json.dumps([template_data[name] for name in referenced], default=str, ensure_ascii=False)
        present = {secret for secret in present if json.dumps(secret, ensure_ascii=False)[1:-1] in blob}
    except (TypeError, ValueError):
        blob = None  # Unserializable data: check every secret.
    if not present:
        return
    username_only = _username_only_values(secrets, username_secret_ids)

    def derived_text(secret: str, *, whole_only: bool = False) -> _DerivedText:
        return _derived_text(
            rendered,
            secret,
            lambda canary: _render_swapped(template, template_data, referenced, secret, canary, whole_only=whole_only),
        )

    def register_covering_span(derived: _DerivedText, span: tuple[int, int], *, from_username: bool) -> None:
        if derived.canary_render_failed or span[1] - span[0] > _BROAD_DERIVED_SPAN_CHARS:
            # Every redactor re-encodes registered values per call, so a broad span costs the rest of the run.
            LOG.warning(
                "Registering a broad secret-derived template span",
                span_length=span[1] - span[0],
                canary_render_failed=derived.canary_render_failed,
                canary_error=derived.canary_error,
            )
        _register_derived_span(
            secrets, rendered, *span, username_secret_ids=username_secret_ids, from_username=from_username
        )

    hidden_spans: list[tuple[int, int]] = []
    hidden_leaves: set[str] = set()
    for secret in present - username_only:
        derived = derived_text(secret)
        hidden_leaves |= derived.leaves
        for leaf in derived.leaves:
            _register_secret_value(secrets, leaf, username_secret_ids, from_username=False)
        if derived.covering is None:
            continue
        # Each changed segment protects the pieces a consumer may split out (a decoded `| json` list). The covering
        # span is registered too when failing closed or a segment is too short to register (`token|list|join('-')`).
        hidden_spans += derived.segments
        protected = [
            _register_derived_span(
                secrets, rendered, *segment, username_secret_ids=username_secret_ids, from_username=False
            )
            for segment in derived.segments
        ]
        # A slice of a login username can be too short to register, and its covering span would hide the unrelated
        # text between slices, so for a value only logins hold the changed segments are registered without it.
        if (
            derived.canary_render_failed
            or not derived.segments
            or (
                not all(protected)
                and not _held_only_by_login_identifiers(source_secrets, secret, login_identifier_secret_ids)
            )
        ):
            hidden_spans.append(derived.covering)
            register_covering_span(derived, derived.covering, from_username=False)

    usernames = present & username_only
    if not usernames:
        return
    # A secret too short to register on its own (a PIN) still keeps the text it touches hidden.
    for secret in _secrets_below_redaction_floor(source_secrets, username_secret_ids):
        whole_only = len(secret) < SECRET_SUBSTRING_MIN_LENGTH
        encoded = json.dumps(secret, ensure_ascii=False)
        if blob is not None and (encoded if whole_only else encoded[1:-1]) not in blob:
            continue
        derived = derived_text(secret, whole_only=whole_only)
        hidden_leaves |= derived.leaves
        hidden_spans += derived.segments
        if derived.covering is not None and (derived.canary_render_failed or not derived.segments):
            hidden_spans.append(derived.covering)

    hidden_spans.sort()
    hidden_starts = [start for start, _ in hidden_spans]
    furthest_ends = list(itertools.accumulate((end for _, end in hidden_spans), max))

    def only_from_username(span: tuple[int, int]) -> bool:
        start, end = _widened_span(rendered, *span)
        if rendered[start:end] in username_only:
            return True
        # Text with only letters and digits between it and a hidden span counts as mixed with it.
        start, end = _extended_over_word(rendered, start, end)
        before = bisect.bisect_right(hidden_starts, end) - 1
        return before < 0 or furthest_ends[before] < start

    for secret in usernames:
        derived = derived_text(secret)
        for leaf in derived.leaves:
            _register_secret_value(
                secrets,
                leaf,
                username_secret_ids,
                from_username=leaf in username_only or leaf not in hidden_leaves,
            )
        for segment in derived.segments:
            _register_derived_span(
                secrets,
                rendered,
                *segment,
                username_secret_ids=username_secret_ids,
                from_username=only_from_username(segment),
            )
        if derived.covering is not None and (derived.canary_render_failed or not derived.segments):
            register_covering_span(derived, derived.covering, from_username=only_from_username(derived.covering))


def _changed_segments(region: str, other: str, offset: int, window: int) -> list[tuple[int, int]]:
    if len(region) == len(other):
        runs: list[tuple[int, int]] = []
        run_start: int | None = None
        for index, (left, right) in enumerate(zip(region, other)):
            if left != right and run_start is None:
                run_start = index
            elif left == right and run_start is not None:
                runs.append((offset + run_start, offset + index))
                run_start = None
        if run_start is not None:
            runs.append((offset + run_start, offset + len(region)))
        return runs
    # Lengths differ: walk both renders together and, at each divergence, find the nearest point where they agree
    # again on a stretch of static text. Derived text is short, so each search stays within `window` and the walk
    # is linear.
    segments: list[tuple[int, int]] = []
    i = j = 0
    while i < len(region):
        if j < len(other) and region[i] == other[j]:
            i += 1
            j += 1
            continue
        resync: tuple[int, int] | None = None
        for skip in range(window + 1):
            if resync is not None and skip >= resync[0] - i + resync[1] - j:
                break
            anchor = region[i + skip : i + skip + _RESYNC_ANCHOR_CHARS]
            if len(anchor) < _RESYNC_ANCHOR_CHARS:
                break
            found = other.find(anchor, j, j + window + _RESYNC_ANCHOR_CHARS)
            if found >= 0 and (resync is None or skip + found - j < resync[0] - i + resync[1] - j):
                resync = (i + skip, found)
        if resync is None:
            if len(region) - i > window:
                # ponytail: a derived stretch longer than the window keeps only the covering span.
                return []
            resync = (len(region), len(other))
        # The chunk between divergence and re-sync is bounded by the window, so a character diff inside it is cheap and
        # still splits copies joined by static text shorter than the anchor (`{{ a|upper }} or {{ a|reverse }}`).
        matcher = difflib.SequenceMatcher(None, region[i : resync[0]], other[j : resync[1]], False)
        segments += [
            (offset + i + i1, offset + i + i2)
            for tag, i1, i2, _, _ in matcher.get_opcodes()
            if tag != "equal" and i1 < i2
        ]
        i, j = resync
    return segments


def _extended_over_word(rendered: str, start: int, end: int) -> tuple[int, int]:
    while start > 0 and rendered[start - 1].isalnum():
        start -= 1
    while end < len(rendered) and rendered[end].isalnum():
        end += 1
    return start, end


def _widened_span(rendered: str, start: int, end: int) -> tuple[int, int]:
    # A short fragment inside a word (`AUTH{{ token[:4] }}CODE`) would never match on its own.
    if end - start < MIN_UNANCHORED_SECRET_LENGTH:
        return _extended_over_word(rendered, start, end)
    return start, end


def _register_derived_span(
    secrets: dict[str, Any],
    rendered: str,
    start: int,
    end: int,
    *,
    username_secret_ids: set[str],
    from_username: bool,
) -> bool:
    """Register `rendered[start:end]`; False when it is too short to register."""
    if start >= end:
        return True
    start, end = _widened_span(rendered, start, end)
    return _register_secret_value(secrets, rendered[start:end], username_secret_ids, from_username=from_username)


def _register_secret_value(
    secrets: dict[str, Any], value: str, username_secret_ids: set[str], *, from_username: bool
) -> bool:
    """Register `value`; False when it is too short to register. A value that only usernames hold gets a second id
    when another secret yields it too, so it stays hidden wherever usernames are readable."""
    if not is_redactable_secret_value(value, secrets):
        return False
    holders = {key for key, held in secrets.items() if held == value}
    if holders and (from_username or holders - _readable_username_ids(secrets, username_secret_ids)):
        return True
    secret_id = WorkflowRunContext.generate_random_secret_id()
    while secret_id in secrets:
        secret_id = WorkflowRunContext.generate_random_secret_id()
    if from_username:
        username_secret_ids.add(secret_id)
    secrets[secret_id] = value
    return True


def _secret_values_to_mask(secrets: Mapping[str, Any], excluded_secret_ids: Collection[str] | None = None) -> set[str]:
    return {
        value
        for key, value in secrets.items()
        if (excluded_secret_ids is None or key not in excluded_secret_ids) and isinstance(value, str) and value
    }


def _maskable_substrings(
    secret_values: set[str],
    redacted_inputs: Collection[str] = (),
    shortest_secret: int = SECRET_SUBSTRING_MIN_LENGTH,
) -> set[str]:
    secrets = {secret for secret in secret_values if len(secret) >= shortest_secret}
    return secrets.union(value for value in redacted_inputs if len(value) >= MIN_SECRET_LENGTH)


def _places(text: str, value: str) -> Iterator[tuple[int, int]]:
    start = text.find(value)
    while start >= 0:
        end = start + len(value)
        following = text.find(value, start + 1)
        if start < following < end:
            # The distance between two overlapping places is a period of the value, so a further place at that
            # distance needs only its last letters compared. A new search would compare the whole value each time.
            step = value[start - following :]
            while text.startswith(step, end):
                end += len(step)
            following = text.find(value, end - len(value) + 1)
        yield start, end
        start = following


def _mask_text(text: str, mask: Callable[[str], str], substrings: set[str]) -> str:
    # One value can be a part of another or overlap it, so each joined stretch of them gets one mask.
    present = [value for value in substrings if value in text]
    stretches: list[tuple[int, int]] = []
    for start, stop in heapq.merge(*(_places(text, value) for value in present)):
        if stretches and start < stretches[-1][1]:
            stretches[-1] = (stretches[-1][0], max(stretches[-1][1], stop))
        else:
            stretches.append((start, stop))
    masked: list[str] = []
    end = 0
    for start, stop in stretches:
        masked += [text[end:start], mask(text[start:stop])]
        end = stop
    return "".join([*masked, text[end:]])


def _mask_values(data: Any, mask: Callable[[str], str], secret_values: set[str], substrings: set[str]) -> Any:
    if isinstance(data, str):
        return mask(data) if data in secret_values else _mask_text(data, mask, substrings)
    # Keys are masked as well as values: authored code is free to build {code: True}, and a
    # key carrying a secret is as readable in stored output as a value carrying one. Two keys
    # that both mask to the same string collapse into one entry, which is preferred to leaking.
    if isinstance(data, dict):
        return {
            _mask_values(key, mask, secret_values, substrings): _mask_values(value, mask, secret_values, substrings)
            for key, value in data.items()
        }
    if isinstance(data, list):
        return [_mask_values(item, mask, secret_values, substrings) for item in data]
    if isinstance(data, (int, float)) and not isinstance(data, bool):
        # A numeric secret decoded from `| json` arrives as a number; the redactor's floor keeps counts and years.
        text = str(data)
        digits = text.lstrip("-").replace(".", "")
        if text in secret_values and len(digits) >= MIN_NUMERIC_SECRET_LENGTH:
            return mask(text)
    return data


def _json_leaves(rendered: str) -> list[str] | None:
    if not (rendered.startswith(_JSON_TYPE_MARKER) and rendered.endswith(_JSON_TYPE_MARKER)):
        return None
    try:
        value = json.loads(rendered[len(_JSON_TYPE_MARKER) : -len(_JSON_TYPE_MARKER)])
    except ValueError:
        return None
    leaves: list[str] = []

    def collect(node: Any) -> None:
        if isinstance(node, dict):
            for key, item in node.items():
                leaves.append(key)
                collect(item)
        elif isinstance(node, list):
            for item in node:
                collect(item)
        elif node is not None and not isinstance(node, bool):
            leaves.append(str(node))

    collect(value)
    return leaves


_LOOP_TEMPLATE_KEYS = frozenset({"current_index", "current_item", "current_value"})


def secret_input_placeholders(context: "WorkflowRunContext") -> frozenset[str]:
    return context.inherited_secret_input_placeholders | frozenset(
        placeholder
        for key, parameter in context.parameters.items()
        if is_secret_input_parameter(parameter)
        and isinstance(placeholder := context.values.get(key), str)
        and placeholder in context.secrets
    )


def _saved_credential_values(secrets: Mapping[str, Any], codes: Iterable[str]) -> set[str]:
    saved = {secret_id: value for secret_id, value in secrets.items() if _SAVED_SECRET_ID_RE.fullmatch(secret_id)}
    values = collect_secret_values_at_any_length(saved, codes)
    # A login page drops the space or line break that was pasted with a value.
    return {text for value in values if len(text := value.strip()) >= _MIN_SAVED_CREDENTIAL_VALUE_LENGTH}


class WorkflowRunContext:
    attempt_number: int = 1
    # The run's own outcome, set before the any-outcome block runs; the summary reports it over block statuses.
    run_status: WorkflowRunStatus | None = None
    # Kept apart from values, like block_outcomes, so no template can see it.
    true_condition: TrueCondition | None = None
    run_failure_reason: str | None = None
    # The names of the inputs that an event filled in this run, set before its first block.
    event_inputs: frozenset[str] = frozenset()

    @classmethod
    async def init(
        cls,
        aws_client: AsyncAWSClient,
        organization: Organization,
        workflow_run_id: str,
        workflow_title: str,
        workflow_id: str,
        workflow_permanent_id: str,
        workflow_parameter_tuples: list[tuple[WorkflowParameter, "WorkflowRunParameter"]],
        workflow_output_parameters: list[OutputParameter],
        context_parameters: list[ContextParameter],
        secret_parameters: list[
            AWSSecretParameter
            | AzureSecretParameter
            | BitwardenLoginCredentialParameter
            | BitwardenCreditCardDataParameter
            | BitwardenSensitiveInformationParameter
            | OnePasswordCredentialParameter
            | AzureVaultCredentialParameter
            | CredentialParameter
        ],
        block_outputs: dict[str, Any] | None = None,
        workflow: "Workflow | None" = None,
        inherited_workflow_system_prompt: str | None = None,
        mask_secrets: bool = False,
        attempt_number: int = 1,
        parent_workflow_run_id: str | None = None,
        requested_by: str | None = None,
        powerbi_hop_tokens: Mapping[str, str] | None = None,
        powerbi_hop_refusals: Mapping[str, str] | None = None,
        waiting_run_hides_usernames: bool = False,
    ) -> Self:
        denied_parameters = [
            parameter
            for parameter in secret_parameters
            if isinstance(parameter, AWSSecretParameter)
            and _is_platform_smtp_aws_key(parameter.aws_key)
            and _platform_email_parameter_usage(
                parameter, workflow, context_parameters, inherited_workflow_system_prompt
            )
            == "denied"
        ]
        for parameter in denied_parameters:
            LOG.warning(
                "Platform-managed secret parameter denied",
                organization_id=organization.organization_id,
                workflow_id=workflow_id,
                parameter_key=parameter.key,
            )
        if denied_parameters:
            keys = ", ".join(parameter.key for parameter in denied_parameters)
            raise InvalidWorkflowDefinition(
                f"Platform-managed secret parameters {keys} are restricted to platform email delivery."
            )

        # key is label name
        workflow_run_context = cls(
            workflow_title=workflow_title,
            workflow_id=workflow_id,
            workflow_permanent_id=workflow_permanent_id,
            workflow_run_id=workflow_run_id,
            aws_client=aws_client,
            workflow=workflow,
            inherited_workflow_system_prompt=inherited_workflow_system_prompt,
            mask_secrets=mask_secrets,
            attempt_number=attempt_number,
            parent_workflow_run_id=parent_workflow_run_id,
            requested_by=requested_by,
            powerbi_hop_tokens=powerbi_hop_tokens,
            powerbi_hop_refusals=powerbi_hop_refusals,
            waiting_run_hides_usernames=waiting_run_hides_usernames,
        )

        if context := skyvern_context.current():
            context.requested_by = requested_by

        workflow_run_context.organization_id = organization.organization_id

        redacted_values: set[str] = set()
        for parameter, run_parameter in workflow_parameter_tuples:
            # The read path returns SCRUBBED_VALUE unconverted for display; execution must still reject it by type.
            if run_parameter.value == SCRUBBED_VALUE:
                parameter.workflow_parameter_type.convert_value(run_parameter.value)
            if parameter.workflow_parameter_type == WorkflowParameterType.CREDENTIAL_ID:
                await workflow_run_context.register_secret_workflow_parameter_value(
                    parameter, run_parameter.value, organization
                )
                continue
            if parameter.key in workflow_run_context.parameters:
                LOG.error(
                    "Duplicate parameter key found while initializing context manager, using new value",
                    parameter_key=parameter.key,
                )

            workflow_run_context.parameters[parameter.key] = parameter
            workflow_run_context.values[parameter.key] = run_parameter.value
            if (
                parameter.sensitivity == WorkflowParameterSensitivity.SECRET
                and isinstance(run_parameter.value, str)
                and run_parameter.value not in ("", SCRUBBED_VALUE)
            ):
                workflow_run_context.values[parameter.key] = workflow_run_context.register_secret_value(
                    run_parameter.value
                )
            # A secret input is also scrubbed as a redacted one: that scrub has no length floor and ignores Mask Secrets.
            if parameter.sensitivity in (WorkflowParameterSensitivity.REDACTED, WorkflowParameterSensitivity.SECRET):
                redacted_values.update(redacted_value_leaves(run_parameter.value))

        redacted_values.discard(SCRUBBED_VALUE)
        if len(redacted_values) > MAX_REDACTED_VALUES_PER_RUN:
            LOG.warning(
                "Run has more redacted input values than the scrub matches; keeping the longest",
                workflow_run_id=workflow_run_id,
                value_count=len(redacted_values),
                kept=MAX_REDACTED_VALUES_PER_RUN,
            )
        workflow_run_context.redacted_values = longest_redacted_values(redacted_values)
        value_parts = read_value_parts(workflow_run_context.redacted_values)
        if value_parts.found > MAX_VALUE_PARTS_PER_RUN or value_parts.error_type:
            LOG.warning(
                "Run has more parts of redacted input values than the scrub matches",
                workflow_run_id=workflow_run_id,
                part_count=value_parts.found,
                kept=MAX_VALUE_PARTS_PER_RUN,
                error_type=value_parts.error_type,
            )

        # An at-will credential (credential_id type, no default) or a file input that was not provided
        # has no run-parameter row (the value column is NOT NULL), so backfill it as explicit
        # None: blocks and templates referencing it must resolve instead of raising KeyError.
        if workflow is not None:
            for definition_parameter in workflow.workflow_definition.parameters:
                if (
                    isinstance(definition_parameter, WorkflowParameter)
                    and (
                        definition_parameter.workflow_parameter_type == WorkflowParameterType.FILE_URL
                        or (
                            definition_parameter.workflow_parameter_type == WorkflowParameterType.CREDENTIAL_ID
                            and definition_parameter.default_value is None
                        )
                    )
                    and definition_parameter.key not in workflow_run_context.values
                ):
                    workflow_run_context.parameters[definition_parameter.key] = definition_parameter
                    workflow_run_context.values[definition_parameter.key] = None

        for output_parameter in workflow_output_parameters:
            if output_parameter.key in workflow_run_context.parameters:
                raise OutputParameterKeyCollisionError(output_parameter.key)
            workflow_run_context.parameters[output_parameter.key] = output_parameter

        if block_outputs:
            for label, value in block_outputs.items():
                workflow_run_context.values[f"{label}_output"] = value
                workflow_run_context.register_block_reference_variable(label, value, carried=True)
            if context:
                for password in skyvern_context.recorded_new_account_passwords(block_outputs):
                    context.add_new_account_password(password)

        for secret_parameter in secret_parameters:
            if isinstance(secret_parameter, AWSSecretParameter):
                await workflow_run_context.register_aws_secret_parameter_value(secret_parameter)
            elif isinstance(secret_parameter, AzureSecretParameter):
                await workflow_run_context.register_azure_secret_parameter_value(secret_parameter)
            elif isinstance(secret_parameter, CredentialParameter):
                await workflow_run_context.register_credential_parameter_value(secret_parameter, organization)
            elif isinstance(secret_parameter, OnePasswordCredentialParameter):
                async with record_credential_fetch(secret_parameter, "onepassword"):
                    await workflow_run_context.register_onepassword_credential_parameter_value(
                        secret_parameter, organization
                    )
            elif isinstance(secret_parameter, AzureVaultCredentialParameter) and is_azure_login_left_empty(
                secret_parameter, workflow_run_context._resolve_parameter_value
            ):
                await workflow_run_context._enforce_scoped_credential_use(organization.organization_id)
                # Null, as a blank saved login is. No vault is read, so no credential fetch is logged.
                workflow_run_context.parameters[secret_parameter.key] = secret_parameter
                workflow_run_context.values[secret_parameter.key] = None
            elif isinstance(secret_parameter, AzureVaultCredentialParameter):
                async with record_credential_fetch(secret_parameter, CredentialVaultType.AZURE_VAULT):
                    await workflow_run_context.register_azure_vault_credential_parameter_value(
                        secret_parameter, organization
                    )
            elif isinstance(secret_parameter, BitwardenLoginCredentialParameter):
                async with record_credential_fetch(secret_parameter, CredentialVaultType.BITWARDEN):
                    await workflow_run_context.register_bitwarden_login_credential_parameter_value(
                        secret_parameter, organization
                    )
            elif isinstance(secret_parameter, BitwardenCreditCardDataParameter):
                async with record_credential_fetch(secret_parameter, CredentialVaultType.BITWARDEN):
                    await workflow_run_context.register_bitwarden_credit_card_data_parameter_value(
                        secret_parameter, organization
                    )
            elif isinstance(secret_parameter, BitwardenSensitiveInformationParameter):
                async with record_credential_fetch(secret_parameter, CredentialVaultType.BITWARDEN):
                    await workflow_run_context.register_bitwarden_sensitive_information_parameter_value(
                        secret_parameter, organization
                    )
        workflow_run_context.treat_code_addresses_as_usernames()

        for context_parameter in context_parameters:
            # All context parameters will be registered with the context manager during initialization but the values
            # will be calculated and set before and after each block execution
            # values sometimes will be overwritten by the block execution itself
            workflow_run_context.parameters[context_parameter.key] = context_parameter

        # Compute once and cache whether secrets should be included in templates
        workflow_run_context.include_secrets_in_templates = (
            await workflow_run_context._should_include_secrets_in_templates()
        )

        return workflow_run_context

    def __init__(
        self,
        workflow_title: str,
        workflow_id: str,
        workflow_permanent_id: str,
        workflow_run_id: str,
        aws_client: AsyncAWSClient,
        workflow: "Workflow | None" = None,
        inherited_workflow_system_prompt: str | None = None,
        mask_secrets: bool = False,
        attempt_number: int = 1,
        parent_workflow_run_id: str | None = None,
        requested_by: str | None = None,
        powerbi_hop_tokens: Mapping[str, str] | None = None,
        powerbi_hop_refusals: Mapping[str, str] | None = None,
        waiting_run_hides_usernames: bool = False,
    ) -> None:
        self.workflow_title = workflow_title
        self.workflow_id = workflow_id
        self.workflow_permanent_id = workflow_permanent_id
        self.workflow_run_id = workflow_run_id
        self.parent_workflow_run_id = parent_workflow_run_id
        # Keep the observed browser binding until the run finishes, even if its cached wrapper retires.
        self.browser_session_download_binding: tuple[str, str, DownloadBinding] | None = None
        self.requested_by = requested_by
        self._powerbi_hop_tokens = dict(powerbi_hop_tokens or {})
        self._powerbi_hop_refusals = dict(powerbi_hop_refusals or {})
        self.attempt_number = attempt_number
        self.workflow = workflow
        self.mask_secrets: bool = mask_secrets
        self.waiting_run_hides_usernames = waiting_run_hides_usernames
        # Runs whose outputs a block of this run copies once they end. The block adds the id before it starts the run.
        self.awaited_run_ids: set[str] = set()
        # Joined raw workflow_system_prompt(s) from ancestor workflows (outermost
        # first) collected by walking workflow_run.parent_workflow_run_id at
        # execute_workflow time. Jinja-rendered on demand and concatenated with
        # this workflow's own workflow_system_prompt inside
        # resolve_effective_workflow_system_prompt so parent-workflow rules flow
        # into every child block and agent (SKY-9147).
        self.inherited_workflow_system_prompt = inherited_workflow_system_prompt
        # Sentinel for the lazy-resolved effective workflow_system_prompt cache.
        # Using a sentinel (not None) so "resolved to None" is distinguishable
        # from "not yet resolved". Invalidated by set_workflow() because late
        # hydration can change the workflow's own workflow_system_prompt.
        self._effective_workflow_system_prompt_cache: str | None = None
        self._effective_workflow_system_prompt_resolved: bool = False
        # Per-block record of the effective workflow_system_prompt once a block
        # has run through ``Block._apply_workflow_system_prompt``. Keyed by
        # block label. ``None`` is a valid recorded value (block opted out).
        # Read by the script path (``RealSkyvernPageAi.ai_extract``) so a
        # cached-script extraction uses the same string the agent path would
        # — single source of truth, no re-resolving the opt-out from the
        # workflow definition in two places (SKY-9147).
        self._block_workflow_system_prompts: dict[str, str | None] = {}
        self._step_notes_by_label: dict[str, str] | None = None
        self.blocks_metadata: dict[str, BlockMetadata] = {}
        # Kept apart from values and blocks_metadata so no template or branch-evaluation snapshot can see it.
        self.block_outcomes: dict[str, BlockOutcome] = {}
        self.parameters: dict[str, PARAMETER_TYPE] = {}
        self.values: dict[str, Any] = {}
        self.secrets: dict[str, Any] = {}
        # Values of inputs marked redacted. Kept apart from secrets, which are also hidden from the model.
        self.redacted_values: frozenset[str] = frozenset()
        # Placeholders for the parent run's secret inputs, in a Task V2 block's inner run, which has no inputs.
        self.inherited_secret_input_placeholders: frozenset[str] = frozenset()
        self._platform_smtp_secret_ids: dict[str, str] = {}
        self._bitwarden_email: str | None = None
        self._bitwarden_resolved_collection_id: str | None = None
        self.workflow_run_outputs: dict[str, Any] = {}
        self.carried_block_labels: set[str] = set()
        # In memory only, so a retried or resumed attempt starts empty.
        self.succeeded_code_block_labels: set[str] = set()
        # Agent steps one of whose calls read private data. In memory only, so a resumed attempt starts empty.
        self.private_read_agent_steps: set[str] = set()
        # The run's parameters, each saved block's fields and what it reads, worked out by an agent step that needs
        # them and again when the parameters change.
        self.agent_step_block_reads: tuple[frozenset[str], dict[str, dict[str, Any]], dict[str, set[str]]] | None = None
        # Blocks whose loop iterates page-derived values: their current_value/current_item came from a page.
        self.page_derived_loop_labels: set[str] = set()
        # ContextParameter keys a page-derived loop wrote. Never cleared: the value outlives the loop.
        self.page_derived_context_keys: set[str] = set()
        # ContextParameter keys that a loop wrote, and whether an event filled the list that it ran over.
        self.event_filled_context_keys: dict[str, bool] = {}
        # Page-derived roots the effective workflow_system_prompt reads, set when it is resolved.
        self.workflow_system_prompt_page_roots: dict[str, RootClass] = {}
        # The ``(is_page, text)`` runs of the effective workflow_system_prompt's parts, and by label of each block's
        # notes as last rendered.
        self._workflow_system_prompt_segments: list[tuple[tuple[bool, str], ...]] = []
        self._block_notes_segments: dict[str, tuple[tuple[bool, str], ...]] = {}
        self._aws_client = aws_client
        self.organization_id: str | None = None
        self.browser_session_id: str | None = None
        self.include_secrets_in_templates: bool = False
        self.credential_totp_identifiers: dict[str, str] = {}
        # Usernames of logins saved with a password, read by Task V3; narrower than `username_secret_ids`.
        self.login_identifier_secret_ids: set[str] = set()
        # Ids that a run output leaves readable: a login's username, with or without a password, and text derived from
        # usernames alone. `_readable_username_ids` leaves out the ones that stay hidden.
        self.username_secret_ids: set[str] = set()
        # Secret ids minted for a card number or CVV, recorded where the vault field is known rather
        # than re-derived from the id, so the visual mask does not depend on parsing the id back.
        self.card_secret_ids: set[str] = set()
        self.resolved_credential_parameter_ids: dict[str, str] = {}
        self.registered_credential_parameter_ids: dict[str, str] = {}
        self._credential_authorization_started = False
        self.authorized_credential_ids: set[str] = set()
        self.authorized_vault_item_ids: set[tuple[str, str | None, str]] = set()
        # tested_url per credential parameter key: where each credential's secrets may be released.
        self.credential_tested_urls: dict[str, str] = {}
        self.credential_extra_site_urls: dict[str, list[str]] = {}
        # The sites each Bitwarden login's item is saved for, which a code block checks its release against.
        self.bitwarden_login_sites: dict[str, list[LoginSite]] = {}
        self.materialized_file_paths: dict[str, tuple[str, str]] = {}
        self.runtime_otp_values: set[str] = set()
        # One-time codes that a person typed in the app, each with the placeholder that a model got for it, if any.
        self.typed_code_placeholders: dict[str, str | None] = {}
        # Code identifiers whose last wait in this run ended without a code, or whose last code a person typed.
        self.ask_person_at_once_for: set[str] = set()
        # The live `secrets` and `runtime_otp_values` of every run started from this one; they outlive its context.
        self.started_run_secrets: list[tuple[dict[str, Any], set[str]]] = []
        self._failure_evidence_capture: _FailureEvidenceCapture | None = None

    @property
    def hides_usernames(self) -> bool:
        """A run that waits for this one copies its outputs into its own, so its Mask Secrets setting counts too."""
        return self.mask_secrets or self.waiting_run_hides_usernames

    @property
    def has_failure_evidence_capture(self) -> bool:
        return self._failure_evidence_capture is not None

    def start_failure_evidence_capture(
        self,
        workflow_run_block_id: str,
        capture: Callable[[asyncio.Event], Awaitable[None]],
    ) -> bool:
        """Own one optional capture until it is authorized, cancelled, or drained."""
        if self._failure_evidence_capture is not None:
            LOG.warning(
                "Skipping failure evidence capture because this run already owns one",
                workflow_run_id=self.workflow_run_id,
                workflow_run_block_id=workflow_run_block_id,
                owned_workflow_run_block_id=self._failure_evidence_capture.workflow_run_block_id,
            )
            return False

        authorization = asyncio.Event()

        async def run_capture() -> None:
            try:
                await capture(authorization)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.warning(
                    "Failure evidence capture failed; continuing",
                    workflow_run_id=self.workflow_run_id,
                    workflow_run_block_id=workflow_run_block_id,
                    exc_info=True,
                )

        task = asyncio.create_task(run_capture())
        self._failure_evidence_capture = _FailureEvidenceCapture(
            workflow_run_block_id=workflow_run_block_id,
            authorization=authorization,
            task=task,
        )
        return True

    def authorize_failure_evidence_capture(self, workflow_run_block_id: str) -> bool:
        capture = self._failure_evidence_capture
        if capture is None or capture.workflow_run_block_id != workflow_run_block_id:
            return False
        capture.authorization.set()
        return True

    async def cancel_failure_evidence_capture(self) -> None:
        capture = self._failure_evidence_capture
        if capture is None:
            return
        capture.task.cancel()
        try:
            await asyncio.shield(capture.task)
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if caller is not None and caller.cancelling():
                with suppress(asyncio.CancelledError):
                    await capture.task
                raise
            # The owned task reached its requested cancellation; its cancellation is consumed here.
        finally:
            if self._failure_evidence_capture is capture:
                self._failure_evidence_capture = None

    async def drain_failure_evidence_capture(self) -> None:
        capture = self._failure_evidence_capture
        if capture is None:
            return
        try:
            async with asyncio.timeout(BROWSER_CLOSE_TIMEOUT):
                await asyncio.shield(capture.task)
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if caller is not None and caller.cancelling():
                capture.task.cancel()
                with suppress(asyncio.CancelledError):
                    await capture.task
                raise
            # A continuation can cancel the owned capture while cleanup is already draining it.
            # Its cancellation is consumed here after the continuation has joined the task.
        except TimeoutError:
            LOG.warning(
                "Failure evidence capture exceeded browser cleanup deadline; cancelling",
                workflow_run_id=self.workflow_run_id,
                workflow_run_block_id=capture.workflow_run_block_id,
            )
            capture.task.cancel()
            with suppress(asyncio.CancelledError):
                await capture.task
            # The suppressed join above also swallows a cancel aimed at this caller, so restore it
            # the way both branches above do; cleanup owns the teardown that follows either way.
            caller = asyncio.current_task()
            if caller is not None and caller.cancelling():
                raise asyncio.CancelledError
        finally:
            if self._failure_evidence_capture is capture:
                self._failure_evidence_capture = None

    def set_workflow(self, workflow: "Workflow") -> None:
        """
        Update the cached workflow object in the context.
        This is used when the workflow is fetched from the database as a fallback.
        """
        self.workflow = workflow
        # Late-hydrated workflow may carry a different workflow_system_prompt than
        # what was visible at construction time. Drop the cache so the next
        # resolve_effective_workflow_system_prompt() re-renders against the new
        # definition.
        self._effective_workflow_system_prompt_resolved = False
        self._effective_workflow_system_prompt_cache = None
        self._step_notes_by_label = None

    def get_parameter(self, key: str) -> Parameter:
        return self.parameters[key]

    def platform_smtp_parameter_keys(self) -> set[str]:
        return {
            key
            for key, parameter in self.parameters.items()
            if isinstance(parameter, AWSSecretParameter) and _is_platform_smtp_aws_key(parameter.aws_key)
        }

    def reject_platform_smtp_references(self, value: object, *, exact: bool = True) -> None:
        if any(_references_parameter(value, key, exact=exact) for key in self.platform_smtp_parameter_keys()):
            raise InvalidWorkflowDefinition("Platform-managed secrets are restricted to platform email delivery.")

    def reject_platform_smtp_template_references(self, template: str) -> None:
        for parameter in self.parameters.values():
            if (
                isinstance(parameter, AWSSecretParameter)
                and _is_platform_smtp_aws_key(parameter.aws_key)
                and _references_parameter(template, parameter.key, exact=False)
            ):
                raise InvalidWorkflowDefinition("Platform-managed secrets are restricted to platform email delivery.")

    def platform_smtp_placeholders(self) -> dict[str, str]:
        placeholders = self._platform_smtp_secret_ids.copy()
        for key in self.platform_smtp_parameter_keys():
            parameter = self.parameters[key]
            value = self.values.get(key)
            if isinstance(parameter, AWSSecretParameter) and isinstance(value, str) and value in self.secrets:
                placeholders.setdefault(value, parameter.aws_key)
        return placeholders

    def agent_unmasked_platform_secret_ids(self) -> set[str]:
        return {
            token
            for token, aws_key in self.platform_smtp_placeholders().items()
            if aws_key == PLATFORM_SMTP_AWS_KEYS["smtp_port"]
            or not isinstance(self.secrets.get(token), str)
            or len(self.secrets[token]) < MIN_UNANCHORED_SECRET_LENGTH
        }

    def agent_redactable_secret_values(self) -> set[str]:
        excluded = self.agent_unmasked_platform_secret_ids()
        return {
            value for key, value in self.secrets.items() if key not in excluded and isinstance(value, str) and value
        }

    def mask_platform_smtp_for_agent(self, data: Any) -> Any:
        # Every text for an agent step's model comes through here, so a password that v3 made stays its placeholder.
        data = skyvern_context.redact_new_account_passwords(data)
        keys = self.platform_smtp_parameter_keys()
        placeholders = self.platform_smtp_placeholders()
        excluded = self.agent_unmasked_platform_secret_ids()
        secret_values = {
            value
            for token in placeholders
            if token not in excluded and isinstance((value := self.secrets.get(token)), str) and value
        }
        if not keys and not placeholders:
            return data
        tokens = sorted(placeholders, key=len, reverse=True)
        secrets = sorted(secret_values, key=len, reverse=True)

        def mask(value: Any) -> Any:
            if isinstance(value, str):
                for secret in (*tokens, *secrets):
                    value = value.replace(secret, "*****")
                return value
            if isinstance(value, dict):
                return {mask(key): mask(item) for key, item in value.items()}
            if isinstance(value, list):
                return [mask(item) for item in value]
            if isinstance(value, tuple):
                return tuple(mask(item) for item in value)
            return value

        return mask(data)

    def get_powerbi_hop_token(self, block_label: str) -> str | None:
        """Return the run capability kept outside workflow values and template data."""
        token = self._powerbi_hop_tokens.get(block_label)
        return token if isinstance(token, str) else None

    def get_gmail_hop_token(self, block_label: str) -> str | None:
        return self.get_powerbi_hop_token(block_label)

    def get_powerbi_hop_refusal(self, block_label: str) -> str | None:
        """Return why the run was issued no capability for this block; the block owns the known reason codes."""
        refusal = self._powerbi_hop_refusals.get(block_label)
        return refusal if isinstance(refusal, str) else None

    def get_gmail_hop_refusal(self, block_label: str) -> str | None:
        return self.get_powerbi_hop_refusal(block_label)

    def get_value(self, key: str) -> Any:
        """
        Get the value of a parameter. If the parameter is an AWS secret, the value will be the random secret id, not
        the actual secret value. This will be used when building the navigation payload since we don't want to expose
        the actual secret value in the payload.
        """
        parameter = self.parameters.get(key)
        if isinstance(parameter, AWSSecretParameter) and _is_platform_smtp_aws_key(parameter.aws_key):
            raise InvalidWorkflowDefinition("Platform-managed secrets are restricted to platform email delivery.")
        return self.values[key]

    def has_parameter(self, key: str) -> bool:
        return key in self.parameters

    def get_value_or_none(self, key: str) -> Any:
        """Like ``get_value``, but None for a parameter that was never registered.

        A secret whose lookup failed is never registered, so callers that want to report
        the missing configuration must not raise KeyError reaching for it.
        """
        return self.values.get(key)

    def has_value(self, key: str) -> bool:
        return key in self.values

    def set_value(self, key: str, value: Any) -> None:
        self.values[key] = value

    def get_resolved_credential_parameter_id(self, key: str) -> str | None:
        return self.resolved_credential_parameter_ids.get(key)

    def update_block_metadata(self, label: str, metadata: BlockMetadata) -> None:
        if label in self.blocks_metadata:
            self.blocks_metadata[label].update(metadata)
            return
        # Stored as a copy: a caller's dict kept by reference would be rewritten by a later update for this label.
        self.blocks_metadata[label] = metadata.copy()

    def get_block_metadata(self, label: str | None) -> BlockMetadata:
        if label is None:
            label = ""
        return self.blocks_metadata.get(label, BlockMetadata())

    def record_block_outcome(
        self, label: str, status: BlockStatus, error_codes: Sequence[str], failure_reason: str | None
    ) -> None:
        if failure_reason is not None:
            # Mask before cutting: a cut can leave the head of a secret in the stored reason.
            failure_reason = str(self.mask_secrets_in_data(failure_reason))[:BLOCK_OUTCOME_FAILURE_REASON_MAX_CHARS]
        self.block_outcomes[label] = BlockOutcome(
            status=status, error_codes=list(error_codes), failure_reason=failure_reason
        )

    def get_block_outcome(self, label: str) -> BlockOutcome | None:
        return self.block_outcomes.get(label)

    def file_url_parameter_keys(self) -> list[str]:
        return [
            key
            for key, parameter in self.parameters.items()
            if isinstance(parameter, WorkflowParameter)
            and parameter.workflow_parameter_type == WorkflowParameterType.FILE_URL
        ]

    async def run_files(self, reserved: Iterable[str] = ()) -> dict[str, FileInfo]:
        """This run's files by name: FILE_URL parameters by key, then registered downloads by filename. A download
        named like a parameter, a block output or a ``reserved`` name is left out, since those names resolve first."""
        files: dict[str, FileInfo] = {}
        for key in self.file_url_parameter_keys():
            if url := file_url_of(self.values.get(key)):
                files[key] = FileInfo(url=url, filename=key)
        if not self.organization_id:
            return files
        taken = set(self.parameters) | set(self.workflow_run_outputs) | set(reserved)
        run_download_id = resolve_run_download_id(skyvern_context.current(), fallback_run_id=self.workflow_run_id)
        downloads = await app.STORAGE.get_current_attempt_downloaded_files(self.organization_id, run_download_id)
        oldest_first = sorted(downloads, key=lambda file: file.modified_at.timestamp() if file.modified_at else 0.0)
        for download in oldest_first:
            if not download.filename:
                continue
            if download.filename in taken:
                LOG.info("Download left out of the run's files: its name is in use", run_file=download.filename)
                continue
            name, attempt = download.filename, 0
            while name in files:
                attempt += 1
                name = _sibling_filename(download.filename, attempt)
            files[name] = download
        return files

    def record_block_workflow_system_prompt(self, label: str, value: str | None) -> None:
        """Record the effective ``workflow_system_prompt`` a block resolved to.

        Called by ``Block._apply_workflow_system_prompt`` (agent path) and by
        the script-path dispatch before handing execution to cached code. Both
        paths use the same recorded value in ``ai_extract`` so agent and
        script extractions for the same block hash to the same cache key and
        the same LLM input.
        """
        if label:
            self._block_workflow_system_prompts[label] = value

    def get_block_workflow_system_prompt(self, label: str | None) -> tuple[bool, str | None]:
        """Return ``(recorded, value)`` for a block label.

        ``recorded`` is True only when the block has actually run through
        ``_apply_workflow_system_prompt`` — a recorded ``None`` (opt-out) is
        distinguished from "never recorded" so callers can fall back safely
        for non-block invocations (e.g. standalone scripts).
        """
        if label and label in self._block_workflow_system_prompts:
            return True, self._block_workflow_system_prompts[label]
        return False, None

    def resolve_noted_block_system_prompt(self, label: str | None) -> str | None:
        """The system prompt the block's non-cached run sends, only when the block has notes; else None."""
        if not label:
            return None
        notes_section = self.resolve_block_notes_section(label)
        if not notes_section:
            return None
        recorded, value = self.get_block_workflow_system_prompt(label)
        if recorded:
            return value
        if self.workflow is not None and block_opts_out_of_workflow_prompt(
            self.workflow.workflow_definition.blocks, label
        ):
            return notes_section
        return "\n\n".join(part for part in (self.resolve_effective_workflow_system_prompt(), notes_section) if part)

    def resolve_block_notes_section(self, label: str) -> str | None:
        """Render the notes this block reads; child workflows never inherit them."""
        if self._step_notes_by_label is None:
            definition = self.workflow.workflow_definition if self.workflow is not None else None
            self._step_notes_by_label = definition_step_notes(definition) if definition is not None else {}
        raw = self._step_notes_by_label.get(label)
        return format_notes_section(self._render_block_notes(raw, label) if raw else None)

    def customer_gave_address(self, label: str | None) -> bool:
        """Whether the workflow's block ``label`` has its address from the customer, and not from a page."""
        # Imported here because workflow blocks import the run context.
        from skyvern.forge.sdk.workflow.models.block import BaseTaskBlock, get_all_blocks

        blocks = get_all_blocks(self.workflow.workflow_definition.blocks) if self.workflow is not None else []
        return any(
            isinstance(block, BaseTaskBlock) and block.label == label and block.customer_gave_address(self)
            for block in blocks
        )

    def _render_block_notes(self, raw: str, label: str) -> str:
        """Keep page data and credentials unrendered; a note must never fail its step."""
        # Notes that stay unrendered are their author's words only.
        self._block_notes_segments[label] = ((False, raw),)
        if "{" not in raw:
            return raw
        try:
            template = jinja_sandbox_env.from_string(raw)
            names = get_jinja_template_variable_roots(raw, jinja_sandbox_env)
            credential_keys = {
                key
                for key, parameter in self.parameters.items()
                if parameter.parameter_type.is_secret_or_credential()
                or (isinstance(parameter, WorkflowParameter) and parameter.workflow_parameter_type.is_credential_type())
            }
            if names & credential_keys or classify_roots(names, self, label, jinja_sandbox_env):
                return raw
            template_data: dict[str, Any] = self.values.copy()
            template_data.setdefault("workflow_title", self.workflow_title)
            template_data.setdefault("workflow_id", self.workflow_id)
            template_data.setdefault("workflow_permanent_id", self.workflow_permanent_id)
            template_data.setdefault("workflow_run_id", self.workflow_run_id)
            template_data.setdefault("browser_session_id", self.browser_session_id or "")
            template_data.setdefault("current_date", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
            template_data.update(
                {key: value for key, value in self.get_block_metadata(label).items() if key in _LOOP_TEMPLATE_KEYS}
            )
            if names - template_data.keys() - jinja_sandbox_env.globals.keys():
                return raw
            rendered = template.render(template_data)
            register_secret_derived_output(
                self.secrets,
                template,
                raw,
                template_data,
                rendered,
                excluded_secret_ids=self.agent_unmasked_platform_secret_ids(),
                username_secret_ids=self.username_secret_ids,
                login_identifier_secret_ids=self.login_identifier_secret_ids,
            )
            if notes := rendered.strip():
                render = render_page_derived(raw, rendered, jinja_sandbox_env, template_data, self, label)
                self._block_notes_segments[label] = strip_segments(render.strict_segments or ((True, rendered),))
            return notes or raw
        except Exception:
            LOG.warning(
                "Block notes did not render; sending them unrendered",
                block_label=label,
                workflow_run_id=self.workflow_run_id,
                exc_info=True,
            )
            return raw

    def resolve_effective_workflow_system_prompt(self) -> str | None:
        """Return the effective workflow-level system prompt for this run.

        Concatenates any prompt inherited from ancestor workflows (propagated via
        ``WorkflowTriggerBlock`` — outermost first) with this workflow's own
        ``workflow_system_prompt``. Jinja substitutions are rendered against this
        run's values for both portions so ancestor templates can still reference
        common variables like ``workflow_title``; placeholders that only exist in
        the parent's context render empty under non-strict mode. Parts join with
        a blank line so distinct rule sets stay readable to the LLM. Returns
        ``None`` when nothing is configured at any level so callers can short-
        circuit on a simple falsy check.

        The resolved string is cached on first call and reused for the life of
        the run so every block sees the same effective prompt — and the LLM
        cache keys that derive from it stay stable across blocks. The cache is
        invalidated in ``set_workflow`` for the late-hydration path.
        """
        if self._effective_workflow_system_prompt_resolved:
            return self._effective_workflow_system_prompt_cache
        own_raw: str | None = None
        if self.workflow is not None and self.workflow.workflow_definition is not None:
            candidate = self.workflow.workflow_definition.workflow_system_prompt
            # ``isinstance`` guard: a malformed workflow definition (or a test
            # MagicMock whose attribute access returns another mock) could
            # hand us a non-string here. Jinja's ``from_string`` would then
            # raise ``Can't compile non template nodes`` deep inside the
            # render path. Narrowing to ``str`` keeps the fallback silent.
            if isinstance(candidate, str):
                own_raw = candidate
        inherited = (
            self.inherited_workflow_system_prompt if isinstance(self.inherited_workflow_system_prompt, str) else None
        )
        parts: list[str] = []
        self.workflow_system_prompt_page_roots = {}
        self._workflow_system_prompt_segments = []
        for raw in (inherited, own_raw):
            if raw:
                part, render = self.render_workflow_level_template(raw)
                self.workflow_system_prompt_page_roots.update(render.root_classes)
                if part:
                    parts.append(part)
                    self._workflow_system_prompt_segments.append(render.strict_segments or ((True, part),))
        resolved = "\n\n".join(parts) if parts else None
        self._effective_workflow_system_prompt_cache = resolved
        self._effective_workflow_system_prompt_resolved = True
        return resolved

    def system_prompt_render(self, system_prompt: str, notes_label: str | None) -> PageDerivedRender:
        """What a page or an event wrote in a task's system prompt, which is made of the workflow's prompt and of the
        notes of the block ``notes_label``. Any other text has no known source."""
        rules, notes = self._workflow_system_prompt_segments, self._block_notes_segments.get(notes_label or "")
        section = [((False, f"{NOTES_SECTION_HEADER}\n"), *notes)] if notes else []
        for parts in (rules, section, [*rules, *section]):
            joined = [run for part in parts for run in ((False, "\n\n"), *part)][1:]
            # Hidden as in the task row.
            segments = tuple(skyvern_context.redact_new_account_passwords(joined))
            if "".join(text for _, text in segments) == system_prompt:
                return PageDerivedRender(status="marked", segments=segments, strict_segments=segments)
        return NO_RENDER_RECORD

    def render_workflow_level_template(self, raw_template: str) -> tuple[str, PageDerivedRender]:
        """Render a Jinja template against workflow-scoped variables only, and tell what in it a page or an event wrote.

        Shared by every path that resolves the workflow-level workflow_system_prompt
        (block execution, script-path ai_extract) so both produce the same string —
        same cache key, same LLM output. Deliberately omits block-scoped context:
        a workflow-wide prompt has no single "current block" to bind against.
        """
        if not raw_template:
            return raw_template, owner_render(raw_template)

        template_data: dict[str, Any] = self.values.copy()
        template_data.setdefault("workflow_title", self.workflow_title)
        template_data.setdefault("workflow_id", self.workflow_id)
        template_data.setdefault("workflow_permanent_id", self.workflow_permanent_id)
        template_data.setdefault("workflow_run_id", self.workflow_run_id)
        template_data.setdefault("browser_session_id", self.browser_session_id or "")
        template_data.setdefault("current_date", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        template_data["workflow_run_outputs"] = self.workflow_run_outputs
        template_data["workflow_run_summary"] = self.build_workflow_run_summary()

        if missing_variables := get_missing_variables(raw_template, template_data):
            if settings.WORKFLOW_TEMPLATING_STRICTNESS == "strict":
                # A dotted name or a present root is a nested miss, which names no reference.
                absent_roots = sorted(
                    name for name in missing_variables if name.isidentifier() and name not in template_data
                )
                raise MissingJinjaVariables(
                    template=raw_template,
                    variables=missing_variables,
                    missing_references=absent_roots,
                    render_cause=TemplateRenderCause(
                        RenderFailureKind.MISSING_REFERENCE
                        if absent_roots
                        else RenderFailureKind.MISSING_KEY_OR_ATTRIBUTE,
                        field_name="workflow_system_prompt",
                    ),
                )
            # Non-strict mode silently renders undefined variables as empty strings,
            # which makes typos like {{ persona }} invisible to the user. Emit a
            # warning so the operator has a breadcrumb when a workflow_system_prompt
            # isn't picking up the value they expected.
            LOG.warning(
                "Undefined Jinja variables in workflow-level template; rendering them as empty strings",
                missing_variables=missing_variables,
                workflow_run_id=self.workflow_run_id,
                workflow_permanent_id=self.workflow_permanent_id,
            )

        template = jinja_sandbox_env.from_string(raw_template)
        rendered = template.render(template_data)
        register_secret_derived_output(
            self.secrets,
            template,
            raw_template,
            template_data,
            rendered,
            excluded_secret_ids=self.agent_unmasked_platform_secret_ids(),
            username_secret_ids=self.username_secret_ids,
            login_identifier_secret_ids=self.login_identifier_secret_ids,
        )
        return rendered, render_page_derived(raw_template, rendered, jinja_sandbox_env, template_data, self, None)

    async def _should_include_secrets_in_templates(self) -> bool:
        """
        Check if secrets should be included in template formatting based on experimentation provider.
        This check is done once per workflow run context to avoid repeated calls.
        """
        return await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
            "CODE_BLOCK_ENABLED",
            self.workflow_run_id,
            properties={"organization_id": self.organization_id},
        )

    def credential_template_entries(
        self,
        declared_parameter_keys: Iterable[str],
        *,
        resolve_credential_dicts: bool,
    ) -> dict[str, Any]:
        """Template entries for the credential parameters a block declares. Secrets never enter
        template data for parameters the block did not declare — the same boundary the block
        execution namespace applies — so the copilot approval gate can scope to declared references."""
        entries: dict[str, Any] = {}
        for key in declared_parameter_keys:
            value = self.values.get(key)
            if not isinstance(value, dict) or "context" not in value:
                continue
            # A password-less credential registers "password" as a literal "" rather than a
            # placeholder id, so username alone marks the password shape; the secrets lookup
            # below misses on "" and falls back to "", which is the value it actually holds.
            has_password_shape = "username" in value
            if not has_password_shape and "secret_value" not in value:
                continue
            for field in ("username", "password"):
                secret_id = value.get(field, "")
                entries[f"{key}_real_{field}"] = (
                    self.get_original_secret_value_or_none(secret_id) if secret_id in self.secrets else ""
                )
            if resolve_credential_dicts:
                resolved_credential = value.copy()
                for credential_field, credential_placeholder in value.items():
                    if credential_field == "context":
                        continue
                    secret_value = self.get_original_secret_value_or_none(credential_placeholder)
                    if secret_value is not None:
                        resolved_credential[credential_field] = secret_value
                resolved_credential.pop("context", None)
                entries[key] = resolved_credential
        return entries

    def get_original_secret_value_or_none(self, secret_id_or_value: Any) -> Any:
        """
        Get the original secret value from the secrets dict. If the secret id is not found, return None.

        This function can be called with any possible parameter value, not just the random secret id.

        All the obfuscated secret values are strings, so if the parameter value is a string, we'll assume it's a
        parameter value and return it.

        If the parameter value is a string, it could be a random secret id or an actual parameter value. We'll check if
        the parameter value is a key in the secrets dict. If it is, we'll return the secret value. If it's not, we'll
        assume it's an actual parameter value and return it.

        """
        if isinstance(secret_id_or_value, str) and any(
            token in secret_id_or_value for token in self._platform_smtp_secret_ids
        ):
            if any(
                token in self._platform_smtp_secret_ids for token in self._scan_placeholder_tokens(secret_id_or_value)
            ):
                raise InvalidWorkflowDefinition("Platform-managed secrets are restricted to platform email delivery.")
        if len(self.secrets) == 0:
            return None
        if isinstance(secret_id_or_value, str):
            if secret_id_or_value.startswith(RANDOM_SECRET_ID_PREFIX):
                if secret_id_or_value in self.secrets:
                    return self.secrets[secret_id_or_value]
                resolved = self._resolve_embedded_placeholders(secret_id_or_value)
                if resolved is not None:
                    return resolved
                raise ImaginarySecretValue(secret_id_or_value)
            else:
                direct = self.secrets.get(secret_id_or_value)
                if direct is not None:
                    return direct
                if RANDOM_SECRET_ID_PREFIX in secret_id_or_value:
                    resolved = self._resolve_embedded_placeholders(secret_id_or_value)
                    if resolved is not None:
                        return resolved
                    remaining = secret_id_or_value
                    for key in self.secrets:
                        remaining = remaining.replace(key, "")
                    if RANDOM_SECRET_ID_PREFIX in remaining:
                        raise ImaginarySecretValue(secret_id_or_value)
                return None
        return None

    def resolve_smtp_secret(self, block: "SendEmailBlock", parameter: AWSSecretParameter) -> Any:
        value = self.get_value_or_none(parameter.key)
        if value is None:
            return None
        if _is_platform_smtp_aws_key(parameter.aws_key):
            from skyvern.forge.sdk.workflow.models.block import SendEmailBlock

            if (
                not isinstance(block, SendEmailBlock)
                or block.transport in (EmailTransport.GMAIL, EmailTransport.OUTLOOK)
                or block.has_custom_smtp()
                or not isinstance(value, str)
                or self._platform_smtp_secret_ids.get(value) != parameter.aws_key
                or not any(
                    binding.key == parameter.key and binding.aws_key == parameter.aws_key
                    for binding in _platform_smtp_bindings(block, list(self.parameters.values())).values()
                )
            ):
                raise InvalidWorkflowDefinition("Platform-managed secrets are restricted to platform email delivery.")
            return self.secrets.get(value)
        return self.get_original_secret_value_or_none(value)

    def _scan_placeholder_tokens(self, text: str) -> list[str]:
        """Scan *text* for registered placeholder keys, longest-first.

        TODO: Define placeholder token boundaries before changing this to
        reject prefix matches such as ``placeholder_AAAA_month_extra``; cases
        like ``placeholder_AAAA_month-extra`` need an explicit grammar.
        """
        known_keys = sorted(
            (k for k in self.secrets if k.startswith(RANDOM_SECRET_ID_PREFIX)),
            key=len,
            reverse=True,
        )
        tokens: list[str] = []
        if not known_keys:
            return tokens
        # Every key starts with the prefix, so only its occurrences can match. Index instead of slicing: the
        # text can be megabytes, and re-slicing the remainder per character is quadratic.
        position = text.find(RANDOM_SECRET_ID_PREFIX)
        while position >= 0:
            key = next((key for key in known_keys if text.startswith(key, position)), None)
            if key is None:
                position = text.find(RANDOM_SECRET_ID_PREFIX, position + 1)
            else:
                tokens.append(key)
                position = text.find(RANDOM_SECRET_ID_PREFIX, position + len(key))
        return tokens

    def _resolve_embedded_placeholders(self, text: str) -> str | None:
        """Resolve a string containing multiple embedded placeholder tokens.

        Returns the substituted string, or None if fewer than 2 registered
        tokens were found. Raises ImaginarySecretValue if any ``placeholder_``
        substring remains after substitution (unknown token).
        """
        tokens_found = self._scan_placeholder_tokens(text)
        if len(tokens_found) < 2:
            return None

        result = text
        for token in tokens_found:
            result = result.replace(token, self.get_original_secret_value_or_none(token), 1)
        if RANDOM_SECRET_ID_PREFIX in result:
            raise ImaginarySecretValue(text)
        return result

    def find_embedded_placeholder_tokens(self, text: str) -> list[str]:
        """Extract registered placeholder tokens found in *text*, longest-first."""
        return self._scan_placeholder_tokens(text)

    def find_secret_placeholder_for_value(self, value: object) -> str | None:
        """Return the registered placeholder token whose secret value is exactly *value*.

        Lets an ordinary parameter value that duplicates a stored credential value be shown to the
        planner as the same resolvable placeholder the credential already uses, instead of a raw
        value the LLM-boundary redactor would one-way-replace with ``[REDACTED_SECRET]`` and then
        type verbatim. Only whole-value matches qualify, so a scalar that merely contains a secret
        substring is left for the redactor.

        Only values the redactor itself would treat as secrets are eligible, so this matcher never
        drifts below the redaction floor (short or sentinel values) and never re-tokenizes a value
        that is already a registered placeholder key.
        """
        if not isinstance(value, str) or not value:
            return None
        # Runtime OTP codes are also registered as secrets but have their own resolution path; leave
        # them for it rather than re-representing them here.
        if value in self.runtime_otp_values:
            return None
        if not is_redactable_secret_value(value, self.secrets):
            return None
        for secret_id, secret_value in self.secrets.items():
            if (
                isinstance(secret_id, str)
                and secret_id.startswith(RANDOM_SECRET_ID_PREFIX)
                and isinstance(secret_value, str)
                and secret_value == value
            ):
                return secret_id
        return None

    def represent_plaintext_secrets_as_placeholders(self, payload: Any) -> Any:
        """Return a copy of *payload* with any scalar equal to a registered secret value replaced
        by that secret's resolvable placeholder token.

        Containers are rebuilt so the input is not mutated; non-matching scalars, existing
        placeholders, and non-strings are returned unchanged.
        """
        if isinstance(payload, str):
            token = self.find_secret_placeholder_for_value(payload)
            return token if token is not None else payload
        if isinstance(payload, dict):
            return {key: self.represent_plaintext_secrets_as_placeholders(item) for key, item in payload.items()}
        if isinstance(payload, list):
            return [self.represent_plaintext_secrets_as_placeholders(item) for item in payload]
        return payload

    def mask_secrets_in_reasoning(self, reasoning: str) -> str:
        """``reasoning`` with every registered secret replaced, as the errors[] aggregation masks stored rows."""
        masked = str(self.mask_secrets_in_data(reasoning))
        # mask_secrets_in_data leaves a short secret embedded in longer text; the aggregation replaces those too.
        secrets = {value for value in self.secrets.values() if isinstance(value, str) and value}
        for secret in sorted(secrets, key=len, reverse=True):
            masked = masked.replace(secret, "[redacted]")
        return masked or "[redacted]"

    def mask_secrets_in_data(
        self, data: Any, mask: str = "*****", *, excluded_secret_ids: set[str] | None = None
    ) -> Any:
        """
        Recursively replace registered secret values in data with a mask.
        Used to sanitize HttpRequestBlock output before storing.

        Deliberately NOT gated on the workflow Mask Secrets setting: this sanitizer
        predates the SKY-11822 artifact/LLM redaction stack and backs block-level
        opt-ins such as HttpRequestBlock secret_response_paths, which must keep
        masking regardless of the workflow toggle. The gated stack lives behind
        secret_redaction_enabled_for_run.

        Values shorter than SECRET_SUBSTRING_MIN_LENGTH mask only when they are the entire
        string; a short secret embedded inside a longer scalar is knowingly left unmasked.
        """
        secret_values = _secret_values_to_mask(self.secrets, excluded_secret_ids)
        if not secret_values:
            return data
        return _mask_values(data, lambda _hidden: mask, secret_values, _maskable_substrings(secret_values))

    def secrets_hidden_in_output(self) -> dict[str, Any]:
        """The registered secrets that stay hidden in a run output: all of them except readable login usernames."""
        readable = _readable_username_ids(self.secrets, self.username_secret_ids)
        return {key: value for key, value in self.secrets.items() if key not in readable}

    def mask_secrets_in_output(self, data: Any) -> Any:
        """`mask_secrets_in_data` for a block's output, where a login's username is ordinary data."""
        readable = _readable_username_ids(self.secrets, self.username_secret_ids)
        return self.mask_secrets_in_data(data, excluded_secret_ids=readable)

    def mask_secrets_in_goal(self, text: str, preferred_parameter_keys: Collection[str]) -> str:
        """`text` for an agent that can type placeholders: a hidden credential field shows as its placeholder, any
        other secret as a mask, and readable login usernames as they are. With Mask Secrets on, every secret is a
        mask."""
        if self.mask_secrets:
            return self.mask_secrets_in_data(text)
        placeholders: dict[str, str] = {}
        preferred: dict[str, str] = {}
        hidden_secrets = self.secrets_hidden_in_output()
        for secret_id, value in hidden_secrets.items():
            if not isinstance(value, str) or value in self.runtime_otp_values or is_totp_sentinel(value):
                continue
            parameter_key = self.find_credential_parameter_key_for_secret(secret_id)
            # The engines refuse to type the placeholder of a code or of the address that receives codes.
            if parameter_key is None or is_unresolved_totp_placeholder(secret_id):
                continue
            placeholders.setdefault(value, secret_id)
            if parameter_key in preferred_parameter_keys:
                preferred.setdefault(value, secret_id)
        placeholders |= preferred
        secret_values = _secret_values_to_mask(hidden_secrets)
        return _mask_values(
            text,
            lambda hidden: placeholders.get(hidden, "*****"),
            secret_values,
            _maskable_substrings(secret_values),
        )

    def without_placeholders(self, data: Any) -> Any:
        """`data` an agent returned, with each placeholder of a readable login username turned into the username and
        any other into a mask, because a later HTTP Request block would turn a placeholder into the real value."""
        if self.mask_secrets:
            return data
        placeholders = {secret_id for secret_id in self.secrets if secret_id.startswith(RANDOM_SECRET_ID_PREFIX)}
        usernames = _username_only_values(self.secrets, self.username_secret_ids)

        def shown(placeholder: str) -> str:
            value = self.secrets.get(placeholder)
            return value if value in usernames else "*****"

        return _mask_values(data, shown, placeholders, placeholders)

    def with_secret_inputs(self, data: Any) -> Any:
        """`data` with the value in place of each Secret input's placeholder, for a file that a block writes."""
        secret_inputs = secret_input_placeholders(self)
        if not secret_inputs:
            return data
        placeholders = {secret_id for secret_id in self.secrets if secret_id.startswith(RANDOM_SECRET_ID_PREFIX)}
        return _mask_values(
            data,
            lambda placeholder: self.secrets[placeholder] if placeholder in secret_inputs else placeholder,
            placeholders,
            placeholders,
        )

    async def mask_secrets_in_data_off_loop(
        self,
        data: Any,
        *,
        redacted_inputs: bool = False,
        shortest_secret: int = SECRET_SUBSTRING_MIN_LENGTH,
        usernames_readable: bool = False,
    ) -> Any:
        """`mask_secrets_in_data`, or with `usernames_readable` `mask_secrets_in_output`, in a worker thread, for data
        that only the caller holds."""
        inputs = self.redacted_values - {""} if redacted_inputs else frozenset()

        def values_to_mask() -> set[str]:
            return _secret_values_to_mask(self.secrets_hidden_in_output() if usernames_readable else self.secrets)

        while True:
            secret_values = values_to_mask()
            values = secret_values | inputs
            if not values:
                return data
            substrings = _maskable_substrings(secret_values, inputs, shortest_secret)
            masked = await asyncio.to_thread(_mask_values, data, lambda _hidden: "*****", values, substrings)
            # Another block of the run can register a secret in the meantime.
            if values_to_mask() == secret_values:
                return masked

    def build_workflow_run_summary(self) -> dict[str, Any]:
        """
        Build a workflow-level summary from per-block outputs.

        Aggregates data across all blocks into a single workflow-level structure
        suitable for webhook payloads.

        Returns a dict with:
            - workflow_run_id: The workflow run ID
            - status: The run's own status when set, else the last block's
            - output.extracted_information: Merged extracted_information from all blocks
            - downloaded_files: Aggregated list from all blocks
            - errors: Aggregated list from all blocks
            - failure_reason: The run's own failure reason when its status is set, else the first non-null one found
        """
        last_status: str | None = None
        merged_extracted_information: dict[str, Any] = {}
        aggregated_downloaded_files: list[Any] = []
        aggregated_errors: list[Any] = []
        aggregated_failure_reason: str | None = None

        for _, block_output in self.workflow_run_outputs.items():
            if not isinstance(block_output, dict):
                continue

            block_status = block_output.get("status")
            if block_status:
                last_status = str(block_status)

            extracted_info = block_output.get("extracted_information")
            if isinstance(extracted_info, dict) and not is_non_completed_envelope(block_output):
                merged_extracted_information.update(extracted_info)

            downloaded_files = block_output.get("downloaded_files")
            if downloaded_files:
                aggregated_downloaded_files.extend(downloaded_files)

            errors = block_output.get("errors")
            if errors:
                aggregated_errors.extend(errors)

            if aggregated_failure_reason is None:
                failure_reason = block_output.get("failure_reason")
                if failure_reason:
                    aggregated_failure_reason = failure_reason

        if self.run_status is not None:
            last_status = str(self.run_status)
            aggregated_failure_reason = self.run_failure_reason

        return {
            "workflow_run_id": self.workflow_run_id,
            "status": last_status,
            "output": {"extracted_information": merged_extracted_information},
            "downloaded_files": aggregated_downloaded_files,
            "errors": aggregated_errors,
            "failure_reason": aggregated_failure_reason,
        }

    async def get_secrets_from_password_manager(self) -> dict[str, Any]:
        """
        Get the secrets from the password manager. The secrets dict will contain the actual secret values.
        """
        if self.organization_id is None:
            raise PermissionError("credential not accessible")
        item_id = self.secrets[BitwardenConstants.BW_ITEM_ID]
        collection_id = self.secrets[BitwardenConstants.BW_COLLECTION_ID]
        await self._enforce_context_credential_use(
            self.organization_id,
            vault_item_ids=(
                {
                    (CredentialVaultType.BITWARDEN.value, None, item_id),
                    (CredentialVaultType.BITWARDEN_CONNECTED.value, CONNECTED_BITWARDEN_VAULT_ID, item_id),
                }
                if item_id
                else set()
            ),
            unresolved_vault_item=not item_id,
        )
        scoped = False
        email: str | None
        if (
            self.secrets[BitwardenConstants.CLIENT_ID]
            and self.secrets[BitwardenConstants.CLIENT_SECRET]
            and self._bitwarden_email
        ):
            email = self._bitwarden_email
        else:
            email = app.AGENT_FUNCTION.bitwarden_refetch_email(self._bitwarden_email)
        if email is None and (self._bitwarden_email is None or settings.BITWARDEN_EMAIL):
            scoped = await app.AGENT_FUNCTION.enforce_platform_bitwarden_item_ownership(
                self.organization_id,
                {item_id} if item_id else set(),
                {self._bitwarden_resolved_collection_id} if self._bitwarden_resolved_collection_id else set(),
            )
            if scoped:
                collection_id = self._bitwarden_resolved_collection_id
        try:
            secret_credentials = await BitwardenService.get_secret_value_from_url(
                url=self.secrets[BitwardenConstants.URL],
                client_secret=self.secrets[BitwardenConstants.CLIENT_SECRET],
                client_id=self.secrets[BitwardenConstants.CLIENT_ID],
                master_password=self.secrets[BitwardenConstants.MASTER_PASSWORD],
                bw_organization_id=None
                if scoped and collection_id and not item_id
                else self.secrets[BitwardenConstants.BW_ORGANIZATION_ID],
                bw_collection_ids=self.secrets[BitwardenConstants.BW_COLLECTION_IDS],
                collection_id=collection_id,
                item_id=item_id,
                email=email,
            )
        except BitwardenBaseError as error:
            if scoped:
                self._raise_platform_bitwarden_error(error)
            raise
        return secret_credentials

    @staticmethod
    def generate_random_secret_id() -> str:
        return f"{RANDOM_SECRET_ID_PREFIX}{generate_random_string(length=4)}"

    def register_secret_value(self, secret_value: str, suffix: str | None = None) -> str:
        while True:
            secret_id = self.generate_random_secret_id()
            if suffix:
                secret_id = f"{secret_id}_{suffix}"
            if secret_id not in self.secrets:
                break
        self.secrets[secret_id] = secret_value
        return secret_id

    def _register_username_id(self, secret_id: str) -> None:
        if not self.hides_usernames:
            self.username_secret_ids.add(secret_id)

    def register_secret_form(self, value: str, form: str) -> str:
        """Register `form`, a second copy or spelling of the saved `value`. It counts as a username if `value` does."""
        from_username = value in _username_only_values(self.secrets, self.username_secret_ids)
        secret_id = self.register_secret_value(form)
        if from_username:
            self.username_secret_ids.add(secret_id)
        return secret_id

    def is_text_made_from_usernames(self, value: str) -> bool:
        """Whether `value` is registered only because a template made it from login usernames, not as a saved field."""
        secret_ids = {secret_id for secret_id, held in self.secrets.items() if held == value}
        return (
            bool(secret_ids)
            and secret_ids <= _readable_username_ids(self.secrets, self.username_secret_ids)
            and not any(self.find_credential_parameter_key_for_secret(secret_id) for secret_id in secret_ids)
        )

    def treat_code_addresses_as_usernames(self) -> None:
        """The address a login gets its sign-in codes at is often a username of the run, saved a second time."""
        usernames = {self.secrets[secret_id] for secret_id in self.username_secret_ids}
        for parameter_key in self.credential_totp_identifiers:
            fields = self.values.get(parameter_key)
            secret_id = fields.get("totp_identifier") if isinstance(fields, dict) else None
            if secret_id in self.secrets and self.secrets[secret_id] in usernames:
                self.username_secret_ids.add(secret_id)

    def types_by_secret_value(self, codes: Collection[str]) -> dict[str, set[str]]:
        """What each of `codes` and of this run's secret values is, in words that a log line can carry."""
        type_by_id = dict.fromkeys(secret_input_placeholders(self), "secret_input")
        type_by_id |= dict.fromkeys(self.card_secret_ids.difference(self.typed_code_placeholders.values()), "card")
        for parameter_key, fields in self.values.items():
            if not isinstance(fields, dict) or not self.is_registered_credential_parameter_key(parameter_key):
                continue
            for field, secret_id in fields.items():
                # The output of a step named like this input stands among the fields too.
                if not isinstance(secret_id, str) or secret_id not in self.secrets:
                    continue
                # The id under `totp` holds a marker; the authenticator key has an id of its own.
                value_id = self.totp_secret_value_key(secret_id) if field == "totp" else secret_id
                type_by_id.setdefault(value_id, _VALUE_TYPE_BY_SAVED_FIELD.get(field.lower(), "other_saved_field"))
        types = {code: {"login_code"} for code in codes}
        for secret_id, value_type in type_by_id.items():
            if isinstance(value := self.secrets.get(secret_id), str):
                types.setdefault(value, set()).add(value_type)
        for value in self.secrets.values():
            if isinstance(value, str):
                types.setdefault(value, {"other"})
        return types

    def snapshot_for_render(self) -> Self:
        """A context a worker thread can render against while the run goes on: it owns every registry a render
        iterates or writes to. Values are copied one level deep, enough for the credential fields."""
        snapshot = copy.copy(self)
        snapshot.secrets = self.secrets.copy()
        snapshot.username_secret_ids = self.username_secret_ids.copy()
        snapshot.parameters = self.parameters.copy()
        snapshot.values = {
            key: value.copy() if isinstance(value, dict) else value for key, value in self.values.items()
        }
        snapshot._platform_smtp_secret_ids = self._platform_smtp_secret_ids.copy()
        return snapshot

    def register_derived_secret_values(self, values: Iterable[tuple[str, bool]]) -> None:
        """Register each value with whether it was derived from login usernames alone."""
        for value, from_username in values:
            _register_secret_value(self.secrets, value, self.username_secret_ids, from_username=from_username)

    def register_runtime_otp_value(self, value: str) -> None:
        if not value:
            return
        self.runtime_otp_values.add(value)
        if value in self.secrets_hidden_in_output().values():
            return
        self.secrets[self.generate_random_secret_id()] = value

    def register_typed_code(self, code: str) -> None:
        self.register_runtime_otp_value(code)
        self.typed_code_placeholders.setdefault(code, None)

    def typed_code_placeholder(self, code: str) -> str | None:
        """What a model gets for a one-time code that a person typed in the app; None for any other value."""
        if code not in self.typed_code_placeholders:
            return None
        placeholder = self.typed_code_placeholders[code]
        if placeholder is None:
            placeholder = self.typed_code_placeholders[code] = self.register_secret_value(code)
            self.card_secret_ids.add(placeholder)
        return placeholder

    def secret_input_placeholder(self, identifier: str) -> str | None:
        """The placeholder of the secret input that holds this email address, phone number, or other identifier."""
        secret_inputs = secret_input_placeholders(self)
        wanted = normalize_identifier(identifier)
        for placeholder, secret in self.secrets.items():
            if placeholder in secret_inputs and normalize_identifier(str(secret)) == wanted:
                return placeholder
        return None

    async def _get_credential_vault_and_item_ids(self, credential_id: str) -> tuple[str, str]:
        """
        Extract vault_id and item_id from the credential_id.
        This method handles the legacy format vault_id:item_id.

        Args:
            credential_id: The credential identifier in the format vault_id:item_id

        Returns:
            A tuple of (vault_id, item_id)

        Raises:
            ValueError: If the credential format is invalid
        """
        # Check if it's in the format vault_id:item_id
        if ":" in credential_id:
            LOG.info("Processing credential in vault_id:item_id format")
            vault_id, item_id = credential_id.split(":", 1)
            return vault_id, item_id

        # If we can't parse the credential_id, raise an error
        raise ValueError(
            f"Invalid credential format: {sanitize_credential_for_error(credential_id)}."
            " Expected format: vault_id:item_id"
        )

    async def _normalize_totp_config_for_organization(self, totp_secret: str, organization: Organization) -> str:
        enterprise_totp_secret = await app.AGENT_FUNCTION.parse_enterprise_totp_secret(
            totp_secret,
            organization_id=organization.organization_id,
        )
        if enterprise_totp_secret is not None:
            return enterprise_totp_secret
        return normalize_totp_config(totp_secret)

    async def _register_credential_parameter_value(
        self,
        credential_id: str,
        parameter: Parameter,
        organization: Organization,
    ) -> None:
        async with record_credential_fetch(parameter) as fetch:
            await self._load_credential_parameter_value(credential_id, parameter, organization, fetch)

    async def _enforce_scoped_credential_use(self, organization_id: str | None) -> None:
        if not scoped_api_key_id_from_actor(self.requested_by):
            return
        if organization_id is None:
            raise PermissionError("credential not accessible")
        await app.AGENT_FUNCTION.enforce_scoped_credential_use(
            organization_id, self.workflow_run_id, requested_by=self.requested_by
        )

    async def _enforce_context_credential_use(
        self,
        organization_id: str,
        *,
        credential_ids: set[str] | None = None,
        vault_item_ids: set[tuple[str, str | None, str]] | None = None,
        unresolved_vault_item: bool = False,
        deny_platform_smtp: bool = False,
    ) -> None:
        resolved_ids = await app.AGENT_FUNCTION.enforce_workflow_context_credential_use(
            organization_id,
            self.workflow_run_id,
            credential_ids=credential_ids or set(),
            vault_item_ids=vault_item_ids or set(),
            refresh=not self._credential_authorization_started,
            unresolved_vault_item=unresolved_vault_item,
            deny_platform_smtp=deny_platform_smtp,
        )
        self._credential_authorization_started = True
        self.authorized_credential_ids.update(credential_ids or ())
        if isinstance(resolved_ids, set):
            self.authorized_credential_ids.update(resolved_ids)
        self.authorized_vault_item_ids.update(vault_item_ids or ())

    async def _load_credential_parameter_value(
        self,
        credential_id: str,
        parameter: Parameter,
        organization: Organization,
        fetch: CredentialFetch,
    ) -> None:
        db_credential = await app.DATABASE.credentials.get_credential(
            credential_id, organization_id=organization.organization_id
        )
        if db_credential is None:
            raise CredentialParameterNotFoundError(credential_id)
        await self._enforce_context_credential_use(organization.organization_id, credential_ids={credential_id})
        await app.AGENT_FUNCTION.enforce_credential_use(
            organization.organization_id,
            credential_id,
            workflow_run_id=self.workflow_run_id,
            requested_by=self.requested_by,
        )
        fetch.credential_id = credential_id
        if db_credential.run_sequentially is True:
            workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
                self.workflow_run_id,
                organization.organization_id,
            )
            if workflow_run is None or workflow_run.sequential_credential_id != credential_id:
                raise RuntimeSequentialCredentialUnsupported(self.workflow_run_id)

        self.resolved_credential_parameter_ids[parameter.key] = credential_id
        if db_credential.tested_url:
            self.credential_tested_urls[parameter.key] = db_credential.tested_url
        if db_credential.extra_site_urls:
            self.credential_extra_site_urls[parameter.key] = db_credential.extra_site_urls

        vault_type = db_credential.vault_type or CredentialVaultType.BITWARDEN
        fetch.provider = vault_type
        credential_service = app.CREDENTIAL_VAULT_SERVICES.get(vault_type)
        if credential_service is None:
            raise CredentialVaultNotConfiguredError(vault_type=vault_type.value, credential_id=credential_id)

        credential_item = await credential_service.get_credential_item(db_credential)
        credential_item = await app.AGENT_FUNCTION.process_registered_credential_item(
            workflow_run_id=self.workflow_run_id,
            db_credential=db_credential,
            credential_item=credential_item,
        )
        credential = credential_item.credential
        if credential_item.login_sites is not None:
            self.bitwarden_login_sites[parameter.key] = credential_item.login_sites

        credential_totp_identifier = db_credential.totp_identifier
        if not credential_totp_identifier and isinstance(credential, PasswordCredential):
            credential_totp_identifier = credential.totp_identifier
        if credential_totp_identifier:
            normalized_totp_identifier = _normalize_credential_totp_identifier(credential_totp_identifier)
            if normalized_totp_identifier is not None:
                self.credential_totp_identifiers[parameter.key] = normalized_totp_identifier

        self.parameters[parameter.key] = parameter
        self.values[parameter.key] = {
            "context": "These values are placeholders. When you type this in, the real value gets inserted (For security reasons)",
        }
        credential_dict: dict[str, Any] = credential.model_dump(exclude_none=True)
        used_secret_field_keys = set(self.values[parameter.key])
        for key, value in credential_dict.items():
            # totp_type is metadata; totp is registered as a TOTP seed below, not as a plain field.
            if key in ("totp_type", "totp"):
                continue
            if not value:
                # A password-less login stores password="". Blocks dereference `.password`
                # directly, so the key has to exist or the namespace lookup raises instead of
                # yielding the empty string the credential actually holds.
                if key == "password" and isinstance(credential, PasswordCredential):
                    self.values[parameter.key][key] = ""
                    used_secret_field_keys.add(key)
                continue
            for field_key, field_value in self._flatten_credential_secret_field(key, value):
                is_card_secret = field_key in CARD_SECRET_FIELD_KEYS
                field_key = self._dedupe_secret_field_key(field_key, used_secret_field_keys)
                if field_key in NON_SECRET_CREDENTIAL_FIELDS:
                    self.values[parameter.key][field_key] = field_value
                    continue
                random_secret_id = self.generate_random_secret_id()
                secret_id = f"{random_secret_id}_{field_key}"
                self.secrets[secret_id] = field_value
                self.values[parameter.key][field_key] = secret_id
                if is_card_secret:
                    self.card_secret_ids.add(secret_id)
                if isinstance(credential, PasswordCredential):
                    if key == "username" and credential.password:
                        self.login_identifier_secret_ids.add(secret_id)
                    if key == "username":
                        self._register_username_id(secret_id)

        if isinstance(credential, PasswordCredential) and credential.totp:
            random_secret_id = self.generate_random_secret_id()
            totp_secret_id = f"{random_secret_id}_totp"
            self.secrets[totp_secret_id] = BitwardenConstants.TOTP
            totp_secret_value = self.totp_secret_value_key(totp_secret_id)
            self.secrets[totp_secret_value] = await self._normalize_totp_config_for_organization(
                credential.totp,
                organization,
            )
            self.values[parameter.key]["totp"] = totp_secret_id

        self.registered_credential_parameter_ids[parameter.key] = credential_id

    def get_credential_totp_identifier(self, parameter_key: str) -> str | None:
        return self.credential_totp_identifiers.get(parameter_key)

    async def register_secret_workflow_parameter_value(
        self,
        parameter: WorkflowParameter,
        value: Any,
        organization: Organization,
    ) -> None:
        credential_id = value

        if not isinstance(credential_id, str):
            raise ValueError(
                f"Trying to register workflow parameter as a secret but it is not a string. Parameter key: {parameter.key}"
            )

        # Handle regular credentials from the database
        try:
            await self._register_credential_parameter_value(credential_id, parameter, organization)
        except Exception as e:
            LOG.error("Failed to get credential from database", parameter_key=parameter.key, exc_info=True)
            raise e

    async def register_credential_parameter_value(
        self,
        parameter: CredentialParameter,
        organization: Organization,
    ) -> None:
        credential_id = await self.resolve_credential_parameter_id(parameter, organization.organization_id)
        await self._register_credential_parameter_value(credential_id, parameter, organization)

    @overload
    async def resolve_credential_parameter_id(
        self, parameter: CredentialParameter, organization_id: str, *, read_only: Literal[False] = False
    ) -> str: ...

    @overload
    async def resolve_credential_parameter_id(
        self, parameter: CredentialParameter, organization_id: str, *, read_only: bool
    ) -> str | None: ...

    async def resolve_credential_parameter_id(
        self,
        parameter: CredentialParameter,
        organization_id: str,
        *,
        read_only: bool = False,
    ) -> str | None:
        """read_only never selects from a pool or caches; an unselected pool resolves to None."""
        cached = self.resolved_credential_parameter_ids.get(parameter.key)
        if cached:
            return cached
        selected_credential_id = await app.DATABASE.workflow_run_credential_selections.get_selection(
            workflow_run_id=self.workflow_run_id,
            parameter_key=parameter.key,
        )
        if selected_credential_id is None and parameter.credential_ids:
            if read_only:
                return None
            selected_credential_id = await select_credential_for_run(
                workflow_run_id=self.workflow_run_id,
                organization_id=organization_id,
                workflow_permanent_id=self.workflow_permanent_id,
                parameter_key=parameter.key,
                credential_ids=parameter.credential_ids,
                selection_strategy=parameter.selection_strategy,
            )
        registered_parameter_values = {
            key: self.resolved_credential_parameter_ids.get(key, self.values[key])
            for key in self.parameters
            if key in self.values
        }
        credential_id = resolve_credential_parameter_binding(
            parameter,
            registered_parameter_values,
            selected_credential_id,
        )
        if not read_only:
            self.resolved_credential_parameter_ids[parameter.key] = credential_id
        return credential_id

    def _platform_smtp_only_usage(self, parameter: AWSSecretParameter, dynamic_block: object | None = None) -> bool:
        if not _is_platform_smtp_aws_key(parameter.aws_key):
            return False
        # Imported here because workflow blocks import the run context.
        from skyvern.forge.sdk.workflow.models.block import SendEmailBlock, get_all_blocks

        pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(parameter.key)}(?![A-Za-z0-9_])")

        def references(value: object) -> bool:
            if isinstance(value, str):
                return bool(pattern.search(value))
            if isinstance(value, Mapping):
                return any(references(key) or references(item) for key, item in value.items())
            if isinstance(value, (list, tuple)):
                return any(references(item) for item in value)
            return False

        if references(self.inherited_workflow_system_prompt):
            return False
        workflow = self.workflow
        definition = workflow.workflow_definition if workflow is not None else None
        blocks = []
        if definition is not None and workflow is not None:
            if hasattr(workflow, "model_dump"):
                workflow_metadata = workflow.model_dump(mode="json", exclude={"workflow_definition"})
                # The serializer masks header values, which can reference the secret.
                workflow_metadata["extra_http_headers"] = workflow.extra_http_headers
                workflow_metadata["cdp_connect_headers"] = workflow.cdp_connect_headers
            else:
                workflow_metadata = {
                    key: value for key, value in vars(workflow).items() if key != "workflow_definition"
                }
            if references(workflow_metadata):
                return False
            if references(definition.model_dump(mode="json", exclude={"blocks", "parameters"})):
                return False
            for candidate in definition.parameters:
                if candidate.key != parameter.key and references(candidate.model_dump(mode="json")):
                    return False
            blocks = get_all_blocks(definition.blocks)
        elif dynamic_block is None:
            return False
        if dynamic_block is not None:
            if not isinstance(dynamic_block, SendEmailBlock):
                return False
            blocks.append(dynamic_block)

        found = False
        for block in blocks:
            data = block.model_dump(mode="json", exclude={"loop_blocks"})
            if isinstance(block, SendEmailBlock):
                if block.transport in (EmailTransport.GMAIL, EmailTransport.OUTLOOK) or block.has_custom_smtp():
                    for field in PLATFORM_SMTP_AWS_KEYS:
                        data.pop(field, None)
                else:
                    available_parameters = [
                        *(definition.parameters if definition is not None else []),
                        *self.parameters.values(),
                    ]
                    for field, smtp_parameter in _platform_smtp_bindings(
                        block, available_parameters, allow_missing=block is dynamic_block
                    ).items():
                        data.pop(field, None)
                        if smtp_parameter.key == parameter.key and smtp_parameter.aws_key == parameter.aws_key:
                            found = True
            if references(data):
                return False
        return found

    async def register_aws_secret_parameter_value(
        self,
        parameter: AWSSecretParameter,
        *,
        platform_smtp_block: object | None = None,
    ) -> None:
        aws_key = await app.AGENT_FUNCTION.enforce_platform_aws_secret_ownership(
            self.organization_id, parameter.aws_key
        )
        is_platform_smtp = _is_platform_smtp_aws_key(aws_key)
        if is_platform_smtp:
            if platform_smtp_block is None:
                usage = _platform_email_parameter_usage(
                    parameter,
                    self.workflow,
                    [p for p in self.parameters.values() if isinstance(p, ContextParameter)],
                    self.inherited_workflow_system_prompt,
                )
            else:
                usage = "email" if self._platform_smtp_only_usage(parameter, platform_smtp_block) else "denied"
            if usage == "unused":
                return
            if usage == "denied":
                LOG.warning(
                    "Platform-managed secret parameter denied",
                    organization_id=self.organization_id,
                    workflow_id=self.workflow_id,
                    parameter_key=parameter.key,
                )
                raise InvalidWorkflowDefinition(
                    f"Platform-managed secret parameter {parameter.key} is restricted to platform email delivery."
                )
        if not self._platform_smtp_only_usage(parameter, platform_smtp_block):
            await self._enforce_scoped_credential_use(self.organization_id)
            if self.organization_id is None:
                raise PermissionError("credential not accessible")
            await self._enforce_context_credential_use(
                self.organization_id, deny_platform_smtp=aws_key in PLATFORM_SMTP_AWS_KEYS.values()
            )
        secret_value = await self._resolve_aws_workflow_secret(aws_key, PLATFORM_SMTP_AWS_KEYS.values())
        if secret_value is not None:
            random_secret_id = self.register_secret_value(secret_value)
            if is_platform_smtp:
                self._platform_smtp_secret_ids[random_secret_id] = aws_key
            self.values[parameter.key] = random_secret_id
            self.parameters[parameter.key] = parameter

    async def _resolve_aws_workflow_secret(self, aws_key: str, platform_names: Iterable[str]) -> str | None:
        platform_name = next((name for name in platform_names if name == aws_key), None)
        directory = settings.PLATFORM_WORKFLOW_SECRETS_DIR
        if directory is not None and platform_name is not None:
            try:
                value = (await asyncio.to_thread((directory / platform_name).read_bytes)).decode("utf-8")
            except FileNotFoundError:
                value = ""
            except (OSError, UnicodeError):
                raise InvalidWorkflowDefinition("Unable to read an injected platform workflow credential.") from None
            if value:
                return value
        if settings.REQUIRE_INJECTED_PLATFORM_SECRETS:
            raise InvalidWorkflowDefinition("The worker requires an injected value for this workflow secret.")
        if platform_name is not None and platform_name in PLATFORM_SMTP_AWS_KEYS.values():
            injected_value = app.AGENT_FUNCTION.get_injected_platform_smtp_secret(platform_name)
            if injected_value:
                return injected_value
        secret_name = settings.platform_secret_name(platform_name) if platform_name is not None else aws_key
        return await self._aws_client.get_secret(secret_name)

    async def register_azure_secret_parameter_value(
        self,
        parameter: AzureSecretParameter,
    ) -> None:
        await self._enforce_scoped_credential_use(self.organization_id)
        if self.organization_id is None:
            raise PermissionError("credential not accessible")
        vault_name = settings.AZURE_STORAGE_ACCOUNT_NAME
        if vault_name is None:
            LOG.error("AZURE_STORAGE_ACCOUNT_NAME is not configured, cannot register Azure secret parameter value")
            raise AzureConfigurationError("AZURE_STORAGE_ACCOUNT_NAME is not configured")
        shared_vault = bool(
            settings.AZURE_CREDENTIAL_VAULT
            and normalize_dns_name(vault_name) == normalize_dns_name(settings.AZURE_CREDENTIAL_VAULT)
        )
        await self._enforce_context_credential_use(
            self.organization_id,
            vault_item_ids={(CredentialVaultType.AZURE_VAULT.value, None, parameter.azure_key)}
            if shared_vault
            else set(),
        )

        azure_client_factory = app.AZURE_CLIENT_FACTORY
        await app.AGENT_FUNCTION.enforce_platform_azure_vault_item_ownership(
            self.organization_id, vault_name, {parameter.azure_key}, azure_client_factory
        )

        # If the parameter is an Azure secret, fetch the secret value and store it in the secrets dict
        # The value of the parameter will be the random secret id with format `secret_<uuid>`.
        # We'll replace the random secret id with the actual secret value when we need to use it.
        azure_vault_client = azure_client_factory.create_default()
        async with azure_vault_client:
            secret_value = await azure_vault_client.get_secret(parameter.azure_key, vault_name)
            if secret_value is not None:
                random_secret_id = self.generate_random_secret_id()
                self.secrets[random_secret_id] = secret_value
                self.values[parameter.key] = random_secret_id
                self.parameters[parameter.key] = parameter

    async def register_onepassword_credential_parameter_value(
        self, parameter: OnePasswordCredentialParameter, organization: Organization
    ) -> None:
        await self._enforce_scoped_credential_use(organization.organization_id)
        resolution = await resolve_onepassword_token(organization.organization_id)
        LOG.info(
            "1Password token resolved for workflow run",
            organization_id=organization.organization_id,
            workflow_run_id=self.workflow_run_id,
            source=resolution.source,
            policy_mode=resolution.policy_mode,
            denied_reason=resolution.denied_reason,
        )

        if resolution.token is None:
            raise CredentialSourceNotConfiguredError(
                "1Password is not configured for this organization. Add a 1Password service account token in Settings."
            )
        token = resolution.token

        item_id = self._resolve_required_parameter_value(parameter.item_id, "OnePassword Item ID")
        vault_id = self._resolve_required_parameter_value(parameter.vault_id, "OnePassword Vault ID")
        await self._enforce_context_credential_use(
            organization.organization_id, vault_item_ids={(CredentialVaultType.ONEPASSWORD.value, vault_id, item_id)}
        )
        imported_credentials = await app.DATABASE.credentials.get_onepassword_credentials(
            organization.organization_id,
            item_keys=[(vault_id, item_id)],
            limit=1,
        )
        if imported_credentials:
            await app.AGENT_FUNCTION.enforce_credential_use(
                organization.organization_id,
                imported_credentials[0].credential_id,
                workflow_run_id=self.workflow_run_id,
                requested_by=self.requested_by,
            )
        lookup_context = self._format_resolved_lookup_context("1Password", vault_id=vault_id, item_id=item_id)
        item = await fetch_onepassword_item(token, vault_id, item_id, lookup_context)
        if parameter.totp_identifier:
            normalized_totp_identifier = _normalize_credential_totp_identifier(parameter.totp_identifier)
            if normalized_totp_identifier is not None:
                self.credential_totp_identifiers[parameter.key] = normalized_totp_identifier

        self.parameters[parameter.key] = parameter
        self.values[parameter.key] = {
            "context": "These values are placeholders. When you type this in, the real value gets inserted (For security reasons)",
        }

        totp_field_name = self._resolve_parameter_value(parameter.totp_field_name)

        # Process all fields generically so it covers passwords and credit cards
        for field in item.fields:
            if not field.value or field.field_type == ItemFieldType.UNSUPPORTED:
                continue

            # ignore irrelevant fields to avoid confusing AI
            if field.id in ["validFrom", "interest", "issuenumber"]:
                continue

            field_type = field.field_type.value.lower()
            # A configured totp_field_name overrides 1Password's own field-type detection, for
            # items whose OTP lives in a plain field (e.g. named "digits") rather than a native
            # 1Password one-time-password field.
            is_totp_field = field_type == "totp" or (
                totp_field_name is not None
                and totp_field_name.lower() in {field.id.lower(), (field.title or "").lower()}
            )
            if is_totp_field:
                random_secret_id = self.generate_random_secret_id()
                totp_secret_id = f"{random_secret_id}_totp"
                self.secrets[totp_secret_id] = OnePasswordConstants.TOTP
                totp_secret_value = self.totp_secret_value_key(totp_secret_id)
                self.secrets[totp_secret_value] = await self._normalize_totp_config_for_organization(
                    field.value,
                    organization,
                )
                self.values[parameter.key]["totp"] = totp_secret_id
            elif field.title and field.title.lower() in ["expire date", "expiry date", "expiration date"]:
                parts = [part.strip() for part in field.value.strip().split("/")]

                if len(parts) == 2:
                    month, year_part = parts
                    month = month.zfill(2)  # ensure '5' becomes '05'

                    if len(year_part) == 4:
                        year = year_part[2:]  # 2025 -> 25
                    else:
                        year = year_part

                    self._add_secret_parameter_value(parameter, "card_exp_month", month)
                    self._add_secret_parameter_value(parameter, "card_exp_year", year)
                    if len(year) == 2:
                        self._add_secret_parameter_value(parameter, "card_exp_mmyy", f"{month}/{year}")
                        self._add_secret_parameter_value(parameter, "card_exp_mmyyyy", f"{month}/20{year}")
                    else:
                        # store the 1password-provided value additionally
                        self._add_secret_parameter_value(parameter, "card_exp", field.value)
                else:
                    # fallback on the 1password-provided value
                    self._add_secret_parameter_value(parameter, "card_exp", field.value)
            else:
                # using more descriptive keys than 1password provides by default
                if field.id == "ccnum":
                    self._add_secret_parameter_value(parameter, "card_number", field.value)
                elif field.id == "cardholder":
                    self._add_secret_parameter_value(parameter, "card_holder_name", field.value)
                elif field.id == "cvv":
                    self._add_secret_parameter_value(parameter, "card_cvv", field.value)
                else:
                    # this will be the username, password or other fields
                    is_card_secret = is_onepassword_card_secret_field(item, field)
                    secret_id = self._add_secret_parameter_value(
                        parameter,
                        field.id.replace(" ", "_"),
                        field.value,
                        card_secret=is_card_secret,
                    )
                    if (
                        field.id == "username"
                        and not field.section_id
                        and not is_card_secret
                        and onepassword_item_credential_type(item) == CredentialType.PASSWORD
                    ):
                        self._register_username_id(secret_id)

        # Secure Note support
        if item.notes:
            self._add_secret_parameter_value(parameter, "notes", item.notes)

    async def _get_global_bitwarden_credentials(
        self,
        parameter: BitwardenLoginCredentialParameter
        | BitwardenSensitiveInformationParameter
        | BitwardenCreditCardDataParameter,
    ) -> BitwardenCredentials:
        try:
            aws_keys = [
                parameter.bitwarden_client_id_aws_secret_key,
                parameter.bitwarden_client_secret_aws_secret_key,
                parameter.bitwarden_master_password_aws_secret_key,
            ]
            configured = (
                settings.BITWARDEN_CLIENT_ID,
                settings.BITWARDEN_CLIENT_SECRET,
                settings.BITWARDEN_MASTER_PASSWORD,
            )
            for index, value in enumerate(configured):
                if not value:
                    aws_keys[index] = await app.AGENT_FUNCTION.enforce_platform_aws_secret_ownership(
                        self.organization_id, aws_keys[index], bitwarden=True
                    )
            if any(not value and _is_platform_smtp_aws_key(aws_keys[index]) for index, value in enumerate(configured)):
                raise InvalidWorkflowDefinition("Platform-managed secrets are restricted to platform email delivery.")
            client_id, client_secret, master_password = [
                value or await self._resolve_aws_workflow_secret(key, BITWARDEN_AWS_KEY_DEFAULTS.values())
                for key, value in zip(aws_keys, configured, strict=True)
            ]
        except Exception as exc:
            LOG.error("Failed to get global Bitwarden credentials", error_type=type(exc).__name__)
            raise

        return client_id, client_secret, master_password, None

    async def _get_optional_global_bitwarden_credentials(
        self,
        organization: Organization,
        parameter: BitwardenLoginCredentialParameter
        | BitwardenSensitiveInformationParameter
        | BitwardenCreditCardDataParameter,
    ) -> BitwardenCredentials | None:
        try:
            return await self._get_global_bitwarden_credentials(parameter)
        except Exception:
            LOG.info(
                "Global Bitwarden fallback credentials are unavailable",
                organization_id=organization.organization_id,
            )
            return None

    async def _get_bitwarden_credential_candidates(
        self,
        organization: Organization,
        parameter: BitwardenLoginCredentialParameter
        | BitwardenSensitiveInformationParameter
        | BitwardenCreditCardDataParameter,
        *,
        defer_org_email_fallback: bool = False,
    ) -> list[BitwardenCredentials]:
        org_bw_token = await app.DATABASE.organizations.get_valid_org_auth_token(
            organization_id=organization.organization_id,
            token_type=OrganizationAuthTokenType.bitwarden_credential.value,
        )

        if not org_bw_token:
            return [await self._get_global_bitwarden_credentials(parameter)]

        candidates: list[BitwardenCredentials] = [
            (
                org_bw_token.credential.client_id,
                org_bw_token.credential.client_secret,
                org_bw_token.credential.master_password,
                org_bw_token.credential.email,
            )
        ]

        if defer_org_email_fallback and org_bw_token.credential.email:
            return candidates

        global_credentials = await self._get_optional_global_bitwarden_credentials(organization, parameter)
        if global_credentials and global_credentials not in candidates:
            candidates.append(global_credentials)

        return candidates

    @staticmethod
    def _validate_bitwarden_credentials(
        client_id: str | None,
        client_secret: str | None,
        master_password: str | None,
        email: str | None,
    ) -> None:
        if not client_id and not email and not settings.BITWARDEN_EMAIL:
            raise ValueError("Bitwarden client ID not found")
        if not client_secret and not email and not settings.BITWARDEN_EMAIL:
            raise ValueError("Bitwarden client secret not found")
        if not master_password:
            raise ValueError("Bitwarden master password not found")

    @staticmethod
    def _bitwarden_global_retry_reason(error: BitwardenBaseError) -> Literal["timeout", "device_verification"] | None:
        if isinstance(error, BitwardenVerificationRequiredError):
            return None
        error_message = str(error).lower()
        if "timeouterror" in error_message or "timed out" in error_message:
            return "timeout"
        if "new device verification" in error_message:
            return "device_verification"
        return None

    @staticmethod
    def _raise_platform_bitwarden_error(
        error: BitwardenBaseError,
    ) -> NoReturn:
        if isinstance(error, BitwardenListItemsError) and error.missing_item:
            raise CredentialItemNotFoundError("Credential not found") from None
        LOG.warning("Platform Bitwarden operation failed", error_type=type(error).__name__)
        raise SkyvernHTTPException("Credential not accessible", status_code=HTTPStatus.SERVICE_UNAVAILABLE) from None

    async def _run_bitwarden_operation_with_fallback(
        self,
        organization: Organization,
        parameter: BitwardenLoginCredentialParameter
        | BitwardenSensitiveInformationParameter
        | BitwardenCreditCardDataParameter,
        operation: Callable[[str | None, str | None, str, str | None, bool], Awaitable[Any]],
        *,
        item_id: str | None = None,
        collection_id: str | None = None,
    ) -> tuple[Any, BitwardenCredentials]:
        default_key = BITWARDEN_AWS_KEY_DEFAULTS["bitwarden_client_id_aws_secret_key"]
        defer_org_email_fallback = settings.platform_secret_name(default_key) != default_key
        candidates = await self._get_bitwarden_credential_candidates(
            organization, parameter, defer_org_email_fallback=defer_org_email_fallback
        )
        last_error: BitwardenBaseError | None = None

        for index, credentials in enumerate(candidates):
            client_id, client_secret, master_password, email = credentials
            self._validate_bitwarden_credentials(client_id, client_secret, master_password, email)
            assert master_password

            try:
                scoped = False
                if email is None:
                    scoped = await app.AGENT_FUNCTION.enforce_platform_bitwarden_item_ownership(
                        organization.organization_id,
                        {item_id} if item_id else set(),
                        {collection_id} if collection_id else set(),
                    )
                result = await operation(client_id, client_secret, master_password, email, scoped)
                return result, credentials
            except BitwardenBaseError as error:
                if scoped:
                    self._raise_platform_bitwarden_error(error)
                last_error = error
                has_fallback = index + 1 < len(candidates)
                fallback_deferred = defer_org_email_fallback and index == 0 and not has_fallback
                reason = (
                    self._bitwarden_global_retry_reason(error)
                    if email and (has_fallback or fallback_deferred)
                    else None
                )
                if not reason:
                    raise

            # Leave the org error handler before the AWS client's exception logging.
            if fallback_deferred:
                global_credentials = await self._get_optional_global_bitwarden_credentials(organization, parameter)
                if not global_credentials or global_credentials in candidates:
                    break
                try:
                    self._validate_bitwarden_credentials(*global_credentials)
                except ValueError:
                    break
                candidates.append(global_credentials)

            LOG.warning(
                "Org-level Bitwarden email auth failed, retrying with global Bitwarden credentials",
                reason=reason,
            )

        if last_error is not None:
            raise last_error
        raise ValueError("No Bitwarden credential candidates available")

    async def register_bitwarden_login_credential_parameter_value(
        self,
        parameter: BitwardenLoginCredentialParameter,
        organization: Organization,
    ) -> None:
        await self._enforce_scoped_credential_use(organization.organization_id)
        url = self._resolve_parameter_value(parameter.url_parameter_key)
        if not url and not parameter.bitwarden_item_id:
            LOG.error(f"URL parameter {parameter.url_parameter_key} not found or has no value")
            raise SkyvernException("URL parameter for Bitwarden login credentials not found or has no value")

        collection_id = self._resolve_parameter_value(parameter.bitwarden_collection_id)
        item_id = self._resolve_parameter_value(parameter.bitwarden_item_id)
        if item_id:
            item_id = canonical_uuid_or_original(item_id)
        vault_item_ids = (
            {
                (CredentialVaultType.BITWARDEN.value, None, item_id),
                (CredentialVaultType.BITWARDEN_CONNECTED.value, CONNECTED_BITWARDEN_VAULT_ID, item_id),
            }
            if item_id
            else set()
        )
        await self._enforce_context_credential_use(organization.organization_id, vault_item_ids=vault_item_ids)
        lookup_context = self._format_resolved_lookup_context(
            "Bitwarden",
            collection_id=collection_id,
            item_id=item_id,
        )

        async def fetch_secret_credentials(
            client_id: str | None,
            client_secret: str | None,
            master_password: str,
            email: str | None,
            scoped: bool,
        ) -> dict[str, str]:
            return await BitwardenService.get_secret_value_from_url(
                client_id,
                client_secret,
                master_password,
                None if scoped and collection_id and not item_id else organization.bw_organization_id,
                organization.bw_collection_ids,
                url,
                collection_id=collection_id,
                item_id=item_id,
                email=email,
                include_passkeys=bool(item_id) and email is not None,
            )

        try:
            secret_credentials, credentials = await self._run_bitwarden_operation_with_fallback(
                organization,
                parameter,
                fetch_secret_credentials,
                item_id=item_id,
                collection_id=collection_id,
            )
            client_id, client_secret, master_password, email = credentials
            if secret_credentials and not item_id:
                item_id = secret_credentials.item_id if isinstance(secret_credentials, BitwardenLoginSecret) else None
                if item_id:
                    item_id = canonical_uuid_or_original(item_id)
                vault_item_ids = (
                    {
                        (CredentialVaultType.BITWARDEN.value, None, item_id),
                        (CredentialVaultType.BITWARDEN_CONNECTED.value, CONNECTED_BITWARDEN_VAULT_ID, item_id),
                    }
                    if item_id
                    else set()
                )
                await self._enforce_context_credential_use(
                    organization.organization_id, vault_item_ids=vault_item_ids, unresolved_vault_item=not item_id
                )
            if secret_credentials:
                if isinstance(secret_credentials, BitwardenLoginSecret) and secret_credentials.passkeys and item_id:
                    await app.AGENT_FUNCTION.register_bitwarden_passkeys(
                        workflow_run_id=self.workflow_run_id,
                        organization_id=organization.organization_id,
                        source_id=item_id,
                        vault_passkeys=secret_credentials.passkeys,
                        login_sites=secret_credentials.login_sites,
                    )
                self._bitwarden_email = email
                self._bitwarden_resolved_collection_id = collection_id
                self.secrets[BitwardenConstants.BW_ORGANIZATION_ID] = organization.bw_organization_id
                self.secrets[BitwardenConstants.BW_COLLECTION_IDS] = organization.bw_collection_ids
                self.secrets[BitwardenConstants.URL] = url
                self.secrets[BitwardenConstants.CLIENT_SECRET] = client_secret
                self.secrets[BitwardenConstants.CLIENT_ID] = client_id
                self.secrets[BitwardenConstants.MASTER_PASSWORD] = master_password
                self.secrets[BitwardenConstants.BW_COLLECTION_ID] = parameter.bitwarden_collection_id
                self.secrets[BitwardenConstants.BW_ITEM_ID] = item_id

                random_secret_id = self.generate_random_secret_id()
                # username secret
                username_secret_id = f"{random_secret_id}_username"
                self.secrets[username_secret_id] = secret_credentials[BitwardenConstants.USERNAME]
                self._register_username_id(username_secret_id)
                password_secret_id = f"{random_secret_id}_password"
                self.secrets[password_secret_id] = secret_credentials[BitwardenConstants.PASSWORD]
                if secret_credentials[BitwardenConstants.PASSWORD]:
                    self.login_identifier_secret_ids.add(username_secret_id)
                self.values[parameter.key] = {
                    "context": "These values are placeholders. When you type this in, the real value gets inserted (For security reasons)",
                    "username": username_secret_id,
                    "password": password_secret_id,
                }
                self.parameters[parameter.key] = parameter
                # A read that lost its site list counts as naming no checkable site, so enforced runs refuse the login.
                self.bitwarden_login_sites[parameter.key] = (
                    secret_credentials.login_sites if isinstance(secret_credentials, BitwardenLoginSecret) else []
                )
                if parameter.totp_identifier:
                    normalized_totp_identifier = _normalize_credential_totp_identifier(parameter.totp_identifier)
                    if normalized_totp_identifier is not None:
                        self.credential_totp_identifiers[parameter.key] = normalized_totp_identifier

                if BitwardenConstants.TOTP in secret_credentials and secret_credentials[BitwardenConstants.TOTP]:
                    totp_secret_id = f"{random_secret_id}_totp"
                    self.secrets[totp_secret_id] = BitwardenConstants.TOTP
                    totp_secret_value = self.totp_secret_value_key(totp_secret_id)
                    self.secrets[totp_secret_value] = await self._normalize_totp_config_for_organization(
                        secret_credentials[BitwardenConstants.TOTP],
                        organization,
                    )
                    self.values[parameter.key]["totp"] = totp_secret_id

        except BitwardenBaseError as e:
            self._append_lookup_context_to_exception(e, lookup_context)
            LOG.warning(f"Failed to get secret from Bitwarden. Error: {e}")
            raise e

    async def register_azure_vault_credential_parameter_value(
        self,
        parameter: AzureVaultCredentialParameter,
        organization: Organization,
    ) -> None:
        await self._enforce_scoped_credential_use(organization.organization_id)
        vault_name = self._resolve_required_parameter_value(parameter.vault_name, "Azure Vault Name")
        username_key = self._resolve_required_parameter_value(parameter.username_key, "Azure Username Key")
        password_key = self._resolve_required_parameter_value(parameter.password_key, "Azure Password Key")

        totp_secret_key = self._resolve_parameter_value(parameter.totp_secret_key)
        shared_vault = bool(
            settings.AZURE_CREDENTIAL_VAULT
            and normalize_dns_name(vault_name) == normalize_dns_name(settings.AZURE_CREDENTIAL_VAULT)
        )
        await self._enforce_context_credential_use(
            organization.organization_id,
            vault_item_ids=(
                {
                    (CredentialVaultType.AZURE_VAULT.value, None, key)
                    for key in (username_key, password_key, totp_secret_key)
                    if key
                }
                if shared_vault
                else set()
            ),
        )

        item_ids = {key for key in (username_key, password_key, totp_secret_key) if key}
        async with await self._get_azure_vault_client_for_organization(
            organization, vault_name, item_ids
        ) as azure_vault_client:
            secret_username = await azure_vault_client.get_secret(username_key, vault_name)
            if not secret_username:
                raise CredentialItemNotFoundError(f"Azure Vault username not found by key: {username_key}")

            secret_password = await azure_vault_client.get_secret(password_key, vault_name)
            if not secret_password:
                raise CredentialItemNotFoundError(f"Azure Vault password not found by key: {password_key}")

            if totp_secret_key:
                totp_secret = await azure_vault_client.get_secret(totp_secret_key, vault_name)
                if not totp_secret:
                    raise CredentialItemNotFoundError(f"Azure Vault TOTP not found by key: {totp_secret_key}")
            else:
                totp_secret = None

        if secret_username is not None and secret_password is not None:
            random_secret_id = self.generate_random_secret_id()
            # login secret
            username_secret_id = f"{random_secret_id}_username"
            self.secrets[username_secret_id] = secret_username
            self.login_identifier_secret_ids.add(username_secret_id)
            self._register_username_id(username_secret_id)
            # password secret
            password_secret_id = f"{random_secret_id}_password"
            self.secrets[password_secret_id] = secret_password
            self.values[parameter.key] = {
                "context": "These values are placeholders. When you type this in, the real value gets inserted (For security reasons)",
                "username": username_secret_id,
                "password": password_secret_id,
            }
            self.parameters[parameter.key] = parameter

            if totp_secret:
                totp_secret_id = f"{random_secret_id}_totp"
                self.secrets[totp_secret_id] = AzureVaultConstants.TOTP
                totp_secret_value = self.totp_secret_value_key(totp_secret_id)
                self.secrets[totp_secret_value] = await self._normalize_totp_config_for_organization(
                    totp_secret,
                    organization,
                )
                self.values[parameter.key]["totp"] = totp_secret_id

    async def register_bitwarden_sensitive_information_parameter_value(
        self,
        parameter: BitwardenSensitiveInformationParameter,
        organization: Organization,
    ) -> None:
        await self._enforce_scoped_credential_use(organization.organization_id)
        await self._enforce_context_credential_use(organization.organization_id)
        bitwarden_identity_key = self._resolve_required_parameter_value(
            parameter.bitwarden_identity_key,
            "Bitwarden Identity Key",
        )
        collection_id = self._resolve_required_parameter_value(
            parameter.bitwarden_collection_id,
            "Bitwarden Collection ID",
        )
        lookup_context = self._format_resolved_lookup_context(
            "Bitwarden",
            collection_id=collection_id,
        )

        async def fetch_sensitive_values(
            client_id: str | None,
            client_secret: str | None,
            master_password: str,
            email: str | None,
            scoped: bool,
        ) -> dict[str, str]:
            return await BitwardenService.get_sensitive_information_from_identity(
                client_id,
                client_secret,
                master_password,
                None if scoped else organization.bw_organization_id,
                organization.bw_collection_ids,
                collection_id,
                bitwarden_identity_key,
                parameter.bitwarden_identity_fields,
                email=email,
            )

        try:
            sensitive_values, credentials = await self._run_bitwarden_operation_with_fallback(
                organization,
                parameter,
                fetch_sensitive_values,
                collection_id=collection_id,
            )
            client_id, client_secret, master_password, email = credentials
            if sensitive_values:
                item_id = sensitive_values.item_id if isinstance(sensitive_values, BitwardenItemSecret) else None
                if item_id:
                    item_id = canonical_uuid_or_original(item_id)
                await self._enforce_context_credential_use(
                    organization.organization_id,
                    vault_item_ids=(
                        {
                            (CredentialVaultType.BITWARDEN.value, None, item_id),
                            (CredentialVaultType.BITWARDEN_CONNECTED.value, CONNECTED_BITWARDEN_VAULT_ID, item_id),
                        }
                        if item_id
                        else set()
                    ),
                    unresolved_vault_item=not item_id,
                )
                self._bitwarden_email = email
                self._bitwarden_resolved_collection_id = collection_id
                self.secrets[BitwardenConstants.BW_ORGANIZATION_ID] = organization.bw_organization_id
                self.secrets[BitwardenConstants.BW_COLLECTION_IDS] = organization.bw_collection_ids
                self.secrets[BitwardenConstants.IDENTITY_KEY] = bitwarden_identity_key
                self.secrets[BitwardenConstants.CLIENT_SECRET] = client_secret
                self.secrets[BitwardenConstants.CLIENT_ID] = client_id
                self.secrets[BitwardenConstants.MASTER_PASSWORD] = master_password
                self.secrets[BitwardenConstants.BW_COLLECTION_ID] = collection_id

                self.parameters[parameter.key] = parameter
                self.values[parameter.key] = {
                    "context": "These values are placeholders. When you type this in, the real value gets inserted (For security reasons)",
                }
                for key, value in sensitive_values.items():
                    random_secret_id = self.generate_random_secret_id()
                    secret_id = f"{random_secret_id}_{key}"
                    self.secrets[secret_id] = value
                    self.values[parameter.key][key] = secret_id

        except BitwardenBaseError as e:
            self._append_lookup_context_to_exception(e, lookup_context)
            LOG.warning(f"Failed to get sensitive information from Bitwarden. Error: {e}")
            raise e

    async def register_bitwarden_credit_card_data_parameter_value(
        self,
        parameter: BitwardenCreditCardDataParameter,
        organization: Organization,
    ) -> None:
        await self._enforce_scoped_credential_use(organization.organization_id)
        item_id = canonical_uuid_or_original(
            self._resolve_required_parameter_value(parameter.bitwarden_item_id, "Bitwarden Item ID")
        )
        collection_id = self._resolve_required_parameter_value(
            parameter.bitwarden_collection_id,
            "Bitwarden Collection ID",
        )
        await self._enforce_context_credential_use(
            organization.organization_id,
            vault_item_ids={
                (CredentialVaultType.BITWARDEN.value, None, item_id),
                (CredentialVaultType.BITWARDEN_CONNECTED.value, CONNECTED_BITWARDEN_VAULT_ID, item_id),
            },
        )
        lookup_context = self._format_resolved_lookup_context(
            "Bitwarden",
            collection_id=collection_id,
            item_id=item_id,
        )

        async def fetch_credit_card_data(
            client_id: str | None,
            client_secret: str | None,
            master_password: str,
            email: str | None,
            _scoped: bool,
        ) -> dict[str, str]:
            return await BitwardenService.get_credit_card_data(
                client_id,
                client_secret,
                master_password,
                organization.bw_organization_id,
                organization.bw_collection_ids,
                collection_id,
                item_id,
                email=email,
            )

        try:
            credit_card_data, credentials = await self._run_bitwarden_operation_with_fallback(
                organization,
                parameter,
                fetch_credit_card_data,
                item_id=item_id,
                collection_id=collection_id,
            )
            client_id, client_secret, master_password, email = credentials
            if not credit_card_data:
                raise CredentialItemNotFoundError(f"Credit card data not found in Bitwarden. {lookup_context}")

            self._bitwarden_email = email
            self.secrets[BitwardenConstants.CLIENT_ID] = client_id
            self.secrets[BitwardenConstants.CLIENT_SECRET] = client_secret
            self.secrets[BitwardenConstants.MASTER_PASSWORD] = master_password
            self.secrets[BitwardenConstants.BW_ITEM_ID] = item_id

            fields_to_obfuscate = {
                BitwardenConstants.CREDIT_CARD_NUMBER: "card_number",
                BitwardenConstants.CREDIT_CARD_CVV: "card_cvv",
            }

            pass_through_fields = {
                BitwardenConstants.CREDIT_CARD_HOLDER_NAME: "card_holder_name",
                BitwardenConstants.CREDIT_CARD_EXPIRATION_MONTH: "card_exp_month",
                BitwardenConstants.CREDIT_CARD_EXPIRATION_YEAR: "card_exp_year",
                BitwardenConstants.CREDIT_CARD_BRAND: "card_brand",
            }

            parameter_value: dict[str, Any] = {
                field_name: credit_card_data[field_key] for field_key, field_name in pass_through_fields.items()
            }
            parameter_value["context"] = (
                "These values are placeholders. When you type this in, the real value gets inserted (For security reasons)"
            )

            for data_key, secret_suffix in fields_to_obfuscate.items():
                random_secret_id = self.generate_random_secret_id()
                secret_id = f"{random_secret_id}_{secret_suffix}"
                self.secrets[secret_id] = credit_card_data[data_key]
                parameter_value[secret_suffix] = secret_id
                self.card_secret_ids.add(secret_id)

            extra_field_keys = [
                key
                for key in credit_card_data
                if key == "billing_email"
                or key == "billing_phone"
                or key.startswith("billing_address_")
                or key.startswith("metadata_")
            ]
            used_secret_field_keys = set(parameter_value)
            for data_key in extra_field_keys:
                field_key = self._normalize_secret_field_key(data_key)
                if not field_key:
                    continue
                field_key = self._dedupe_secret_field_key(field_key, used_secret_field_keys)
                if field_key in NON_SECRET_CREDENTIAL_FIELDS:
                    parameter_value[field_key] = credit_card_data[data_key]
                    continue
                random_secret_id = self.generate_random_secret_id()
                secret_id = f"{random_secret_id}_{field_key}"
                self.secrets[secret_id] = credit_card_data[data_key]
                parameter_value[field_key] = secret_id

            self.values[parameter.key] = parameter_value
            self.parameters[parameter.key] = parameter

        except BitwardenBaseError as e:
            self._append_lookup_context_to_exception(e, lookup_context)
            LOG.warning(f"Failed to get credit card data from Bitwarden. Error: {e}")
            raise e

    async def register_parameter_value(
        self,
        aws_client: AsyncAWSClient,
        parameter: PARAMETER_TYPE,
        organization: Organization,
    ) -> None:
        if parameter.parameter_type == ParameterType.WORKFLOW:
            LOG.error(f"Workflow parameters are set while initializing context manager. Parameter key: {parameter.key}")
            raise ValueError(
                f"Workflow parameters are set while initializing context manager. Parameter key: {parameter.key}"
            )
        elif parameter.parameter_type == ParameterType.OUTPUT:
            LOG.error(f"Output parameters are set after each block execution. Parameter key: {parameter.key}")
            raise ValueError(f"Output parameters are set after each block execution. Parameter key: {parameter.key}")
        elif isinstance(parameter, ContextParameter):
            if isinstance(parameter.source, WorkflowParameter):
                # TODO (kerem): set this while initializing the context manager
                workflow_parameter_value = self.get_value(parameter.source.key)
                if not isinstance(workflow_parameter_value, dict):
                    raise ValueError(f"ContextParameter source value is not a dict. Parameter key: {parameter.key}")
                parameter.value = workflow_parameter_value.get(parameter.source.key)
                self.parameters[parameter.key] = parameter
                self.values[parameter.key] = parameter.value
            elif isinstance(parameter.source, ContextParameter):
                # TODO (kerem): update this anytime the source parameter value changes in values dict
                context_parameter_value = self.get_value(parameter.source.key)
                if not isinstance(context_parameter_value, dict):
                    raise ValueError(f"ContextParameter source value is not a dict. Parameter key: {parameter.key}")
                parameter.value = context_parameter_value.get(parameter.source.key)
                self.parameters[parameter.key] = parameter
                self.values[parameter.key] = parameter.value
            elif isinstance(parameter.source, OutputParameter):
                # We won't set the value of the ContextParameter if the source is an OutputParameter it'll be set in
                # `register_output_parameter_value_post_execution` method
                pass
            else:
                raise NotImplementedError(
                    f"ContextParameter source has to be a WorkflowParameter, ContextParameter, or OutputParameter. "
                    f"{parameter.source.parameter_type} is not supported."
                )
        else:
            raise ValueError(f"Unknown parameter type: {parameter.parameter_type}")

    async def register_output_parameter_value_post_execution(
        self,
        parameter: OutputParameter,
        value: dict[str, Any] | list | str | None,
    ) -> None:
        if parameter.key in self.values:
            LOG.debug(f"Output parameter {parameter.output_parameter_id} already has a registered value, overwriting")

        # Later blocks template from this value; the persisted output keeps the full label.
        value = without_output_only_labels(value)
        self.values[parameter.key] = value
        self.register_block_reference_variable_from_output_parameter(parameter, value)

        await self.set_parameter_values_for_output_parameter_dependent_blocks(parameter, value)

    def register_block_reference_variable_from_output_parameter(
        self,
        parameter: OutputParameter,
        value: dict[str, Any] | list | str | None,
    ) -> None:
        # output parameter key is formatted as `<block_label>_output`
        if not parameter.key.endswith("_output"):
            return
        self.register_block_reference_variable(parameter.key.removesuffix("_output"), value)

    def register_block_reference_variable(
        self,
        block_label: str,
        value: dict[str, Any] | list | str | None,
        *,
        carried: bool = False,
    ) -> None:
        block_reference_value = copy.deepcopy(value)
        if isinstance(block_reference_value, dict) and "extracted_information" in block_reference_value:
            block_reference_value.update({"output": block_reference_value.get("extracted_information")})

        if block_label in self.values:
            current_value = self.values[block_label]
            # Merge old into new so the latest loop iteration's keys win. A failure payload describes
            # one attempt only, so it is never merged in either direction: merging it into a later
            # success would carry `failure_reason` forward, and merging an earlier success into it
            # would let a prior iteration's keys leak into the failed one. A carried value describes an
            # earlier run, so it is replaced outright — merging would report that run's facts as this one's.
            if (
                block_label not in self.carried_block_labels
                and not carried
                and isinstance(current_value, dict)
                and isinstance(block_reference_value, dict)
                and not current_value.get("failure_reason")
                and not block_reference_value.get("failure_reason")
            ):
                block_reference_value = {**current_value, **block_reference_value}
            else:
                LOG.debug(f"Parameter {block_label} already has a value in workflow run context, overwriting")

        self.values[block_label] = block_reference_value
        # Templates iterate workflow_run_outputs as what this run produced, so a value carried in from an
        # earlier run resolves by label without being listed there.
        if not carried:
            self.workflow_run_outputs[block_label] = block_reference_value
        if carried:
            self.carried_block_labels.add(block_label)
        else:
            self.carried_block_labels.discard(block_label)

    async def set_parameter_values_for_output_parameter_dependent_blocks(
        self,
        output_parameter: OutputParameter,
        value: dict[str, Any] | list | str | None,
    ) -> None:
        for key, parameter in self.parameters.items():
            if (
                isinstance(parameter, ContextParameter)
                and isinstance(parameter.source, OutputParameter)
                and parameter.source.key == output_parameter.key
            ):
                # A None source value means the producing block failed or has no output this
                # iteration; propagate None like the errors branch below instead of raising, so an
                # invalidated output neither crashes the run nor leaves a stale ContextParameter.
                if value is None:
                    parameter.value = None
                    self.parameters[parameter.key] = parameter
                    self.values[parameter.key] = parameter.value
                    continue
                if is_non_completed_envelope(value):
                    continue
                if isinstance(value, dict) and "errors" in value and value["errors"]:
                    # Is this the correct way to handle errors from task blocks?
                    LOG.error(
                        f"Output parameter {output_parameter.key} has errors. Setting ContextParameter {parameter.key} value to None"
                    )
                    parameter.value = None
                    self.parameters[parameter.key] = parameter
                    self.values[parameter.key] = parameter.value
                    continue
                value = (
                    value["extracted_information"]
                    if isinstance(value, dict) and "extracted_information" in value
                    else value
                )
                if parameter.value:
                    LOG.warning(
                        "Context parameter already has a value, overwriting",
                        parameter_key=parameter.key,
                    )
                if not isinstance(value, dict) and not isinstance(value, list):
                    raise ValueError(
                        f"ContextParameter can only depend on an OutputParameter with a dict or list value. "
                        f"ContextParameter key: {parameter.key}, "
                        f"OutputParameter key: {output_parameter.key}, "
                        f"OutputParameter value: {value}"
                    )
                if isinstance(value, dict):
                    parameter.value = value.get(parameter.key)
                    self.parameters[parameter.key] = parameter
                    self.values[parameter.key] = parameter.value
                else:
                    parameter.value = value
                    self.parameters[parameter.key] = parameter
                    self.values[parameter.key] = parameter.value

    async def register_block_parameters(
        self,
        aws_client: AsyncAWSClient,
        parameters: list[PARAMETER_TYPE],
        organization: Organization,
    ) -> None:
        # Sort the parameters so that ContextParameter and BitwardenLoginCredentialParameter are processed last
        # ContextParameter should be processed at the end since it requires the source parameter to be set
        # BitwardenLoginCredentialParameter should be processed last since it requires the URL parameter to be set
        # Python's tuple comparison works lexicographically, so we can sort the parameters by their type in a tuple
        parameters.sort(
            key=lambda x: (
                isinstance(x, ContextParameter),
                # This makes sure that ContextParameters witha ContextParameter source are processed after all other
                # ContextParameters
                (isinstance(x.source, ContextParameter) if isinstance(x, ContextParameter) else False),
                isinstance(x, BitwardenLoginCredentialParameter),
            )
        )

        for parameter in parameters:
            if parameter.key in self.parameters:
                LOG.debug(f"Parameter {parameter.key} already registered, skipping")
                continue

            if isinstance(parameter, WorkflowParameter):
                LOG.error(
                    f"Workflow parameter {parameter.key} should have already been set through workflow run parameters"
                )
                raise ValueError(
                    f"Workflow parameter {parameter.key} should have already been set through workflow run parameters"
                )
            elif isinstance(parameter, OutputParameter):
                LOG.error(
                    f"Output parameter {parameter.key} should have already been set through workflow run context init"
                )
                raise ValueError(
                    f"Output parameter {parameter.key} should have already been set through workflow run context init"
                )
            elif isinstance(
                parameter,
                (
                    AWSSecretParameter,
                    AzureSecretParameter,
                    BitwardenLoginCredentialParameter,
                    BitwardenCreditCardDataParameter,
                    BitwardenSensitiveInformationParameter,
                    CredentialParameter,
                ),
            ):
                LOG.error(
                    f"SecretParameter {parameter.key} should have already been set through workflow run context init"
                )
                raise ValueError(
                    f"SecretParameter {parameter.key} should have already been set through workflow run context init"
                )

            self.parameters[parameter.key] = parameter
            await self.register_parameter_value(aws_client, parameter, organization)

    def totp_secret_value_key(self, totp_secret_id: str) -> str:
        return f"{totp_secret_id}_value"

    def is_registered_credential_parameter_key(self, key: str) -> bool:
        """Whether ``key`` names a parameter that may own a credential-backed TOTP secret.

        Ordinary workflow/run inputs can share the dict-with-``totp`` shape without being
        credentials, so callers use this to keep them out of credential-only paths; a credential
        is bound either as a credential parameter class or as a ``credential_id`` workflow
        parameter, and callers still gate on the value's shape.
        """
        parameter = self.parameters.get(key)
        if isinstance(parameter, _CREDENTIAL_PARAMETER_TYPES):
            return True
        return isinstance(parameter, WorkflowParameter) and parameter.workflow_parameter_type.is_credential_type()

    def find_credential_parameter_key_for_secret(self, secret_id: str) -> str | None:
        for parameter_key, value in self.values.items():
            if not isinstance(value, dict):
                continue
            if not self.is_registered_credential_parameter_key(parameter_key):
                continue
            for field_value in value.values():
                if field_value == secret_id:
                    return parameter_key
        return None

    @staticmethod
    def _format_resolved_lookup_context(provider: str, **identifiers: str | None) -> str:
        return format_resolved_lookup_context(provider, **identifiers)

    @staticmethod
    def _append_lookup_context_to_exception(error: SkyvernException, lookup_context: str) -> None:
        message = error.message if error.message is not None else str(error)
        if lookup_context not in message:
            error.message = f"{message} {lookup_context}"
            error.args = (error.message,)

    def _resolve_required_parameter_value(self, parameter_value: str | None, name: str) -> str:
        result = self._resolve_parameter_value(parameter_value)
        if not result:
            raise CredentialSourceNotConfiguredError(f"{name} is missing")
        return result

    def _resolve_parameter_value(self, parameter_value: str | None) -> str | None:
        if not parameter_value:
            return parameter_value

        # Fallback on direct value in case configured as 'my_parameter' instead of '{{ my_parameter }}'
        if self.has_parameter(parameter_value) and self.has_value(parameter_value):
            return self.get_value(parameter_value)
        else:
            return jinja_sandbox_env.from_string(parameter_value).render(self.values)

    @staticmethod
    async def _get_azure_vault_client_for_organization(
        organization: Organization, vault_name: str, item_ids: set[str]
    ) -> AsyncAzureVaultClient:
        org_auth_token = await app.DATABASE.organizations.get_valid_org_auth_token(
            organization.organization_id, OrganizationAuthTokenType.azure_client_secret_credential.value
        )
        if org_auth_token:
            azure_vault_client = app.AZURE_CLIENT_FACTORY.create_from_client_secret(org_auth_token.credential)
        else:
            azure_client_factory = app.AZURE_CLIENT_FACTORY
            await app.AGENT_FUNCTION.enforce_platform_azure_vault_item_ownership(
                organization.organization_id, vault_name, item_ids, azure_client_factory
            )
            # Use the DefaultAzureCredential if not configured on organization level
            azure_vault_client = azure_client_factory.create_default()
        return azure_vault_client

    def _add_secret_parameter_value(
        self, parameter: Parameter, key: str, value: str, *, card_secret: bool = False
    ) -> str:
        if parameter.key not in self.values:
            raise ValueError(f"{parameter.key} is missing")

        random_secret_id = self.generate_random_secret_id()
        secret_id = f"{random_secret_id}_{key}"
        self.secrets[secret_id] = value
        self.values[parameter.key][key] = secret_id
        if card_secret or key in CARD_SECRET_FIELD_KEYS:
            self.card_secret_ids.add(secret_id)
        return secret_id

    @staticmethod
    def _normalize_secret_field_key(key: str) -> str:
        return _SECRET_FIELD_KEY_PATTERN.sub("_", key).strip("_").lower()

    @staticmethod
    def _dedupe_secret_field_key(field_key: str, used_field_keys: set[str]) -> str:
        if field_key not in used_field_keys:
            used_field_keys.add(field_key)
            return field_key

        index = 2
        while f"{field_key}_{index}" in used_field_keys:
            index += 1
        deduped_field_key = f"{field_key}_{index}"
        used_field_keys.add(deduped_field_key)
        return deduped_field_key

    @classmethod
    def _flatten_credential_secret_field(cls, key: str, value: Any) -> list[tuple[str, str]]:
        if isinstance(value, str):
            field_key = cls._normalize_secret_field_key(key)
            return [(field_key, value)] if field_key else []
        if isinstance(value, dict):
            fields: list[tuple[str, str]] = []
            for nested_key, nested_value in value.items():
                if not nested_value:
                    continue
                field_key = cls._normalize_secret_field_key(f"{key}_{nested_key}")
                if field_key:
                    fields.append((field_key, str(nested_value)))
            return fields
        return []


@dataclass(frozen=True)
class RetiredRedactionInputs:
    """What the secret scrub reads from a run's context, kept briefly after the context is removed."""

    mask_secrets: bool
    secrets: dict[str, Any]
    runtime_otp_values: frozenset[str]
    redacted_values: frozenset[str]
    started_run_secrets: tuple[tuple[dict[str, Any], set[str]], ...]


# Work the run started can still write artifacts after its context is removed (a background model call is
# capped at 20 s); this keeps their scrub for well past that.
_RETIRED_REDACTION_INPUTS_TTL_SECONDS = 120


class _RetiredRedactionStore:
    def __init__(self) -> None:
        self.inputs: TTLCache[str, RetiredRedactionInputs] = TTLCache(
            maxsize=10_000, ttl=_RETIRED_REDACTION_INPUTS_TTL_SECONDS
        )
        # The log scrubber reads this from worker threads, and TTLCache is not thread-safe.
        self.lock = threading.Lock()


@dataclass(frozen=True, repr=False)
class _BrowserRun:
    """One run that used a browser, for the scrub of a file that all its runs wrote into."""

    run_id: str
    secrets: dict[str, Any]
    runtime_otp_values: AbstractSet[str]
    redacted_values: frozenset[str]

    def secret_values(self) -> set[str]:
        saved = _saved_credential_values(self.secrets, self.runtime_otp_values)
        # A short value that was pasted with a space also counts as pasted: in a URL the space is `%20`, whose
        # last digit touches the value.
        loaded = collect_secret_values_at_any_length(self.secrets, self.runtime_otp_values)
        return saved | {
            value for value in loaded if len(value) >= MIN_UNANCHORED_SECRET_LENGTH or value.strip() in saved
        }


class _BrowserUse:
    """The runs and tasks that used a browser. Its files can hold the values of all of them."""

    def __init__(self) -> None:
        self.runs: list[_BrowserRun] = []
        # The tasks' own sets, not copies: a task registers its codes and sign-in links after it got the browser.
        self.task_codes: list[set[str]] = []
        # Runs that got the browser without a context here, so their values are unknown.
        self.unknown_run_ids: set[str] = set()


class WorkflowContextManager:
    aws_client: AsyncAWSClient
    workflow_run_contexts: dict[str, WorkflowRunContext]

    parameters: dict[str, PARAMETER_TYPE]
    values: dict[str, Any]
    secrets: dict[str, Any]

    def __init__(self) -> None:
        self.aws_client = AsyncAWSClient()
        self.workflow_run_contexts = {}
        # Built here so threads never race to create it; the property builds it for a manager made without __init__.
        _ = self._retired_redaction

    @functools.cached_property
    def _retired_redaction(self) -> _RetiredRedactionStore:
        return _RetiredRedactionStore()

    @functools.cached_property
    def _browser_uses(self) -> weakref.WeakKeyDictionary["BrowserState", _BrowserUse]:
        return weakref.WeakKeyDictionary()

    def _browser_uses_of_run(self, workflow_run_id: str | None) -> list[_BrowserUse]:
        return [use for use in self._browser_uses.values() if any(run.run_id == workflow_run_id for run in use.runs)]

    def _validate_workflow_run_context(self, workflow_run_id: str) -> None:
        if workflow_run_id not in self.workflow_run_contexts:
            LOG.error(f"WorkflowRunContext not initialized for workflow run {workflow_run_id}")
            raise WorkflowRunContextNotInitialized(workflow_run_id=workflow_run_id)

    async def initialize_workflow_run_context(
        self,
        organization: Organization,
        workflow_run_id: str,
        workflow_title: str,
        workflow_id: str,
        workflow_permanent_id: str,
        workflow_parameter_tuples: list[tuple[WorkflowParameter, "WorkflowRunParameter"]],
        workflow_output_parameters: list[OutputParameter],
        context_parameters: list[ContextParameter],
        secret_parameters: list[
            AWSSecretParameter
            | AzureSecretParameter
            | BitwardenLoginCredentialParameter
            | BitwardenCreditCardDataParameter
            | BitwardenSensitiveInformationParameter
            | OnePasswordCredentialParameter
            | AzureVaultCredentialParameter
            | CredentialParameter
        ],
        block_outputs: dict[str, Any] | None = None,
        workflow: "Workflow | None" = None,
        inherited_workflow_system_prompt: str | None = None,
        mask_secrets: bool = False,
        attempt_number: int = 1,
        parent_workflow_run_id: str | None = None,
        requested_by: str | None = None,
        trigger_type: WorkflowRunTriggerType | None = None,
    ) -> WorkflowRunContext:
        powerbi_hop_tokens: Mapping[str, str] = {}
        powerbi_hop_refusals: Mapping[str, str] = {}
        if workflow is not None:
            from skyvern.forge.sdk.workflow.models.block import get_all_blocks
            from skyvern.forge.sdk.workflow.models.email_inbox_block import EmailInboxBlock
            from skyvern.forge.sdk.workflow.models.integration_action_block import runnable_blocks

            powerbi_block_labels = [
                block.label
                for block in runnable_blocks(get_all_blocks(workflow.workflow_definition.blocks))
                if block.block_type == BlockType.POWERBI_QUERY
                or (
                    isinstance(block, EmailInboxBlock)
                    and block.email_client == "gmail"
                    and block.organize_action is not None
                )
            ]
            if powerbi_block_labels:
                # A run nothing issued capabilities for at its start — scheduled, event, or a Trigger block's child —
                # has to ask for them before this read, because only the API process may mint one.
                await app.AGENT_FUNCTION.request_gmail_hop_tokens(
                    organization_id=organization.organization_id,
                    workflow_run_id=workflow_run_id,
                    workflow=workflow,
                )
                powerbi_hop_tokens = await app.AGENT_FUNCTION.get_powerbi_query_hop_tokens(
                    organization_id=organization.organization_id,
                    workflow_run_id=workflow_run_id,
                    block_labels=powerbi_block_labels,
                )
            # Only a block with no capability needs a reason, so a run that got one pays nothing for this.
            refused_labels = [label for label in powerbi_block_labels if label not in powerbi_hop_tokens]
            if refused_labels:
                powerbi_hop_refusals = await app.AGENT_FUNCTION.get_powerbi_query_hop_refusals(
                    organization_id=organization.organization_id,
                    workflow_run_id=workflow_run_id,
                    block_labels=refused_labels,
                )
        parent = self.workflow_run_contexts.get(parent_workflow_run_id or "")
        waiting_run_hides_usernames = (
            parent is not None and workflow_run_id in parent.awaited_run_ids and parent.hides_usernames
        )
        workflow_run_context = await WorkflowRunContext.init(
            self.aws_client,
            organization,
            workflow_run_id,
            workflow_title,
            workflow_id,
            workflow_permanent_id,
            workflow_parameter_tuples,
            workflow_output_parameters,
            context_parameters,
            secret_parameters,
            block_outputs,
            workflow,
            inherited_workflow_system_prompt=inherited_workflow_system_prompt,
            mask_secrets=mask_secrets,
            attempt_number=attempt_number,
            parent_workflow_run_id=parent_workflow_run_id,
            requested_by=requested_by,
            powerbi_hop_tokens=powerbi_hop_tokens,
            powerbi_hop_refusals=powerbi_hop_refusals,
            waiting_run_hides_usernames=waiting_run_hides_usernames,
        )
        if workflow_parameter_tuples:
            # If the tags can't be read, every input counts as filled by an event.
            run_tags = {EVENT_INPUTS_RUN_TAG_KEY: EVERY_INPUT}
            try:
                run_tags = await app.DATABASE.tags.get_active_grouped_tags_for_run(
                    workflow_run_id=workflow_run_id, organization_id=organization.organization_id
                )
            except Exception:
                LOG.warning(
                    "Failed to read which inputs an event filled", workflow_run_id=workflow_run_id, exc_info=True
                )
            workflow_run_context.event_inputs = event_input_names(
                event_inputs_of_run(run_tags, trigger_type),
                (parameter.key for parameter, _ in workflow_parameter_tuples),
            )
        self.workflow_run_contexts[workflow_run_id] = workflow_run_context
        # A started run can use its parent's browser, and that browser's network log is stored with the parent.
        ancestor_id = parent_workflow_run_id
        while ancestor_id and (ancestor := self.workflow_run_contexts.get(ancestor_id)) is not None:
            ancestor.started_run_secrets.append((workflow_run_context.secrets, workflow_run_context.runtime_otp_values))
            ancestor_id = ancestor.parent_workflow_run_id
        return workflow_run_context

    def get_workflow_run_context(self, workflow_run_id: str) -> WorkflowRunContext:
        self._validate_workflow_run_context(workflow_run_id)
        return self.workflow_run_contexts[workflow_run_id]

    def get_attempt_number(self, workflow_run_id: str) -> int:
        context = self.workflow_run_contexts.get(workflow_run_id)
        return context.attempt_number if context is not None else 1

    def remove_workflow_run_context(self, workflow_run_id: str) -> None:
        # The copy is published before the live entry goes, so a concurrent scrub always finds one of them.
        context = self.workflow_run_contexts.get(workflow_run_id)
        if context is not None:
            self._retire_redaction_inputs(workflow_run_id, context)
        self.workflow_run_contexts.pop(workflow_run_id, None)

    def remove_workflow_run_context_if_current(
        self, workflow_run_id: str, workflow_run_context: WorkflowRunContext
    ) -> bool:
        if self.workflow_run_contexts.get(workflow_run_id) is not workflow_run_context:
            return False
        self._retire_redaction_inputs(workflow_run_id, workflow_run_context)
        del self.workflow_run_contexts[workflow_run_id]
        return True

    def _retire_redaction_inputs(self, workflow_run_id: str, context: WorkflowRunContext) -> None:
        inputs = RetiredRedactionInputs(
            mask_secrets=context.mask_secrets,
            secrets=dict(context.secrets),
            runtime_otp_values=frozenset(context.runtime_otp_values),
            redacted_values=context.redacted_values,
            started_run_secrets=tuple(context.started_run_secrets),
        )
        store = self._retired_redaction
        with store.lock:
            store.inputs[workflow_run_id] = inputs

    def redaction_inputs_for_run(
        self, workflow_run_id: str | None
    ) -> WorkflowRunContext | RetiredRedactionInputs | None:
        """The live context, or what a recently removed one held for the secret scrub."""
        if workflow_run_id is None:
            return None
        context = self.workflow_run_contexts.get(workflow_run_id)
        if context is not None:
            return context
        store = self._retired_redaction
        with store.lock:
            # Purged on read as well, or an idle worker would keep its last run's secrets past the TTL.
            store.inputs.expire()
            return store.inputs.get(workflow_run_id)

    def has_workflow_run_context(self, workflow_run_id: str) -> bool:
        """Whether a run is live in THIS process. Initialized before any browser is acquired and
        removed in clean_up_workflow, so it is a faithful per-process run-liveness signal — used to
        decide whether a non-PBS shared-browser alias may veto a terminal close. This is
        process-local and must never be used to reason about PBS lifetime, which is distributed."""
        return workflow_run_id in self.workflow_run_contexts

    def mask_secrets_enabled_for_run(self, workflow_run_id: str | None) -> bool:
        context = self.redaction_inputs_for_run(workflow_run_id)
        return context is not None and context.mask_secrets

    def secret_redaction_enabled_for_run(self, workflow_run_id: str | None) -> bool:
        """Whether data redaction (artifacts, HAR/console logs, LLM-bound text) applies to a run.

        Redaction is opt-in per workflow via the Mask Secrets setting, under the global
        ENABLE_SECRET_ARTIFACT_REDACTION kill switch. Runs without a live workflow run
        context (standalone tasks) are never redacted.
        """
        return settings.ENABLE_SECRET_ARTIFACT_REDACTION and self.mask_secrets_enabled_for_run(workflow_run_id)

    def artifact_redaction_enabled(self, workflow_run_id: str | None) -> bool:
        """Whether a run gets the full secret scrub: LLM-bound text, failure text and stored artifacts.

        Bare tasks follow the global switch alone; workflow runs follow Mask Secrets.
        """
        if workflow_run_id is None:
            return settings.ENABLE_SECRET_ARTIFACT_REDACTION
        return self.secret_redaction_enabled_for_run(workflow_run_id)

    def get_secret_values_for_run(
        self,
        workflow_run_id: str | None,
        exclude_runtime_otp: bool = False,
        *,
        respect_artifact_redaction_flag: bool = True,
    ) -> set[str]:
        if respect_artifact_redaction_flag and not self.artifact_redaction_enabled(workflow_run_id):
            return set()

        current_context = skyvern_context.current()
        # Task-scoped secrets (e.g. a v3-resolved verification code) redact even for bare tasks with no
        # workflow-run context. They are runtime-OTP-like, so honor exclude_runtime_otp; run them through
        # the same length/sentinel floor as the workflow-secret path so a short value (e.g. a 2-char
        # inline payload code) can't carpet-bomb unrelated artifact content.
        task_secret_values: set[str] = (
            collect_redactable_secret_values({}, otp_values=list(current_context.runtime_secret_values))
            if current_context and not exclude_runtime_otp
            else set()
        )
        context = self.redaction_inputs_for_run(workflow_run_id)
        if context is None:
            return task_secret_values

        totp_values = _context_totp_values(current_context)
        runtime_otp_values = set(context.runtime_otp_values)
        secret_values = collect_redactable_secret_values(
            context.secrets, otp_values=[*totp_values, *runtime_otp_values]
        )
        if exclude_runtime_otp:
            secret_values -= runtime_otp_values
            secret_values -= set(totp_values)
        return secret_values | task_secret_values

    def readable_usernames_for_run(self, workflow_run_id: str | None) -> set[str]:
        """The login usernames that stay readable in the run's block outputs; none once its context is gone."""
        context = self.workflow_run_contexts.get(workflow_run_id) if workflow_run_id else None
        return _username_only_values(context.secrets, context.username_secret_ids) if context else set()

    def saved_credential_values_for_run(
        self, workflow_run_id: str | None, *, whole_browser_except: set[str] | None = None
    ) -> set[str]:
        """The saved credential values and one-time codes that the run and the runs it started loaded, whatever their
        length or Mask Secrets: only for a scrub that checks where a value stands, as a short one is also a part of
        unrelated words. For a HAR, `whole_browser_except` adds the saved values, and other secret values of 8 or more
        characters, of every run and attempt that used the browser, except those in it, which the scrub replaces
        everywhere, also inside a number."""
        context = self.redaction_inputs_for_run(workflow_run_id)
        loaded = [(context.secrets, context.runtime_otp_values), *context.started_run_secrets] if context else []
        values: set[str] = set().union(*(_saved_credential_values(secrets, codes) for secrets, codes in loaded))
        if whole_browser_except is not None:
            for use in self._browser_uses_of_run(workflow_run_id):
                for run in use.runs:
                    values |= run.secret_values() - whole_browser_except
        return values

    def note_browser_use(self, browser_state: "BrowserState", workflow_run_id: str | None) -> None:
        if not workflow_run_id:
            return
        use = self._browser_uses.setdefault(browser_state, _BrowserUse())
        current = skyvern_context.current()
        if current and all(codes is not current.runtime_secret_values for codes in use.task_codes):
            use.task_codes.append(current.runtime_secret_values)
        inputs = self.redaction_inputs_for_run(workflow_run_id)
        if inputs is None:
            # A run that only another run names here has not used the browser itself.
            if current and current.workflow_run_id == workflow_run_id:
                use.unknown_run_ids.add(workflow_run_id)
        elif all(run.secrets is not inputs.secrets for run in use.runs):
            use.runs.append(
                _BrowserRun(workflow_run_id, inputs.secrets, inputs.runtime_otp_values, inputs.redacted_values)
            )

    def shared_browser_secret_values(self, browser_state: "BrowserState", workflow_run_id: str | None) -> set[str]:
        """The secret values of all runs that used the browser, for a file that they all wrote into. Empty when only
        this run used it and has no input marked redacted: then its own scrub covers its values."""
        if not settings.ENABLE_SECRET_ARTIFACT_REDACTION or not (
            settings.ENABLE_ARTIFACT_VALUE_SCRUB_ALL_RUNS or self.artifact_redaction_enabled(workflow_run_id)
        ):
            return set()
        runs = self._browser_uses.get(browser_state, _BrowserUse()).runs
        if all(run.run_id == workflow_run_id for run in runs) and not self.redacted_values_for_run(workflow_run_id):
            return set()
        # The run's own scrub comes later. A shorter value replaced inside its sign-in link, or inside a password of a
        # run that it started, would hide the rest from it.
        values = (
            self.get_secret_values_for_run(workflow_run_id)
            | self.runtime_secret_values_for_artifacts(workflow_run_id)
            | self.saved_credential_values_for_run(workflow_run_id)
        )
        for run in runs:
            values |= run.secret_values()
        return values

    def redacted_values_for_run(self, workflow_run_id: str | None) -> frozenset[str]:
        """Values of the run's inputs marked redacted, for the stored-text, log and on-screen covers only."""
        context = self.redaction_inputs_for_run(workflow_run_id)
        return context.redacted_values if context is not None else frozenset()

    def redacted_values_for_run_browsers(self, workflow_run_id: str | None) -> set[frozenset[str]]:
        """Those of the run and of every run that used one of its browsers, one set for each."""
        runs = (run for use in self._browser_uses_of_run(workflow_run_id) for run in use.runs)
        return {self.redacted_values_for_run(workflow_run_id), *(run.redacted_values for run in runs)}

    def redacted_values_for_browser(
        self, browser_state: "BrowserState", workflow_run_id: str | None
    ) -> set[frozenset[str]]:
        """Values of the inputs marked redacted or secret, one set for each run that used the browser, for a file that
        they all wrote into. Raises for a run that is not known here: its values would stay in the file."""
        if not settings.ENABLE_SECRET_ARTIFACT_REDACTION:
            return set()
        use = self._browser_uses.get(browser_state, _BrowserUse())
        context = self.redaction_inputs_for_run(workflow_run_id)
        known_run_ids = {run.run_id for run in use.runs}
        if context is not None and workflow_run_id:
            known_run_ids.add(workflow_run_id)
        for run_id in {workflow_run_id, *use.unknown_run_ids}:
            if run_id and run_id not in known_run_ids:
                raise WorkflowRunContextNotInitialized(workflow_run_id=run_id)
        own = context.redacted_values if context is not None else frozenset()
        return {own, *(run.redacted_values for run in use.runs)}

    def get_one_time_codes_for_run(self, workflow_run_id: str | None) -> set[str]:
        current_context = skyvern_context.current()
        codes = set(_context_totp_values(current_context))
        if current_context is not None:
            # Magic sign-in links share runtime_secret_values but are not codes; marking one would make
            # script generation emit a code fetch in place of the typed value.
            codes |= current_context.runtime_secret_values - current_context.model_hidden_values
        if workflow_run_id is not None and workflow_run_id in self.workflow_run_contexts:
            context = self.workflow_run_contexts[workflow_run_id]
            codes |= context.runtime_otp_values
            codes |= {placeholder for placeholder in context.typed_code_placeholders.values() if placeholder}
        return codes

    def code_for_model(self, workflow_run_id: str | None, code: str) -> str:
        """A placeholder that the run resolves if a person typed the code in the app, else the code itself."""
        context = self.workflow_run_contexts.get(workflow_run_id) if workflow_run_id else None
        return (context.typed_code_placeholder(code) if context is not None else None) or code

    def is_typed_code(self, workflow_run_id: str | None, text: str) -> bool:
        """Whether text is a one-time code that a person typed in the app for this run."""
        context = self.workflow_run_contexts.get(workflow_run_id) if workflow_run_id else None
        return context is not None and text in context.typed_code_placeholders

    def typed_codes_hidden_from_model(self, workflow_run_id: str | None) -> set[str]:
        """The typed codes that a model got a placeholder for, whatever Mask Secrets says. The floor for numbers
        holds: a code of four or five digits can also be a year or a house number on the page."""
        context = self.workflow_run_contexts.get(workflow_run_id) if workflow_run_id else None
        if context is None:
            return set()
        return collect_redactable_secret_values(
            {}, [code for code, placeholder in context.typed_code_placeholders.items() if placeholder]
        )

    def runtime_secret_values_for_artifacts(self, workflow_run_id: str | None = None) -> set[str]:
        """Engine-minted runtime secrets, such as a v3-resolved verification code, redact under the global switch
        alone; customer-configured credential values stay governed by the run's mask-secrets opt-in. With
        `workflow_run_id`, for a file that a browser writes, also those of every task that used one of the run's
        browsers."""
        if not settings.ENABLE_SECRET_ARTIFACT_REDACTION:
            return set()
        current_context = skyvern_context.current()
        codes = set(current_context.runtime_secret_values) if current_context is not None else set()
        if workflow_run_id is not None:
            for use in self._browser_uses_of_run(workflow_run_id):
                codes.update(*use.task_codes)
        return collect_redactable_secret_values({}, otp_values=codes)

    def registered_placeholder_ids_for_run(self, workflow_run_id: str | None) -> frozenset[str]:
        """The run's resolvable placeholder ids, so redaction can exempt them by exact value.

        Redaction only ever receives secret values, so without this it has to guess from shape, and
        anything shaped like an id survives — including a secret rendered right after the literal
        prefix (SKY-17864).
        """
        context = self.redaction_inputs_for_run(workflow_run_id)
        if context is None:
            return frozenset()
        return frozenset(
            secret_id
            for secret_id in context.secrets
            if isinstance(secret_id, str) and secret_id.startswith(RANDOM_SECRET_ID_PREFIX)
        )

    def login_identifier_secret_ids_for_run(self, workflow_run_id: str | None) -> frozenset[str]:
        if workflow_run_id is None or workflow_run_id not in self.workflow_run_contexts:
            return frozenset()
        return frozenset(self.workflow_run_contexts[workflow_run_id].login_identifier_secret_ids)

    def is_card_secret_text(self, workflow_run_id: str | None, text: str | None) -> bool:
        """Whether text holds a card number or CVV of this run, as its placeholder or as the value that a Code step
        types, or is a one-time code that a person typed in the app: these are covered on the page whatever Mask
        Secrets says."""
        if workflow_run_id is None or not isinstance(text, str) or not text:
            return False
        context = self.workflow_run_contexts.get(workflow_run_id)
        return context is not None and (
            text in context.typed_code_placeholders
            or any(token in context.card_secret_ids for token in context.find_embedded_placeholder_tokens(text))
            or any(
                _holds_secret_value(_ungrouped(text), _ungrouped(context.secrets.get(secret_id)))
                for secret_id in context.card_secret_ids
            )
        )

    def is_typed_secret_value(self, workflow_run_id: str | None, text: str) -> bool:
        """Whether text that a Code step types holds the value of a secret of this run, or a card's expiry date."""
        context = self.workflow_run_contexts.get(workflow_run_id) if workflow_run_id else None
        if context is None:
            return False
        values = collect_secret_values_at_any_length(context.secrets)
        expiry = _EXPIRY_DATE_RE.fullmatch(text.strip())
        if expiry is not None:
            month, year = expiry[1] or expiry[4], expiry[2] or expiry[3]
            if not values.isdisjoint({month, month.lstrip("0")}) and not values.isdisjoint({year, f"20{year}"}):
                return True
        return any(_holds_secret_value(text, secret) for secret in values)

    def is_secret_text(self, workflow_run_id: str | None, text: str | None) -> bool:
        """Whether text names a secret held by this run, alone or among other placeholders."""
        if workflow_run_id is None or not isinstance(text, str) or not text:
            return False
        context = self.workflow_run_contexts.get(workflow_run_id)
        return context is not None and (text in context.secrets or bool(context.find_embedded_placeholder_tokens(text)))

    def secret_values_for_drop_check(self, workflow_run_id: str | None) -> set[str]:
        """Every configured secret value, with no numeric floor and no masking opt-in, for a check that only
        DROPS page text on a match and never redacts with the set: a short PIN or CVV must still match."""
        if workflow_run_id is None or workflow_run_id not in self.workflow_run_contexts:
            return set()
        secrets = self.workflow_run_contexts[workflow_run_id].secrets
        # Three, not the redaction floor: a CVV is three digits, and anything shorter would drop nearly
        # every label it was checked against.
        return {
            value for value in secrets.values() if isinstance(value, str) and len(value) >= 3 and value not in secrets
        }

    async def register_block_parameters_for_workflow_run(
        self,
        workflow_run_id: str,
        parameters: list[PARAMETER_TYPE],
        organization: Organization,
    ) -> None:
        self._validate_workflow_run_context(workflow_run_id)
        await self.workflow_run_contexts[workflow_run_id].register_block_parameters(
            self.aws_client, parameters, organization
        )

    def add_context_parameter(self, workflow_run_id: str, context_parameter: ContextParameter) -> None:
        self._validate_workflow_run_context(workflow_run_id)
        self.workflow_run_contexts[workflow_run_id].parameters[context_parameter.key] = context_parameter

    async def set_parameter_values_for_output_parameter_dependent_blocks(
        self,
        workflow_run_id: str,
        output_parameter: OutputParameter,
        value: dict[str, Any] | list | str | None,
    ) -> None:
        self._validate_workflow_run_context(workflow_run_id)
        await self.workflow_run_contexts[workflow_run_id].set_parameter_values_for_output_parameter_dependent_blocks(
            output_parameter,
            value,
        )
