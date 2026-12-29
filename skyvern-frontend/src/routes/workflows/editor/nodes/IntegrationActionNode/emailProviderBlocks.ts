import type { AppNode } from "..";
import {
  attachmentsFromText,
  attachmentsToText,
  splitEmailList,
} from "../../workflowEditorUtils";
import {
  emailInboxNodeDefaultData,
  TRIGGER_EMAIL_ID,
  type EmailInboxNode,
  type EmailInboxNodeData,
} from "../EmailInboxNode/types";
import {
  sendEmailNodeDefaultData,
  type SendEmailNode,
  type SendEmailNodeData,
} from "../SendEmailNode/types";
import {
  builtInBlockFor,
  fieldSchema,
  schemaType,
  type IntegrationActionNode,
  type IntegrationActionNodeData,
  type IntegrationActionSpec,
  type IntegrationCatalogEntryWithActions,
} from "./types";

const camel = (key: string) =>
  key.replace(/_([a-z])/g, (_, letter: string) => letter.toUpperCase());

const listFromText = (key: string, text: string) =>
  key === "file_attachments" ? attachmentsFromText(text) : splitEmailList(text);

const listToText = (key: string, list: Array<string>) =>
  key === "file_attachments" ? attachmentsToText(list) : list.join(", ");

function isEmailAction(
  entry: IntegrationCatalogEntryWithActions,
  action: IntegrationActionSpec,
) {
  const block = builtInBlockFor(action);
  return (
    (entry.id === "gmail" || entry.id === "outlook") &&
    ((block?.nodeType === "emailInbox" &&
      block.data.emailClient === entry.id) ||
      (block?.nodeType === "sendEmail" && block.data.transport === entry.id))
  );
}

export function providerActionForNode(
  node: AppNode,
  catalog: IntegrationCatalogEntryWithActions[] | undefined,
) {
  if (node.type !== "emailInbox" && node.type !== "sendEmail") return null;
  if (node.data.credentialSource === "nango") return null;
  const matches =
    catalog?.flatMap((entry) =>
      (entry.actions ?? []).flatMap((action) => {
        const block = builtInBlockFor(action);
        // "Read inbox" pins no organize action, so it must not match a step that organizes.
        return isEmailAction(entry, action) &&
          block?.nodeType === node.type &&
          Object.entries({ organizeAction: null, ...block.data }).every(
            ([key, value]) =>
              ((node.data as Record<string, unknown>)[key] ?? null) === value,
          )
          ? [{ entry, action }]
          : [];
      }),
    ) ?? [];
  return matches.length === 1 ? matches[0] : null;
}

export function providerBlockFromStoredEmail(
  node: AppNode,
  catalog: IntegrationCatalogEntryWithActions[] | undefined,
): AppNode {
  const match = providerActionForNode(node, catalog);
  if (!match || (node.type !== "emailInbox" && node.type !== "sendEmail"))
    return node;
  const inputs = Object.fromEntries(
    Object.entries(match.action.inputs.properties ?? {}).flatMap(
      ([key, schema]) => {
        if (schema.const !== undefined) return [];
        const value = (node.data as Record<string, unknown>)[camel(key)];
        if (value === undefined) return [];
        return [
          [
            key,
            schemaType(fieldSchema(schema, match.action.inputs.$defs)) ===
              "array" && typeof value === "string"
              ? listFromText(key, value)
              : value,
          ],
        ];
      },
    ),
  );
  return {
    ...node,
    type: "integrationAction",
    data: {
      ...node.data,
      integrationId: match.entry.id,
      actionId: match.action.id,
      connectionId: node.data.credentialId,
      inputs,
      parameterKeys: node.type === "emailInbox" ? node.data.parameterKeys : [],
      storedAsEmailBlock: true,
      storedEmailAction: match.action,
      storedEmailData: node.data,
    },
  } as IntegrationActionNode;
}

