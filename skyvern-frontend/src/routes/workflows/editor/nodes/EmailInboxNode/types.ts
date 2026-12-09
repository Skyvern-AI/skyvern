import type { Node } from "@xyflow/react";
import { NodeBaseData } from "../types";
import { containsJinjaReference } from "../../jinjaReferences";
import {
  debuggableWorkflowBlockTypes,
  type EmailOrganizeAction,
} from "@/routes/workflows/types/workflowTypes";

export type EmailClient = "gmail" | "outlook";

export const TRIGGER_EMAIL_ID = "{{ email.id }}";

export type EmailInboxNodeData = NodeBaseData & {
  emailClient: EmailClient;
  credentialId: string;
  credentialSource: "native" | "nango";
  connectionId: string;
  folder: string;
  prompt: string;
  sender: string;
  subject: string;
  newerThanDays: number | null;
  maxResults: number;
  includeBody: boolean;
  downloadAttachments: boolean;
  messageId: string;
  triggerEmail: boolean;
  organizeAction: EmailOrganizeAction | null | undefined;
  organizeLabel: string | null | undefined;
  parameterKeys: Array<string>;
};

export type EmailInboxNode = Node<EmailInboxNodeData, "emailInbox">;

export const emailInboxNodeDefaultData: EmailInboxNodeData = {
  debuggable: debuggableWorkflowBlockTypes.has("email_inbox"),
  label: "",
  continueOnFailure: false,
  editable: true,
  model: null,
  emailClient: "gmail",
  credentialId: "",
  credentialSource: "native",
  connectionId: "",
  folder: "INBOX",
  prompt: "",
  sender: "",
  subject: "",
  newerThanDays: null,
  maxResults: 25,
  includeBody: true,
  downloadAttachments: false,
  messageId: "",
  triggerEmail: false,
  organizeAction: undefined,
  organizeLabel: undefined,
  parameterKeys: [],
};

export function isEmailInboxNode(node: Node): node is EmailInboxNode {
  return node.type === "emailInbox";
}

function getTemplateParameterKey(value: string): string | null {
  const match = /^\s*\{\{\s*([A-Za-z_]\w*)\s*\}\}\s*$/.exec(value);
  return match?.[1] ?? null;
}

export function emailInboxCredentialUpdate(
  data: EmailInboxNodeData,
  credentialId: string,
) {
  const parameterKey = getTemplateParameterKey(credentialId);
  const previousParameterKey = getTemplateParameterKey(data.credentialId);
  const previousParameterKeyIsUsedElsewhere = previousParameterKey
    ? [
        data.folder,
        data.prompt,
        data.sender,
        data.subject,
        data.messageId,
      ].some((value) => containsJinjaReference(value, previousParameterKey))
    : false;
  const parameterKeys = previousParameterKeyIsUsedElsewhere
    ? [...data.parameterKeys]
    : data.parameterKeys.filter((key) => key !== previousParameterKey);
  if (parameterKey && !parameterKeys.includes(parameterKey)) {
    parameterKeys.push(parameterKey);
  }
  return { credentialId, parameterKeys };
}
