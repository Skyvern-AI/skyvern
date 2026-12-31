import re
from collections import defaultdict
from collections.abc import Iterator, Mapping
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal

import structlog
from pydantic import BaseModel, ValidationError

from skyvern.exceptions import SkyvernHTTPException
from skyvern.forge.sdk.db.id import (
    CREDENTIAL_PREFIX,
    GOOGLE_OAUTH_CREDENTIAL_PREFIX,
    MICROSOFT_OAUTH_CREDENTIAL_PREFIX,
)
from skyvern.forge.sdk.workflow.models.parameter import (
    ContextParameter,
    CredentialParameter,
    WorkflowParameter,
    WorkflowParameterSensitivity,
    is_sensitive_workflow_parameter,
)
from skyvern.forge.sdk.workflow.secret_encryption import SENSITIVE_DESTINATION_FIELDS, SENSITIVE_SEND_EMAIL_FIELDS
from skyvern.schemas.proxy_location import GeoTarget
from skyvern.schemas.runs import ProxyLocationInput
from skyvern.schemas.workflows import BLOCK_IMAGE_FIELDS, WorkflowCreateYAMLRequest
from skyvern.utils.secret_headers import (
    SECRET_HEADER_MASK,
    UnresolvedMaskedHeader,
    merge_masked_headers,
    resolve_masked_headers,
)
from skyvern.utils.templating import is_full_template_reference

if TYPE_CHECKING:
    from skyvern.forge.sdk.workflow.models.workflow import Workflow, WorkflowDefinition

LOG = structlog.get_logger()

PRIVATE_WORKFLOW_SETTINGS_FIELDS = (
    "extra_http_headers",
    "cdp_connect_headers",
    "proxy_location",
    "totp_identifier",
    "totp_verification_url",
    "webhook_callback_url",
)

_STEP_SECRET_FIELDS = SENSITIVE_DESTINATION_FIELDS | SENSITIVE_SEND_EMAIL_FIELDS
_OWNER_DEFINITION_FIELDS = frozenset(
    {
        "totp_identifier",
        "totp_verification_url",
        "credential_id",
        "credential_ids",
        "selection_strategy",
        "fallback_credential_ids",
        "fallback_trigger",
        "google_credential_id",
        "connection_id",
        "browser_session_id",
        "payload",
        "aws_access_key_id",
        "azure_client_id",
        "azure_tenant_id",
        "sftp_username",
        "custom_smtp_host",
        "custom_smtp_username",
        *BLOCK_IMAGE_FIELDS,
        *_STEP_SECRET_FIELDS,
    }
)
# An id has 15 digits or more; a shorter number belongs to a name, such as an input `cred_1`.
_CREDENTIAL_ID = re.compile(
    rf"(?:{CREDENTIAL_PREFIX}|{GOOGLE_OAUTH_CREDENTIAL_PREFIX}|{MICROSOFT_OAUTH_CREDENTIAL_PREFIX})_\d{{15,}}"
)


def resolve_extra_http_headers(
    request: WorkflowCreateYAMLRequest, inherited_headers: dict[str, str] | None
) -> dict[str, str] | None:
    if "extra_http_headers" in request.model_fields_set:
        try:
            return resolve_masked_headers(
                request.extra_http_headers or {}, inherited_headers, field_name="extra_http_headers"
            )
        except UnresolvedMaskedHeader as exc:
            raise SkyvernHTTPException(str(exc), HTTPStatus.UNPROCESSABLE_ENTITY) from exc
    return inherited_headers


def _merge_header_field(
    request: WorkflowCreateYAMLRequest,
    field_name: Literal["extra_http_headers", "cdp_connect_headers"],
    inherited_headers: dict[str, str] | None,
) -> dict[str, str] | None:
    if field_name in request.model_fields_set:
        headers = (
            request.extra_http_headers if field_name == "extra_http_headers" else request.cdp_connect_headers
        ) or {}
        if SECRET_HEADER_MASK in headers.values():
            LOG.debug("Merging masked headers", field_name=field_name)
        return merge_masked_headers(headers, inherited_headers)
    return inherited_headers


def merge_extra_http_headers(
    request: WorkflowCreateYAMLRequest, inherited_headers: dict[str, str] | None
) -> dict[str, str] | None:
    """Ember's variant of ``resolve_extra_http_headers``: an unresolvable masked key is dropped, not rejected."""
    return _merge_header_field(request, "extra_http_headers", inherited_headers)


def resolve_cdp_connect_headers(
    request: WorkflowCreateYAMLRequest, inherited_headers: dict[str, str] | None
) -> dict[str, str] | None:
    return _merge_header_field(request, "cdp_connect_headers", inherited_headers)


def resolve_proxy_location(request: WorkflowCreateYAMLRequest, inherited: ProxyLocationInput) -> ProxyLocationInput:
    if "proxy_location" in request.model_fields_set:
        return request.proxy_location
    return inherited


def resolve_totp_identifier(request: WorkflowCreateYAMLRequest, inherited: str | None) -> str | None:
    if "totp_identifier" in request.model_fields_set:
        return request.totp_identifier
    return inherited


def resolve_totp_verification_url(request: WorkflowCreateYAMLRequest, inherited: str | None) -> str | None:
    if "totp_verification_url" in request.model_fields_set:
        return request.totp_verification_url
    return inherited


