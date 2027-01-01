import type { WorkflowRunStatusApiResponseWithWorkflow } from "@/api/types";
import {
  formatScheduleParameterValue,
  isRequired,
  isScheduleParameter,
} from "@/routes/workflows/components/scheduleParameters";
import type {
  WorkflowApiResponse,
  WorkflowParameter,
} from "@/routes/workflows/types/workflowTypes";
import { parseJsonWorkflowParameterValue } from "@/routes/workflows/utils";
import { isMaskedValue } from "@/routes/workflows/workflowRun/secretMarkers";

export type StartInputs = Readonly<{
  parameters: ReadonlyArray<WorkflowParameter>;
  // The values of the tested run as the server takes them.
  values: Readonly<Record<string, unknown>>;
  // The same without the inputs that still have their default, so that a later default counts for the new start too.
  payload: Readonly<Record<string, unknown>>;
  // Inputs whose tested value this browser cannot send back unchanged, or that have no value.
  missing: ReadonlyArray<string>;
}>;

export function isHidden({ sensitivity }: WorkflowParameter): boolean {
  return (sensitivity ?? "permissive") !== "permissive";
}

export function hidesAny(
  { workflow_definition }: WorkflowApiResponse,
  keys: ReadonlyArray<string>,
): boolean {
  return workflow_definition.parameters.some(
    (input) =>
      isScheduleParameter(input) && keys.includes(input.key) && isHidden(input),
  );
}

export function withSavedWorkflow(
  tested: WorkflowRunStatusApiResponseWithWorkflow,
  workflow: WorkflowApiResponse,
): WorkflowRunStatusApiResponseWithWorkflow {
  const testedInput = new Map(
    tested.workflow.workflow_definition.parameters
      .filter(isScheduleParameter)
      .map((input) => [input.key, input]),
  );
  const values = { ...tested.parameters };
  const definition = workflow.workflow_definition;
  const parameters = definition.parameters.map((input) => {
    if (!isScheduleParameter(input)) return input;
    const previous = testedInput.get(input.key);
    if (!previous) return input;
    if (
      previous.workflow_parameter_type !== input.workflow_parameter_type &&
      Object.prototype.hasOwnProperty.call(values, input.key)
    ) {
      values[input.key] = undefined;
    }
    // A value that was hidden when it was tested stays hidden.
    return isHidden(previous) && !isHidden(input)
      ? { ...input, sensitivity: previous.sensitivity }
      : input;
  });
  return {
    ...tested,
    workflow: {
      ...workflow,
      workflow_definition: { ...definition, parameters },
    },
    parameters: values,
  };
}

function hasUnsafeInteger(value: unknown): boolean {
  if (typeof value === "number") {
    return Number.isInteger(value) && !Number.isSafeInteger(value);
  }
  return (
    value !== null &&
    typeof value === "object" &&
    Object.values(value).some(hasUnsafeInteger)
  );
}

// The run holds typed values, the definition can hold the same default as text.
function isDefault(parameter: WorkflowParameter, value: unknown): boolean {
  const { default_value: fallback } = parameter;
  if (fallback == null) return false;
  if (parameter.workflow_parameter_type === "json") {
    return (
      value !== null &&
      typeof value === "object" &&
      JSON.stringify(parseJsonWorkflowParameterValue(fallback)) ===
        JSON.stringify(value)
    );
  }
  return (
    formatScheduleParameterValue(fallback) ===
    formatScheduleParameterValue(value)
  );
}

function serverValue(parameter: WorkflowParameter, value: unknown): unknown {
  const type = parameter.workflow_parameter_type;
  if (type === "file_url") return formatScheduleParameterValue(value);
  if (type === "json" && typeof value !== "object") {
    return JSON.stringify(value);
  }
  return value;
}

export function testedInputs(
  run: WorkflowRunStatusApiResponseWithWorkflow,
  ownKeys: ReadonlyArray<string> = [],
): StartInputs {
  const parameters = run.workflow.workflow_definition.parameters
    .filter(isScheduleParameter)
    .filter(({ key }) => !ownKeys.includes(key));
  const values: Record<string, unknown> = Object.create(null);
  const payload: Record<string, unknown> = Object.create(null);
  const missing: string[] = [];
  for (const parameter of parameters) {
    const { key } = parameter;
    // An explicit undefined marks a type change. JSON cannot contain it.
    const value = Object.prototype.hasOwnProperty.call(run.parameters, key)
      ? run.parameters[key]
      : null;
    if (value == null) {
      if (value === undefined || isRequired(parameter)) missing.push(key);
    } else if (isMaskedValue(value) || hasUnsafeInteger(value)) {
      missing.push(key);
    } else {
      values[key] = serverValue(parameter, value);
      if (!isDefault(parameter, value)) payload[key] = values[key];
    }
  }
  return { parameters, values, payload, missing };
}

export function joinWords(parts: ReadonlyArray<string>): string {
  if (parts.length < 2) return parts[0] ?? "";
  return `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`;
}

export function inputName(key: string): string {
  return key.replace(/_/g, " ");
}

export function inputNames(keys: ReadonlyArray<string>): string {
  return joinWords(keys.map(inputName));
}

const VALUE_LIMIT = 40;
const UNTOLD_TYPES = new Set<string>(["credential_id", "file_url"]);

// What each start repeats from the test. A single text says by itself what it is; anything else needs its name.
export function repeatedInputs({ parameters, values }: StartInputs): string[] {
  const told = parameters.flatMap((parameter) => {
    if (
      !(parameter.key in values) ||
      UNTOLD_TYPES.has(parameter.workflow_parameter_type) ||
      isHidden(parameter)
    ) {
      return [];
    }
    const isText = parameter.workflow_parameter_type === "string";
    const value = formatScheduleParameterValue(values[parameter.key]);
    if (!value && !isText) return [];
    const short =
      value.length > VALUE_LIMIT ? `${value.slice(0, VALUE_LIMIT)}…` : value;
    return [{ name: inputName(parameter.key), value: short, isText }];
  });
  return told.map(({ name, value, isText }) => {
    if (!value) return `an empty ${name}`;
    return isText && told.length === 1 ? value : `${name} ${value}`;
  });
}
