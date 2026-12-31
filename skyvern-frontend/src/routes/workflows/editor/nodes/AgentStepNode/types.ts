import type { Node } from "@xyflow/react";

import { ReadableActionTypes } from "@/api/types";
import {
  type AgentStepApprovedDestinations,
  debuggableWorkflowBlockTypes,
} from "@/routes/workflows/types/workflowTypes";

import { NodeBaseData, workflowBlockTitle } from "../types";

export const AGENT_STEP_MAX_TURNS_LIMIT = 200;

// Titles that win over a tool's block title: tools that run no block, and runner tools sharing integration_action.
export const agentStepToolTitles: Record<string, string> = {
  page_goto: workflowBlockTitle.goto_url,
  page_click: ReadableActionTypes.click,
  page_fill: ReadableActionTypes.input_text,
  page_extract: ReadableActionTypes.extract,
  read_run_data: "Read run data",
  load_skill: "Load skill",
  read_skill_resource: "Read skill file",
  finish: "Finish",
  fail: "Fail",
  google_drive__list_folder: "List Drive folder",
  google_drive__search: "Find in Drive",
  google_drive__read_file: "Read Drive file",
  google_drive__download_from_drive: "Download from Drive",
  google_drive__create_folder: "Create Drive folder",
  google_drive__create_file: "Create Drive file",
  google_drive__move_file: "Move Drive file",
};

export type ApprovalField = keyof AgentStepApprovedDestinations;

export const approvalFieldInputs: Record<
  ApprovalField,
  { label: string; placeholder: string }
> = {
  url_hosts: { label: "Hosts", placeholder: "api.example.com, *.example.com" },
  recipient_domains: { label: "Recipient domains", placeholder: "example.com" },
  recipient_addresses: {
    label: "Recipient addresses",
    placeholder: "name@example.com",
  },
  attachment_url_hosts: {
    label: "Attachment hosts",
    placeholder: "files.example.com",
  },
  spreadsheet_ids: {
    label: "Spreadsheet IDs",
    placeholder: "The ID in the sheet's URL",
  },
};

// Each field is kept as the comma-separated text the author typed, so a half-typed entry survives a render.
export type ApprovedDestinationsText = Record<
  string,
  Partial<Record<ApprovalField, string>>
>;

export function approvedDestinationsToText(
  saved: Record<string, AgentStepApprovedDestinations> | null | undefined,
): ApprovedDestinationsText {
  return Object.fromEntries(
    Object.entries(saved ?? {}).map(([tool, fields]) => [
      tool,
      Object.fromEntries(
        Object.entries(fields).flatMap(([field, entries]) =>
          entries?.length ? [[field, entries.join(", ")]] : [],
        ),
      ),
    ]),
  );
}

// Only a listed tool is saved: the server refuses an approval for a tool the step does not list.
export function approvedDestinationsFromText(
  text: ApprovedDestinationsText,
  tools: Array<string>,
): Record<string, AgentStepApprovedDestinations> | null {
  const saved = Object.entries(text).flatMap(([tool, fields]) => {
    const lists = Object.entries(fields).flatMap(([field, value]) => {
      const entries = value
        .split(",")
        .map((entry) => entry.trim())
        .filter(Boolean);
      return entries.length > 0 ? [[field, entries] as const] : [];
    });
    const isLoadedEmpty = Object.keys(fields).length === 0;
    return tools.includes(tool) && (lists.length > 0 || isLoadedEmpty)
      ? [[tool, Object.fromEntries(lists)] as const]
      : [];
  });
  return saved.length > 0 ? Object.fromEntries(saved) : null;
}

export type AgentStepNodeData = NodeBaseData & {
  prompt: string;
  dataSchema: string;
  maxTurns: number;
  tools: Array<string>;
  errorCodeMapping: string;
  approvedDestinations: ApprovedDestinationsText;
  allowOpenDestinationsAfterPrivateRead: boolean;
  parameterKeys: Array<string>;
};

export type AgentStepNode = Node<AgentStepNodeData, "agentStep">;

export const agentStepDefaultDataSchema = {
  type: "object",
  properties: { answer: { type: "string" } },
  required: ["answer"],
};

export const agentStepNodeDefaultData: AgentStepNodeData = {
  debuggable: debuggableWorkflowBlockTypes.has("agent_step"),
  editable: true,
  label: "",
  prompt: "",
  dataSchema: JSON.stringify(agentStepDefaultDataSchema, null, 2),
  maxTurns: 25,
  tools: [
    "browser_task",
    "code",
    "download_to_s3",
    "file_download",
    "login",
    "page_click",
    "page_fill",
    "page_goto",
    "web_search",
    "page_extract",
  ],
  errorCodeMapping: "null",
  approvedDestinations: {},
  allowOpenDestinationsAfterPrivateRead: false,
  parameterKeys: [],
  continueOnFailure: false,
  model: null,
} as const;

export function isAgentStepNode(node: Node): node is AgentStepNode {
  return node.type === "agentStep";
}
