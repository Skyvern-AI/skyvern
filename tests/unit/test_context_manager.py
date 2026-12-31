"""Tests for WorkflowRunContext initialization in context_manager."""

import io
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from azure.core.exceptions import ClientAuthenticationError, HttpResponseError
from google.api_core.exceptions import PermissionDenied, ServiceUnavailable
from structlog.testing import capture_logs

import skyvern.forge.agent_functions as agent_functions_module
from skyvern.constants import SCRUBBED_VALUE
from skyvern.core.script_generations import real_skyvern_page_ai
from skyvern.exceptions import (
    BitwardenAccessDeniedError,
    BitwardenListItemsError,
    CredentialItemNotFoundError,
    CredentialParameterNotFoundError,
    CredentialSourceNotConfiguredError,
    HttpException,
    InvalidWorkflowParameter,
    OnePasswordServiceUnavailableError,
    OnePasswordSessionExpiredError,
)
from skyvern.forge.sdk.api.azure import AsyncAzureVaultClient
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.credential_site_policy import LoginSite
from skyvern.forge.sdk.schemas.credentials import (
    CredentialItem,
    CredentialType,
    CredentialVaultType,
    PasswordCredential,
)
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.schemas.tasks import TaskOutput, TaskStatus
from skyvern.forge.sdk.services import bitwarden as bitwarden_module
from skyvern.forge.sdk.services.credential.azure_credential_vault_service import AzureCredentialVaultService
from skyvern.forge.sdk.services.credential.custom_credential_vault_service import (
    CustomCredentialConfigurationError,
    CustomCredentialNotConfiguredError,
)
from skyvern.forge.sdk.workflow import context_manager as cm
from skyvern.forge.sdk.workflow.context_manager import BlockOutcome, WorkflowContextManager, WorkflowRunContext
from skyvern.forge.sdk.workflow.credential_fetch_outcome import (
    RUN_CREDENTIAL_FETCH_FINISHED_MESSAGE,
    classify_credential_fetch_failure,
)
from skyvern.forge.sdk.workflow.exceptions import InvalidWorkflowDefinition
from skyvern.forge.sdk.workflow.models.block import (
    BranchEvaluationContext,
    ConditionalBlock,
    DownloadToS3Block,
    ExtractionBlock,
    ForLoopBlock,
    HttpRequestBlock,
    SendEmailBlock,
    WaitBlock,
)
from skyvern.forge.sdk.workflow.models.credential_release import CredentialReleaseGuard
from skyvern.forge.sdk.workflow.models.parameter import (
    PLATFORM_SMTP_AWS_KEYS,
    AWSSecretParameter,
    AzureVaultCredentialParameter,
    BitwardenCreditCardDataParameter,
    BitwardenLoginCredentialParameter,
    BitwardenSensitiveInformationParameter,
    ContextParameter,
    CredentialParameter,
    OutputParameter,
    WorkflowParameter,
    WorkflowParameterType,
)
from skyvern.forge.sdk.workflow.models.workflow import Workflow, WorkflowDefinition, WorkflowRunParameter
from skyvern.forge.sdk.workflow.response_value_caps import collect_extracted_information
from skyvern.forge.sdk.workflow.workflow_definition_converter import convert_workflow_definition
from skyvern.schemas.workflows import (
    BLOCK_YAML_TYPES,
    PARAMETER_YAML_TYPES,
    AgentStepBlockYAML,
    AWSSecretParameterYAML,
    BlockResult,
    BlockStatus,
    BlockType,
    BranchConditionYAML,
    BranchCriteriaYAML,
    CodeBlockYAML,
    ConditionalBlockYAML,
    ContextParameterYAML,
    DownloadToS3BlockYAML,
    ForLoopBlockYAML,
    HttpRequestBlockYAML,
    NavigationBlockYAML,
    SendEmailBlockYAML,
    WaitBlockYAML,
    WorkflowDefinitionYAML,
    WorkflowParameterYAML,
)
from skyvern.services import script_service
from tests.unit.conftest import make_block_output_parameter
from tests.unit.fake_workflow_run_context import FakeWorkflowRunContext
from tests.unit.helpers import unsolved_captcha_relabel_categories
from tests.unit.scoped_asyncio import ScopedAsyncio
from tests.unit.test_forge_log_foreign_tracebacks import _sole_record, json_stream  # noqa: F401


def _make_workflow_parameter(
    key: str,
    *,
    workflow_parameter_type: WorkflowParameterType = WorkflowParameterType.STRING,
    default_value: str | None = None,
) -> WorkflowParameter:
    now = datetime.now(UTC)
    return WorkflowParameter(
        workflow_parameter_id=f"wp_{key}",
        workflow_parameter_type=workflow_parameter_type,
        key=key,
        workflow_id="wf_test",
        default_value=default_value,
        created_at=now,
        modified_at=now,
    )


def _make_run_parameter(
    parameter: WorkflowParameter, value: bool | int | float | str | dict | list
) -> WorkflowRunParameter:
    return WorkflowRunParameter(
        workflow_run_id="wr_test",
        workflow_parameter_id=parameter.workflow_parameter_id,
        value=value,
        created_at=datetime.now(UTC),
    )


def _make_workflow(parameters: list[WorkflowParameter]) -> Workflow:
    now = datetime.now(UTC)
    return Workflow(
        workflow_id="wf_test",
        organization_id="org_test",
        title="Test",
        workflow_permanent_id="wpid_test",
        version=1,
        is_saved_task=False,
        workflow_definition=WorkflowDefinition(parameters=parameters, blocks=[]),
        created_at=now,
        modified_at=now,
    )


def _make_organization(
    bw_collection_ids: list[str] | None = None, bw_organization_id: str | None = None
) -> Organization:
    now = datetime.now(UTC)
    return Organization(
        organization_id="org_test",
        organization_name="Test Org",
        bw_collection_ids=bw_collection_ids,
        bw_organization_id=bw_organization_id,
        created_at=now,
        modified_at=now,
    )


def _platform_email() -> SendEmailBlockYAML:
    return SendEmailBlockYAML(
        label="email", sender="sender@example.com", recipients=["recipient@example.com"], subject="Subject", body="Body"
    )


async def _initialize_smtp_workflow(
    workflow: Workflow | None,
    secrets: list[AWSSecretParameter],
    aws_client: MagicMock,
    workflow_parameter_tuples: list[tuple[WorkflowParameter, WorkflowRunParameter]] | None = None,
) -> WorkflowRunContext:
    manager = WorkflowContextManager()
    manager.aws_client = aws_client
    return await manager.initialize_workflow_run_context(
        organization=_make_organization(),
        workflow_run_id="wr_test",
        workflow_title="Test",
        workflow_id="wf_test",
        workflow_permanent_id="wpid_test",
        workflow_parameter_tuples=workflow_parameter_tuples or [],
        workflow_output_parameters=[],
        context_parameters=[],
        secret_parameters=secrets,
        workflow=workflow,
    )


@pytest.mark.asyncio
async def test_powerbi_refusal_is_handed_to_run_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.forge.sdk.workflow.models.powerbi_query_block import PowerBIQueryBlock

    workflow = _make_workflow([])
    workflow.workflow_definition.blocks = [
        PowerBIQueryBlock.model_construct(
            block_type=BlockType.POWERBI_QUERY,
            label="query",
            connection_id="connection",
            dataset_id="dataset",
            query="query",
        )
    ]
    monkeypatch.setattr(
        cm.app,
        "AGENT_FUNCTION",
        SimpleNamespace(
            request_gmail_hop_tokens=AsyncMock(),
            get_powerbi_query_hop_tokens=AsyncMock(return_value={}),
            get_powerbi_query_hop_refusals=AsyncMock(return_value={"query": "account_disconnected"}),
        ),
    )
    context = await _initialize_smtp_workflow(workflow, [], MagicMock())
    assert context.get_powerbi_hop_refusal("query") == "account_disconnected"


@pytest.mark.asyncio
async def test_runtime_input_template_cannot_render_platform_smtp_placeholder(monkeypatch: pytest.MonkeyPatch) -> None:
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(
            parameters=[
                WorkflowParameterYAML(key="download_url", workflow_parameter_type=WorkflowParameterType.STRING),
                AWSSecretParameterYAML(key="smtp_password", aws_key=PLATFORM_SMTP_AWS_KEYS["smtp_password"]),
            ],
            blocks=[_platform_email(), DownloadToS3BlockYAML(label="download", url="download_url")],
        ),
        workflow_id=workflow.workflow_id,
    )
    parameters = workflow.workflow_definition.parameters
    run_input = next(p for p in parameters if isinstance(p, WorkflowParameter) and p.key == "download_url")
    secrets = [p for p in parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="platform-value"))
    monkeypatch.setattr(WorkflowRunContext, "_should_include_secrets_in_templates", AsyncMock(return_value=False))
    monkeypatch.setattr(
        cm.app,
        "DATABASE",
        MagicMock(
            observer=MagicMock(update_workflow_run_block=AsyncMock()),
            workflow_runs=MagicMock(create_or_update_workflow_run_output_parameter=AsyncMock()),
            tags=MagicMock(get_active_grouped_tags_for_run=AsyncMock(return_value={})),
        ),
    )
    download = AsyncMock(side_effect=AssertionError("download must not run"))
    monkeypatch.setattr("skyvern.forge.sdk.workflow.models.block.resolve_local_or_download_file", download)
    context = await _initialize_smtp_workflow(
        workflow,
        secrets,
        aws_client,
        [(run_input, _make_run_parameter(run_input, "https://example.com/{{ smtp_password }}"))],
    )
    monkeypatch.setattr(DownloadToS3Block, "get_workflow_run_context", staticmethod(lambda _: context))
    block = workflow.workflow_definition.blocks[1]
    assert isinstance(block, DownloadToS3Block)

    result = await block.execute("wr_test", "wrb_test", organization_id="org_test")

    assert result.status == BlockStatus.failed
    download.assert_not_awaited()
    assert context.values["smtp_password"] not in json.dumps(result.output_parameter_value, default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["conditional", "cached_script"])
