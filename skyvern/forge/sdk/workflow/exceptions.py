from dataclasses import dataclass
from enum import StrEnum

from starlette import status

from skyvern.exceptions import SkyvernException, SkyvernHTTPException


class BaseWorkflowException(SkyvernException):
    pass


class BaseWorkflowHTTPException(SkyvernHTTPException):
    pass


class WorkflowDefinitionHasDuplicateBlockLabels(BaseWorkflowHTTPException):
    def __init__(self, duplicate_labels: set[str]) -> None:
        super().__init__(
            f"WorkflowDefinition has blocks with duplicate labels. Each block needs to have a unique "
            f"label. Duplicate label(s): {','.join(duplicate_labels)}",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class InvalidFinallyBlockLabel(BaseWorkflowHTTPException):
    def __init__(self, finally_block_label: str, available_labels: list[str]) -> None:
        super().__init__(
            f"finally_block_label '{finally_block_label}' does not reference a valid block in the workflow. "
            f"Available block labels: {', '.join(available_labels) if available_labels else '(none)'}",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class NonTerminalFinallyBlock(BaseWorkflowHTTPException):
    def __init__(self, finally_block_label: str) -> None:
        super().__init__(
            f"finally_block_label '{finally_block_label}' must be a terminal block (next_block_label must be null). "
            "Only blocks without a next_block_label can be used as finally blocks.",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class FailedToCreateWorkflow(BaseWorkflowHTTPException):
    def __init__(self, error_message: str) -> None:
        super().__init__(
            f"Failed to create workflow. Error: {error_message}",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


class FailedToUpdateWorkflow(BaseWorkflowHTTPException):
    def __init__(self, workflow_permanent_id: str, error_message: str) -> None:
        super().__init__(
            f"Failed to update workflow with ID {workflow_permanent_id}. Error: {error_message}",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


class WorkflowVersionConflict(BaseWorkflowHTTPException):
    def __init__(self, workflow_permanent_id: str) -> None:
        super().__init__(
            f"Concurrent update detected for workflow {workflow_permanent_id}. Please retry.",
            status_code=status.HTTP_409_CONFLICT,
        )


class OutputParameterKeyCollisionError(BaseWorkflowHTTPException):
    def __init__(self, key: str) -> None:
        # Extract the block label from the output parameter key (e.g. "block_1_output" -> "block_1")
        block_label = key.removesuffix("_output")
        super().__init__(
            f"Duplicate block label detected: '{block_label}' (output parameter key '{key}' already exists). "
            f"Each block must have a unique label across all nesting levels, including blocks inside loops. "
            f"Please rename one of the blocks with label '{block_label}' to a unique name.",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class WorkflowDefinitionHasDuplicateParameterKeys(BaseWorkflowHTTPException):
    def __init__(self, duplicate_keys: set[str]) -> None:
        super().__init__(
            f"WorkflowDefinition has parameters with duplicate keys. Each parameter needs to have a unique "
            f"key. Duplicate key(s): {','.join(duplicate_keys)}",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class WorkflowDefinitionHasReservedParameterKeys(BaseWorkflowHTTPException):
    def __init__(self, reserved_keys: list[str], parameter_keys: list[str]) -> None:
        super().__init__(
            f"WorkflowDefinition has parameters with reserved keys. User created parameters cannot have the following "
            f"reserved keys: {','.join(reserved_keys)}. Parameter keys: {','.join(parameter_keys)}",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class InvalidWorkflowDefinition(BaseWorkflowHTTPException):
    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class InvalidEmailClientConfiguration(BaseWorkflowException):
    def __init__(self, problems: list[str]) -> None:
        super().__init__(f"Email client configuration is invalid. These parameters are missing or invalid: {problems}")


class CustomSMTPConnectionFailed(BaseWorkflowException):
    def __init__(self, host: str, port: int, reason: str | None = None) -> None:
        detail = f" ({reason})" if reason else ""
        super().__init__(
            f"Could not connect to SMTP server {host}:{port}{detail}. "
            "Check the SMTP host and port in the Send Email block's Advanced settings."
        )


class CustomSMTPAuthenticationFailed(BaseWorkflowException):
    def __init__(self, username: str) -> None:
        super().__init__(
            f"SMTP authentication failed for '{username}'. "
            "Check the SMTP username and password in the Send Email block's Advanced settings. "
            "For Gmail, use an App Password instead of your regular password."
        )


class NoValidEmailRecipient(BaseWorkflowException):
    def __init__(self) -> None:
        super().__init__("No email recipient found: the Recipients field resolved to no addresses.")


class ContextParameterSourceNotDefined(BaseWorkflowHTTPException):
    def __init__(self, context_parameter_key: str, source_key: str) -> None:
        super().__init__(
            f"Source parameter key {source_key} for context parameter {context_parameter_key} does not exist.",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class InvalidFileType(BaseWorkflowHTTPException):
    def __init__(self, file_url: str, file_type: str, error: str) -> None:
        super().__init__(
            f"File URL {file_url} is not a valid {file_type} file. Error: {error}",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class WorksheetNotFound(BaseWorkflowHTTPException):
    def __init__(self, file_url: str, worksheet: str) -> None:
        super().__init__(
            f"Worksheet {worksheet!r} was not found in the workbook at file URL {file_url}.",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class FileParseTimeout(BaseWorkflowHTTPException):
    def __init__(self, file_url: str, step: str, timeout_seconds: float) -> None:
        super().__init__(
            f"Timed out after {timeout_seconds}s while running {step} on file URL {file_url}. "
            "The file is too large or too complex to parse within the time budget for a single block.",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class WorkflowDefinitionValidationException(BaseWorkflowHTTPException):
    """Base exception for workflow definition validation errors."""


class WorkflowParameterMissingRequiredValue(WorkflowDefinitionValidationException):
    def __init__(self, workflow_parameter_type: str, workflow_parameter_key: str, required_value: str) -> None:
        super().__init__(
            f"Missing required value for workflow parameter. Workflow parameter type: {workflow_parameter_type}. workflow_parameter_key: {workflow_parameter_key}. Required value: {required_value}",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class WorkflowDefinitionHasUndefinedParameters(WorkflowDefinitionValidationException):
    def __init__(self, undefined_parameters: dict[str, list[str]]) -> None:
        # Format: {"block_label": ["param1", "param2"]}
        error_details = []
        for block_label, params in undefined_parameters.items():
            params_str = ", ".join(f"'{p}'" for p in params)
            error_details.append(f"  - Block '{block_label}' references undefined parameter(s): {params_str}")
        keys = list(dict.fromkeys(p for params in undefined_parameters.values() for p in params))
        hints = [
            f"No block in this workflow is labelled '{key.removesuffix('_output')}', so nothing produces '{key}'. "
            "If it is a workflow input, define it in the workflow parameters list; otherwise point it at an existing "
            "block's output, or remove it together with the code that reads it."
            for key in keys
            if key.endswith("_output")
        ]
        if any(not key.endswith("_output") for key in keys):
            hints.append(
                "Make sure to define all parameters in the workflow parameters list before using them in blocks."
            )

        error_message = (
            f"Workflow definition has blocks that reference undefined parameters:\n"
            f"{chr(10).join(error_details)}\n\n"
            f"{chr(10).join(hints)}"
        )
        super().__init__(
            error_message,
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class BlockEngineNotEnabledError(WorkflowDefinitionValidationException):
    def __init__(self, block_label: str, engine: str) -> None:
        super().__init__(
            f"Block '{block_label}' uses the {engine} engine, which is not enabled on this server",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class CodeBlockTemplateSyntaxError(WorkflowDefinitionValidationException):
    def __init__(self, block_label: str, original: BaseException) -> None:
        self.block_label = block_label
        self.original = original
        self.line = getattr(original, "lineno", None)
        line_suffix = f" on line {self.line}" if self.line is not None else ""
        super().__init__(
            f"Invalid Jinja2 in code block '{block_label}'{line_suffix}: {original}",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class CodeBlockInsecureCodeError(WorkflowDefinitionValidationException):
    def __init__(self, block_label: str, reason: str) -> None:
        super().__init__(
            f"Code block '{block_label}' can't run: {reason}",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class InvalidWaitBlockTime(WorkflowDefinitionValidationException):
    def __init__(self, block_label: str, wait_sec: int, max_sec: int) -> None:
        super().__init__(
            f"Invalid wait time {wait_sec} for wait block '{block_label}'. "
            f"It must be a whole number of seconds between 1 and {max_sec}.",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class RenderFailureKind(StrEnum):
    SYNTAX_ERROR = "Syntax error"
    MISSING_REFERENCE = "Missing reference"
    MISSING_KEY_OR_ATTRIBUTE = "Missing key or attribute"
    WRONG_VALUE_TYPE = "Wrong value type"
    UNSAFE_OPERATION = "Unsafe template operation"
    INVALID_URL_MALFORMED = "Invalid URL: malformed"
    INVALID_URL_UNSUPPORTED_SCHEME = "Invalid URL: unsupported scheme"
    TRANSFORMED_PLACEHOLDER = "Placeholder used with a transformation"
    JSON_FILTER_WITH_OTHER_TEXT = "`| json` combined with other text"
    RENDER_ERROR = "Render error"


@dataclass(frozen=True)
class TemplateRenderCause:
    """Why a template failed to render, built only from the exception class, the template source and field names."""

    kind: RenderFailureKind
    expressions: tuple[str, ...] = ()
    line: int | None = None
    field_name: str | None = None


RENDER_FAILURE_OUTPUT_KEY = "render_failure"


def has_render_failure_record(output: object) -> bool:
    """Whether a failed block's output carries the record its template render failure wrote (ADR 0028 typed state)."""
    return isinstance(output, dict) and isinstance(output.get(RENDER_FAILURE_OUTPUT_KEY), dict)


class FailedToFormatJinjaStyleParameter(SkyvernException):
    def __init__(
        self,
        template: str,
        msg: str,
        *,
        available_keys: list[str] | None = None,
        missing_references: list[str] | None = None,
        render_cause: TemplateRenderCause | None = None,
    ) -> None:
        self.template = template
        self.available_keys = available_keys or []
        self.missing_references = missing_references or []
        self.render_cause = render_cause
        super().__init__(
            f"Failed to format Jinja style parameter '{template}'. "
            f"Reason: {msg}. "
            "If your block labels or parameter keys contain characters like '/', '-', or '.', "
            "please rename them to use only letters, numbers, and underscores (e.g., 'State_Province' instead of 'State/Province')."
        )


class PayloadTemplateRenderError(SkyvernException):
    """Raised when a WorkflowTriggerBlock payload field has an invalid Jinja2 template.

    Wraps the Jinja2 exception with the dotted/bracketed key path (e.g.
    `payload.fields[1].notes` or `payload["user.name"]`) and the raw template
    string so the run's failure reason tells the author where to look.
    """

    def __init__(self, path: str, template: str, original: BaseException, segments: tuple[str | int, ...] = ()) -> None:
        self.path = path
        self.segments = segments
        self.template = template
        self.original = original
        lineno = getattr(original, "lineno", None)
        lineno_suffix = f" (line {lineno})" if lineno is not None else ""
        super().__init__(f"{original}{lineno_suffix} at {path}: {template!r}")


class PayloadTemplateSyntaxError(WorkflowDefinitionValidationException):
    """Raised at workflow save time when a workflow_trigger.payload field has invalid Jinja2.

    Mirrors the runtime PayloadTemplateRenderError shape so save-time and run-time
    diagnostics line up: same JSON-pointer key path format, same template echoed back.
    """

    def __init__(self, block_label: str, path: str, template: str, original: BaseException) -> None:
        self.block_label = block_label
        self.path = path
        self.template = template
        self.original = original
        lineno = getattr(original, "lineno", None)
        lineno_suffix = f" (line {lineno})" if lineno is not None else ""
        super().__init__(
            f"Invalid Jinja2 in workflow_trigger block '{block_label}': {original}{lineno_suffix} "
            f"at {path}: {template!r}",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class MissingJinjaVariables(SkyvernException):
    def __init__(
        self,
        template: str,
        variables: set[str],
        *,
        missing_references: list[str] | None = None,
        render_cause: TemplateRenderCause | None = None,
    ) -> None:
        self.variables = variables
        self.missing_references = missing_references or []
        self.render_cause = render_cause

        super().__init__(
            f"Missing variables for '{template}'. Missing: {variables}. "
            "If your block labels or parameter keys contain characters like '/', '-', or '.', "
            "please rename them to use only letters, numbers, and underscores (e.g., 'State_Province' instead of 'State/Province')."
        )


class NoIterableValueFound(SkyvernException):
    def __init__(self) -> None:
        super().__init__("No iterable value found for the loop block")


class InvalidTemplateWorkflowPermanentId(SkyvernHTTPException):
    def __init__(self, workflow_permanent_id: str) -> None:
        super().__init__(
            message=f"Invalid template workflow permanent id: {workflow_permanent_id}. Please make sure the workflow is a valid template.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class InsecureCodeDetected(SkyvernException):
    def __init__(self, msg: str) -> None:
        super().__init__(
            f"Insecure code detected. Reason: {msg}",
        )


class CustomizedCodeException(SkyvernException):
    def __init__(self, exception: Exception) -> None:
        super().__init__(
            f"Failed to execute code block. Reason: {exception.__class__.__name__}: {str(exception)}",
        )
