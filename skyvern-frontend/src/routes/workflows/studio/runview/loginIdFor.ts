import type { WorkflowRunStatusApiResponseWithWorkflow } from "@/api/types";
import type { Parameter, WorkflowBlock } from "../../types/workflowTypes";
import { getOrderedRunParameters } from "../../utils";
import { resolveVariableRunValue } from "./variableRunValue";

export function loginIdFor(
  definition: WorkflowBlock | null,
  run: WorkflowRunStatusApiResponseWithWorkflow | undefined,
) {
  if (definition?.block_type !== "login" || !run) return;
  const { parameters, blocks } = run.workflow.workflow_definition;
  const configured: Parameter[] = definition.parameters ?? [];
  const candidates = configured
    .map((p) => parameters.find((item) => item.key === p.key) ?? p)
    .filter(
      (p) =>
        p.parameter_type === "credential" ||
        (p.parameter_type === "workflow" &&
          p.workflow_parameter_type === "credential_id"),
    );
  const [login] = candidates;
  if (!login || candidates.length !== 1) return;
  const declared = parameters.some((p) => p.key === login.key)
    ? parameters
    : [...parameters, login];
  const values = { ...run.parameters };
  if (login.parameter_type === "workflow" && !(login.key in values))
    values[login.key] = login.default_value;
  const resolution = resolveVariableRunValue(login.key, {
    workflowRunId: run.workflow_run_id,
    workflowId: null,
    workflowPermanentId: null,
    workflowTitle: null,
    browserSessionId: null,
    definitionParameters: declared,
    definitionBlocks: blocks,
    inputs: getOrderedRunParameters(declared, values),
    timeline: [],
    selectedBlock: null,
  });
  // A pool or fallback list does not identify which login the run used.
  if (resolution.kind === "credential" && resolution.ids.length === 1)
    return resolution.ids[0];
}