function emailDataFromAction(
  data: IntegrationActionNodeData,
  action: IntegrationActionSpec,
) {
  const block = builtInBlockFor(action);
  if (
    !block ||
    (block.nodeType !== "emailInbox" && block.nodeType !== "sendEmail")
  )
    return null;
  // A connected-account send attaches no run downloads until its switch is turned on.
  const defaults =
    block.nodeType === "emailInbox"
      ? emailInboxNodeDefaultData
      : { ...sendEmailNodeDefaultData, fileAttachments: "" };
  const values = Object.fromEntries(
    Object.entries(action.inputs.properties ?? {}).flatMap(([key, schema]) => {
      const value =
        schema.const !== undefined ? schema.const : data.inputs[key];
      if (value === undefined) return [];
      return [
        [
          camel(key),
          schemaType(fieldSchema(schema, action.inputs.$defs)) === "array" &&
          Array.isArray(value)
            ? listToText(key, value)
            : value,
        ],
      ];
    }),
  );
  return {
    ...defaults,
    ...data.storedEmailData,
    ...values,
    label: data.label,
    editable: data.editable,
    debuggable: data.debuggable,
    continueOnFailure: data.continueOnFailure,
    nextLoopOnFailure: data.nextLoopOnFailure,
    model: data.model,
    notes: data.notes,
    trailingNotes: data.trailingNotes,
    description: data.description,
    docImages: data.docImages,
    promptImages: data.promptImages,
    enginePinned: data.enginePinned,
    review: data.review,
    ignoreWorkflowSystemPrompt: data.ignoreWorkflowSystemPrompt,
    conditionalBranchId: data.conditionalBranchId,
    conditionalLabel: data.conditionalLabel,
    conditionalNodeId: data.conditionalNodeId,
    conditionalMergeLabel: data.conditionalMergeLabel,
    loadedNextLabel: data.loadedNextLabel,
    loadedBranchKey: data.loadedBranchKey,
    credentialId: data.connectionId,
    credentialSource: "native",
    connectionId: "",
    parameterKeys: data.parameterKeys,
  };
}

export function emailInboxDataFromAction(
  data: IntegrationActionNodeData,
): EmailInboxNodeData {
  return emailDataFromAction(
    data,
    data.storedEmailAction!,
  ) as EmailInboxNodeData;
}

export function sendEmailDataFromAction(
  data: IntegrationActionNodeData,
): SendEmailNodeData {
  return emailDataFromAction(
    data,
    data.storedEmailAction!,
  ) as SendEmailNodeData;
}

export function storedEmailNodeFor(
  node: AppNode,
): EmailInboxNode | SendEmailNode | null {
  if (node.type !== "integrationAction" || !node.data.storedAsEmailBlock)
    return null;
  if (
    !node.data.storedEmailAction ||
    node.data.storedEmailAction.id !== node.data.actionId
  ) {
    throw new Error("Stored email action is unavailable");
  }
  const block = builtInBlockFor(node.data.storedEmailAction);
  const data = emailDataFromAction(node.data, node.data.storedEmailAction);
  if (!block || !data) throw new Error("Unsupported stored email action");
  return { ...node, type: block.nodeType, data } as
    | EmailInboxNode
    | SendEmailNode;
}

export function triggerEmailInputs(
  action: IntegrationActionSpec,
): Record<string, unknown> {
  const properties = action.inputs.properties ?? {};
  if ("trigger_email" in properties)
    return {
      trigger_email: true,
      // Empty means the folder that the trigger watches. The usual default is the inbox, where its email may not be.
      ...(properties.email_client?.const === "outlook" && { folder: "" }),
    };
  if ("message_id" in properties) return { message_id: TRIGGER_EMAIL_ID };
  return {};
}

export function pointsAtTriggerEmail(inputs: Record<string, unknown>) {
  return (
    inputs.trigger_email === true || inputs.message_id === TRIGGER_EMAIL_ID
  );
}

export { camel, isEmailAction };