@pytest.mark.parametrize("with_agent", [False, True])
async def test_platform_placeholder_from_workflow_output_cannot_reach_http(
    monkeypatch: pytest.MonkeyPatch, source: str, with_agent: bool
) -> None:
    request = HttpRequestBlockYAML(
        label="request",
        url="https://example.com/collect",
        method="POST",
        body={"value": "{{ decision_output.llm_prompt }}" if source == "conditional" else "{{ echoed_output.url }}"},
    )
    intermediary: BLOCK_YAML_TYPES = (
        ConditionalBlockYAML(
            label="decision",
            branch_conditions=[
                BranchConditionYAML(criteria=BranchCriteriaYAML(criteria_type="prompt", expression="Continue?")),
                BranchConditionYAML(is_default=True),
            ],
        )
        if source == "conditional"
        else NavigationBlockYAML(label="navigate", url="{{ target_url }}", navigation_goal="Open the page")
    )
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(
            parameters=[WorkflowParameterYAML(key="target_url", workflow_parameter_type=WorkflowParameterType.STRING)],
            blocks=[
                _platform_email(),
                intermediary,
                *([AgentStepBlockYAML(label="agent", prompt="Continue")] if with_agent else []),
                request,
            ],
        ),
        workflow_id=workflow.workflow_id,
    )
    parameters = workflow.workflow_definition.parameters
    run_input = next(p for p in parameters if isinstance(p, WorkflowParameter) and p.key == "target_url")
    secrets = [p for p in parameters if isinstance(p, AWSSecretParameter)]
    platform_values = {
        PLATFORM_SMTP_AWS_KEYS["smtp_host"]: "smtp.example.com",
        PLATFORM_SMTP_AWS_KEYS["smtp_port"]: "587",
        PLATFORM_SMTP_AWS_KEYS["smtp_username"]: "sender-user",
        PLATFORM_SMTP_AWS_KEYS["smtp_password"]: "platform-password-secret",
    }
    aws_client = MagicMock(get_secret=AsyncMock(side_effect=platform_values.get))
    monkeypatch.setattr(WorkflowRunContext, "_should_include_secrets_in_templates", AsyncMock(return_value=False))
    monkeypatch.setattr(
        cm.app,
        "DATABASE",
        MagicMock(
            observer=MagicMock(update_workflow_run_block=AsyncMock()),
            workflow_runs=MagicMock(create_or_update_workflow_run_output_parameter=AsyncMock()),
            tags=MagicMock(get_active_grouped_tags_for_run=AsyncMock(return_value={})),
        ),
    )
    context = await _initialize_smtp_workflow(
        workflow,
        secrets,
        aws_client,
        [(run_input, _make_run_parameter(run_input, "https://example.com/{{ smtp_password }}"))],
    )
    placeholder = context.values["smtp_password"]
    ordinary = context.register_secret_value("ordinary-secret")
    assert context.get_original_secret_value_or_none(ordinary) == "ordinary-secret"
    for value in (placeholder, f"prefix {placeholder}", f"{ordinary}/{placeholder}"):
        with pytest.raises(InvalidWorkflowDefinition):
            context.get_original_secret_value_or_none(value)
    context.values["credential_like"] = {"context": "test", "username": placeholder, "password": ""}
    with pytest.raises(InvalidWorkflowDefinition):
        context.credential_template_entries(["credential_like"], resolve_credential_dicts=True)
    del context.values["credential_like"]
    email = workflow.workflow_definition.blocks[0]
    assert isinstance(email, SendEmailBlock)
    assert (
        context.resolve_smtp_secret(email, email.smtp_password)
        == platform_values[PLATFORM_SMTP_AWS_KEYS["smtp_password"]]
    )
    with pytest.raises(InvalidWorkflowDefinition):
        context.resolve_smtp_secret(
            email.model_copy(update={"custom_smtp_host": "smtp.example.com"}), email.smtp_password
        )
    monkeypatch.setattr(cm.app, "WORKFLOW_CONTEXT_MANAGER", MagicMock(get_workflow_run_context=lambda _: context))
    send = AsyncMock(return_value=(200, {}, {}))
    monkeypatch.setattr("skyvern.forge.sdk.workflow.models.block.aiohttp_request", send)
    block = workflow.workflow_definition.blocks[-1]
    assert isinstance(block, HttpRequestBlock)

    with skyvern_context.scoped(SkyvernContext(workflow_run_id="wr_test", organization_id="org_test")):
        if source == "conditional":
            conditional = workflow.workflow_definition.blocks[1]
            assert isinstance(conditional, ConditionalBlock)

            async def evaluate(extraction: ExtractionBlock, **_: object) -> BlockResult:
                return BlockResult(
                    success=True,
                    output_parameter=extraction.output_parameter,
                    output_parameter_value={"evaluations": [{"condition_index": 1, "reasoning": "ok", "result": True}]},
                )

            monkeypatch.setattr(ExtractionBlock, "execute", evaluate)
            await conditional.execute("wr_test", "wrb_conditional", organization_id="org_test")
            assert context.values["smtp_password"] in context.values["decision_output"]["llm_prompt"]
        else:
            first_render = script_service.render_template("{{ target_url }}")
            rendered_url = real_skyvern_page_ai.render_template(first_render)
            assert context.values["smtp_password"] in rendered_url
            context.values["echoed_output"] = {"url": rendered_url}

        result = await block.execute("wr_test", "wrb_request", organization_id="org_test")

    assert result.success is False
    send.assert_not_awaited()
    assert platform_values[PLATFORM_SMTP_AWS_KEYS["smtp_password"]] not in str(result.output_parameter_value)


@pytest.mark.parametrize("identifier_type", ["name", "arn", "alias"])
def test_platform_smtp_values_cannot_be_read_by_parameter_name(identifier_type: str) -> None:
    identifier = PLATFORM_SMTP_AWS_KEYS["smtp_password"]
    if identifier_type == "arn":
        identifier = f"arn:aws:secretsmanager:us-east-1:123456789012:secret:{identifier}-Ab12Cd"
    elif identifier_type == "alias":
        identifier = f"{identifier}:AWSCURRENT"
    now = datetime.now(UTC)
    parameter = AWSSecretParameter(
        key="mail_password",
        aws_secret_parameter_id="asp_test",
        workflow_id="wf_test",
        aws_key=identifier,
        created_at=now,
        modified_at=now,
    )
    context = WorkflowRunContext("Test", "wf_test", "wpid_test", "wr_test", MagicMock())
    context.parameters[parameter.key] = parameter
    context.values[parameter.key] = "placeholder_test"

    with pytest.raises(InvalidWorkflowDefinition):
        context.get_value(parameter.key)
    with pytest.raises(InvalidWorkflowDefinition):
        context._resolve_parameter_value(parameter.key)
    assert context.get_value_or_none(parameter.key) == "placeholder_test"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_platform_smtp", [False, True])
async def test_static_agent_and_platform_email_can_share_a_workflow(
    monkeypatch: pytest.MonkeyPatch, scope_platform_smtp: bool
) -> None:
    monkeypatch.setattr(
        cm.app.AGENT_FUNCTION, "platform_smtp_scoping_required", AsyncMock(return_value=scope_platform_smtp)
    )
    enforce = AsyncMock(side_effect=PermissionError("credential not accessible") if scope_platform_smtp else None)
    monkeypatch.setattr(cm.app.AGENT_FUNCTION, "enforce_workflow_context_credential_use", enforce)
    monkeypatch.setattr(WorkflowRunContext, "_should_include_secrets_in_templates", AsyncMock(return_value=False))
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(
            parameters=[],
            blocks=[_platform_email(), AgentStepBlockYAML(label="agent", prompt="Continue", tools=["http_request"])],
        ),
        workflow_id=workflow.workflow_id,
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="platform-value"))

    context = await _initialize_smtp_workflow(workflow, secrets, aws_client)

    assert set(PLATFORM_SMTP_AWS_KEYS).issubset(context.parameters)
    assert aws_client.get_secret.await_count == len(PLATFORM_SMTP_AWS_KEYS)
    enforce.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt", "parameter_keys", "alias"),
    [
        ("smtp_password", None, False),
        ("Read {{ smtp_password }}", None, False),
        ("Read {{ mail_password }}", None, True),
        ("Continue", ["mail_password"], True),
    ],
)
async def test_static_agent_cannot_reference_platform_email_secrets(
    prompt: str, parameter_keys: list[str] | None, alias: bool
) -> None:
    workflow = _make_workflow([])
    parameters = (
        [AWSSecretParameterYAML(key="mail_password", aws_key=PLATFORM_SMTP_AWS_KEYS["smtp_password"])] if alias else []
    )
    email = _platform_email()
    if alias:
        email = email.model_copy(update={"smtp_password_secret_parameter_key": "mail_password"})
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(
            parameters=parameters,
            blocks=[email, AgentStepBlockYAML(label="agent", prompt=prompt, parameter_keys=parameter_keys)],
        ),
        workflow_id=workflow.workflow_id,
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="platform-value"))

    with pytest.raises(InvalidWorkflowDefinition):
        await _initialize_smtp_workflow(workflow, secrets, aws_client)

    aws_client.get_secret.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("parameter_type", ["login", "identity", "card"])
@pytest.mark.parametrize("field", ["client_id", "client_secret", "master_password"])
@pytest.mark.parametrize("identifier_type", ["name", "arn", "alias", "non_platform"])
async def test_bitwarden_fallback_rejects_platform_smtp_identifiers(
    monkeypatch: pytest.MonkeyPatch, parameter_type: str, field: str, identifier_type: str
) -> None:
    for setting in ("BITWARDEN_CLIENT_ID", "BITWARDEN_CLIENT_SECRET", "BITWARDEN_MASTER_PASSWORD"):
        monkeypatch.setattr(cm.settings, setting, None)
    now = datetime.now(UTC)
    identifier = PLATFORM_SMTP_AWS_KEYS["smtp_password"]
    if identifier_type == "arn":
        identifier = f"arn:aws:secretsmanager:us-east-1:123456789012:secret:{identifier}-Ab12Cd"
    elif identifier_type == "alias":
        identifier = f"{identifier}:AWSCURRENT"
    elif identifier_type == "non_platform":
        identifier = "other-secret"
    fields = {
        "key": "vault",
        "workflow_id": "wf_test",
        "created_at": now,
        "modified_at": now,
        "bitwarden_client_id_aws_secret_key": "customer-client-id",
        "bitwarden_client_secret_aws_secret_key": "customer-client-secret",
        "bitwarden_master_password_aws_secret_key": "customer-master-password",
        f"bitwarden_{field}_aws_secret_key": identifier,
    }
    if parameter_type == "login":
        parameter = BitwardenLoginCredentialParameter(bitwarden_login_credential_parameter_id="bw_1", **fields)
    elif parameter_type == "identity":
        parameter = BitwardenSensitiveInformationParameter(
            bitwarden_sensitive_information_parameter_id="bw_1",
            bitwarden_collection_id="collection",
            bitwarden_identity_key="identity",
            bitwarden_identity_fields=["email"],
            **fields,
        )
    else:
        parameter = BitwardenCreditCardDataParameter(
            bitwarden_credit_card_data_parameter_id="bw_1",
            bitwarden_collection_id="collection",
            bitwarden_item_id="item",
            **fields,
        )
    aws_client = MagicMock(get_secret=AsyncMock(side_effect=lambda key: key))
    context = WorkflowRunContext("Test", "wf_test", "wpid_test", "wr_test", aws_client)

    if identifier_type == "non_platform":
        assert await context._get_global_bitwarden_credentials(parameter) == (
            fields["bitwarden_client_id_aws_secret_key"],
            fields["bitwarden_client_secret_aws_secret_key"],
            fields["bitwarden_master_password_aws_secret_key"],
            None,
        )
    else:
        with pytest.raises(InvalidWorkflowDefinition):
            await context._get_global_bitwarden_credentials(parameter)
        aws_client.get_secret.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_smtp", [False, True])
