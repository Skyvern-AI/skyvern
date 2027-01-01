from datetime import UTC, datetime
from typing import Any, cast

import structlog

from skyvern.config import settings
from skyvern.constants import DEFAULT_LOGIN_PROMPT
from skyvern.forge.sdk.db.enums import TaskType
from skyvern.forge.sdk.db.id import (
    generate_aws_secret_parameter_id,
    generate_azure_vault_credential_parameter_id,
    generate_bitwarden_credit_card_data_parameter_id,
    generate_bitwarden_login_credential_parameter_id,
    generate_bitwarden_sensitive_information_parameter_id,
    generate_credential_parameter_id,
    generate_onepassword_credential_parameter_id,
    generate_output_parameter_id,
    generate_workflow_parameter_id,
)
from skyvern.forge.sdk.workflow.code_block_steps import derive_code_block_steps
from skyvern.forge.sdk.workflow.exceptions import (
    ContextParameterSourceNotDefined,
    InvalidWaitBlockTime,
    InvalidWorkflowDefinition,
    WorkflowDefinitionHasDuplicateBlockLabels,
    WorkflowDefinitionHasDuplicateParameterKeys,
    WorkflowDefinitionHasReservedParameterKeys,
    WorkflowDefinitionHasUndefinedParameters,
    WorkflowParameterMissingRequiredValue,
)
from skyvern.forge.sdk.workflow.models.block import (
    ActionBlock,
    AgentStepBlock,
    BlockTypeVar,
    BranchCondition,
    CodeBlock,
    CodeBlockStep,
    ComputerUseBlock,
    ConditionalBlock,
    DownloadToS3Block,
    ExtractionBlock,
    FileDownloadBlock,
    FileParserBlock,
    FileUploadBlock,
    ForLoopBlock,
    HttpRequestBlock,
    HumanInteractionBlock,
    JinjaBranchCriteria,
    LoginBlock,
    NavigationBlock,
    PDFParserBlock,
    PrintPageBlock,
    PromptBranchCriteria,
    SendEmailBlock,
    TaskBlock,
    TaskV2Block,
    TextPromptBlock,
    UploadToS3Block,
    UrlBlock,
    ValidationBlock,
    WaitBlock,
    WhileLoopBlock,
    WorkflowTriggerBlock,
)
from skyvern.forge.sdk.workflow.models.data_export_block import DataExportBlock
from skyvern.forge.sdk.workflow.models.email_inbox_block import EmailInboxBlock
from skyvern.forge.sdk.workflow.models.google_sheets_blocks import (
    GoogleSheetsReadBlock,
    GoogleSheetsWriteBlock,
)
from skyvern.forge.sdk.workflow.models.integration_action_block import IntegrationActionBlock
from skyvern.forge.sdk.workflow.models.parameter import (
    PARAMETER_TYPE,
    PLATFORM_SMTP_AWS_KEYS,
    RESERVED_PARAMETER_KEYS,
    UNUSED_CUSTOM_SMTP_PLACEHOLDER_AWS_KEY,
    AWSSecretParameter,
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
)
from skyvern.forge.sdk.workflow.models.pdf_fill_block import PdfFillBlock
from skyvern.forge.sdk.workflow.models.powerbi_query_block import PowerBIQueryBlock
from skyvern.forge.sdk.workflow.models.split_pdf_block import SplitPdfBlock
from skyvern.forge.sdk.workflow.models.terminate_block import TerminateBlock
from skyvern.forge.sdk.workflow.models.web_search_block import WebSearchBlock
from skyvern.forge.sdk.workflow.models.workflow import (
    WorkflowDefinition,
)
from skyvern.schemas.emails import EmailTransport
from skyvern.schemas.workflows import (
    BLOCK_IMAGE_FIELDS,
    BLOCK_YAML_TYPES,
    BlockType,
    ForLoopBlockYAML,
    SendEmailBlockYAML,
    WhileLoopBlockYAML,
    WorkflowDefinitionYAML,
    WorkflowParameterYAML,
)

LOG = structlog.get_logger()


def _workflow_parameter_sensitivity(
    parameter: WorkflowParameterYAML, previous: dict[str, WorkflowParameterSensitivity]
) -> WorkflowParameterSensitivity:
    if parameter.workflow_parameter_type.is_credential_type():
        return WorkflowParameterSensitivity.PERMISSIVE
    sensitivity = parameter.sensitivity or previous.get(parameter.key, WorkflowParameterSensitivity.PERMISSIVE)
    # An input saved without a level keeps its previous one, so a type change can carry secret onto a non-string.
    if (
        sensitivity == WorkflowParameterSensitivity.SECRET
        and parameter.workflow_parameter_type != WorkflowParameterType.STRING
    ):
        raise InvalidWorkflowDefinition(
            message=f"Input '{parameter.key}' is marked secret, which only applies to string inputs. "
            "Set its sensitivity to 'permissive' or 'redacted' when changing its type."
        )
    return sensitivity


