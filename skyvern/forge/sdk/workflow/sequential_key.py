import json
from collections.abc import Mapping
from contextlib import suppress
from hashlib import sha256
from typing import Any, Literal, NamedTuple, get_args
from urllib.parse import quote

from jinja2 import meta

from skyvern.exceptions import InvalidCredentialId, InvalidWorkflowParameter
from skyvern.forge.sdk.workflow.browser_profile_key import render_browser_profile_key
from skyvern.forge.sdk.workflow.context_manager import (
    is_azure_login_left_empty,
    resolve_credential_parameter_binding,
)
from skyvern.forge.sdk.workflow.definition_limits import (
    WorkflowDefinitionLimitError,
    render_bounded_identity_template,
    validate_renderable_identity_template_source,
)
from skyvern.forge.sdk.workflow.models.block import (
    BlockSubclasses,
    BlockTypeVar,
    HttpRequestBlock,
    LoginBlock,
    get_all_blocks,
    template_roots,
)
from skyvern.forge.sdk.workflow.models.parameter import (
    PARAMETER_TYPE,
    AzureVaultCredentialParameter,
    BitwardenLoginCredentialParameter,
    ContextParameter,
    CredentialParameter,
    OnePasswordCredentialParameter,
    OutputParameter,
    WorkflowParameter,
    WorkflowParameterType,
)
from skyvern.forge.sdk.workflow.models.workflow import Workflow
from skyvern.utils.templating import whole_field_input

_MAX_RAW_REUSE_IDENTITY_BYTES = 256


REUSE_ADMISSION_OFF_PREFIX = "off:"
REUSE_ADMISSION_OFF_KILL_SWITCH = "off:kill_switch"
REUSE_ADMISSION_OFF_UNRESOLVABLE = "off:unresolvable"
REUSE_ADMISSION_OFF_DISABLED = "off:disabled"


def is_reuse_admission_off(reuse_bound_key: str | None) -> bool:
    """Return whether the resolved admission tuple explicitly disables browser reuse."""
    return reuse_bound_key is not None and reuse_bound_key.startswith(REUSE_ADMISSION_OFF_PREFIX)


class EmptyReuseKeyError(ValueError):
    """The workflow's browser profile key or sequential key rendered empty for this run."""


def _build_reuse_identity(namespace: str, raw_identity: str) -> str:
    """Return an index-safe, namespaced identity without weakening equality semantics."""
    encoded_identity = raw_identity.encode("utf-8")
    if len(encoded_identity) <= _MAX_RAW_REUSE_IDENTITY_BYTES:
        return f"{namespace}:{raw_identity}"
    return f"{namespace}:sha256:{sha256(encoded_identity).hexdigest()}"


class RunAccountBinding(NamedTuple):
    parameter_key: str
    namespace: Literal["cred", "op", "bw", "az"]
    # Raw credential id for "cred"; "/"-joined, percent-encoded vault fields for the vault namespaces.
    identity: str
    pooled: bool


def _identity_token(binding: RunAccountBinding) -> str:
    return quote(binding.identity, safe="") if binding.namespace == "cred" else binding.identity


def _is_account_parameter(parameter: PARAMETER_TYPE) -> bool:
    if isinstance(parameter, WorkflowParameter):
        return parameter.workflow_parameter_type == WorkflowParameterType.CREDENTIAL_ID
    return isinstance(
        parameter,
        (
            CredentialParameter,
            OnePasswordCredentialParameter,
            BitwardenLoginCredentialParameter,
            AzureVaultCredentialParameter,
        ),
    )


_BLOCKS_WITH_PARAMETERS: tuple[type[Any], ...] = tuple(
    block_class for block_class in get_args(BlockSubclasses) if "parameters" in block_class.model_fields
)


def _declared_parameters(block: BlockTypeVar) -> list[PARAMETER_TYPE]:
    return block.parameters if isinstance(block, _BLOCKS_WITH_PARAMETERS) else []