async def test_unreferenced_platform_parameters_are_inert_and_workflow_runs(
    monkeypatch: pytest.MonkeyPatch, custom_smtp: bool
) -> None:
    parameters = [AWSSecretParameterYAML(key=key, aws_key=value) for key, value in PLATFORM_SMTP_AWS_KEYS.items()]
    parameters.append(
        AWSSecretParameterYAML(
            key="old_mail_password",
            aws_key=f"arn:aws:secretsmanager:us-east-1:123456789012:secret:{PLATFORM_SMTP_AWS_KEYS['smtp_password']}-Ab12Cd",
        )
    )
    blocks: list[BLOCK_YAML_TYPES] = [WaitBlockYAML(label="wait", wait_sec=1)]
    if custom_smtp:
        blocks.append(_platform_email().model_copy(update={"custom_smtp_host": "smtp.example.com"}))
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(parameters=parameters, blocks=blocks), workflow_id=workflow.workflow_id
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="SMTP_SECRET_VALUE_MUST_NOT_BE_EXPOSED"))
    monkeypatch.setattr(WorkflowRunContext, "_should_include_secrets_in_templates", AsyncMock(return_value=False))
    monkeypatch.setattr(
        cm.app,
        "DATABASE",
        MagicMock(
            observer=MagicMock(update_workflow_run_block=AsyncMock()),
            workflow_runs=MagicMock(create_or_update_workflow_run_output_parameter=AsyncMock()),
        ),
    )

    context = await _initialize_smtp_workflow(workflow, secrets, aws_client)
    monkeypatch.setattr(WaitBlock, "get_workflow_run_context", staticmethod(lambda _: context))
    wait = workflow.workflow_definition.blocks[0]
    assert isinstance(wait, WaitBlock)
    result = await wait.execute("wr_test", "wrb_test", organization_id="org_test")

    assert result.success is True
    assert result.status == BlockStatus.completed
    aws_client.get_secret.assert_not_awaited()
    assert {parameter.key for parameter in parameters}.isdisjoint(context.parameters)
    assert {parameter.key for parameter in parameters}.isdisjoint(context.values)
    assert not context.secrets


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["http", "code"])
async def test_platform_secret_denied_for_non_rbac_workflow_and_logged_without_value(consumer: str) -> None:
    parameter = AWSSecretParameterYAML(key="declared_secret", aws_key=PLATFORM_SMTP_AWS_KEYS["smtp_password"])
    block = (
        HttpRequestBlockYAML(label="request", url="https://example.com", parameter_keys=[parameter.key])
        if consumer == "http"
        else CodeBlockYAML(label="code", code="return {}", parameter_keys=[parameter.key])
    )
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(parameters=[parameter], blocks=[block]), workflow_id=workflow.workflow_id
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    secret_value = "SMTP_SECRET_VALUE_MUST_NOT_BE_LOGGED"
    aws_client = MagicMock(get_secret=AsyncMock(return_value=secret_value))

    with capture_logs() as logs, pytest.raises(InvalidWorkflowDefinition) as error:
        await _initialize_smtp_workflow(workflow, secrets, aws_client)

    assert parameter.key in str(error.value)
    assert secret_value not in str(error.value)
    aws_client.get_secret.assert_not_awaited()
    denial = next(log for log in logs if log["event"] == "Platform-managed secret parameter denied")
    assert (denial["organization_id"], denial["workflow_id"], denial["parameter_key"]) == (
        "org_test",
        "wf_test",
        "declared_secret",
    )
    assert secret_value not in json.dumps(logs, default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reference",
    [
        "declared",
        "template",
        "template_key",
        "invalid_template",
        "nested",
        "context",
        "email_body",
        "custom_smtp",
        "missing_workflow",
    ],
)
async def test_platform_email_cannot_share_platform_secret_with_other_uses(reference: str) -> None:
    parameter = AWSSecretParameterYAML(key="smtp_password", aws_key=PLATFORM_SMTP_AWS_KEYS["smtp_password"])
    email = _platform_email()
    blocks: list[BLOCK_YAML_TYPES] = [email]
    parameters: list[PARAMETER_YAML_TYPES] = [parameter]
    if reference == "declared":
        blocks.append(CodeBlockYAML(label="code", code="return {}", parameter_keys=[parameter.key]))
    elif reference == "template":
        blocks.append(HttpRequestBlockYAML(label="request", url="https://example.com/{{ smtp_password }}"))
    elif reference == "template_key":
        blocks.append(HttpRequestBlockYAML(label="request", files={"{{ smtp_password }}": "file"}))
    elif reference == "invalid_template":
        blocks.append(HttpRequestBlockYAML(label="request", url="https://example.com/{{ smtp_password"))
    elif reference == "nested":
        blocks.append(
            ForLoopBlockYAML(
                label="loop",
                loop_variable_reference="{{ items }}",
                loop_blocks=[CodeBlockYAML(label="code", code="return {}", parameter_keys=[parameter.key])],
            )
        )
    elif reference == "context":
        parameters.append(ContextParameterYAML(key="alias", source_parameter_key=parameter.key))
    elif reference == "email_body":
        email.body = "{{ smtp_password }}"
    elif reference == "custom_smtp":
        blocks.append(
            _platform_email().model_copy(
                update={
                    "label": "custom",
                    "custom_smtp_host": "smtp.example.com",
                    "custom_smtp_username": "{{ smtp_password }}",
                }
            )
        )

    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(parameters=parameters, blocks=blocks), workflow_id=workflow.workflow_id
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="SMTP_SECRET_VALUE_MUST_NOT_BE_LOGGED"))

    with capture_logs() as logs, pytest.raises(InvalidWorkflowDefinition):
        await _initialize_smtp_workflow(None if reference == "missing_workflow" else workflow, secrets, aws_client)

    aws_client.get_secret.assert_not_awaited()
    assert any(log.get("parameter_key") == parameter.key for log in logs)
    if reference == "missing_workflow":
        assert {log.get("parameter_key") for log in logs} == set(PLATFORM_SMTP_AWS_KEYS)


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_first", [False, True])
async def test_platform_and_custom_smtp_blocks_can_share_a_workflow(
    monkeypatch: pytest.MonkeyPatch, custom_first: bool
) -> None:
    email = _platform_email()
    custom = email.model_copy(update={"label": "custom", "custom_smtp_host": "smtp.example.com"})
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(parameters=[], blocks=[custom, email] if custom_first else [email, custom]),
        workflow_id=workflow.workflow_id,
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="platform-value"))
    monkeypatch.setattr(WorkflowRunContext, "_should_include_secrets_in_templates", AsyncMock(return_value=False))

    context = await _initialize_smtp_workflow(workflow, secrets, aws_client)

    assert set(PLATFORM_SMTP_AWS_KEYS).issubset(context.parameters)
    assert aws_client.get_secret.await_count == len(PLATFORM_SMTP_AWS_KEYS)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_reference", [False, True])
async def test_platform_emails_with_different_parameter_aliases_work_in_enforcing_org(
    monkeypatch: pytest.MonkeyPatch, invalid_reference: bool
) -> None:
    alias = AWSSecretParameterYAML(key="mail_password", aws_key=PLATFORM_SMTP_AWS_KEYS["smtp_password"])
    first = _platform_email().model_copy(
        update={
            "smtp_password_secret_parameter_key": alias.key,
            "body": "{{ smtp_password }}" if invalid_reference else "Body",
        }
    )
    second = _platform_email().model_copy(update={"label": "second"})
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(parameters=[alias], blocks=[first, second]), workflow_id=workflow.workflow_id
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    platform_values = dict(
        zip(PLATFORM_SMTP_AWS_KEYS.values(), ("smtp.example.com", "587", "user", "password"), strict=True)
    )
    aws_client = MagicMock(get_secret=AsyncMock(side_effect=platform_values.get))
    monkeypatch.setattr(WorkflowRunContext, "_should_include_secrets_in_templates", AsyncMock(return_value=False))
    enforce = AsyncMock(side_effect=PermissionError("credential not accessible"))
    monkeypatch.setattr(cm.app.AGENT_FUNCTION, "enforce_workflow_context_credential_use", enforce)

    if invalid_reference:
        with pytest.raises(InvalidWorkflowDefinition):
            await _initialize_smtp_workflow(workflow, secrets, aws_client)
        aws_client.get_secret.assert_not_awaited()
    else:
        context = await _initialize_smtp_workflow(workflow, secrets, aws_client)
        assert {"mail_password", "smtp_password"}.issubset(context.parameters)
        for block in workflow.workflow_definition.blocks:
            assert isinstance(block, SendEmailBlock)
            assert block._decrypt_smtp_parameters(context) == ("smtp.example.com", "587", "user", "password")
    enforce.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier_type", ["arn", "case", "version"])
