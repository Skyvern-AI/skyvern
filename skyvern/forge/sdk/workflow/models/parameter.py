import abc
import json
from collections.abc import Collection, Iterable
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field

from skyvern.exceptions import InvalidWorkflowParameter

RESERVED_PARAMETER_KEYS = [
    "current_item",
    "current_value",
    "current_index",
    "current_date",
    "workflow_title",
    "workflow_id",
    "workflow_permanent_id",
    "workflow_run_id",
    "workflow_run_outputs",
    "workflow_run_summary",
]


class ParameterType(StrEnum):
    WORKFLOW = "workflow"
    CONTEXT = "context"
    AWS_SECRET = "aws_secret"
    BITWARDEN_LOGIN_CREDENTIAL = "bitwarden_login_credential"
    BITWARDEN_SENSITIVE_INFORMATION = "bitwarden_sensitive_information"
    BITWARDEN_CREDIT_CARD_DATA = "bitwarden_credit_card_data"
    ONEPASSWORD = "onepassword"
    AZURE_VAULT_CREDENTIAL = "azure_vault_credential"
    OUTPUT = "output"
    CREDENTIAL = "credential"
    AZURE_SECRET = "azure_secret"

    def is_secret_or_credential(self) -> bool:
        return self in [
            ParameterType.AWS_SECRET,
            ParameterType.BITWARDEN_LOGIN_CREDENTIAL,
            ParameterType.BITWARDEN_SENSITIVE_INFORMATION,
            ParameterType.BITWARDEN_CREDIT_CARD_DATA,
            ParameterType.ONEPASSWORD,
            ParameterType.AZURE_VAULT_CREDENTIAL,
            ParameterType.CREDENTIAL,
            ParameterType.AZURE_SECRET,
        ]

    def is_login_credential(self) -> bool:
        """Return True for credential types that carry login (username/password) data."""
        return self in [
            ParameterType.CREDENTIAL,
            ParameterType.ONEPASSWORD,
            ParameterType.AZURE_VAULT_CREDENTIAL,
            ParameterType.BITWARDEN_LOGIN_CREDENTIAL,
        ]


class Parameter(BaseModel, abc.ABC):
    # TODO (kerem): Should we also have organization_id here?
    parameter_type: ParameterType
    key: str
    description: str | None = None

    def __hash__(self) -> int:
        return hash(self.key)

    @classmethod
    def get_subclasses(cls) -> tuple[type["Parameter"], ...]:
        return tuple(cls.__subclasses__())


# Sentinel aws_key for AWSSecretParameter stubs synthesized for custom-SMTP-only send email
# blocks: the model requires the platform-sender parameters structurally, but the custom path
# never reads them and they must never be registered for secret resolution.
UNUSED_CUSTOM_SMTP_PLACEHOLDER_AWS_KEY = "UNUSED_CUSTOM_SMTP_PLACEHOLDER"

# Parameter key -> AWS Secrets Manager key for the platform SMTP sender. The parameter keys
# must match the ones the workflow editor declares, or synthesis would duplicate them.
PLATFORM_SMTP_AWS_KEYS = {
    "smtp_host": "SKYVERN_SMTP_HOST_AWS_SES",
    "smtp_port": "SKYVERN_SMTP_PORT_AWS_SES",
    "smtp_username": "SKYVERN_SMTP_USERNAME_SES",
    "smtp_password": "SKYVERN_SMTP_PASSWORD_SES",
}


BITWARDEN_AWS_KEY_DEFAULTS = {
    "bitwarden_client_id_aws_secret_key": "SKYVERN_BITWARDEN_CLIENT_ID",
    "bitwarden_client_secret_aws_secret_key": "SKYVERN_BITWARDEN_CLIENT_SECRET",
    "bitwarden_master_password_aws_secret_key": "SKYVERN_BITWARDEN_MASTER_PASSWORD",
}