def _referenced_parameter_keys(block: BlockTypeVar) -> set[str]:
    declared = {parameter.key for parameter in _declared_parameters(block)}
    return declared | template_roots(block.model_dump(include=set(block.templatable_fields())))


def _login_block_parameter_keys(workflow: Workflow) -> set[str]:
    return {
        key
        for block in get_all_blocks(workflow.workflow_definition.blocks)
        if isinstance(block, LoginBlock)
        for key in _referenced_parameter_keys(block)
    }


def run_account_parameters(workflow: Workflow) -> list[PARAMETER_TYPE]:
    """Credential-bearing parameters that decide which account a run acts as, in definition order. A parameter
    that only HttpRequestBlock blocks reference is left out, since it authenticates an API call, not the browser."""
    candidates = {
        parameter.key: parameter
        for parameter in workflow.workflow_definition.parameters
        if _is_account_parameter(parameter)
    }
    if not candidates:
        return []

    blocks = get_all_blocks(workflow.workflow_definition.blocks)
    http_referenced: set[str] = set()
    browser_referenced: set[str] = set()
    for block in blocks:
        (http_referenced if isinstance(block, HttpRequestBlock) else browser_referenced).update(
            _referenced_parameter_keys(block)
        )
    counted = [
        parameter for key, parameter in candidates.items() if key not in http_referenced or key in browser_referenced
    ]
    # A credential parameter whose credential_id names a workflow input reads its account from that input,
    # so the input is the same account and is not counted again.
    sources = {parameter.credential_id for parameter in counted if isinstance(parameter, CredentialParameter)}
    return [
        parameter
        for parameter in counted
        if not (isinstance(parameter, WorkflowParameter) and parameter.key in sources)
    ]


def _account_source_keys(parameter: PARAMETER_TYPE, parameter_keys: set[str]) -> set[str]:
    """The workflow parameters whose run values pick this parameter's account; empty when the account is fixed."""
    if isinstance(parameter, WorkflowParameter):
        return {parameter.key}
    if isinstance(parameter, CredentialParameter):
        fields: list[str | None] = [parameter.credential_id]
    elif isinstance(parameter, OnePasswordCredentialParameter):
        fields = [parameter.vault_id, parameter.item_id]
    elif isinstance(parameter, BitwardenLoginCredentialParameter):
        fields = [parameter.bitwarden_collection_id, parameter.bitwarden_item_id]
    elif isinstance(parameter, AzureVaultCredentialParameter):
        fields = [parameter.vault_name, parameter.username_key]
    else:
        return set()
    keys: set[str] = set()
    for field in fields:
        if field:
            keys |= ({field} & parameter_keys) | template_roots(field)
    return keys


def workflow_serves_several_accounts(workflow: Workflow) -> bool:
    """Whether different runs can act as different accounts: a credential pool or fallback list, or an account read
    from run values."""
    parameter_keys = {parameter.key for parameter in workflow.workflow_definition.parameters}
    return any(
        (
            isinstance(parameter, CredentialParameter)
            and bool(parameter.credential_ids or parameter.fallback_credential_ids)
        )
        or bool(_account_source_keys(parameter, parameter_keys))
        for parameter in run_account_parameters(workflow)
    )


def _render_vault_field(field: str | None, values: Mapping[str, Any], *, required: bool = True) -> str:
    if not field:
        if required:
            raise ValueError("Vault credential field is empty")
        return ""
    value = values.get(field)
    if value is None:
        try:
            template = validate_renderable_identity_template_source(field)
            known = {key for key, known_value in values.items() if known_value is not None}
            if meta.find_undeclared_variables(template) - known:
                raise ValueError("Vault credential field uses a value that is unknown before the run starts")
            value = render_bounded_identity_template(field, values)
        except WorkflowDefinitionLimitError as exc:
            # The reuse caller re-raises this subclass, which would fail the run instead of using a fresh browser.
            raise ValueError(str(exc)) from exc
    if not isinstance(value, str) or (required and not value):
        raise ValueError("Vault credential field did not render to an identifier")
    return value