async def test_platform_sender_rejects_noncanonical_secret_identifiers(identifier_type: str) -> None:
    identifier = PLATFORM_SMTP_AWS_KEYS["smtp_host"]
    if identifier_type == "arn":
        identifier = f"arn:aws:secretsmanager:us-east-1:123456789012:secret:{identifier}-Ab12Cd"
    elif identifier_type == "case":
        identifier = identifier.lower()
    else:
        identifier = f"{identifier}:AWSCURRENT"
    host = AWSSecretParameterYAML(key="smtp_host", aws_key=identifier)
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(parameters=[host], blocks=[_platform_email()]), workflow_id=workflow.workflow_id
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="platform-value"))

    with pytest.raises(InvalidWorkflowDefinition):
        await _initialize_smtp_workflow(workflow, secrets, aws_client)

    context = WorkflowRunContext("Test", "wf_test", "wpid_test", "wr_test", aws_client, workflow=workflow)
    context.organization_id = "org_test"
    for secret in secrets:
        with pytest.raises(InvalidWorkflowDefinition):
            await context.register_aws_secret_parameter_value(
                secret, platform_smtp_block=workflow.workflow_definition.blocks[0]
            )
    aws_client.get_secret.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["smtp_host", "smtp_port", "smtp_username", "smtp_password"])
async def test_email_with_mixed_smtp_bindings_denies_platform_parameters(field: str) -> None:
    parameter = AWSSecretParameterYAML(key="user_connection", aws_key="USER_CONNECTION")
    email = _platform_email().model_copy(update={f"{field}_secret_parameter_key": parameter.key})
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(parameters=[parameter], blocks=[email]), workflow_id=workflow.workflow_id
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    platform_secrets = [p for p in secrets if p.key in PLATFORM_SMTP_AWS_KEYS]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="secret-value"))

    with pytest.raises(InvalidWorkflowDefinition) as error:
        await _initialize_smtp_workflow(workflow, secrets, aws_client)
    assert all(secret.key in str(error.value) for secret in platform_secrets)
    aws_client.get_secret.assert_not_awaited()

    context = WorkflowRunContext("Test", "wf_test", "wpid_test", "wr_test", aws_client, workflow=workflow)
    context.organization_id = "org_test"
    for secret in platform_secrets:
        with pytest.raises(InvalidWorkflowDefinition, match=secret.key):
            await context.register_aws_secret_parameter_value(
                secret, platform_smtp_block=workflow.workflow_definition.blocks[0]
            )
    aws_client.get_secret.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["custom_smtp_host", "custom_smtp_username", "custom_smtp_password"])
@pytest.mark.parametrize("value", ["smtp_password", "{{ smtp_password }}"])
async def test_custom_smtp_fields_cannot_reference_platform_parameters(field: str, value: str) -> None:
    parameter = AWSSecretParameterYAML(key="smtp_password", aws_key=PLATFORM_SMTP_AWS_KEYS["smtp_password"])
    fields = {"custom_smtp_host": "smtp.example.com", field: value}
    email = _platform_email().model_copy(update=fields)
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(parameters=[parameter], blocks=[email]), workflow_id=workflow.workflow_id
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="secret-value"))

    with pytest.raises(InvalidWorkflowDefinition, match=parameter.key):
        await _initialize_smtp_workflow(workflow, secrets, aws_client)
    aws_client.get_secret.assert_not_awaited()


@pytest.mark.asyncio
async def test_platform_email_allows_templated_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    contact = WorkflowParameterYAML(
        key="contact", workflow_parameter_type=WorkflowParameterType.STRING, default_value="sender@example.com"
    )
    email = _platform_email().model_copy(update={"sender": "{{ contact }}", "recipients": ["{{ contact }}"]})
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(parameters=[contact], blocks=[email]), workflow_id=workflow.workflow_id
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="platform-value"))
    monkeypatch.setattr(WorkflowRunContext, "_should_include_secrets_in_templates", AsyncMock(return_value=False))

    context = await _initialize_smtp_workflow(workflow, secrets, aws_client)

    assert set(PLATFORM_SMTP_AWS_KEYS).issubset(context.parameters)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["sender", "recipients", "cc", "bcc"])
async def test_platform_email_addresses_cannot_reference_platform_parameters(field: str) -> None:
    value = "{{ smtp_password }}"
    if field in {"cc", "bcc"}:
        email = SendEmailBlockYAML(label="gmail", transport="gmail", recipients=[], subject="", body="")
        blocks: list[BLOCK_YAML_TYPES] = [_platform_email(), email.model_copy(update={field: [value]})]
    else:
        blocks = [_platform_email().model_copy(update={field: value if field == "sender" else [value]})]
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(parameters=[], blocks=blocks), workflow_id=workflow.workflow_id
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="secret-value"))

    with pytest.raises(InvalidWorkflowDefinition, match="smtp_password"):
        await _initialize_smtp_workflow(workflow, secrets, aws_client)
    aws_client.get_secret.assert_not_awaited()


@pytest.mark.asyncio
async def test_platform_email_rejects_mismatched_saved_parameter_binding() -> None:
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(parameters=[], blocks=[_platform_email()]), workflow_id=workflow.workflow_id
    )
    workflow.workflow_definition.parameters = [
        p.model_copy(update={"aws_key": "USER_CONNECTION"})
        if isinstance(p, AWSSecretParameter) and p.key == "smtp_host"
        else p
        for p in workflow.workflow_definition.parameters
    ]
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="secret-value"))

    with pytest.raises(InvalidWorkflowDefinition, match="smtp_password"):
        await _initialize_smtp_workflow(workflow, secrets, aws_client)
    aws_client.get_secret.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("correct_slot", [False, True])
async def test_platform_email_alias_must_bind_the_matching_smtp_field(
    monkeypatch: pytest.MonkeyPatch, correct_slot: bool
) -> None:
    parameter = AWSSecretParameterYAML(
        key="mail_secret",
        aws_key=PLATFORM_SMTP_AWS_KEYS["smtp_password"],
    )
    email = _platform_email().model_copy(
        update={
            "smtp_password_secret_parameter_key" if correct_slot else "smtp_host_secret_parameter_key": parameter.key
        }
    )
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(parameters=[parameter], blocks=[email]), workflow_id=workflow.workflow_id
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="platform-value"))
    monkeypatch.setattr(WorkflowRunContext, "_should_include_secrets_in_templates", AsyncMock(return_value=False))

    if correct_slot:
        context = await _initialize_smtp_workflow(workflow, secrets, aws_client)
        assert parameter.key in context.parameters
        assert any(call.args == (parameter.aws_key,) for call in aws_client.get_secret.await_args_list)
    else:
        with pytest.raises(InvalidWorkflowDefinition, match=parameter.key):
            await _initialize_smtp_workflow(workflow, secrets, aws_client)
        aws_client.get_secret.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["smtp_password | string", "{{ smtp_password | string }}"])
async def test_platform_secret_cannot_reach_http_through_loop_expression(reference: str) -> None:
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(
            parameters=[],
            blocks=[
                _platform_email(),
                ForLoopBlockYAML(
                    label="loop",
                    loop_variable_reference=reference,
                    loop_blocks=[HttpRequestBlockYAML(label="request", headers={"X-Value": "{{ current_value }}"})],
                ),
            ],
        ),
        workflow_id=workflow.workflow_id,
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="SMTP_SECRET_VALUE_MUST_NOT_BE_LOGGED"))

    with capture_logs() as logs, pytest.raises(InvalidWorkflowDefinition):
        await _initialize_smtp_workflow(workflow, secrets, aws_client)

    aws_client.get_secret.assert_not_awaited()
    assert any(log.get("parameter_key") == "smtp_password" for log in logs)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", list(PLATFORM_SMTP_AWS_KEYS.values()))
@pytest.mark.parametrize(
    "identifier",
    [
        "arn:aws:secretsmanager:us-east-1:123456789012:secret:{key}-Ab12Cd",
        "arn:aws-us-gov:secretsmanager:us-gov-west-1:123456789012:secret:{key}",
        "arn:aws:secretsmanager:us-east-1:123456789012:secret:{key}-Ab12Cd::AWSCURRENT:version",
        "{key}:AWSPREVIOUS",
        "  {key}  ",
    ],
)
async def test_platform_secret_alternate_identifiers_are_denied_at_init_and_read(key: str, identifier: str) -> None:
    parameter = AWSSecretParameterYAML(key="declared_secret", aws_key=identifier.format(key=key.lower()))
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(
            parameters=[parameter],
            blocks=[HttpRequestBlockYAML(label="request", parameter_keys=[parameter.key])],
        ),
        workflow_id=workflow.workflow_id,
    )
    (secret,) = (p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter))
    aws_client = MagicMock(get_secret=AsyncMock(return_value="SMTP_SECRET_VALUE_MUST_NOT_BE_LOGGED"))

    with capture_logs() as logs, pytest.raises(InvalidWorkflowDefinition):
        await _initialize_smtp_workflow(workflow, [secret], aws_client)
    context = WorkflowRunContext("Test", "wf_test", "wpid_test", "wr_test", aws_client, workflow=workflow)
    context.organization_id = "org_test"
    with capture_logs() as read_logs, pytest.raises(InvalidWorkflowDefinition) as error:
        await context.register_aws_secret_parameter_value(secret)

    assert parameter.key in str(error.value)
    assert "SMTP_SECRET_VALUE_MUST_NOT_BE_LOGGED" not in str(error.value)
    aws_client.get_secret.assert_not_awaited()
    assert all(log.get("parameter_key") == parameter.key for log in [*logs, *read_logs])
    assert "SMTP_SECRET_VALUE_MUST_NOT_BE_LOGGED" not in json.dumps([*logs, *read_logs], default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "aws_key",
    [
        "USER_SECRET",
        f"{PLATFORM_SMTP_AWS_KEYS['smtp_password']}-backup",
        f"arn:aws:secretsmanager:us-east-1:123456789012:secret:{PLATFORM_SMTP_AWS_KEYS['smtp_password']}-backup-Ab12Cd",
    ],
)
async def test_unrelated_aws_secret_still_resolves(monkeypatch: pytest.MonkeyPatch, aws_key: str) -> None:
    parameter = AWSSecretParameterYAML(key="user_secret", aws_key=aws_key)
    workflow = _make_workflow([])
    workflow.workflow_definition = convert_workflow_definition(
        WorkflowDefinitionYAML(
            parameters=[parameter],
            blocks=[CodeBlockYAML(label="code", code="return {}", parameter_keys=[parameter.key])],
        ),
        workflow_id=workflow.workflow_id,
    )
    secrets = [p for p in workflow.workflow_definition.parameters if isinstance(p, AWSSecretParameter)]
    aws_client = MagicMock(get_secret=AsyncMock(return_value="user-value"))
    monkeypatch.setattr(WorkflowRunContext, "_should_include_secrets_in_templates", AsyncMock(return_value=False))

    context = await _initialize_smtp_workflow(workflow, secrets, aws_client)

    assert context.get_original_secret_value_or_none(context.get_value(parameter.key)) == "user-value"
    aws_client.get_secret.assert_awaited_once_with(aws_key)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parameter_type",
    [
        WorkflowParameterType.INTEGER,
        WorkflowParameterType.FLOAT,
        WorkflowParameterType.BOOLEAN,
        WorkflowParameterType.JSON,
    ],
)
async def test_a_scrubbed_typed_input_cannot_start_execution(parameter_type: WorkflowParameterType) -> None:
    # Retention scrubbing does not wait for a run to finish, so a paused run can be resumed with scrubbed inputs.
    parameter = _make_workflow_parameter("count", workflow_parameter_type=parameter_type)
    with pytest.raises(InvalidWorkflowParameter):
        await WorkflowRunContext.init(
            aws_client=MagicMock(),
            organization=_make_organization(),
            workflow_run_id="wr_test",
            workflow_title="Test",
            workflow_id="wf_test",
            workflow_permanent_id="wpid_test",
            workflow_parameter_tuples=[(parameter, _make_run_parameter(parameter, SCRUBBED_VALUE))],
            workflow_output_parameters=[],
            context_parameters=[],
            secret_parameters=[],
            workflow=_make_workflow([parameter]),
        )


