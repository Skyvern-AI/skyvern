import {
  actionAcceptsAccount,
  builtInBlockFor,
  editableInputs,
  fieldLabel,
  findIntegrationAction,
  isTemplate,
  schemaType,
  type CredentialBackend,
  type IntegrationActionNode,
  type JsonSchema,
  type IntegrationCatalogEntryWithActions,
} from "./types";

// Mirrors the server's _accepts_text: a template renders to text, so only a field that takes text can hold one.
const acceptsText = (schema: JsonSchema | undefined): boolean =>
  schema?.type === "string" || (schema?.anyOf ?? []).some(acceptsText);

export const isBlank = (value: unknown) =>
  value === undefined ||
  value === null ||
  (typeof value === "string" && !value.trim());

export const isEmptyRequiredInput = (value: unknown) =>
  isBlank(value) || (Array.isArray(value) && value.length === 0);

export function entryNeedsAccount(entry: IntegrationCatalogEntryWithActions) {
  return Boolean(entry.oauthProvider || entry.credentialBackend);
}

// Without a loaded catalog only the ids are checked; the server checks inputs on save. accounts holds the
// backend of each account the editor has loaded; an account missing from it is left to the server.
export function validateIntegrationActionNode(
  node: IntegrationActionNode,
  catalog: readonly IntegrationCatalogEntryWithActions[] | undefined,
  accounts: ReadonlyMap<string, CredentialBackend> = new Map(),
  integrationUpdatesEnabled: boolean,
): Array<string> {
  const { label, integrationId, actionId, connectionId, inputs } = node.data;
  if (!integrationId.trim()) {
    return [`${label}: Pick an app action.`];
  }
  if (!actionId.trim()) return [`${label}: Action is required.`];
  const found = findIntegrationAction(catalog, integrationId, actionId);
  // An action missing from this org's catalog only warns on the node; the server rejects it at run time.
  if (!found) return [];
  const errors: Array<string> = [];
  if (entryNeedsAccount(found.entry) && !connectionId.trim()) {
    errors.push(`${label}: ${found.entry.name} account is required.`);
  } else {
    const backend = accounts.get(connectionId);
    if (!actionAcceptsAccount(found.action, backend)) {
      const [saved, other] =
        backend === "nango" ? ["Connected", "native"] : ["Native", "connected"];
      errors.push(
        `${label}: ${saved} ${found.entry.name} accounts do not support ${found.action.name}. Choose a ${other} ${found.entry.name} account for this action.`,
      );
    }
  }
  const fields = editableInputs(found.action.inputs);
  const required = new Set(found.action.inputs.required ?? []);
  for (const [key, schema] of fields) {
    // The server checks inputs as saved and fills in no defaults, so a required field needs a value.
    const replySubject =
      integrationId === "gmail" &&
      actionId === "send_email" &&
      key === "subject" &&
      typeof inputs.reply_to_message_id === "string" &&
      Boolean(inputs.reply_to_message_id.trim());
    const storedSendText =
      node.data.storedAsEmailBlock &&
      builtInBlockFor(found.action)?.nodeType === "sendEmail" &&
      (key === "subject" || key === "body");
    const alternateRecipient =
      integrationUpdatesEnabled &&
      (integrationId === "gmail" || integrationId === "outlook") &&
      actionId === "send_email" &&
      key === "recipients" &&
      Array.isArray(inputs.recipients) &&
      inputs.recipients.length === 0 &&
      ((integrationId === "gmail" &&
        typeof inputs.reply_to_message_id === "string" &&
        Boolean(inputs.reply_to_message_id.trim())) ||
        [inputs.cc, inputs.bcc].some(
          (recipients) =>
            Array.isArray(recipients) &&
            recipients.some(
              (value) => typeof value === "string" && value.trim(),
            ),
        ));
    if (
      required.has(key) &&
      (integrationUpdatesEnabled
        ? isEmptyRequiredInput(inputs[key])
        : isBlank(inputs[key])) &&
      !replySubject &&
      !alternateRecipient &&
      !storedSendText
    ) {
      errors.push(`${label}: ${fieldLabel(key, schema)} is required.`);
    }
  }
  for (const [key, schema] of fields) {
    const value = inputs[key];
    if (isBlank(value)) continue;
    const type = schemaType(schema);
    const name = fieldLabel(key, schema);
    if (isTemplate(value)) {
      if (!acceptsText(found.action.inputs.properties?.[key])) {
        errors.push(
          `${label}: ${name} is not text, so it cannot use a template.`,
        );
      }
      continue;
    }
    if (schema.enum) {
      if (!schema.enum.includes(value)) {
        errors.push(
          `${label}: ${name} must be one of ${schema.enum.map(String).join(", ")}.`,
        );
      }
    } else if (type === "boolean") {
      if (typeof value !== "boolean") {
        errors.push(`${label}: ${name} must be true or false.`);
      }
    } else if (type === "object" || type === "array") {
      if (typeof value === "string") {
        errors.push(`${label}: ${name} is not valid JSON.`);
      } else if (
        (type === "array") !== Array.isArray(value) ||
        typeof value !== "object"
      ) {
        errors.push(
          `${label}: ${name} must be a JSON ${type === "array" ? "list" : "object"}.`,
        );
      }
    } else if (type === "number" || type === "integer") {
      if (typeof value !== "number") {
        errors.push(`${label}: ${name} must be a number.`);
      } else if (type === "integer" && !Number.isInteger(value)) {
        errors.push(`${label}: ${name} must be a whole number.`);
      }
    }
  }
  return errors;
}