class AWSSecretParameter(Parameter):
    parameter_type: Literal[ParameterType.AWS_SECRET] = ParameterType.AWS_SECRET

    aws_secret_parameter_id: str
    workflow_id: str
    aws_key: str

    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None


class AzureSecretParameter(Parameter):
    parameter_type: Literal[ParameterType.AZURE_SECRET] = ParameterType.AZURE_SECRET

    azure_secret_parameter_id: str
    workflow_id: str
    azure_key: str

    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None


class BitwardenLoginCredentialParameter(Parameter):
    parameter_type: Literal[ParameterType.BITWARDEN_LOGIN_CREDENTIAL] = ParameterType.BITWARDEN_LOGIN_CREDENTIAL
    # parameter fields
    bitwarden_login_credential_parameter_id: str
    workflow_id: str
    # bitwarden cli required fields
    bitwarden_client_id_aws_secret_key: str
    bitwarden_client_secret_aws_secret_key: str
    bitwarden_master_password_aws_secret_key: str
    # url to request the login credentials from bitwarden
    url_parameter_key: str | None = None
    # bitwarden collection id to filter the login credentials from,
    # if not provided, no filtering will be done
    bitwarden_collection_id: str | None = None
    # bitwarden item id to request the login credential
    bitwarden_item_id: str | None = None
    totp_identifier: str | None = None

    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None


class CredentialParameter(Parameter):
    model_config = ConfigDict(from_attributes=True)
    parameter_type: Literal[ParameterType.CREDENTIAL] = ParameterType.CREDENTIAL

    credential_parameter_id: str
    workflow_id: str

    credential_id: str
    credential_ids: list[str] | None = None
    selection_strategy: str | None = None
    fallback_credential_ids: list[str] | None = None
    fallback_trigger: str | None = None

    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None


class BitwardenSensitiveInformationParameter(Parameter):
    parameter_type: Literal[ParameterType.BITWARDEN_SENSITIVE_INFORMATION] = (
        ParameterType.BITWARDEN_SENSITIVE_INFORMATION
    )
    # parameter fields
    bitwarden_sensitive_information_parameter_id: str
    workflow_id: str
    # bitwarden cli required fields
    bitwarden_client_id_aws_secret_key: str
    bitwarden_client_secret_aws_secret_key: str
    bitwarden_master_password_aws_secret_key: str
    # bitwarden collection id to filter the Bitwarden Identity from
    bitwarden_collection_id: str
    # unique key to identify the Bitwarden Identity in the collection
    # this has to be in the identity's name
    bitwarden_identity_key: str
    # fields to extract from the Bitwarden Identity. Custom fields are prioritized over default identity fields
    bitwarden_identity_fields: list[str]

    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None


class BitwardenCreditCardDataParameter(Parameter):
    model_config = ConfigDict(from_attributes=True)
    parameter_type: Literal[ParameterType.BITWARDEN_CREDIT_CARD_DATA] = ParameterType.BITWARDEN_CREDIT_CARD_DATA
    # parameter fields
    bitwarden_credit_card_data_parameter_id: str
    workflow_id: str
    # bitwarden cli required fields
    bitwarden_client_id_aws_secret_key: str
    bitwarden_client_secret_aws_secret_key: str
    bitwarden_master_password_aws_secret_key: str
    # bitwarden ids for the credit card item
    bitwarden_collection_id: str
    bitwarden_item_id: str

    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None


class OnePasswordCredentialParameter(Parameter):
    parameter_type: Literal[ParameterType.ONEPASSWORD] = ParameterType.ONEPASSWORD

    onepassword_credential_parameter_id: str
    workflow_id: str
    vault_id: str
    item_id: str
    # Item field id or label to treat as the TOTP secret, overriding 1Password's own field-type
    # detection. Needed for items whose OTP is stored in a plain field (e.g. named "digits") rather
    # than a native 1Password one-time-password field.
    totp_field_name: str | None = None
    totp_identifier: str | None = None

    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None