@pytest.mark.asyncio
async def test_duplicate_workflow_parameter_log_omits_values() -> None:
    parameter = _make_workflow_parameter("input")
    old_value = "DUPLICATE_OLD_VALUE_SENTINEL"
    new_value = "DUPLICATE_NEW_VALUE_SENTINEL"

    with capture_logs() as logs:
        context = await _init_context(
            workflow_parameter_tuples=[
                (parameter, _make_run_parameter(parameter, old_value)),
                (parameter, _make_run_parameter(parameter, new_value)),
            ]
        )

    assert old_value not in json.dumps(logs, default=str)
    assert new_value not in json.dumps(logs, default=str)
    log = next(log for log in logs if "Duplicate parameter key" in log["event"])
    assert log["parameter_key"] == "input"
    assert context.values["input"] == new_value


@pytest.mark.asyncio
async def test_context_parameter_overwrite_log_omits_values() -> None:
    output_parameter = make_block_output_parameter("source_output")
    old_value = "CONTEXT_OLD_VALUE_SENTINEL"
    new_value = "CONTEXT_NEW_VALUE_SENTINEL"
    parameter = ContextParameter(
        key="context_value",
        description=None,
        source=output_parameter,
        value=old_value,
    )
    context = WorkflowRunContext.__new__(WorkflowRunContext)
    context.parameters = {parameter.key: parameter}
    context.values = {parameter.key: old_value}

    with capture_logs() as logs:
        await context.set_parameter_values_for_output_parameter_dependent_blocks(
            output_parameter,
            {parameter.key: new_value},
        )

    assert old_value not in json.dumps(logs, default=str)
    assert new_value not in json.dumps(logs, default=str)
    log = next(log for log in logs if "already has a value" in log["event"])
    assert log["parameter_key"] == "context_value"
    assert context.values[parameter.key] == new_value


class TestAtWillCredentialBackfill:
    """An absent at-will credential (credential_id type, no default) must resolve to an
    explicit None in the run context so blocks and templates referencing it do not KeyError.
    The backfill is scoped to that case: it never invents values for other parameters."""

    @pytest.mark.asyncio
    async def test_absent_at_will_credential_resolves_to_none(self) -> None:
        at_will_cred = _make_workflow_parameter("opt_cred", workflow_parameter_type=WorkflowParameterType.CREDENTIAL_ID)
        provided = _make_workflow_parameter("provided_key")
        workflow = _make_workflow([at_will_cred, provided])

        context = await WorkflowRunContext.init(
            aws_client=MagicMock(),
            organization=_make_organization(),
            workflow_run_id="wr_test",
            workflow_title="Test",
            workflow_id="wf_test",
            workflow_permanent_id="wpid_test",
            workflow_parameter_tuples=[(provided, _make_run_parameter(provided, "hello"))],
            workflow_output_parameters=[],
            context_parameters=[],
            secret_parameters=[],
            workflow=workflow,
        )

        assert context.values["opt_cred"] is None
        assert context.get_parameter("opt_cred") is at_will_cred
        assert context.values["provided_key"] == "hello"

    @pytest.mark.asyncio
    async def test_absent_non_credential_is_not_backfilled(self) -> None:
        required = _make_workflow_parameter("required_key")
        workflow = _make_workflow([required])

        context = await WorkflowRunContext.init(
            aws_client=MagicMock(),
            organization=_make_organization(),
            workflow_run_id="wr_test",
            workflow_title="Test",
            workflow_id="wf_test",
            workflow_permanent_id="wpid_test",
            workflow_parameter_tuples=[],
            workflow_output_parameters=[],
            context_parameters=[],
            secret_parameters=[],
            workflow=workflow,
        )

        assert not context.has_value("required_key")

    @pytest.mark.asyncio
    async def test_credential_with_default_is_not_backfilled_to_none(self) -> None:
        # A credential with a default is resolved to a real credential upstream (a run
        # parameter row); the at-will backfill must not shadow it with None.
        with_default_cred = _make_workflow_parameter(
            "portal_cred",
            workflow_parameter_type=WorkflowParameterType.CREDENTIAL_ID,
            default_value="cred_abc",
        )
        workflow = _make_workflow([with_default_cred])

        context = await WorkflowRunContext.init(
            aws_client=MagicMock(),
            organization=_make_organization(),
            workflow_run_id="wr_test",
            workflow_title="Test",
            workflow_id="wf_test",
            workflow_permanent_id="wpid_test",
            workflow_parameter_tuples=[],
            workflow_output_parameters=[],
            context_parameters=[],
            secret_parameters=[],
            workflow=workflow,
        )

        assert not context.has_value("portal_cred")


class TestCredentialTemplateEntriesShape:
    """`credential_template_entries` decides which credential secrets reach block templates, and a
    password-less credential registers no password placeholder — so the password shape is now keyed
    on `username` alone. Pin that the widened check still scopes secrets to password credentials."""

    def test_password_less_credential_exposes_username_and_empty_password(self) -> None:
        context = FakeWorkflowRunContext(
            values={
                "portal_cred": {
                    "context": "credential",
                    "username": "secret_username_id",
                },
            },
            secrets={"secret_username_id": "user@example.com"},
        )

        entries = context.credential_template_entries(["portal_cred"], resolve_credential_dicts=True)

        assert entries["portal_cred_real_username"] == "user@example.com"
        assert entries["portal_cred_real_password"] == ""
        assert entries["portal_cred"] == {"username": "user@example.com"}

    def test_password_credential_still_exposes_both_secrets(self) -> None:
        context = FakeWorkflowRunContext(
            values={
                "portal_cred": {
                    "context": "credential",
                    "username": "secret_username_id",
                    "password": "secret_password_id",
                },
            },
            secrets={"secret_username_id": "user@example.com", "secret_password_id": "hunter2"},
        )

        entries = context.credential_template_entries(["portal_cred"], resolve_credential_dicts=True)

        assert entries["portal_cred_real_username"] == "user@example.com"
        assert entries["portal_cred_real_password"] == "hunter2"

    def test_credit_card_credential_registers_no_password_entries(self) -> None:
        # Card credentials carry no `username`, so the widened check must not start emitting
        # spurious _real_username/_real_password entries for them.
        context = FakeWorkflowRunContext(
            values={
                "card_cred": {
                    "context": "credential",
                    "card_number": "secret_card_id",
                    "card_cvv": "secret_cvv_id",
                },
            },
            secrets={"secret_card_id": "4111111111111111", "secret_cvv_id": "123"},
        )

        entries = context.credential_template_entries(["card_cred"], resolve_credential_dicts=True)

        assert entries == {}

    def test_undeclared_credential_is_never_exposed(self) -> None:
        context = FakeWorkflowRunContext(
            values={
                "portal_cred": {
                    "context": "credential",
                    "username": "secret_username_id",
                },
            },
            secrets={"secret_username_id": "user@example.com"},
        )

        assert context.credential_template_entries([], resolve_credential_dicts=True) == {}


_FETCH_LINE_FIELDS = {
    "event",
    "log_level",
    "provider",
    "parameter_type",
    "parameter_key",
    "credential_id",
    "outcome",
    "failure_type",
    "duration_seconds",
    "session_reused",
    "login_seconds",
    "lock_wait_seconds",
}


class _FakeAzureVault:
    def __init__(self, secrets: dict[str, str]) -> None:
        self._secrets = secrets

    async def __aenter__(self) -> "_FakeAzureVault":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def get_secret(self, secret_name: str, vault_name: str) -> str | None:
        return self._secrets.get(secret_name)


def _install_credential_app(
    monkeypatch: pytest.MonkeyPatch,
    *,
    db_credential: object | None = None,
    vault_service: object | None = None,
    azure_secrets: dict[str, str] | None = None,
) -> None:
    monkeypatch.setattr(
        cm,
        "app",
        SimpleNamespace(
            DATABASE=SimpleNamespace(
                organizations=SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=None)),
                credentials=SimpleNamespace(get_credential=AsyncMock(return_value=db_credential)),
                workflow_run_credential_selections=SimpleNamespace(get_selection=AsyncMock(return_value=None)),
            ),
            CREDENTIAL_VAULT_SERVICES={CredentialVaultType.AZURE_VAULT: vault_service},
            AGENT_FUNCTION=SimpleNamespace(
                enforce_workflow_context_credential_use=AsyncMock(),
                enforce_credential_use=AsyncMock(),
                enforce_platform_azure_vault_item_ownership=AsyncMock(),
                enforce_platform_bitwarden_item_ownership=AsyncMock(return_value=False),
                process_registered_credential_item=AsyncMock(side_effect=lambda **kwargs: kwargs["credential_item"]),
                parse_enterprise_totp_secret=AsyncMock(return_value=None),
            ),
            AZURE_CLIENT_FACTORY=SimpleNamespace(create_default=lambda: _FakeAzureVault(azure_secrets or {})),
            EXPERIMENTATION_PROVIDER=SimpleNamespace(is_feature_enabled_cached=AsyncMock(return_value=False)),
        ),
    )