def convert_workflow_definition(
    workflow_definition_yaml: WorkflowDefinitionYAML,
    workflow_id: str,
    previous_definition: WorkflowDefinition | None = None,
) -> WorkflowDefinition:
    # Create parameters from the request
    parameters: dict[str, PARAMETER_TYPE] = {}
    previous_sensitivity = {
        parameter.key: parameter.sensitivity
        for parameter in (previous_definition.parameters if previous_definition else [])
        if isinstance(parameter, WorkflowParameter)
    }
    duplicate_parameter_keys = set()

    # Check if user's trying to manually create an output parameter
    if any(parameter.parameter_type == ParameterType.OUTPUT for parameter in workflow_definition_yaml.parameters):
        raise InvalidWorkflowDefinition(message="Cannot manually create output parameters")

    # Collect all block labels recursively (including nested loop blocks) and check for duplicates
    all_block_labels = _collect_all_block_labels(workflow_definition_yaml.blocks)
    label_counts: dict[str, int] = {}
    for label in all_block_labels:
        label_counts[label] = label_counts.get(label, 0) + 1
    duplicate_labels = {label for label, count in label_counts.items() if count > 1}
    if duplicate_labels:
        raise WorkflowDefinitionHasDuplicateBlockLabels(duplicate_labels)

    # Check if any parameter keys collide with automatically created output parameter keys
    output_parameter_keys = [f"{label}_output" for label in all_block_labels]
    parameter_keys = [parameter.key for parameter in workflow_definition_yaml.parameters]
    if any(key in output_parameter_keys for key in parameter_keys):
        raise WorkflowDefinitionHasReservedParameterKeys(
            reserved_keys=output_parameter_keys, parameter_keys=parameter_keys
        )

    if any(key in RESERVED_PARAMETER_KEYS for key in parameter_keys):
        raise WorkflowDefinitionHasReservedParameterKeys(
            reserved_keys=RESERVED_PARAMETER_KEYS,
            parameter_keys=parameter_keys,
        )

    # Create output parameters for all blocks
    block_output_parameters = _create_all_output_parameters_for_workflow(
        workflow_id=workflow_id,
        block_yamls=workflow_definition_yaml.blocks,
    )
    for block_output_parameter in block_output_parameters.values():
        parameters[block_output_parameter.key] = block_output_parameter

    # We're going to process context parameters after other parameters since they depend on the other parameters
    context_parameter_yamls = []

    send_email_blocks = _collect_send_email_blocks(workflow_definition_yaml.blocks)
    sends_only_via_connected_email = bool(send_email_blocks) and all(
        block_yaml.transport in (EmailTransport.GMAIL, EmailTransport.OUTLOOK) for block_yaml in send_email_blocks
    )

    for parameter in workflow_definition_yaml.parameters:
        if parameter.key in parameters:
            LOG.error(f"Duplicate parameter key {parameter.key}")
            duplicate_parameter_keys.add(parameter.key)
            continue
        now = datetime.now(UTC)
        # A workflow that sends only through connected email accounts uses no platform SMTP secrets.
        if (
            sends_only_via_connected_email
            and parameter.parameter_type == ParameterType.AWS_SECRET
            and parameter.aws_key in PLATFORM_SMTP_AWS_KEYS.values()
        ):
            continue
        if parameter.parameter_type == ParameterType.AWS_SECRET:
            parameters[parameter.key] = AWSSecretParameter(
                aws_secret_parameter_id=generate_aws_secret_parameter_id(),
                workflow_id=workflow_id,
                aws_key=parameter.aws_key,
                key=parameter.key,
                description=parameter.description,
                created_at=now,
                modified_at=now,
            )
        elif parameter.parameter_type == ParameterType.CREDENTIAL:
            parameters[parameter.key] = CredentialParameter(
                credential_parameter_id=generate_credential_parameter_id(),
                workflow_id=workflow_id,
                key=parameter.key,
                description=parameter.description,
                credential_id=parameter.credential_id,
                credential_ids=parameter.credential_ids,
                selection_strategy=parameter.selection_strategy,
                fallback_credential_ids=parameter.fallback_credential_ids,
                fallback_trigger=parameter.fallback_trigger,
                created_at=now,
                modified_at=now,
            )
        elif parameter.parameter_type == ParameterType.ONEPASSWORD:
            parameters[parameter.key] = OnePasswordCredentialParameter(
                onepassword_credential_parameter_id=generate_onepassword_credential_parameter_id(),
                workflow_id=workflow_id,
                key=parameter.key,
                description=parameter.description,
                vault_id=parameter.vault_id,
                item_id=parameter.item_id,
                totp_field_name=parameter.totp_field_name,
                totp_identifier=parameter.totp_identifier,
                created_at=now,
                modified_at=now,
            )
        elif parameter.parameter_type == ParameterType.AZURE_VAULT_CREDENTIAL:
            parameters[parameter.key] = AzureVaultCredentialParameter(
                azure_vault_credential_parameter_id=generate_azure_vault_credential_parameter_id(),
                workflow_id=workflow_id,
                key=parameter.key,
                description=parameter.description,
                vault_name=parameter.vault_name,
                username_key=parameter.username_key,
                password_key=parameter.password_key,
                totp_secret_key=parameter.totp_secret_key,
                created_at=now,
                modified_at=now,
            )
        elif parameter.parameter_type == ParameterType.BITWARDEN_LOGIN_CREDENTIAL:
            if not parameter.bitwarden_collection_id and not parameter.bitwarden_item_id:
                raise WorkflowParameterMissingRequiredValue(
                    workflow_parameter_type=ParameterType.BITWARDEN_LOGIN_CREDENTIAL,
                    workflow_parameter_key=parameter.key,
                    required_value="bitwarden_collection_id or bitwarden_item_id",
                )
            if (
                parameter.bitwarden_collection_id
                and not parameter.bitwarden_item_id
                and not parameter.url_parameter_key
            ):
                raise WorkflowParameterMissingRequiredValue(
                    workflow_parameter_type=ParameterType.BITWARDEN_LOGIN_CREDENTIAL,
                    workflow_parameter_key=parameter.key,
                    required_value="url_parameter_key",
                )
            parameters[parameter.key] = BitwardenLoginCredentialParameter(
                bitwarden_login_credential_parameter_id=generate_bitwarden_login_credential_parameter_id(),
                workflow_id=workflow_id,
                bitwarden_client_id_aws_secret_key=parameter.bitwarden_client_id_aws_secret_key,
                bitwarden_client_secret_aws_secret_key=parameter.bitwarden_client_secret_aws_secret_key,
                bitwarden_master_password_aws_secret_key=parameter.bitwarden_master_password_aws_secret_key,
                url_parameter_key=parameter.url_parameter_key,
                key=parameter.key,
                description=parameter.description,
                bitwarden_collection_id=parameter.bitwarden_collection_id,
                bitwarden_item_id=parameter.bitwarden_item_id,
                totp_identifier=parameter.totp_identifier,
                created_at=now,
                modified_at=now,
            )
        elif parameter.parameter_type == ParameterType.BITWARDEN_SENSITIVE_INFORMATION:
            parameters[parameter.key] = BitwardenSensitiveInformationParameter(
                bitwarden_sensitive_information_parameter_id=generate_bitwarden_sensitive_information_parameter_id(),
                workflow_id=workflow_id,
                bitwarden_client_id_aws_secret_key=parameter.bitwarden_client_id_aws_secret_key,
                bitwarden_client_secret_aws_secret_key=parameter.bitwarden_client_secret_aws_secret_key,
                bitwarden_master_password_aws_secret_key=parameter.bitwarden_master_password_aws_secret_key,
                # TODO: remove "# type: ignore" after ensuring bitwarden_collection_id is always set
                bitwarden_collection_id=parameter.bitwarden_collection_id,  # type: ignore
                bitwarden_identity_key=parameter.bitwarden_identity_key,
                bitwarden_identity_fields=parameter.bitwarden_identity_fields,
                key=parameter.key,
                description=parameter.description,
                created_at=now,
                modified_at=now,
            )
        elif parameter.parameter_type == ParameterType.BITWARDEN_CREDIT_CARD_DATA:
            parameters[parameter.key] = BitwardenCreditCardDataParameter(
                bitwarden_credit_card_data_parameter_id=generate_bitwarden_credit_card_data_parameter_id(),
                workflow_id=workflow_id,
                bitwarden_client_id_aws_secret_key=parameter.bitwarden_client_id_aws_secret_key,
                bitwarden_client_secret_aws_secret_key=parameter.bitwarden_client_secret_aws_secret_key,
                bitwarden_master_password_aws_secret_key=parameter.bitwarden_master_password_aws_secret_key,
                # TODO: remove "# type: ignore" after ensuring bitwarden_collection_id is always set
                bitwarden_collection_id=parameter.bitwarden_collection_id,  # type: ignore
                bitwarden_item_id=parameter.bitwarden_item_id,  # type: ignore
                key=parameter.key,
                description=parameter.description,
                created_at=now,
                modified_at=now,
            )
        elif parameter.parameter_type == ParameterType.WORKFLOW:
            default_value = parameter.workflow_parameter_type.convert_default_value(parameter.default_value)
            parameters[parameter.key] = WorkflowParameter(
                workflow_parameter_id=generate_workflow_parameter_id(),
                workflow_parameter_type=parameter.workflow_parameter_type,
                workflow_id=workflow_id,
                key=parameter.key,
                default_value=default_value,
                sensitivity=_workflow_parameter_sensitivity(parameter, previous_sensitivity),
                description=parameter.description,
                created_at=now,
                modified_at=now,
            )
        elif parameter.parameter_type == ParameterType.OUTPUT:
            parameters[parameter.key] = OutputParameter(
                output_parameter_id=generate_output_parameter_id(),
                workflow_id=workflow_id,
                key=parameter.key,
                description=parameter.description,
                created_at=now,
                modified_at=now,
            )
        elif parameter.parameter_type == ParameterType.CONTEXT:
            context_parameter_yamls.append(parameter)
        else:
            LOG.error(f"Invalid parameter type {parameter.parameter_type}")

    # Now we can process the context parameters since all other parameters have been created
    for context_parameter in context_parameter_yamls:
        if context_parameter.source_parameter_key not in parameters:
            raise ContextParameterSourceNotDefined(
                context_parameter_key=context_parameter.key,
                source_key=context_parameter.source_parameter_key,
            )

        if context_parameter.key in parameters:
            LOG.error(f"Duplicate parameter key {context_parameter.key}")
            duplicate_parameter_keys.add(context_parameter.key)
            continue

        # We're only adding the context parameter to the parameters dict, we're not creating it in the database
        # It'll only be stored in the `workflow.workflow_definition`
        # todo (kerem): should we have a database table for context parameters?
        parameters[context_parameter.key] = ContextParameter(
            key=context_parameter.key,
            description=context_parameter.description,
            source=parameters[context_parameter.source_parameter_key],
            # Context parameters don't have a default value, the value always depends on the source parameter
            value=None,
        )

    if duplicate_parameter_keys:
        raise WorkflowDefinitionHasDuplicateParameterKeys(duplicate_keys=duplicate_parameter_keys)

    # Validate that all blocks reference defined parameters
    undefined_parameters = _collect_undefined_parameters(workflow_definition_yaml.blocks, parameters)
    if undefined_parameters:
        raise WorkflowDefinitionHasUndefinedParameters(undefined_parameters=undefined_parameters)

    # Create blocks from the request
    block_label_mapping = {}
    blocks: list[BlockTypeVar] = []
    for block_yaml in workflow_definition_yaml.blocks:
        block = block_yaml_to_block(block_yaml, parameters, workflow_id=workflow_id)
        blocks.append(block)
        block_label_mapping[block.label] = block

    # version is populated by the WorkflowDefinitionYAML after-validator; `or 1` only narrows int | None.
    dag_version = workflow_definition_yaml.version or 1

    workflow_definition = WorkflowDefinition(
        parameters=parameters.values(),
        blocks=blocks,
        version=dag_version,
        finally_block_label=workflow_definition_yaml.finally_block_label,
        error_code_mapping=workflow_definition_yaml.error_code_mapping,
        retry_policy=workflow_definition_yaml.retry_policy,
        workflow_system_prompt=workflow_definition_yaml.workflow_system_prompt,
        completion_contract=workflow_definition_yaml.completion_contract,
        **(
            {"browser_settings": workflow_definition_yaml.browser_settings}
            if "browser_settings" in workflow_definition_yaml.model_fields_set
            else {}
        ),
    )

    LOG.info(
        "Created workflow from request",
        parameter_keys=[parameter.key for parameter in parameters.values()],
        block_labels=[block.label for block in blocks],
        workflow_id=workflow_id,
    )

    return workflow_definition