class AzureVaultCredentialParameter(Parameter):
    parameter_type: Literal[ParameterType.AZURE_VAULT_CREDENTIAL] = ParameterType.AZURE_VAULT_CREDENTIAL

    azure_vault_credential_parameter_id: str
    workflow_id: str
    vault_name: str
    username_key: str
    password_key: str
    totp_secret_key: str | None = None

    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None


class WorkflowParameterType(StrEnum):
    STRING = "string"
    INTEGER = "integer"
    FLOAT = "float"
    BOOLEAN = "boolean"
    JSON = "json"
    FILE_URL = "file_url"
    CREDENTIAL_ID = "credential_id"

    def is_credential_type(self) -> bool:
        return self == WorkflowParameterType.CREDENTIAL_ID

    def convert_value(self, value: Any) -> str | int | float | bool | dict | list | None:
        if value is None:
            return None
        try:
            if self == WorkflowParameterType.STRING:
                return str(value)
            elif self == WorkflowParameterType.INTEGER:
                # A JSON number arrives as a float, and int() silently truncates a fractional one,
                # turning a run input of 3.9 into 3. A JSON boolean is not an integer either, even
                # though Python's bool subclasses int. The string form is already rejected by int().
                if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
                    raise InvalidWorkflowParameter(expected_parameter_type=self)
                return int(value)
            elif self == WorkflowParameterType.FLOAT:
                if isinstance(value, bool):
                    raise InvalidWorkflowParameter(expected_parameter_type=self)
                return float(value)
            elif self == WorkflowParameterType.BOOLEAN:
                if isinstance(value, bool):
                    return value
                lower_case = str(value).lower()
                if lower_case not in ["true", "false", "1", "0"]:
                    raise InvalidWorkflowParameter(expected_parameter_type=self)
                return lower_case in ["true", "1"]
            elif self == WorkflowParameterType.JSON:
                if isinstance(value, (dict, list)):
                    return value
                return json.loads(value)
            elif self == WorkflowParameterType.FILE_URL:
                return value
            elif self == WorkflowParameterType.CREDENTIAL_ID:
                return value
        except Exception:
            raise InvalidWorkflowParameter(expected_parameter_type=self)

    def convert_default_value(self, value: Any) -> str | int | float | bool | dict | list | None:
        # A JSON default keeps its YAML shape: a string stays a string instead of being parsed.
        return self.convert_value(json.dumps(value) if self == WorkflowParameterType.JSON else value)


class WorkflowParameterSensitivity(StrEnum):
    PERMISSIVE = "permissive"
    # The model reads the value; stored run text and logs do not keep it.
    REDACTED = "redacted"
    # Handled like a credential value: the model sees a placeholder and blocks that need the value get it.
    SECRET = "secret"


def is_sensitive_workflow_parameter(param: dict[str, Any] | Parameter) -> bool:
    """Return True if a workflow parameter carries credential/secret data.

    Accepts either a parameter dict (workflow-definition shape, used by the
    script generator) or a typed ``Parameter`` object (loaded from DB tuples,
    used by the reviewer). Single source of truth for sensitive-parameter
    filtering across both paths — combines ``ParameterType.is_secret_or_credential``
    with the ``workflow_parameter_type==credential_id`` sub-check.
    """
    if isinstance(param, dict):
        ptype: Any = param.get("parameter_type")
        sub: Any = param.get("workflow_parameter_type")
    else:
        ptype = getattr(param, "parameter_type", None)
        sub = getattr(param, "workflow_parameter_type", None)

    if ptype is not None:
        try:
            if ParameterType(ptype).is_secret_or_credential():
                return True
        except (ValueError, TypeError):
            pass
    if ptype == ParameterType.WORKFLOW.value or ptype == ParameterType.WORKFLOW:
        sensitivity = param.get("sensitivity") if isinstance(param, dict) else getattr(param, "sensitivity", None)
        if sensitivity == WorkflowParameterSensitivity.SECRET:
            return True
        if sub is not None:
            try:
                if WorkflowParameterType(sub).is_credential_type():
                    return True
            except (ValueError, TypeError):
                pass
    return False


