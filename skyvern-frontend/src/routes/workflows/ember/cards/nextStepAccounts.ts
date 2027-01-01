import type { WorkflowRunStatusApiResponseWithWorkflow } from "@/api/types";
import {
  formatScheduleParameterValue,
  isScheduleParameter,
} from "@/routes/workflows/components/scheduleParameters";
import { objectContainsJinjaReference } from "@/routes/workflows/editor/jinjaReferences";
import type {
  Parameter,
  WorkflowBlock,
  WorkflowParameter,
} from "@/routes/workflows/types/workflowTypes";
import { visitWorkflowBlocks } from "@/routes/workflows/workflowBlockUtils";
import { isMaskedValue } from "@/routes/workflows/workflowRun/secretMarkers";

import { isHidden, testedInputs, type StartInputs } from "./nextStepInputs";

type AccountFields =
  | Readonly<{
      kind: "logins";
      parameter: WorkflowParameter;
      loginUrl: string | null;
    }>
  | Readonly<{ kind: "list"; parameters: ReadonlyArray<WorkflowParameter> }>;

export type AccountsForm = AccountFields & Pick<StartInputs, "payload">;

function usesLogin(block: WorkflowBlock, key: string): boolean {
  return (
    ("parameters" in block && block.parameters?.some((p) => p.key === key)) ||
    objectContainsJinjaReference(block, key, new Set())
  );
}

function passesLoginOn(parameter: Parameter, key: string): boolean {
  return (
    (parameter.parameter_type === "credential" &&
      parameter.credential_id === key) ||
    (parameter.parameter_type === "context" && parameter.source.key === key)
  );
}

export function testedCredentialInput(
  run: WorkflowRunStatusApiResponseWithWorkflow,
): WorkflowParameter | null {
  const credentials = run.workflow.workflow_definition.parameters
    .filter(isScheduleParameter)
    .filter(({ key, workflow_parameter_type }) => {
      const value = run.parameters[key];
      return (
        workflow_parameter_type === "credential_id" &&
        typeof value === "string" &&
        value.startsWith("cred_")
      );
    });
  return credentials.length === 1 ? (credentials[0] ?? null) : null;
}

export function accountsForm(
  run: WorkflowRunStatusApiResponseWithWorkflow,
  testedIsLogin: boolean,
): AccountsForm | null {
  const { workflow } = run;
  const definition = workflow.workflow_definition;
  // Keep these exclusions in sync with non_fresh_browser_reason.
  if (
    definition.retry_policy ||
    workflow.persist_browser_session ||
    workflow.browser_profile_id ||
    workflow.browser_profile_key ||
    workflow.sequential_key ||
    definition.finally_block_label
  ) {
    return null;
  }

  const tested = testedIsLogin ? testedCredentialInput(run) : null;
  // A login that nothing reads would make every run the same.
  let isRead =
    tested !== null &&
    definition.parameters.some((other) => passesLoginOn(other, tested.key));
  let loginUrl: string | null = null;
  const eligible = visitWorkflowBlocks(definition.blocks, (block) => {
    if (
      block.block_type === "workflow_trigger" &&
      (block.browser_session_id || !block.wait_for_completion)
    ) {
      return false;
    }
    if (!tested || !usesLogin(block, tested.key)) return;
    isRead = true;
    if (!loginUrl && "url" in block) loginUrl = block.url?.trim() || null;
  });
  if (!eligible) return null;

  const login = isRead ? tested : null;
  const parameters = login ? [login] : listColumns(run);
  if (!parameters.length) return null;
  const { missing, payload } = testedInputs(
    run,
    parameters.map(({ key }) => key),
  );
  if (missing.length) return null;
  return login
    ? { kind: "logins", parameter: login, loginUrl, payload }
    : { kind: "list", parameters, payload };
}

function listColumns(run: WorkflowRunStatusApiResponseWithWorkflow) {
  const inputs = run.workflow.workflow_definition.parameters
    .filter(isScheduleParameter)
    .filter((input) => {
      const type = input.workflow_parameter_type;
      const value = run.parameters[input.key];
      return (
        (type === "string" || type === "integer" || type === "float") &&
        !isHidden(input) &&
        !isMaskedValue(value) &&
        formatScheduleParameterValue(value).trim() !== ""
      );
    });
  const changed = inputs.filter(
    ({ key, default_value }) =>
      formatScheduleParameterValue(run.parameters[key]) !==
      formatScheduleParameterValue(default_value),
  );
  // Ember often makes the value that it tried the default.
  return changed.length ? changed : inputs;
}

export const MAX_RUNS = 25;
export const LIMIT_NOTE = `At most ${MAX_RUNS} at a time.`;

export type RunGroupItem = {
  key: string;
  parameters: Record<string, unknown>;
};

export function parseList(
  text: string,
  columns: ReadonlyArray<WorkflowParameter>,
): { items: RunGroupItem[]; error: string | null } {
  const lines = text.split(/\r?\n/);
  if (lines.filter((line) => line.trim()).length > MAX_RUNS) {
    return { items: [], error: LIMIT_NOTE };
  }
  const items: RunGroupItem[] = [];
  for (const [index, line] of lines.entries()) {
    if (!line.trim()) continue;
    const number = index + 1;
    const cells = line.split("\t").map((cell) => cell.trim());
    if (cells.length !== columns.length) {
      return {
        items: [],
        error: `Line ${number} has ${cells.length} of ${columns.length} values.`,
      };
    }
    const parameters: Record<string, unknown> = Object.create(null);
    for (const [i, column] of columns.entries()) {
      const cell = cells[i] ?? "";
      if (column.workflow_parameter_type === "string") {
        parameters[column.key] = cell;
        continue;
      }
      const value = Number(cell);
      if (!cell || !Number.isFinite(value)) {
        return {
          items: [],
          error: `Line ${number}: “${cell}” is not a number.`,
        };
      }
      const whole = Number.isInteger(value);
      if (whole && !Number.isSafeInteger(value)) {
        return {
          items: [],
          error: `Line ${number}: “${cell}” has too many digits.`,
        };
      }
      if (column.workflow_parameter_type === "integer" && !whole) {
        return {
          items: [],
          error: `Line ${number}: “${cell}” is not a whole number.`,
        };
      }
      parameters[column.key] = value;
    }
    items.push({ key: `line-${number}`, parameters });
  }
  return { items, error: null };
}