def _collect_all_block_labels(block_yamls: list[BLOCK_YAML_TYPES]) -> list[str]:
    """Recursively collect all block labels including those inside loop blocks."""
    labels = []
    for block_yaml in block_yamls:
        labels.append(block_yaml.label)
        if isinstance(block_yaml, (ForLoopBlockYAML, WhileLoopBlockYAML)) and block_yaml.loop_blocks:
            labels.extend(_collect_all_block_labels(block_yaml.loop_blocks))
    return labels


def _collect_send_email_blocks(block_yamls: list[BLOCK_YAML_TYPES]) -> list[SendEmailBlockYAML]:
    send_email_blocks: list[SendEmailBlockYAML] = []
    for block_yaml in block_yamls:
        if isinstance(block_yaml, SendEmailBlockYAML):
            send_email_blocks.append(block_yaml)
        elif isinstance(block_yaml, (ForLoopBlockYAML, WhileLoopBlockYAML)) and block_yaml.loop_blocks:
            send_email_blocks.extend(_collect_send_email_blocks(block_yaml.loop_blocks))
    return send_email_blocks


def _create_all_output_parameters_for_workflow(
    workflow_id: str, block_yamls: list[BLOCK_YAML_TYPES]
) -> dict[str, OutputParameter]:
    output_parameters = {}
    for block_yaml in block_yamls:
        output_parameter_key = f"{block_yaml.label}_output"
        output_parameter = OutputParameter(
            output_parameter_id=generate_output_parameter_id(),
            key=output_parameter_key,
            description=f"Output parameter for block {block_yaml.label}",
            workflow_id=workflow_id,
            created_at=datetime.utcnow(),
            modified_at=datetime.utcnow(),
        )
        output_parameters[block_yaml.label] = output_parameter
        # Recursively create output parameters for loop blocks
        if isinstance(block_yaml, (ForLoopBlockYAML, WhileLoopBlockYAML)):
            output_parameters.update(
                _create_all_output_parameters_for_workflow(workflow_id=workflow_id, block_yamls=block_yaml.loop_blocks)
            )
    return output_parameters


def _build_block_kwargs(
    block_yaml: BLOCK_YAML_TYPES,
    output_parameter: OutputParameter,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "label": block_yaml.label,
        "next_block_label": block_yaml.next_block_label,
        "output_parameter": output_parameter,
        "continue_on_failure": block_yaml.continue_on_failure,
        "next_loop_on_failure": block_yaml.next_loop_on_failure,
        "model": block_yaml.model,
        "ignore_workflow_system_prompt": block_yaml.ignore_workflow_system_prompt,
    }
    for field in ("notes", "trailing_notes", "description", *BLOCK_IMAGE_FIELDS):
        if field in block_yaml.model_fields_set:
            kwargs[field] = getattr(block_yaml, field)
    return kwargs


