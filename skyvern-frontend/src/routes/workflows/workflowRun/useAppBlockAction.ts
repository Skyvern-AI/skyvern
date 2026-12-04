import { useIntegrationCatalogQuery } from "@/hooks/useIntegrationCatalogQuery";
import {
  findIntegrationAction,
  type IntegrationCatalogEntryWithActions,
} from "../editor/nodes/IntegrationActionNode/types";
import { useWorkflowRunWithWorkflowQuery } from "../hooks/useWorkflowRunWithWorkflowQuery";
import type { WorkflowBlock } from "../types/workflowTypes";

function findBlock(
  blocks: Array<WorkflowBlock>,
  label: string,
): WorkflowBlock | undefined {
  for (const block of blocks) {
    if (block.label === label) return block;
    if ("loop_blocks" in block) {
      const nested = findBlock(block.loop_blocks, label);
      if (nested) return nested;
    }
  }
  return undefined;
}

export function useAppBlockAction(runId: string, label: string | null) {
  const { data: run } = useWorkflowRunWithWorkflowQuery({
    workflowRunId: runId,
  });
  const { data: catalog } =
    useIntegrationCatalogQuery<IntegrationCatalogEntryWithActions>();
  const block = label
    ? findBlock(run?.workflow.workflow_definition.blocks ?? [], label)
    : undefined;
  if (!block) return null;
  if (block.block_type === "integration_action") {
    return findIntegrationAction(
      catalog,
      block.integration_id,
      block.action_id,
    );
  }
  if (block.block_type === "google_sheets_read") {
    return findIntegrationAction(catalog, "google_sheets", "read_rows");
  }
  if (block.block_type === "google_sheets_write") {
    return findIntegrationAction(catalog, "google_sheets", "write_rows");
  }
  if (
    block.block_type === "file_upload" &&
    block.storage_type === "google_drive"
  ) {
    return findIntegrationAction(catalog, "google_drive", "upload_files");
  }
  if (
    block.block_type === "file_download" &&
    block.download_target === "google_drive"
  ) {
    return findIntegrationAction(catalog, "google_drive", "download_files");
  }
  if (block.block_type === "send_email" && block.transport === "gmail") {
    return findIntegrationAction(catalog, "gmail", "send_email");
  }
  if (block.block_type === "email_inbox") {
    if (block.organize_action) {
      if (block.email_client !== "gmail") return null;
      const actions = {
        label: "label_email",
        archive: "archive_email",
        move: "move_email",
        mark_read: "mark_email_read",
      } as const;
      return findIntegrationAction(
        catalog,
        "gmail",
        actions[block.organize_action],
      );
    }
    return findIntegrationAction(catalog, block.email_client, "read_inbox");
  }
  return null;
}