def _vault_identity(*fields: str) -> str:
    return "/".join(quote(field, safe="") for field in fields)


def _resolve_account_binding(
    parameter: PARAMETER_TYPE,
    values: Mapping[str, Any],
    selected_credential_id: str | None,
    runtime_only_keys: set[str],
) -> RunAccountBinding | None:
    if isinstance(parameter, CredentialParameter):
        pooled = bool(parameter.credential_ids)
        if selected_credential_id is None:
            if pooled:
                raise ValueError(f"Credential pool {parameter.key!r} has no selection for this run")
            if parameter.credential_id in runtime_only_keys and parameter.credential_id not in values:
                raise ValueError(f"Credential parameter {parameter.key!r} is only known once the run executes")
        try:
            credential_id = resolve_credential_parameter_binding(parameter, values, selected_credential_id)
        except InvalidCredentialId as exc:
            raise ValueError(f"Credential parameter {parameter.key!r} is not a credential id") from exc
        return RunAccountBinding(parameter.key, "cred", credential_id, pooled)
    if isinstance(parameter, WorkflowParameter):
        value = values.get(parameter.key)
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise ValueError(f"Credential parameter {parameter.key!r} is not a credential id")
        return RunAccountBinding(parameter.key, "cred", value, False)
    if isinstance(parameter, OnePasswordCredentialParameter):
        identity = _vault_identity(
            _render_vault_field(parameter.vault_id, values),
            _render_vault_field(parameter.item_id, values),
        )
        return RunAccountBinding(parameter.key, "op", identity, False)
    if isinstance(parameter, BitwardenLoginCredentialParameter):
        item_id = _render_vault_field(parameter.bitwarden_item_id, values, required=False)
        if not item_id:
            # A URL-only lookup returns whichever vault login matches the domain, so the URL names no account.
            return None
        collection_id = _render_vault_field(parameter.bitwarden_collection_id, values, required=False)
        return RunAccountBinding(parameter.key, "bw", _vault_identity(collection_id, item_id), False)
    if isinstance(parameter, AzureVaultCredentialParameter):
        identity = _vault_identity(
            _render_vault_field(parameter.vault_name, values),
            _render_vault_field(parameter.username_key, values),
        )
        return RunAccountBinding(parameter.key, "az", identity, False)
    return None


def _inputs_as_the_run_reads_them(workflow: Workflow, values: Mapping[str, Any]) -> dict[str, Any]:
    """Run setup has the inputs as they were sent, where an empty JSON field or a switch that is off can look filled.
    Inputs that are already converted stay as they are."""
    read = dict(values)
    for declared in workflow.workflow_definition.parameters:
        if isinstance(declared, WorkflowParameter) and declared.key in values:
            sent = values[declared.key]
            stored = json.dumps(sent) if isinstance(sent, (bool, dict, list)) else sent
            # An already converted JSON text is not valid JSON.
            with suppress(InvalidWorkflowParameter):
                read[declared.key] = declared.workflow_parameter_type.convert_value(stored)
    return read


def _is_azure_login_sent_empty(
    workflow: Workflow, parameter: AzureVaultCredentialParameter, values: Mapping[str, Any]
) -> bool:
    """Whether each of the login's names is exactly one input that was sent empty. A computed name does not count, nor
    does an input that shares its name with a block, because the run can read another value there. Raises ValueError
    if the login then has no user name, or one that cannot be read before the run starts."""
    read = _inputs_as_the_run_reads_them(workflow, values)
    labels = {block.label for block in get_all_blocks(workflow.workflow_definition.blocks)}
    sent_empty = {key for key, value in read.items() if value == "" and key not in labels}
    if is_azure_login_left_empty(parameter, lambda name: name and whole_field_input(name) not in sent_empty):
        return True
    name = parameter.username_key
    try:
        user_name = read[name] if name in read else render_bounded_identity_template(name, read)
    except Exception as exc:
        raise ValueError("Azure login has a user name that cannot be read before the run starts") from exc
    if not user_name:
        raise ValueError("Azure login has no user name in this run")
    return False