def block_yaml_to_block(
    block_yaml: BLOCK_YAML_TYPES,
    parameters: dict[str, PARAMETER_TYPE],
    workflow_id: str = "",
) -> BlockTypeVar:
    output_parameter = cast(OutputParameter, parameters[f"{block_yaml.label}_output"])
    base_kwargs = _build_block_kwargs(block_yaml, output_parameter)
    if block_yaml.block_type == BlockType.TASK:
        task_block_parameters = _resolve_block_parameters(block_yaml, parameters)
        return TaskBlock(
            **base_kwargs,
            url=block_yaml.url,
            title=block_yaml.title,
            engine=block_yaml.engine,
            engine_pinned=block_yaml.engine_pinned,
            parameters=task_block_parameters,
            navigation_goal=block_yaml.navigation_goal,
            data_extraction_goal=block_yaml.data_extraction_goal,
            data_schema=block_yaml.data_schema,
            error_code_mapping=block_yaml.error_code_mapping,
            max_steps_per_run=block_yaml.max_steps_per_run,
            max_retries=block_yaml.max_retries,
            complete_on_download=block_yaml.complete_on_download,
            download_suffix=block_yaml.download_suffix,
            totp_verification_url=block_yaml.totp_verification_url,
            totp_identifier=block_yaml.totp_identifier,
            disable_cache=block_yaml.disable_cache,
            complete_criterion=block_yaml.complete_criterion,
            terminate_criterion=block_yaml.terminate_criterion,
            complete_verification=block_yaml.complete_verification,
            include_action_history_in_verification=block_yaml.include_action_history_in_verification,
        )
    elif block_yaml.block_type == BlockType.FOR_LOOP:
        loop_blocks = [
            block_yaml_to_block(loop_block, parameters, workflow_id=workflow_id)
            for loop_block in block_yaml.loop_blocks
        ]

        loop_over_parameter: Parameter | None = None
        if block_yaml.loop_over_parameter_key:
            loop_over_parameter = parameters.get(block_yaml.loop_over_parameter_key)

        if block_yaml.loop_variable_reference:
            # it's backaward compatible with jinja style parameter and context paramter
            # we trim the format like {{ loop_key }} into loop_key to initialize the context parater,
            # otherwise it might break the context parameter initialization chain, blow up the worklofw parameters
            # TODO: consider remove this if we totally give up context parameter
            trimmed_key = block_yaml.loop_variable_reference.strip(" {}")
            if trimmed_key in parameters:
                loop_over_parameter = parameters[trimmed_key]

        if loop_over_parameter is None and not block_yaml.loop_variable_reference:
            raise InvalidWorkflowDefinition(
                f"For loop block '{block_yaml.label}' requires either loop_over_parameter_key or loop_variable_reference"
            )

        return ForLoopBlock(
            **base_kwargs,
            loop_over=loop_over_parameter,
            loop_variable_reference=block_yaml.loop_variable_reference,
            loop_blocks=loop_blocks,
            complete_if_empty=block_yaml.complete_if_empty,
            data_schema=block_yaml.data_schema,
        )
    elif block_yaml.block_type == BlockType.WHILE_LOOP:
        loop_blocks = [
            block_yaml_to_block(loop_block, parameters, workflow_id=workflow_id)
            for loop_block in block_yaml.loop_blocks
        ]

        condition_yaml = block_yaml.condition
        criteria_type = condition_yaml.criteria_type
        if criteria_type == "prompt":
            condition = PromptBranchCriteria(
                criteria_type=criteria_type,
                expression=condition_yaml.expression,
                description=condition_yaml.description,
            )
        elif criteria_type == "jinja2_template":
            condition = JinjaBranchCriteria(
                criteria_type=criteria_type,
                expression=condition_yaml.expression,
                description=condition_yaml.description,
            )
        else:
            raise InvalidWorkflowDefinition(
                f"While loop block '{block_yaml.label}' has unsupported condition.criteria_type {criteria_type!r}. "
                "Conversion accepts only 'prompt' and 'jinja2_template', so new or unexpected YAML values fail here "
                "instead of being mapped to the wrong criteria type."
            )

        return WhileLoopBlock(
            **base_kwargs,
            loop_blocks=loop_blocks,
            condition=condition,
        )
    elif block_yaml.block_type == BlockType.CONDITIONAL:
        branch_conditions = []
        for branch in block_yaml.branch_conditions:
            branch_criteria = None
            if branch.criteria:
                if branch.criteria.criteria_type == "prompt":
                    branch_criteria = PromptBranchCriteria(
                        criteria_type=branch.criteria.criteria_type,
                        expression=branch.criteria.expression,
                        description=branch.criteria.description,
                    )
                else:
                    branch_criteria = JinjaBranchCriteria(
                        criteria_type=branch.criteria.criteria_type,
                        expression=branch.criteria.expression,
                        description=branch.criteria.description,
                    )

            branch_conditions.append(
                BranchCondition(
                    criteria=branch_criteria,
                    next_block_label=branch.next_block_label,
                    description=branch.description,
                    is_default=branch.is_default,
                )
            )

        return ConditionalBlock(
            **base_kwargs,
            branch_conditions=branch_conditions,
        )
    elif block_yaml.block_type == BlockType.CODE:
        return CodeBlock(
            **base_kwargs,
            code=block_yaml.code,
            parameters=_resolve_block_parameters(block_yaml, parameters),
            error_code_mapping=block_yaml.error_code_mapping,
            prompt=block_yaml.prompt,
            steps=[CodeBlockStep(**step) for step in derive_code_block_steps(block_yaml.code)] or None,
            data_schema=block_yaml.data_schema,
            user_owned_goal=block_yaml.user_owned_goal,
            goal_needs_regeneration=block_yaml.goal_needs_regeneration,
            code_edited_by_hand=block_yaml.code_edited_by_hand,
            waits_for_page=block_yaml.waits_for_page,
            totp_verification_url=block_yaml.totp_verification_url,
        )
    elif block_yaml.block_type == BlockType.TEXT_PROMPT:
        return TextPromptBlock(
            **base_kwargs,
            llm_key=block_yaml.llm_key,
            prompt=block_yaml.prompt,
            parameters=_resolve_block_parameters(block_yaml, parameters),
            json_schema=block_yaml.json_schema,
        )
    elif block_yaml.block_type == BlockType.DOWNLOAD_TO_S3:
        return DownloadToS3Block(
            **base_kwargs,
            url=block_yaml.url,
        )
    elif block_yaml.block_type == BlockType.UPLOAD_TO_S3:
        return UploadToS3Block(
            **base_kwargs,
            path=block_yaml.path,
        )
    elif block_yaml.block_type == BlockType.FILE_UPLOAD:
        return FileUploadBlock(
            **base_kwargs,
            storage_type=block_yaml.storage_type,
            s3_bucket=block_yaml.s3_bucket,
            aws_access_key_id=block_yaml.aws_access_key_id,
            aws_secret_access_key=block_yaml.aws_secret_access_key,
            region_name=block_yaml.region_name,
            endpoint_url=block_yaml.endpoint_url,
            azure_storage_account_name=block_yaml.azure_storage_account_name,
            azure_storage_account_key=block_yaml.azure_storage_account_key,
            azure_tenant_id=block_yaml.azure_tenant_id,
            azure_client_id=block_yaml.azure_client_id,
            azure_client_secret=block_yaml.azure_client_secret,
            azure_blob_container_name=block_yaml.azure_blob_container_name,
            google_credential_id=block_yaml.google_credential_id,
            google_drive_folder_id=block_yaml.google_drive_folder_id,
            google_drive_save_as_sheet=block_yaml.google_drive_save_as_sheet,
            sftp_host=block_yaml.sftp_host,
            sftp_port=block_yaml.sftp_port,
            sftp_username=block_yaml.sftp_username,
            sftp_password=block_yaml.sftp_password,
            sftp_private_key=block_yaml.sftp_private_key,
            sftp_private_key_passphrase=block_yaml.sftp_private_key_passphrase,
            sftp_remote_path=block_yaml.sftp_remote_path,
            sftp_host_key=block_yaml.sftp_host_key,
            prompt=block_yaml.prompt,
            path=block_yaml.path,
        )
    elif block_yaml.block_type == BlockType.SEND_EMAIL:
        smtp_parameter_keys = {
            "smtp_host": block_yaml.smtp_host_secret_parameter_key,
            "smtp_port": block_yaml.smtp_port_secret_parameter_key,
            "smtp_username": block_yaml.smtp_username_secret_parameter_key,
            "smtp_password": block_yaml.smtp_password_secret_parameter_key,
        }
        has_custom_smtp_host = bool(block_yaml.custom_smtp_host and block_yaml.custom_smtp_host.strip())
        is_connected_email = block_yaml.transport in (EmailTransport.GMAIL, EmailTransport.OUTLOOK)
        missing_smtp_keys = [
            key
            for key in smtp_parameter_keys.values()
            if key and key not in parameters and not has_custom_smtp_host and not is_connected_email
        ]
        if missing_smtp_keys:
            raise InvalidWorkflowDefinition(
                f"Send email block '{block_yaml.label}' references undefined parameter(s): "
                f"{', '.join(sorted(set(missing_smtp_keys)))}. "
                "Declare these parameters in the workflow before using them."
            )

        def _smtp_parameter(name: str) -> AWSSecretParameter:
            key = smtp_parameter_keys[name] or name
            declared = parameters.get(key)
            # Connected email blocks never carry the workflow's SMTP secrets.
            if isinstance(declared, AWSSecretParameter) and not is_connected_email:
                return declared
            now = datetime.now(UTC)
            if has_custom_smtp_host or is_connected_email:
                # The custom path never reads the platform-sender secrets, but the model
                # requires them structurally, so this stub stays out of `parameters`.
                return AWSSecretParameter(
                    parameter_type=ParameterType.AWS_SECRET,
                    # Code without a connected transport must not find a real SMTP secret under this key.
                    key=f"gmail-unused-{name}" if is_connected_email else name,
                    description=f"Unused placeholder; this block sends via {block_yaml.transport.capitalize()}."
                    if is_connected_email and block_yaml.transport
                    else "Unused placeholder; this block sends via custom SMTP.",
                    aws_key=UNUSED_CUSTOM_SMTP_PLACEHOLDER_AWS_KEY,
                    aws_secret_parameter_id=f"placeholder_{name}",
                    workflow_id="",
                    created_at=now,
                    modified_at=now,
                )
            if declared is not None:
                raise InvalidWorkflowDefinition(
                    f"Send email block '{block_yaml.label}' needs parameter '{key}' to be an AWS secret "
                    "parameter, but the workflow declares it as "
                    f"{declared.parameter_type.value}. Rename that parameter or send via custom_smtp_host."
                )
            provisioned = AWSSecretParameter(
                parameter_type=ParameterType.AWS_SECRET,
                key=name,
                description=f"Skyvern platform SMTP {name}",
                aws_key=PLATFORM_SMTP_AWS_KEYS[name],
                aws_secret_parameter_id=generate_aws_secret_parameter_id(),
                workflow_id=workflow_id,
                created_at=now,
                modified_at=now,
            )
            parameters[key] = provisioned
            return provisioned

        return SendEmailBlock(
            **base_kwargs,
            smtp_host=_smtp_parameter("smtp_host"),
            smtp_port=_smtp_parameter("smtp_port"),
            smtp_username=_smtp_parameter("smtp_username"),
            smtp_password=_smtp_parameter("smtp_password"),
            custom_smtp_host=block_yaml.custom_smtp_host,
            custom_smtp_port=block_yaml.custom_smtp_port,
            custom_smtp_username=block_yaml.custom_smtp_username,
            custom_smtp_password=block_yaml.custom_smtp_password,
            sender=block_yaml.sender,
            recipients=block_yaml.recipients,
            subject=block_yaml.subject,
            body=block_yaml.body,
            body_format=block_yaml.body_format,
            file_attachments=block_yaml.file_attachments or [],
            transport=block_yaml.transport,
            credential_id=block_yaml.credential_id,
            credential_source=block_yaml.credential_source,
            connection_id=block_yaml.connection_id,
            cc=block_yaml.cc,
            bcc=block_yaml.bcc,
            reply_to_message_id=block_yaml.reply_to_message_id,
        )
    elif block_yaml.block_type == BlockType.FILE_URL_PARSER:
        return FileParserBlock(
            **base_kwargs,
            file_url=block_yaml.file_url,
            file_type=block_yaml.file_type,
            json_schema=block_yaml.json_schema,
            worksheet=block_yaml.worksheet,
            force_ocr=block_yaml.force_ocr,
        )
    elif block_yaml.block_type == BlockType.PDF_PARSER:
        return PDFParserBlock(
            **base_kwargs,
            file_url=block_yaml.file_url,
            json_schema=block_yaml.json_schema,
        )
    elif block_yaml.block_type == BlockType.VALIDATION:
        validation_block_parameters = _resolve_block_parameters(block_yaml, parameters)

        if not block_yaml.complete_criterion and not block_yaml.terminate_criterion:
            raise InvalidWorkflowDefinition(
                f"Validation block '{block_yaml.label}' requires at least one of complete_criterion or terminate_criterion"
            )

        return ValidationBlock(
            **base_kwargs,
            task_type=TaskType.validation,
            engine=block_yaml.engine,
            engine_pinned=block_yaml.engine_pinned,
            parameters=validation_block_parameters,
            complete_criterion=block_yaml.complete_criterion,
            terminate_criterion=block_yaml.terminate_criterion,
            error_code_mapping=block_yaml.error_code_mapping,
            without_page_information=block_yaml.without_page_information,
            # Default is 2 (1 attempt + 1 retry); an explicit yaml value overrides it.
            max_steps_per_run=block_yaml.max_steps_per_run if block_yaml.max_steps_per_run is not None else 2,
        )

    elif block_yaml.block_type == BlockType.ACTION:
        action_block_parameters = _resolve_block_parameters(block_yaml, parameters)

        if not block_yaml.navigation_goal:
            raise InvalidWorkflowDefinition(f"Action block '{block_yaml.label}' requires navigation_goal")

        return ActionBlock(
            **base_kwargs,
            url=block_yaml.url,
            title=block_yaml.title,
            engine=block_yaml.engine,
            engine_pinned=block_yaml.engine_pinned,
            task_type=TaskType.action,
            parameters=action_block_parameters,
            navigation_goal=block_yaml.navigation_goal,
            selector=block_yaml.selector,
            ai_fallback=block_yaml.ai_fallback,
            error_code_mapping=block_yaml.error_code_mapping,
            max_retries=block_yaml.max_retries,
            complete_on_download=block_yaml.complete_on_download,
            download_suffix=block_yaml.download_suffix,
            totp_verification_url=block_yaml.totp_verification_url,
            totp_identifier=block_yaml.totp_identifier,
            disable_cache=block_yaml.disable_cache,
            # DO NOT run complete verification for action block
            complete_verification=False,
            # Default is 1 (a single atomic action); an explicit yaml value overrides it.
            max_steps_per_run=block_yaml.max_steps_per_run if block_yaml.max_steps_per_run is not None else 1,
        )

    elif block_yaml.block_type == BlockType.NAVIGATION:
        navigation_block_parameters = _resolve_block_parameters(block_yaml, parameters)
        return NavigationBlock(
            **base_kwargs,
            url=block_yaml.url,
            title=block_yaml.title,
            engine=block_yaml.engine,
            engine_pinned=block_yaml.engine_pinned,
            parameters=navigation_block_parameters,
            navigation_goal=block_yaml.navigation_goal,
            error_code_mapping=block_yaml.error_code_mapping,
            max_steps_per_run=block_yaml.max_steps_per_run,
            max_retries=block_yaml.max_retries,
            complete_on_download=block_yaml.complete_on_download,
            download_suffix=block_yaml.download_suffix,
            totp_verification_url=block_yaml.totp_verification_url,
            totp_identifier=block_yaml.totp_identifier,
            disable_cache=block_yaml.disable_cache,
            complete_criterion=block_yaml.complete_criterion,
            complete_criterion_is_untrusted=block_yaml.complete_criterion_is_untrusted,
            terminate_criterion=block_yaml.terminate_criterion,
            complete_verification=block_yaml.complete_verification,
            include_action_history_in_verification=block_yaml.include_action_history_in_verification,
        )

    elif block_yaml.block_type == BlockType.COMPUTER_USE:
        return ComputerUseBlock(
            **base_kwargs,
            engine=block_yaml.engine,
            parameters=_resolve_block_parameters(block_yaml, parameters),
            navigation_goal=block_yaml.navigation_goal,
            max_steps_per_run=block_yaml.max_steps_per_run,
            max_retries=block_yaml.max_retries,
            complete_criterion=block_yaml.complete_criterion,
            terminate_criterion=block_yaml.terminate_criterion,
        )

    elif block_yaml.block_type == BlockType.HUMAN_INTERACTION:
        return HumanInteractionBlock(
            **base_kwargs,
            instructions=block_yaml.instructions,
            positive_descriptor=block_yaml.positive_descriptor,
            negative_descriptor=block_yaml.negative_descriptor,
            timeout_seconds=block_yaml.timeout_seconds,
            # --
            sender=block_yaml.sender,
            recipients=block_yaml.recipients,
            subject=block_yaml.subject,
            body=block_yaml.body,
            body_format=block_yaml.body_format,
        )

    elif block_yaml.block_type == BlockType.EXTRACTION:
        if block_yaml.export_enabled and not block_yaml.export_data_schema:
            raise InvalidWorkflowDefinition(
                f"Extraction block '{block_yaml.label}' has export enabled but no export_data_schema. "
                "A Parquet export needs a schema for the exported records."
            )
        extraction_block_parameters = _resolve_block_parameters(block_yaml, parameters)
        return ExtractionBlock(
            **base_kwargs,
            url=block_yaml.url,
            title=block_yaml.title,
            engine=block_yaml.engine,
            engine_pinned=block_yaml.engine_pinned,
            parameters=extraction_block_parameters,
            data_extraction_goal=block_yaml.data_extraction_goal,
            data_schema=block_yaml.data_schema,
            max_steps_per_run=block_yaml.max_steps_per_run,
            max_retries=block_yaml.max_retries,
            disable_cache=block_yaml.disable_cache,
            complete_verification=False,
            export_enabled=block_yaml.export_enabled,
            export_data_schema=block_yaml.export_data_schema,
            export_file_name=block_yaml.export_file_name,
            export_records=block_yaml.export_records,
        )

    elif block_yaml.block_type == BlockType.LOGIN:
        login_block_parameters = _resolve_block_parameters(block_yaml, parameters)
        # A login block with no navigation goal falls back to the default prompt, whose closing line
        # ("If login is completed, you're successful") is the only stop condition such a block gets.
        # complete_criterion stays as authored; an authored goal must carry its own stop condition.
        login_navigation_goal = block_yaml.navigation_goal
        if not login_navigation_goal or not login_navigation_goal.strip():
            login_navigation_goal = DEFAULT_LOGIN_PROMPT
        return LoginBlock(
            **base_kwargs,
            url=block_yaml.url,
            title=block_yaml.title,
            engine=block_yaml.engine,
            engine_pinned=block_yaml.engine_pinned,
            parameters=login_block_parameters,
            navigation_goal=login_navigation_goal,
            error_code_mapping=block_yaml.error_code_mapping,
            max_steps_per_run=block_yaml.max_steps_per_run,
            max_retries=block_yaml.max_retries,
            totp_verification_url=block_yaml.totp_verification_url,
            totp_identifier=block_yaml.totp_identifier,
            disable_cache=block_yaml.disable_cache,
            complete_criterion=block_yaml.complete_criterion,
            terminate_criterion=block_yaml.terminate_criterion,
            complete_verification=block_yaml.complete_verification,
            include_action_history_in_verification=block_yaml.include_action_history_in_verification,
            skip_saved_profile=block_yaml.skip_saved_profile,
        )

    elif block_yaml.block_type == BlockType.WAIT:
        if block_yaml.wait_sec <= 0 or block_yaml.wait_sec > settings.WORKFLOW_WAIT_BLOCK_MAX_SEC:
            raise InvalidWaitBlockTime(
                block_yaml.label,
                block_yaml.wait_sec,
                settings.WORKFLOW_WAIT_BLOCK_MAX_SEC,
            )

        return WaitBlock(
            **base_kwargs,
            wait_sec=block_yaml.wait_sec,
        )

    elif block_yaml.block_type == BlockType.DATA_EXPORT:
        return DataExportBlock(
            **base_kwargs,
            data=block_yaml.data,
            data_schema=block_yaml.data_schema,
            file_name=block_yaml.file_name,
            parameters=_resolve_block_parameters(block_yaml, parameters),
        )

    elif block_yaml.block_type == BlockType.TERMINATE:
        return TerminateBlock(**base_kwargs, reason=block_yaml.reason, error_code=block_yaml.error_code)

    elif block_yaml.block_type == BlockType.AGENT_STEP:
        return AgentStepBlock(
            **base_kwargs,
            prompt=block_yaml.prompt,
            data_schema=block_yaml.data_schema,
            max_turns=block_yaml.max_turns,
            tools=block_yaml.tools,
            error_code_mapping=block_yaml.error_code_mapping,
            approved_destinations=block_yaml.approved_destinations,
            allow_open_destinations_after_private_read=block_yaml.allow_open_destinations_after_private_read,
            parameters=_resolve_block_parameters(block_yaml, parameters),
        )

    elif block_yaml.block_type == BlockType.FILE_DOWNLOAD:
        file_download_block_parameters = _resolve_block_parameters(block_yaml, parameters)
        return FileDownloadBlock(
            **base_kwargs,
            download_target=block_yaml.download_target,
            s3_bucket=block_yaml.s3_bucket,
            aws_access_key_id=block_yaml.aws_access_key_id,
            aws_secret_access_key=block_yaml.aws_secret_access_key,
            region_name=block_yaml.region_name,
            endpoint_url=block_yaml.endpoint_url,
            azure_storage_account_name=block_yaml.azure_storage_account_name,
            azure_storage_account_key=block_yaml.azure_storage_account_key,
            azure_tenant_id=block_yaml.azure_tenant_id,
            azure_client_id=block_yaml.azure_client_id,
            azure_client_secret=block_yaml.azure_client_secret,
            azure_blob_container_name=block_yaml.azure_blob_container_name,
            google_credential_id=block_yaml.google_credential_id,
            google_drive_folder_id=block_yaml.google_drive_folder_id,
            sftp_host=block_yaml.sftp_host,
            sftp_port=block_yaml.sftp_port,
            sftp_username=block_yaml.sftp_username,
            sftp_password=block_yaml.sftp_password,
            sftp_private_key=block_yaml.sftp_private_key,
            sftp_private_key_passphrase=block_yaml.sftp_private_key_passphrase,
            sftp_remote_path=block_yaml.sftp_remote_path,
            sftp_host_key=block_yaml.sftp_host_key,
            sftp_source_path=block_yaml.sftp_source_path,
            path=block_yaml.path,
            prompt=block_yaml.prompt,
            continue_on_empty=block_yaml.continue_on_empty,
            url=block_yaml.url,
            title=block_yaml.title,
            engine=block_yaml.engine,
            engine_pinned=block_yaml.engine_pinned,
            parameters=file_download_block_parameters,
            navigation_goal=block_yaml.navigation_goal,
            error_code_mapping=block_yaml.error_code_mapping,
            max_steps_per_run=block_yaml.max_steps_per_run,
            max_retries=block_yaml.max_retries,
            download_suffix=block_yaml.download_suffix,
            totp_verification_url=block_yaml.totp_verification_url,
            totp_identifier=block_yaml.totp_identifier,
            disable_cache=block_yaml.disable_cache,
            complete_on_download=True,
            complete_verification=True,
            include_action_history_in_verification=True,
            download_timeout=block_yaml.download_timeout,
        )
    elif block_yaml.block_type == BlockType.TaskV2:
        return TaskV2Block(
            **base_kwargs,
            prompt=block_yaml.prompt,
            url=block_yaml.url,
            totp_verification_url=block_yaml.totp_verification_url,
            totp_identifier=block_yaml.totp_identifier,
            max_iterations=block_yaml.max_iterations,
            max_steps=block_yaml.max_steps,
        )
    elif block_yaml.block_type == BlockType.WEB_SEARCH:
        return WebSearchBlock(
            **base_kwargs,
            query=block_yaml.query,
            provider=block_yaml.provider,
            num_results=block_yaml.num_results,
            error_code_mapping=block_yaml.error_code_mapping,
            no_results_error_code=block_yaml.no_results_error_code,
            no_match_error_code=block_yaml.no_match_error_code,
            prompt=block_yaml.prompt,
            json_schema=block_yaml.json_schema,
            parameters=_resolve_block_parameters(block_yaml, parameters),
        )
    elif block_yaml.block_type == BlockType.HTTP_REQUEST:
        http_request_block_parameters = _resolve_block_parameters(block_yaml, parameters)
        return HttpRequestBlock(
            **base_kwargs,
            method=block_yaml.method,
            url=block_yaml.url,
            headers=block_yaml.headers,
            body=block_yaml.body,
            files=block_yaml.files,
            timeout=block_yaml.timeout,
            follow_redirects=block_yaml.follow_redirects,
            download_filename=block_yaml.download_filename,
            save_response_as_file=block_yaml.save_response_as_file,
            secret_response_paths=block_yaml.secret_response_paths,
            max_retries=block_yaml.max_retries,
            retry_delay_seconds=block_yaml.retry_delay_seconds,
            retry_non_idempotent=block_yaml.retry_non_idempotent,
            parameters=http_request_block_parameters,
        )
    elif block_yaml.block_type == BlockType.GOTO_URL:
        return UrlBlock(
            **base_kwargs,
            url=block_yaml.url,
            complete_verification=False,
        )
    elif block_yaml.block_type == BlockType.PRINT_PAGE:
        print_page_block_parameters = _resolve_block_parameters(block_yaml, parameters)
        return PrintPageBlock(
            **base_kwargs,
            capture_format=block_yaml.capture_format,
            include_timestamp=block_yaml.include_timestamp,
            custom_filename=block_yaml.custom_filename,
            format=block_yaml.format,
            landscape=block_yaml.landscape,
            print_background=block_yaml.print_background,
            parameters=print_page_block_parameters,
        )

    elif block_yaml.block_type == BlockType.PDF_FILL:
        pdf_fill_block_parameters = _resolve_block_parameters(block_yaml, parameters)
        return PdfFillBlock(
            **base_kwargs,
            file_url=block_yaml.file_url,
            prompt=block_yaml.prompt,
            payload=block_yaml.payload,
            llm_key=block_yaml.llm_key,
            parameters=pdf_fill_block_parameters,
        )

    elif block_yaml.block_type == BlockType.SPLIT_PDF:
        split_pdf_block_parameters = _resolve_block_parameters(block_yaml, parameters)
        return SplitPdfBlock(
            **base_kwargs,
            file_url=block_yaml.file_url,
            prompt=block_yaml.prompt,
            llm_key=block_yaml.llm_key,
            parameters=split_pdf_block_parameters,
        )

    elif block_yaml.block_type == BlockType.WORKFLOW_TRIGGER:
        workflow_trigger_block_parameters = _resolve_block_parameters(block_yaml, parameters)
        return WorkflowTriggerBlock(
            **base_kwargs,
            workflow_permanent_id=block_yaml.workflow_permanent_id,
            payload=block_yaml.payload,
            wait_for_completion=block_yaml.wait_for_completion,
            browser_session_id=block_yaml.browser_session_id,
            use_parent_browser_session=block_yaml.use_parent_browser_session,
            parameters=workflow_trigger_block_parameters,
        )
    elif block_yaml.block_type == BlockType.GOOGLE_SHEETS_READ:
        google_sheets_read_parameters = _resolve_block_parameters(block_yaml, parameters)
        return GoogleSheetsReadBlock(
            **base_kwargs,
            spreadsheet_url=block_yaml.spreadsheet_url,
            sheet_name=block_yaml.sheet_name,
            range=block_yaml.range,
            credential_id=block_yaml.credential_id,
            has_header_row=block_yaml.has_header_row,
            parameters=google_sheets_read_parameters,
        )
    elif block_yaml.block_type == BlockType.EMAIL_INBOX:
        email_inbox_parameters = _resolve_block_parameters(block_yaml, parameters)
        return EmailInboxBlock(
            **base_kwargs,
            email_client=block_yaml.email_client,
            credential_source=block_yaml.credential_source,
            connection_id=block_yaml.connection_id,
            credential_id=block_yaml.credential_id,
            message_id=block_yaml.message_id,
            trigger_email=block_yaml.trigger_email,
            folder=block_yaml.folder,
            prompt=block_yaml.prompt,
            sender=block_yaml.sender,
            subject=block_yaml.subject,
            newer_than_days=block_yaml.newer_than_days,
            max_results=block_yaml.max_results,
            include_body=block_yaml.include_body,
            download_attachments=block_yaml.download_attachments,
            organize_action=block_yaml.organize_action,
            organize_label=block_yaml.organize_label,
            unread_only=block_yaml.unread_only,
            skip_label=block_yaml.skip_label,
            received_since_run_start=block_yaml.received_since_run_start,
            received_after=block_yaml.received_after,
            max_wait_seconds=block_yaml.max_wait_seconds,
            skip_known_senders=block_yaml.skip_known_senders,
            skip_senders=block_yaml.skip_senders,
            checked_label=block_yaml.checked_label,
            parameters=email_inbox_parameters,
        )
    elif block_yaml.block_type == BlockType.GOOGLE_SHEETS_WRITE:
        google_sheets_write_parameters = _resolve_block_parameters(block_yaml, parameters)
        return GoogleSheetsWriteBlock(
            **base_kwargs,
            spreadsheet_url=block_yaml.spreadsheet_url,
            sheet_name=block_yaml.sheet_name,
            range=block_yaml.range,
            credential_id=block_yaml.credential_id,
            write_mode=block_yaml.write_mode,
            values=block_yaml.values,
            column_mapping=block_yaml.column_mapping,
            create_sheet_if_missing=block_yaml.create_sheet_if_missing,
            parameters=google_sheets_write_parameters,
        )
    elif block_yaml.block_type == BlockType.POWERBI_QUERY:
        powerbi_query_parameters = _resolve_block_parameters(block_yaml, parameters)
        return PowerBIQueryBlock(
            **base_kwargs,
            connection_id=block_yaml.connection_id,
            credential_source=block_yaml.credential_source,
            dataset_id=block_yaml.dataset_id,
            query=block_yaml.query,
            max_rows=block_yaml.max_rows,
            parameters=powerbi_query_parameters,
        )
    elif block_yaml.block_type == BlockType.INTEGRATION_ACTION:
        return IntegrationActionBlock(
            **base_kwargs,
            integration_id=block_yaml.integration_id,
            action_id=block_yaml.action_id,
            connection_id=block_yaml.connection_id,
            inputs=block_yaml.inputs,
            parameters=_resolve_block_parameters(block_yaml, parameters),
        )

    raise ValueError(f"Invalid block type {block_yaml.block_type}")