class WorkflowParameter(Parameter):
    parameter_type: Literal[ParameterType.WORKFLOW] = ParameterType.WORKFLOW

    workflow_parameter_id: str
    workflow_parameter_type: WorkflowParameterType
    workflow_id: str
    # the type of default_value will be determined by the workflow_parameter_type
    default_value: str | int | float | bool | dict | list | None = None
    sensitivity: WorkflowParameterSensitivity = WorkflowParameterSensitivity.PERMISSIVE

    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None


def is_secret_input_parameter(parameter: Parameter | None) -> bool:
    return isinstance(parameter, WorkflowParameter) and parameter.sensitivity == WorkflowParameterSensitivity.SECRET


class ContextParameter(Parameter):
    parameter_type: Literal[ParameterType.CONTEXT] = ParameterType.CONTEXT

    source: "ParameterSubclasses"
    # value will be populated by the context manager
    value: str | int | float | bool | dict | list | None = None


class OutputParameter(Parameter):
    parameter_type: Literal[ParameterType.OUTPUT] = ParameterType.OUTPUT

    output_parameter_id: str
    workflow_id: str

    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None


ParameterSubclasses = Union[
    WorkflowParameter,
    ContextParameter,
    AWSSecretParameter,
    AzureSecretParameter,
    BitwardenLoginCredentialParameter,
    BitwardenSensitiveInformationParameter,
    BitwardenCreditCardDataParameter,
    OnePasswordCredentialParameter,
    AzureVaultCredentialParameter,
    OutputParameter,
    CredentialParameter,
]
PARAMETER_TYPE = Annotated[ParameterSubclasses, Field(discriminator="parameter_type")]


def _session_cookie_values(inputs: dict[str, Any]) -> list[str]:
    """The values of cookies that the inputs hold as a browser lists them or in a Cookie or Set-Cookie header."""
    found: list[Any] = []
    pending: list[tuple[Any, Any]] = list(inputs.items())
    while pending:
        key, item = pending.pop()
        if isinstance(item, dict):
            if {"name", "value", "domain"} <= item.keys():
                found.append(item["value"])
            pending.extend(item.items())
        elif isinstance(item, list | tuple):
            pending.extend((key, nested) for nested in item)
        elif isinstance(item, str) and (header := str(key).lower()) in ("cookie", "set-cookie"):
            # In a Set-Cookie line, the cookie's attributes follow its one pair.
            pairs = item.split(";") if header == "cookie" else [line.split(";")[0] for line in item.splitlines()]
            found.extend(pair.partition("=")[2].strip(' "') for pair in pairs)
    # A shorter value, such as `en` or `1`, would also cut up ordinary words and numbers.
    return [value for value in found if isinstance(value, str) and len(value) >= 8]


def secret_parameter_values(
    values: dict[str, Any], parameters: Iterable[Parameter], credential_parameter_keys: Collection[str]
) -> dict[str, Any]:
    ordinary: dict[str, Any] = {}
    for parameter in parameters:
        source = parameter
        while isinstance(source, ContextParameter):
            source = source.source
        marked = isinstance(source, WorkflowParameter) and source.sensitivity in (
            WorkflowParameterSensitivity.REDACTED,
            WorkflowParameterSensitivity.SECRET,
        )
        if parameter.key in values and parameter.key not in credential_parameter_keys and not marked:
            ordinary[parameter.key] = values[parameter.key]
    # The code also gets each field of a login under the field's own name, which no parameter declares.
    secrets = {key: value for key, value in values.items() if key not in ordinary}
    if cookies := _session_cookie_values(ordinary):
        secrets["session cookies"] = cookies
    return secrets