def resolve_webhook_callback_url(request: WorkflowCreateYAMLRequest, inherited: str | None) -> str | None:
    if "webhook_callback_url" in request.model_fields_set:
        return request.webhook_callback_url
    return inherited


def _is_private_proxy_mapping(proxy_location: object) -> bool:
    if not isinstance(proxy_location, Mapping):
        return False
    unknown_keys = set(proxy_location) - set(GeoTarget.model_fields)
    if unknown_keys:
        return True
    try:
        GeoTarget.model_validate(proxy_location)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        LOG.warning(
            "Withholding invalid geo proxy mapping from authoring YAML",
            field_names=sorted({str(error["loc"][0]) for error in errors if error["loc"]}),
            error_types=sorted({error["type"] for error in errors}),
        )
        return True
    return False


def strip_private_workflow_settings(data: dict[str, Any]) -> bool:
    changed = False
    for key in ("extra_http_headers", "cdp_connect_headers"):
        if key not in data:
            continue
        headers = data[key]
        if (
            headers
            and isinstance(headers, dict)
            and all(isinstance(name, str) and isinstance(value, str) for name, value in headers.items())
        ):
            masked = dict.fromkeys(headers, SECRET_HEADER_MASK)
            changed |= headers != masked
            data[key] = masked
        else:
            del data[key]
            changed = True
    for key in (
        "totp_identifier",
        "totp_verification_url",
        "webhook_callback_url",
    ):
        if key in data:
            del data[key]
            changed = True
    if _is_private_proxy_mapping(data.get("proxy_location")):
        del data["proxy_location"]
        changed = True
    return changed


def workflow_for_reader(workflow: "Workflow", organization_id: str | None) -> "Workflow":
    """The agent without the values of its owner's account, or the same object when `organization_id` owns it."""
    if workflow.organization_id == organization_id:
        return workflow
    cleared = dict.fromkeys(
        (*PRIVATE_WORKFLOW_SETTINGS_FIELDS, "browser_profile_id", "folder_id", "created_by", "edited_by")
    )
    if not _is_private_proxy_mapping(workflow.proxy_location):
        del cleared["proxy_location"]
    visible = workflow.model_copy(update=cleared, deep=True)
    _clear_owner_fields(visible.workflow_definition, [getattr(workflow, name) for name in cleared])
    return visible


def _clear_owner_fields(definition: "WorkflowDefinition", owner_values: list[object]) -> None:
    input_keys = {parameter.key for parameter in definition.parameters}
    models = list(_models(definition))
    for model in models:
        if isinstance(model, WorkflowParameter) and (
            is_sensitive_workflow_parameter(model) or model.sensitivity == WorkflowParameterSensitivity.REDACTED
        ):
            owner_values.append(model.key)
        fields = type(model).model_fields
        values = {name: getattr(model, name) for name in _OWNER_DEFINITION_FIELDS & fields.keys()}
        # A step secret that is not a `{{ reference }}` is masked later, and a copy with a mask cannot be saved.
        kept = {
            name
            for name, value in values.items()
            if isinstance(value, str)
            and (is_full_template_reference(value) or (value in input_keys and name not in _STEP_SECRET_FIELDS))
        }
        # A mail step that loses its login still connects to its server, so the server goes together with a fixed login.
        # A server that stays gets the reader's login: fine as long as we choose every agent of the gallery.
        login = {name for name in ("custom_smtp_username", "custom_smtp_password") if values.get(name)}
        if not login or login & kept:
            kept.add("custom_smtp_host")
        for name, value in values.items():
            if name == "payload":
                setattr(model, name, _without_credential_ids(value))
                continue
            owner_values.append(value)
            if name in kept:
                continue
            if not fields[name].is_required():
                setattr(model, name, None)
            elif isinstance(model, CredentialParameter):
                model.credential_id = ""

    sources: defaultdict[str, list[object]] = defaultdict(list)
    for model in models:
        if isinstance(model, ContextParameter):
            sources[model.key].append(model.source.key)
        elif isinstance(model, WorkflowParameter):
            sources[model.key].append(model.default_value)
    owner_inputs: set[str] = set()
    while owner_values:
        value = owner_values.pop()
        named = [key for key in sources.keys() - owner_inputs if _names_input(value, key)]
        owner_inputs.update(named)
        owner_values += [source for key in named for source in sources[key]]
    for model in models:
        if isinstance(model, WorkflowParameter):
            model.default_value = _without_credential_ids(model.default_value)
            if model.key in owner_inputs and model.default_value != "":
                model.default_value = None


def _without_credential_ids(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_credential_ids(item) for key, item in value.items() if not _holds_credential_id(item)}
    if isinstance(value, list):
        return [_without_credential_ids(item) for item in value if not _holds_credential_id(item)]
    return None if _holds_credential_id(value) else value


def _holds_credential_id(value: object) -> bool:
    return isinstance(value, str) and bool(_CREDENTIAL_ID.search(value))


def _names_input(value: object, key: str) -> bool:
    """Whether the value is the input's name, or a template that holds the name as a whole word."""
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return any(_names_input(item, key) for item in value)
    if not isinstance(value, str):
        return False
    return value == key or ("{" in value and bool(re.search(rf"(?<!\w){re.escape(key)}(?!\w)", value)))


def _models(node: object) -> Iterator[BaseModel]:
    if isinstance(node, list):
        for item in node:
            yield from _models(item)
    elif isinstance(node, BaseModel):
        yield node
        for name in type(node).model_fields:
            yield from _models(getattr(node, name))