def _collect_undefined_parameters(
    block_yamls: list[BLOCK_YAML_TYPES],
    parameters: dict[str, PARAMETER_TYPE],
) -> dict[str, list[str]]:
    """
    Collect all undefined parameters referenced by blocks (including nested blocks in loop blocks).
    Returns a dict mapping block labels to lists of undefined parameter keys.
    """
    undefined_params: dict[str, list[str]] = {}

    for block_yaml in block_yamls:
        undefined_for_block = [
            param_key for param_key in getattr(block_yaml, "parameter_keys", []) or [] if param_key not in parameters
        ]
        if (
            isinstance(block_yaml, ForLoopBlockYAML)
            and block_yaml.loop_over_parameter_key
            and block_yaml.loop_over_parameter_key not in parameters
        ):
            undefined_for_block.append(block_yaml.loop_over_parameter_key)
        if undefined_for_block:
            undefined_params[block_yaml.label] = undefined_for_block

        # Recursively check nested blocks in loop blocks
        if isinstance(block_yaml, (ForLoopBlockYAML, WhileLoopBlockYAML)) and block_yaml.loop_blocks:
            nested_undefined = _collect_undefined_parameters(block_yaml.loop_blocks, parameters)
            undefined_params.update(nested_undefined)

    return undefined_params


def _resolve_block_parameters(
    block_yaml: BLOCK_YAML_TYPES,
    parameters: dict[str, PARAMETER_TYPE],
) -> list[PARAMETER_TYPE]:
    parameter_keys = getattr(block_yaml, "parameter_keys", None)
    return [parameters[parameter_key] for parameter_key in parameter_keys] if parameter_keys else []