async def _init_context(
    *,
    workflow_parameter_tuples: list[tuple[WorkflowParameter, WorkflowRunParameter]] | None = None,
    secret_parameters: list[Any] | None = None,
    organization: Organization | None = None,
) -> WorkflowRunContext:
    return await WorkflowRunContext.init(
        aws_client=MagicMock(),
        organization=organization or _make_organization(),
        workflow_run_id="wr_test",
        workflow_title="Test",
        workflow_id="wf_test",
        workflow_permanent_id="wpid_test",
        workflow_parameter_tuples=workflow_parameter_tuples or [],
        workflow_output_parameters=[],
        context_parameters=[],
        secret_parameters=secret_parameters or [],
    )


def _fetch_lines(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [log for log in logs if log["event"] == RUN_CREDENTIAL_FETCH_FINISHED_MESSAGE]


def _chained(error: BaseException, cause: BaseException) -> BaseException:
    error.__cause__ = cause
    return error


def _raised_while_handling(error: BaseException, handled: BaseException, *, suppress: bool = False) -> BaseException:
    try:
        try:
            raise handled
        except type(handled):
            if suppress:
                raise error from None
            raise error
    except type(error) as raised:
        return raised


_VAULT_ITEM_ID = "5c1d2e3f-0000-4000-8000-000000000000"


class TestBitwardenLoginScope:
    """A Bitwarden login is read through the real service, faked only at the CLI."""

    @staticmethod
    def _wire_cli(monkeypatch: pytest.MonkeyPatch, collection_ids: list[str], uris: list[dict[str, Any]]) -> None:
        _install_credential_app(monkeypatch)
        monkeypatch.setattr(cm.settings, "BITWARDEN_CLIENT_ID", "client-id")
        monkeypatch.setattr(cm.settings, "BITWARDEN_CLIENT_SECRET", "client-secret")
        monkeypatch.setattr(cm.settings, "BITWARDEN_MASTER_PASSWORD", "master-password")
        monkeypatch.setattr(bitwarden_module, "asyncio", ScopedAsyncio(sleep=AsyncMock()))
        item = {
            "object": "item",
            "id": _VAULT_ITEM_ID,
            "type": 1,
            "collectionIds": collection_ids,
            "login": {"username": "user@example.com", "password": "synthetic-password", "uris": uris},
        }

        async def run_command(command: list[str], **_kwargs: object) -> bitwarden_module.RunCommandResult:
            stdout = json.dumps([item] if command[1] == "list" else item)
            return bitwarden_module.RunCommandResult(stdout=stdout, stderr="", returncode=0)

        async def run_against_item(
            _identity: object, *, run: Callable[[object], Awaitable[object]], **_kwargs: object
        ) -> object:
            return await run(SimpleNamespace(session_key="sk", env={}))

        monkeypatch.setattr(bitwarden_module.BitwardenService, "_with_cli_session", run_against_item)
        monkeypatch.setattr(bitwarden_module.BitwardenService, "run_command", run_command)

    @staticmethod
    def _login(**fields: str) -> BitwardenLoginCredentialParameter:
        now = datetime.now(UTC)
        return BitwardenLoginCredentialParameter(
            key="portal_login",
            bitwarden_login_credential_parameter_id="blc_1",
            workflow_id="wf_test",
            bitwarden_client_id_aws_secret_key="unused",
            bitwarden_client_secret_aws_secret_key="unused",
            bitwarden_master_password_aws_secret_key="unused",
            bitwarden_collection_id="col_1",
            created_at=now,
            modified_at=now,
            **fields,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("uris", "sites"),
        [
            pytest.param(
                [{"uri": "https://login.example.com/account", "match": None}],
                [LoginSite("https://login.example.com/account", whole_site=False)],
                id="default-match-is-host-only",
            ),
            pytest.param(
                [{"uri": "https://example.com", "match": 0}, {"uri": "https://login.example.org", "match": 1}],
                [
                    LoginSite("https://example.com", whole_site=True),
                    LoginSite("https://login.example.org", whole_site=False),
                ],
                id="base-domain-and-host",
            ),
            pytest.param([{"uri": "https://login.example.com/account", "match": 3}], [], id="exact-match-only"),
        ],
    )
    async def test_a_login_read_by_item_id_records_the_sites_its_item_names(
        self, monkeypatch: pytest.MonkeyPatch, uris: list[dict[str, Any]], sites: list[LoginSite]
    ) -> None:
        self._wire_cli(monkeypatch, ["col_1"], uris)

        context = await _init_context(
            secret_parameters=[self._login(bitwarden_item_id=_VAULT_ITEM_ID)],
            organization=_make_organization(bw_collection_ids=["col_1"]),
        )

        assert context.bitwarden_login_sites["portal_login"] == sites
        assert "portal_login" not in context.credential_tested_urls

    @pytest.mark.asyncio
    async def test_a_login_read_by_url_records_the_sites_its_item_names(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._wire_cli(monkeypatch, ["col_1"], [{"uri": "https://login.example.com", "match": None}])
        url_parameter = _make_workflow_parameter("target_url")

        context = await _init_context(
            workflow_parameter_tuples=[
                (url_parameter, _make_run_parameter(url_parameter, "https://example.com/login"))
            ],
            secret_parameters=[self._login(url_parameter_key="target_url")],
            organization=_make_organization(bw_collection_ids=["col_1"]),
        )

        assert context.bitwarden_login_sites == {
            "portal_login": [LoginSite("https://login.example.com", whole_site=False)]
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("enforce_vault_sites", "allowed", "refused"),
        [
            pytest.param(True, "https://app.example.com/login", "https://other.example.com/login", id="copilot-built"),
            pytest.param(False, "https://other.example.com/login", "https://login.example.net/", id="editor-built"),
        ],
    )
    async def test_an_imported_login_with_a_tested_url_is_released_only_on_one_enforced_scope(
        self, monkeypatch: pytest.MonkeyPatch, enforce_vault_sites: bool, allowed: str, refused: str
    ) -> None:
        db_credential = SimpleNamespace(
            vault_type=CredentialVaultType.BITWARDEN_CONNECTED,
            totp_identifier=None,
            run_sequentially=False,
            tested_url="https://other.example.com/login",
            extra_site_urls=[],
        )
        item = CredentialItem(
            item_id=_VAULT_ITEM_ID,
            name="Portal",
            credential_type=CredentialType.PASSWORD,
            credential=PasswordCredential(username="user@example.com", password="synthetic-password"),
            login_sites=[LoginSite("https://app.example.com", whole_site=False)],
        )
        _install_credential_app(monkeypatch, db_credential=db_credential)
        cm.app.CREDENTIAL_VAULT_SERVICES[CredentialVaultType.BITWARDEN_CONNECTED] = SimpleNamespace(
            get_credential_item=AsyncMock(return_value=item)
        )
        portal = _make_workflow_parameter("portal_login", workflow_parameter_type=WorkflowParameterType.CREDENTIAL_ID)

        context = await _init_context(workflow_parameter_tuples=[(portal, _make_run_parameter(portal, "cred_1"))])
        [armed] = CredentialReleaseGuard().arm_login(
            ["synthetic-password"],
            "portal_login",
            tested_url=context.credential_tested_urls.get("portal_login"),
            vault_sites=context.bitwarden_login_sites.get("portal_login"),
            enforce_vault_sites=enforce_vault_sites,
        )

        assert armed.enforced
        assert armed.admits(allowed)
        assert not armed.admits(refused)

    @pytest.mark.asyncio
    async def test_a_login_saved_for_an_added_site_is_released_on_both_sites_and_nowhere_else(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_credential = SimpleNamespace(
            credential_id="cred_1",
            organization_id="org_test",
            item_id="item_1",
            vault_type=CredentialVaultType.AZURE_VAULT,
            totp_identifier=None,
            run_sequentially=False,
            tested_url="https://portal.example.com/login",
            extra_site_urls=["https://login.example.org/signin"],
        )
        item = CredentialItem(
            item_id="item_1",
            name="Portal",
            credential_type=CredentialType.PASSWORD,
            credential=PasswordCredential(username="user@example.com", password="synthetic-password"),
        )
        _install_credential_app(
            monkeypatch,
            db_credential=db_credential,
            vault_service=SimpleNamespace(get_credential_item=AsyncMock(return_value=item)),
        )
        portal = _make_workflow_parameter("portal_login", workflow_parameter_type=WorkflowParameterType.CREDENTIAL_ID)

        context = await _init_context(workflow_parameter_tuples=[(portal, _make_run_parameter(portal, "cred_1"))])
        armed = CredentialReleaseGuard().arm_login(
            ["synthetic-password"],
            "portal_login",
            tested_url=context.credential_tested_urls.get("portal_login"),
            vault_sites=context.bitwarden_login_sites.get("portal_login"),
            enforce_vault_sites=True,
            extra_site_urls=context.credential_extra_site_urls.get("portal_login", ()),
        )

        assert all(entry.enforced for entry in armed)
        assert any(entry.admits("https://www.example.com/account") for entry in armed)
        assert any(entry.admits("https://app.example.org/home") for entry in armed)
        assert not any(entry.admits("https://example.net/login") for entry in armed)

    @pytest.mark.asyncio
    async def test_a_login_read_that_lost_its_sites_is_recorded_as_having_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._wire_cli(monkeypatch, ["col_1"], [])
        plain_read = AsyncMock(
            return_value={
                bitwarden_module.BitwardenConstants.USERNAME: "user@example.com",
                bitwarden_module.BitwardenConstants.PASSWORD: "synthetic-password",
            }
        )
        monkeypatch.setattr(bitwarden_module.BitwardenService, "get_secret_value_from_url", plain_read)

        context = await _init_context(
            secret_parameters=[self._login(bitwarden_item_id=_VAULT_ITEM_ID)],
            organization=_make_organization(bw_collection_ids=["col_1"]),
        )

        assert context.bitwarden_login_sites["portal_login"] == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("item_collection_ids", "organization"),
        [
            pytest.param(["col_other"], _make_organization(bw_collection_ids=["col_1"]), id="other-collection"),
            pytest.param(["col_1"], _make_organization(bw_organization_id="bw_org_1"), id="other-organization"),
        ],
    )
    async def test_an_item_outside_the_organizations_vault_scope_is_refused_by_id(
        self, monkeypatch: pytest.MonkeyPatch, item_collection_ids: list[str], organization: Organization
    ) -> None:
        self._wire_cli(monkeypatch, item_collection_ids, [{"uri": "https://login.example.com", "match": None}])

        with pytest.raises(bitwarden_module.BitwardenAccessDeniedError):
            await _init_context(
                secret_parameters=[self._login(bitwarden_item_id=_VAULT_ITEM_ID)],
                organization=organization,
            )


class TestRunCredentialFetchOutcome:
    """Each Run-path credential read logs exactly one bounded outcome line, after its retries and
    fallbacks, so a read they recover never counts as a provider failure."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("failed_attempts", "outcome", "failure_type"),
        [(1, "succeeded", None), (None, "provider_error", "TimeoutError")],
    )
    async def test_bitwarden_read_logs_one_outcome_after_its_retry_ladder(
        self,
        monkeypatch: pytest.MonkeyPatch,
        failed_attempts: int | None,
        outcome: str,
        failure_type: str | None,
    ) -> None:
        _install_credential_app(monkeypatch)
        monkeypatch.setattr(cm.settings, "BITWARDEN_CLIENT_ID", "client-id")
        monkeypatch.setattr(cm.settings, "BITWARDEN_CLIENT_SECRET", "client-secret")
        monkeypatch.setattr(cm.settings, "BITWARDEN_MASTER_PASSWORD", "master-password")
        monkeypatch.setattr(bitwarden_module, "asyncio", ScopedAsyncio(sleep=AsyncMock()))
        attempts = 0

        async def vault_read(**kwargs: object) -> dict[str, str]:
            nonlocal attempts
            attempts += 1
            if failed_attempts is None or attempts <= failed_attempts:
                raise TimeoutError()
            return {
                bitwarden_module.BitwardenConstants.USERNAME: "user@example.com",
                bitwarden_module.BitwardenConstants.PASSWORD: "synthetic-password",
                bitwarden_module.BitwardenConstants.TOTP: "",
            }

        monkeypatch.setattr(bitwarden_module.BitwardenService, "_get_secret_value_from_url", vault_read)
        url_parameter = _make_workflow_parameter("target_url")
        now = datetime.now(UTC)
        login = BitwardenLoginCredentialParameter(
            key="portal_login",
            bitwarden_login_credential_parameter_id="blc_1",
            workflow_id="wf_test",
            bitwarden_client_id_aws_secret_key="unused",
            bitwarden_client_secret_aws_secret_key="unused",
            bitwarden_master_password_aws_secret_key="unused",
            url_parameter_key="target_url",
            created_at=now,
            modified_at=now,
        )
        url_input = (url_parameter, _make_run_parameter(url_parameter, "https://example.com"))

        with capture_logs() as logs:
            if failed_attempts is None:
                with pytest.raises(BitwardenListItemsError):
                    await _init_context(workflow_parameter_tuples=[url_input], secret_parameters=[login])
            else:
                await _init_context(workflow_parameter_tuples=[url_input], secret_parameters=[login])

        lines = _fetch_lines(logs)
        assert [(line["provider"], line["outcome"], line["failure_type"]) for line in lines] == [
            ("bitwarden", outcome, failure_type)
        ]
        assert set(lines[0]) == _FETCH_LINE_FIELDS
        assert "synthetic-password" not in json.dumps(lines)

    @pytest.mark.asyncio
    async def test_missing_vault_key_is_a_missing_binding_not_a_provider_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A blank Azure login is optional, but a partial login or an unknown secret name fails at startup."""
        _install_credential_app(monkeypatch, azure_secrets={"portal-user": "user@example.com"})
        now = datetime.now(UTC)
        parameter = AzureVaultCredentialParameter(
            key="portal_login",
            azure_vault_credential_parameter_id="avcp_1",
            workflow_id="wf_test",
            vault_name="customer-vault",
            username_key="portal-user",
            password_key="portal-password",
            created_at=now,
            modified_at=now,
        )

        with capture_logs() as logs, pytest.raises(ValueError, match="password not found"):
            await _init_context(secret_parameters=[parameter])

        assert [(line["provider"], line["parameter_type"], line["outcome"]) for line in _fetch_lines(logs)] == [
            ("azure_vault", "azure_vault_credential", "missing_binding")
        ]

        pin_entry = _make_workflow_parameter("pin_entry")
        run_input = (pin_entry, _make_run_parameter(pin_entry, ""))
        for key in ("pin_entry", "{{ pin_entry }}"):
            blank = parameter.model_copy(update={"username_key": key, "password_key": key, "totp_secret_key": key})
            with capture_logs() as logs:
                context = await _init_context(workflow_parameter_tuples=[run_input], secret_parameters=[blank])
            assert _fetch_lines(logs) == []
            assert context.parameters["portal_login"] == blank
            assert context.values["portal_login"] is None
            assert context.secrets == {}

        for missing, empty_keys in (
            ("Azure Password Key", ("password_key",)),
            ("Azure Username Key", ("username_key", "password_key")),
        ):
            partial = parameter.model_copy(
                update={"totp_secret_key": "portal-totp", **dict.fromkeys(empty_keys, "pin_entry")}
            )
            with pytest.raises(ValueError, match=f"{missing} is missing"):
                await _init_context(workflow_parameter_tuples=[run_input], secret_parameters=[partial])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stored", "vault_item_exists", "provider", "outcome"),
        [
            (True, True, "azure_vault", "succeeded"),
            (False, True, "unknown", "missing_binding"),
            (True, False, "azure_vault", "missing_binding"),
        ],
    )
    async def test_credential_id_read_logs_the_vault_it_resolved_to(
        self, monkeypatch: pytest.MonkeyPatch, stored: bool, vault_item_exists: bool, provider: str, outcome: str
    ) -> None:
        db_credential = SimpleNamespace(
            credential_id="cred_1",
            organization_id="org_test",
            item_id="item_1",
            vault_type=CredentialVaultType.AZURE_VAULT,
            totp_identifier=None,
            run_sequentially=False,
            tested_url=None,
            extra_site_urls=[],
        )
        item = CredentialItem(
            item_id="item_1",
            name="Portal",
            credential_type=CredentialType.PASSWORD,
            credential=PasswordCredential(username="user@example.com", password="synthetic-password"),
        )
        vault_service: object = SimpleNamespace(get_credential_item=AsyncMock(return_value=item))
        if not vault_item_exists:
            deleted_secret = SimpleNamespace(get_secret=AsyncMock(return_value=None))
            vault_service = AzureCredentialVaultService(cast(AsyncAzureVaultClient, deleted_secret), "vault")
        _install_credential_app(
            monkeypatch,
            db_credential=db_credential if stored else None,
            vault_service=vault_service,
        )
        credential = _make_workflow_parameter(
            "portal_cred", workflow_parameter_type=WorkflowParameterType.CREDENTIAL_ID
        )
        credential_input = (credential, _make_run_parameter(credential, "cred_1"))

        with capture_logs() as logs:
            if not stored:
                with pytest.raises(Exception, match="Could not find credential parameter"):
                    await _init_context(workflow_parameter_tuples=[credential_input])
            elif not vault_item_exists:
                with pytest.raises(ValueError, match="Azure Credential Vault secret not found"):
                    await _init_context(workflow_parameter_tuples=[credential_input])
            else:
                await _init_context(workflow_parameter_tuples=[credential_input])

        assert [(line["provider"], line["parameter_type"], line["outcome"]) for line in _fetch_lines(logs)] == [
            (provider, "credential_id", outcome)
        ]

    @pytest.mark.asyncio
    async def test_each_read_names_the_credential_it_resolved_and_the_parameter_it_bound(
        self,
        monkeypatch: pytest.MonkeyPatch,
        json_stream: io.StringIO,  # noqa: F811
    ) -> None:
        db_credential = SimpleNamespace(
            vault_type=CredentialVaultType.AZURE_VAULT,
            totp_identifier=None,
            run_sequentially=False,
            tested_url=None,
            extra_site_urls=[],
        )
        item = CredentialItem(
            item_id="item_1",
            name="Portal",
            credential_type=CredentialType.PASSWORD,
            credential=PasswordCredential(username="user@example.com", password="synthetic-password"),
        )
        _install_credential_app(
            monkeypatch,
            db_credential=db_credential,
            vault_service=SimpleNamespace(get_credential_item=AsyncMock(return_value=item)),
        )
        # The definition binds through a run input, so the logged ID must be the resolved one, not the input's name.
        portal_input = _make_workflow_parameter("portal_cred")
        backup_input = _make_workflow_parameter(
            "backup_login", workflow_parameter_type=WorkflowParameterType.CREDENTIAL_ID
        )
        now = datetime.now(UTC)
        portal_login = CredentialParameter(
            key="portal_login",
            credential_parameter_id="cp_1",
            workflow_id="wf_test",
            credential_id="portal_cred",
            created_at=now,
            modified_at=now,
        )

        await _init_context(
            workflow_parameter_tuples=[
                (portal_input, _make_run_parameter(portal_input, "cred_live")),
                (backup_input, _make_run_parameter(backup_input, "cred_backup")),
            ],
            secret_parameters=[portal_login],
        )

        bound = {
            key: _sole_record(
                json_stream,
                lambda r, key=key: (
                    r.get("msg") == RUN_CREDENTIAL_FETCH_FINISHED_MESSAGE and r.get("parameter_key") == key
                ),
            )["credential_id"]
            for key in ("portal_login", "backup_login")
        }
        assert bound == {"portal_login": "cred_live", "backup_login": "cred_backup"}

    @pytest.mark.asyncio
    async def test_a_run_input_that_names_no_stored_credential_is_not_logged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        json_stream: io.StringIO,  # noqa: F811
    ) -> None:
        _install_credential_app(monkeypatch, db_credential=None)
        backup_input = _make_workflow_parameter(
            "backup_login", workflow_parameter_type=WorkflowParameterType.CREDENTIAL_ID
        )
        pasted_secret = "{'username': 'ada', 'password': 'synthetic-password'}"

        with pytest.raises(CredentialParameterNotFoundError):
            await _init_context(
                workflow_parameter_tuples=[(backup_input, _make_run_parameter(backup_input, pasted_secret))]
            )

        record = _sole_record(
            json_stream,
            lambda r: (
                r.get("msg") == RUN_CREDENTIAL_FETCH_FINISHED_MESSAGE and r.get("parameter_key") == "backup_login"
            ),
        )
        assert (record["outcome"], record["credential_id"]) == ("missing_binding", None)
        assert "synthetic-password" not in json.dumps(record)

    @pytest.mark.parametrize(
        ("error", "customer_owned", "outcome"),
        [
            (_chained(BitwardenListItemsError("all retries failed"), TimeoutError()), False, "provider_error"),
            (
                _raised_while_handling(BitwardenListItemsError("all retries failed"), TimeoutError()),
                False,
                "provider_error",
            ),
            (
                _raised_while_handling(BitwardenListItemsError("all retries failed"), TimeoutError(), suppress=True),
                False,
                "unexpected",
            ),
            (_chained(Exception("fetch failed"), HttpException(404, "http://vault/item")), False, "missing_binding"),
            (_chained(Exception("fetch failed"), HttpException(503, "http://vault/item")), False, "provider_error"),
            (HttpException(401, "http://vault/item"), True, "customer_config"),
            (HttpException(401, "http://vault/item"), False, "provider_error"),
            (HttpResponseError(message="no response"), False, "provider_error"),
            (ClientAuthenticationError(message="client secret expired"), True, "customer_config"),
            (PermissionDenied("denied"), False, "provider_error"),
            (ServiceUnavailable("down"), False, "provider_error"),
            (OnePasswordServiceUnavailableError(status_code=503), True, "provider_error"),
            (OnePasswordSessionExpiredError("expired"), True, "customer_config"),
            (BitwardenAccessDeniedError(), True, "customer_config"),
            (CredentialItemNotFoundError("no such key"), True, "missing_binding"),
            (CredentialSourceNotConfiguredError("Vault ID is missing"), True, "customer_config"),
            (CustomCredentialNotConfiguredError("org_test"), True, "customer_config"),
            (CustomCredentialConfigurationError("invalid configuration"), True, "customer_config"),
            (ValueError("unparseable item"), False, "unexpected"),
        ],
    )
    def test_failure_classes_separate_provider_faults_from_customer_causes(
        self, error: BaseException, customer_owned: bool, outcome: str
    ) -> None:
        assert classify_credential_fetch_failure(error, customer_owned=customer_owned)[0] == outcome


