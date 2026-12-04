import { Status } from "@/api/types";
import type { WorkflowRunBlock } from "../types/workflowRunTypes";
import {
  fieldLabel,
  type IntegrationActionSpec,
} from "../editor/nodes/IntegrationActionNode/types";
import { isTruncationMarker } from "./responseValueCaps";

function arrayCount(value: unknown[]): number | null {
  const last = value[value.length - 1];
  if (!isTruncationMarker(last)) return value.length;
  const count = last.original_count;
  return typeof count === "number" &&
    Number.isSafeInteger(count) &&
    count >= value.length - 1
    ? count
    : null;
}

export function getAppActionResultSummary(
  block: WorkflowRunBlock,
  action: IntegrationActionSpec,
): string | null {
  if (
    block.status !== Status.Completed ||
    !block.output ||
    typeof block.output !== "object"
  ) {
    return null;
  }
  if (Array.isArray(block.output)) {
    const count = arrayCount(block.output);
    return action.outputs?.type === "array" &&
      action.outputs.title &&
      count !== null
      ? `${action.outputs.title} ${count}`
      : null;
  }
  const output = block.output as Record<string, unknown>;
  const values = Object.entries(action.outputs?.properties ?? {}).flatMap(
    ([key, schema]) => {
      const value = output[key];
      if (schema.type === "array" && Array.isArray(value)) {
        const count = arrayCount(value);
        return count === null
          ? []
          : [{ label: fieldLabel(key, schema), value: String(count) }];
      }
      return (typeof value === "string" && value) ||
        typeof value === "number" ||
        typeof value === "boolean"
        ? [{ label: fieldLabel(key, schema), value: String(value) }]
        : [];
    },
  );
  const result =
    values.find(({ value }) => /^https?:\/\//.test(value)) ?? values[0];
  return result
    ? `${result.label} ${result.value.replace(/^https?:\/\//, "")}`
    : null;
}

export function getWebSearchResultSummary(
  block: WorkflowRunBlock,
): string | null {
  const output = block.output;
  if (
    block.block_type !== "web_search" ||
    block.status !== Status.Completed ||
    !output ||
    typeof output !== "object" ||
    Array.isArray(output) ||
    !("total_count" in output) ||
    typeof output.total_count !== "number"
  ) {
    return null;
  }

  const count = output.total_count;
  const summary = `${count} ${count === 1 ? "result" : "results"}`;
  if ("prompt_output" in output && Array.isArray(output.prompt_output)) {
    let itemCount = output.prompt_output.length;
    const lastItem: unknown = output.prompt_output[itemCount - 1];
    if (
      lastItem &&
      typeof lastItem === "object" &&
      "truncated" in lastItem &&
      lastItem.truncated === true &&
      "reason" in lastItem &&
      lastItem.reason === "exceeded_max_run_response_value_size"
    ) {
      if (
        !("original_count" in lastItem) ||
        typeof lastItem.original_count !== "number"
      ) {
        return summary;
      }
      itemCount = lastItem.original_count;
    }
    return `${summary} · Prompt returned ${itemCount} ${itemCount === 1 ? "item" : "items"}`;
  }
  return summary;
}