def _runtime_only_parameter_keys(workflow: Workflow) -> set[str]:
    return {
        parameter.key
        for parameter in workflow.workflow_definition.parameters
        if isinstance(parameter, (ContextParameter, OutputParameter))
    }


def resolve_run_account_bindings(
    workflow: Workflow,
    parameters: Mapping[str, Any],
    selections: Mapping[str, str],
) -> list[RunAccountBinding]:
    """The accounts a run acts as, one per credential-bearing parameter it resolved. Raises ValueError when one
    is unknown before the run starts: an unselected pool, a block-output credential, or an unrenderable vault field."""
    runtime_only_keys = _runtime_only_parameter_keys(workflow)
    bindings = [
        _resolve_account_binding(parameter, parameters, selections.get(parameter.key), runtime_only_keys)
        for parameter in run_account_parameters(workflow)
        if not (
            isinstance(parameter, AzureVaultCredentialParameter)
            and _is_azure_login_sent_empty(workflow, parameter, parameters)
        )
    ]
    return [binding for binding in bindings if binding is not None]


def resolve_credential_profile_segment(
    workflow: Workflow,
    parameter_values: Mapping[str, Any],
    selections: Mapping[str, str],
) -> str | None:
    """Segment folded into the managed profile key; raises ValueError like resolve_run_account_bindings."""
    pooled_parts, account_parts = resolve_credential_profile_parts(workflow, parameter_values, selections)
    return ",".join([*pooled_parts, *account_parts]) or None


def resolve_credential_profile_parts(
    workflow: Workflow,
    parameter_values: Mapping[str, Any],
    selections: Mapping[str, str],
) -> tuple[list[str], list[str]]:
    """(pool selections raw, in definition order; each non-pool account that differs from the no-input resolution,
    and each Azure login sent empty). Raises ValueError like resolve_run_account_bindings."""
    runtime_only_keys = _runtime_only_parameter_keys(workflow)
    defaults = {
        parameter.key: parameter.default_value
        for parameter in workflow.workflow_definition.parameters
        if isinstance(parameter, WorkflowParameter) and parameter.default_value is not None
    }
    pooled_parts: list[str] = []
    account_bindings: list[RunAccountBinding] = []
    for parameter in run_account_parameters(workflow):
        if isinstance(parameter, AzureVaultCredentialParameter) and _is_azure_login_sent_empty(
            workflow, parameter, parameter_values
        ):
            if workflow.browser_profile_key and not render_browser_profile_key(
                workflow.browser_profile_key, dict(parameter_values)
            ):
                # Run setup refuses an empty profile key, but a run without this login must start.
                raise ValueError("Browser profile key is empty like the Azure login")
            # The workflow's general profile can hold the session of an account that this login once named.
            account_bindings.append(RunAccountBinding(parameter.key, "az", "none", False))
            continue
        binding = _resolve_account_binding(
            parameter, parameter_values, selections.get(parameter.key), runtime_only_keys
        )
        if binding is None:
            continue
        if binding.pooled:
            pooled_parts.append(binding.identity)
            continue
        try:
            default_binding = _resolve_account_binding(parameter, defaults, None, runtime_only_keys)
        except ValueError:
            default_binding = None
        if binding != default_binding:
            account_bindings.append(binding)
    account_parts = [
        f"{quote(binding.parameter_key, safe='')}={binding.namespace}:{_identity_token(binding)}"
        for binding in account_bindings
    ]
    return pooled_parts, account_parts