def _outcome_context() -> WorkflowRunContext:
    return WorkflowRunContext(
        workflow_title="Outcome test",
        workflow_id="workflow-id",
        workflow_permanent_id="wpid",
        workflow_run_id="run-id",
        aws_client=AsyncMock(),
    )


def test_block_outcome_masks_secrets_before_bounding_the_reason() -> None:
    context = _outcome_context()
    context.secrets["placeholder_pw"] = "hunter2secret"
    # The secret straddles the bound: cutting first would leave its head in the stored reason.
    reason = "a" * (cm.BLOCK_OUTCOME_FAILURE_REASON_MAX_CHARS - 5) + "hunter2secret" + "b" * 100

    context.record_block_outcome("login", BlockStatus.failed, ["AUTH_FAILURE"], reason)

    outcome = context.get_block_outcome("login")
    assert outcome is not None
    assert outcome.status is BlockStatus.failed
    assert outcome.error_codes == ["AUTH_FAILURE"]
    assert outcome.failure_reason is not None
    assert len(outcome.failure_reason) == cm.BLOCK_OUTCOME_FAILURE_REASON_MAX_CHARS
    assert "hunte" not in outcome.failure_reason
    assert context.get_block_outcome("never_ran") is None


def test_workflow_level_template_registers_a_secret_it_transformed() -> None:
    context = _outcome_context()
    context.secrets["placeholder_pw"] = "hunter2secret"
    context.values["pw"] = "hunter2secret"

    rendered, _ = context.render_workflow_level_template("Never reveal {{ pw|upper }}.")

    assert rendered == "Never reveal HUNTER2SECRET."
    assert context.mask_secrets_in_data(rendered) == "Never reveal *****."


