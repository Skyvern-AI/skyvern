import { safeHttpUrl } from "@/util/httpUrl";
import type { WorkflowRunBlock } from "../../types/workflowRunTypes";
import type { WorkflowBlock } from "../../types/workflowTypes";
import { filledIn, hostOf, inWords, recordOf } from "./blockResult";

export function pageAddress(
  block: WorkflowRunBlock,
  definition: WorkflowBlock | null,
) {
  for (const value of [
    block.final_url,
    block.url,
    definition?.block_type === "goto_url" ? definition.url : null,
  ]) {
    const address = filledIn(value);
    if (address && safeHttpUrl(address)) return address;
  }
  return null;
}

export function openedTitle(address: string | null) {
  const host = hostOf(address);
  return host ? `Opened ${host}` : "Opened the page";
}

/** How long a Wait was told to wait. The server sends no duration for it. */
export function waitSeconds(
  block: WorkflowRunBlock,
  definition: WorkflowBlock | null,
) {
  const seconds =
    block.wait_sec ??
    (definition?.block_type === "wait" ? definition.wait_sec : null);
  return typeof seconds === "number" && Number.isFinite(seconds) && seconds >= 0
    ? seconds
    : null;
}

export function waitTitle(
  block: WorkflowRunBlock,
  definition: WorkflowBlock | null,
) {
  const seconds = waitSeconds(block, definition);
  return seconds === null ? "Waited" : `Waited ${inWords(Math.round(seconds))}`;
}

export const STOP_TITLE = "The run stopped here";

/** An Agent step ends with the call `finish`, whose arguments are its answer. That is no step of its own. */
export function handsOverAnswer(call: unknown) {
  return recordOf(call).tool === "finish";
}