def render_sequential_key(
    sequential_key: str,
    parameters: dict[str, Any],
    persisted_selections: dict[str, str],
) -> tuple[str, dict[str, Any], list[str]]:
    """Render a configured sequential-key template against one shared parameter context.

    Persisted credential selections form the base context. Run parameters take precedence when
    keys collide. The returned collision list lets callers report ambiguous inputs consistently.
    An empty context leaves the configured key unchanged.
    """
    colliding = sorted(set(parameters) & set(persisted_selections)) if persisted_selections else []
    merged: dict[str, Any] = {**persisted_selections, **parameters} if persisted_selections else dict(parameters)
    if merged:
        rendered = render_bounded_identity_template(sequential_key, merged)
    else:
        validate_renderable_identity_template_source(sequential_key)
        rendered = sequential_key
    return rendered, merged, colliding


def _configured_reuse_key(
    workflow: Workflow,
    parameters: Mapping[str, Any],
    persisted_selections: Mapping[str, str],
) -> tuple[str, str, list[str]] | None:
    """(namespace, rendered value, colliding keys) of the workflow's browser profile key, else its sequential key."""
    if workflow.browser_profile_key:
        rendered_profile_key = render_browser_profile_key(
            workflow.browser_profile_key,
            {**persisted_selections, **parameters},
        )
        if not rendered_profile_key:
            raise EmptyReuseKeyError("Browser profile key rendered to an empty reuse identity")
        return "profile", rendered_profile_key, sorted(set(parameters) & set(persisted_selections))
    if workflow.sequential_key:
        rendered_sequential_key, _, colliding = render_sequential_key(
            workflow.sequential_key,
            dict(parameters),
            dict(persisted_selections),
        )
        if not rendered_sequential_key:
            raise EmptyReuseKeyError("Sequential key rendered to an empty reuse identity")
        return "seq", rendered_sequential_key, colliding
    return None


def resolve_reuse_bound_key(
    workflow: Workflow,
    parameters: Mapping[str, Any],
    persisted_selections: Mapping[str, str],
) -> tuple[str, list[str]]:
    """The run's browser-reuse identity: its accounts whatever block uses them, joined with the rendered browser
    profile key or sequential key when one is set, else that key alone, else ``wf:<wpid>``."""
    bindings = sorted(resolve_run_account_bindings(workflow, parameters, persisted_selections))
    if not bindings:
        configured = _configured_reuse_key(workflow, parameters, persisted_selections)
        if configured is None:
            return (
                _build_reuse_identity("wf", workflow.workflow_permanent_id),
                sorted(set(parameters) & set(persisted_selections)),
            )
        namespace, rendered, colliding = configured
        return _build_reuse_identity(namespace, rendered), colliding

    try:
        configured = _configured_reuse_key(workflow, parameters, persisted_selections)
    except EmptyReuseKeyError:
        # A Login block's account decided the browser before any key did; another account must not merge runs.
        if not _login_block_parameter_keys(workflow) & {binding.parameter_key for binding in bindings}:
            raise
        configured = None
    if configured is None or (len(bindings) == 1 and configured[1] == bindings[0].identity):
        if len(bindings) == 1:
            return _build_reuse_identity(bindings[0].namespace, _identity_token(bindings[0])), []
        return _build_reuse_identity("creds", _composite_account_identity(bindings)), []
    # A counted credential that is not what the browser signs in with must not merge runs the configured key splits.
    namespace, rendered, colliding = configured
    return (
        _build_reuse_identity(
            "creds", f"{_composite_account_identity(bindings)}|{namespace}={quote(rendered, safe='')}"
        ),
        colliding,
    )


def _composite_account_identity(bindings: list[RunAccountBinding]) -> str:
    return "+".join(
        f"{quote(binding.parameter_key, safe='')}="
        + (
            _identity_token(binding)
            if binding.namespace == "cred"
            else quote(f"{binding.namespace}:{binding.identity}", safe="")
        )
        for binding in bindings
    )