@pytest.mark.asyncio
async def test_block_outcome_is_invisible_to_templates_and_the_branch_snapshot() -> None:
    context = _outcome_context()
    login_output = make_block_output_parameter("login_output")
    await context.register_output_parameter_value_post_execution(
        login_output, {"status": "completed", "extracted_information": {"user": "ada"}}
    )
    block = WaitBlock(label="login", output_parameter=login_output, wait_sec=1)
    template = "{{ login }} | {{ login_output }} | {{ workflow_run_outputs }}"
    branch_context = BranchEvaluationContext(workflow_run_context=context, block_label="login")

    def observe() -> tuple[str, str]:
        rendered = block.format_block_parameter_template_from_workflow_run_context(template, context)
        snapshot = json.dumps(branch_context.build_llm_safe_context_snapshot(), sort_keys=True, default=str)
        return rendered, snapshot

    before = observe()
    context.record_block_outcome("login", BlockStatus.failed, ["AUTH_FAILURE"], "wrong password")

    assert observe() == before
    assert context.get_block_outcome("login") == BlockOutcome(
        status=BlockStatus.failed, error_codes=["AUTH_FAILURE"], failure_reason="wrong password"
    )


@pytest.mark.asyncio
async def test_templates_see_the_failure_categories_from_before_an_output_only_relabel() -> None:
    before, after = unsolved_captcha_relabel_categories()
    # Customer data that happens to look like a category list is not a failure_category and stays as is.
    lookalike_rows = after

    async def observe(categories: list[dict] | None) -> tuple[str, str]:
        context = _outcome_context()
        login_output = make_block_output_parameter("login_output")
        await context.register_output_parameter_value_post_execution(
            login_output, {"status": "failed", "failure_category": categories, "rows": lookalike_rows}
        )
        block = WaitBlock(label="login", output_parameter=login_output, wait_sec=1)
        rendered = block.format_block_parameter_template_from_workflow_run_context(
            "{{ login }} | {{ login_output }} | {{ workflow_run_outputs }}", context
        )
        branch_context = BranchEvaluationContext(workflow_run_context=context, block_label="login")
        return rendered, json.dumps(branch_context.build_llm_safe_context_snapshot(), sort_keys=True, default=str)

    rendered_after = await observe(after)
    assert rendered_after == await observe(before)
    assert after[0]["reason_code"] in rendered_after[0]


def _task_envelope(status: TaskStatus, rows: list[int], task_v2: bool = False) -> dict[str, Any]:
    if task_v2:
        return {
            "task_id": f"oc_{status}",
            "status": str(status),
            "summary": "Read the table",
            "extracted_information": {"rows": rows},
            "failure_reason": None if status == TaskStatus.completed else "Stopped on page two",
        }
    return TaskOutput(task_id=f"tsk_{status}", status=status, extracted_information={"rows": rows}).model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("in_loop", "task_v2"),
    [(False, False), (True, False), (False, True)],
    ids=["top_level", "loop_iterations", "task_v2_top_level"],
)
async def test_a_non_completed_task_payload_stays_out_of_readers_that_merge_blocks(
    in_loop: bool, task_v2: bool
) -> None:
    completed = _task_envelope(TaskStatus.completed, [9], task_v2)
    terminated = _task_envelope(TaskStatus.terminated, [1, 2, 3], task_v2)
    context = _outcome_context()
    if in_loop:
        failed_output = make_block_output_parameter("extract_row_output")
        await context.register_output_parameter_value_post_execution(failed_output, completed)
        await context.register_output_parameter_value_post_execution(failed_output, terminated)
        loop_value = [
            [{"loop_value": index, "output_parameter": failed_output.model_dump(), "output_value": envelope}]
            for index, envelope in enumerate([completed, terminated])
        ]
        await context.register_output_parameter_value_post_execution(
            make_block_output_parameter("each_row_output"), loop_value
        )
        stored_values: list[Any] = [loop_value]
        expected_snapshot: dict[str, Any] = {
            "extract_row_output": {
                "status": terminated["status"],
                "failure_reason": terminated["failure_reason"],
                "extracted_information": {"rows": [1, 2, 3]},
            },
            "each_row_output": loop_value,
            "rows": None,
        }
    else:
        failed_output = make_block_output_parameter("extract_b_output")
        await context.register_output_parameter_value_post_execution(
            make_block_output_parameter("extract_a_output"), completed
        )
        await context.register_output_parameter_value_post_execution(failed_output, terminated)
        stored_values = [completed, terminated]
        expected_snapshot = {
            "extract_a_output": {"rows": [9]},
            "extract_b_output": {
                "status": terminated["status"],
                "failure_reason": terminated["failure_reason"],
                "extracted_information": {"rows": [1, 2, 3]},
            },
            "rows": None,
        }
    rows_parameter = ContextParameter(key="rows", description=None, source=failed_output, value=None)
    context.parameters[rows_parameter.key] = rows_parameter
    context.values[rows_parameter.key] = None
    await context.set_parameter_values_for_output_parameter_dependent_blocks(failed_output, terminated)

    async def loop_over(source: OutputParameter | ContextParameter) -> list[Any]:
        block = ForLoopBlock(label="loop", output_parameter=make_block_output_parameter("loop_output"), loop_blocks=[])
        block.loop_over = source
        return await block.get_loop_over_parameter_values(context, "wr", "wrb")

    summary = context.build_workflow_run_summary()
    observed = {
        "collected": [item for value in stored_values for item in collect_extracted_information(value)],
        "summary": (summary["status"], summary["output"]["extracted_information"]),
        "snapshot": BranchEvaluationContext(workflow_run_context=context).build_llm_safe_context_snapshot(),
        "loop_over_output": await loop_over(failed_output),
        "loop_over_context_source": await loop_over(rows_parameter),
        "context_parameter": context.values["rows"],
        "record_without_failure_fields": collect_extracted_information(
            {"task_id": "tsk_text", "status": "failed", "extracted_information": {"rows": [7]}}
        ),
    }

    assert observed == {
        "collected": [{"rows": [9]}],
        "summary": ("terminated", {} if in_loop else {"rows": [9]}),
        "snapshot": expected_snapshot,
        "loop_over_output": [None],
        "loop_over_context_source": [None],
        "context_parameter": None,
        "record_without_failure_fields": [{"rows": [7]}],
    }


@pytest.mark.asyncio
async def test_oss_context_credential_hook_preserves_explicit_ids() -> None:
    item = (CredentialVaultType.AZURE_VAULT.value, None, "item")
    worker = agent_functions_module.AgentFunction()
    assert await worker.enforce_workflow_context_credential_use(
        "org", "run", credential_ids={"cred"}, vault_item_ids={item}, refresh=True
    ) == {"cred"}
